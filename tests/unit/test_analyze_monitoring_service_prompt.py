"""The Analyze with AI prompt is a registered key with a default whose slots are exactly the ones
elitea_core's analyze_monitoring.build_prompt fills, and it formats without stray braces."""
import importlib.util
import pathlib
import string
import sys
import types

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
PACKAGE = 'configurations_analyze_monitoring_prompt'
KEY = 'analyze_agent_from_monitoring'
SLOTS = {'application_name', 'instructions', 'toolkits', 'model_name', 'coverage', 'aggregates', 'turns'}


@pytest.fixture(scope='module')
def modules():
    package = types.ModuleType(PACKAGE)
    package.__path__ = [str(ROOT / 'models/pd')]
    sys.modules[PACKAGE] = package
    try:
        loaded = {}
        for name in ('service_prompt_keys', 'service_prompt_defaults'):
            full = f'{PACKAGE}.{name}'
            spec = importlib.util.spec_from_file_location(full, ROOT / f'models/pd/{name}.py')
            module = importlib.util.module_from_spec(spec)
            sys.modules[full] = module
            spec.loader.exec_module(module)
            loaded[name] = module
        yield loaded
    finally:
        for name in [m for m in sys.modules if m.startswith(PACKAGE)]:
            del sys.modules[name]


def test_the_key_is_registered_with_a_default(modules):
    assert KEY in modules['service_prompt_keys'].SERVICE_PROMPT_KEYS
    assert KEY in modules['service_prompt_defaults'].SERVICE_PROMPT_DEFAULTS


def test_the_slots_are_the_ones_core_fills(modules):
    prompt = modules['service_prompt_defaults'].SERVICE_PROMPT_DEFAULTS[KEY]
    assert {field for _, field, _, _ in string.Formatter().parse(prompt) if field} == SLOTS
    rendered = prompt.format(**{slot: f'<{slot}>' for slot in SLOTS})
    # The JSON example keeps its braces once rendered
    assert '"cited_turns": [{"run_id": <int>, "case_id": <int>}]' in rendered


def test_the_prompt_asks_for_turn_citations_and_the_four_lists(modules):
    prompt = modules['service_prompt_defaults'].SERVICE_PROMPT_DEFAULTS[KEY]
    for field in ('"findings"', '"agent_fixes"', '"dataset_cases"', '"advisory"', '"diagnosis"'):
        assert field in prompt
    assert '"toolkit" | "guardrail" | "hitl" | "other"' in prompt
