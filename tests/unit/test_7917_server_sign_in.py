"""#7917: a server-saved login never leaves Main through the credential API, and the API cannot write one.

Scenario context: the browser signs in through the token-exchange endpoint (elitea_core), which saves the login
with `save_stored_login`. Reads show `saved_login: bool`; a POST/PUT carrying `refresh_token` is refused; an
ordinary edit (which no longer carries the token) keeps the stored login and the sign-in facts in meta.
"""
import sys
import types

import pytest

from .test_6891_configuration_updated_event import PACKAGE, utils  # noqa: F401  (fixture reuse)


@pytest.mark.parametrize('config_type', ['mcp_login', 'dataverse', 'teams', 'outlook', 'sharepoint', 'ms_graph',
                                         'jira', 'confluence'])
def test_7917_every_sign_in_type_is_server_saved(utils, config_type):
    assert config_type in utils.SERVER_SAVED_LOGIN_TYPES


def test_7917_pat_types_are_not_server_saved(utils):
    assert 'bitbucket' not in utils.SERVER_SAVED_LOGIN_TYPES


def test_7917_read_hides_the_refresh_token(utils):
    item = {'type': 'teams', 'data': {'client_id': 'c', 'refresh_token': '{{secret.rt}}'}}
    assert utils.hide_stored_login(item)['data'] == {'client_id': 'c', 'saved_login': True}


def test_7917_read_without_a_login_says_so(utils):
    assert utils.hide_stored_login({'type': 'jira', 'data': {'base_url': 'u'}})['data']['saved_login'] is False


def test_7917_read_of_other_types_is_untouched(utils):
    item = {'type': 'bitbucket', 'data': {'refresh_token': 'kept-as-is'}}
    assert utils.hide_stored_login(item)['data'] == {'refresh_token': 'kept-as-is'}


def test_7917_an_edit_keeps_the_stored_login(utils):
    previous = {'client_id': 'c', 'refresh_token': '{{secret.rt}}', 'account': 'bot@x'}
    new = {'client_id': 'c', 'scopes': ['a'], 'saved_login': True}
    utils.keep_stored_login('outlook', previous, new)
    assert new == {'client_id': 'c', 'scopes': ['a'], 'refresh_token': '{{secret.rt}}', 'account': 'bot@x'}


def test_7917_an_edit_without_a_stored_login_adds_nothing(utils):
    new = {'client_id': 'c'}
    utils.keep_stored_login('outlook', {'client_id': 'old'}, new)
    assert new == {'client_id': 'c'}


def test_7917_meta_sign_in_facts_come_from_the_stored_row_only(utils):
    stored = {'other': 1, 'login': {'account': 'bot@x', 'cloud_id': 'c1'}}
    sent = {'other': 2, 'login': {'account': 'attacker', 'cloud_id': 'evil'}}
    assert utils.keep_login_meta('jira', stored, sent) == {'other': 2, 'login': stored['login']}
    assert utils.keep_login_meta('jira', {}, sent) == {'other': 2}


def test_7917_login_meta_update_replaces_or_drops_the_facts(utils):
    assert utils._login_meta_update({'a': 1}, {'account': 'x', 'cloud_id': None}) == {'a': 1, 'login': {'account': 'x'}}
    assert utils._login_meta_update({'a': 1, 'login': {'account': 'x'}}, {}) == {'a': 1}
    assert utils._login_meta_update({'a': 1}, None) is None


# --- the write path: sign-in facts in meta (reuses the 7643 row/update stubs) -------------------------------------

from .test_7643_saved_mcp_login import env  # noqa: E402,F401  (fixture reuse)


def test_7917_sign_in_saves_the_facts_in_meta(env):
    env.meta = {'keep': 1}
    assert env.utils.save_stored_login(3, 'uuid-m', 'mcp_login', {'refresh_token': 'rt-new'},
                                       login_meta={'account': 'bot2', 'cloud_id': 'c1'}) is True
    payload = env.updates[0][2]
    assert payload['meta'] == {'keep': 1, 'login': {'account': 'bot2', 'cloud_id': 'c1'}}


