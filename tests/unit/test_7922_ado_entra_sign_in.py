"""#7922: Azure DevOps signs in through the Microsoft Entra provider, next to its PAT.

Scenario context: the SDK's ADO schema declares `metadata.oauth.providers: ['microsoft_entra']` and one Azure DevOps
scope (fixtures/atlassian_oauth_schemas.py mirrors it). ADO is PAT-first like Jira: a PAT credential never turns into
an OAuth one and stays shareable. An Entra app serves ADO only once the admin switches it on, and the consent page
asks for a refresh token and the account's id_token, which the Microsoft types' own sign-in already did.
"""
import importlib.util
import pathlib
import sys

import pytest

_spec = importlib.util.spec_from_file_location('_t7149', pathlib.Path(__file__).with_name('test_7149_oauth_apps.py'))
_t7149 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_t7149)
APP, _set_apps, modules = _t7149.APP, _t7149._set_apps, _t7149.modules

from .test_6891_configuration_updated_event import utils  # noqa: E402,F401  (fixture reuse)

ADO_SCOPE = '499b84ac-1321-427f-aa17-267ca6975798/.default'
ENTRA = {**APP, 'label': 'Contoso ADO', 'auto_refresh_token': True, 'credential_types': ['teams', 'ado'],
         'scopes': {'teams': ['Chat.Read'], 'ado': [ADO_SCOPE]}}


def _values(**overrides):
    return {'client_id': 'c', 'client_secret': 's', 'allowed_project_ids': [7], **overrides}


def _pd():
    return sys.modules['configurations_oauth_app_test.models.pd.oauth_app']


# AC-1: ADO is a credential type of the Entra provider, declared by its schema
def test_ado_signs_in_with_the_entra_provider(modules):
    assert _pd().CREDENTIAL_PROVIDERS['ado'] == ('microsoft_entra',)
    entra = next(p for p in modules.apps.oauth_provider_catalog() if p['id'] == 'microsoft_entra')
    ado = next(t for t in entra['credential_types'] if t['type'] == 'ado')
    assert [o['value'] for o in ado['options']] == [ADO_SCOPE] and ado['default_scopes'] == [ADO_SCOPE]


# D3: existing Entra apps do not start serving ADO
def test_ado_is_opt_in_on_entra_apps(modules):
    entra = next(p for p in modules.apps.oauth_provider_catalog() if p['id'] == 'microsoft_entra')
    ado = next(t for t in entra['credential_types'] if t['type'] == 'ado')
    assert ado['opt_in'] is True
    assert not modules.apps.serves({**APP}, 'ado')
    assert modules.apps.serves({**APP, 'credential_types': ['ado']}, 'ado')


def test_an_app_saved_with_ado_gets_the_recommended_scope(modules):
    data = modules.apps.validated_app_data(_values(credential_types=['teams', 'ado'], scopes={'teams': ['Chat.Read']}))
    assert data['scopes']['ado'] == [ADO_SCOPE]


# AC-11: only the Azure DevOps scope for ADO; Graph rules for the Microsoft types stay
def test_a_graph_permission_is_refused_for_ado(modules):
    with pytest.raises(modules.error, match='do not offer'):
        modules.apps.validated_app_data(_values(credential_types=['ado'], scopes={'ado': ['Mail.Read']}))


def test_graph_scopes_of_the_microsoft_types_are_unchanged(modules):
    data = modules.apps.validated_app_data(_values(credential_types=['ms_graph', 'ado'],
                                                   scopes={'ms_graph': ['https://graph.microsoft.com/Mail.Read']}))
    assert data['scopes']['ms_graph'] == ['Mail.Read']
    with pytest.raises(modules.error, match='Microsoft Graph'):
        modules.apps.validated_app_data(_values(credential_types=['ms_graph'], scopes={'ms_graph': [ADO_SCOPE]}))


# AC-8: a PAT credential stays as it is
def test_a_pat_ado_credential_stays_shareable_and_is_never_adopted(modules, monkeypatch):
    _set_apps(modules, monkeypatch, {**ENTRA, 'is_default': True})
    modules.apps.reject_shared('ado', True)
    pat = {'organization_url': 'https://dev.azure.com/acme', 'token': 'pat'}
    assert modules.apps.effective_app_reference('ado', pat, 1) is None
    assert modules.apps.adopt_default_app(pat, 'ado', 1) is None


