"""#7923: Sign in with GitHub - github.com and GitHub Enterprise Server apps serve the GitHub credential.

Scenario context: github.com tokens are only valid at api.github.com, so a github.com app pins the credential's
base URL there; an Enterprise Server app signs in at its own instance and the base URL must be <instance>/api/v3.
GitHub answers a revoked refresh token with HTTP 200 + `bad_refresh_token`, so both providers list it as expired.
"""
import importlib.util
import pathlib
import sys

import pytest

_spec = importlib.util.spec_from_file_location('_t7914', pathlib.Path(__file__).with_name('test_7914_oauth_providers.py'))
_t7914 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_t7914)
_set_apps, _values, modules = _t7914._set_apps, _t7914._values, _t7914.modules

def _pd():
    return sys.modules['configurations_oauth_app_test.models.pd.oauth_app']


GH_APP = {'label': 'GitHub', 'provider': 'github', 'client_id': 'Iv1.x', 'client_secret': '{{secret.app}}',
          'enabled': True, 'allowed_project_ids': [1]}
GHES_APP = {'label': 'Corp GHE', 'provider': 'github_enterprise', 'client_id': 'Iv1.y',
            'client_secret': '{{secret.app}}', 'instance_url': 'https://ghe.corp.test', 'enabled': True,
            'allowed_project_ids': [1]}


def test_github_providers_serve_the_github_credential(modules):
    pd = _pd()
    assert pd.CREDENTIAL_PROVIDERS['github'] == ('github', 'github_enterprise', 'github_app', 'github_enterprise_app')
    assert 'github' in pd.PAT_CAPABLE_TYPES
    for provider in pd.GITHUB_PROVIDERS:
        p = pd.OAUTH_PROVIDERS[provider]
        assert p.rotates_refresh_token and 'bad_refresh_token' in p.expired_errors
        assert 'incorrect_client_credentials' in p.expired_errors and p.account_lookup == 'github_user'


def test_github_com_endpoints_are_fixed_and_enterprise_uses_its_instance(modules):
    gh = modules.apps.validated_app_data(_values(provider='github'))
    assert _pd().token_endpoint(gh) == 'https://github.com/login/oauth/access_token'
    assert _pd().authorize_endpoint(gh) == 'https://github.com/login/oauth/authorize'
    ghes = modules.apps.validated_app_data(_values(provider='github_enterprise', instance_url='https://GHE.corp.test/'))
    assert _pd().pinned_token_endpoint(ghes) == 'https://ghe.corp.test/login/oauth/access_token'
    with pytest.raises(Exception):
        modules.apps.validated_app_data(_values(provider='github_enterprise'))


@pytest.mark.parametrize('base_url,ok', [
    ('https://api.github.com', True), ('https://api.github.com/', True),
    ('https://evil.test', False), ('https://ghe.corp.test/api/v3', False),
])
def test_github_com_credential_must_use_api_github_com(modules, monkeypatch, base_url, ok):
    _set_apps(modules, monkeypatch, GH_APP)
    monkeypatch.setattr(modules.apps, '_load_app', lambda app_id, fresh=False: modules.apps._public_apps()[0])
    data = {'oauth_app_id': 'uuid-GitHub', 'base_url': base_url}
    if ok:
        modules.apps.strip_app_client_fields('github', data, 5)
    else:
        with pytest.raises(modules.error, match='base URL'):
            modules.apps.strip_app_client_fields('github', data, 5)


@pytest.mark.parametrize('base_url,ok', [
    ('https://ghe.corp.test/api/v3', True), ('https://api.github.com', False), ('https://other.test/api/v3', False),
    # review: sign-in looks the account up at <instance>/api/v3, so the toolkit must use exactly that
    ('https://ghe.corp.test', False), ('https://ghe.corp.test/org/repo', False),
])
def test_enterprise_credential_must_be_under_its_instance(modules, monkeypatch, base_url, ok):
    _set_apps(modules, monkeypatch, GHES_APP)
    monkeypatch.setattr(modules.apps, '_load_app', lambda app_id, fresh=False: modules.apps._public_apps()[0])
    data = {'oauth_app_id': 'uuid-Corp GHE', 'base_url': base_url}
    if ok:
        modules.apps.strip_app_client_fields('github', data, 5)
    else:
        with pytest.raises(modules.error):
            modules.apps.strip_app_client_fields('github', data, 5)


