"""Who may create or edit an observability/tracing credential.

This is containment, not a repair. The defect is that the runtime treats "a
langfuse credential exists in this project" as "tracing is enabled for this
project", so any stored credential silently redirects every project member's
prompts, responses and tool arguments to whoever supplied it. Separating
storage from activation is the actual fix; until that exists, this narrows who
can supply one to people who already control the project's data. Credentials
planted before this gate are unaffected and keep working.

Decisions recorded so they are not re-litigated in review:

* "project admin OR own personal project", not a plain admin check: personal
  projects grant their owner ``editor`` + ``viewer`` only (see
  ``create_personal_project``), so admin-only would lock owners out of their
  own private project.
* An imperative check rather than a new permission string: project permission
  resolution short-circuits on ``project_role_permission`` overrides, so a
  project that ever customised its roles would not observe a newly registered
  permission without a backfill migration, and would lock out its own admins
  until that migration ran.
* A literal type name as fallback: ``metadata.categories`` reaches the registry
  only through the indexer's schema-collection event, so testing categories
  alone fails *open* whenever that registration is degraded.
* Writes and the type catalogue only. Existing rows are hidden in the UI rather
  than by filtering the configurations list, because the agent runtime reads
  that same list authenticated as the invoking user: a server-side filter
  resolves nothing for editors and viewers and silently kills the project's
  tracing for everyone but admins.
"""

from .local_tools import current_user, log, rpc_manager
from .models.pd.registry import ADMIN_MANAGED_TYPES, CONFIG_TYPE_REGISTRY

TRACING_CATEGORY = 'tracing'
TRACING_TYPE_FALLBACK = frozenset({'langfuse'})
ADMIN_ROLE_NAMES = frozenset({'admin', 'super_admin', 'system'})
# Editors keep a team credential's login up alongside admins; only Viewers (executors) are kept out
STORED_LOGIN_ROLE_NAMES = ADMIN_ROLE_NAMES | {'editor'}

_RPC_TIMEOUT = 5


def list_tracing_types() -> set[str]:
    tracing_types = set(TRACING_TYPE_FALLBACK)
    for type_name, entry in CONFIG_TYPE_REGISTRY.items():
        metadata = (entry.config_schema or {}).get('metadata') or {}
        categories = metadata.get('categories') or []
        if any(str(category).lower() == TRACING_CATEGORY for category in categories):
            tracing_types.add(type_name)
    return tracing_types


def is_tracing_type(config_type: str | None) -> bool:
    return bool(config_type) and config_type in list_tracing_types()


def current_actor_id() -> int | None:
    """Returns None rather than raising: the type catalogue is unauthenticated by design."""
    try:
        return current_user().get('id')
    except Exception as e:
        log.debug(f'No authenticated user in configurations request: {e}')
        return None


def is_own_personal_project(project_id: int, user_id: int | None) -> bool:
    if not user_id:
        return False
    try:
        personal_project_id = rpc_manager.timeout(_RPC_TIMEOUT).projects_get_personal_project_id(
            user_id=user_id
        )
        return personal_project_id is not None and int(project_id) == int(personal_project_id)
    except Exception as e:
        log.warning(f'Unable to resolve personal project for user {user_id}: {e}')
        return False


def has_project_role(project_id: int, user_id: int, role_names: frozenset[str]) -> bool:
    try:
        roles = rpc_manager.timeout(_RPC_TIMEOUT).admin_get_user_roles(
            project_id=project_id, user_id=user_id
        ) or []
        return any(role.get('name') in role_names for role in roles)
    except Exception as e:
        log.warning(f'Unable to resolve roles for user {user_id} in project {project_id}: {e}')
        return False


def is_project_admin(project_id: int, user_id: int) -> bool:
    # Not admin_check_user_is_admin: its `'admin' in name.lower()` test also accepts
    # project-defined roles such as "billing-admin" that carry none of an admin's authority
    return has_project_role(project_id, user_id, ADMIN_ROLE_NAMES)


def can_manage_tracing(project_id: int, user_id: int | None) -> bool:
    if not user_id:
        return False
    # Independent signals: a failing role lookup must not also revoke a personal-project
    # owner's access to their own project
    return is_project_admin(project_id, user_id) or is_own_personal_project(project_id, user_id)


PROJECT_SETTINGS_SECTION = 'project_settings'


def is_project_settings_type(config_type: str | None) -> bool:
    entry = CONFIG_TYPE_REGISTRY.get(config_type) if config_type else None
    return bool(entry) and entry.section == PROJECT_SETTINGS_SECTION


def can_manage_project_settings(project_id: int, user_id: int | None) -> bool:
    # Same rule as tracing (#6789): team-project settings are admin-only, the owner keeps their own project
    return can_manage_tracing(project_id, user_id)


def hidden_tracing_types(project_id: int, user_id: int | None) -> set[str]:
    if can_manage_tracing(project_id, user_id):
        return set()
    return list_tracing_types()


def hidden_config_types(project_id: int | None, user_id: int | None) -> set[str]:
    """Types left out of the type catalogue: admin-managed ones always, tracing ones per caller."""
    hidden = set(ADMIN_MANAGED_TYPES)
    if project_id:
        hidden |= hidden_tracing_types(project_id, user_id)
    return hidden


# Where an mcp_login's saved login is sent on refresh: changing one redirects the shared token (#7643)
MCP_LOGIN_BOUND_FIELDS = ('token_endpoint', 'url', 'resource', 'client_id', 'client_secret', 'used_dcr')


def stored_login_changed(previous_data: dict | None, new_data: dict | None, config_type: str | None = None) -> bool:
    """True when a write sets, clears or replaces the credential's stored login, or (mcp_login) where it is sent."""
    previous, new_data = previous_data or {}, new_data or {}
    old, new = previous.get('refresh_token'), new_data.get('refresh_token')
    if bool(old or new) and old != new:
        return True
    if config_type == 'mcp_login' and old:
        return any(previous.get(k) != new_data.get(k) for k in MCP_LOGIN_BOUND_FIELDS)
    return False


def can_manage_stored_login(project_id: int, user_id: int | None) -> bool:
    # Everyone in the project runs on a team credential's login, so editors and admins keep it up and Viewers
    # cannot log in or out of it. The owner of a personal project always may (it grants editor, but a failing
    # role lookup must not revoke it).
    if not user_id:
        return False
    return has_project_role(project_id, user_id, STORED_LOGIN_ROLE_NAMES) or is_own_personal_project(
        project_id, user_id
    )
