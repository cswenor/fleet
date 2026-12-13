from base64 import b64encode
import json
from subprocess import CompletedProcess
import tempfile
import unittest
from unittest.mock import patch

from fleet import commands, github, supervisor, watcher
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

    def test_supervisor_narrows_churn_while_direct_watch_keeps_pr_totals(self):
        self.pr.update(deletions=0)
        self.pr['head']['repo'] = {'node_id': 'source'}
        self.pr['base']['ref'] = 'main'
        closed = {'pageInfo': {'hasNextPage': False}, 'nodes': [
            {'number': 5, 'closedAt': '2026-11-05T00:00:00Z', 'headRefOid': 'prior',
             'headRepository': {'id': 'source'}},
            {'number': 6, 'closedAt': '2026-11-04T00:00:00Z', 'headRefOid': 'older-closure',
             'headRepository': {'id': 'source'}},
            {'number': 4, 'closedAt': '2026-11-06T00:00:00Z', 'headRefOid': 'fork',
             'headRepository': {'id': 'different-source'}},
            {'number': 3, 'closedAt': '2026-11-06T00:01:00Z', 'headRefOid': 'sha',
             'headRepository': {'id': 'source'}},
        ]}
        compares = []
        direct = False
        compare_cases = {
            'prior...sha': (2, 10, 'prior', 1),
            'prior...next': (10, 75, 'prior', 1),
            'prior...rewritten': (1, 1, 'fork-point', 1),
            'prior...unavailable': None,
            'prior...capped-files': (2, 0, 'prior', 300),
            'prior...larger-range': (22, 400, 'prior', 1),
            # PR-wide and range totals observed on actual Fleet replacements.
            'prior...fleet-133': (2, 190, 'prior', 1),
            'prior...fleet-147': (1, 104, 'prior', 1),
            'prior...fleet-163': (1, 261, 'prior', 1),
        }

        def response(c, *args, **kwargs):
            endpoint = args[-1]
            if args[1] == 'graphql':
                query = args[3]
                if 'pullRequests(states:[CLOSED]' in query:
                    self.assertFalse(direct, 'optional history delayed direct watch')
                    self.assertIn('branch=feature', args)
                    self.assertIn('target=main', args)
                    return {'data': {'repository': {
                        'pullRequest': {'mergeQueueEntry': None}, 'closed': closed}}}
                if 'mergeQueue(branch:' in query:
                    return {'data': {'repository': {'mergeQueue': None}}}
                return self.response(c, *args)
            if '/compare/' in endpoint:
                self.assertFalse(direct, 'optional compare delayed direct watch')
                pair = endpoint.split('/compare/')[1].split('?')[0]
                compares.append(pair)
                if compare_cases[pair] is None:
                    raise denied(endpoint)
                commits, lines, base, count = compare_cases[pair]
                return {'merge_base_commit': {'sha': base}, 'total_commits': commits,
                        'files': [{'additions': lines, 'deletions': 0}] * count}
            if endpoint == 'repos/owner/repo':
                return {'id': 1234, 'full_name': 'owner/repo', 'default_branch': 'main',
                        'url': 'https://api.github.com/repos/owner/repo'}
            if '/pulls?state=all' in endpoint:
                return [self.pr]
            if '/pulls?state=open' in endpoint:
                return [[self.pr]]
            if '/actions/runs?event=merge_group' in endpoint:
                return [{'workflow_runs': []}]
            if '/check-runs?' in endpoint:
                return [{'check_runs': []}]
            if '/commits?sha=main' in endpoint:
                return [[]]
            return self.response(c, *args)

        with tempfile.TemporaryDirectory() as directory, \
                patch.object(github, 'gh', side_effect=response), \
                patch.dict(github._pr_churn_compare_cache, clear=True):
            c = {'repo': 'owner/repo', '_state': directory,
                 'github': {'pr_churn': {'diff_lines': 50}}}
            for head, raw, expected, signals in [
                ('sha', (23, 392), (2, 10), ''),
                ('next', (23, 392), (10, 75), 'commits>=10, diff_lines>=50'),
                ('rewritten', (23, 392), (23, 392), 'commits>=10, diff_lines>=50'),
                ('unavailable', (23, 392), (23, 392), 'commits>=10, diff_lines>=50'),
                ('capped-files', (23, 392), (2, 392), 'diff_lines>=50'),
                ('larger-range', (5, 24), (5, 24), ''),
                ('fleet-133', (5, 24), (2, 24), ''),
                ('fleet-147', (4, 14), (1, 14), ''),
                ('fleet-163', (4, 172), (1, 172), 'diff_lines>=50'),
                ('prior', (23, 392), (0, 0), ''),
            ]:
                self.pr['head']['sha'] = head
                self.pr.update(commits=raw[0], additions=raw[1])
                direct = True
                with self.subTest(head=head, mode='direct'):
                    pull = github.collect(c, 7, expected_repo_id=1234)['prs'][0]
                    self.assertEqual((pull['churn']['commits'], pull['churn']['diff_lines']), raw)
                direct = False
                with self.subTest(head=head, mode='supervisor'):
                    data = github.collect(c, expected_repo_id=1234)
                    churn = data['prs'][0]['churn']
                    self.assertEqual((churn['commits'], churn['diff_lines']), expected)
                    alerts = supervisor.alerts({'github': data, 'quota': {'may_start': True}}, c)
                    self.assertEqual(bool(alerts), bool(signals))
                    if signals:
                        self.assertIn(f'signals={signals}.', alerts[0]['body'])
        self.assertEqual(compares, list(compare_cases))

    def test_history_only_graphql_error_preserves_queue_exit_wake(self):
        self.pr.update(commits=23, additions=360, deletions=32, auto_merge=None)
        self.pr['head']['repo'] = {'node_id': 'source'}
        self.pr['base']['ref'] = 'main'
        payload = {'data': {'repository': {
            'pullRequest': {'mergeQueueEntry': {'id': 'entry'}},
            'closed': {'nodes': [], 'pageInfo': {'hasNextPage': False}},
        }}}

        def execute(argv, root, **kwargs):
            failed = bool(payload.get('errors'))
            return CompletedProcess(argv, int(failed), json.dumps(payload), 'gh: field error' if failed else '')

        def response(c, *args, **kwargs):
            endpoint = args[-1]
            if args[1] == 'graphql':
                if 'mergeQueue(branch:' in args[3]:
                    return {'data': {'repository': {'mergeQueue': None}}}
                return commands.gh(c, *args, **kwargs)
            if endpoint == 'repos/owner/repo':
                return {'full_name': 'owner/repo', 'default_branch': 'main'}
            if '/pulls?state=all' in endpoint:
                return [self.pr]
            if '/pulls?state=open' in endpoint:
                return [[self.pr]]
            if '/actions/runs?event=merge_group' in endpoint:
                return [{'workflow_runs': []}]
            if '/check-runs?' in endpoint:
                return [{'check_runs': []}]
            if '/commits?sha=main' in endpoint:
                return [[]]
            return self.response(c, *args)

        with tempfile.TemporaryDirectory() as directory, \
                patch.object(commands, '_execute', side_effect=execute), \
                patch.object(github, 'gh', side_effect=response):
            c = {'repo': 'owner/repo', 'root': '.', '_state': directory}
            before = github.collect(c)
            payload['data']['repository']['pullRequest']['mergeQueueEntry'] = None
            payload['data']['repository']['closed'] = None
            payload['errors'] = [{'path': ['repository', 'closed'], 'message': 'field error'}]
            after = github.collect(c)
            self.assertIn('PR #7 merge_queue exited',
                          [event['subject'] for event in github.events(before, after)])
            self.assertEqual(after['prs'][0]['churn']['commits'], 23)

            payload['errors'].append({'path': ['repository', 'pullRequest', 'mergeQueueEntry'],
                                      'message': 'queue error'})
            unknown = github.collect(c)
            self.assertTrue(unknown['prs'][0]['merge_queue_unknown'])
            self.assertNotIn('PR #7 merge_queue exited',
                             [event['subject'] for event in github.events(before, unknown)])

    def test_active_comparison_is_reused_after_many_other_heads(self):
        c = {'repo': 'owner/repo'}
        p = {'head': {'sha': 'first'}, 'commits': 23}
        first = 'repos/owner/repo/compare/prior...first?per_page=1'
        reads = []

        def response(c, *args):
            reads.append(args[-1])
            return {'merge_base_commit': {'sha': 'prior'}, 'total_commits': 2, 'files': []}

        with patch.object(github, 'gh', side_effect=response), \
                patch.dict(github._pr_churn_compare_cache, clear=True):
            github._churn_size(c, p, 'prior', 1234)
            for head in range(512):
                github._churn_size(c, {'head': {'sha': str(head)}, 'commits': 23}, 'prior', 1234)
            self.assertEqual(github._churn_size(c, p, 'prior', 1234), (2, 0))
        self.assertEqual(reads.count(first), 1)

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
