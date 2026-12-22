"""#7643: server-side save / clear of a credential's saved login (configurations/utils.py).

Only login fields are written; the rotation write-back is skipped when the login was re-done or
cleared meanwhile; a concurrent edit (generation mismatch) is a soft False; log out drops the token,
the account and a DCR client (useless without the login), and purges the replaced vault secrets.
"""
import pytest

from .test_6891_configuration_updated_event import PACKAGE, utils  # noqa: F401  (fixture reuse)

import sys


@pytest.fixture
def env(utils, monkeypatch):
    state = type('S', (), {})()
    state.rows = {'uuid-m': (9, 4, {'url': 'https://mcp', 'refresh_token': '{{secret.rt}}', 'client_id': 'c',
                                    'used_dcr': True, 'account': 'bot'})}
    state.updates, state.purged, state.vault = [], [], {'{{secret.rt}}': 'rt-old'}
    state.conflict = False
    monkeypatch.setattr(utils, '_find_login_configuration',
                        lambda project_id, uuid_, type_: (lambda r: (r[0], r[1], dict(r[2])) if r else None)(
                            state.rows.get(uuid_)) if type_ == 'mcp_login' else None)

    state.kept = []
    state.meta = {}
    monkeypatch.setattr(utils, '_read_meta', lambda project_id, config_id: dict(state.meta))

    def update(project_id, config_id, payload, expected_generation=None, keep_generation=False,
               expected_refresh_token=None):
        if state.conflict:
            raise sys.modules[f'{PACKAGE}.exceptions'].ConfigurationError('generation', 'modified')
        state.updates.append((project_id, config_id, payload, expected_generation))
        state.kept.append(keep_generation)
        state.pinned = expected_refresh_token
    monkeypatch.setattr(utils, 'update_configuration', update)
    monkeypatch.setattr(utils, 'purge_secrets', lambda project_id, secrets_to_delete: state.purged.append(
        set(secrets_to_delete)))

    class Vault:
        def __init__(self, project_id):
            pass

        def unsecret(self, data):
            return {k: state.vault.get(v, v) for k, v in data.items()}
    monkeypatch.setattr(utils, 'VaultClient', Vault)
    state.utils = utils
    return state


def test_7643_save_writes_only_login_fields_with_generation_guard(env):
    assert env.utils.save_stored_login(3, 'uuid-m', 'mcp_login', {
        'refresh_token': 'rt-new', 'account': 'bot2', 'url': 'https://evil', 'client_secret': None}) is True

    [(project_id, config_id, payload, generation)] = env.updates
    assert (project_id, config_id, generation) == (3, 9, 4)
    assert payload['data'] == {'url': 'https://mcp', 'refresh_token': 'rt-new', 'client_id': 'c',
                               'used_dcr': True, 'account': 'bot2'}
    assert env.purged == [{'{{secret.rt}}'}]


def test_7643_rotation_write_back_skipped_when_login_changed(env):
    assert env.utils.save_stored_login(3, 'uuid-m', 'mcp_login', {'refresh_token': 'rt-new'},
                                       expected_refresh_token='rt-someone-else-saw') is False
    assert env.updates == []


def test_7643_rotation_write_back_when_login_unchanged(env):
    assert env.utils.save_stored_login(3, 'uuid-m', 'mcp_login', {'refresh_token': 'rt-new'},
                                       expected_refresh_token='rt-old') is True
    assert env.updates[0][2]['data']['refresh_token'] == 'rt-new'


def test_7643_concurrent_edit_is_a_soft_false(env):
    env.conflict = True
    assert env.utils.save_stored_login(3, 'uuid-m', 'mcp_login', {'refresh_token': 'x'}) is False


@pytest.mark.parametrize('uuid_, type_', [('uuid-x', 'mcp_login'), ('uuid-m', 'outlook')])
def test_7643_unknown_or_other_type_is_not_written(env, uuid_, type_):
    assert env.utils.save_stored_login(3, uuid_, type_, {'refresh_token': 'x'}) is False
    assert env.utils.clear_stored_login(3, uuid_, type_) is False
    assert env.updates == []


def test_7643_log_out_drops_token_account_and_dcr_client(env):
    assert env.utils.clear_stored_login(3, 'uuid-m', 'mcp_login') is True
    assert env.updates[0][2]['data'] == {'url': 'https://mcp'}
    assert env.purged == [{'{{secret.rt}}'}]


