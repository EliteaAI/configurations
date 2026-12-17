"""#7915: a stored login of an app-backed credential carries the provider facts Main refreshes it with."""
import importlib.util
import pathlib
import sys
import types

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
PACKAGE = 'configurations_7915_test'


class _Vault:
    def __init__(self, project_id):
        self.project_id = project_id

    def unsecret(self, value):
        return value


@pytest.fixture
def apps(monkeypatch):
    for suffix, path in [('', ROOT), ('.models', ROOT / 'models'), ('.models.pd', ROOT / 'models/pd')]:
        module = types.ModuleType(PACKAGE + suffix)
        module.__path__ = [str(path)]
        monkeypatch.setitem(sys.modules, module.__name__, module)
    common = types.ModuleType(PACKAGE + '.common_utils')
    common.get_public_project_id = lambda: 1
    local = types.ModuleType(PACKAGE + '.local_tools')
    local.db = None
    local.log = types.SimpleNamespace(warning=lambda *a, **k: None, debug=lambda *a, **k: None, info=lambda *a, **k: None)
    local.purge_secrets = lambda **kwargs: None
    local.event_manager = types.SimpleNamespace(fire_event=lambda *a: None)
    local.VaultClient = _Vault
    config_model = types.ModuleType(PACKAGE + '.models.configuration')
    config_model.Configuration = object
    for mod in (common, local, config_model):
        monkeypatch.setitem(sys.modules, mod.__name__, mod)
    loaded = {}
    for name in ['exceptions', 'models.pd.oauth_app', 'oauth_apps']:
        spec = importlib.util.spec_from_file_location(PACKAGE + '.' + name, ROOT / (name.replace('.', '/') + '.py'))
        mod = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, mod)
        spec.loader.exec_module(mod)
        loaded[name] = mod
    from fixtures.atlassian_oauth_schemas import register  # pylint: disable=C0415
    register(loaded['models.pd.oauth_app'])
    return loaded['oauth_apps']


def _app(apps, monkeypatch, data):
    config = types.SimpleNamespace(data=dict(data), label='app', project_id=1)
    monkeypatch.setattr(apps, '_load_app', lambda app_id, fresh=False: config if app_id == 'app-1' else None)


ATLASSIAN_CLOUD = {'provider': 'atlassian_cloud', 'label': 'a', 'client_id': 'c', 'enabled': True}
ATLASSIAN_DC = {'provider': 'atlassian_dc', 'label': 'a', 'client_id': 'c', 'enabled': True,
                'instance_url': 'https://jira.example.com'}
ENTRA = {'label': 'a', 'client_id': 'c', 'enabled': True,
         'oauth_discovery_endpoint': 'https://login.microsoftonline.com/contoso'}


def test_cloud_app_gives_pinned_endpoint_and_rotation(apps, monkeypatch):
    _app(apps, monkeypatch, ATLASSIAN_CLOUD)
    oauth = apps.stored_login_oauth({'oauth_app_id': 'app-1'})
    assert oauth['token_endpoint'] == 'https://auth.atlassian.com/oauth/token'
    assert oauth['provider'] == 'atlassian_cloud'
    assert oauth['rotates_refresh_token'] is True
    assert 'invalid_grant' in oauth['expired_errors']


def test_self_hosted_app_builds_endpoint_on_instance_url(apps, monkeypatch):
    _app(apps, monkeypatch, ATLASSIAN_DC)
    oauth = apps.stored_login_oauth({'oauth_app_id': 'app-1'})
    assert oauth['token_endpoint'] == 'https://jira.example.com/rest/oauth2/latest/token'


def test_entra_app_is_described_too(apps, monkeypatch):
    _app(apps, monkeypatch, ENTRA)
    oauth = apps.stored_login_oauth({'oauth_app_id': 'app-1'})
    assert oauth['provider'] == 'microsoft_entra'
    assert oauth['token_endpoint'].startswith('https://login.microsoftonline.com/')


def test_credential_with_its_own_client_has_no_oauth_block(apps, monkeypatch):
    _app(apps, monkeypatch, ATLASSIAN_CLOUD)
    assert apps.stored_login_oauth({'client_id': 'own'}) is None


def test_missing_app_has_no_oauth_block(apps, monkeypatch):
    _app(apps, monkeypatch, ATLASSIAN_CLOUD)
    assert apps.stored_login_oauth({'oauth_app_id': 'gone'}) is None


def test_unpinned_endpoint_is_refused(apps, monkeypatch):
    # http instance_url without the admin flag: the secret must not be sent there
    _app(apps, monkeypatch, {**ATLASSIAN_DC, 'instance_url': 'http://jira.example.com'})
    assert apps.stored_login_oauth({'oauth_app_id': 'app-1'}) is None


def test_block_never_carries_a_secret(apps, monkeypatch):
    _app(apps, monkeypatch, {**ATLASSIAN_CLOUD, 'client_secret': 'top-secret'})
    assert 'secret' not in repr(apps.stored_login_oauth({'oauth_app_id': 'app-1'})).replace('rotates_refresh', '')


def test_login_types_are_the_registry_types(apps):
    assert {'jira', 'confluence', 'teams', 'outlook', 'sharepoint', 'ms_graph'} <= set(apps.oauth_login_types())
