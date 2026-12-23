"""Admin-managed OAuth apps (#7149).

Apps are ``oauth_app`` configurations in the public project, never ``shared``, so the
generic configuration APIs never list them. Each app has a ``provider`` and serves the
credential types of that provider. A credential in Default
mode stores only ``oauth_app_id`` (the app's configuration uuid): the client ID, secret,
authority, scopes and token refresh are filled in server-side on every expansion, so an
admin change reaches every credential without a migration.

The secret lives in the public project's hidden vault. No API returns it or its vault
reference: reads expose ``client_secret_set`` only.
"""
import time
import uuid as uuid_lib

from pydantic import ValidationError

from .common_utils import get_public_project_id
from .exceptions import ConfigurationError, handle_validation_error
from .local_tools import db, event_manager, log, purge_secrets, VaultClient
from .models.configuration import Configuration
from .models.pd.oauth_app import (
    BITBUCKET_CLOUD, CREDENTIAL_PROVIDERS, FIGMA, GITHUB, GITHUB_APP, GITHUB_PROVIDERS, GITLAB, GITLAB_PROVIDERS, MICROSOFT_ENTRA, OAUTH_APP_TOOLKIT_TYPES, OAUTH_APP_TYPE,
    OAUTH_PROVIDERS, PAT_CAPABLE_TYPES, OAuthApp, authorize_endpoint, default_credential_types,
    normalize_instance_url, oauth_declaration, provider_credential_types, provider_id_of, pinned_token_endpoint, provider_of, serves, token_endpoint,
)
from urllib.parse import urlparse

APP_REFERENCE_FIELD = 'oauth_app_id'
# Fields an app supplies; a Default-mode credential never stores its own copy
APP_CLIENT_FIELDS = ('client_id', 'client_secret', 'oauth_discovery_endpoint', 'instance_url', 'scopes',
                     'auto_refresh_token')
SEED_TITLE = 'oauth_app_elitea_default'
# A stored login (refresh token) belongs to the OAuth client it was issued to (spec R7)
LOGIN_CLIENT_META = 'oauth_login_client_id'
ADOPTED_EVENT = 'oauth_app_default_adopted'


class OAuthAppUnavailable(LookupError):
    """The referenced app is gone, disabled or not offered to this project."""


def app_reference(data: dict | None) -> str | None:
    value = (data or {}).get(APP_REFERENCE_FIELD)
    return str(value).strip() if value else None


def uses_oauth_app(config_type: str | None, data: dict | None) -> bool:
    return config_type in OAUTH_APP_TOOLKIT_TYPES and bool(app_reference(data))


def unavailable_reason(app: dict | None, project_id: int | None, config_type: str | None = None) -> str | None:
    """Why ``app`` (stored data plus ``label``) can't serve this project and credential type, or None."""
    provider_ids = CREDENTIAL_PROVIDERS.get(config_type, ()) if config_type else ()
    if not app:
        label = OAUTH_PROVIDERS[provider_ids[0]].label if len(provider_ids) == 1 else 'OAuth'
        return f'The {label} app selected for this credential no longer exists'
    provider = provider_of(app)
    name = app.get('label') or f'The {provider.label} app'
    if provider_ids and provider not in [OAUTH_PROVIDERS[i] for i in provider_ids]:
        return f"{name} is a {provider.label} app and cannot be used by this credential"
    if config_type and not serves(app, config_type):
        return f"{name} is no longer offered for {config_type.capitalize()} credentials by your administrator"
    if app.get('enabled') is False:
        return f"{name} was disabled by your administrator"
    # The project is always required: an unknown project never gets an app
    # Outside the app's projects the user may not know the app: never name it there
    not_here = f"The {provider.label} app selected for this credential is not available in this project"
    if not (app.get('allowed_project_ids') or []):
        return not_here
    if project_id is None or not covers_project(app, project_id):
        return not_here
    if is_public_app(app) and _project_has_own_apps(project_id, config_type, provider):
        # The project's own apps replace the Public tier in this project
        return not_here
    return None


def _project_has_own_apps(project_id: int, config_type: str | None, provider) -> bool:
    """Whether ``project_id`` has a usable app of its own (not Public) for this provider and type."""
    if int(project_id) == get_public_project_id():
        return False
    for config in _public_apps():
        other = _app_view(config)
        if is_public_app(other) or provider_of(other) is not provider or other.get('enabled') is False:
            continue
        if config_type and not serves(other, config_type):
            continue
        if int(project_id) in {int(i) for i in other.get('allowed_project_ids') or []}:
            return True
    return False


def covers_project(app: dict | None, project_id: int) -> bool:
    """Whether the app applies in ``project_id``.

    The public project (``ai_project_id``) in the app's projects means **every** project, the way
    public shared credentials and default models apply everywhere; team projects mean only those.
    Projects is required, so an app without projects (never valid on save) applies nowhere.
    """
    allowed = {int(i) for i in ((app or {}).get('allowed_project_ids') or [])}
    if not allowed:
        return False
    return get_public_project_id() in allowed or int(project_id) in allowed


def is_public_app(app: dict | None) -> bool:
    """An app assigned to the public project serves every project (the Public tier)."""
    return get_public_project_id() in {int(i) for i in ((app or {}).get('allowed_project_ids') or [])}


def _active_tier(apps: list[dict], project_id: int) -> list[dict]:
    """Apps of the tier that applies in ``project_id``: a team project's own apps fully replace the
    Public tier there, even when a Public app is Default and the project's apps are not (spec 4.1).

    ``apps`` are already usable in the project (enabled, type on, covering the project).
    """
    if int(project_id) != get_public_project_id():
        own = [app for app in apps if int(project_id) in {int(i) for i in app.get('allowed_project_ids') or []}
               and not is_public_app(app)]
        if own:
            return own
    return [app for app in apps if is_public_app(app)]