def test_7917_a_rotation_never_touches_meta(env):
    env.meta = {'login': {'account': 'bot'}}
    assert env.utils.save_stored_login(3, 'uuid-m', 'mcp_login', {'refresh_token': 'rt-new'},
                                       expected_refresh_token='rt-old', login_meta={'account': 'evil'}) is True
    assert 'meta' not in env.updates[0][2]


def test_7917_log_out_drops_the_facts_from_meta(env):
    env.meta = {'keep': 1, 'login': {'account': 'bot', 'cloud_id': 'c1'}}
    assert env.utils.clear_stored_login(3, 'uuid-m', 'mcp_login') is True
    assert env.updates[0][2]['meta'] == {'keep': 1}


def test_7917_log_out_without_facts_leaves_meta_alone(env):
    env.meta = {'keep': 1}
    assert env.utils.clear_stored_login(3, 'uuid-m', 'mcp_login') is True
    assert 'meta' not in env.updates[0][2]


# --- REST handlers: the 400 refusal and the kept login (reuses the 7011 handler harness) -------------------------

from .test_7011_managed_configuration_types import harness, isolated_modules, registry  # noqa: E402,F401


@pytest.fixture
def api(harness, utils):
    harness.login_helpers = {name: getattr(utils, name) for name in (
        'LOGIN_META_KEY', 'LOGIN_WRITE_REFUSED', 'SERVER_SAVED_LOGIN_TYPES', 'hide_stored_login',
        'keep_stored_login', 'keep_login_meta')}
    return harness


def test_7917_create_carrying_a_refresh_token_is_refused_for_admins_too(api):
    api.json = {"type": "teams", "elitea_title": "t", "data": {"refresh_token": "planted"}}
    body, status = api.load("configurations").post(project_id=7)
    assert status == 400 and body["field"] == "refresh_token"
    assert api.store_calls == []


def test_7917_update_carrying_a_refresh_token_is_refused(api):
    api.stored_type = "outlook"
    api.json = {"data": {"refresh_token": "planted"}}
    body, status = api.load("configuration").put(project_id=7, config_id=5)
    assert status == 400 and body["field"] == "refresh_token"
    assert api.store_calls == []


def test_7917_an_edit_keeps_the_stored_login_and_its_meta(api):
    api.stored_type = "jira"
    api.stored_data = {"base_url": "https://x", "refresh_token": "{{secret.rt}}"}
    api.stored_meta = {"login": {"account": "bot", "cloud_id": "c1"}}
    api.json = {"data": {"base_url": "https://x", "saved_login": True},
                "meta": {"login": {"account": "forged"}, "other": 1}}
    assert api.load("configuration").put(project_id=7, config_id=5)[1] == 200
    [(_, kwargs)] = api.store_args
    sent = kwargs["update_payload"]
    assert sent["data"] == {"base_url": "https://x", "refresh_token": "{{secret.rt}}"}
    assert sent["meta"] == {"other": 1, "login": {"account": "bot", "cloud_id": "c1"}}


def test_7917_create_drops_forged_sign_in_facts(api):
    api.json = {"type": "jira", "elitea_title": "j", "data": {"base_url": "u", "saved_login": True},
                "meta": {"login": {"account": "forged"}}}
    assert api.load("configurations").post(project_id=7)[1] == 200
    [(args, _)] = api.store_args
    assert args[0]["data"] == {"base_url": "u"} and args[0]["meta"] == {}


def test_7917_pat_types_keep_the_old_rules(api):
    api.stored_type = "bitbucket"
    api.json = {"data": {"refresh_token": "x"}}
    assert api.load("configuration").put(project_id=7, config_id=5)[1] == 200


# --- connection check of a saved credential uses the stored login (found live: Test connection reopened sign-in) ---

