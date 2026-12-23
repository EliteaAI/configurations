import uuid as uuidlib

from pydantic import SecretStr, ValidationError
from sqlalchemy import func, cast, Integer, Boolean, and_, desc, asc
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Query
from sqlalchemy import select

from .common_utils import get_personal_project_id, get_public_project_id
from .local_tools import db, store_secrets, purge_secrets, event_manager, log, VaultClient
from .models.configuration import Configuration
from .models.pd.configuration import (
    ConfigurationCreate, ConfigurationDetails, ConfigurationCreateRpc, ConfigurationList
)
from .models.pd.registry import CONFIG_TYPE_REGISTRY, owned_entry
from .exceptions import ConfigurationError, handle_validation_error
from .folder_access import folder_exclusion_clause
from .oauth_apps import OAUTH_APP_TOOLKIT_TYPES, apply_oauth_app, record_login_client, reject_shared, resolve_on_use, strip_app_client_fields, decorate_credentials, stored_login_oauth
from .models.pd.registry import ADMIN_MANAGED_TYPES

# Credentials whose login only Main reads and writes: the refresh token never reaches a browser or a toolkit (#7917)
# Live: types declared by SDK schemas (metadata.oauth) join on registration (#7920)
class _ServerSavedLoginTypes(frozenset):
    """mcp_login, dataverse and every type an OAuth provider serves right now."""

    def __contains__(self, key):
        return frozenset.__contains__(self, key) or key in OAUTH_APP_TOOLKIT_TYPES

    def __iter__(self):
        return iter(sorted({*frozenset.__iter__(self), *OAUTH_APP_TOOLKIT_TYPES}))

    def __sub__(self, other):
        return frozenset(t for t in self if t not in other)


SERVER_SAVED_LOGIN_TYPES = _ServerSavedLoginTypes({"mcp_login", "dataverse"})
# Main refreshes these mid-run (#7918), so their refresh token and client secret never reach a toolkit
PLATFORM_REFRESHED_TYPES = frozenset({"dataverse", "outlook", "teams", "sharepoint", "ms_graph", "jira", "confluence",
                                      "github", "gitlab", "ado", "bitbucket", "figma"})
EXPANSION_HIDDEN_LOGIN_TYPES = frozenset({"mcp_login", *PLATFORM_REFRESHED_TYPES})
# The login part of a credential: written by the sign-in exchange only, never by a credential POST/PUT
LOGIN_ONLY_FIELDS = ("refresh_token", "account")
# Non-secret sign-in facts (account, Atlassian cloud_id) live in meta: the credential schemas have no such fields
LOGIN_META_KEY = "login"
LOGIN_WRITE_REFUSED = "The login is set by Sign in only; refresh_token cannot be written through the credential API"


def hide_stored_login(item: dict) -> dict:
    """Replace a read credential's stored login by `saved_login: bool`; the token itself never leaves Main."""
    data = item.get('data')
    if item.get('type') in SERVER_SAVED_LOGIN_TYPES and isinstance(data, dict):
        data['saved_login'] = bool(data.pop('refresh_token', None))
    return item


def keep_stored_login(config_type: str | None, previous: dict | None, new: dict | None) -> None:
    """An edit cannot carry the login, so the stored one stays unless a bound setting changes (#7491)."""
    if config_type not in SERVER_SAVED_LOGIN_TYPES or not isinstance(new, dict):
        return
    new.pop('saved_login', None)
    for key in LOGIN_ONLY_FIELDS:
        if key in (previous or {}) and key not in new:
            new[key] = previous[key]


def keep_login_meta(config_type: str | None, previous_meta: dict | None, new_meta: dict | None) -> dict | None:
    """The browser echoes meta back on save; the sign-in facts in it are the stored ones, never the caller's."""
    if config_type not in SERVER_SAVED_LOGIN_TYPES or not isinstance(new_meta, dict):
        return new_meta
    new_meta = {k: v for k, v in new_meta.items() if k != LOGIN_META_KEY}
    if (previous_meta or {}).get(LOGIN_META_KEY):
        new_meta[LOGIN_META_KEY] = previous_meta[LOGIN_META_KEY]
    return new_meta


def parse_ids_filter(ids: str | list | None, max_ids: int = 100) -> list[int]:
    """
    Parse and validate an IDs filter parameter.

    Args:
        ids: Comma-separated string or list of IDs
        max_ids: Maximum number of IDs allowed (default 100)

    Returns:
        List of integer IDs, capped at max_ids
    """
    if not ids:
        return []
    if isinstance(ids, str):
        ids = [int(id_str.strip()) for id_str in ids.split(',') if id_str.strip().isdigit()]
    return ids[:max_ids]


def _is_password_schema(schema: dict) -> bool:
    if schema.get('format') == 'password':
        return True
    return any(
        option.get('format') == 'password'
        for option in schema.get('anyOf', [])
        if isinstance(option, dict)
    )


def _process_secret_value(value, schema: dict):
    if _is_password_schema(schema):
        if value and not (
            isinstance(value, str)
            and value.startswith('{{secret.')
            and value.endswith('}}')
        ):
            return value if isinstance(value, SecretStr) else SecretStr(value)
        return value

    if isinstance(value, dict):
        properties = schema.get('properties', {})
        additional_properties = schema.get('additionalProperties')
        for nested_key, nested_value in list(value.items()):
            nested_schema = properties.get(nested_key)
            if nested_schema is None and isinstance(additional_properties, dict):
                nested_schema = additional_properties
            if isinstance(nested_schema, dict):
                value[nested_key] = _process_secret_value(nested_value, nested_schema)

    return value


def _process_secret_fields(data: dict, data_properties: dict, config_type: str) -> None:
    """
    Process data fields to identify and convert secret/password fields to SecretStr.
    
    This utility function is used by both create_configuration and update_configuration
    to ensure consistent handling of secret fields.
    
    Args:
        data: Dictionary containing configuration data fields
        data_properties: Schema properties for the data fields (not the full config schema)
        config_type: Type of configuration (for error messages)
    
    Raises:
        ConfigurationError: If a field is not valid for the configuration type
    """
    for key, value in list(data.items()):
        if key in data_properties:
            data[key] = _process_secret_value(value, data_properties[key])
        else:
            raise ConfigurationError(key, f"Property '{key}' is not valid for configuration type '{config_type}'")


def assert_write_allowed(type_name, title: str | None, owner: str | None = None) -> None:
    """Refuse a write of an owned type or an owned title when owner names another plugin than the entry's owner.

    owner is a convention of trusted RPC callers, not an identity check. A caller that passes no owner is let
    through with a warning, because configurations may deploy before the owning plugin passes its name; refuse a
    missing owner once every owning plugin passes it.
    """
    entry = owned_entry(type_name, title)
    if not entry:
        return
    if owner is None:
        log.warning('Write of owned configuration type %s (title %s) without an owner', type_name, title)
    elif entry.managed_by != owner:
        raise ConfigurationError('type', f'{entry.type} is managed by {entry.managed_by}')


