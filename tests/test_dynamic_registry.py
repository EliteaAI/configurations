"""Dynamic configuration registry reconciliation tests."""

import importlib.util
from pathlib import Path
import sys
import types


PLUGIN_ROOT = Path(__file__).parents[1]


def _load_registry(monkeypatch):
    package = types.ModuleType("configurations")
    package.__path__ = [str(PLUGIN_ROOT)]
    models = types.ModuleType("configurations.models")
    models.__path__ = [str(PLUGIN_ROOT / "models")]
    pd_package = types.ModuleType("configurations.models.pd")
    pd_package.__path__ = [str(PLUGIN_ROOT / "models" / "pd")]
    local_tools = types.ModuleType("configurations.local_tools")
    local_tools.log = types.SimpleNamespace(info=lambda *_: None, error=lambda *_: None)
    local_tools.rpc_manager = None

    monkeypatch.setitem(sys.modules, "configurations", package)
    monkeypatch.setitem(sys.modules, "configurations.models", models)
    monkeypatch.setitem(sys.modules, "configurations.models.pd", pd_package)
    monkeypatch.setitem(sys.modules, "configurations.local_tools", local_tools)

    spec = importlib.util.spec_from_file_location(
        "configurations.models.pd.registry",
        PLUGIN_ROOT / "models" / "pd" / "registry.py",
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_replace_updates_dynamic_schema(monkeypatch):
    registry = _load_registry(monkeypatch)
    registry.register_config_type(
        "mcp_example",
        "toolkits",
        validation_func="validate",
        config_schema={"title": "Old"},
    )

    registry.register_config_type(
        "mcp_example",
        "toolkits",
        validation_func="validate",
        config_schema={"title": "New"},
        replace=True,
    )

    assert registry.CONFIG_TYPE_REGISTRY["mcp_example"].config_schema == {"title": "New"}


def test_failed_replace_preserves_previous_registration(monkeypatch):
    registry = _load_registry(monkeypatch)
    registry.register_config_type(
        "mcp_example",
        "toolkits",
        validation_func="validate",
        config_schema={"title": "Old"},
    )

    old = registry.CONFIG_TYPE_REGISTRY["mcp_example"]
    registry.register_config_type(
        "mcp_example",
        "toolkits",
        config_schema={"title": "Invalid without validator"},
        replace=True,
    )

    assert registry.CONFIG_TYPE_REGISTRY["mcp_example"] is old


def test_unregister_removes_only_requested_type(monkeypatch):
    registry = _load_registry(monkeypatch)
    registry.register_config_type(
        "mcp_one", "toolkits", validation_func="validate", config_schema={"type": "object"},
    )
    registry.register_config_type(
        "mcp_two", "toolkits", validation_func="validate", config_schema={"type": "object"},
    )

    assert registry.unregister_config_type("mcp_one") is True
    assert registry.unregister_config_type("mcp_one") is False
    assert "mcp_two" in registry.CONFIG_TYPE_REGISTRY


def test_check_connection_keeps_a_success_warning(monkeypatch):
    from pydantic import BaseModel

    class Credential(BaseModel):
        @staticmethod
        def check_connection(data):
            return data["result"]

    registry = _load_registry(monkeypatch)
    registry.register_config_type("warned_example", "ai_credentials", model=Credential)
    entry = registry.CONFIG_TYPE_REGISTRY["warned_example"]

    warned = {"success": True, "message": "ok", "warning": "The api_key has leading/trailing whitespace"}
    assert entry.check_connection({"result": warned}) == warned
    assert entry.check_connection({"result": {"success": True, "message": "ok"}}) is None


def test_registry_version_changes_on_every_registry_change(monkeypatch):
    registry = _load_registry(monkeypatch)
    seen = [registry.registry_version()]
    registry.register_config_type("mcp_v", "toolkits", validation_func="validate", config_schema={"type": "object"})
    seen.append(registry.registry_version())
    registry.register_config_type(
        "mcp_v", "toolkits", validation_func="validate", config_schema={"type": "object", "a": 1}, replace=True)
    seen.append(registry.registry_version())
    assert registry.unregister_config_type("mcp_v") is True
    seen.append(registry.registry_version())
    registry.clear_config_type_registry()
    seen.append(registry.registry_version())
    assert seen == sorted(set(seen))  # strictly increasing: every change bumped it


def test_registry_version_is_stable_when_nothing_changed(monkeypatch):
    registry = _load_registry(monkeypatch)
    registry.register_config_type("mcp_v", "toolkits", validation_func="validate", config_schema={"type": "object"})
    version = registry.registry_version()
    assert registry.unregister_config_type("nothing_registered") is False  # no change
    registry.register_config_type("mcp_v", "toolkits", config_schema={"x": 1}, replace=True)  # fails validation
    assert registry.registry_version() == version


def test_7920_register_refuses_an_unknown_oauth_provider(monkeypatch):
    # A loud registration error, never a silently missing Sign in button
    import pytest
    registry = _load_registry(monkeypatch)
    schema = {"title": "Bad", "metadata": {"oauth": {"providers": ["nope"]}}}
    with pytest.raises(ValueError, match="unknown OAuth provider"):
        registry.register_config_type(type_name="bad_oauth", section="credentials", config_schema=schema,
                                      validation_func="x")
    assert "bad_oauth" not in registry.CONFIG_TYPE_REGISTRY


def test_7920_register_adds_the_declared_providers(monkeypatch):
    registry = _load_registry(monkeypatch)
    schema = {"title": "Jira", "metadata": {"oauth": {"providers": ["atlassian_cloud", "atlassian_dc"]}}}
    registry.register_config_type("jira", "credentials", validation_func="v", config_schema=schema)
    pd = sys.modules["configurations.models.pd.oauth_app"]
    assert pd.CREDENTIAL_PROVIDERS["jira"] == ("atlassian_cloud", "atlassian_dc")
    registry.unregister_config_type("jira")
    assert "jira" not in pd.CREDENTIAL_PROVIDERS


def test_7920_failed_replacement_keeps_the_old_providers(monkeypatch):
    # PR review: a replacement that fails validation must not change the provider map
    registry = _load_registry(monkeypatch)
    pd = sys.modules["configurations.models.pd.oauth_app"]
    old = {"title": "Jira", "metadata": {"oauth": {"providers": ["atlassian_cloud", "atlassian_dc"]}}}
    registry.register_config_type("jira", "credentials", validation_func="v", config_schema=old)
    new = {"title": "Jira", "metadata": {"oauth": {"providers": ["atlassian_dc"]}}}

    def boom(*a, **k):
        raise ValueError("invalid item")
    monkeypatch.setattr(registry.ConfigTypeRegistryItem, "model_validate", boom)
    registry.register_config_type("jira", "credentials", validation_func="v", config_schema=new, replace=True)
    assert pd.CREDENTIAL_PROVIDERS["jira"] == ("atlassian_cloud", "atlassian_dc")
    registry.unregister_config_type("jira")
