"""Process-local installation credentials for GitHub reads; never persist tokens."""
from collections import OrderedDict
from datetime import datetime
import hashlib
from http.client import HTTPException
import os
import sys
import time

from .github_api import CollectionDeadlineExpired
from .review_bot_api import APIError, GitHub, REQUEST_TIMEOUT, app_client
from .service_env import read_environment


_TOKENS = OrderedDict()
READ_PERMISSIONS = {'contents': 'read', 'pull_requests': 'read', 'checks': 'read',
                    'actions': 'read', 'statuses': 'read', 'merge_queues': 'read',
                    'issues': 'read', 'metadata': 'read'}


class MissingPermissions(ValueError):
    pass


def _remaining(deadline):
    if deadline is None:
        return REQUEST_TIMEOUT
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise CollectionDeadlineExpired()
    return min(REQUEST_TIMEOUT, remaining)


def _revoke(client, deadline, *, debug):
    if deadline is None:
        client.request('DELETE', '/installation/token')
        return
    # Cleanup is not collection: give it at least one second even after expiry.
    timeout = min(REQUEST_TIMEOUT, max(1, deadline - time.monotonic()))
    try:
        client.request('DELETE', '/installation/token', timeout=timeout)
    except (APIError, HTTPException):
        if time.monotonic() < deadline:
            raise
        if debug:
            print('{"github_auth_cleanup": "late token revocation failed"}', file=sys.stderr)


def resolve(c, *, deadline=None):
    auth = c.get('github', {}).get('read_auth')
    if not auth:
        return None, {'kind': 'stock'}
    try:
        _remaining(deadline)
        if os.environ.get('GH_HOST', 'github.com') not in ('github.com', 'api.github.com'):
            raise ValueError()
        values = read_environment(auth['app_env_file'])
        external = c.get('_external_github_read', False)
        key = (c['repo'].lower(), external, auth['installation_id'], auth['app_env_file'],
               hashlib.sha256(repr(sorted(values.items())).encode()).hexdigest())
        cached = _TOKENS.get(key)
        if cached and cached[1] > time.time() + 60:
            _TOKENS.move_to_end(key)
            token = cached[0]
        else:
            app_id = int(values['BUILDER_GITHUB_APP_ID'])
            client = app_client({'id': app_id, 'env_file': auth['app_env_file']},
                                'builder', values=values)
            installation = client.request('GET', f'/repos/{c["repo"]}/installation',
                                          timeout=_remaining(deadline))
            _remaining(deadline)
            if (not isinstance(installation, dict) or installation.get('id') != auth['installation_id']
                    or installation.get('app_id') != app_id
                    or installation.get('repository_selection') != 'selected'
                    or not isinstance(installation.get('account'), dict)
                    or not isinstance(installation['account'].get('login'), str)
                    or installation.get('account', {}).get('login', '').lower() != c['repo'].split('/')[0].lower()
                    or installation.get('suspended_at') is not None):
                raise ValueError()
            permissions = installation.get('permissions', {})
            if not isinstance(permissions, dict):
                raise ValueError()
            missing = [name + ':read' for name in sorted(READ_PERMISSIONS)
                       if permissions.get(name) not in ('read', 'write')]
            if missing:
                raise MissingPermissions('read_auth App lacks ' + ', '.join(missing))
            token_path = f'/app/installations/{auth["installation_id"]}/access_tokens'
            identity = f'app_installation:{auth["installation_id"]}'
            if external:
                # The explicit read uses only this repository in the same installation.
                scope = {'repositories': [c['repo'].split('/')[1]]}
            else:
                # Verify the project's usual single-repository installation using
                # an unrestricted probe token, then immediately revoke that token.
                issued = client.request('POST', token_path, {}, timeout=_remaining(deadline))
                probe = GitHub(_token(issued), identity=identity)
                try:
                    from .review_bot_apps import verify_repository_scope
                    repo_id = verify_repository_scope(probe, c['repo'], timeout=_remaining(deadline))
                finally:
                    _revoke(probe, deadline, debug=c.get('_github_debug'))
                if type(repo_id) is not int or repo_id < 1:
                    raise ValueError()
                scope = {'repository_ids': [repo_id]}
            issued = client.request('POST', token_path, {**scope, 'permissions': READ_PERMISSIONS},
                                    timeout=_remaining(deadline))
            token = _token(issued)
            try:
                if not isinstance(issued.get('expires_at'), str):
                    raise ValueError()
                expires = datetime.fromisoformat(issued['expires_at'].replace('Z', '+00:00'))
                if expires.tzinfo is None or expires.timestamp() <= time.time() + 60:
                    raise ValueError()
            finally:
                if deadline is not None and time.monotonic() >= deadline:
                    _revoke(GitHub(token, identity=identity), deadline, debug=c.get('_github_debug'))
                    raise CollectionDeadlineExpired()
            _TOKENS[key] = (token, expires.timestamp())
            _TOKENS.move_to_end(key)
            while len(_TOKENS) > 32:
                _TOKENS.popitem(last=False)
        return {**os.environ, 'GH_TOKEN': token, 'GITHUB_TOKEN': token}, {
            'kind': 'app_installation', 'installation_id': auth['installation_id']}
    except MissingPermissions as error:
        _remaining(deadline)
        return None, {'kind': 'stock', 'fallback': str(error)}
    except (APIError, ValueError, KeyError, TypeError, OverflowError, OSError):
        _remaining(deadline)
        # Credential/API response details can contain secrets. Never expose them.
        return None, {'kind': 'stock', 'fallback': 'App read credentials unavailable or invalid'}


def _token(issued):
    token = issued.get('token') if isinstance(issued, dict) else None
    if not isinstance(token, str) or not token or any(char.isspace() for char in token):
        raise ValueError('App installation token unavailable')
    return token