# AC-1, AC-2: the form opens Entra's consent from the app row; Main exchanges the code
def test_the_app_row_carries_the_entra_sign_in_target(modules, monkeypatch):
    _set_apps(modules, monkeypatch, ENTRA)
    [row] = modules.apps.list_available_apps(1, 'ado')
    assert row['authorize_endpoint'] == 'https://login.microsoftonline.com/contoso/oauth2/v2.0/authorize'
    assert row['token_endpoint'] == 'https://login.microsoftonline.com/contoso/oauth2/v2.0/token'
    assert row['sign_in_scopes'][0] == ADO_SCOPE
    # C3: a refresh token, and an id_token for "Connected as"
    assert {'offline_access', 'openid', 'profile'} <= set(row['sign_in_scopes'])
    assert row['pkce'] is True and 'client_secret' not in row


def test_without_auto_refresh_ado_still_asks_for_offline_access(modules, monkeypatch):
    # Main keeps the ADO login: without a refresh token the sign-in could never be saved
    _set_apps(modules, monkeypatch, {**ENTRA, 'auto_refresh_token': False})
    [row] = modules.apps.list_available_apps(1, 'ado')
    assert {'offline_access', 'openid'} <= set(row['sign_in_scopes'])


def test_without_auto_refresh_the_microsoft_types_ask_for_no_offline_access(modules):
    app = {**ENTRA, 'auto_refresh_token': False}
    assert 'offline_access' not in modules.apps.consent_scopes(app, 'teams')


def test_the_microsoft_types_keep_their_app_rows(modules, monkeypatch):
    # R5: Teams/Outlook sign in through their own flow; their rows get no sign-in target
    _set_apps(modules, monkeypatch, ENTRA)
    [row] = modules.apps.list_available_apps(1, 'teams')
    assert 'sign_in_scopes' not in row and 'authorize_endpoint' not in row


def test_atlassian_consent_is_unchanged(modules, monkeypatch):
    cloud = {'label': 'Atlassian', 'provider': 'atlassian_cloud', 'client_id': 'cl',
             'client_secret': '{{secret.app}}', 'enabled': True, 'allowed_project_ids': [1]}
    _set_apps(modules, monkeypatch, cloud)
    [row] = modules.apps.list_available_apps(1, 'jira')
    assert 'openid' not in row['sign_in_scopes'] and row['sign_in_scopes'][-1] == 'offline_access'


# C6: the refresh asks Entra for the same resource the user consented to
def test_the_stored_login_of_an_entra_app_carries_its_scopes(modules, monkeypatch):
    config = type('C', (), {'data': dict(ENTRA), 'label': 'Contoso ADO', 'project_id': 1})()
    monkeypatch.setattr(modules.apps, '_load_app', lambda app_id, fresh=False: config if app_id == 'app-1' else None)
    oauth = modules.apps.stored_login_oauth({'oauth_app_id': 'app-1'}, 1, 'ado')
    assert oauth['provider'] == 'microsoft_entra' and oauth['scopes'] == [ADO_SCOPE]


def test_an_atlassian_stored_login_carries_no_scopes(modules, monkeypatch):
    cloud = {'label': 'a', 'provider': 'atlassian_cloud', 'client_id': 'c', 'enabled': True}
    config = type('C', (), {'data': cloud, 'label': 'a', 'project_id': 1})()
    monkeypatch.setattr(modules.apps, '_load_app', lambda app_id, fresh=False: config)
    assert 'scopes' not in modules.apps.stored_login_oauth({'oauth_app_id': 'app-1'}, 1, 'jira')


def test_changing_the_organization_url_drops_the_ado_login(utils):
    # The login was made for one organization: the token must never follow an edited URL to another host
    old = {'organization_url': 'https://dev.azure.com/acme', 'oauth_app_id': 'app-1',
           'refresh_token': '{{secret.rt}}'}
    new = {**old, 'organization_url': 'https://attacker.example'}
    assert utils.drop_unbound_login(old, new) == '{{secret.rt}}'
    assert 'refresh_token' not in new


# AC-2, AC-5: Main refreshes ADO logins itself, so a run never gets the refresh token or the client secret
def test_ado_login_types(utils):
    assert 'ado' in utils.SERVER_SAVED_LOGIN_TYPES
    assert 'ado' in utils.PLATFORM_REFRESHED_TYPES and 'ado' in utils.EXPANSION_HIDDEN_LOGIN_TYPES
