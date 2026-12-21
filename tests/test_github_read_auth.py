import copy
from http.client import BadStatusLine
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from datetime import datetime, timezone
import tempfile
import unittest
from unittest.mock import ANY, Mock, patch

from fleet import commands, critical_path, github_api, github_auth, github_usage, snapshot, state, watcher
from fleet.review_bot_api import APIError, GitHub
from test_initial_events import history, pull


class ReadAuthTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.c = {'repo': 'owner/repo', 'root': self.directory.name,
                  '_state': self.directory.name,
                  'github': {'read_auth': {'app_env_file': '/private/app.env', 'installation_id': 42}}}
        github_auth._TOKENS.clear()
        self.addCleanup(github_auth._TOKENS.clear)
        self.values = {'BUILDER_GITHUB_APP_ID': '7'}
        self.client = Mock()
        self.client.request.side_effect = self.request
        self.issued = 0
        self.installation = {'id': 42, 'app_id': 7, 'repository_selection': 'selected',
                             'account': {'login': 'owner'}, 'suspended_at': None,
                             'permissions': {'contents': 'write', 'issues': 'write', 'metadata': 'read',
                                             'pull_requests': 'read', 'checks': 'read', 'statuses': 'read',
                                             'actions': 'read', 'merge_queues': 'read'}}
        self.repositories = {'total_count': 1, 'repositories': [{'id': 1234, 'full_name': 'owner/repo'}]}
        self.scope = Mock()
        self.scope.request.side_effect = lambda method, path, **kw: self.repositories if method == 'GET' else None
        for target, kwargs in [
                ('fleet.github_auth.read_environment', {'return_value': self.values}),
                ('fleet.github_auth.app_client', {'return_value': self.client}),
                ('fleet.github_auth.GitHub', {'return_value': self.scope}),
                ('fleet.github_auth.time.time', {'return_value': 1000}),
                ('os.environ', {'GH_TOKEN': 'ghp_stock', 'GH_HOST': 'github.com'})]:
            p = patch.dict(target, kwargs) if target == 'os.environ' else patch(target, **kwargs)
            started = p.start()
            self.addCleanup(p.stop)
            if target.endswith('time.time'):
                self.clock = started

    def request(self, method, path, body=None, *, timeout):
        if method == 'GET':
            return self.installation
        self.issued += 1
        expiry = datetime.fromtimestamp(self.clock.return_value + 3600, timezone.utc).isoformat()
        return {'token': f'ghs_app_{self.issued}', 'expires_at': expiry}

    def test_cached_token_expires_and_refreshes_with_single_repo_read_scope(self):
        env, auth = github_auth.resolve(self.c)
        self.assertEqual(env['GH_TOKEN'], 'ghs_app_2')
        self.assertEqual(env['GITHUB_TOKEN'], 'ghs_app_2')
        self.assertEqual(auth, {'kind': 'app_installation', 'installation_id': 42})
        self.assertEqual(github_auth.resolve(self.c)[0]['GH_TOKEN'], 'ghs_app_2')
        self.assertEqual(self.issued, 2)
        expected = {'repository_ids': [1234],
                    'permissions': {'contents': 'read', 'issues': 'read', 'metadata': 'read',
                                    'pull_requests': 'read', 'checks': 'read', 'statuses': 'read',
                                    'actions': 'read', 'merge_queues': 'read'}}
        self.assertEqual(self.client.request.call_args.args[2], expected)
        self.clock.return_value = 4540
        self.assertEqual(github_auth.resolve(self.c)[0]['GH_TOKEN'], 'ghs_app_4')
        self.assertEqual(self.issued, 4)
        self.assertEqual(self.client.request.call_args.args[2], expected)
        self.scope.request.assert_any_call('DELETE', '/installation/token')

    def allow_consumer(self):
        self.c['github']['read_auth']['external_repos'] = ['owner/consumer']
        self.repositories['total_count'] = 2
        self.repositories['repositories'].append({'id': 5678, 'full_name': 'Owner/Consumer'})

    def test_project_and_external_watches_use_same_installation_with_scoped_tokens(self):
        self.allow_consumer()
        reads = []

        def execute(argv, cwd, *, env, github_identity):
            self.assertEqual(github_identity, 'app_installation:42')
            slug = 'owner/consumer' if 'owner/consumer' in argv[5] else 'owner/repo'
            repo_id = 5678 if slug == 'owner/consumer' else 1234
            url = f'https://api.github.com/repos/{slug}'
            meta = {'id': repo_id, 'full_name': slug, 'url': url}
            pr = {'number': 7, 'title': 'Done', 'html_url': f'https://github.com/{slug}/pull/7',
                  'head': {'sha': 'sha', 'ref': 'feature', 'repo': meta}, 'base': {'repo': meta},
                  'state': 'closed', 'created_at': '2026-01-01T00:00:00Z',
                  'merged_at': '2026-01-02T00:00:00Z', 'closed_at': '2026-01-02T00:00:00Z',
                  'updated_at': '2026-01-02T00:00:00Z'}
            reads.append((slug, env['GH_TOKEN']))
            body = ({'workflow_runs': []} if '/actions/runs?' in argv[5]
                    else pr if '/pulls/' in argv[5] else meta)
            return subprocess.CompletedProcess(argv, 0, 'HTTP/2 200\n\n' + json.dumps(body), '')

        with patch.object(commands, '_execute', side_effect=execute):
            self.assertEqual(watcher.watch(self.c, 7, timeout=0)['event'], 'merged')
            self.assertEqual(watcher.watch(self.c, 7, repo='owner/consumer', timeout=0)['event'], 'merged')
        self.assertEqual(set(reads), {('owner/repo', 'ghs_app_2'), ('owner/consumer', 'ghs_app_4')})
        self.assertEqual([call.args[2] for call in self.client.request.call_args_list if call.args[0] == 'POST'],
                         [{}, {'repository_ids': [1234], 'permissions': github_auth.READ_PERMISSIONS},
                          {}, {'repository_ids': [5678], 'permissions': github_auth.READ_PERMISSIONS}])

    def test_external_watch_refuses_unlisted_wrong_installation_and_mismatched_scope(self):
        self.allow_consumer()
        with patch.object(commands, '_execute') as gh:
            result = watcher.watch(self.c, 7, repo='owner/other', timeout=2)
            self.assertEqual(result['reason'], 'repo_identity_unavailable')
            self.client.request.assert_not_called()
            self.installation['id'] = 99
            result = watcher.watch(self.c, 7, repo='owner/consumer', timeout=2)
            self.assertEqual(result['reason'], 'repo_identity_unavailable')
            self.assertEqual(self.issued, 0)
            self.installation['id'] = 42
            self.repositories['repositories'][0] = {'id': 1234, 'full_name': 'owner/unexpected'}
            result = watcher.watch(self.c, 7, repo='owner/consumer', timeout=2)
            self.assertEqual(result['reason'], 'repo_identity_unavailable')
            minted = [call.args[2] for call in self.client.request.call_args_list if call.args[0] == 'POST']
            self.assertTrue(minted)
            self.assertEqual(set(map(len, minted)), {0})
            self.scope.request.assert_any_call('DELETE', '/installation/token', timeout=ANY)
        gh.assert_not_called()

    def test_unresolved_repo_id_does_not_mint_read_token(self):
        rows = self.repositories['repositories']
        for fields in ({}, {'id': '1234'}, {'id': True}, {'id': 0}):
            with self.subTest(fields=fields):
                rows[0] = {'full_name': 'owner/repo', **fields}
                self.issued = 0
                self.scope.request.reset_mock()
                self.assertIsNone(github_auth.resolve(self.c)[0])
                self.assertEqual(self.issued, 1)
                self.scope.request.assert_any_call('DELETE', '/installation/token')

    def test_rejected_scoped_mint_does_not_fall_back_to_stock_watch_reads(self):
        def reject_read_mint(method, path, body=None, *, timeout):
            if method == 'POST' and body:
                raise APIError(422)
            return self.request(method, path, body, timeout=timeout)

        self.client.request.side_effect = reject_read_mint
        with patch.object(commands, '_execute') as gh:
            result = watcher.watch(self.c, 7, timeout=2)
        self.assertEqual(result, {'pr': 7, 'event': 'snapshot_unavailable',
                                  'reason': 'repo_identity_unavailable'})
        gh.assert_not_called()

    def test_watch_deadline_in_cold_auth_and_renewal(self):
        for slow in ('lookup', 'probe_mint', 'scope', 'read_mint', 'renewal', None):
            with self.subTest(slow=slow):
                github_auth._TOKENS.clear()
                self.issued = 0
                self.clock.return_value = 1000
                now = 1000
                budget = 120 if slow is None else 2
                end = now + budget
                revoked = []

                def auth_request(method, path, body=None, *, timeout):
                    nonlocal now
                    step = 'lookup' if method == 'GET' else 'read_mint' if body else 'probe_mint'
                    self.assertEqual(timeout, min(30, end - now))
                    if slow == step or (slow == 'renewal' and self.issued == 3):
                        now += timeout
                        if step == 'lookup':
                            raise APIError()
                    else:
                        now += 0.125
                    return self.request(method, path, body, timeout=timeout)

                def installation_client(token, **kw):
                    def open_request(request, *, timeout):
                        nonlocal now
                        if request.method == 'DELETE':
                            revoked.append((token, timeout))
                            if now >= end and slow == 'read_mint':
                                raise BadStatusLine('HTTP/')
                            return io.BytesIO()
                        self.assertEqual(timeout, min(30, end - now))
                        now += timeout if slow == 'scope' else 0.125
                        return io.BytesIO(json.dumps(self.repositories).encode())
                    client = GitHub(token, **kw)
                    client.opener = Mock(open=open_request)
                    return client

                def collect(c, *args, **kw):
                    nonlocal now
                    if slow == 'renewal':
                        self.clock.return_value = 4540
                        now = end - 0.5
                        commands.gh(c, 'api', 'repos/owner/repo/pulls/7')
                        self.fail('expired renewal started a PR data read')
                    return history(pull(state='merged'))

                self.client.request.side_effect = auth_request
                with patch.object(github_auth.time, 'monotonic', side_effect=lambda: now), \
                        patch.object(github_auth, 'GitHub', side_effect=installation_client), \
                        patch.object(watcher.github, 'collect', side_effect=collect), \
                        patch.object(commands, '_execute', return_value=subprocess.CompletedProcess(
                            [], 0, 'HTTP/2 200\n\n{"id": 1234}', '')) as gh:
                    result = watcher.watch(self.c, 7, timeout=budget)
                if slow is None:
                    self.assertEqual(result['event'], 'merged')
                    gh.assert_called_once()
                    self.assertEqual(gh.call_args.kwargs['env']['GH_TOKEN'], 'ghs_app_2')
                else:
                    self.assertEqual(result, {'pr': 7, 'event': 'timeout', 'seconds': 2})
                    self.assertEqual(gh.call_count, int(slow == 'renewal'))
                    self.assertEqual(list(github_auth._TOKENS.values()), (
                        [('ghs_app_2', 4600)] if slow == 'renewal' else []))
                expected = {'lookup': [], 'probe_mint': ['ghs_app_1'], 'scope': ['ghs_app_1'],
                            'read_mint': ['ghs_app_1', 'ghs_app_2'],
                            'renewal': ['ghs_app_1', 'ghs_app_3', 'ghs_app_4'], None: ['ghs_app_1']}
                self.assertEqual([token for token, _ in revoked], expected[slow])
                if slow not in ('lookup', None):
                    self.assertEqual(revoked[-1][1], 1)

    def test_installation_boundaries_and_errors_fall_back_without_secret_details(self):
        for field, value in [('id', 99), ('app_id', 9), ('repository_selection', 'all'),
                             ('suspended_at', 'today'), ('account', {'login': 'other'})]:
            with self.subTest(field=field):
                original = self.installation[field]
                self.installation[field] = value
                env, auth = github_auth.resolve(self.c)
                self.assertIsNone(env)
                self.assertEqual(auth['kind'], 'stock')
                self.installation[field] = original
        self.repositories['total_count'] = 2
        self.assertIsNone(github_auth.resolve(self.c)[0])
        self.scope.request.assert_any_call('DELETE', '/installation/token')
        with patch('fleet.github_auth.app_client', side_effect=ValueError('private-key-secret')):
            self.assertNotIn('private-key-secret', json.dumps(github_auth.resolve(self.c)))

    def test_cache_keys_isolate_repo_installation_and_credentials(self):
        github_auth.resolve(self.c)
        other = copy.deepcopy(self.c)
        other['repo'] = 'owner/other'
        self.repositories['repositories'][0]['full_name'] = 'owner/other'
        self.assertEqual(github_auth.resolve(other)[0]['GH_TOKEN'], 'ghs_app_4')
        self.repositories['repositories'][0]['full_name'] = 'owner/repo'
        self.c['github']['read_auth']['installation_id'] = 43
        self.installation['id'] = 43
        self.assertEqual(github_auth.resolve(self.c)[0]['GH_TOKEN'], 'ghs_app_6')
        self.values['BUILDER_GITHUB_APP_ID'] = '8'
        self.installation['app_id'] = 8
        self.assertEqual(github_auth.resolve(self.c)[0]['GH_TOKEN'], 'ghs_app_8')

    def test_pinned_gh_bypasses_path_shim_only_for_fleet_read_tokens(self):
        directory = Path(self.directory.name)
        stock = directory / 'stock gh'
        stock.write_text(f'#!{sys.executable}\n' + r'''
import json, os, sys
if '-i' in sys.argv:
    print('HTTP/2.0 200 OK\r\nX-RateLimit-Limit: 15000\r\nX-RateLimit-Remaining: 14999\r\nX-RateLimit-Reset: 6000\r\n\r\n')
print(json.dumps({'actor': os.environ['GH_TOKEN']}))
if os.environ.get('GH_DEBUG') == 'api':
    sys.stderr.write('> POST /graphql HTTP/1.1\n' if 'graphql' in sys.argv else '> GET /fixture HTTP/1.1\n')
''')
        stock.chmod(0o700)
        shim = directory / 'gh'
        shim.write_text(stock.read_text().replace("os.environ['GH_TOKEN']", "'shim-actor'"))
        shim.chmod(0o700)
        self.c['github']['gh'] = str(stock)
        usage_token = github_usage.configure(self.c, 'status')
        self.addCleanup(github_usage.reset, usage_token)
        with patch.dict(os.environ, {'PATH': self.directory.name + os.pathsep + os.environ['PATH']}), \
                patch('fleet.github_usage.enabled', return_value=True):
            for root in (self.directory.name, '/'):
                self.c['root'] = root
                self.assertEqual(commands.gh(self.c, 'api', 'repos/owner/repo')['actor'], 'ghs_app_2')
            with github_api.Session(self.c):
                self.assertEqual(commands.gh(self.c, 'api', 'graphql', '-f', 'query=query{viewer{login}}')['actor'], 'ghs_app_2')
                self.assertEqual(commands.gh(self.c, 'api', 'graphql', '-f', 'query=mutation{doThing}')['actor'], 'shim-actor')
                self.assertEqual(commands.gh(self.c, 'api', '-X', 'POST', 'repos/owner/repo/issues')['actor'], 'shim-actor')
            self.assertEqual(os.environ['GH_TOKEN'], 'ghp_stock')
            result = {'errors': []}
            with patch.object(snapshot.github, 'collect', side_effect=lambda c: commands.gh(c, 'api', 'repos/owner/repo')):
                snapshot._github(self.c, result)
            self.assertEqual(result['github_auth']['kind'], 'app_installation')
            self.assertIn('REST budget 14999/15000', snapshot.render({'repo': 'owner/repo', **result}))
            consumers = {row['identity']: (row['rest'], row['graphql'])
                         for row in github_usage.consumers(self.c)['consumers']}
            self.assertEqual(consumers, {'app_installation:42': (3, 1), 'stock': (1, 1)})
            self.c['github']['gh'] = str(directory / 'missing')
            with self.assertRaisesRegex(commands.CommandError, 'unavailable'):
                commands.gh(self.c, 'api', 'repos/owner/repo')
            del self.c['github']['gh']
            self.assertEqual(commands.gh(self.c, 'api', 'repos/owner/repo')['actor'], 'shim-actor')

    def test_identity_switch_discards_cached_body_and_backoff(self):
        self.c['github']['gh'] = '/trusted/stock-gh'
        with github_api.Session(self.c, persistent=True) as session:
            with patch.object(commands, '_execute', return_value=subprocess.CompletedProcess([], 0,
                    'HTTP/2.0 200 OK\r\nETag: private\r\n\r\n[1]', '')):
                commands.gh(self.c, 'api', 'issues')
            session.blocked_until = 3000
            with patch('fleet.github_auth.read_environment', side_effect=ValueError('secret')):
                with patch.object(commands, '_execute', return_value=subprocess.CompletedProcess([], 0,
                        'HTTP/2.0 200 OK\r\n\r\n[2]', '')) as execute:
                    self.assertEqual(commands.gh(self.c, 'api', 'issues'), [2])
                    self.assertNotIn('If-None-Match: private', execute.call_args.args[0])
                    self.assertNotIn('env', execute.call_args.kwargs)
                    self.assertEqual(execute.call_args.args[0][0], 'gh')
                    self.assertEqual(session.auth['kind'], 'stock')
        self.assertNotIn('ghs_app', (Path(self.directory.name) / 'github-api.json').read_text())

    def test_app_token_never_reaches_external_host(self):
        with github_api.Session(self.c), patch.object(commands, '_execute') as execute:
            with self.assertRaisesRegex(commands.CommandError, 'GitHub API host'):
                commands.gh(self.c, 'api', 'https://other.example/repos/owner/repo')
            execute.assert_not_called()

    def test_unusable_expiry_never_enters_token_cache(self):
        for expires in (None, 123, 'invalid', '1970-01-01T00:00:01Z'):
            with self.subTest(expires=expires):
                self.client.request.side_effect = lambda method, path, body=None, **kw: (
                    self.installation if method == 'GET' else
                    {'token': 'ghs_too_old', 'expires_at': expires})
                self.assertIsNone(github_auth.resolve(self.c)[0])
                self.assertFalse(github_auth._TOKENS)

    def test_critical_path_can_remove_with_stock_auth_when_app_loses_access(self):
        self.c['coordinator'] = {'terminal': 'main'}
        del self.installation['permissions']['statuses']
        state.write(self.c, 'snapshot', {
            'repo': self.c['repo'], 'generated_at': 1000, 'github': {'repo_id': 123},
            'collection': {'started_at': 1000, 'finished_at': 1000, 'period_seconds': 60}})
        state.write(self.c, 'critical-path', {'repo_id': 123, 'prs': [1, 2]})
        stdout = 'HTTP/2 200 OK\r\n\r\n{"id":123,"url":"https://api.github.com/repos/owner/repo"}'
        with (patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': 'main'}),
              patch.object(commands, '_execute', return_value=subprocess.CompletedProcess([], 0, stdout, ''))):
            self.assertEqual(critical_path.manage(self.c, 'remove', 1), [2])
        self.assertEqual(state.read(self.c, 'critical-path', None), {'repo_id': 123, 'prs': [2]})

    def test_missing_required_grants_name_permissions_and_fall_back_before_collection(self):
        del self.installation['permissions']['statuses']
        self.installation['permissions']['checks'] = 'none'
        env, auth = github_auth.resolve(self.c)
        self.assertIsNone(env)
        self.assertEqual(auth, {'kind': 'stock',
                               'fallback': 'read_auth App lacks checks:read, statuses:read'})
        self.assertEqual(self.issued, 0)
        self.assertFalse(github_auth._TOKENS)
        with patch.object(snapshot.github, 'collect', return_value={'prs': []}):
            result = {'errors': []}
            snapshot._github(self.c, result)
        self.assertEqual(result['github_auth'], auth)
        self.assertIn('read_auth App lacks checks:read, statuses:read',
                      snapshot.render({'repo': 'owner/repo', **result}))
