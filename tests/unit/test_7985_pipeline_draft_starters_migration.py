"""The pipeline draft starters migration upgrades the untouched pipeline draft prompts to the
defaults that ask for a welcome message and chat starters (EL-7985), and leaves edited ones alone."""

import importlib
import pathlib
import re
import sys
import types

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
PACKAGE = "configurations_pipeline_draft_starters_task"
GENERATE = "generate_pipeline_draft"
EDIT = "edit_pipeline_draft"
LIVE = "dry_run=false"
FIELDS = ("welcome_message", "conversation_starters", "{max_conversation_starters}")


class _Row:
    def __init__(self, id_, title, prompt):
        self.id = id_
        self.elitea_title = title
        self.data = {"key": title, "prompt": prompt, "extra": "keep"}


class _FakeSession:
    def __init__(self, rows):
        self.rows = {row.elitea_title: row for row in rows}
        self.commits = 0
        self.queried = []

    def query(self, model):
        return self

    def filter_by(self, elitea_title, type):
        self._title = elitea_title
        self.queried.append(elitea_title)
        return self

    def first(self):
        return self.rows.get(self._title)

    def commit(self):
        self.commits += 1

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _stub(name, attrs):
    module = types.ModuleType(f"{PACKAGE}.{name}")
    module.__dict__.update(attrs)
    return module


@pytest.fixture
def task_module():
    for suffix, path in [
        ("", ROOT),
        (".models", ROOT / "models"),
        (".models.pd", ROOT / "models/pd"),
        (".methods", ROOT / "methods"),
    ]:
        module = types.ModuleType(PACKAGE + suffix)
        module.__path__ = [str(path)]
        sys.modules[module.__name__] = module
    sys.modules[f"{PACKAGE}.common_utils"] = _stub(
        "common_utils", {"get_public_project_id": lambda: 1}
    )
    sys.modules[f"{PACKAGE}.models.configuration"] = _stub(
        "models.configuration", {"Configuration": object}
    )
    module = importlib.import_module(f"{PACKAGE}.methods.admin_tasks")
    module.flag_modified = lambda obj, attr: None
    yield module
    for name in [m for m in sys.modules if m.startswith(PACKAGE)]:
        del sys.modules[name]


class _Log:
    def __init__(self):
        self.warnings = []

    def warning(self, message, *args):
        self.warnings.append(message % args if args else message)

    def info(self, message, *args):
        pass

    def error(self, message, *args):
        pass

    def exception(self, message, *args):
        pass


def _defaults():
    return importlib.import_module(f"{PACKAGE}.models.pd.service_prompt_defaults")


def _run(task_module, session, param=""):
    task_module.db = types.SimpleNamespace(get_session=lambda project_id: session)
    task_module.log = _Log()
    method = task_module.Method.__new__(task_module.Method)
    return method.migrate_service_prompt_pipeline_draft_starters(
        param=param
    ), task_module.log


def _past(key):
    return _defaults().PIPELINE_PROMPT_PAST_DEFAULTS[key]


def test_current_defaults_ask_for_the_welcome_message_and_starters(task_module):
    defaults = _defaults().SERVICE_PROMPT_DEFAULTS
    for key in (GENERATE, EDIT):
        assert all(field in defaults[key] for field in FIELDS)


def test_every_past_default_lacks_the_new_fields_and_differs_from_the_current_one(task_module):
    defaults = _defaults().SERVICE_PROMPT_DEFAULTS
    for key in (GENERATE, EDIT):
        for past in _past(key):
            assert past.strip() != defaults[key].strip()
        # the stored V4 text is what environments seeded before EL-7985 hold
        assert any("welcome_message" not in past for past in _past(key))