def create_configuration(payload: dict, owner: str | None = None) -> Configuration:
    """
    Create a new configuration entity in the database from payload.
    An owned type or an owned title is refused unless owner names its owner plugin.
    Returns the created Configuration instance.
    """
    from .routing_access import validate_routing_write
    assert_write_allowed(payload.get('type'), payload.get('elitea_title'), owner)
    payload = validate_routing_write(payload.get('type'), payload.get('project_id'), payload)
    reject_shared(payload.get('type'), payload.get('shared'))
    if isinstance(payload.get('data'), dict):
        payload = {**payload, 'data': dict(payload['data'])}
        strip_app_client_fields(payload.get('type'), payload['data'], payload.get('project_id'))
    try:
        parsed = ConfigurationCreate.model_validate(payload)
    except ValidationError as ve:
        raise handle_validation_error(ve)
    except ValueError as e:
        raise ConfigurationError("payload", str(e))

    if not parsed._entry.model:
        # Extract data properties from the full config schema
        data_properties = parsed._entry.config_schema["properties"]
        _process_secret_fields(parsed.data, data_properties, parsed.type)

    created_secrets = store_secrets(parsed)
    with db.get_session(parsed.project_id) as session:
        config = parsed.make_db_model()
        session.add(config)
        try:
            session.commit()
            session.refresh(config)
            result = ConfigurationDetails.model_validate(config).model_dump(mode='json')
            event_manager.fire_event('configuration_created', result)

            # If an LLM model is marked as a tier model, make it the tier default (last write wins).
            # This keeps tier-default dropdowns in sync without requiring manual selection.
            if parsed.type == 'llm_model':
                try:
                    model_name = str((parsed.data or {}).get('name') or '').strip()
                    model_project_id = int(parsed.project_id)
                    secrets_to_update = {}

                    if (parsed.data or {}).get('low_tier') is True and model_name:
                        secrets_to_update['default_llm_low_tier_model_name'] = model_name
                        secrets_to_update['default_llm_low_tier_model_project_id'] = model_project_id

                    if (parsed.data or {}).get('high_tier') is True and model_name:
                        secrets_to_update['default_llm_high_tier_model_name'] = model_name
                        secrets_to_update['default_llm_high_tier_model_project_id'] = model_project_id

                    if secrets_to_update:
                        vault_client = VaultClient.from_project(parsed.project_id)
                        secrets = vault_client.get_secrets()
                        secrets.update(secrets_to_update)
                        vault_client.set_secrets(secrets)
                except Exception as e:
                    log.warning(f"Failed to set tier defaults for created model: {e}")

            return result
        except IntegrityError as ie:
            purge_secrets(project_id=parsed.project_id, secrets_to_delete=created_secrets)
            if "elitea_title" in str(ie) or "unique" in str(ie).lower():

                raise ConfigurationError("elitea_title", f"Credential with ID '{parsed.elitea_title}' already exists")
            else:
                log.error(f"IntegrityError during configuration creation: {str(ie)}")
                raise ConfigurationError("database", f"Database error")


def create_if_not_exists(payload: dict, owner: str | None = None) -> tuple[dict, bool]:
    """
    Create configuration if such title does not exist. owner is the calling plugin, see create_configuration.
    Returns (config, created: bool)
    """
    from .local_tools import log
    log.debug(f'create_if_not_exists called with elitea_title={payload.get("elitea_title")}')

    project_id = payload.get('project_id')
    elitea_title = payload.get('elitea_title')

    if not project_id or not elitea_title:
        raise ConfigurationError("payload", "project_id and elitea_title are required")

    # Check if configuration already exists
    with db.get_session(project_id) as session:
        existing = session.query(Configuration).filter_by(elitea_title=elitea_title).first()
        if existing:
            log.info(f'Configuration {elitea_title} already exists')
            return ConfigurationDetails.model_validate(existing).model_dump(mode='json'), False

    # Doesn't exist - create it using create_configuration which handles secrets properly
    try:
        config = create_configuration(payload, owner=owner)
        result = ConfigurationDetails.model_validate(config).model_dump(mode='json')
        return result, True
    except Exception:
        log.exception('create_if_not_exists failed during creation')
        raise


def delete_configuration(project_id: int, config_id: int, owner: str | None = None):
    """
    Delete a configuration by id.
    Returns the serialized configuration dict on success, or None if not found.
    The configuration_deleted event fires only after a successful commit.
    """
    with db.get_session(project_id) as session:
        config = session.query(Configuration).filter_by(id=config_id).first()
        if not config:
            return None
        from .routing_access import validate_routing_write
        assert_write_allowed(config.type, None, owner)
        validate_routing_write(config.type, project_id, {}, existing={
            'data': config.data, 'elitea_title': config.elitea_title,
        }, deleting=True)
        data = ConfigurationDetails.model_validate(config).model_dump(mode='json')
        session.delete(config)
        session.commit()
    event_manager.fire_event('configuration_deleted', data)
    return data


TIER_DEFAULT_KEYS = {
    'low_tier': ('default_llm_low_tier_model_name', 'default_llm_low_tier_model_project_id'),
    'high_tier': ('default_llm_high_tier_model_name', 'default_llm_high_tier_model_project_id'),
}


def tier_default_candidates(previous_data: dict, data: dict) -> list:
    """Tier flags whose default may move to this model: the flag was just turned on, or the model was renamed."""
    name = str(data.get('name') or '').strip()
    if not name:
        return []
    renamed = name != str(previous_data.get('name') or '').strip()
    return [
        flag for flag in TIER_DEFAULT_KEYS
        if data.get(flag) is True and (previous_data.get(flag) is not True or renamed)
    ]


def tier_default_updates(previous_data: dict, data: dict, project_id: int, secrets: dict) -> dict:
    """Point a tier default at this model only when its flag turns on, or when it is the default being renamed."""
    name = str(data.get('name') or '').strip()
    previous_name = str(previous_data.get('name') or '').strip()
    updates = {}
    for flag in tier_default_candidates(previous_data, data):
        name_key, project_key = TIER_DEFAULT_KEYS[flag]
        turned_on = previous_data.get(flag) is not True
        is_renamed_default = (
            secrets.get(name_key) == previous_name and str(secrets.get(project_key)) == str(project_id)
        )
        if turned_on or is_renamed_default:
            updates[name_key] = name
            updates[project_key] = project_id
    return updates


# A stored login (refresh_token) was issued for these settings: once one changes, the token is refused
# by the identity provider or belongs to another app, so an edit that keeps the old token drops it (#7491)
LOGIN_BOUND_FIELDS = ('url', 'tenant_id', 'client_id', 'client_secret', 'oauth_discovery_endpoint',
                      'oauth_app_id', 'token_endpoint', 'resource', 'base_url', 'organization_url')