def _parse_uuid(value):
    try:
        return uuid_lib.UUID(str(value))
    except (TypeError, ValueError):
        return None


def _load_app(app_id, fresh: bool = False) -> Configuration | None:
    """One app by uuid. ``fresh`` reads the database (admin writes); otherwise the cached app list."""
    uuid_value = _parse_uuid(app_id)
    if uuid_value is None:
        return None
    if not fresh:
        return next((config for config in _public_apps() if str(config.uuid) == str(uuid_value)), None)
    public_project_id = get_public_project_id()
    with db.get_session(public_project_id) as session:
        return session.query(Configuration).filter_by(
            uuid=uuid_value, type=OAUTH_APP_TYPE, project_id=public_project_id,
        ).first()


def _app_view(config: Configuration) -> dict:
    return {**(config.data or {}), 'label': config.label}


def resolve_oauth_app(app_id, project_id: int | None, toolkit_type: str | None, unsecret: bool,
                      config: Configuration | None = None) -> dict:
    """Client settings of a usable app; raises OAuthAppUnavailable with a user-facing message.

    Scopes are the app's list for ``toolkit_type``; when none is set they are omitted, so the
    credential model falls back to the type's recommended scopes.
    """
    config = config if config is not None else _load_app(app_id)
    app = _app_view(config) if config else None
    reason = unavailable_reason(app, project_id, toolkit_type)
    if reason:
        raise OAuthAppUnavailable(f"{reason}. Switch to Custom app.")
    provider = provider_of(app)
    resolved = {
        'client_id': app.get('client_id'),
        'auto_refresh_token': app.get('auto_refresh_token', True),
    }
    if provider.uses_discovery_endpoint:
        resolved['oauth_discovery_endpoint'] = app.get('oauth_discovery_endpoint') or provider.default_discovery_endpoint
    if provider.self_hosted:
        resolved['instance_url'] = app.get('instance_url')
    scopes = (app.get('scopes') or {}).get(toolkit_type) if toolkit_type else None
    if scopes:
        resolved['scopes'] = list(scopes)
    if unsecret:
        resolved['client_secret'] = VaultClient(config.project_id).unsecret(app.get('client_secret'))
    return resolved


def app_scopes(app: dict, credential_type: str | None) -> list[str]:
    """The scopes an app grants a credential type: the admin's list, else the type's defaults."""
    return list(((app.get('scopes') or {}).get(credential_type) if credential_type else None)
                or recommended_scopes(credential_type, provider_of(app)))


def consent_scopes(app: dict, credential_type: str | None) -> list[str]:
    """Scopes the consent page asks for: app_scopes plus the provider's refresh scope while refresh is on."""
    wanted, provider = app_scopes(app, credential_type), provider_of(app)
    # A GitHub App has no access-token-only mode, and a PAT-capable Entra login is kept by the platform (#7922):
    # both always ask for offline_access
    keep = (app.get('auto_refresh_token', True) or not provider.uses_scopes
            or (provider is OAUTH_PROVIDERS[MICROSOFT_ENTRA] and credential_type in PAT_CAPABLE_TYPES))
    if provider.refresh_scope and keep and provider.refresh_scope not in wanted:
        wanted.append(provider.refresh_scope)
    wanted.extend(scope for scope in provider.identity_scopes if scope not in wanted)
    return wanted


def resolve_app_client(app_id, project_id: int | None, credential_type: str | None) -> dict:
    """Client ID, secret and token endpoint for the OAuth proxy; the secret may go to that endpoint only.

    ``app_id`` and ``credential_type`` come from the browser, so the app must serve that type in
    that project, exactly as for a saved credential.
    """
    if credential_type not in CREDENTIAL_PROVIDERS:
        raise OAuthAppUnavailable(f"Unsupported credential type: {credential_type}")
    config = _load_app(app_id)
    data = (config.data or {}) if config else {}
    provider = provider_of(data)
    endpoint = None
    if config is not None:
        # Before the secret is read: the stored app must still pass the rules it was saved under
        try:
            endpoint = pinned_token_endpoint(data)
        except ValueError as e:
            raise OAuthAppUnavailable(f'The {provider.label} app cannot be used: {e}') from e
    resolved = resolve_oauth_app(app_id, project_id, toolkit_type=credential_type, unsecret=True, config=config)
    return {
        'provider': data.get('provider') or MICROSOFT_ENTRA,
        'client_id': resolved['client_id'],
        'client_secret': resolved['client_secret'],
        'token_endpoint': endpoint,
        'authorize_endpoint': authorize_endpoint(data),
        'rotates_refresh_token': provider.rotates_refresh_token,
        'refresh_optional': provider.refresh_optional,
        'expired_errors': list(provider.expired_errors),
        'post_login': provider.post_login,
        'account_lookup': provider.account_lookup,
        'instance_url': data.get('instance_url'),
        # The admin's scopes, never the caller's: the platform's client is used only for these
        'scopes': app_scopes(data, credential_type),
        # Auto refresh token: offline_access is asked for only while it is on (#7415)
        'auto_refresh_token': resolved.get('auto_refresh_token', True),
    }


