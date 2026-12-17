"""Admin-managed OAuth apps (#7149): one app serves every credential of its provider in Default app mode.

``provider`` names the identity provider (Microsoft Entra ID, Atlassian Cloud, Atlassian Data
Center); a new provider adds an ``OAuthProvider`` entry here and its own connection check, and the
storage, write-only secret, project allow-list and Default / Custom app modes are reused unchanged.
A self-hosted provider's app carries ``instance_url``: its token host, set by the admin only (#7914).
"""
import re
from dataclasses import dataclass, field
from typing import Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictBool, field_validator, model_validator
from urllib.parse import urlparse

OAUTH_APP_TYPE = 'oauth_app'
OAUTH_APP_SECTION = 'oauth_apps'
MICROSOFT_ENTRA = 'microsoft_entra'
ATLASSIAN_CLOUD = 'atlassian_cloud'
ATLASSIAN_DC = 'atlassian_dc'

ProviderId = Literal['microsoft_entra', 'atlassian_cloud', 'atlassian_dc']

# Token endpoint errors that mean the stored login is gone and the user must sign in again
BASE_EXPIRED_ERRORS = ('invalid_grant', 'invalid_client', 'unauthorized_client')


GRAPH_RESOURCE_PREFIX = 'https://graph.microsoft.com/'
GRAPH_DEFAULT_SCOPE = f'{GRAPH_RESOURCE_PREFIX}.default'
_GRAPH_PERMISSION_RE = re.compile(r'^[A-Za-z][A-Za-z0-9_-]*(\.[A-Za-z0-9_-]+)+$')
_OIDC_SCOPES = {'openid', 'profile', 'email', 'offline_access'}


def normalize_graph_scopes(scopes: list[str]) -> list[str]:
    """Free-text Microsoft Graph permissions (mirrors elitea-sdk ms_graph): prefix stripped, OIDC scopes
    and duplicates dropped, other resources rejected — the token is for Microsoft Graph only."""
    result, seen = [], set()
    for scope in scopes:
        text = scope.strip()
        if not text or text.lower() in _OIDC_SCOPES:
            continue
        if text.lower().startswith(GRAPH_RESOURCE_PREFIX):
            text = text[len(GRAPH_RESOURCE_PREFIX):]
        if text.lower() == '.default':
            text = GRAPH_DEFAULT_SCOPE
        elif not _GRAPH_PERMISSION_RE.match(text):
            raise ValueError(f"'{scope}' is not a Microsoft Graph permission, e.g. Mail.Read")
        if text.lower() not in seen:
            seen.add(text.lower())
            result.append(text)
    if GRAPH_DEFAULT_SCOPE in result and len(result) > 1:
        raise ValueError(f'{GRAPH_DEFAULT_SCOPE} cannot be combined with other permissions')
    return result


def _option(value: str, description: str) -> dict:
    return {'value': value, 'label': value, 'description': description}


# Scopes offered when the credential's own schema has no scope list (Jira, Confluence)
_ATLASSIAN_CLOUD_SCOPES = {
    'jira': [
        _option('read:jira-work', 'Read issues, projects, boards and their content'),
        _option('write:jira-work', 'Create and edit issues, comments and worklogs'),
        _option('read:jira-user', 'Read users, groups and their profiles'),
        _option('manage:jira-project', 'Manage project settings, components and versions'),
    ],
    'confluence': [
        _option('read:confluence-content.all', 'Read pages, blog posts and comments'),
        _option('read:confluence-space.summary', 'Read space summaries'),
        _option('search:confluence', 'Search content and spaces'),
        _option('write:confluence-content', 'Create and edit pages, blog posts and comments'),
        _option('read:confluence-user', 'Read users'),
    ],
}
_ATLASSIAN_CLOUD_DEFAULTS = {
    'jira': ['read:jira-work', 'write:jira-work', 'read:jira-user'],
    'confluence': ['read:confluence-content.all', 'read:confluence-space.summary', 'search:confluence',
                   'write:confluence-content'],
}
_ATLASSIAN_DC_OPTIONS = [
    _option('READ', 'View data the user can see'),
    _option('WRITE', 'View and change data the user can change (includes READ)'),
    _option('ADMIN', 'Administer the instance as the user (includes WRITE); rarely needed'),
]