def test_7643_log_out_keeps_a_configured_client(env):
    env.rows['uuid-m'][2].pop('used_dcr')
    env.utils.clear_stored_login(3, 'uuid-m', 'mcp_login')
    assert env.updates[0][2]['data'] == {'url': 'https://mcp', 'client_id': 'c'}


def test_7643_stored_login_fields_cover_mcp(env):
    assert {'token_endpoint', 'resource', 'used_dcr', 'account'} <= set(env.utils.STORED_LOGIN_FIELDS)


# --- code-review fixes -------------------------------------------------------------------------------------------

def test_7643_server_side_save_refuses_other_types(env, monkeypatch):
    monkeypatch.setattr(env.utils, '_find_login_configuration', lambda *a: (1, 1, {'refresh_token': 'x'}))
    # #7917 widened the server-saved types to every OAuth sign-in type; a PAT-only type stays refused
    assert env.utils.save_stored_login(3, 'uuid-o', 'bitbucket', {'refresh_token': 'y', 'url': 'z'}) is False
    assert env.updates == []


def test_7643_rotation_writes_only_the_refresh_token_for_any_type(env, monkeypatch):
    monkeypatch.setattr(env.utils, '_find_login_configuration',
                        lambda *a: (1, 2, {'refresh_token': '{{secret.rt}}', 'client_id': 'c'}))
    assert env.utils.save_stored_login(3, 'uuid-o', 'outlook', {'refresh_token': 'rt-new', 'client_id': 'evil'},
                                       expected_refresh_token='rt-old') is True
    assert env.updates[0][2]['data'] == {'refresh_token': 'rt-new', 'client_id': 'c'}


def test_7643_log_out_retries_once_after_a_concurrent_rotation(env):
    calls = []
    original = env.utils.update_configuration

    def flaky(project_id, config_id, payload, expected_generation=None, **_):
        calls.append(expected_generation)
        if len(calls) == 1:
            raise sys.modules[f'{PACKAGE}.exceptions'].ConfigurationError('generation', 'modified')
        env.updates.append((project_id, config_id, payload, expected_generation))
    env.utils.update_configuration = flaky
    try:
        assert env.utils.clear_stored_login(3, 'uuid-m', 'mcp_login') is True
    finally:
        env.utils.update_configuration = original
    assert len(calls) == 2


def test_7643_log_out_gives_up_after_a_second_conflict(env):
    env.conflict = True
    assert env.utils.clear_stored_login(3, 'uuid-m', 'mcp_login') is False


def test_7643_expansion_never_carries_the_saved_login_secrets(env, monkeypatch):
    class Cfg:
        type, project_id, uuid, generation, elitea_title = 'mcp_login', 3, 'uuid-m', 4, 'bot'
        data = {'url': 'https://mcp', 'refresh_token': '{{secret.rt}}', 'client_secret': '{{secret.cs}}'}
    payload = {}
    monkeypatch.setattr(env.utils, 'resolve_on_use', lambda *a: None)
    monkeypatch.setattr(env.utils, 'apply_oauth_app', lambda *a: None)
    env.utils._merge_configuration(payload, Cfg, public_project_id=1, current_project_id=3, unsecret=True)

    assert 'refresh_token' not in payload and 'client_secret' not in payload
    assert payload['saved_login'] is True and payload['url'] == 'https://mcp'


# --- #7915: a token rotation is login state, not a change an approval covers ---------------------------------------

def test_7915_a_rotation_keeps_the_generation(env):
    assert env.utils.save_stored_login(3, 'uuid-m', 'mcp_login', {'refresh_token': 'rt-new'},
                                       expected_refresh_token='rt-old') is True
    assert env.kept == [True]


def test_7915_a_login_save_still_bumps_the_generation(env):
    # a person's sign-in (no expected token) is a new login: it changes what the credential is, so it counts
    assert env.utils.save_stored_login(3, 'uuid-m', 'mcp_login', {'refresh_token': 'rt-new'}) is True
    assert env.kept == [False]


def test_7915_clearing_a_login_still_bumps_the_generation(env):
    assert env.utils.clear_stored_login(3, 'uuid-m', 'mcp_login') is True
    assert env.kept == [False]


def test_7915_a_dead_token_clear_pinned_to_itself_is_not_a_rotation(env):
    # the expired-login clear pins the old token but writes None: that removes the login, so it counts
    assert env.utils.save_stored_login(3, 'uuid-m', 'mcp_login', {'refresh_token': None},
                                       expected_refresh_token='rt-old') is True
    assert env.kept == [False]