def _is_secret_reference(value) -> bool:
    return isinstance(value, str) and value.startswith('{{secret.') and value.endswith('}}')


def _bound_value_changed(old, new, unsecret=None) -> bool:
    old = old.get_secret_value() if isinstance(old, SecretStr) else old
    new = new.get_secret_value() if isinstance(new, SecretStr) else new
    old, new = (v.strip() if isinstance(v, str) else v for v in (old, new))
    if (old or None) == (new or None):
        return False
    # A retyped secret replaces the vault reference: compare what the reference holds
    if unsecret and _is_secret_reference(old) and isinstance(new, str) and not _is_secret_reference(new):
        try:
            return unsecret(old) != new
        except Exception:  # pylint: disable=W0703
            return True
    return True


def _unsecret_value(project_id: int, reference: str):
    return VaultClient(project_id).unsecret({'value': reference})['value']


def drop_unbound_login(previous_data: dict | None, new_data: dict | None, unsecret=None) -> str | None:
    """Remove the stored login from ``new_data`` when the write keeps it but changes a setting it is bound to.

    Returns the dropped refresh token (as stored), or None. A write that itself sets or clears the login
    (Login, Logout, token rotation) is left alone.
    """
    previous, new = previous_data or {}, new_data
    old_login = previous.get('refresh_token')
    if not old_login or not isinstance(new, dict) or new.get('refresh_token') != old_login:
        return None
    if not any(_bound_value_changed(previous.get(k), new.get(k), unsecret) for k in LOGIN_BOUND_FIELDS):
        return None
    new.pop('refresh_token', None)
    return old_login


def update_configuration(project_id: int, config_id: int, update_payload: dict,
                         expected_generation: int | None = None, owner: str | None = None,
                         keep_generation: bool = False, expected_refresh_token: str | None = None,
                         expected_login_reference=False) -> dict:
    """
    Update an existing configuration entity in the database.
    Properly handles secret fields by storing them in vault.
    Every change to `data` increments `generation`, unless `keep_generation` (a token rotation: the login is
    not what an approval covers); when `expected_generation` is given and differs
    from the stored one, nothing is changed and ConfigurationError("generation", ...) is raised.
    `expected_refresh_token` pins the stored login: it is compared under a row lock, in the write's own transaction.
    `expected_login_reference` pins the stored login reference as read (None = no login); False means no pin.
    Returns the updated configuration as a dict.
    """

    status_changed = 'status_ok' in update_payload or 'status_logs' in update_payload
    with db.get_session(project_id) as session:
        query = session.query(Configuration).filter_by(id=config_id)
        if expected_refresh_token is not None or expected_login_reference is not False:
            query = query.with_for_update()  # a rotation keeps the generation, so the token check must be atomic
        config: Configuration = query.first()
        if not config:
            raise ValueError(f"Configuration with id {config_id} not found")
        if expected_generation is not None and config.generation != expected_generation:
            raise ConfigurationError("generation", "Configuration was modified concurrently")
        if expected_refresh_token is not None:
            stored = (config.data or {}).get('refresh_token')
            if not stored or _unsecret_value(project_id, stored) != expected_refresh_token:
                raise ConfigurationError("refresh_token", "Stored login was changed concurrently")
        if expected_login_reference is not False and (config.data or {}).get('refresh_token') != expected_login_reference:
            raise ConfigurationError("refresh_token", "The login changed meanwhile; reload the credential and save again")

        from .routing_access import validate_routing_write
        new_title = update_payload.get('elitea_title')
        # A record that already carries a reserved title stays editable; only a change to one is refused
        assert_write_allowed(config.type, new_title if new_title != config.elitea_title else None, owner)
        update_payload = validate_routing_write(config.type, project_id, update_payload, existing={
            'data': config.data, 'elitea_title': config.elitea_title,
        })

        reject_shared(config.type, update_payload.get('shared'))

        old_elitea_title = config.elitea_title
        previous_data = dict(config.data or {})
        dropped_login = None

        # If data is being updated, handle secret fields
        if 'data' in update_payload:
            # Get the configuration type registry entry
            entry = CONFIG_TYPE_REGISTRY.get(config.type)
            strip_app_client_fields(config.type, update_payload['data'], project_id, previous=config.data)
            dropped_login = drop_unbound_login(previous_data, update_payload['data'],
                                               unsecret=lambda ref: _unsecret_value(project_id, ref))
            if dropped_login:
                log.info(f'Credential {config_id} in project {project_id}: login settings changed, stored login removed')
                current_meta = update_payload.get('meta', getattr(config, 'meta', None)) or {}
                if LOGIN_META_KEY in current_meta:
                    update_payload['meta'] = _login_meta_update(current_meta, {})
            if config.type in OAUTH_APP_TOOLKIT_TYPES:
                meta = record_login_client(config.type, update_payload['data'], config.data,
                                           update_payload.get('meta', config.meta), project_id)
                if meta is not None:
                    update_payload['meta'] = meta
            if entry:
                # data is replaced wholesale, so validate it exactly as create does (raw, before secret handling)
                if config.type != 'service_prompt' and entry.model and hasattr(entry.model, 'model_validate'):
                    try:
                        validated = entry.model.model_validate(update_payload['data'])
                    except ValidationError as ve:
                        raise handle_validation_error(ve)
                    if config.type == 'llm_model' and 'description' in update_payload['data']:
                        update_payload['data']['description'] = validated.description

                # entry.config_schema is the "data" schema, so we get properties directly
                data_properties = entry.config_schema.get("properties", {})
                _process_secret_fields(update_payload['data'], data_properties, config.type)

                if config.type == 'service_prompt' and entry.model and hasattr(entry.model, 'model_validate'):
                    existing_key = str((config.data or {}).get('key') or config.elitea_title or '').strip().lower()
                    service_prompt_data = dict(update_payload.get('data') or {})
                    if 'key' not in service_prompt_data and existing_key:
                        service_prompt_data['key'] = existing_key

                    try:
                        validated = entry.model.model_validate(service_prompt_data).model_dump(mode='python')
                    except ValidationError as ve:
                        raise handle_validation_error(ve)
                    incoming_key = str(validated.get('key') or '').strip().lower()

                    if existing_key and incoming_key and incoming_key != existing_key:
                        raise ConfigurationError('key', 'Key is immutable')

                    update_payload['data'] = validated

                    # Keep elitea_title locked to the key to preserve one-record-per-key.
                    update_payload['elitea_title'] = existing_key or incoming_key
                
                # Store secrets in vault - this will convert SecretStr to {{secret.xxx}} references
                try:
                    store_secrets(update_payload['data'], project_id=project_id)
                except Exception as e:
                    log.error(f"Error storing secrets during update: {str(e)}")
                    raise ConfigurationError("data", f"Failed to store secret fields: {str(e)}")
        
        if 'data' in update_payload and not keep_generation:
            config.generation = (config.generation or 1) + 1

        # Apply all updates to the configuration
        for key, value in update_payload.items():
            if key == 'status_logs':
                value = '{}{}\n'.format(config.status_logs if config.status_logs is not None else '', value)

            setattr(config, key, value)
        try:
            session.commit()
            session.refresh(config)

            # Run after commit so config data is stored even if vault update fails.
            if config.type == 'llm_model' and tier_default_candidates(previous_data, config.data or {}):
                try:
                    vault_client = VaultClient.from_project(project_id)
                    secrets = vault_client.get_secrets()
                    secrets_to_update = tier_default_updates(
                        previous_data, config.data or {}, int(config.project_id), secrets
                    )
                    if secrets_to_update:
                        secrets.update(secrets_to_update)
                        vault_client.set_secrets(secrets)
                except Exception as e:
                    log.warning(f"Failed to set tier defaults for updated model: {e}")

            if _is_secret_reference(dropped_login):
                try:
                    purge_secrets(project_id=project_id, secrets_to_delete={dropped_login})
                except Exception:  # pylint: disable=W0703
                    log.warning(f'Credential {config_id}: the removed login was not purged from the vault')

            result = ConfigurationDetails.model_validate(config).model_dump(mode='json')
            if 'data' in update_payload or config.type in {'auto_routing', 'environment_settings'}:
                event_manager.fire_event('configuration_updated', {**result, 'previous_data': previous_data})
            if status_changed:
                event_manager.fire_event('configuration_status_changed', result)
            new_elitea_title = config.elitea_title
            if 'elitea_title' in update_payload and old_elitea_title != new_elitea_title:
                event_manager.fire_event('configuration_renamed', {
                    'project_id': project_id,
                    'config_id': config_id,
                    'old_elitea_title': old_elitea_title,
                    'new_elitea_title': new_elitea_title,
                    'section': config.section,
                    'private': False,
                })
            return result
        except IntegrityError as ie:
            elitea_title = update_payload.get('elitea_title', None)
            if "elitea_title" in str(ie) or "unique" in str(ie).lower():
                raise ConfigurationError("elitea_title",
                                         f"Credential with ID '{elitea_title}' already exists")
            else:
                log.error(f"IntegrityError during configuration update: {str(ie)}")
                raise ConfigurationError("database", "Database error")


