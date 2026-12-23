"""#7914: providers beyond Entra (Atlassian Cloud / Data Center), instance_url, token-host pinning."""
import sys
import types

import pytest

import importlib.util
import pathlib

# Reuse the #7149 harness (stubbed plugin package and app list)
_spec = importlib.util.spec_from_file_location('_t7149', pathlib.Path(__file__).with_name('test_7149_oauth_apps.py'))
_t7149 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_t7149)
APP, _set_apps, modules = _t7149.APP, _t7149._set_apps, _t7149.modules


def _values(**overrides):
    return {'client_id': 'c', 'client_secret': 's', 'allowed_project_ids': [7], **overrides}


DC_APP = {'label': 'Corp Jira', 'provider': 'atlassian_dc', 'client_id': 'dc', 'client_secret': '{{secret.app}}',
          'instance_url': 'https://jira.corp.test/jira', 'enabled': True, 'allowed_project_ids': [1],
          'scopes': {'jira': ['WRITE']}}
CLOUD_APP = {'label': 'Atlassian', 'provider': 'atlassian_cloud', 'client_id': 'cl',
             'client_secret': '{{secret.app}}', 'enabled': True, 'allowed_project_ids': [1]}


# AC1: an admin can create a Cloud app and a DC app for an instance URL
def test_admin_creates_cloud_and_dc_apps(modules):
    cloud = modules.apps.validated_app_data(_values(provider='atlassian_cloud'))
    assert cloud['instance_url'] is None and cloud['oauth_discovery_endpoint'] is None
    assert modules.apps.token_endpoint(cloud) == 'https://auth.atlassian.com/oauth/token'
    dc = modules.apps.validated_app_data(_values(provider='atlassian_dc', instance_url='https://Jira.Corp.test/jira/'))
    assert dc['instance_url'] == 'https://jira.corp.test/jira'
    assert modules.apps.token_endpoint(dc) == 'https://jira.corp.test/jira/rest/oauth2/latest/token'
    assert modules.apps.authorize_endpoint(dc) == 'https://jira.corp.test/jira/rest/oauth2/latest/authorize'


def test_dc_app_needs_an_instance_url(modules):
    with pytest.raises(modules.error, match='instance URL'):
        modules.apps.validated_app_data(_values(provider='atlassian_dc'))


@pytest.mark.parametrize('url', [
    'http://jira.corp.test', 'https://evil.test@jira.corp.test', 'https://u:p@jira.corp.test',
    'https://jira.corp.test/?x=1', 'https://jira.corp.test/#frag', 'ftp://jira.corp.test', 'jira.corp.test',
])
def test_bad_instance_urls_are_rejected(modules, url):
    with pytest.raises(modules.error):
        modules.apps.validated_app_data(_values(provider='atlassian_dc', instance_url=url))


def test_http_instance_url_only_behind_admin_flag(modules, monkeypatch):
    oauth_app = sys.modules['configurations_oauth_app_test.models.pd.oauth_app']
    monkeypatch.setitem(oauth_app._HTTP_INSTANCE_URLS, 'allowed', True)
    data = modules.apps.validated_app_data(_values(provider='atlassian_dc', instance_url='http://127.0.0.1:8090'))
    assert data['instance_url'] == 'http://127.0.0.1:8090'


def test_cloud_app_rejects_endpoint_overrides(modules):
    with pytest.raises(modules.error, match='no instance URL'):
        modules.apps.validated_app_data(_values(provider='atlassian_cloud', instance_url='https://evil.test'))
    with pytest.raises(modules.error, match='no OAuth discovery endpoint'):
        modules.apps.validated_app_data(_values(provider='atlassian_cloud', oauth_discovery_endpoint='https://evil.test'))


def test_instance_url_is_fixed_after_creation(modules):
    stored = modules.apps.validated_app_data(_values(provider='atlassian_dc', instance_url='https://jira.corp.test'))
    with pytest.raises(modules.error, match='cannot be changed'):
        modules.apps.validated_app_data({'instance_url': 'https://evil.test'}, existing=stored)
    same = modules.apps.validated_app_data({'instance_url': 'https://JIRA.corp.test/'}, existing=stored)
    assert same['instance_url'] == 'https://jira.corp.test'