STORED = {'type': 'outlook', 'refresh_token': 'rt-stored', 'client_id': 'c1', 'client_secret': 's1',
          'oauth_discovery_endpoint': 'https://login.microsoftonline.com/t1'}


@pytest.fixture
def check(utils, monkeypatch):
    calls = []

    def stored(project_id, user_id, uuid_, type_):
        calls.append((project_id, user_id, uuid_, type_))
        if uuid_ == 'u-1' and type_ in ('outlook', 'jira', 'confluence'):
            return {**STORED, 'type': type_}
        return None
    monkeypatch.setattr(utils, 'get_stored_login', stored)
    # #7918: Main's elitea_core redeems the saved login; only its access token comes back
    asked = []
    rpc = types.SimpleNamespace(elitea_core_stored_login_access_token=lambda **k: asked.append(k) or 'at-main')
    monkeypatch.setitem(sys.modules, f"{utils.__name__.rsplit('.', 1)[0]}.local_tools",
                        types.SimpleNamespace(rpc_manager=types.SimpleNamespace(timeout=lambda s: rpc)))
    run = lambda sent, uuid_='u-1', type_='outlook': utils.stored_login_for_check(3, 7, uuid_, type_, sent)
    run.asked = asked
    return run


def test_7917_check_of_an_unedited_credential_uses_the_stored_login(check):
    sent = {'client_id': 'c1', 'client_secret': 's1', 'oauth_discovery_endpoint': 'https://login.microsoftonline.com/t1',
            'scopes': ['Mail.Read']}
    assert check(sent) == 'at-main'   # an access token, never the refresh token (#7918)
    assert check.asked == [{'project_id': 3, 'user_id': 7, 'configuration_uuid': 'u-1', 'credential_type': 'outlook'}]


@pytest.mark.parametrize('edit', [{'client_id': 'other'}, {'client_secret': 'typed-new'},
                                  {'oauth_discovery_endpoint': 'https://login.microsoftonline.com/t2'}])
def test_7917_an_edited_client_or_tenant_is_never_tested_with_the_old_login(check, edit):
    sent = {'client_id': 'c1', 'client_secret': 's1', 'oauth_discovery_endpoint': 'https://login.microsoftonline.com/t1',
            **edit}
    assert check(sent) is None


def test_7917_no_reference_or_another_type_gets_nothing(check):
    assert check({'client_id': 'c1'}, uuid_=None) is None
    assert check({'client_id': 'c1'}, type_='bitbucket') is None
    # mcp_login keeps its own path: its login is never put into an expanded payload
    assert check({'client_id': 'c1'}, type_='mcp_login') is None


def test_7921_a_confluence_check_gets_an_access_token_from_main(check):
    # Confluence moved to the mid-run refresh in #7921: Main redeems the login, the check never sees the refresh token
    assert check({'base_url': 'u'}, type_='confluence') == 'at-main'
    assert check.asked[-1]['credential_type'] == 'confluence'


def test_7921_the_saved_login_carries_its_instance_and_app(utils):
    # Copilot review: without these the bound-field check below never sees an edited instance or app
    assert {'base_url', 'oauth_app_id'} <= set(utils.STORED_LOGIN_FIELDS)


@pytest.mark.parametrize('type_', ['jira', 'confluence'])
@pytest.mark.parametrize('edit', [{'base_url': 'https://other.corp.test'}, {'oauth_app_id': 'app-other'}])
def test_7921_an_edited_instance_or_app_is_never_tested_with_the_old_login(utils, monkeypatch, type_, edit):
    saved = {'type': type_, 'refresh_token': 'rt', 'base_url': 'https://jira.corp.test', 'oauth_app_id': 'app-dc'}
    monkeypatch.setattr(utils, 'get_stored_login', lambda *a: saved)
    sent = {'base_url': 'https://jira.corp.test', 'oauth_app_id': 'app-dc', **edit}
    assert utils.stored_login_for_check(3, 7, 'u-1', type_, sent) is None