def _merge_configuration(payload: dict, config: Configuration, public_project_id: int,
                         current_project_id: int, unsecret: bool) -> None:
    # Check if this is a private pgvector config being used in a shared project
    if config.type == 'pgvector':
        if config.project_id != public_project_id and payload.get('private') and current_project_id != config.project_id:
            raise ValueError(
                f"Private pgvector configuration '{config.elitea_title}' is not allowed within shared projects. "
                f"Only public shared pgvector or team configurations are permitted."
            )

    if unsecret:
        vc = VaultClient(config.project_id)
        naked_data = vc.unsecret(config.data)
        payload.update(naked_data)
    else:
        payload.update(config.data)

    # Teams/Outlook/SharePoint: a winning Default app replaces the stored one (R8), then the
    # credential takes its client from that app; the credential's own project decides (R6)
    resolve_on_use(payload, config, config.project_id)
    apply_oauth_app(payload, config.type, config.project_id, unsecret)

    if config.type in EXPANSION_HIDDEN_LOGIN_TYPES:
        # The long-lived login stays in Main (read only via get_stored_login), never in an expanded toolkit
        payload['saved_login'] = bool(payload.pop('refresh_token', None))
        if payload['saved_login'] or config.type == "mcp_login":   # a Custom app with no saved login still needs it
            payload.pop('client_secret', None)
        cloud_id = ((getattr(config, 'meta', None) or {}).get(LOGIN_META_KEY) or {}).get('cloud_id') if payload['saved_login'] else None
        if cloud_id:
            payload['cloud_id'] = cloud_id   # Atlassian Cloud API base for an OAuth login (#7920)

    payload['configuration_uuid'] = str(config.uuid)
    payload['configuration_project_id'] = config.project_id
    payload['configuration_type'] = config.type
    payload['configuration_generation'] = config.generation


def _is_foreign_private_reference(payload: dict, user_id: int = None) -> bool:
    if not payload.get('private') or user_id is None:
        return False
    stored_project_id = payload.get('configuration_project_id')
    return stored_project_id is not None and str(stored_project_id) != str(get_personal_project_id(user_id))


def expand_configuration(payload: dict, current_project_id: int, user_id: int = None,
                         unsecret: bool = False, already_done: list = None, config_type: str = None) -> None:
    """
    Searches for a Configuration based on payload fields.
    If 'configuration_uuid' is present it wins over any title: the immutable uuid is looked up in
    'configuration_project_id' (else the personal project when 'private', else current_project_id), with no
    title lookup and no fallback. The result must be in the current project, in the user's personal project
    when 'private', or shared in the public project; otherwise LookupError. A malformed uuid is ValueError.
    Otherwise, if 'private' is False, searches by current_project_id and 'elitea_title'.
    If 'private' is True, searches by personal project id (derived from user_id) and 'elitea_title'.
    Raises ValueError if required fields are missing or configuration not found.
    Prevents infinite recursion by tracking already processed titles (or uuids) in already_done.
    """
    if already_done is None:
        already_done = []
    cfg_uuid = payload.get('configuration_uuid')
    title = payload.get('elitea_title') or payload.get('alita_title')
    if cfg_uuid and title and _is_foreign_private_reference(payload, user_id):
        # A private credential is per user: another member's uuid resolves by title in this user's personal project
        cfg_uuid = None
    if cfg_uuid:
        try:
            cfg_uuid = uuidlib.UUID(str(cfg_uuid))
        except ValueError:
            raise ValueError(f"Invalid configuration_uuid '{cfg_uuid}'")
        key = str(cfg_uuid)
        if key in already_done:
            raise ValueError(f"Recursion error, please validate your configuration ID: {key}")
        try:
            public_project_id: int = get_public_project_id()
            private = payload.get('private')
            personal_project_id = None
            if private:
                if user_id is None:
                    raise ValueError("user_id must be provided for personal configuration lookup")
                personal_project_id = get_personal_project_id(user_id)
            project_id = payload.get('configuration_project_id') or personal_project_id or current_project_id

            with db.get_session(project_id) as session:
                config = session.query(Configuration).filter_by(uuid=cfg_uuid).first()

            # An admin app is resolved through a credential's oauth_app_id, never referenced directly
            visible = config is not None and config.type not in ADMIN_MANAGED_TYPES and (
                config.project_id == current_project_id
                or config.project_id == personal_project_id
                or (config.project_id == public_project_id and config.shared)
            )
            if not visible:
                raise LookupError(
                    f"Configuration with uuid '{key}' not found for project_id {project_id}",
                    {"personal_project_lookup": bool(private), "configuration_uuid": key}
                )

            _merge_configuration(payload, config, public_project_id, current_project_id, unsecret)
        except Exception as e:
            log.exception("Error in expand_configuration")
            raise
        already_done.append(key)
    elif title:
        if title in already_done:
            raise ValueError(f"Recursion error, please validate your configuration ID: {title}")
        try:
            public_project_id: int = get_public_project_id()
            private = payload.get('private')
            # if private is None or title is None:
            #     raise ValueError("Payload must contain 'private' and 'title' fields")
            if private:
                if user_id is None:
                    raise ValueError("user_id must be provided for personal configuration lookup")

                project_id = get_personal_project_id(user_id)
            else:
                project_id = current_project_id

            config = None

            # First, try to find in the primary project (current or personal)
            with db.get_session(project_id) as session:
                config = session.query(Configuration).filter_by(elitea_title=title).first()

            # If not found and we have a public_project_id, try to find shared configurations there
            if not config and public_project_id and project_id != public_project_id:
                with db.get_session(public_project_id) as public_session:
                    config = public_session.query(Configuration).filter_by(
                        elitea_title=title,
                        shared=True
                    ).first()

            # An admin app is resolved through a credential's oauth_app_id, never referenced directly
            if config and config.type in ADMIN_MANAGED_TYPES:
                config = None

            if not config:
                raise LookupError(
                    f"Configuration with title '{title}' not found for project_id {project_id} "
                    f"or shared in public_project_id {public_project_id}",
                    {"personal_project_lookup": bool(private), "elitea_title": title}
                )

            _merge_configuration(payload, config, public_project_id, current_project_id, unsecret)
        except Exception as e:
            log.exception("Error in expand_configuration")
            raise
        already_done.append(title)
    elif config_type:
        # An unsaved credential (test connection) carries its own data, possibly only an app reference
        apply_oauth_app(payload, config_type, current_project_id, unsecret)

    for k in payload.keys():
        if isinstance(payload[k], dict):
            log.debug(f'expand_configuration: {k} is dict, checking for elitea_title')
            expand_configuration(payload[k], current_project_id=current_project_id, user_id=user_id, unsecret=unsecret, already_done=already_done)