# AC2: the token endpoint comes from the stored app only; fields a caller sends are ignored
@pytest.mark.parametrize('forged', [
    {'oauth_discovery_endpoint': 'https://evil.test'}, {'token_endpoint': 'https://evil.test/token'},
    {'instance_url': 'https://evil.test'},
])
def test_caller_fields_never_change_the_token_host(modules, monkeypatch, forged):
    _set_apps(modules, monkeypatch, DC_APP)
    monkeypatch.setattr(modules.apps, '_load_app', lambda app_id, fresh=False: modules.apps._public_apps()[0])
    # The credential payload is the caller's; resolution reads the stored app only
    payload = {'oauth_app_id': 'uuid-Corp Jira', 'base_url': 'https://jira.corp.test/jira', **forged}
    modules.apps.apply_oauth_app(payload, 'jira', 5, unsecret=True)
    assert payload['instance_url'] == 'https://jira.corp.test/jira'
    client = modules.apps.resolve_app_client('uuid-Corp Jira', 5, 'jira')
    assert client['token_endpoint'] == 'https://jira.corp.test/jira/rest/oauth2/latest/token'
    assert client['client_secret'] == 'plain-secret'


@pytest.mark.parametrize('app,text', [
    ({**DC_APP, 'instance_url': 'http://jira.corp.test'}, 'must start with https'),
    ({**DC_APP, 'instance_url': 'https://evil.test@jira.corp.test'}, 'plain host'),
    ({**DC_APP, 'instance_url': 'https://jira.corp.test/?x=1'}, 'query or fragment'),
    ({**DC_APP, 'instance_url': 'https://Jira.corp.test/'}, 'normal form'),
    ({**CLOUD_APP, 'provider': 'microsoft_entra', 'oauth_discovery_endpoint': 'https://evil.test',
      'credential_types': ['teams']}, 'not on a Microsoft Entra ID host'),
])
def test_stored_record_is_rechecked_before_the_secret_is_read(modules, monkeypatch, app, text):
    _set_apps(modules, monkeypatch, app)
    monkeypatch.setattr(modules.apps, '_load_app', lambda app_id, fresh=False: modules.apps._public_apps()[0])
    monkeypatch.setattr(modules.apps.VaultClient, 'unsecret',
                        lambda self, value: pytest.fail('the secret must not be read'))
    with pytest.raises(modules.apps.OAuthAppUnavailable, match=text):
        modules.apps.resolve_app_client(f"uuid-{app['label']}", 5, 'teams' if app['provider'] == 'microsoft_entra' else 'jira')


def test_http_app_stops_resolving_when_the_flag_is_off(modules, monkeypatch):
    oauth_app = sys.modules['configurations_oauth_app_test.models.pd.oauth_app']
    monkeypatch.setitem(oauth_app._HTTP_INSTANCE_URLS, 'allowed', True)
    data = modules.apps.validated_app_data(_values(provider='atlassian_dc', instance_url='http://127.0.0.1:8090'))
    _set_apps(modules, monkeypatch, {**data, 'label': 'Local', 'client_secret': '{{secret.app}}', 'allowed_project_ids': [1]})
    monkeypatch.setattr(modules.apps, '_load_app', lambda app_id, fresh=False: modules.apps._public_apps()[0])
    assert modules.apps.resolve_app_client('uuid-Local', 5, 'jira')['token_endpoint'] == \
        'http://127.0.0.1:8090/rest/oauth2/latest/token'
    monkeypatch.setitem(oauth_app._HTTP_INSTANCE_URLS, 'allowed', False)
    with pytest.raises(modules.apps.OAuthAppUnavailable):
        modules.apps.resolve_app_client('uuid-Local', 5, 'jira')


@pytest.mark.parametrize('app', [DC_APP, CLOUD_APP])
def test_atlassian_has_no_connection_check(modules, monkeypatch, app):
    requests = types.ModuleType('requests')
    requests.get = requests.post = lambda *a, **k: pytest.fail('no request may be sent')
    monkeypatch.setitem(sys.modules, 'requests', requests)
    result = modules.apps.check_app_connection(app)
    assert result['success'] is False and 'not available' in result['message']


def test_catalog_says_which_providers_support_the_check(modules, monkeypatch):
    monkeypatch.setattr(modules.apps, '_credential_schema', lambda t: {})
    flags = {p['id']: p['supports_check_connection'] for p in modules.apps.oauth_provider_catalog()}
    assert flags == {'microsoft_entra': True, 'atlassian_cloud': False, 'atlassian_dc': False,
                     'github': True, 'github_enterprise': True, 'github_app': True, 'github_enterprise_app': True,
                     'gitlab': True, 'gitlab_self_managed': True, 'bitbucket_cloud': True, 'figma': True}