def test_enterprise_blank_base_url_is_set_to_the_api_base(modules, monkeypatch):
    _set_apps(modules, monkeypatch, GHES_APP)
    monkeypatch.setattr(modules.apps, '_load_app', lambda app_id, fresh=False: modules.apps._public_apps()[0])
    data = {'oauth_app_id': 'uuid-Corp GHE', 'base_url': ''}
    modules.apps.strip_app_client_fields('github', data, 5)
    assert data['base_url'] == 'https://ghe.corp.test/api/v3'


def test_a_pat_github_credential_is_untouched(modules, monkeypatch):
    _set_apps(modules, monkeypatch, GH_APP)
    data = {'access_token': 'ghp_x', 'base_url': 'https://ghe.corp.test/api/v3'}
    modules.apps.strip_app_client_fields('github', data, 5)
    assert data == {'access_token': 'ghp_x', 'base_url': 'https://ghe.corp.test/api/v3'}


# --- review round 1 + D12 rework: OAuth App primary (user scopes), GitHub App option (no scopes) ---------------

GH_GITHUB_APP = {**GH_APP, 'label': 'GitHub App', 'provider': 'github_app'}


def test_github_app_option_asks_only_offline_access_and_the_account_picker(modules):
    for provider in ('github_app', 'github_enterprise_app'):
        p = _pd().OAUTH_PROVIDERS[provider]
        assert p.refresh_scope == 'offline_access' and p.authorize_params == {'prompt': 'select_account'}
        # review: an app with token expiry off returns no refresh token, which is kept as a non-expiring login
        assert p.uses_scopes is False and p.refresh_optional is True and p.supports_check_connection
    app = {**GH_GITHUB_APP, 'auto_refresh_token': True}
    assert modules.apps.consent_scopes(app, 'github') == ['offline_access']
    # No access-token-only mode for GitHub Apps: the old off switch still asks for offline_access
    assert modules.apps.consent_scopes({**app, 'auto_refresh_token': False}, 'github') == ['offline_access']


def test_oauth_app_is_primary_with_user_scopes_and_optional_refresh(modules):
    for provider in ('github', 'github_enterprise'):
        p = _pd().OAUTH_PROVIDERS[provider]
        assert p.uses_scopes and p.refresh_optional and not p.refresh_scope and 'OAuth App' in p.label
    # An app saved without scopes gets the schema defaults
    data = modules.apps.validated_app_data(_values(provider='github'))
    assert data['scopes'] == {'github': ['repo', 'read:org', 'read:user']}
    assert modules.apps.consent_scopes({**GH_APP, 'scopes': data['scopes']}, 'github') == [
        'repo', 'read:org', 'read:user']


def test_typed_scopes_are_dropped_for_github_apps(modules):
    data = modules.apps.validated_app_data(_values(provider='github_app', scopes={'github': ['repo', 'user']}))
    assert data['scopes'] == {}


@pytest.mark.parametrize('base_url,ok', [('https://api.github.com', True), ('https://ghe.corp.test/api/v3', False)])
def test_github_app_option_also_pins_api_github_com(modules, monkeypatch, base_url, ok):
    _set_apps(modules, monkeypatch, GH_GITHUB_APP)
    monkeypatch.setattr(modules.apps, '_load_app', lambda app_id, fresh=False: modules.apps._public_apps()[0])
    data = {'oauth_app_id': 'uuid-GitHub App', 'base_url': base_url}
    if ok:
        modules.apps.strip_app_client_fields('github', data, 5)
    else:
        with pytest.raises(modules.error, match='base URL'):
            modules.apps.strip_app_client_fields('github', data, 5)


class _Reply:
    def __init__(self, body, status=200):
        self.body, self.status_code = body, status

    def json(self):
        return self.body


@pytest.mark.parametrize('error,success', [
    ('bad_verification_code', True), ('incorrect_client_credentials', False), (None, False),
])
def test_github_app_check_reads_the_dummy_code_answer(modules, monkeypatch, error, success):
    import types as _types
    sent = []
    fake = _types.ModuleType('requests')
    fake.post = lambda url, **kw: (sent.append((url, kw)), _Reply({'error': error} if error else {}))[1]
    monkeypatch.setitem(sys.modules, 'requests', fake)
    monkeypatch.setattr(modules.apps, 'VaultClient', lambda pid: _types.SimpleNamespace(unsecret=lambda v: 'sec'))
    monkeypatch.setattr(modules.apps, 'get_public_project_id', lambda: 1)
    result = modules.apps.check_app_connection({**GH_APP, 'client_secret': '{{secret.app}}'})
    assert result['success'] is success
    assert sent[0][0] == 'https://github.com/login/oauth/access_token' and sent[0][1]['allow_redirects'] is False
