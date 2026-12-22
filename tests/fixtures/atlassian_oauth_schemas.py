"""Jira/Confluence schemas as the SDK registers them (#7920): metadata.oauth declares providers and scopes.

Mirrors elitea_sdk/configurations/atlassian_oauth.py so platform tests need no SDK install.
"""


def _option(value):
    return {'value': value, 'label': value, 'description': value}


_DC = {'checkbox_options': [_option('READ'), _option('WRITE'), _option('ADMIN')], 'default': ['WRITE']}


def _schema(label, cloud_options, cloud_default):
    return {'metadata': {'label': label, 'oauth': {
        'providers': ['atlassian_cloud', 'atlassian_dc'],
        'scopes': {'atlassian_cloud': {'checkbox_options': [_option(o) for o in cloud_options],
                                       'default': cloud_default},
                   'atlassian_dc': _DC},
        'login_fields': ['cloud_id', 'account']}}, 'properties': {}}


SCHEMAS = {
    'jira': _schema('Jira', ['read:jira-work', 'write:jira-work', 'read:jira-user', 'manage:jira-project'],
                    ['read:jira-work', 'write:jira-work', 'read:jira-user']),
    'confluence': _schema('Confluence', ['read:confluence-content.all', 'read:confluence-space.summary',
                                         'search:confluence', 'write:confluence-content', 'read:confluence-user'],
                          ['read:confluence-content.all', 'read:confluence-space.summary', 'search:confluence',
                           'write:confluence-content']),
    # #7923 (D12): mirrors elitea_sdk/configurations/github.py; OAuth Apps pick scopes, GitHub Apps take none
    'github': {'metadata': {'label': 'GitHub', 'oauth': {
        'providers': ['github', 'github_enterprise', 'github_app', 'github_enterprise_app'],
        'scopes': {p: {'checkbox_options': [_option(o) for o in ('repo', 'read:org', 'read:user', 'workflow')],
                       'default': ['repo', 'read:org', 'read:user']} for p in ('github', 'github_enterprise')},
        'login_fields': ['account']}}, 'properties': {}},
    # #7924: mirrors elitea_sdk/configurations/gitlab.py
    'gitlab': {'metadata': {'label': 'GitLab', 'oauth': {
        'providers': ['gitlab', 'gitlab_self_managed'],
        'scopes': {p: {'checkbox_options': [_option(o) for o in ('api', 'read_api', 'read_repository',
                                                                 'write_repository', 'read_user')],
                       'default': ['api', 'read_user']} for p in ('gitlab', 'gitlab_self_managed')},
        'login_fields': ['account']}}, 'properties': {}},
}


def register(oauth_app_module):
    for credential_type, schema in SCHEMAS.items():
        oauth_app_module.declare_credential_providers(credential_type, schema)