def stored_login_oauth(data: dict | None, project_id: int | None = None,
                       credential_type: str | None = None) -> dict | None:
    """Provider facts Main needs to refresh a stored login of a credential that points at an OAuth app, else None.

    The token endpoint is re-checked against the write-time rules, so the secret never goes to an unpinned host.
    An Entra login also carries the app's scopes: Entra issues the refreshed token for the resource the refresh
    names, so an Azure DevOps login must ask for Azure DevOps again (#7922).
    """
    if not app_reference(data):
        return None
    config = _load_app(app_reference(data))
    if config is None:
        return None
    app = config.data or {}
    provider = provider_of(app)
    try:
        endpoint = pinned_token_endpoint(app)
    except ValueError as e:
        log.warning('stored_login_oauth: app %s refused: %s', app_reference(data), e)
        return None
    oauth = {
        'provider': app.get('provider') or MICROSOFT_ENTRA,
        'token_endpoint': endpoint,
        'rotates_refresh_token': provider.rotates_refresh_token,
        'expired_errors': list(provider.expired_errors),
    }
    if oauth['provider'] == MICROSOFT_ENTRA and credential_type:
        oauth['scopes'] = app_scopes(app, credential_type)
    return oauth


def oauth_login_types() -> list[str]:
    """Credential types a registered provider serves; Main resolves their stored logins generically."""
    return sorted(CREDENTIAL_PROVIDERS)


def _credential_schema(credential_type: str | None) -> dict:
    """The credential type's JSON schema as registered by the SDK; empty when the type is not registered."""
    try:
        from .models.pd.registry import CONFIG_TYPE_REGISTRY  # pylint: disable=C0415
    except ImportError:
        return {}
    entry = CONFIG_TYPE_REGISTRY.get(credential_type)
    return getattr(entry, 'config_schema', None) or {}


def scope_catalog(credential_type: str, provider=None) -> dict:
    """What an app offers for a credential type, read from the credential's own schema (#7327).

    ``options`` are the schema's scope checkboxes (value, label, description and flags such as
    ``admin_consent``), or None when the schema has no list: its scopes are free text.
    ``default_scopes`` is the schema default, used when an app sets none for the type.
    """
    schema = _credential_schema(credential_type)
    field = (schema.get('properties') or {}).get('scopes') or {}
    options = field.get('checkbox_options')
    default = field.get('default')
    declared = oauth_declaration(schema).get('scopes') or {}
    per_provider = declared.get(provider_id_of(provider)) if provider is not None else None
    if not options and isinstance(per_provider, dict):
        # PAT-first types (Jira, Confluence) declare one scope list per provider in metadata.oauth (#7920)
        options = per_provider.get('checkbox_options')
        default = per_provider.get('default', [])
    return {
        'type': credential_type,
        'label': (schema.get('metadata') or {}).get('label') or credential_type,
        'options': [dict(option) for option in options] if isinstance(options, list) and options else None,
        'default_scopes': list(default) if isinstance(default, list) else [],
        'description': field.get('description') or '',
    }


def _declares_scopes(credential_type: str, provider) -> bool:
    declared = oauth_declaration(_credential_schema(credential_type)).get('scopes') or {}
    return isinstance(declared.get(provider_id_of(provider)), dict)


def recommended_scopes(credential_type: str | None, provider=None) -> list[str]:
    """The credential type's default scopes, used when the app sets none for it."""
    return scope_catalog(credential_type, provider)['default_scopes'] if credential_type else []


def oauth_provider_catalog() -> list[dict]:
    """Providers an admin can create apps for, with each credential type's scope catalog."""
    catalog = []
    for provider_id, provider in OAUTH_PROVIDERS.items():
        served_by_default = default_credential_types(provider)
        catalog.append({
            'id': provider_id,
            'label': provider.label,
            'group': provider.group,
            'default_discovery_endpoint': provider.default_discovery_endpoint,
            'discovery_endpoint_hint': provider.discovery_endpoint_hint,
            'uses_discovery_endpoint': provider.uses_discovery_endpoint,
            'self_hosted': provider.self_hosted,
            'instance_url_hint': provider.instance_url_hint,
            'supports_check_connection': provider.supports_check_connection,
            'uses_scopes': provider.uses_scopes,
            'refresh_scope': provider.refresh_scope,
            'refresh_optional': provider.refresh_optional,
            'credential_types': [
                # opt_in: off for new apps and for apps saved without a type list
                {**scope_catalog(credential_type, provider), 'opt_in': credential_type not in served_by_default}
                for credential_type in provider_credential_types(provider)
            ],
        })
    return catalog


def _checked_scopes(data: dict) -> dict:
    """Scopes per credential type, checked against each type's schema (#7327).

    A type with a scope list accepts only offered values and, while the app serves it, at least one.
    A type without a list takes free text, cleaned by the provider. Scopes of a switched-off type are
    kept as stored, so switching it on again restores them.
    """
    provider = provider_of(data)
    served = data.get('credential_types')
    served = set(served if served is not None else default_credential_types(provider))
    scopes = dict(data.get('scopes') or {})
    if not provider.uses_scopes:
        return {}  # the app registration grants access (GitHub Apps); a typed scope is never sent
    for credential_type in provider_credential_types(provider):
        catalog = scope_catalog(credential_type, provider)
        picked = scopes.get(credential_type) or []
        if not picked and _declares_scopes(credential_type, provider) and credential_type in served:
            # Provider-supplied lists: an app saved without scopes gets the recommended set
            picked = scopes[credential_type] = list(catalog['default_scopes'])
        if catalog['options'] is None:
            if picked and provider.normalize_free_scopes:
                try:
                    scopes[credential_type] = provider.normalize_free_scopes(picked)
                except ValueError as e:
                    raise ConfigurationError('scopes', f"{catalog['label']}: {e}") from e
            continue
        if credential_type not in served:
            continue
        offered = [option['value'] for option in catalog['options']]
        unknown = [scope for scope in picked if scope not in offered]
        if unknown:
            raise ConfigurationError(
                'scopes', f"{catalog['label']} credentials do not offer: {', '.join(unknown)}")
        if not picked:
            raise ConfigurationError(
                'scopes', f"Select at least one {catalog['label']} scope, or switch {catalog['label']} off")
    return {key: value for key, value in scopes.items() if value}