@dataclass(frozen=True)
class OAuthProvider:
    label: str
    # Credential types that can reference an app of this provider instead of carrying their own client
    credential_types: tuple[str, ...]
    # The app's client secret is posted only to these hosts; a self-hosted provider uses its instance_url host
    hosts: frozenset[str]
    default_discovery_endpoint: str
    discovery_endpoint_hint: str
    token_path: str
    authorize_path: str = ''
    # Types an app serves when its credential_types is unset (apps saved before a type was added);
    # a type left out is opt-in: the admin switches it on per app. Empty means every type.
    default_credential_types: tuple[str, ...] = ()
    # Cleans free-text scopes (a credential type whose schema offers no scope list); None keeps them as typed
    normalize_free_scopes: Callable[[list[str]], list[str]] | None = None
    # Each refresh issues a new refresh token that must be written back
    rotates_refresh_token: bool = False
    expired_errors: tuple[str, ...] = BASE_EXPIRED_ERRORS
    # The app record carries instance_url; token and authorize endpoints are built on it
    self_hosted: bool = False
    instance_url_hint: str = ''
    # Name of the hook run after sign-in (e.g. Atlassian cloud_id lookup); runs in the sign-in exchange
    post_login: str | None = None
    # Fallback scope lists when the credential schema has none: {type: [options]}, {type: [defaults]}
    scope_options: dict = field(default_factory=dict)
    scope_defaults: dict = field(default_factory=dict)
    # UI grouping of providers in the picker
    group: str = ''
    # False: nothing can be verified before sign-in, so a successful sign-in is the check
    supports_check_connection: bool = False
    # Extra query parameters of the browser's authorize request, and the scope that yields a refresh token
    authorize_params: dict = field(default_factory=dict)
    refresh_scope: str = ''
    # Cloud's authorize rejected PKCE parameters (2026-12-07); the secret stays in Main either way
    supports_pkce: bool = True
    # Hook that reads the signed-in account's display name when the token response carries none
    account_lookup: str | None = None

    @property
    def uses_discovery_endpoint(self) -> bool:
        return bool(self.default_discovery_endpoint)


OAUTH_PROVIDERS: dict[str, OAuthProvider] = {
    MICROSOFT_ENTRA: OAuthProvider(
        label='Microsoft Entra ID',
        credential_types=('teams', 'outlook', 'sharepoint', 'ms_graph'),
        hosts=frozenset({'login.microsoftonline.com'}),
        default_discovery_endpoint='https://login.microsoftonline.com/organizations',
        discovery_endpoint_hint='https://login.microsoftonline.com/<tenant_id or organizations>',
        token_path='/oauth2/v2.0/token',
        authorize_path='/oauth2/v2.0/authorize',
        # Microsoft Graph (low-level, any endpoint) is switched on per app by the admin
        default_credential_types=('teams', 'outlook', 'sharepoint'),
        normalize_free_scopes=normalize_graph_scopes,
        group='Microsoft',
        supports_check_connection=True,
    ),
    ATLASSIAN_CLOUD: OAuthProvider(
        label='Atlassian Cloud',
        credential_types=('jira', 'confluence'),
        hosts=frozenset({'auth.atlassian.com'}),
        default_discovery_endpoint='',
        discovery_endpoint_hint='',
        token_path='https://auth.atlassian.com/oauth/token',
        authorize_path='https://auth.atlassian.com/authorize',
        rotates_refresh_token=True,
        post_login='atlassian_accessible_resources',
        authorize_params={'audience': 'api.atlassian.com', 'prompt': 'consent'},
        refresh_scope='offline_access',
        supports_pkce=False,
        account_lookup='atlassian_cloud_me',
        scope_options=_ATLASSIAN_CLOUD_SCOPES,
        scope_defaults=_ATLASSIAN_CLOUD_DEFAULTS,
        group='Atlassian',
    ),
    ATLASSIAN_DC: OAuthProvider(
        label='Atlassian Data Center',
        credential_types=('jira', 'confluence'),
        hosts=frozenset(),
        default_discovery_endpoint='',
        discovery_endpoint_hint='',
        token_path='/rest/oauth2/latest/token',
        authorize_path='/rest/oauth2/latest/authorize',
        rotates_refresh_token=True,
        self_hosted=True,
        account_lookup='atlassian_dc_myself',
        instance_url_hint='https://jira.example.com (base URL of the Jira or Confluence instance)',
        scope_options={'jira': _ATLASSIAN_DC_OPTIONS, 'confluence': _ATLASSIAN_DC_OPTIONS},
        scope_defaults={'jira': ['WRITE'], 'confluence': ['WRITE']},
        group='Atlassian',
    ),
}