def test_7920_scopes_come_from_the_schema_declaration(modules):
    # The harness registers the SDK's Jira/Confluence metadata.oauth (fixtures/atlassian_oauth_schemas.py)
    catalog = {p['id']: p for p in modules.apps.oauth_provider_catalog()}
    assert catalog['atlassian_dc']['self_hosted'] is True
    cloud = {t['type']: t for t in catalog['atlassian_cloud']['credential_types']}
    assert 'read:jira-work' in cloud['jira']['default_scopes']
    dc = {t['type']: t for t in catalog['atlassian_dc']['credential_types']}
    assert dc['jira']['default_scopes'] == ['WRITE']
    with pytest.raises(modules.error, match='do not offer'):
        modules.apps.validated_app_data(_values(provider='atlassian_dc', instance_url='https://j.test',
                                                scopes={'jira': ['read:jira-work']}))


def test_7920_no_atlassian_scope_list_is_hardcoded(modules, monkeypatch):
    # Without the schema's declaration the platform offers no Atlassian scopes at all
    monkeypatch.setattr(modules.apps, '_credential_schema', lambda t: {})
    catalog = {p['id']: p for p in modules.apps.oauth_provider_catalog()}
    assert all(t['options'] is None for t in catalog['atlassian_cloud']['credential_types'])
    pd = sys.modules['configurations_oauth_app_test.models.pd.oauth_app']
    assert pd.OAUTH_PROVIDERS['atlassian_cloud'].credential_types == ()
    assert not hasattr(pd.OAUTH_PROVIDERS['atlassian_cloud'], 'scope_options')


def test_7920_an_unknown_provider_id_fails_registration_loudly(modules):
    pd = sys.modules['configurations_oauth_app_test.models.pd.oauth_app']
    with pytest.raises(ValueError, match="unknown OAuth provider id.*atlassian_cluod"):
        pd.declare_credential_providers('jira_typo', {'metadata': {'oauth': {'providers': ['atlassian_cluod']}}})
    assert 'jira_typo' not in pd.CREDENTIAL_PROVIDERS


def test_7920_a_declared_type_joins_and_leaves_with_its_schema(modules):
    pd = sys.modules['configurations_oauth_app_test.models.pd.oauth_app']
    pd.declare_credential_providers('newkit', {'metadata': {'oauth': {'providers': ['atlassian_dc']}}})
    assert 'newkit' in pd.OAUTH_APP_TOOLKIT_TYPES and pd.CREDENTIAL_PROVIDERS['newkit'] == ('atlassian_dc',)
    pd.forget_credential_providers('newkit')
    assert 'newkit' not in pd.OAUTH_APP_TOOLKIT_TYPES
    # Built-in Microsoft types are never dropped by a schema that declares nothing
    pd.declare_credential_providers('teams', {})
    assert pd.CREDENTIAL_PROVIDERS['teams'] == ('microsoft_entra',)


# PAT credentials stay as they are: shareable, never adopted by a Default app
def test_pat_jira_stays_shareable_and_is_not_adopted(modules, monkeypatch):
    _set_apps(modules, monkeypatch, {**CLOUD_APP, 'is_default': True})
    modules.apps.reject_shared('jira', True)
    pat = {'base_url': 'https://x.atlassian.net', 'token': 't'}
    assert modules.apps.effective_app_reference('jira', pat, 5) is None
    assert modules.apps.adopt_default_app(pat, 'jira', 5) is None


def test_dc_credential_must_point_at_the_app_host(modules, monkeypatch):
    _set_apps(modules, monkeypatch, DC_APP)
    monkeypatch.setattr(modules.apps, '_load_app', lambda app_id, fresh=False: modules.apps._public_apps()[0])
    with pytest.raises(modules.error, match='base URL'):
        modules.apps.strip_app_client_fields('jira', {'oauth_app_id': 'uuid-Corp Jira',
                                                      'base_url': 'https://evil.test'}, 5)
    modules.apps.strip_app_client_fields('jira', {'oauth_app_id': 'uuid-Corp Jira',
                                                  'base_url': 'https://jira.corp.test/jira'}, 5)