STORED_LOGIN_FIELDS = ("refresh_token", "client_id", "client_secret", "oauth_discovery_endpoint",
                       "scopes", "url", "tenant_id", "token_endpoint", "resource", "used_dcr", "account",
                       "base_url", "oauth_app_id")
# Fields a server-side login save may write; everything else on the credential is left as the user set it
SAVABLE_LOGIN_FIELDS = frozenset({"refresh_token", "client_id", "client_secret", "token_endpoint", "resource",
                                  "used_dcr", "account", "scopes"})


def _find_login_configuration(project_id: int, configuration_uuid: str, expected_type: str):
    import uuid as uuid_lib
    try:
        uuid_value = uuid_lib.UUID(str(configuration_uuid))
    except (TypeError, ValueError):
        return None
    with db.get_session(project_id) as session:
        config = session.query(Configuration).filter_by(uuid=uuid_value, type=expected_type).first()
        return (config.id, config.generation, dict(config.data or {})) if config else None


def _read_meta(project_id: int, config_id: int) -> dict:
    with db.get_session(project_id) as session:
        row = session.query(Configuration.meta).filter_by(id=config_id).first()
    return dict(row[0] or {}) if row else {}


def _login_meta_update(meta: dict, login_meta: dict | None) -> dict | None:
    """meta with the sign-in facts replaced; None when they stay as they are."""
    if login_meta is None:
        return None
    meta = dict(meta)
    facts = {k: v for k, v in login_meta.items() if v is not None}
    if facts:
        meta[LOGIN_META_KEY] = facts
    else:
        meta.pop(LOGIN_META_KEY, None)
    return meta


def save_stored_login(project_id: int, configuration_uuid: str, expected_type: str, fields: dict,
                      expected_refresh_token: str | None = None, login_meta: dict | None = None) -> bool:
    """Write login fields of a credential in its own project; False when it is gone or was re-logged meanwhile.
    ``login_meta`` (sign-in only) replaces the account and cloud_id kept in meta."""
    if expected_refresh_token is not None:
        # A token rotation only ever replaces the refresh token, for any stored-login type
        fields, login_meta = {"refresh_token": fields.get("refresh_token")}, None
    elif expected_type not in SERVER_SAVED_LOGIN_TYPES:
        return False
    found = _find_login_configuration(project_id, configuration_uuid, expected_type)
    if not found:
        return False
    config_id, generation, data = found
    if expected_refresh_token is not None:
        # Rotation write-back: skip when someone re-logged or logged out since this refresh started
        current = VaultClient(project_id).unsecret({"refresh_token": data.get("refresh_token")})["refresh_token"]
        if current != expected_refresh_token:
            return False
    previous_secrets = {v for k, v in data.items() if k in fields and fields[k] != v
                        and isinstance(v, str) and v.startswith('{{secret.')}
    data.update({k: v for k, v in fields.items() if k in SAVABLE_LOGIN_FIELDS})
    data = {k: v for k, v in data.items() if v is not None}
    # A rotation keeps the generation: fields was narrowed to the refresh token above, so nothing an approval pins changes
    rotation = expected_refresh_token is not None and fields.get("refresh_token") is not None
    payload = {"data": data}
    new_meta = _login_meta_update(_read_meta(project_id, config_id), login_meta) if login_meta is not None else None
    if new_meta is not None:
        payload["meta"] = new_meta
    try:
        update_configuration(project_id, config_id, payload, expected_generation=generation,
                             keep_generation=rotation, expected_refresh_token=expected_refresh_token)
    except ConfigurationError as e:
        if e.field in ("generation", "refresh_token"):
            return False
        raise
    if previous_secrets:
        try:
            purge_secrets(project_id=project_id, secrets_to_delete=previous_secrets)
        except Exception:  # pylint: disable=W0703
            log.warning("save_stored_login: old secrets of %s were not purged", configuration_uuid)
    return True


def _retry_clear(project_id: int, configuration_uuid: str, expected_type: str) -> bool:
    try:
        return clear_stored_login(project_id, configuration_uuid, expected_type, _retry=False)
    except ConfigurationError:
        return False


def clear_stored_login(project_id: int, configuration_uuid: str, expected_type: str, _retry: bool = True) -> bool:
    """Log out: drop the refresh token (and a dynamically registered client, which is useless without it)."""
    found = _find_login_configuration(project_id, configuration_uuid, expected_type)
    if not found:
        return False
    config_id, generation, data = found
    meta = _read_meta(project_id, config_id)
    drop = {"refresh_token", "account"}
    if data.get("used_dcr"):
        drop |= {"client_id", "client_secret", "used_dcr"}
    old_secrets = {v for k, v in data.items() if k in drop and isinstance(v, str) and v.startswith('{{secret.')}
    # Pinned to the token read here: a rotation keeps the generation, and would otherwise leave its token unpurged
    stored = data.get("refresh_token")
    pin = _unsecret_value(project_id, stored) if stored else None
    try:
        payload = {"data": {k: v for k, v in data.items() if k not in drop}}
        if LOGIN_META_KEY in meta:
            payload["meta"] = _login_meta_update(meta, {})
        update_configuration(project_id, config_id, payload, expected_generation=generation, expected_refresh_token=pin)
    except ConfigurationError as e:
        if e.field not in ("generation", "refresh_token"):
            raise
        if not _retry:
            raise
        # An edit or a token rotation landed meanwhile: retry once on the fresh row
        return _retry_clear(project_id, configuration_uuid, expected_type)
    if old_secrets:
        try:
            purge_secrets(project_id=project_id, secrets_to_delete=old_secrets)
        except Exception:  # pylint: disable=W0703
            log.warning("clear_stored_login: old secrets of %s were not purged", configuration_uuid)
    return True


