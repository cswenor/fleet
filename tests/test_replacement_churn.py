from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from fleet import cli, commands, github, github_api, snapshot, state, supervisor, watcher
from test_github_api import budget, response


class ReplacementChurnTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.c = {'_state': directory, 'root': directory, 'repo': 'owner/repo',
                  'builder': {'slots': [], 'max': 2},
                  'disk': {'path': directory, 'min_free_gb': 0}, 'coordinator': {'run': 'main'},
                  'github': {'pr_churn': {'diff_lines': 50}}, 'status': {'url': '', 'token_env': ''}}
        self.repo_path = 'repos/owner/repo'
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.pull = self.pr(7, 'current')
        self.prior = self.pr(6, 'prior', hours=2)
        self.rows = [self.pull, self.pr(5, 'earlier', hours=3), self.prior]
        self.paths = []
        self.entry = None
        self.compare = (2, 10, 'prior', 1)
        self.compare_headers = None
        self.required_headers = None
        self.enterContext(patch.dict(getattr(github, '_pr_churn_compare_cache', {}), clear=True))
        fixtures = {snapshot.health: {'collect': {'builders': [], 'worktrees': [], 'errors': []},
                                      'coordinator': {'terminal': 'main', 'state': 'up'}},
                    snapshot.quota: {'collect': {'may_start': True}}}
        for module, methods in fixtures.items():
            for method, result in methods.items():
                self.enterContext(patch.object(module, method, return_value=result))
        self.enterContext(patch('fleet.github_auth.resolve', return_value=(None, {'kind': 'app_installation'})))
        self.enterContext(patch.object(commands, '_execute', side_effect=self.transport))

    def stamp(self, hours=0):
        return (self.now - timedelta(hours=hours)).isoformat().replace('+00:00', 'Z')

    def pr(self, number, sha, *, hours=None):
        return {'number': number, 'title': 'Feature', 'html_url': f'https://example/pr/{number}',
                'head': {'ref': 'feature', 'sha': sha, 'repo': {'id': 42, 'full_name': 'owner/repo'}},
                'base': {'ref': 'main', 'repo': {'id': 42}}, 'auto_merge': None,
                'state': 'open' if hours is None else 'closed', 'mergeable_state': 'dirty',
                'created_at': self.stamp(25 if hours is not None else 1), 'updated_at': self.stamp(),
                'closed_at': None if hours is None else self.stamp(hours), 'merged_at': None,
                'commits': 23, 'additions': 360, 'deletions': 32}

    def transport(self, argv, cwd, **options):
        if argv[:3] == ['gh', 'auth', 'token']:
            return subprocess.CompletedProcess(argv, 1, '', '')
        if argv[2] == 'graphql':
            query = next(a for a in argv if a.startswith('query='))
            self.paths.append(query)
            if 'mergeQueueEntry' in query:
                repo = {'pullRequest': {'mergeQueueEntry': self.entry}}
            elif 'mergeQueue(branch:' in query:
                repo = {'mergeQueue': None}
            else:
                raise AssertionError(query)
            self.assertNotIn('pullRequests', query)
            return subprocess.CompletedProcess(argv, 0, json.dumps({'data': {'repository': repo}}), '')
        endpoint = argv[5]
        self.paths.append(endpoint)
        if endpoint in (self.repo_path, f'https://api.github.com/{self.repo_path}'):
            return response({'id': 42, 'full_name': 'owner/repo', 'default_branch': 'main',
                             'url': 'https://api.github.com/' + self.repo_path})
        if '/compare/' in endpoint:
            if self.compare == 'timeout':
                raise github_api.CollectionDeadlineExpired()
            if self.compare is None:
                return response(status=404, code=1)
            commits, lines, base, count = self.compare
            return response({'merge_base_commit': {'sha': base}, 'total_commits': commits,
                             'files': [{'additions': lines, 'deletions': 0}] * count},
                            headers=self.compare_headers)
        if '/pulls?state=all' in endpoint:
            return response(self.rows)
        if '/pulls?state=open' in endpoint:
            return response([p for p in self.rows if p['state'] == 'open'])
        if endpoint.endswith('/pulls/7'):
            return response(self.pull)
        if '/check-runs?' in endpoint:
            return response({'check_runs': []})
        if '/actions/runs?' in endpoint:
            return response({'workflow_runs': []})
        if '/commits?' in endpoint:
            return response([], headers=self.required_headers)
        if any(part in endpoint for part in ('/statuses?', '/comments?', '/reviews?')):
            return response([])
        raise AssertionError(endpoint)

    def run_serve(self):
        with (patch.object(cli, 'load', return_value=self.c), patch('sys.argv', [
                'fleet', 'serve', '--once', '--no-deliver']), patch.object(supervisor.signal, 'signal'),
                redirect_stdout(io.StringIO())):
            self.assertEqual(cli.main(), 0)
        return state.read(self.c, 'snapshot')

    @staticmethod
    def size(github_data):
        churn = next(p['churn'] for p in github_data['prs'] if p['number'] == 7)
        return churn['commits'], churn['diff_lines']

    def test_only_supervisors_compare_and_both_publish_for_shared_watch(self):
        self.assertEqual(self.size(snapshot.collect(self.c)['github']), (23, 392))
        direct = watcher.watch(self.c, 7, timeout=1, include_seen=True)
        self.assertEqual(direct['churn']['commits'], 23)
        self.assertFalse(any('/compare/' in path for path in self.paths))
        for mode in ('legacy', 'log'):
            self.c['lane_log'] = mode
            data = self.run_serve()['github']
            self.assertEqual(self.size(data), (2, 10))
            self.assertFalse(supervisor.alerts({'github': data, 'quota': {'may_start': True}}, self.c))
            seen = watcher.watch(self.c, 7, timeout=1, include_seen=True)
            self.assertEqual(seen['churn']['commits'], 2)
        self.assertEqual(sum('/compare/' in path for path in self.paths), 1)

    def test_predecessor_and_ancestry_guards_with_capped_live_examples(self):
        for name, hours, prior_fields, totals, compare, expected in (
                ('old', 25, {}, (23, 392), None, (23, 392)),
                ('late', 0, {}, (23, 392), None, (23, 392)),
                ('merged', 2, {'merged_at': self.stamp(2)}, (23, 392), None, (23, 392)),
                ('fork', 2, {'head': self.pr(6, 'fork')['head'] | {'repo': {'id': 314}}},
                 (23, 392), None, (23, 392)),
                ('different-target', 2, {'base': self.prior['base'] | {'ref': 'old'}},
                 (23, 392), None, (23, 392)),
                ('unrelated', 2, {}, (23, 392), (2, 10, 'other', 1), (23, 392)),
                ('unavailable', 2, {}, (23, 392), None, (23, 392)),
                ('truncated', 2, {}, (23, 392), (2, 10, 'prior', 300), (23, 392)),
                ('incremental', 2, {}, (23, 392), (10, 75, 'prior', 1), (10, 75)),
                ('fleet-133', 2, {}, (5, 24), (2, 190, 'prior', 1), (2, 24)),
                ('fleet-147', 2, {}, (4, 14), (1, 104, 'prior', 1), (1, 14)),
                ('fleet-163', 2, {}, (4, 172), (1, 261, 'prior', 1), (1, 172))):
            with self.subTest(case=name):
                self.pull = self.pr(7, name) | dict(commits=totals[0], additions=totals[1], deletions=0)
                self.rows = [self.pull, self.pr(6, 'prior', hours=hours) | prior_fields]
                self.compare = compare
                self.paths.clear()
                data = self.run_serve()['github']
                self.assertEqual(self.size(data), expected)
                self.assertEqual(any('/compare/' in path for path in self.paths),
                                 name not in ('old', 'late', 'merged', 'fork', 'different-target'))
                if name == 'incremental':
                    self.assertIn('commits>=10, diff_lines>=50', supervisor.alerts(
                        {'github': data, 'quota': {'may_start': True}}, self.c)[0]['body'])

    def test_cold_comparison_does_not_spend_into_known_reserve(self):
        reset = int(self.now.timestamp()) + 600
        for remaining, expected in ((500, (23, 392)), (501, (2, 10)), (500, (2, 10))):
            with self.subTest(remaining=remaining, expected=expected):
                self.required_headers = budget(remaining=remaining, reset=reset)
                self.compare_headers = budget(remaining=remaining - 1, reset=reset)
                self.paths.clear()
                saved = self.run_serve()
                self.assertEqual(self.size(saved['github']), expected)
                self.assertEqual(saved['github_budget']['remaining'], 500)
                self.assertFalse(saved['github_budget'].get('blocked'))
                self.assertEqual(any('/compare/' in path for path in self.paths), remaining == 501)

    def test_optional_timeout_and_budget_crossing_preserve_queue_exit_and_snapshot(self):
        self.entry = {'id': 'entry'}
        self.compare = 'timeout'
        before = self.run_serve()['github']
        self.assertEqual(self.size(before), (23, 392))
        self.entry = None
        self.pull['head']['sha'] = 'updated'
        self.rows.append(self.pr(8, 'second-current'))
        self.compare = (2, 10, 'prior', 1)
        reset = int(self.now.timestamp()) + 600
        self.required_headers = budget(remaining=501, reset=reset)
        self.compare_headers = budget(remaining=499, reset=reset)
        self.paths.clear()
        after = self.run_serve()
        self.assertEqual(after['errors'], [])
        self.assertEqual(self.size(after['github']), (2, 10))
        self.assertEqual(after['github_budget']['reset'], reset)
        self.assertTrue(after['github_budget']['blocked'])
        self.assertEqual([x for x in self.paths if '/compare/' in x], [self.paths[-1]])
        self.assertIn('/compare/prior...updated?', self.paths[-1])
        self.assertIn('PR #7 merge_queue exited',
                      [event['subject'] for event in github.events(before, after['github'])])