def _is_app_only(config_type: str | None, data: dict | None) -> bool:
    """SharePoint App-only (client credentials, no user): never replaced by an admin app."""
    data = data or {}
    return (config_type == 'sharepoint' and not app_reference(data)
            and bool(data.get('client_id')) and not data.get('oauth_discovery_endpoint'))


def default_app_for(config_type: str | None, project_id: int | None) -> dict | None:
    """The Default app that applies to credentials of this type in this project, if one resolves."""
    if config_type not in OAUTH_APP_TOOLKIT_TYPES or project_id is None:
        return None
    for app in _usable_apps(project_id, config_type):
        if app.get('is_default'):
            return app
    return None


def effective_app_reference(config_type: str | None, data: dict | None, project_id: int | None) -> str | None:
    """The app a credential uses now: a resolved Default app wins over what it stores (spec R8),
    except for SharePoint App-only; otherwise its stored app, or None for its own (Custom) app."""
    if config_type not in OAUTH_APP_TOOLKIT_TYPES or _is_app_only(config_type, data):
        return app_reference(data)
    if config_type in PAT_CAPABLE_TYPES:
        # A PAT credential never turns into an OAuth one, and Default apps of other providers never win
        return app_reference(data)
    default = default_app_for(config_type, project_id)
    if default:
        return str(default['_config'].uuid)
    return app_reference(data)


def adopt_default_app(payload: dict, config_type: str | None, project_id: int | None) -> str | None:
    """Point ``payload`` at the Default app when one wins; returns its id when the stored one differs.

    The credential's own client fields are left in place (removed from the payload by
    ``apply_oauth_app``), so they stay in the database; spec section 12.
    """
    if config_type not in OAUTH_APP_TOOLKIT_TYPES:
        return None
    effective = effective_app_reference(config_type, payload, project_id)
    if not effective or effective == app_reference(payload):
        return None
    payload[APP_REFERENCE_FIELD] = effective
    return effective


def effective_client_id(config_type: str | None, data: dict | None, project_id: int | None) -> str | None:
    """Client ID the credential signs in with now: its app's, or its own."""
    app_id = effective_app_reference(config_type, data, project_id)
    if not app_id:
        return (data or {}).get('client_id')
    config = _load_app(app_id)
    return (config.data or {}).get('client_id') if config else None


def resolve_on_use(payload: dict, config, project_id: int | None) -> None:
    """Every read of a credential (agent run, sign-in, form): adopt a winning Default app.

    Read-only for the caller: a changed app is persisted by the ``oauth_app_default_adopted``
    handler, outside this request, and a login made with another client is not used.
    """
    if config.type not in OAUTH_APP_TOOLKIT_TYPES:
        return
    login_client = (getattr(config, 'meta', None) or {}).get(LOGIN_CLIENT_META)
    adopted = adopt_default_app(payload, config.type, config.project_id)
    if adopted:
        payload.pop('refresh_token', None)  # issued to the client the credential used before
        _announce_adoption(config.project_id, config.id, adopted)
    elif payload.get('refresh_token') and login_client:
        if login_client != effective_client_id(config.type, payload, config.project_id):
            payload.pop('refresh_token', None)


def record_login_client(config_type: str | None, data: dict | None, previous: dict | None,
                        meta: dict | None, project_id: int | None) -> dict | None:
    """When a save brings a new stored login, remember the client it belongs to (R7); else None."""
    if config_type not in OAUTH_APP_TOOLKIT_TYPES or not isinstance(data, dict):
        return None
    login, before = data.get('refresh_token'), (previous or {}).get('refresh_token')
    if login == before:
        return None
    meta = dict(meta or {})
    if login:
        meta[LOGIN_CLIENT_META] = effective_client_id(config_type, data, project_id)
    else:
        meta.pop(LOGIN_CLIENT_META, None)
    return meta


# (project_id, config_id, app_id) already announced by this process: reads keep using the Default
# app in memory, and the event fires once rather than on every read until it is stored
_announced = set()
ANNOUNCED_LIMIT = 10000


def _announce_adoption(project_id: int, config_id, app_id: str) -> None:
    key = (project_id, config_id, app_id)
    if config_id is None or key in _announced:
        return
    if len(_announced) >= ANNOUNCED_LIMIT:
        _announced.clear()
    _announced.add(key)
    event_manager.fire_event(ADOPTED_EVENT, {'project_id': project_id, 'config_id': config_id, 'app_id': app_id})