def _same_setting(sent, stored) -> bool:
    sent = sent.get_secret_value() if isinstance(sent, SecretStr) else sent
    sent, stored = (v.strip() if isinstance(v, str) else v for v in (sent, stored))
    return (sent or None) == (stored or None)


def stored_login_for_check(project_id: int, user_id, configuration_uuid, config_type: str, sent: dict):
    """Saved login a check may use while the sent settings match the saved ones (#7917): an access token Main
    redeemed for the platform-refreshed types (#7918), the refresh token for the others; None otherwise."""
    if not configuration_uuid or config_type not in SERVER_SAVED_LOGIN_TYPES - {"mcp_login"}:
        return None
    if not isinstance(sent, dict) or sent.get('refresh_token'):
        return None
    login = get_stored_login(project_id, user_id, configuration_uuid, config_type)
    if not login or login.get('type') != config_type:
        return None
    for key in LOGIN_BOUND_FIELDS:
        if key in sent and key in login and not _same_setting(sent[key], login.get(key)):
            return None
    if login.get('cloud_id'):
        sent['cloud_id'] = login['cloud_id']   # the check reaches Atlassian Cloud through api.atlassian.com (#7920)
    if config_type not in PLATFORM_REFRESHED_TYPES:
        return login.get('refresh_token')
    from .local_tools import rpc_manager  # pylint: disable=C0415
    try:
        return rpc_manager.timeout(25).elitea_core_stored_login_access_token(
            project_id=project_id, user_id=user_id, configuration_uuid=str(configuration_uuid),
            credential_type=config_type)
    except Exception as e:  # pylint: disable=W0703
        log.warning(f"stored_login_for_check: access token not resolved: {type(e).__name__}")
        return None


def get_sign_in_target(project_id: int, configuration_uuid: str, expected_type: str) -> dict | None:
    """Settings and effective app client for a server-side sign-in, no refresh token; ``{'error'}`` if the app is gone."""
    from .oauth_apps import app_reference, resolve_app_client, uses_oauth_app
    try:
        uuid_value = uuidlib.UUID(str(configuration_uuid))
    except (TypeError, ValueError):
        return None
    with db.get_session(project_id) as session:
        config = session.query(Configuration).filter_by(uuid=uuid_value, type=expected_type).first()
        if config is None:
            return None
        data = {k: v for k, v in (config.data or {}).items() if k != 'refresh_token'}
        data = VaultClient(project_id).unsecret(data)
        target = {'id': config.id, 'uuid': str(config.uuid), 'type': config.type, 'project_id': config.project_id}
        try:
            # The same client the stored login is refreshed with later (a winning Default app included)
            resolve_on_use(data, config, config.project_id)
            app = resolve_app_client(app_reference(data), config.project_id, config.type) \
                if uses_oauth_app(config.type, data) else None
        except LookupError as e:
            return {**target, 'error': str(e)}
    return {**target, 'data': data, 'app': app}


def get_stored_login(project_id: int, user_id, configuration_uuid: str, expected_type: str):
    """A credential's stored login read from the DB, only where expand_configuration could reach it."""
    import uuid as uuid_lib
    try:
        uuid_value = uuid_lib.UUID(str(configuration_uuid))
    except (TypeError, ValueError):
        return None
    public_project_id = get_public_project_id()
    lookups = [(project_id, False)]
    if user_id:
        try:
            lookups.append((get_personal_project_id(user_id), False))
        except Exception:  # pylint: disable=W0703
            log.warning("get_stored_login: personal project lookup failed for user %s", user_id)
    if public_project_id:
        lookups.append((public_project_id, True))
    for lookup_project_id, shared_only in lookups:
        with db.get_session(lookup_project_id) as session:
            query = session.query(Configuration).filter_by(uuid=uuid_value, type=expected_type)
            if shared_only:
                query = query.filter_by(shared=True)
            config = query.first()
            if config is None:
                continue
            data = VaultClient(config.project_id).unsecret(dict(config.data or {}))
            try:
                resolve_on_use(data, config, config.project_id)
                apply_oauth_app(data, config.type, config.project_id, unsecret=True)
            except LookupError as e:
                log.warning(f"get_stored_login: {e}")
                return None
        if not data.get("refresh_token"):
            return None
        login = {key: data.get(key) for key in STORED_LOGIN_FIELDS}
        login.update(configuration_uuid=str(config.uuid), type=config.type, project_id=config.project_id)
        facts = (getattr(config, 'meta', None) or {}).get(LOGIN_META_KEY) or {}
        if facts.get('cloud_id'):
            login['cloud_id'] = facts['cloud_id']
        if facts.get('token_kind'):
            login['token_kind'] = facts['token_kind']   # 'access': a non-expiring token kept in the login slot
        oauth = stored_login_oauth(data, config.project_id, config.type)
        if oauth:
            login['oauth'] = oauth
        return login
    return None