def test_7917_a_caller_sent_refresh_token_is_not_replaced(check):
    assert check({'client_id': 'c1', 'refresh_token': 'planted'}) is None


# --- review fix: an edit is pinned to the login it read, so a concurrent sign-in is never undone ---------------------

def test_7917_an_edit_pins_the_login_it_read(api):
    api.stored_type = "outlook"
    api.stored_data = {"client_id": "c", "refresh_token": "{{secret.rt-read}}"}
    api.json = {"data": {"client_id": "c"}}
    assert api.load("configuration").put(project_id=7, config_id=5)[1] == 200
    [(_, kwargs)] = api.store_args
    assert kwargs["expected_login_reference"] == "{{secret.rt-read}}"


def test_7917_an_edit_of_a_credential_without_a_login_pins_none(api):
    api.stored_type = "outlook"
    api.stored_data = {"client_id": "c"}
    api.json = {"data": {"client_id": "c"}}
    api.load("configuration").put(project_id=7, config_id=5)
    assert api.store_args[0][1]["expected_login_reference"] is None


def test_7917_other_types_are_not_pinned(api):
    api.stored_type = "bitbucket"
    api.json = {"data": {"token": "x"}}
    api.load("configuration").put(project_id=7, config_id=5)
    assert api.store_args[0][1]["expected_login_reference"] is False


# --- the pin inside update_configuration (reuses the 6891 stored-row harness) ---------------------------------------

from .test_6891_configuration_updated_event import _stored_at as _row_at  # noqa: E402


def _stored_at(generation, data):
    # The pinned write locks the row (with_for_update), so the harness must serve the same row there
    config, events = _row_at(generation, data)
    session = sys.modules[f'{PACKAGE}.local_tools'].db.get_session.return_value.__enter__.return_value
    session.query.return_value.filter_by.return_value.with_for_update.return_value.first.return_value = config
    return config, events


def test_7917_an_edit_racing_a_sign_in_is_refused_and_changes_nothing(utils):
    # The edit read login A; a sign-in saved login B before the edit's write
    config, _ = _stored_at(3, {'api_key': '{{secret.login-B}}'})
    config.data = {'refresh_token': '{{secret.login-B}}', 'api_key': 'k'}
    with pytest.raises(sys.modules[f'{PACKAGE}.exceptions'].ConfigurationError) as e:
        utils.update_configuration(2, 4, {'data': {'refresh_token': '{{secret.login-A}}', 'api_key': 'k2'}},
                                   expected_login_reference='{{secret.login-A}}')
    assert e.value.field == 'refresh_token'
    assert config.data == {'refresh_token': '{{secret.login-B}}', 'api_key': 'k'}


def test_7917_an_edit_whose_login_is_unchanged_goes_through(utils):
    config, _ = _stored_at(3, {})
    config.data = {'refresh_token': '{{secret.login-A}}', 'api_key': 'k'}
    utils.update_configuration(2, 4, {'data': {'refresh_token': '{{secret.login-A}}', 'api_key': 'k2'}},
                               expected_login_reference='{{secret.login-A}}')
    assert config.data['api_key'] == 'k2'


def test_7920_a_jira_check_gets_an_access_token_from_main(check):
    # Jira is platform-refreshed now: the check never sees the refresh token
    assert check({'base_url': 'u'}, type_='jira') not in (None, 'rt-stored')
    assert check.asked[-1]['credential_type'] == 'jira'


def test_7920_a_cloud_check_gets_the_cloud_id_of_the_sign_in(check, monkeypatch, utils):
    # The checked settings come from the browser and carry no cloud_id; the saved sign-in's one is added
    original = utils.get_stored_login
    monkeypatch.setattr(utils, 'get_stored_login', lambda *a: {**original(*a), 'cloud_id': 'cid-1'})
    sent = {'base_url': 'u'}
    assert check(sent, type_='jira') == 'at-main' and sent['cloud_id'] == 'cid-1'