def persist_adopted_app(project_id: int, config_id: int, app_id: str) -> bool:
    """Store the winning Default app on the credential (spec R8, option B); idempotent.

    Re-checks the rule against the stored row, writes with an optimistic generation check, and
    drops the stored login, which belongs to the previous client.
    """
    from .utils import update_configuration  # pylint: disable=C0415
    with db.get_session(project_id) as session:
        config = session.query(Configuration).filter_by(id=config_id).first()
        if config is None:
            return False
        data = dict(config.data or {})
        generation = config.generation
        config_type, meta = config.type, dict(config.meta or {})
    invalidate_apps_cache()  # re-check against the stored apps, not a cached copy
    if app_reference(data) == app_id or effective_app_reference(config_type, data, project_id) != app_id:
        return False
    data[APP_REFERENCE_FIELD] = app_id
    data.pop('refresh_token', None)
    meta.pop(LOGIN_CLIENT_META, None)
    try:
        update_configuration(project_id, config_id, {'data': data, 'meta': meta}, expected_generation=generation)
    except ConfigurationError as e:
        if e.field == 'generation':
            return False  # changed meanwhile; the next use adopts again
        raise
    log.info(f'Credential {config_id} in project {project_id} now uses the default OAuth app {app_id}')
    return True


def apply_oauth_app(payload: dict, config_type: str | None, project_id: int | None, unsecret: bool) -> None:
    """Fill a Default-mode credential's client from its app, in place. Custom credentials are untouched."""
    if not uses_oauth_app(config_type, payload):
        return
    for field in APP_CLIENT_FIELDS:
        payload.pop(field, None)
    payload.update(resolve_oauth_app(app_reference(payload), project_id, config_type, unsecret))


def reject_shared(config_type: str | None, shared) -> None:
    """Teams/Outlook/SharePoint credentials are never shared: each project gets its admin apps instead."""
    if config_type in PAT_CAPABLE_TYPES:
        return  # their PAT form is shareable; the OAuth form is checked in strip_app_client_fields
    if config_type in OAUTH_APP_TOOLKIT_TYPES and shared:
        raise ConfigurationError('shared', f'{config_type.capitalize()} credentials cannot be shared')


def strip_app_client_fields(config_type: str | None, data: dict | None, project_id: int | None = None,
                            previous: dict | None = None) -> None:
    """Default mode stores the reference only, so a later admin change reaches the credential.

    The credential's own client fields from ``previous`` (stored before) are kept: they are not
    used while it points at an app, and Custom app brings them back.
    """
    if isinstance(data, dict):
        data.pop('app_error', None)  # added on read only
    if not uses_oauth_app(config_type, data):
        return
    for field in APP_CLIENT_FIELDS:
        data.pop(field, None)
    for field in APP_CLIENT_FIELDS:
        if (previous or {}).get(field) is not None:
            data[field] = previous[field]
    config = _load_app(app_reference(data))
    reason = unavailable_reason(_app_view(config) if config else None, project_id, config_type)
    if reason:
        raise ConfigurationError(APP_REFERENCE_FIELD, reason)
    _check_instance_match(config.data or {}, data, config_type)


# Fixed API host of a provider whose token the credential's base_url receives (#7923)
FIXED_API_BASE = {GITHUB: 'https://api.github.com', GITHUB_APP: 'https://api.github.com'}


def _check_instance_match(app: dict, data: dict, config_type: str | None = None) -> None:
    """A Data Center app signs in at its own instance: the credential must point at that instance."""
    fixed = FIXED_API_BASE.get(app.get('provider'))
    if fixed and (data.get('base_url') or fixed).strip().rstrip('/').lower() != fixed:
        raise ConfigurationError('base_url', f"The selected app signs in at github.com; the base URL must be {fixed}")
    if app.get('provider') in GITHUB_PROVIDERS and provider_of(app).self_hosted:
        _pin_ghes_api_base(app, data)
        return
    if app.get('provider') in GITLAB_PROVIDERS:
        _pin_gitlab_url(app, data)
        return
    if config_type == 'bitbucket':
        _pin_bitbucket_url(app, data)
        return
    if not provider_of(app).self_hosted or not data.get('base_url'):
        return
    try:
        base = urlparse(normalize_instance_url(data['base_url']))
    except ValueError as e:
        raise ConfigurationError('base_url', str(e)) from e
    if not is_under_instance(base.geturl(), app.get('instance_url') or ''):
        raise ConfigurationError(
            'base_url', f"The selected app signs in at {app.get('instance_url')}; the base URL must be under it")


def _pin_ghes_api_base(app: dict, data: dict) -> None:
    # Sign-in, toolkit and revoke probe must all use the same API base: <instance>/api/v3
    api_base = f"{(app.get('instance_url') or '').rstrip('/')}/api/v3"
    given = (data.get('base_url') or '').strip().rstrip('/')
    if given and given.lower() != api_base.lower():
        raise ConfigurationError('base_url', f"The selected app signs in at {app.get('instance_url')}; the base URL must be {api_base}")
    data['base_url'] = api_base


def _pin_gitlab_url(app: dict, data: dict) -> None:
    # The GitLab credential's `url` is the web address the token belongs to; blank takes the app's
    expected = 'https://gitlab.com' if app.get('provider') == GITLAB else (app.get('instance_url') or '').rstrip('/')
    given = (data.get('url') or '').strip().rstrip('/')
    if given and given.lower() != expected.lower():
        raise ConfigurationError('url', f"The selected app signs in at {expected}; the GitLab URL must be {expected}")
    data['url'] = expected


BITBUCKET_CLOUD_API = 'https://api.bitbucket.org'


def _pin_bitbucket_url(app: dict, data: dict) -> None:
    # Cloud takes signed-in calls on its API host only; a Data Center token belongs to the app's instance
    given = (data.get('url') or '').strip().rstrip('/')
    if app.get('provider') == BITBUCKET_CLOUD:
        expected, allowed = BITBUCKET_CLOUD_API, ('', 'https://bitbucket.org', BITBUCKET_CLOUD_API)
    else:
        expected = (app.get('instance_url') or '').rstrip('/')
        allowed = ('', expected.lower())
    if given.lower() not in allowed:
        raise ConfigurationError('url', f"The selected app signs in at {expected}; the Bitbucket URL must be {expected}")
    data['url'] = expected


