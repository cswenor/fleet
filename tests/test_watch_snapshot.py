import copy
import io
import json
import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from fleet import cli, github_api, snapshot, state, watcher
from fleet.commands import CommandError, gh
from test_initial_events import history, pull


class SharedSnapshotTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.c = {'repo': 'owner/repo', '_state': directory.name, 'interval_seconds': 60}
        self.now = 1000
        self.current = dict(history(pull(auto_merge={'enabled': True})), repo_id=1234)
        metadata = patch.object(watcher, 'gh', return_value={'id': 1234})
        self.metadata = metadata.start()
        self.addCleanup(metadata.stop)
        self.saved = dict(repo=self.c['repo'], generated_at=1000, github=self.current,
                          collection={'finished_at': 1000, 'period_seconds': 60})
        env = patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': ''})
        env.start()
        self.addCleanup(env.stop)

    def watch(self, timeout=0):
        return watcher.watch(self.c, 7, timeout=timeout, interval=60)

    def test_fresh_snapshot_needs_only_repository_lookup_and_reports_budget_metadata(self):
        self.saved['github_budget'] = {'blocked': True, 'reset': 2000}
        state.write(self.c, 'snapshot', self.saved)
        self.c['_github_debug'] = True
        stderr = io.StringIO()
        with patch.object(watcher.time, 'time', return_value=1075), patch.object(
                watcher.github, 'collect', side_effect=AssertionError('network')), patch('sys.stderr', stderr):
            self.assertEqual(self.watch()['event'], 'timeout')
        debug = json.loads(stderr.getvalue())
        self.assertEqual(debug['github_poll']['requests'], 0)
        self.assertEqual(debug['snapshot'], 'fresh')
        self.assertTrue(debug['snapshot_budget']['blocked'])
        self.metadata.assert_called_once_with(self.c, 'api', 'https://api.github.com/repos/owner/repo')

    def test_external_stock_watch_ignores_same_number_project_snapshot(self):
        state.write(self.c, 'snapshot', dict(self.saved, github=history(pull(state='closed'))))
        self.metadata.return_value = {'id': 5678, 'full_name': 'another/Consumer',
                                      'url': 'https://api.github.com/repos/another/Consumer'}
        target = {**self.c, 'repo': 'another/consumer', '_external_github_read': True,
                  '_github_project_repo': 'owner/repo'}
        with patch.dict(os.environ, GH_HOST='github.com'), \
                patch.object(watcher.snapshot, 'shared', side_effect=AssertionError('project snapshot')), \
                patch.object(watcher.github, 'collect', return_value=history(pull(state='merged'))) as collect:
            result = watcher.watch(self.c, 7, repo='Another/Consumer', timeout=0, terminal='builder')
        self.assertEqual(result['event'], 'merged')
        self.metadata.assert_called_once_with(target, 'api', 'https://api.github.com/repos/another/consumer')
        collect.assert_called_once_with(target, 7, expected_repo_id=5678, include_carrier=False)

    def test_external_watch_refuses_renamed_metadata_before_collecting(self):
        self.metadata.return_value = {'id': 1234, 'full_name': 'owner/renamed',
                                      'url': 'https://api.github.com/repos/owner/renamed'}
        with patch.dict(os.environ, GH_HOST='github.com'), \
                patch.object(watcher.github, 'collect') as collect:
            with self.assertRaisesRegex(CommandError, 'repository name changed'):
                watcher.watch(self.c, 7, repo='owner/old-repo')
        collect.assert_not_called()

    def test_external_watch_pins_gh_host_and_refuses_wrong_pr_base_id(self):
        self.c['root'] = self.c['_state']

        def execute(argv, cwd, *, env):
            self.assertEqual(env['GH_HOST'], 'github.com')
            body = ({'id': 5678, 'full_name': 'another/consumer',
                     'url': 'https://api.github.com/repos/another/consumer'}
                    if argv[5].endswith('/consumer') else {'base': {'repo': {'id': 1234}}})
            return subprocess.CompletedProcess(argv, 0, 'HTTP/2 200\n\n' + json.dumps(body), '')

        with patch.dict(os.environ, GH_HOST='api.github.com'), \
                patch.object(watcher, 'gh', gh), patch('fleet.commands._execute', side_effect=execute):
            with self.assertRaisesRegex(CommandError, 'PR repository ID changed'):
                watcher.watch(self.c, 7, repo='another/consumer', timeout=0)

    def test_reused_slug_and_legacy_snapshot_recollect_instead_of_reporting_merged(self):
        old = history(pull(state='merged'))
        with patch('fleet.github_auth.resolve', return_value=(None, {'kind': 'app_installation'})), \
                patch.object(watcher.time, 'time', return_value=1000):
            for saved in (dict(old, repo_id=4321), dict(old, repo_id=None), old):
                with self.subTest(saved_id=saved.get('repo_id', 'missing')), \
                        patch.object(watcher.github, 'collect',
                                     return_value=history(pull(draft=True))) as collect:
                    state.write(self.c, 'snapshot', dict(self.saved, github=saved))
                    result = self.watch()
                    collect.assert_called_once_with(self.c, 7, expected_repo_id=1234, include_carrier=False)
                    self.assertNotIn('event', result)
                    self.assertIn('draft', result['events'][0]['subject'])

    def test_churn_is_advisory_and_does_not_replace_a_terminal_event(self):
        churn = {'commits': 150, 'review_rounds': 80, 'max_finding': 201, 'diff_lines': 10000,
                 'divergence': {'rounds': 80}}
        self.current['prs'][0]['churn'] = churn
        state.write(self.c, 'snapshot', self.saved)
        with patch.object(watcher.time, 'time', return_value=1000), patch.object(
                watcher.github, 'collect', side_effect=AssertionError('network')):
            result = self.watch()
        self.assertEqual(result['event'], 'timeout')
        self.assertEqual(result['churn'], churn)
        changed = history(pull(churn=churn, merge_state='DIRTY'))
        with patch.object(watcher, '_shared_snapshot', return_value=(changed, 'fresh', None)):
            result = self.watch()
        self.assertEqual(result['churn'], churn)
        self.assertIn('DIRTY', result['events'][0]['body'])
        for state_name in ('merged', 'closed'):
            with self.subTest(state=state_name):
                result = self.follow([self.current, history(pull(state=state_name))])
                self.assertEqual(result['event'], state_name)
                self.assertNotIn('churn', result)

    def test_fallback_reasons_collect_requested_pr(self):
        auth = patch('fleet.github_auth.resolve', return_value=(None, {'kind': 'app_installation'}))
        auth.start()
        self.addCleanup(auth.stop)
        variants = [('missing', None), ('stale', {**self.saved,
                    'collection': {'finished_at': 924, 'period_seconds': 60}, 'generated_at': 924}),
                    ('repo_mismatch', {**self.saved, 'repo': 'other/repo'}),
                    ('unavailable', {**self.saved, 'github': None}),
                    ('pr_absent', {**self.saved, 'github': dict(history(pull(number=8)), repo_id=1234)})]
        for reason, saved in variants:
            with self.subTest(reason=reason):
                state.write(self.c, 'snapshot', saved)
                self.c['_github_debug'] = True
                stderr = io.StringIO()
                with patch.object(watcher.time, 'time', return_value=1000), patch.object(
                        watcher.github, 'collect', return_value=self.current) as collect, patch('sys.stderr', stderr):
                    self.watch()
                collect.assert_called_once_with(self.c, 7, expected_repo_id=1234, include_carrier=False)
                self.assertEqual(json.loads(stderr.getvalue())['snapshot'], reason)

    def test_direct_collection_uses_remaining_deadline_across_rest_and_graphql(self):
        self.c.update(root=self.c['_state'], github={'read_auth': {'configured': True}})
        state.write(self.c, 'snapshot', dict(self.saved,
                    github=dict(history(pull(state='merged')), repo_id=None)))
        pr = {'number': 7, 'title': 'Feature', 'html_url': 'https://example/pr/7',
              'head': {'sha': 'sha', 'ref': 'feature'}, 'state': 'open',
              'base': {'repo': {'id': 1234}},
              'mergeable_state': 'clean', 'created_at': '2026-11-06T00:00:00Z',
              'updated_at': '2026-11-06T00:00:00Z', 'closed_at': None, 'draft': True}
        next_page = 'https://api.github.com/repos/owner/repo/commits/sha/check-runs?page=2'
        cases = ((next_page, 0.125), (next_page, 1.734375), ('graphql', 0.125),
                 ('renewal', 0.125), (None, 0.125))
        for slow, page_time in cases:
            with self.subTest(slow=slow, page_time=page_time):
                clock = [1000]
                calls = []
                first_bootstrap = True

                def resolve(c, *, deadline=None):
                    nonlocal first_bootstrap
                    if first_bootstrap:
                        first_bootstrap = False
                        return None, {'kind': 'stock'}
                    if clock[0] >= 1000.375 and slow == 'renewal':
                        clock[0] = 1003
                    token = 'renewed' if clock[0] >= 1000.375 else 'original'
                    return {'GH_TOKEN': token}, {'kind': 'app_installation', 'installation_id': 42}

                def run(argv, *, timeout, env, **kwargs):
                    endpoint = argv[5] if argv[2] == '-i' else argv[2]
                    calls.append((endpoint, timeout))
                    # The token used by the first check page expires before the second.
                    if clock[0] >= 1000.375 and env['GH_TOKEN'] != 'renewed':
                        return subprocess.CompletedProcess(argv, 1, 'HTTP/2 401\n\n{}', 'gh: Bad credentials')
                    if endpoint == slow:
                        self.assertEqual(timeout, 1002 - clock[0])
                        clock[0] += timeout
                        raise subprocess.TimeoutExpired(argv, timeout)
                    clock[0] += page_time if 'check-runs?' in endpoint and endpoint != next_page else 0.125
                    headers = ''
                    if endpoint == 'https://api.github.com/repos/owner/repo':
                        data = {'id': 1234}
                    elif endpoint.endswith('/pulls/7'):
                        data = pr
                    elif 'check-runs?' in endpoint:
                        data = {'check_runs': []}
                        if endpoint != next_page:
                            headers = f'\nLink: <{next_page}>; rel="next"'
                    elif endpoint == 'graphql':
                        data = {'data': {'repository': {'pullRequest': {
                            'headRefOid': 'sha', 'mergeQueueEntry': None}}}}
                        return subprocess.CompletedProcess(argv, 0, json.dumps(data), '')
                    elif 'actions/runs?' in endpoint:
                        data = {'workflow_runs': []}
                    else:
                        data = []
                    return subprocess.CompletedProcess(
                        argv, 0, f'HTTP/2 200{headers}\n\n{json.dumps(data)}', '')

                with patch('fleet.github_auth.resolve', side_effect=resolve), \
                        patch.object(watcher, 'gh', gh), \
                        patch('fleet.commands.subprocess.run', side_effect=run), \
                        patch.object(watcher.time, 'monotonic', side_effect=lambda: clock[0]), \
                        patch.object(watcher.time, 'time', side_effect=lambda: clock[0]):
                    result = self.watch(timeout=2)
                self.assertEqual(calls[:2], [('https://api.github.com/repos/owner/repo', 2),
                                            ('repos/owner/repo/pulls/7', 1.875)])
                if slow == 'renewal':
                    self.assertEqual(len(calls), 3)
                    self.assertEqual(result, {'pr': 7, 'event': 'timeout', 'seconds': 2})
                    continue
                self.assertEqual(calls[3], (next_page, 2 - 0.25 - page_time))
                if slow:
                    self.assertEqual(calls[-1][0], slow)
                    self.assertEqual(clock[0], 1002)
                    self.assertEqual(result, {'pr': 7, 'event': 'timeout', 'seconds': 2})
                else:
                    self.assertIn('draft', result['events'][0]['subject'])

    def test_direct_cli_omits_carrier_reads_and_preserves_required_budget_behavior(self):
        for remaining_at_reviews in (9, 10, 11, 30):
            with self.subTest(remaining_at_reviews=remaining_at_reviews), \
                    tempfile.TemporaryDirectory() as directory:
                # A different verified repo ID makes every direct collection cold.
                repo_id = 1234 + remaining_at_reviews
                c = dict(self.c, root=directory, _state=directory,
                         github={'read_auth': {'configured': True}})
                pr = {'number': 7, 'title': 'Feature', 'html_url': 'https://example/pr/7',
                      'head': {'sha': 'sha', 'ref': 'feature'}, 'state': 'open',
                      'base': {'sha': 'base', 'repo': {'id': repo_id}},
                      'mergeable_state': 'clean', 'created_at': '2026-11-06T00:00:00Z',
                      'updated_at': '2026-11-06T00:00:00Z', 'closed_at': None, 'draft': True}
                remaining = remaining_at_reviews + 8
                tail = []

                def run(argv, **kwargs):
                    nonlocal remaining
                    endpoint = argv[5] if argv[2] == '-i' else argv[2]
                    if endpoint == 'graphql':
                        data = {'data': {'repository': {'pullRequest': {
                            'headRefOid': 'sha', 'mergeQueueEntry': None}}}}
                        return subprocess.CompletedProcess(argv, 0, json.dumps(data), '')
                    remaining -= 1
                    if endpoint == 'https://api.github.com/repos/owner/repo':
                        data = {'id': repo_id}
                    elif endpoint.endswith('/pulls/7'):
                        data = pr
                    elif 'check-runs?' in endpoint:
                        data = {'check_runs': []}
                    elif '/reviews?' in endpoint:
                        remaining = remaining_at_reviews
                        data = [{'id': 1, 'state': 'APPROVED', 'commit_id': 'reviewed'}]
                    elif 'actions/runs?' in endpoint:
                        tail.append('history')
                        data = {'workflow_runs': []}
                    elif '/git/commits/' in endpoint or '/compare/' in endpoint:
                        self.fail(f'direct watch requested display-only carrier evidence: {endpoint}')
                    else:
                        data = []
                    headers = (f'X-RateLimit-Limit: 100\nX-RateLimit-Remaining: {remaining}\n'
                               'X-RateLimit-Reset: 5000')
                    return subprocess.CompletedProcess(
                        argv, 0, f'HTTP/2 200\n{headers}\n\n{json.dumps(data)}', '')

                stdout, stderr = io.StringIO(), io.StringIO()
                with patch('fleet.config.load', return_value=c), \
                        patch.object(watcher, 'gh', gh), \
                        patch('fleet.github_auth.resolve', return_value=(
                            {'GH_TOKEN': 'stub'}, {'kind': 'app_installation', 'installation_id': 42})), \
                        patch('fleet.commands.subprocess.run', side_effect=run), \
                        patch.object(watcher.time, 'time', return_value=1000), \
                        patch('sys.argv', ['fleet', 'watch-pr', '7', '--timeout', '2', '--debug']), \
                        patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                    code = cli.main()
                result = json.loads(stdout.getvalue())
                if remaining_at_reviews == 9:
                    self.assertEqual(code, 5)
                    self.assertEqual(result['event'], 'github_budget_deferred')
                    self.assertEqual(tail, [])
                else:
                    self.assertEqual(code, 0)
                    self.assertIn('draft', result['events'][0]['subject'])
                    self.assertEqual(tail, ['history'])

    def test_low_metadata_budget_does_not_delay_local_snapshot_polling(self):
        clock = [1000]

        def run(argv, **kwargs):
            headers = ('X-RateLimit-Limit: 100\nX-RateLimit-Remaining: 9\n'
                       'X-RateLimit-Reset: 5000')
            return subprocess.CompletedProcess(argv, 0,
                                               f'HTTP/2 200\n{headers}\n\n{{"id":1234}}', '')

        def publish(seconds):
            clock[0] += seconds
            if clock[0] < 1020:
                state.write(self.c, 'snapshot', dict(self.saved,
                            github=dict(history(pull(state='merged')), repo_id=1234)))

        self.c['root'] = self.c['_state']
        state.write(self.c, 'snapshot', self.saved)
        with patch.object(watcher, 'gh', gh), \
                patch('fleet.commands.subprocess.run', side_effect=run), \
                patch.object(watcher.time, 'time', side_effect=lambda: clock[0]), \
                patch.object(watcher.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(watcher.time, 'sleep', side_effect=publish):
            result = watcher.watch(self.c, 7, timeout=20, interval=5)
        self.assertEqual(result['event'], 'merged')

    def test_late_budget_deferral_returns_timeout_instead(self):
        for elapsed in (1, 3):
            with self.subTest(elapsed=elapsed):
                clock = [1000]

                def collect(*args, **kwargs):
                    clock[0] += elapsed
                    raise github_api.BudgetLow(1200)

                with patch('fleet.github_auth.resolve', return_value=(None, {'kind': 'app_installation'})), \
                        patch.object(watcher.github, 'collect', side_effect=collect), \
                        patch.object(watcher.time, 'monotonic', side_effect=lambda: clock[0]):
                    result = self.watch(timeout=2)
                if elapsed == 1:
                    self.assertEqual(result, {'pr': 7, 'event': 'github_budget_deferred', 'until': 1200})
                else:
                    self.assertEqual(result, {'pr': 7, 'event': 'timeout', 'seconds': 2})

    def test_transport_timeout_is_clean_only_after_watch_deadline(self):
        self.c['root'] = self.c['_state']
        for elapsed in (60, 62):
            with self.subTest(elapsed=elapsed):
                clock = [1000]

                def run(argv, *, timeout, **kwargs):
                    self.assertEqual(timeout, 60)
                    clock[0] += elapsed
                    raise subprocess.TimeoutExpired(argv, timeout)

                with patch('fleet.github_auth.resolve', return_value=(None, {'kind': 'app_installation'})), \
                        patch.object(watcher, 'gh', gh), \
                        patch('fleet.commands.subprocess.run', side_effect=run), \
                        patch.object(watcher.time, 'monotonic', side_effect=lambda: clock[0]):
                    if elapsed == 60:
                        with self.assertRaises(CommandError):
                            self.watch(timeout=61)
                    else:
                        self.assertEqual(self.watch(timeout=61), {'pr': 7, 'event': 'timeout', 'seconds': 61})

    def test_late_collection_does_not_consume_initial_event(self):
        clock = [1000]
        self.current['prs'][0]['draft'] = True

        def finish_late(*args, **kwargs):
            clock[0] += 3
            return self.current

        with patch('fleet.github_auth.resolve', return_value=(None, {'kind': 'app_installation'})), \
                patch.object(watcher.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(watcher.github, 'collect', side_effect=finish_late):
            self.assertEqual(watcher.watch(self.c, 7, timeout=2, terminal='same-caller'),
                             {'pr': 7, 'event': 'timeout', 'seconds': 2})
        with patch('fleet.github_auth.resolve', return_value=(None, {'kind': 'app_installation'})), \
                patch.object(watcher.github, 'collect', return_value=self.current):
            result = watcher.watch(self.c, 7, timeout=2, terminal='same-caller')
        self.assertIn('draft', result['events'][0]['subject'])

    def test_timely_direct_result_is_delivered_and_recorded_when_local_write_runs_late(self):
        clock = [1000]
        self.current['prs'][0]['draft'] = True
        write = state.write

        def write_slow_baseline(c, name, value):
            if name == 'watch-pr-checks':
                clock[0] = 1003
            write(c, name, value)

        with patch('fleet.github_auth.resolve', return_value=(None, {'kind': 'app_installation'})), \
                patch.object(watcher.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(watcher.github, 'collect', return_value=self.current):
            with patch.object(state, 'write', side_effect=write_slow_baseline):
                result = watcher.watch(self.c, 7, timeout=2, terminal='same-caller')
            self.assertIn('draft', result['events'][0]['subject'])
            # The next watch does not redeliver the event after the slow write.
            result = watcher.watch(self.c, 7, timeout=0, terminal='same-caller')
            self.assertEqual(result, {'pr': 7, 'event': 'timeout', 'seconds': 0})

    def follow(self, samples):
        clock = [1000]
        samples = iter(samples)
        def publish():
            self.saved.update(github=dict(next(samples), repo_id=1234), generated_at=clock[0],
                              collection={'finished_at': clock[0], 'period_seconds': 60})
            state.write(self.c, 'snapshot', self.saved)
        def sleep(seconds):
            clock[0] += seconds
            publish()
        publish()
        with patch.object(watcher.time, 'time', side_effect=lambda: clock[0]), \
                patch.object(watcher.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(watcher.time, 'sleep', side_effect=sleep), \
                patch.object(watcher.github, 'collect', side_effect=AssertionError('network')):
            return self.watch(timeout=600)

    def queued(self, *, position=2, runs=(), state='open', queued=True):
        current = history(pull(state=state, auto_merge=None,
                               merge_queue_entry={'id': 'q'} if queued else None,
                               merge_queue_unknown=False), runs=runs)
        current['merge_queue'] = ([{
            'position': position, 'state': 'QUEUED', 'headCommit': None,
            'pullRequest': {'number': 7}, 'runs': []}] if queued else [])
        return current

    def test_missing_group_evidence_keeps_following_until_merged(self):
        failed = {'id': 1, 'head_sha': 'old', 'prs': [7],
                  'member_heads': {'7': 'sha'}, 'membership_complete': True,
                  'conclusion': 'failure', 'url': 'https://example/run/1'}
        unknown = {'id': 2, 'head_sha': 'new', 'prs': [],
                   'membership_complete': False, 'conclusion': None}
        missing = self.queued()
        missing.pop('merge_group_runs')
        result = self.follow([self.queued(runs=[failed, unknown]),
                              missing, self.queued(state='merged', queued=False)])
        self.assertEqual(result['event'], 'merged')
        self.assertFalse(any('group:' in e['key'] for e in result['events']))

    def test_queue_position_progress_then_merged(self):
        first = self.queued()
        progress = self.queued(position=1)
        result = self.follow([first, progress])
        self.assertEqual([e['subject'] for e in result['events']],
                         ['PR #7 merge_queue progress'])
        result = self.follow([progress, self.queued(state='merged', queued=False)])
        self.assertEqual(result['event'], 'merged')

    def test_queue_group_checks_progress(self):
        first = self.queued()
        first['merge_queue'][0]['runs'] = [{'id': 4, 'status': 'queued', 'conclusion': None}]
        progress = copy.deepcopy(first)
        progress['merge_queue'][0]['runs'][0]['status'] = 'in_progress'
        result = self.follow([first, progress])
        self.assertEqual([e['subject'] for e in result['events']],
                         ['PR #7 merge_queue progress'])

    def test_queue_failure_and_ejection_are_both_reported(self):
        failed = {'id': 3, 'head_sha': 'new', 'prs': [7],
                  'member_heads': {'7': 'sha'}, 'membership_complete': True,
                  'conclusion': 'failure', 'url': 'https://example/run/3'}
        result = self.follow([self.queued(), self.queued(runs=[failed], queued=False)])
        self.assertEqual({e['subject'] for e in result['events']},
                         {'PR #7 merge_queue exited', 'Merge group 3 failure'})

    def test_terminal_result_bypasses_seen_receipts_every_time(self):
        for terminal in ('merged', 'closed'):
            self.saved['github'] = dict(history(pull(state=terminal)), repo_id=1234)
            state.write(self.c, 'snapshot', self.saved)
            with patch.object(watcher.time, 'time', return_value=1000), patch.object(
                    watcher.github, 'collect', side_effect=AssertionError('network')), patch.object(
                    watcher.time, 'sleep', side_effect=AssertionError('sleep')):
                for _ in range(2):
                    result = watcher.watch(self.c, 7, terminal='same-caller')
                    self.assertEqual(result['event'], terminal)
                    self.assertEqual(result['pr'], 7)

    def test_unchanged_armed_backoff_caps_and_resets_on_non_waking_change(self):
        auth = patch('fleet.github_auth.resolve', return_value=(None, {'kind': 'app_installation'}))
        auth.start()
        self.addCleanup(auth.stop)
        clock = [0]
        sleeps = []
        samples = []
        for i in range(7):
            current = copy.deepcopy(self.current)
            current['since'] = f'rolling-window-{i}'
            current['prs'].append(pull(number=8, head=f'unrelated-head-{i}'))
            if i >= 5:
                current['prs'][0]['updated_at'] = 'later'
            samples.append(current)
        def sleep(seconds):
            sleeps.append(seconds)
            clock[0] += seconds
        with patch.object(watcher.github, 'collect', side_effect=samples), patch.object(
                watcher.time, 'monotonic', side_effect=lambda: clock[0]), patch.object(
                watcher.time, 'sleep', side_effect=sleep):
            result = self.watch(timeout=1200)
        self.assertEqual(result['event'], 'timeout')
        self.assertEqual(sleeps, [60, 120, 240, 300, 300, 60, 120])
        self.metadata.assert_called_once()

    def test_collection_duration_and_cadence_extend_freshness(self):
        self.saved.update(generated_at=800, collection={
            'finished_at': 865, 'period_seconds': 130, 'expected_next_at': 995})
        state.write(self.c, 'snapshot', self.saved)
        with patch.object(snapshot.time, 'time', return_value=1000):
            saved, info = snapshot.shared(self.c)
            self.assertEqual(saved['github'], self.current)
            self.assertEqual(info['source'], 'fresh')
            self.assertEqual(info['expected_next_at'], 995)
        with patch.object(snapshot.time, 'time', return_value=1011):
            self.assertEqual(snapshot.shared(self.c)[1]['source'], 'stale')

    def test_stale_stock_waits_for_publication_without_direct_pr_reads(self):
        clock = [1000]
        self.saved.update(generated_at=800, collection={'finished_at': 800, 'period_seconds': 130})
        state.write(self.c, 'snapshot', self.saved)
        def publish(seconds):
            clock[0] += seconds
            state.write(self.c, 'snapshot', {**self.saved, 'generated_at': clock[0],
                        'collection': {'finished_at': clock[0], 'period_seconds': 130},
                        'github': dict(history(pull(state='merged')), repo_id=1234)})
        with patch.object(watcher.time, 'time', side_effect=lambda: clock[0]), patch.object(
                watcher.time, 'monotonic', side_effect=lambda: clock[0]), patch.object(
                watcher.time, 'sleep', side_effect=publish), patch.object(
                watcher.github, 'collect', side_effect=AssertionError('stock network')):
            self.assertEqual(self.watch(timeout=60)['event'], 'merged')

    def test_legacy_or_mismatched_stock_snapshot_never_supplies_pr_evidence(self):
        old = history(pull(state='merged'))
        for data, reason in ((old, 'repo_id_missing'),
                             (dict(old, repo_id=None), 'repo_id_missing'),
                             (dict(old, repo_id=4321), 'repo_id_mismatch')):
            with self.subTest(repo_id=data.get('repo_id', 'missing')):
                state.write(self.c, 'snapshot', dict(self.saved, github=data))
                with patch.object(watcher.time, 'time', return_value=1000), \
                        patch.object(watcher.github, 'collect', side_effect=AssertionError('stock PR read')):
                    result = self.watch()
                expected = {'pr': 7, 'event': 'snapshot_unavailable', 'reason': reason}
                if reason == 'repo_id_missing':
                    expected['hint'] = (
                        'supervisor snapshot predates repo-ID binding; restart the project supervisor')
                self.assertEqual(result, expected)

    def test_invalid_app_cannot_verify_even_a_fresh_snapshot_using_stock(self):
        self.saved['github'] = dict(history(pull(state='merged')), repo_id=1234)
        state.write(self.c, 'snapshot', self.saved)
        self.c['github'] = {'read_auth': {'configured': True}}
        with patch('fleet.github_auth.resolve', return_value=(None, {'kind': 'stock', 'fallback': 'invalid'})), \
                patch.object(watcher.time, 'time', return_value=1000), \
                patch.object(watcher, 'gh', gh), \
                patch('fleet.commands.subprocess.run', side_effect=AssertionError('stock network')):
            self.assertEqual(self.watch(timeout=180), {
                'pr': 7, 'event': 'snapshot_unavailable', 'reason': 'repo_identity_unavailable'})

    def test_status_reuses_github_but_keeps_local_health_current(self):
        self.c.update(builder={'resolved_model': 'default/model'},
                      disk={'path': self.c['_state'], 'min_free_gb': 0})
        self.current['repo_move_error'] = 'Repository moved; update configuration'
        state.write(self.c, 'snapshot', self.saved)
        with patch.object(snapshot.time, 'time', return_value=1000), \
                patch.object(snapshot, '_github', side_effect=AssertionError('network')), \
                patch.object(snapshot.health, 'collect', return_value={'builders': []}), \
                patch.object(snapshot.health, 'coordinator', return_value={'state': 'current'}), \
                patch.object(snapshot.health, 'add_pr_stalls'), \
                patch.object(snapshot.quota, 'collect', return_value={'known': True}):
            result = snapshot.collect(self.c, shared_github=True)
        self.assertEqual(result['github'], self.current)
        self.assertEqual(result['github_requests']['requests'], 0)
        self.assertEqual(result['coordinator']['state'], 'current')
        self.assertEqual(result['errors'], [self.current['repo_move_error']])

    def test_legacy_live_capture_uses_publication_not_collection_start(self):
        # TASK-145 real supervisor sample: collection took 61.023115s.
        self.saved.pop('collection')
        self.saved['generated_at'] = 1794706485.6789837
        state.write(self.c, 'snapshot', self.saved)
        published = 1794706546.7020988
        os.utime(state.directory(self.c) / 'snapshot.json', (published, published))
        with patch.object(snapshot.time, 'time', return_value=published + 120):
            self.assertEqual(snapshot.shared(self.c)[1]['source'], 'fresh')
        with patch.object(snapshot.time, 'time', return_value=published + 137):
            self.assertEqual(snapshot.shared(self.c)[1]['source'], 'stale')

    def test_missing_snapshot_wait_is_bounded_without_network(self):
        clock = [0]
        def sleep(seconds):
            clock[0] += seconds
        with patch.object(watcher.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(watcher.time, 'sleep', side_effect=sleep), \
                patch.object(watcher.github, 'collect', side_effect=AssertionError('network')):
            result = self.watch(timeout=300)
        self.assertEqual(result['event'], 'snapshot_unavailable')
        self.assertLessEqual(clock[0], 210)

    def test_fresh_but_unusable_publications_do_not_extend_wait(self):
        clock = [1000]
        def publish(seconds=0):
            clock[0] += seconds
            state.write(self.c, 'snapshot', {**self.saved, 'generated_at': clock[0],
                        'collection': {'finished_at': clock[0], 'period_seconds': 60},
                        'github': None})
        publish()
        with patch.object(watcher.time, 'time', side_effect=lambda: clock[0]), \
                patch.object(watcher.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(watcher.time, 'sleep', side_effect=publish), \
                patch.object(watcher.github, 'collect', side_effect=AssertionError('network')):
            result = self.watch(timeout=600)
        self.assertEqual(result, {'pr': 7, 'event': 'snapshot_unavailable', 'reason': 'unavailable'})
        self.assertLessEqual(clock[0], 1210)

    def test_app_identity_loss_waits_for_shared_evidence_without_stock_reads(self):
        self.c.update(root=self.c['_state'], github={'read_auth': {'configured': True}})
        self.saved.update(generated_at=900, collection={'finished_at': 900, 'period_seconds': 60})
        state.write(self.c, 'snapshot', self.saved)
        clock = [1000]
        resolutions = [0]
        def resolve(c, *, deadline=None):
            resolutions[0] += 1
            if resolutions[0] <= 2:
                return {'GH_TOKEN': 'fixture-app-token'}, {'kind': 'app_installation'}
            return None, {'kind': 'stock', 'fallback': 'invalid'}
        def publish(seconds):
            clock[0] += seconds
            state.write(self.c, 'snapshot', {**self.saved, 'generated_at': clock[0],
                        'collection': {'finished_at': clock[0], 'period_seconds': 60},
                        'github': dict(history(pull(state='merged')), repo_id=1234)})
        with patch('fleet.github_auth.resolve', side_effect=resolve), \
                patch('fleet.commands._execute', side_effect=AssertionError('stock network')), \
                patch.object(watcher.time, 'time', side_effect=lambda: clock[0]), \
                patch.object(watcher.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(watcher.time, 'sleep', side_effect=publish):
            result = self.watch(timeout=60)
        self.assertEqual(result['event'], 'merged')
        self.assertEqual(clock[0], 1015)