# Several instances can share a host under different context paths
@pytest.mark.parametrize('base_url,ok', [
    ('https://jira.corp.test/jira', True),
    ('https://jira.corp.test/jira/', True),
    ('https://JIRA.corp.test/jira/browse/EL', True),
    ('https://jira.corp.test/jira2', False),
    ('https://jira.corp.test/', False),
    ('https://jira.corp.test:8443/jira', False),
    ('http://jira.corp.test/jira', False),
])
def test_dc_base_url_must_be_under_the_instance(modules, monkeypatch, base_url, ok):
    _set_apps(modules, monkeypatch, DC_APP)
    monkeypatch.setattr(modules.apps, '_load_app', lambda app_id, fresh=False: modules.apps._public_apps()[0])
    data = {'oauth_app_id': 'uuid-Corp Jira', 'base_url': base_url}
    if ok:
        modules.apps.strip_app_client_fields('jira', data, 5)
    else:
        with pytest.raises(modules.error):
            modules.apps.strip_app_client_fields('jira', data, 5)


def test_root_instance_covers_every_path_on_its_host(modules):
    assert modules.apps.is_under_instance('https://jira.corp.test/browse', 'https://jira.corp.test')


# AC3: Entra apps unchanged
def test_entra_unchanged(modules):
    data = modules.apps.validated_app_data(_values())
    assert data['provider'] == 'microsoft_entra' and data['instance_url'] is None
    assert modules.apps.token_endpoint(APP) == 'https://login.microsoftonline.com/contoso/oauth2/v2.0/token'


# #7919: the credential form opens the consent page from the app row; Main still exchanges the code
def test_app_rows_carry_the_sign_in_target(modules, monkeypatch):
    _set_apps(modules, monkeypatch, DC_APP, CLOUD_APP)
    rows = {r['provider']: r for r in modules.apps.list_available_apps(1, 'jira')}
    dc, cloud = rows['atlassian_dc'], rows['atlassian_cloud']
    assert dc['authorize_endpoint'] == 'https://jira.corp.test/jira/rest/oauth2/latest/authorize'
    assert dc['token_endpoint'] == 'https://jira.corp.test/jira/rest/oauth2/latest/token'
    assert dc['sign_in_scopes'] == ['WRITE'] and dc['authorize_params'] == {}
    assert cloud['authorize_endpoint'] == 'https://auth.atlassian.com/authorize'
    assert cloud['authorize_params'] == {'audience': 'api.atlassian.com', 'prompt': 'consent'}
    assert cloud['sign_in_scopes'][-1] == 'offline_access'
    assert cloud['pkce'] is False and dc['pkce'] is True
    assert 'read:jira-work' in cloud['sign_in_scopes']
    assert all('client_secret' not in r for r in rows.values())


def test_cloud_without_auto_refresh_asks_no_offline_access(modules, monkeypatch):
    _set_apps(modules, monkeypatch, {**CLOUD_APP, 'auto_refresh_token': False})
    [row] = modules.apps.list_available_apps(1, 'jira')
    assert 'offline_access' not in row['sign_in_scopes']



def test_app_row_with_a_broken_instance_url_has_no_sign_in_target(modules, monkeypatch):
    _set_apps(modules, monkeypatch, {**DC_APP, 'instance_url': 'http://jira.corp.test'})
    rows = modules.apps.list_available_apps(1, 'jira')
    assert all('authorize_endpoint' not in r for r in rows)



def test_consent_and_exchange_use_the_same_scope_rule(modules, monkeypatch):
    _set_apps(modules, monkeypatch, CLOUD_APP, DC_APP)
    for row in modules.apps.list_available_apps(1, 'jira'):
        app = next(a for a in (CLOUD_APP, DC_APP) if a['provider'] == row['provider'])
        granted = modules.apps.app_scopes(app, 'jira')
        assert [s for s in row['sign_in_scopes'] if s != 'offline_access'] == granted


def test_7920_dc_counts_its_unrecognised_token_answer_as_expired(modules):
    pd = sys.modules['configurations_oauth_app_test.models.pd.oauth_app']
    dc = pd.OAUTH_PROVIDERS['atlassian_dc']
    assert 'Access token id not recognized' in dc.expired_errors and 'invalid_grant' in dc.expired_errors
    assert 'Access token id not recognized' not in pd.OAUTH_PROVIDERS['atlassian_cloud'].expired_errors