def is_under_instance(base_url: str, instance_url: str) -> bool:
    """Same scheme, host and port, and a path at or below the instance path (whole segments only)."""
    if not instance_url:
        return False
    return base_url == instance_url or base_url.startswith(instance_url.rstrip('/') + '/')


def decorate_credentials(items: list[dict], project_id: int | None) -> None:
    """Show a Default-mode credential's non-secret settings (client ID, authority, scopes) on read.

    Token keys and login buttons are keyed by ``oauth_discovery_endpoint``, so reads carry the
    app's current value. ``app_error`` reports an app that can no longer serve the credential.
    """
    cache = {}
    for item in items:
        data = item.get('data')
        if not isinstance(data, dict):
            continue
        # A winning Default app replaces what the credential stores (R8); its own client fields
        # stay in the database but are not shown
        adopted = adopt_default_app(data, item.get('type'), item.get('project_id'))
        if adopted:
            for field in (*APP_CLIENT_FIELDS, 'refresh_token'):
                data.pop(field, None)
            _announce_adoption(item.get('project_id'), item.get('id'), adopted)
        if not uses_oauth_app(item.get('type'), data):
            continue
        app_id = app_reference(data)
        if app_id not in cache:
            config = _load_app(app_id)
            cache[app_id] = _app_view(config) if config else None
        app = cache[app_id]
        # R6: the credential's own project decides, not the project it is listed from
        reason = unavailable_reason(app, item.get('project_id') or project_id, item.get('type'))
        data.pop('client_secret', None)
        if app:
            data['client_id'] = app.get('client_id')
            if provider_of(app).uses_discovery_endpoint:
                data['oauth_discovery_endpoint'] = app.get('oauth_discovery_endpoint')
            if app.get('instance_url'):
                data['instance_url'] = app['instance_url']
            data['auto_refresh_token'] = app.get('auto_refresh_token', True)
            scopes = (app.get('scopes') or {}).get(item.get('type'))
            if scopes:
                data['scopes'] = list(scopes)
        if reason:
            data['app_error'] = reason


# Every credential read resolves apps (R2, R8), so the few app rows are read once per process and
# reused briefly. Admin writes clear it at once in this process; other processes see a change
# within APPS_CACHE_SECONDS.
APPS_CACHE_SECONDS = 5
_apps_cache = {'at': 0.0, 'rows': None}


def invalidate_apps_cache() -> None:
    _apps_cache.update(at=0.0, rows=None)


def _public_apps() -> list[Configuration]:
    now = time.monotonic()
    if _apps_cache['rows'] is not None and now - _apps_cache['at'] < APPS_CACHE_SECONDS:
        return _apps_cache['rows']
    public_project_id = get_public_project_id()
    with db.get_session(public_project_id) as session:
        rows = session.query(Configuration).filter_by(
            type=OAUTH_APP_TYPE, project_id=public_project_id,
        ).order_by(Configuration.created_at).all()
    _apps_cache.update(at=now, rows=rows)
    return rows


def _usable_apps(project_id: int, toolkit_type: str | None) -> list[dict]:
    usable = []
    for config in _public_apps():
        app = _app_view(config)
        if not unavailable_reason(app, project_id, toolkit_type):
            usable.append({**app, '_config': config})
    return _active_tier(usable, project_id)


def _sign_in_view(app: dict, toolkit_type: str) -> dict:
    """What the browser needs to open the provider's consent page (#7919); the code is exchanged in Main."""
    provider = provider_of(app)
    try:
        authorize, token = authorize_endpoint(app), pinned_token_endpoint(app)
    except ValueError:
        return {}
    wanted = consent_scopes(app, toolkit_type)
    return {'authorize_endpoint': authorize, 'token_endpoint': token,
            'authorize_params': dict(provider.authorize_params), 'sign_in_scopes': wanted,
            'pkce': provider.supports_pkce, 'provider_label': provider.label, 'uses_scopes': provider.uses_scopes}


def list_available_apps(project_id: int, toolkit_type: str | None = None) -> list[dict]:
    """Apps of the active tier a project member may pick (credential type's provider), without secrets.

    Only the Default app when the tier has one (the others are cut), else only its non-default apps,
    so the UI needs no filtering: more than one row is a picker, one Default row hides the switcher.
    """
    result = []
    for app in _usable_apps(project_id, toolkit_type):
        config = app['_config']
        scopes = app.get('scopes') or {}
        result.append({
            'id': str(config.uuid),
            'name': config.label,
            'provider': app.get('provider') or MICROSOFT_ENTRA,
            'client_id': app.get('client_id'),
            'oauth_discovery_endpoint': app.get('oauth_discovery_endpoint'),
            'instance_url': app.get('instance_url'),
            'is_default': bool(app.get('is_default')),
            'scopes': scopes.get(toolkit_type, []) if toolkit_type else scopes,
            'auto_refresh_token': app.get('auto_refresh_token', True),
            **(_sign_in_view(app, toolkit_type) if toolkit_type in PAT_CAPABLE_TYPES else {}),
        })
    if toolkit_type in PAT_CAPABLE_TYPES:
        return result  # Cloud and Data Center apps serve different sites: the user picks the matching one
    return [row for row in result if row['is_default']] or result


def credential_mode(apps: list[dict]) -> str:
    """How the Teams/Outlook/SharePoint credential form behaves for a project.

    ``custom``: no usable app, so the form is a plain Custom app form with no switcher.
    ``default``: an app is marked default, so users get it and nothing to choose.
    ``choice``: apps exist but none is the default, so users pick Default app or Custom app.
    """
    if not apps:
        return 'custom'
    return 'default' if any(app.get('is_default') for app in apps) else 'choice'