def test_7915_the_token_pin_travels_with_the_write(env):
    # the check must be made by the write itself, under its lock: save_stored_login only passes the pin on
    env.utils.save_stored_login(3, 'uuid-m', 'mcp_login', {'refresh_token': 'rt-new'}, expected_refresh_token='rt-old')
    assert env.pinned == 'rt-old'


def test_7915_a_write_refused_for_a_changed_token_is_a_soft_false(env):
    env.conflict = False

    def refuse(*args, **kwargs):
        raise sys.modules[f'{PACKAGE}.exceptions'].ConfigurationError('refresh_token', 'changed')
    env.utils.update_configuration = refuse
    assert env.utils.save_stored_login(3, 'uuid-m', 'mcp_login', {'refresh_token': None},
                                       expected_refresh_token='rt-old') is False



# --- #7915 review follow-up: log out is pinned to the token it read ----------------------------------------------

def test_7915_log_out_pins_the_token_it_read(env):
    assert env.utils.clear_stored_login(3, 'uuid-m', 'mcp_login') is True
    assert env.pinned == 'rt-old'      # the vault value of {{secret.rt}}, compared inside the write


def test_7915_log_out_after_a_rotation_retries_and_purges_the_rotated_token(env, monkeypatch):
    # The first read saw token A; a rotation then stored B with the generation unchanged. The pinned write refuses,
    # the retry reads the fresh row and logs out B, so the purged secret is B's, not A's (A is already gone).
    rows = iter([(9, 4, {'url': 'https://mcp', 'refresh_token': '{{secret.rt}}'}),
                 (9, 4, {'url': 'https://mcp', 'refresh_token': '{{secret.rt-b}}'})])
    monkeypatch.setattr(env.utils, '_find_login_configuration', lambda *a: next(rows))
    env.vault['{{secret.rt-b}}'] = 'rt-b'
    pins = []

    def write(project_id, config_id, payload, expected_generation=None, keep_generation=False,
              expected_refresh_token=None):
        pins.append(expected_refresh_token)
        if expected_refresh_token != 'rt-b':      # the row now holds B
            raise sys.modules[f'{PACKAGE}.exceptions'].ConfigurationError('refresh_token', 'changed')
        env.updates.append((project_id, config_id, payload, expected_generation))
    monkeypatch.setattr(env.utils, 'update_configuration', write)

    assert env.utils.clear_stored_login(3, 'uuid-m', 'mcp_login') is True
    assert pins == ['rt-old', 'rt-b']
    assert env.updates[-1][2]['data'] == {'url': 'https://mcp'}
    assert env.purged == [{'{{secret.rt-b}}'}]


def test_7915_log_out_with_no_stored_token_is_not_pinned(env, monkeypatch):
    monkeypatch.setattr(env.utils, '_find_login_configuration', lambda *a: (9, 4, {'url': 'https://mcp'}))
    assert env.utils.clear_stored_login(3, 'uuid-m', 'mcp_login') is True
    assert env.pinned is None


def test_7915_a_rotation_that_also_carries_pinned_fields_writes_only_the_token(env, monkeypatch):
    # Review question: could a rotation keep the generation while changing what the approval pins? No: a rotation call
    # is narrowed to the refresh token before anything is written, so the other fields never reach the write.
    monkeypatch.setattr(env.utils, '_find_login_configuration', lambda *a: (
        9, 4, {'refresh_token': '{{secret.rt}}', 'client_id': 'c', 'token_endpoint': 'https://idp/token',
               'scopes': ['read'], 'resource': 'r'}))
    assert env.utils.save_stored_login(3, 'uuid-m', 'mcp_login', {
        'refresh_token': 'rt-new', 'client_id': 'evil', 'client_secret': 'evil', 'token_endpoint': 'https://evil/t',
        'scopes': ['admin'], 'resource': 'evil'}, expected_refresh_token='rt-old') is True

    [(_, _, payload, _)] = env.updates
    assert payload['data'] == {'refresh_token': 'rt-new', 'client_id': 'c', 'token_endpoint': 'https://idp/token',
                               'scopes': ['read'], 'resource': 'r'}
    assert env.kept == [True]


# --- #7918: the Microsoft toolkits and Dataverse no longer refresh in the SDK, so their login stays in Main ---------

