"""#7924: Sign in with GitLab - gitlab.com and self-managed apps serve the GitLab credential.

Scenario context (measured 2026-12-21 on gitlab.com and CE 19.7): access tokens last 2 h, every refresh rotates
the refresh token and revokes the old access and refresh tokens at once. A dummy-code token request answers
400 invalid_grant for a good client and 401 invalid_client for a bad one, so the app check is possible.
The credential's `url` is the GitLab web address: a gitlab.com app pins it to https://gitlab.com, a
self-managed app to its instance_url (blank is filled in).
"""
import importlib.util
import pathlib
import sys
import types

import pytest

_spec = importlib.util.spec_from_file_location('_t7914', pathlib.Path(__file__).with_name('test_7914_oauth_providers.py'))
_t7914 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_t7914)
_set_apps, _values, modules = _t7914._set_apps, _t7914._values, _t7914.modules


def _pd():
    return sys.modules['configurations_oauth_app_test.models.pd.oauth_app']


GL_APP = {'label': 'GitLab', 'provider': 'gitlab', 'client_id': 'gl', 'client_secret': '{{secret.app}}',
          'enabled': True, 'allowed_project_ids': [1]}
SM_APP = {'label': 'Corp GitLab', 'provider': 'gitlab_self_managed', 'client_id': 'sm',
          'client_secret': '{{secret.app}}', 'instance_url': 'https://gitlab.corp.test', 'enabled': True,
          'allowed_project_ids': [1]}


def test_gitlab_providers_serve_the_gitlab_credential(modules):
    pd = _pd()
    assert pd.CREDENTIAL_PROVIDERS['gitlab'] == ('gitlab', 'gitlab_self_managed')
    assert 'gitlab' in pd.PAT_CAPABLE_TYPES
    for provider in pd.GITLAB_PROVIDERS:
        p = pd.OAUTH_PROVIDERS[provider]
        assert p.rotates_refresh_token and 'invalid_grant' in p.expired_errors
        assert p.supports_pkce and not p.refresh_optional and p.account_lookup == 'gitlab_user'


def test_gitlab_com_endpoints_are_fixed_and_self_managed_uses_its_instance(modules):
    gl = modules.apps.validated_app_data(_values(provider='gitlab'))
    assert _pd().token_endpoint(gl) == 'https://gitlab.com/oauth/token'
    assert _pd().authorize_endpoint(gl) == 'https://gitlab.com/oauth/authorize'
    sm = modules.apps.validated_app_data(_values(provider='gitlab_self_managed', instance_url='https://GitLab.corp.test/'))
    assert _pd().pinned_token_endpoint(sm) == 'https://gitlab.corp.test/oauth/token'
    with pytest.raises(Exception):
        modules.apps.validated_app_data(_values(provider='gitlab_self_managed'))


@pytest.mark.parametrize('app,url,ok', [
    (GL_APP, 'https://gitlab.com', True), (GL_APP, 'https://gitlab.com/', True), (GL_APP, 'https://evil.test', False),
    (SM_APP, 'https://gitlab.corp.test', True), (SM_APP, 'https://gitlab.com', False),
    (SM_APP, 'https://gitlab.corp.test/group/repo', False),
])
def test_credential_url_must_match_the_app(modules, monkeypatch, app, url, ok):
    _set_apps(modules, monkeypatch, app)
    monkeypatch.setattr(modules.apps, '_load_app', lambda app_id, fresh=False: modules.apps._public_apps()[0])
    data = {'oauth_app_id': f"uuid-{app['label']}", 'url': url}
    if ok:
        modules.apps.strip_app_client_fields('gitlab', data, 5)
    else:
        with pytest.raises(modules.error, match='GitLab URL'):
            modules.apps.strip_app_client_fields('gitlab', data, 5)


@pytest.mark.parametrize('app,expected', [(GL_APP, 'https://gitlab.com'), (SM_APP, 'https://gitlab.corp.test')])
def test_blank_url_takes_the_apps_address(modules, monkeypatch, app, expected):
    _set_apps(modules, monkeypatch, app)
    monkeypatch.setattr(modules.apps, '_load_app', lambda app_id, fresh=False: modules.apps._public_apps()[0])
    data = {'oauth_app_id': f"uuid-{app['label']}", 'url': ''}
    modules.apps.strip_app_client_fields('gitlab', data, 5)
    assert data['url'] == expected


def test_scopes_default_to_api_and_read_user(modules, monkeypatch):
    catalog = {p['id']: p for p in modules.apps.oauth_provider_catalog()}
    gitlab_type = next(t for t in catalog['gitlab']['credential_types'] if t['type'] == 'gitlab')
    assert gitlab_type['default_scopes'] == ['api', 'read_user']


class _Reply:
    def __init__(self, body, status):
        self.body, self.status_code = body, status

    def json(self):
        return self.body


@pytest.mark.parametrize('reply,success', [
    (({'error': 'invalid_grant'}, 400), True), (({'error': 'invalid_client'}, 401), False), (({}, 500), False),
])
def test_app_check_reads_the_dummy_code_answer(modules, monkeypatch, reply, success):
    sent = []
    fake = types.ModuleType('requests')
    fake.post = lambda url, **kw: (sent.append((url, kw)), _Reply(*reply))[1]
    monkeypatch.setitem(sys.modules, 'requests', fake)
    monkeypatch.setattr(modules.apps, 'VaultClient', lambda pid: types.SimpleNamespace(unsecret=lambda v: 'sec'))
    monkeypatch.setattr(modules.apps, 'get_public_project_id', lambda: 1)
    result = modules.apps.check_app_connection(dict(SM_APP))
    assert result['success'] is success
    assert sent[0][0] == 'https://gitlab.corp.test/oauth/token' and sent[0][1]['allow_redirects'] is False
    assert sent[0][1]['data']['client_secret'] == 'sec'