# AADSTS codes from a client-credentials request that pin down what is wrong with an app
_ENTRA_CHECK_ERRORS = {
    7000215: 'The client secret is wrong. Paste the secret Value, not its Secret ID.',
    7000222: 'The client secret has expired. Create a new one and replace it here.',
    700016: 'No app with this client ID exists in the tenant of the discovery endpoint.',
    90002: 'The tenant in the OAuth discovery endpoint does not exist.',
    900023: 'The tenant in the OAuth discovery endpoint is not valid.',
}


def check_app_connection(data: dict) -> dict:
    """Verify an app's client ID, secret and authority the way its provider allows."""
    check = _CONNECTION_CHECKS.get(data.get('provider') or MICROSOFT_ENTRA)
    if check is None or not provider_of(data).supports_check_connection:
        return {'success': False, 'message': 'Test connection is not available for this provider'}
    return check(data)


def _check_entra_connection(data: dict) -> dict:
    """Verify an Entra app's client ID, secret and authority with a client-credentials token request.

    No user signs in, so delegated scopes are not checked; Microsoft only confirms that the
    secret belongs to the app. A tenant whose policies block app-only tokens (common with
    ``/organizations``) cannot confirm the secret this way and is reported as a warning.
    """
    import requests
    secret = VaultClient(get_public_project_id()).unsecret(data.get('client_secret'))
    try:
        response = requests.post(token_endpoint(data), timeout=15, data={
            'grant_type': 'client_credentials', 'client_id': data.get('client_id'),
            'client_secret': secret, 'scope': 'https://graph.microsoft.com/.default',
        })
        body = response.json()
    except Exception as e:  # pylint: disable=W0703
        log.warning(f'Entra app check failed: {e}')
        return {'success': False, 'message': 'Microsoft sign-in could not be reached'}
    if body.get('access_token'):
        return {'success': True, 'message': 'The client ID and secret are valid'}
    codes = body.get('error_codes') or []
    for code in codes:
        if code in _ENTRA_CHECK_ERRORS:
            return {'success': False, 'message': _ENTRA_CHECK_ERRORS[code]}
    # The client was authenticated; only issuing an app-only token was refused
    if body.get('error') in ('invalid_grant', 'unauthorized_client', 'invalid_scope'):
        return {'success': True, 'warning': True, 'message': (
            'Microsoft accepted the request but would not issue an app-only token, so the secret could not '
            'be fully confirmed. Use a tenant-specific discovery endpoint, or confirm with a user sign-in. '
            f"({(body.get('error_description') or '').split(chr(10))[0][:160]})")}
    return {'success': False, 'message': (body.get('error_description') or 'Unexpected response').split('\r\n')[0][:300]}


def _check_github_connection(data: dict) -> dict:
    """A dummy code with the app's client: GitHub names a wrong secret before it looks at the code."""
    import requests
    secret = VaultClient(get_public_project_id()).unsecret(data.get('client_secret'))
    try:
        response = requests.post(token_endpoint(data), timeout=15, headers={'Accept': 'application/json'},
                                 allow_redirects=False, data={'client_id': data.get('client_id'),
                                                              'client_secret': secret, 'code': 'elitea-check'})
        body = response.json()
    except Exception as e:  # pylint: disable=W0703
        log.warning(f'GitHub app check failed: {type(e).__name__}')
        return {'success': False, 'message': 'GitHub could not be reached'}
    error = body.get('error') if isinstance(body, dict) else None
    if error == 'bad_verification_code':
        return {'success': True, 'message': 'The client ID and secret are valid'}
    if error == 'incorrect_client_credentials':
        return {'success': False, 'message': 'GitHub refused the client ID or secret'}
    return {'success': False, 'message': f"Unexpected answer from GitHub ({error or response.status_code})"}


def _check_gitlab_connection(data: dict) -> dict:
    """A dummy code with the app's client: GitLab checks the client (401 invalid_client) before the code."""
    import requests
    secret = VaultClient(get_public_project_id()).unsecret(data.get('client_secret'))
    try:
        response = requests.post(token_endpoint(data), timeout=15, allow_redirects=False, data={
            'grant_type': 'authorization_code', 'client_id': data.get('client_id'), 'client_secret': secret,
            'code': 'elitea-check', 'redirect_uri': 'https://elitea.invalid/check'})
        body = response.json()
    except Exception as e:  # pylint: disable=W0703
        log.warning(f'GitLab app check failed: {type(e).__name__}')
        return {'success': False, 'message': 'GitLab could not be reached'}
    error = body.get('error') if isinstance(body, dict) else None
    if error == 'invalid_grant':
        return {'success': True, 'message': 'The client ID and secret are valid'}
    if error == 'invalid_client':
        return {'success': False, 'message': 'GitLab refused the client ID or secret'}
    return {'success': False, 'message': f"Unexpected answer from GitLab ({error or response.status_code})"}


