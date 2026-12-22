"""#7925: Sign in with Bitbucket - a Bitbucket Cloud app or an Atlassian Data Center app serves the credential.

Scenario context (measured 2026-12-22): Cloud access tokens last 2 h, refresh tokens rotate, and a dead refresh
token is answered with 400 invalid_request. A dummy-code token request answers invalid_grant for a good client
and unauthorized_client for a wrong secret, so the Cloud app check is possible; Data Center 9.4 answers the same
for both, so it has none. Cloud accepts signed-in calls only on api.bitbucket.org.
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

CLOUD = {'label': 'BB', 'provider': 'bitbucket_cloud', 'client_id': 'bb', 'client_secret': '{{secret.app}}',
         'enabled': True, 'allowed_project_ids': [1]}
DC = {'label': 'Corp BB', 'provider': 'atlassian_dc', 'client_id': 'dc', 'client_secret': '{{secret.app}}',
      'instance_url': 'https://bitbucket.corp.test', 'enabled': True, 'allowed_project_ids': [1]}
DC_BB = {**DC, 'credential_types': ['bitbucket']}
API = 'https://api.bitbucket.org'


def _pd():
    return sys.modules['configurations_oauth_app_test.models.pd.oauth_app']


def test_cloud_and_data_center_apps_serve_the_credential(modules):
    pd = _pd()
    assert pd.CREDENTIAL_PROVIDERS['bitbucket'] == ('bitbucket_cloud', 'atlassian_dc')
    assert 'bitbucket' in pd.PAT_CAPABLE_TYPES
    cloud = pd.OAUTH_PROVIDERS['bitbucket_cloud']
    assert cloud.rotates_refresh_token and 'invalid_request' in cloud.expired_errors and not cloud.uses_scopes


def test_cloud_endpoints_are_fixed_and_no_scope_is_kept(modules):
    app = modules.apps.validated_app_data(_values(provider='bitbucket_cloud'))
    assert _pd().pinned_token_endpoint(app) == 'https://bitbucket.org/site/oauth2/access_token'
    assert _pd().authorize_endpoint(app) == 'https://bitbucket.org/site/oauth2/authorize'
    assert modules.apps.consent_scopes(app, 'bitbucket') == []


def test_a_data_center_app_serves_bitbucket_only_when_switched_on(modules):
    # Apps saved before #7925 have no type list: a Jira app must not become a Bitbucket app by itself
    assert not _pd().serves(dict(DC), 'bitbucket')
    assert _pd().serves(dict(DC), 'jira')
    assert _pd().serves({**DC, 'credential_types': ['bitbucket']}, 'bitbucket')


def test_data_center_scopes_are_bitbuckets_own(modules):
    assert modules.apps.consent_scopes(dict(DC), 'bitbucket') == ['REPO_WRITE']
    assert modules.apps.consent_scopes(dict(DC), 'jira') == ['WRITE']


@pytest.mark.parametrize('app,url,saved', [
    (CLOUD, '', API), (CLOUD, API, API), (CLOUD, 'https://bitbucket.org/', API),
    (CLOUD, 'https://bitbucket.corp.test', None), (CLOUD, 'https://bitbucket.org.evil.test', None),
    (CLOUD, 'http://api.bitbucket.org', None),
    (DC_BB, '', DC['instance_url']), (DC_BB, 'https://Bitbucket.corp.test/', DC['instance_url']),
    (DC_BB, API, None), (DC_BB, 'https://bitbucket.corp.test/projects/X', None),
])
def test_the_credential_url_is_the_apps_own_address(modules, monkeypatch, app, url, saved):
    _set_apps(modules, monkeypatch, app)
    monkeypatch.setattr(modules.apps, '_load_app', lambda app_id, fresh=False: modules.apps._public_apps()[0])
    data = {'oauth_app_id': f"uuid-{app['label']}", 'url': url}
    if saved is None:
        with pytest.raises(modules.error, match='Bitbucket URL'):
            modules.apps.strip_app_client_fields('bitbucket', data, 5)
    else:
        modules.apps.strip_app_client_fields('bitbucket', data, 5)
        assert data['url'] == saved


@pytest.mark.parametrize('error,success', [
    ('invalid_grant', True), ('unauthorized_client', False), ('invalid_request', False), (None, False)])
def test_cloud_app_check_reads_the_dummy_code_answer(modules, monkeypatch, error, success):
    sent = []
    fake = types.ModuleType('requests')
    reply = types.SimpleNamespace(status_code=400, json=lambda: {'error': error} if error else {})
    fake.post = lambda url, **kw: (sent.append((url, kw)), reply)[1]
    monkeypatch.setitem(sys.modules, 'requests', fake)
    monkeypatch.setattr(modules.apps, 'VaultClient', lambda pid: types.SimpleNamespace(unsecret=lambda v: 'sec'))
    monkeypatch.setattr(modules.apps, 'get_public_project_id', lambda: 1)
    assert modules.apps.check_app_connection(dict(CLOUD))['success'] is success
    assert sent[0][0] == 'https://bitbucket.org/site/oauth2/access_token' and sent[0][1]['allow_redirects'] is False