@pytest.mark.parametrize('config_type', ['outlook', 'teams', 'sharepoint', 'ms_graph', 'dataverse', 'jira'])
def test_7918_expansion_drops_the_microsoft_login_secrets(env, monkeypatch, config_type):
    class Cfg:
        type, project_id, uuid, generation, elitea_title = config_type, 3, 'uuid-o', 2, 'mail'
        data = {'client_id': 'c', 'refresh_token': '{{secret.rt}}', 'client_secret': '{{secret.cs}}'}
    payload = {}
    monkeypatch.setattr(env.utils, 'resolve_on_use', lambda *a: None)
    monkeypatch.setattr(env.utils, 'apply_oauth_app', lambda *a: None)
    env.utils._merge_configuration(payload, Cfg, public_project_id=1, current_project_id=3, unsecret=True)

    assert 'refresh_token' not in payload and 'client_secret' not in payload
    assert payload['saved_login'] is True and payload['client_id'] == 'c'


@pytest.mark.parametrize('config_type', ['outlook', 'dataverse'])
def test_7918_a_custom_app_with_no_saved_login_keeps_its_secret(env, monkeypatch, config_type):
    # A browser-token run of a Custom app still needs its own client secret
    class Cfg:
        type, project_id, uuid, generation, elitea_title = config_type, 3, 'uuid-o', 2, 'mail'
        data = {'client_id': 'c', 'client_secret': 'cs'}
    payload = {}
    monkeypatch.setattr(env.utils, 'resolve_on_use', lambda *a: None)
    monkeypatch.setattr(env.utils, 'apply_oauth_app', lambda *a: None)
    env.utils._merge_configuration(payload, Cfg, public_project_id=1, current_project_id=3, unsecret=True)
    assert payload['saved_login'] is False and payload['client_secret'] == 'cs'


def test_7921_confluence_expansion_hides_its_login(env, monkeypatch):
    # Confluence joined the platform-refreshed types in #7921: the run sees saved_login and cloud_id, never the token
    class Cfg:
        type, project_id, uuid, generation, elitea_title = 'confluence', 3, 'uuid-c', 2, 'wiki'
        data = {'base_url': 'https://x.atlassian.net', 'oauth_app_id': 'a', 'refresh_token': 'rt', 'client_secret': 'cs'}
        meta = {'login': {'cloud_id': 'cid-1', 'account': 'me@x'}}
    payload = {}
    monkeypatch.setattr(env.utils, 'resolve_on_use', lambda *a: None)
    monkeypatch.setattr(env.utils, 'apply_oauth_app', lambda *a: None)
    env.utils._merge_configuration(payload, Cfg, public_project_id=1, current_project_id=3, unsecret=True)
    assert payload['saved_login'] is True and payload['cloud_id'] == 'cid-1'
    assert 'refresh_token' not in payload and 'client_secret' not in payload


def test_7920_jira_expansion_carries_the_cloud_id_of_its_sign_in(env, monkeypatch):
    # The Cloud API base needs cloud_id; it lives in meta.login, written by the sign-in only
    class Cfg:
        type, project_id, uuid, generation, elitea_title = 'jira', 3, 'uuid-j', 2, 'jira'
        data = {'base_url': 'https://x.atlassian.net', 'oauth_app_id': 'a', 'refresh_token': 'rt'}
        meta = {'login': {'cloud_id': 'cid-1', 'account': 'me@x'}}
    payload = {}
    monkeypatch.setattr(env.utils, 'resolve_on_use', lambda *a: None)
    monkeypatch.setattr(env.utils, 'apply_oauth_app', lambda *a: None)
    env.utils._merge_configuration(payload, Cfg, public_project_id=1, current_project_id=3, unsecret=True)
    assert payload['cloud_id'] == 'cid-1' and payload['saved_login'] is True
    assert 'refresh_token' not in payload and 'account' not in payload


def test_7920_no_saved_login_no_cloud_id(env, monkeypatch):
    # A stale meta without a login must not point the toolkit at a Cloud site
    class Cfg:
        type, project_id, uuid, generation, elitea_title = 'jira', 3, 'uuid-j', 2, 'jira'
        data = {'base_url': 'https://x.atlassian.net', 'token': 'pat'}
        meta = {'login': {'cloud_id': 'cid-1'}}
    payload = {}
    monkeypatch.setattr(env.utils, 'resolve_on_use', lambda *a: None)
    monkeypatch.setattr(env.utils, 'apply_oauth_app', lambda *a: None)
    env.utils._merge_configuration(payload, Cfg, public_project_id=1, current_project_id=3, unsecret=True)
    assert 'cloud_id' not in payload and payload['token'] == 'pat'