# Credential type -> providers of the apps it may reference
CREDENTIAL_PROVIDERS: dict[str, tuple[str, ...]] = {}
for _provider_id, _provider in OAUTH_PROVIDERS.items():
    for _type in _provider.credential_types:
        CREDENTIAL_PROVIDERS[_type] = (*CREDENTIAL_PROVIDERS.get(_type, ()), _provider_id)
OAUTH_APP_TOOLKIT_TYPES = tuple(CREDENTIAL_PROVIDERS)
# Types that also take a PAT: shareable, and a Default app never replaces their own sign-in
PAT_CAPABLE_TYPES = frozenset({'jira', 'confluence'})
# Self-hosted instance_url over http: admin opt-in for test instances only
_HTTP_INSTANCE_URLS = {'allowed': False}


def allow_http_instance_urls(value: bool) -> None:
    _HTTP_INSTANCE_URLS['allowed'] = bool(value)


def http_instance_urls_allowed() -> bool:
    return _HTTP_INSTANCE_URLS['allowed']


def provider_of(data: dict | None) -> OAuthProvider:
    """Records saved before ``provider`` existed are Microsoft Entra ID apps."""
    return OAUTH_PROVIDERS[(data or {}).get('provider') or MICROSOFT_ENTRA]


def is_provider_authority(provider: OAuthProvider, url) -> bool:
    """https on one of the provider's login hosts only: the app's client secret is posted there."""
    try:
        parsed = urlparse(str(url or '').strip())
    except ValueError:
        return False
    return parsed.scheme == 'https' and (parsed.hostname or '').lower() in provider.hosts and not parsed.username


def normalize_instance_url(value) -> str:
    """Scheme, host, port and path prefix of a self-hosted instance; raises ValueError on anything else."""
    text = str(value or '').strip()
    try:
        parsed = urlparse(text)
        port = parsed.port
    except ValueError as e:
        raise ValueError('Instance URL is not a valid URL') from e
    allowed = ('https', 'http') if http_instance_urls_allowed() else ('https',)
    if parsed.scheme not in allowed:
        raise ValueError('Instance URL must start with https://')
    if not parsed.hostname or parsed.username or parsed.password or '@' in parsed.netloc:
        raise ValueError('Instance URL must be a plain host, without user name or password')
    if parsed.query or parsed.fragment or parsed.params:
        raise ValueError('Instance URL must not have a query or fragment')
    host = parsed.hostname.lower()
    netloc = f'[{host}]' if ':' in host else host
    if port:
        netloc = f'{netloc}:{port}'
    return f'{parsed.scheme}://{netloc}{parsed.path.rstrip("/")}'


def pinned_token_endpoint(data: dict) -> str:
    """The token endpoint of a stored app, re-checked against the write-time rules; ValueError if it fails.

    Guards a record edited outside the API, and http apps left over after the admin flag is turned off.
    """
    provider = provider_of(data)
    if provider.self_hosted:
        if normalize_instance_url(data.get('instance_url')) != (data.get('instance_url') or '').rstrip('/'):
            raise ValueError('instance URL is not in its normal form')
    endpoint = token_endpoint(data)
    if not provider.self_hosted and not is_provider_authority(provider, endpoint):
        raise ValueError(f'token endpoint is not on a {provider.label} host')
    return endpoint


def _endpoint(data: dict, path: str) -> str:
    provider = provider_of(data)
    if provider.self_hosted:
        base = (data.get('instance_url') or '').rstrip('/')
        if not base:
            raise ValueError(f'{provider.label} app has no instance URL')
        return f'{base}{path}'
    if not provider.uses_discovery_endpoint:
        return path  # fixed absolute endpoint
    authority = (data.get('oauth_discovery_endpoint') or provider.default_discovery_endpoint).rstrip('/')
    return f'{authority}{path}'


def token_endpoint(data: dict) -> str:
    return _endpoint(data, provider_of(data).token_path)


def authorize_endpoint(data: dict) -> str:
    return _endpoint(data, provider_of(data).authorize_path)


