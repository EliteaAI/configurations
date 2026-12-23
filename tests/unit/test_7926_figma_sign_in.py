"""#7926: Sign in with Figma - one provider with fixed hosts.

Scenario context (2026-12-22): Figma answers a bad client with 401 invalid_client before it looks at the code. The
folder endpoints are never available to public Figma apps, so folders:read is offered but not asked for by default.
"""
import importlib.util
import pathlib
import sys
import types

import pytest

_spec = importlib.util.spec_from_file_location('_t7914', pathlib.Path(__file__).with_name('test_7914_oauth_providers.py'))
_t7914 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_t7914)
_values, modules = _t7914._values, _t7914.modules

DEFAULT_SCOPES = ['current_user:read', 'file_content:read', 'file_versions:read', 'file_comments:read',
                  'file_comments:write']


def _pd():
    return sys.modules['configurations_oauth_app_test.models.pd.oauth_app']


def test_a_figma_app_serves_the_figma_credential(modules):
    app = modules.apps.validated_app_data(_values(provider='figma'))
    assert _pd().CREDENTIAL_PROVIDERS['figma'] == ('figma',)
    assert 'figma' in _pd().PAT_CAPABLE_TYPES
    assert _pd().pinned_token_endpoint(app) == 'https://api.figma.com/v1/oauth/token'
    assert _pd().authorize_endpoint(app) == 'https://www.figma.com/oauth'


def test_folders_scope_is_asked_for_only_when_switched_on(modules):
    app = modules.apps.validated_app_data(_values(provider='figma'))
    assert modules.apps.consent_scopes(app, 'figma') == DEFAULT_SCOPES
    chosen = [*DEFAULT_SCOPES, 'folders:read']
    app = modules.apps.validated_app_data(_values(provider='figma', scopes={'figma': chosen}))
    assert modules.apps.consent_scopes(app, 'figma') == chosen


@pytest.mark.parametrize('error,success', [('invalid_grant', True), ('invalid_client', False), (None, False)])
def test_app_check_reads_the_dummy_code_answer(modules, monkeypatch, error, success):
    sent = []
    fake = types.ModuleType('requests')
    reply = types.SimpleNamespace(status_code=400, json=lambda: {'error': error} if error else {})
    fake.post = lambda url, **kw: (sent.append((url, kw)), reply)[1]
    monkeypatch.setitem(sys.modules, 'requests', fake)
    monkeypatch.setattr(modules.apps, 'VaultClient', lambda pid: types.SimpleNamespace(unsecret=lambda v: 'sec'))
    monkeypatch.setattr(modules.apps, 'get_public_project_id', lambda: 1)
    app = {'provider': 'figma', 'client_id': 'f', 'client_secret': '{{secret.app}}'}
    assert modules.apps.check_app_connection(app)['success'] is success
    assert sent[0][0] == 'https://api.figma.com/v1/oauth/token' and sent[0][1]['allow_redirects'] is False