def get_configuration_llm_models_with_limits_query(session, project_id: int, filters: list, section: str = "llm") -> Query:
    """
    Build a query to retrieve configuration models with provided filters.

    Args:
        session: SQLAlchemy session object.
        project_id (int): The ID of the project to fetch configurations for.
        filters (list): List of SQLAlchemy filter conditions.
        section (str, optional): The section to filter configurations by. Defaults to "llm".

    Returns:
        list: Query of configuration models.
    """
    subquery = (
        session.query(
            Configuration.data["name"].label("name"),
            func.max(cast(Configuration.data['max_output_tokens'], Integer)).label('max_output_tokens')
        )
        .filter(
            Configuration.project_id == project_id,
            Configuration.status_ok == True,
            Configuration.section == section,
            *filters
        )
        .group_by(Configuration.data["name"])
        .subquery()
    )

    query = (
        session.query(
            Configuration.project_id,
            Configuration.shared,
            Configuration.data["name"].label("name"),
            Configuration.label.label("display_name"),
            Configuration.data["description"].astext.label("description"),
            Configuration.data['context_window'].label('context_window'),
            cast(Configuration.data['max_output_tokens'], Integer).label('max_output_tokens'),
            func.coalesce(Configuration.data["supports_vision"], 'true').cast(Boolean).label("supports_vision"),
            func.coalesce(Configuration.data["supports_reasoning"], 'false').label("supports_reasoning"),
            func.coalesce(Configuration.data["low_tier"], 'false').label("low_tier"),
            # NOTE: Fallback to legacy "mid_tier" for backward compatibility with existing configurations.
            #       Consider deprecating this fallback once all configs have migrated to "high_tier".
            func.coalesce(Configuration.data["high_tier"], Configuration.data["mid_tier"], 'false').label("high_tier"),
            func.coalesce(Configuration.data["openai_compatible"], 'false').label("openai_compatible"),
            func.coalesce(
                Configuration.data["api_protocol"].astext, 'azure'
            ).label("api_protocol"),
            Configuration.data["thinking_type"].astext.label("thinking_type"),
            Configuration.data["supported_efforts"].label("supported_efforts"),
            Configuration.data["default_effort"].astext.label("default_effort"),
            Configuration.data["canonical_model"].astext.label("canonical_model"),
        )
        .distinct()
        .join(
            subquery,
            and_(
                Configuration.data["name"] == subquery.c["name"],
                cast(Configuration.data['max_output_tokens'], Integer) == subquery.c['max_output_tokens']
            )
        )
        .filter(
            Configuration.project_id == project_id,
            Configuration.status_ok == True,
            Configuration.section == section,
            *filters
        )
    )

    return query


def get_embedding_model_query(session, project_id: int, filters: list, section: str = "embedding"):
    query = (
        session.query(
            Configuration.project_id,
            Configuration.shared,
            Configuration.data["name"].label("name"),
            Configuration.label.label("display_name"),
        )
        .distinct()
        .filter(
            Configuration.project_id == project_id,
            Configuration.status_ok == True,
            Configuration.section == section,
            *filters
        )
    )
    return query


def get_vector_storage_query(session, project_id: int, filters: list, section: str = "vectorstorage"):
    query = (
        session.query(
            Configuration.project_id,
            Configuration.shared,
            Configuration.elitea_title
        )
        .distinct()
        .filter(
            Configuration.project_id == project_id,
            Configuration.status_ok == True,
            Configuration.section == section,
            *filters
        )
    )
    return query


def get_image_generation_model_query(session, project_id: int, filters: list, section: str = "image_generation"):
    """
    Build a query to retrieve image generation model configurations.
    """
    query = (
        session.query(
            Configuration.project_id,
            Configuration.shared,
            Configuration.data["name"].label("name"),
            Configuration.label.label("display_name"),
        )
        .distinct()
        .filter(
            Configuration.project_id == project_id,
            Configuration.status_ok == True,
            Configuration.section == section,
            *filters
        )
    )
    return query


def get_asr_model_query(session, project_id: int, filters: list, section: str = "asr"):
    """
    Build a query to retrieve ASR (Speech Recognition) model configurations.
    """
    query = (
        session.query(
            Configuration.project_id,
            Configuration.shared,
            Configuration.data["name"].label("name"),
            Configuration.label.label("display_name"),
        )
        .distinct()
        .filter(
            Configuration.project_id == project_id,
            Configuration.status_ok == True,
            Configuration.section == section,
            *filters
        )
    )
    return query


def get_tts_model_query(session, project_id: int, filters: list, section: str = "tts"):
    """
    Build a query to retrieve TTS (Text-to-Speech) model configurations.
    """
    query = (
        session.query(
            Configuration.project_id,
            Configuration.shared,
            Configuration.data["name"].label("name"),
            Configuration.label.label("display_name"),
        )
        .distinct()
        .filter(
            Configuration.project_id == project_id,
            Configuration.status_ok == True,
            Configuration.section == section,
            *filters
        )
    )
    return query


def extract_nested_field_info(schema_data: dict) -> dict:
    """
    Extract information about nested configuration fields from schema.
    Returns dict with field_name -> required_types/sections mapping.
    """
    nested_fields = {}

    def traverse_schema(obj, parent_key=""):
        if isinstance(obj, dict):
            # Check for configuration_types or configuration_sections
            if "configuration_types" in obj:
                nested_fields[parent_key] = {
                    "type": "types",
                    "values": obj["configuration_types"]
                }
            elif "configuration_sections" in obj:
                nested_fields[parent_key] = {
                    "type": "sections",
                    "values": obj["configuration_sections"]
                }
            for key, value in obj.items():
                traverse_schema(value, key)
        elif isinstance(obj, list):
            for item in obj:
                traverse_schema(item, parent_key)

    traverse_schema(schema_data)
    return nested_fields

def get_options_for_nested_fields(
        project_id: int, public_project_id: int, config_type: str, include_shared: bool = False
) -> dict:
    """
    Get available configuration options for nested fields in a configuration type.
    """
    options = {}

    # Get the registry entry for this configuration type
    registry_entry = CONFIG_TYPE_REGISTRY.get(config_type)
    if not registry_entry or not registry_entry.config_schema:
        return options

    # Extract nested field information from schema
    nested_fields = extract_nested_field_info(registry_entry.config_schema)

    if not nested_fields:
        return options

    # Get all configurations from both project and shared (if requested)
    all_configs = []

    # Get project configurations
    with db.get_session(project_id) as session:
        project_configs = session.execute(
            select(Configuration).where(Configuration.project_id == project_id)
        ).scalars().all()
        all_configs.extend(project_configs)

    # Get shared configurations if requested
    if include_shared and project_id != public_project_id:
        with db.get_session(public_project_id) as public_session:
            shared_configs = public_session.execute(
                select(Configuration).where(
                    Configuration.project_id == public_project_id,
                    Configuration.shared == True
                )
            ).scalars().all()
            all_configs.extend(shared_configs)

    # Build options for each nested field
    for field_name, field_info in nested_fields.items():
        field_options = []

        if field_info["type"] == "types":
            # Filter by configuration types
            required_types = field_info["values"]
            matching_configs = [
                config for config in all_configs
                if config.type in required_types
            ]
        elif field_info["type"] == "sections":
            # Filter by configuration sections
            required_sections = field_info["values"]
            matching_configs = [
                config for config in all_configs
                if config.section in required_sections
            ]
        else:
            matching_configs = []

        # Convert matching configurations to option format
        for config in matching_configs:
            field_options.append({
                "elitea_title": config.elitea_title,
                "label": config.label,
                "type": config.type,
                "section": config.section,
                "shared": config.shared,
                "project_id": config.project_id,
            })

        options[field_name] = field_options

    return options