def _check_bitbucket_connection(data: dict) -> dict:
    """A dummy code with the app's client: Bitbucket Cloud checks the client before the code."""
    import requests
    secret = VaultClient(get_public_project_id()).unsecret(data.get('client_secret'))
    try:
        response = requests.post(token_endpoint(data), timeout=15, allow_redirects=False, data={
            'grant_type': 'authorization_code', 'client_id': data.get('client_id'), 'client_secret': secret,
            'code': 'elitea-check'})
        body = response.json()
    except Exception as e:  # pylint: disable=W0703
        log.warning(f'Bitbucket app check failed: {type(e).__name__}')
        return {'success': False, 'message': 'Bitbucket could not be reached'}
    error = body.get('error') if isinstance(body, dict) else None
    if error == 'invalid_grant':
        return {'success': True, 'message': 'The client ID and secret are valid'}
    # An unknown client ID is reported as invalid_request, a wrong secret as unauthorized_client
    if error in ('unauthorized_client', 'invalid_client', 'invalid_request'):
        return {'success': False, 'message': 'Bitbucket refused the client ID or secret'}
    return {'success': False, 'message': f"Unexpected answer from Bitbucket ({error or response.status_code})"}


def _check_figma_connection(data: dict) -> dict:
    """A dummy code with the app's client: Figma checks the client (401 invalid_client) before the code."""
    import requests
    secret = VaultClient(get_public_project_id()).unsecret(data.get('client_secret'))
    try:
        response = requests.post(token_endpoint(data), timeout=15, allow_redirects=False, data={
            'grant_type': 'authorization_code', 'client_id': data.get('client_id'), 'client_secret': secret,
            'code': 'elitea-check', 'redirect_uri': 'https://elitea.invalid/check'})
        body = response.json()
    except Exception as e:  # pylint: disable=W0703
        log.warning(f'Figma app check failed: {type(e).__name__}')
        return {'success': False, 'message': 'Figma could not be reached'}
    error = body.get('error') if isinstance(body, dict) else None
    if error == 'invalid_grant':
        return {'success': True, 'message': 'The client ID and secret are valid'}
    if error == 'invalid_client':
        return {'success': False, 'message': 'Figma refused the client ID or secret'}
    return {'success': False, 'message': f"Unexpected answer from Figma ({error or response.status_code})"}


_CONNECTION_CHECKS = {MICROSOFT_ENTRA: _check_entra_connection,
                      BITBUCKET_CLOUD: _check_bitbucket_connection,
                      FIGMA: _check_figma_connection,
                      **{provider_id: _check_gitlab_connection for provider_id in GITLAB_PROVIDERS},
                      **{provider_id: _check_github_connection for provider_id in GITHUB_PROVIDERS}}


def admin_view(config: Configuration | dict) -> dict:
    """An app as the Admin Portal sees it: the secret is reported as set, never returned."""
    if isinstance(config, dict):
        data, label, uuid_value, config_id = config.get('data') or {}, config.get('label'), config.get('uuid'), config.get('id')
        created_at, updated_at = config.get('created_at'), config.get('updated_at')
    else:
        data, label, uuid_value, config_id = config.data or {}, config.label, config.uuid, config.id
        created_at, updated_at = config.created_at, config.updated_at
    view = {key: value for key, value in data.items() if key != 'client_secret'}
    if view.get('credential_types') is None:
        # The types an unset list means, so the dialog shows opt-in types (ms_graph) as off
        view['credential_types'] = list(default_credential_types(provider_of(data)))
    view.update(
        id=str(uuid_value), config_id=config_id, name=label, provider=data.get('provider') or MICROSOFT_ENTRA,
        client_secret_set=bool(data.get('client_secret')),
        created_at=str(created_at) if created_at else None,
        updated_at=str(updated_at) if updated_at else None,
    )
    return view


def list_admin_apps() -> list[dict]:
    invalidate_apps_cache()  # the Admin Portal always shows the stored state
    return [admin_view(config) for config in _public_apps()]


def validated_app_data(values: dict, existing: dict | None = None) -> dict:
    """Validate admin input; an empty or omitted secret keeps the stored one (write-only field)."""
    values = {k: v for k, v in (values or {}).items() if k in OAuthApp.model_fields}
    secret = values.get('client_secret')
    if not secret or (isinstance(secret, str) and not secret.strip()):
        if not existing or not existing.get('client_secret'):
            raise ConfigurationError('client_secret', 'Client secret is required')
        values['client_secret'] = existing['client_secret']
    stored = {k: v for k, v in (existing or {}).items() if k in OAuthApp.model_fields}
    if existing is not None and values.get('provider') and values['provider'] != (stored.get('provider') or MICROSOFT_ENTRA):
        raise ConfigurationError('provider', 'The provider of an app cannot be changed')
    if existing is not None and 'instance_url' in values and stored.get('instance_url') and \
            _same_instance(values.get('instance_url'), stored['instance_url']) is False:
        # Logins and the secret belong to that host: a new instance is a new app
        raise ConfigurationError('instance_url', 'The instance URL of an app cannot be changed; create a new app')
    if not (values.get('allowed_project_ids') if 'allowed_project_ids' in values else stored.get('allowed_project_ids')):
        raise ConfigurationError('allowed_project_ids', 'Select at least one project')
    try:
        app = OAuthApp.model_validate({**stored, **values})
    except ValidationError as e:
        raise handle_validation_error(e) from e
    data = app.model_dump(mode='python')
    data['scopes'] = _checked_scopes(data)
    data['client_secret'] = app.client_secret.get_secret_value()
    return data


def _same_instance(given, stored) -> bool:
    try:
        return normalize_instance_url(given) == stored
    except ValueError:
        return False


def purge_replaced_secret(old_reference: str | None, new_reference: str | None) -> None:
    if old_reference and old_reference != new_reference:
        try:
            purge_secrets(project_id=get_public_project_id(), secrets_to_delete=[old_reference])
        except Exception as e:  # pylint: disable=W0703
            log.warning(f'Failed to purge a replaced OAuth app secret: {e}')