def test_untouched_past_default_rows_are_upgraded_to_the_current_prompts(task_module):
    defaults = _defaults().SERVICE_PROMPT_DEFAULTS
    rows = [_Row(1, GENERATE, _past(GENERATE)[-1]), _Row(2, EDIT, _past(EDIT)[-1])]
    session = _FakeSession(rows)
    result, log = _run(task_module, session, LIVE)
    assert sorted(result["migrated"]) == [EDIT, GENERATE]
    assert result["skipped_custom"] == [] and result["missing"] == []
    assert rows[0].data["prompt"] == defaults[GENERATE]
    assert rows[1].data["prompt"] == defaults[EDIT]
    assert rows[0].data["extra"] == "keep"
    assert session.commits == 1
    assert result["dry_run"] is False
    assert log.warnings == []


def test_every_older_past_default_is_upgraded_too(task_module):
    defaults = _defaults().SERVICE_PROMPT_DEFAULTS
    for key in (GENERATE, EDIT):
        for past in _past(key):
            row = _Row(3, key, "  " + past + "\n")
            result, _ = _run(task_module, _FakeSession([row]), LIVE)
            assert result["migrated"] == [key]
            assert row.data["prompt"] == defaults[key]


def test_edited_row_is_kept_and_warned_about(task_module):
    row = _Row(7, GENERATE, "my own pipeline prompt")
    session = _FakeSession([row])
    result, log = _run(task_module, session, LIVE)
    assert result["skipped_custom"] == [GENERATE] and result["migrated"] == []
    assert row.data["prompt"] == "my own pipeline prompt"
    assert session.commits == 0
    assert len(log.warnings) == 1
    assert "id=7" in log.warnings[0] and "welcome_message" in log.warnings[0]


def test_second_run_reports_up_to_date_and_writes_nothing(task_module):
    rows = [_Row(1, GENERATE, _past(GENERATE)[-1]), _Row(2, EDIT, _past(EDIT)[-1])]
    _run(task_module, _FakeSession(rows), LIVE)
    session = _FakeSession(rows)
    result, _ = _run(task_module, session, LIVE)
    assert sorted(result["up_to_date"]) == [EDIT, GENERATE]
    assert result["migrated"] == [] and session.commits == 0


@pytest.mark.parametrize("param", ["", None, "dry_run", "dry_run=true"])
def test_dry_run_is_the_default_and_writes_nothing(task_module, param):
    row = _Row(9, GENERATE, _past(GENERATE)[-1])
    session = _FakeSession([row])
    result, _ = _run(task_module, session, param)
    assert result["dry_run"] is True and result["migrated"] == [GENERATE]
    assert row.data["prompt"] == _past(GENERATE)[-1]
    assert session.commits == 0


def test_only_dry_run_false_writes(task_module):
    row = _Row(9, GENERATE, _past(GENERATE)[-1])
    session = _FakeSession([row])
    result, _ = _run(task_module, session, "dry_run=false")
    assert result["dry_run"] is False and result["migrated"] == [GENERATE]
    assert row.data["prompt"] == _defaults().SERVICE_PROMPT_DEFAULTS[GENERATE]
    assert session.commits == 1


def test_missing_rows_are_reported_and_only_the_two_draft_prompts_are_read(task_module):
    session = _FakeSession([])
    result, _ = _run(task_module, session)
    assert sorted(result["missing"]) == [EDIT, GENERATE]
    assert sorted(session.queried) == [EDIT, GENERATE]


def test_description_on_the_admin_ui_names_the_change(task_module):
    description = task_module.Method.migrate_service_prompt_pipeline_draft_starters.__doc__
    for text in ("welcome message", "chat starters", GENERATE, EDIT, "EL-7985", "dry_run=false"):
        assert text in description


def test_task_is_registered_in_group_2_1_0():
    source = (ROOT / "module.py").read_text()
    registration = re.search(
        r'register_admin_task\(\s*"migrate_service_prompt_pipeline_draft_starters",[^)]*?group="([^"]+)"',
        source,
    )
    assert registration and registration.group(1) == "R-2.1.0"
    assert '"migrate_service_prompt_pipeline_draft_starters",\n                self.' in source