def get_configurations(
    project_id: int,
    type_filter: list = None,
    section_filter: list = None,
    offset: int = 0,
    limit: int = 20,
    include_shared: bool = False,
    shared_offset: int = 0,
    shared_limit: int = 20,
    query: str = None,
    sort_by: str = "created_at",
    sort_order: str = "desc",
    ids: str = None,
    elitea_title: str = None,
):
    from .local_tools import rpc_manager

    public_project_id = get_public_project_id()
    response = {}

    with db.get_session(project_id) as session:
        # Import pin utility from social plugin
        try:
            add_pins_with_priority = rpc_manager.timeout(2).social_add_pins_with_priority()
            extra_columns = []
        except Exception as e:
            log.warning(f"Failed to load pin utility: {e}")
            add_pins_with_priority = None
            extra_columns = []

        # Build and execute project configurations query
        project_query = session.query(Configuration).filter(
            Configuration.project_id == project_id,
            Configuration.type.notin_(ADMIN_MANAGED_TYPES),  # managed in the Admin Portal only
        )

        # Filter by specific IDs (used for folder contents)
        parsed_ids = parse_ids_filter(ids)
        if parsed_ids:
            project_query = project_query.filter(Configuration.id.in_(parsed_ids))
            # Auto-adjust limit to match requested IDs count
            limit = max(limit, len(parsed_ids))

        if type_filter:
            project_query = project_query.filter(Configuration.type.in_(type_filter))
        if section_filter:
            project_query = project_query.filter(Configuration.section.in_(section_filter))
        if query:
            project_query = project_query.filter(Configuration.label.ilike(f"%{query}%"))
        if elitea_title:
            project_query = project_query.filter(Configuration.elitea_title == elitea_title)

        # Folder-level permissions (#6524): applied before count/pagination so the
        # total and the page slice both exclude no-access folders.
        folder_filter = folder_exclusion_clause(project_id, Configuration.id)
        if folder_filter is not None:
            project_query = project_query.filter(folder_filter)

        # Add pin status (project-wide) if available
        if add_pins_with_priority:
            try:
                project_query, new_columns = add_pins_with_priority(
                    original_query=project_query,
                    project_id=project_id,
                    entity=Configuration
                )
                extra_columns.extend(new_columns)
            except Exception as e:
                log.warning(f"Failed to add pin priority: {e}")

        # Apply sorting: pinned items always first (by updated_at DESC), then regular sorting
        sort_column = getattr(Configuration, sort_by, Configuration.created_at)
        if extra_columns:
            # Pin priority sorting
            if sort_order.lower() == "asc":
                project_query = project_query.order_by(
                    desc(project_query.column_descriptions[-2]['expr']),  # is_pinned
                    desc(project_query.column_descriptions[-1]['expr']),  # pin_updated_at
                    asc(sort_column),
                    asc(Configuration.id)
                )
            else:
                project_query = project_query.order_by(
                    desc(project_query.column_descriptions[-2]['expr']),  # is_pinned
                    desc(project_query.column_descriptions[-1]['expr']),  # pin_updated_at
                    desc(sort_column),
                    asc(Configuration.id)
                )
        else:
            # Regular sorting (no pins)
            if sort_order.lower() == "asc":
                project_query = project_query.order_by(asc(sort_column))
            else:
                project_query = project_query.order_by(desc(sort_column))

        # Get total count for project configurations
        project_total = project_query.count()

        # Auto-correct offset if it exceeds total count to prevent empty results
        # This handles cases where filters are applied after pagination, ensuring users see available items
        actual_offset = offset
        if project_total > 0 and offset >= project_total:
            actual_offset = 0
            log.info(f"Auto-corrected offset from {offset} to 0 (total={project_total}) to show available items")

        # Apply pagination to project query
        project_configs = project_query.offset(actual_offset).limit(limit).all()

        # Convert configurations to response format
        project_items = []
        for c in project_configs:
            # Extract configuration and pin attributes
            try:
                config, *extra_data = c
                for k, v in zip(extra_columns, extra_data):
                    setattr(config, k, v)
            except (TypeError, ValueError):
                config = c

            config_data = ConfigurationList.model_validate(config).model_dump(mode='json')

            # Add options for nested fields - use try/except to ensure loop continues even if options fetch fails
            try:
                config_data["options"] = get_options_for_nested_fields(
                    project_id, public_project_id, config.type, include_shared
                )
            except Exception as e:
                log.warning(f"Failed to get nested field options for config {config.id} (type={config.type}): {e}")
                config_data["options"] = {}

            project_items.append(config_data)

        decorate_credentials(project_items, project_id)
        for item in project_items:
            hide_stored_login(item)

        # Add project configurations to response
        response.update({
            "total": project_total,
            "items": project_items,
            "offset": actual_offset,
            "limit": limit
        })

    # If include_shared is True and not in public project, get shared configurations
    if include_shared and project_id != public_project_id:
        # Create new session for public project schema
        with db.get_session(public_project_id) as public_session:
            shared_query = select(Configuration).where(
                Configuration.project_id == public_project_id,
                Configuration.shared == True
            )
            # Filter by specific IDs (used for folder contents)
            if parsed_ids:
                shared_query = shared_query.where(Configuration.id.in_(parsed_ids))
                # Auto-adjust shared_limit to match requested IDs count
                shared_limit = max(shared_limit, len(parsed_ids))
            if type_filter:
                shared_query = shared_query.where(Configuration.type.in_(type_filter))
            if section_filter:
                shared_query = shared_query.where(Configuration.section.in_(section_filter))
            if elitea_title:
                shared_query = shared_query.where(Configuration.elitea_title == elitea_title)

            # Apply sorting to shared query
            sort_column = getattr(Configuration, sort_by, Configuration.created_at)
            if sort_order.lower() == "asc":
                shared_query = shared_query.order_by(asc(sort_column))
            else:
                shared_query = shared_query.order_by(desc(sort_column))

            # Get total count for shared configurations
            shared_total = public_session.scalar(select(func.count()).select_from(shared_query.subquery()))

            # Auto-correct shared_offset if it exceeds total count
            actual_shared_offset = shared_offset
            if shared_total > 0 and shared_offset >= shared_total:
                actual_shared_offset = 0
                log.info(f"Auto-corrected shared_offset from {shared_offset} to 0 (shared_total={shared_total}) to show available items")

            # Apply pagination to shared query
            shared_configs = public_session.execute(
                shared_query.offset(actual_shared_offset).limit(shared_limit)).scalars().all()

            # Convert shared configurations to response format
            shared_items = []
            for c in shared_configs:
                config_data = ConfigurationList.model_validate(c).model_dump(mode='json')

                # Add options for nested fields if requested - use try/except to ensure loop continues even if options fetch fails
                try:
                    config_data["options"] = get_options_for_nested_fields(
                        public_project_id, public_project_id, c.type, True
                    )
                except Exception as e:
                    log.warning(f"Failed to get nested field options for shared config {c.id} (type={c.type}): {e}")
                    config_data["options"] = {}

                shared_items.append(config_data)

            decorate_credentials(shared_items, project_id)
            for item in shared_items:
                hide_stored_login(item)

            # Add shared configurations to response
            response["shared"] = {
                "total": shared_total,
                "items": shared_items,
                "offset": actual_shared_offset,
                "limit": shared_limit
            }
    return response