class OAuthApp(BaseModel):
    """Client, authority, scopes and token refresh of one app, set here and not per credential:
    a Default-mode credential carries nothing but the app reference.
    """
    model_config = ConfigDict(
        extra='forbid',
        json_schema_extra={'metadata': {
            'label': 'OAuth app', 'section': OAUTH_APP_SECTION, 'type': OAUTH_APP_TYPE,
        }},
    )

    provider: ProviderId = Field(default=MICROSOFT_ENTRA, description='Identity provider; fixed after creation')
    client_id: str = Field(min_length=1, description='Application (client) ID')
    client_secret: SecretStr = Field(description='Client secret value', json_schema_extra={'format': 'password'})
    oauth_discovery_endpoint: str | None = Field(
        default=None,
        description="Authority, e.g. https://login.microsoftonline.com/<tenant_id>; empty uses the provider's default",
    )
    instance_url: str | None = Field(
        default=None, description='Base URL of a self-hosted instance (Data Center); fixed after creation')
    credential_types: list[str] | None = Field(
        default=None,
        description="Credential types of the provider this app serves; unset means all of them")
    scopes: dict[str, list[str]] = Field(
        default_factory=dict,
        description="Scopes requested for each credential type; empty uses the type's recommended set")
    auto_refresh_token: StrictBool = Field(
        default=True, description='Refresh access tokens with a refresh token instead of asking users to sign in')
    is_default: StrictBool = Field(
        default=False, description="Users of this provider's credentials get this app; one per provider")
    enabled: StrictBool = True
    allowed_project_ids: list[int] = Field(
        min_length=1,
        description='Projects that may use this app (required). The public project means every project')

    @field_validator('client_id')
    @classmethod
    def _strip_client_id(cls, value):
        value = value.strip()
        if not value:
            raise ValueError('Client ID is required')
        return value

    @field_validator('allowed_project_ids')
    @classmethod
    def _unique(cls, value):
        value = list(dict.fromkeys(int(i) for i in value))
        if not value:
            raise ValueError('Select at least one project')
        return value

    @field_validator('scopes')
    @classmethod
    def _clean_scopes(cls, value):
        cleaned = {key: [s.strip() for s in scopes if s and s.strip()] for key, scopes in value.items()}
        return {key: scopes for key, scopes in cleaned.items() if scopes}

    @model_validator(mode='after')
    def _match_provider(self):
        provider = OAUTH_PROVIDERS[self.provider]
        if provider.self_hosted:
            if not (self.instance_url or '').strip():
                raise ValueError(f'{provider.label} apps need an instance URL, e.g. {provider.instance_url_hint}')
            self.instance_url = normalize_instance_url(self.instance_url)
        elif (self.instance_url or '').strip():
            raise ValueError(f'{provider.label} apps have no instance URL')
        else:
            self.instance_url = None
        if provider.uses_discovery_endpoint:
            endpoint = (self.oauth_discovery_endpoint or '').strip().rstrip('/') or provider.default_discovery_endpoint
            if not is_provider_authority(provider, endpoint):
                raise ValueError(f'OAuth discovery endpoint must be {provider.discovery_endpoint_hint}')
            self.oauth_discovery_endpoint = endpoint
        elif (self.oauth_discovery_endpoint or '').strip():
            raise ValueError(f'{provider.label} apps have no OAuth discovery endpoint')
        else:
            self.oauth_discovery_endpoint = None
        unknown = set(self.scopes) - set(provider.credential_types)
        if unknown:
            raise ValueError(f"{provider.label} apps have no scopes for: {', '.join(sorted(unknown))}")
        self.scopes = {key: scopes for key, scopes in self.scopes.items() if scopes}
        if self.credential_types is not None:
            types = list(dict.fromkeys(self.credential_types))
            foreign = set(types) - set(provider.credential_types)
            if foreign:
                raise ValueError(f"{provider.label} apps cannot serve: {', '.join(sorted(foreign))}")
            if not types:
                raise ValueError('Enable at least one credential type for this app')
            # Keep the provider's order
            self.credential_types = [t for t in provider.credential_types if t in types]
        return self


def serves(app: dict | None, credential_type: str | None) -> bool:
    """Whether the app is switched on for this credential type (unset = the provider's default types)."""
    if not credential_type:
        return True
    types = (app or {}).get('credential_types')
    if types is None:
        return credential_type in default_credential_types(provider_of(app))
    return credential_type in types


def default_credential_types(provider: OAuthProvider) -> tuple[str, ...]:
    return provider.default_credential_types or provider.credential_types
