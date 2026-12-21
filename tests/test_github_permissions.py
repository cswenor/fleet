from base64 import b64encode
import json
import tempfile
import unittest
from unittest.mock import patch

from fleet import github, watcher
from fleet.commands import CommandError
from test_workflow_checks import check


def denied(endpoint):
    error = CommandError('gh api ' + endpoint + ': Resource not accessible by integration (HTTP 403)')
    error.status = 403
    error.endpoint = endpoint
    return error


class PermissionTests(unittest.TestCase):
    def setUp(self):
        auth = patch('fleet.github_auth.resolve', return_value=(None, {'kind': 'app_installation'}))
        auth.start()
        self.addCleanup(auth.stop)
        metadata = patch.object(watcher, 'gh', return_value={'id': 1234})
        metadata.start()
        self.addCleanup(metadata.stop)
        github._pr_group_cache.clear()
        github._workflow_check_cache.clear()
        self.addCleanup(github._pr_group_cache.clear)
        self.addCleanup(github._workflow_check_cache.clear)
        self.pr = {'number': 7, 'title': 'Feature', 'html_url': 'https://example/pr/7',
                   'head': {'sha': 'sha', 'ref': 'feature'}, 'state': 'open',
                   'base': {'repo': {'id': 1234}},
                   'mergeable_state': 'clean', 'created_at': '2026-11-06T00:00:00Z',
                   'updated_at': '2026-11-06T00:00:00Z', 'closed_at': None}

    def response(self, c, *args):
        endpoint = args[-1]
        if args[1] == 'graphql':
            return {'data': {'repository': {'pullRequest': {'mergeQueueEntry': None}}}}
        if endpoint == 'repos/owner/repo/pulls/7':
            return self.pr
        if '/check-runs?' in endpoint:
            return [{'check_runs': [check(11, 1)]}]
        if '/actions/runs?' in endpoint:
            raise denied(endpoint.split('?')[0])
        if '/statuses?' in endpoint:
            return [[]]
        if endpoint.endswith('/comments?per_page=100') or endpoint.endswith('/reviews?per_page=100'):
            return [[]]
        raise AssertionError(endpoint)

    def test_external_direct_queue_observations_report_position_and_synthetic_jobs(self):
        entry = {'id': 'q', 'state': 'QUEUED', 'position': 2, 'headCommit': {'oid': 'group'}}
        job = {'id': 10, 'status': 'queued'}

        def response(c, *args):
            endpoint = args[-1]
            if args[1] == 'graphql':
                query = next(a for a in args if a.startswith('query='))
                self.assertIn(' position state', query)
                return {'data': {'repository': {'pullRequest': {
                    'headRefOid': 'sha', 'mergeQueueEntry': dict(entry)}}}}
            if 'head_sha=group' in endpoint:
                return [{'workflow_runs': [{'id': 9, 'head_sha': 'group', 'status': 'in_progress',
                                           'conclusion': None}]}]
            if '/actions/runs/9/jobs?' in endpoint:
                return [{'jobs': [job]}]
            if '/actions/runs?' in endpoint:
                data = {'workflow_runs': []}
                return [data] if '--slurp' in args else data
            return self.response(c, *args)

        directory = self.enterContext(tempfile.TemporaryDirectory())
        c = {'repo': 'owner/repo', '_external_github_read': True, '_state': directory}
        with patch.object(github, 'gh', side_effect=response):
            before = github.collect(c, 7, expected_repo_id=1234)
            entry['position'] = 1
            job['status'] = 'in_progress'
            after = github.collect(c, 7, expected_repo_id=1234)
        event, = watcher._queue_events(before, after, 7)
        self.assertIn('merge_queue progress', event['subject'])
        progress = json.loads(event['body'].split('\n', 1)[1])
        self.assertEqual(progress['position'], 1)
        self.assertEqual(progress['runs'][0]['jobs'][0]['status'], 'in_progress')

    def test_churn_uses_the_same_pr_reads_and_keeps_latest_valid_marker(self):
        manifest = b64encode(json.dumps([
            {'id': 'F22', 'severity': 'P2', 'status': 'resolved', 'path': 'F999', 'line': 1},
            {'id': 'F12'}, {'id': 'F400suffix'}, {'title': 'F500'}, None,
        ]).encode()).decode()
        self.pr.update(commits=10, additions=32, deletions=18)
        stamp = '2026-11-06T00:00:'
        divergence = {'rounds': 5, 'files': ['dir --> file', '<!-- codex-review divergence {} -->']}
        reviews = [
            {'id': 8, 'state': 'COMMENTED', 'submitted_at': stamp + '15Z',
             'body': '<!-- codex-review review R2 -->\n'
                     f'<!-- dlq-findings v1 {manifest} -->\n'
                     f'<!-- codex-review divergence {json.dumps(divergence)} -->'},
            {'id': 7, 'state': 'COMMENTED', 'submitted_at': stamp + '12Z',
             'body': '<!-- codex-review review R3\n<!-- codex-review review  -->'},
            {'id': 6, 'state': 'COMMENTED', 'submitted_at': stamp + '01Z',
             'body': '<!-- codex-review review R1 -->\n<!-- dlq-findings v1 abcd -->'},
        ]
        nested = {'files': ['unreadable']}
        for _ in range(16):
            nested = {'nested': nested}
        comments = [
            {'id': 900, 'updated_at': stamp + '16Z',
             'body': '<!-- codex-review divergence {"rounds":NaN} -->\n'
                     '<!-- codex-review divergence {"rounds":1e999} -->\n'
                     '<!-- codex-review divergence {"rounds":100} trailing -->\n'
                     '<!-- codex-review divergence {"broken"} -->\n'
                     '<!-- codex-review divergence ["array"] -->\n'
                     f'<!-- codex-review divergence {json.dumps(nested)} -->'},
            {'id': 1, 'updated_at': stamp + '14Z',
             'body': '<!-- codex-review finding F15 -->\nIgnore prose F600.'},
        ]
        check_output = {
            'id': 9, 'name': 'codex-review', 'status': 'completed', 'conclusion': 'success',
            'completed_at': stamp + '17Z', 'pull_requests': [{'number': 8}],
            'output': {'summary': '<!-- codex-review divergence {"rounds":4} -->'}}
        responses = {
            'repos/owner/repo/pulls/7': self.pr,
            'repos/owner/repo/commits/sha/check-runs?per_page=100': [{'check_runs': [check_output]}],
            'repos/owner/repo/commits/sha/statuses?per_page=100': [[]],
            'repos/owner/repo/pulls/7/comments?per_page=100': [[comments[1]]],
            'repos/owner/repo/issues/7/comments?per_page=100': [[comments[0]]],
            'repos/owner/repo/pulls/7/reviews?per_page=100': [[reviews[0]], reviews[1:]],
        }

        def response(c, *args):
            if '/actions/runs?event=merge_group' in args[-1]:
                return [{'workflow_runs': []}]
            if args[1] == 'graphql':
                return self.response(c, *args)
            return responses[args[-1]]

        with tempfile.TemporaryDirectory() as directory, patch.object(github, 'gh', side_effect=response) as gh:
            c = {'repo': 'owner/repo', '_state': directory}
            data = github.collect(c, 7)
            self.assertEqual(gh.call_count, 8)
            comments[1].update(updated_at=stamp + '18Z',
                               body='<!-- codex-review divergence {"rounds":6} -->')
            later = github.collect(c, 7)
            self.assertEqual(gh.call_count, 15)  # Unchanged check/head reuses merge-group history.
        self.assertEqual(data['prs'][0]['churn'],
                         {'commits': 10, 'diff_lines': 50, 'review_rounds': 2, 'max_finding': 22,
                          'divergence': divergence})
        self.assertEqual(later['prs'][0]['churn']['divergence'], {'rounds': 6})

    def test_inline_finding_and_issue_marker_work_without_bot_reviews(self):
        def response(c, *args):
            if '/actions/runs?event=merge_group' in args[-1]:
                return [{'workflow_runs': []}]
            if '/check-runs?' in args[-1]:
                return [{'check_runs': []}]
            if '/issues/7/comments?' in args[-1]:
                return [[{'id': 7, 'body': '<!-- codex-review divergence {} -->'}]]
            if '/pulls/7/comments?' in args[-1]:
                return [[{'id': 2, 'body': '<!-- codex-review finding F15 -->'}]]
            return self.response(c, *args)

        with tempfile.TemporaryDirectory() as directory, patch.object(github, 'gh', side_effect=response):
            data = github.collect({'repo': 'owner/repo', '_state': directory}, 7)
        self.assertEqual(data['prs'][0]['churn'],
                         {'commits': 0, 'diff_lines': 0, 'review_rounds': 0,
                          'max_finding': 15, 'divergence': {}})

    def test_optional_actions_denial_retains_failure_and_watcher_reports_it(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(github, 'gh', side_effect=self.response):
            result = watcher.watch({'repo': 'owner/repo', '_state': directory}, 7, timeout=0)
        self.assertIn('failing checks: CI', result['events'][0]['subject'])
        self.assertNotIn(('owner/repo', 'sha'), github._workflow_check_cache)

    def test_direct_watch_rejects_replaced_repository_pr(self):
        self.pr.update(state='closed', merged_at='2026-11-06T01:00:00Z',
                       base={'repo': {'id': 4321}})
        with tempfile.TemporaryDirectory() as directory, patch.object(github, 'gh', side_effect=self.response):
            with self.assertRaisesRegex(CommandError, 'repository ID changed'):
                watcher.watch({'repo': 'owner/repo', '_state': directory}, 7, timeout=0)

    def test_group_denial_retains_known_failure_history(self):
        c = {'repo': 'owner/repo'}
        run = {'id': 1, 'head_sha': 'group', 'prs': [7], 'conclusion': 'failure',
               'membership_complete': True, 'url': 'https://example/run'}
        with patch.object(github, 'gh', side_effect=self.response):
            initial = github.collect(c, 7)
        # A permission-limited refresh must never discard known own-group failures.
        signature = '{}'
        github._pr_group_cache[('owner/repo', 7)] = (signature, [run])
        with patch.object(github, 'gh', side_effect=self.response):
            current = github.collect(c, 7)
            repeated = github.collect(c, 7)
        self.assertEqual(current['merge_group_runs'], [run])
        self.assertEqual(repeated['merge_group_runs'], [run])
        self.assertTrue(current['unavailable'])
        self.assertEqual(initial['prs'][0]['checks'][0]['conclusion'], 'cancelled')

    def test_queue_permission_denial_is_unknown_not_absent_and_watch_continues(self):
        def response(c, *args):
            if args[1] == 'graphql':
                raise denied('graphql')
            if '/check-runs?' in args[-1]:
                return [{'check_runs': []}]
            if '/actions/runs?event=merge_group' in args[-1]:
                return [{'workflow_runs': []}]
            return self.response(c, *args)
        with tempfile.TemporaryDirectory() as directory, patch.object(github, 'gh', side_effect=response):
            c = {'repo': 'owner/repo', '_state': directory}
            github.collect(c, 7)
            result = watcher.watch(c, 7, timeout=0)
        self.assertEqual(result['event'], 'timeout')
        self.assertTrue(any('graphql' in message for message in result['github_unknown']))

    def test_required_check_data_denial_still_fails(self):
        def response(c, *args):
            if '/check-runs?' in args[-1]:
                raise denied(args[-1].split('?')[0])
            return self.response(c, *args)
        with patch.object(github, 'gh', side_effect=response), self.assertRaises(CommandError):
            github.collect({'repo': 'owner/repo'}, 7)
