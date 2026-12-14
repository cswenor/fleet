import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

from fleet import config, critical_path, health, state, supervisor
from fleet.commands import CommandError


def snapshot():
    return {'errors': [], 'github': {'prs': [
        {'number': 1, 'url': 'https://example/pr/1', 'branch': 'feature', 'head': 'sha',
         'state': 'open', 'checks': [], 'comments': [], 'reviews': []}],
        'merge_group_runs': [], 'repo_id': 123},
        'inventory': {'errors': [], 'stray_worktrees': [],
                      'worktrees': [{'id': 'w', 'branch': 'feature'}],
                      'builders': [{'terminal': 'builder', 'worktree': 'w', 'path': '/slot',
                                    'task': 'TASK-37', 'title': 'Builder', 'model': 'provider/model',
                                    'connected': True, 'flags': []}]},
        'quota': {'known': True, 'may_start': True}, 'disk': {'low': False}}


class UrgentRelayTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.c = {'_state': directory.name, 'coordinator': {'run': 'r', 'terminal': 'main'},
                  'repo': 'owner/project', 'hooks': {}, 'status': {'url': '', 'token_env': ''}}
        self.s = snapshot()
        self.now = 0
        self.calls = []
        collect = patch.object(supervisor.snapshot, 'collect', side_effect=lambda c: {
            **copy.deepcopy(self.s), 'repo': c['repo'], 'generated_at': self.now})
        collect.start()
        self.addCleanup(collect.stop)
        metadata = patch.object(critical_path, 'gh', side_effect=lambda *args: {
            'id': self.s['github']['repo_id'], 'url': 'https://api.github.com/repos/owner/project'})
        metadata.start()
        self.addCleanup(metadata.stop)
        enqueue = patch.object(supervisor, 'enqueue', side_effect=self.enqueue)
        enqueue.start()
        self.addCleanup(enqueue.stop)

    def enqueue(self, c, event, recipient):
        self.calls.append((copy.deepcopy(event), recipient))
        return {'message': {'id': f'msg_{len(self.calls)}'}}

    def cycle(self, now):
        self.now = now
        with patch.object(supervisor.time, 'time', return_value=now):
            return supervisor.cycle(self.c)

    def manage_critical(self, action, pr):
        with patch.object(supervisor.time, 'time', return_value=self.now):
            return critical_path.manage(self.c, action, pr)

    def urgent_calls(self):
        return [(event, recipient) for event, recipient in self.calls if event.get('type') == 'question']

    def test_churn_alerts_main_once_despite_updates_pause_and_unknown_reads(self):
        pr = self.s['github']['prs'][0]
        self.s['inventory']['builders'][0]['branch'] = 'feature'
        self.c['github'] = {'relay_status_events': False}
        pr['churn'] = {'commits': 9, 'review_rounds': 5, 'max_finding': 14, 'diff_lines': 90000}
        self.cycle(0)
        self.assertEqual(self.calls, [])
        pr['churn']['commits'] = 10
        self.cycle(1)
        event, recipient = self.urgent_calls()[0]
        self.assertEqual(recipient, 'run:r')
        self.assertEqual(event['subject'], '[urgent] PR #1 churn advisory')
        self.assertNotIn('task=TASK-37', event['body'])  # Branch name alone is not ownership.
        for detail in ('PR #1:', 'pr/1', 'branch=feature', 'commits=10', 'review_rounds=5',
                       'max_finding=F14', 'diff_lines=90000', 'commits>=10',
                       'narrowing, redesigning, or closing-and-rewriting'):
            self.assertIn(detail, event['body'])
        pr['churn'].update(commits=20, review_rounds=6, divergence={'rounds': 6})
        self.cycle(2)
        pr['labels'] = ['PARKED']
        self.cycle(3)
        pr['labels'] = []
        github = self.s.pop('github')
        self.cycle(4)
        # A successful but incomplete paginated observation is not closure.
        github['prs'] = []
        self.s['github'] = github
        self.cycle(5)
        github['prs'] = [pr]
        self.cycle(8 * 86400)
        self.assertEqual(len(self.calls), 1)
        self.c['coordinator']['run'] = 'replacement'
        self.cycle(8 * 86400 + 1)
        self.assertEqual(len(self.calls), 1)

    def test_replacement_repo_does_not_inherit_churn_receipts(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                self.calls.clear()
                self.s = snapshot()
                state.write(self.c, 'supervisor', {'github': {}, 'pending': [], 'sent': {},
                                                   'active_alerts': {}})
                self.s['github']['prs'][0]['churn'] = {
                    'commits': 10, 'review_rounds': 0, 'max_finding': 0, 'diff_lines': 1}
                self.cycle(0)
                if legacy:
                    ledger = state.read(self.c, 'supervisor')
                    for receipt in ledger['sent'].values():
                        receipt.pop('repo_id', None)
                    state.write(self.c, 'supervisor', ledger)
                else:
                    self.s['github']['repo_id'] = 456
                self.cycle(1)
                self.cycle(2)
                self.assertEqual([e['subject'] for e, _ in self.urgent_calls()],
                                 ['[urgent] PR #1 churn advisory'] * 2)

    def test_disarm_requires_an_armed_baseline_from_the_same_repo(self):
        self.c.update(github={'relay_status_events': True},
                      publication={'mode': 'auto_merge', 'hold_label': 'hold'})
        for change in ('same', 'replacement', 'legacy'):
            with self.subTest(change=change):
                self.calls.clear()
                self.s = snapshot()
                state.write(self.c, 'supervisor', {'github': {}, 'pending': [], 'sent': {},
                                                   'active_alerts': {}})
                pr = self.s['github']['prs'][0]
                armed = {'enabled_by': {'login': 'owner'}}
                pr.update(auto_merge=armed, merge_queue_entry=None)
                self.cycle(0)
                if change == 'replacement':
                    self.s['github']['repo_id'] = 456
                elif change == 'legacy':
                    ledger = state.read(self.c, 'supervisor')
                    ledger['github'].pop('repo_id')
                    state.write(self.c, 'supervisor', ledger)
                pr['auto_merge'] = None
                self.cycle(1)
                expected = ['PR #1 auto_merge disarmed'] if change == 'same' else []
                self.assertEqual([e['subject'] for e, _ in self.calls], expected)

                pr['auto_merge'] = armed
                self.cycle(2)
                pr['auto_merge'] = None
                self.cycle(3)
                self.assertEqual([e['subject'] for e, _ in self.calls],
                                 expected + ['PR #1 auto_merge armed', 'PR #1 auto_merge disarmed'])

    def test_replacement_repo_can_report_the_same_disarm(self):
        self.c.update(github={'relay_status_events': True},
                      publication={'mode': 'auto_merge', 'hold_label': 'hold'})
        pr = self.s['github']['prs'][0]
        armed = {'enabled_by': {'login': 'owner'}}
        for now, repo_id in enumerate((123, 456)):
            self.s['github']['repo_id'] = repo_id
            pr.update(auto_merge=armed, merge_queue_entry=None)
            self.cycle(now * 2)
            pr['auto_merge'] = None
            self.cycle(now * 2 + 1)
        self.assertEqual([e['subject'] for e, _ in self.calls], ['PR #1 auto_merge disarmed'] * 2)

    def test_reopened_armed_pr_can_disarm_again_after_aging_out(self):
        self.c['github'] = {'relay_status_events': True}
        prs = self.s['github']['prs']
        pr = prs[0]
        armed = {'enabled_by': {'login': 'owner'}}
        pr.update(auto_merge=armed, merge_queue_entry=None)
        self.cycle(0)
        pr['auto_merge'] = None
        self.cycle(1)
        pr['state'] = 'closed'
        self.cycle(2)
        prs.clear()
        self.cycle(86403)
        pr.update(state='open', auto_merge=armed)
        prs.append(pr)
        self.cycle(86404)
        pr['auto_merge'] = None
        self.cycle(86405)
        self.assertEqual(self.auto_merge_subjects(), ['PR #1 auto_merge disarmed'] * 2)

    def test_armed_observation_resets_disarm_even_without_an_armed_relay(self):
        self.c['github'] = {'relay_status_events': True}
        pr = self.s['github']['prs'][0]
        armed = {'enabled_by': {'login': 'owner'}}
        pr.update(auto_merge=armed, merge_queue_entry=None)
        self.cycle(0)
        pr['auto_merge'] = None
        self.cycle(1)
        pr['auto_merge_unknown'] = True
        self.cycle(2)
        pr.update(auto_merge=armed, auto_merge_unknown=False)
        self.cycle(3)
        pr['auto_merge'] = None
        self.cycle(4)
        self.assertEqual(self.auto_merge_subjects(), ['PR #1 auto_merge disarmed'] * 2)

    def test_replayed_disarm_dedupes_without_a_new_armed_observation(self):
        self.c['github'] = {'relay_status_events': True}
        pr = self.s['github']['prs'][0]
        pr.update(auto_merge={'enabled_by': {'login': 'owner'}}, merge_queue_entry=None)
        self.cycle(0)
        armed_baseline = state.read(self.c, 'supervisor')['github']
        pr['auto_merge'] = None
        self.cycle(1)
        # Re-evaluate the disarm with the earlier baseline but its receipt intact.
        ledger = state.read(self.c, 'supervisor')
        ledger['github'] = armed_baseline
        state.write(self.c, 'supervisor', ledger)
        self.cycle(2)
        self.assertEqual(self.auto_merge_subjects(), ['PR #1 auto_merge disarmed'])

    def auto_merge_subjects(self):
        return [event['subject'] for event, _ in self.calls if ' auto_merge ' in event['subject']]

    def test_churn_threshold_overrides_and_marker_only_alert(self):
        pr = self.s['github']['prs'][0]
        settings = {'commits': None, 'review_rounds': 0, 'max_finding': 0, 'diff_lines': 32}
        self.c['github'] = {'pr_churn': settings}
        pr['churn'] = {'commits': 100, 'review_rounds': 60, 'max_finding': 40, 'diff_lines': 31}
        self.cycle(0)
        self.assertEqual(self.calls, [])
        pr['churn']['diff_lines'] = 32
        self.cycle(1)
        self.assertIn('signals=diff_lines>=32', self.urgent_calls()[0][0]['body'])
        marker_pr = {**pr, 'number': 2, 'churn': {**pr['churn'], 'diff_lines': 31,
                                                'divergence': {'rounds': 4, 'files': ['fleet.py']}}}
        self.s['github']['prs'].append(marker_pr)
        settings['enabled'] = False
        self.cycle(2)
        self.assertEqual(len(self.calls), 1)
        settings['enabled'] = True
        self.cycle(3)
        self.assertEqual(len(self.calls), 2)
        self.assertIn('signals=divergence marker', self.urgent_calls()[1][0]['body'])
        self.assertIn('"files": ["fleet.py"]', self.urgent_calls()[1][0]['body'])

    def test_pending_churn_waits_for_evidence_and_drops_ineligible_prs(self):
        for updates in ({'state': 'closed'}, {'state': 'merged'}, {'draft': True},
                        {'labels': ['PARKED']}):
            with self.subTest(updates=updates):
                pr = self.s['github']['prs'][0]
                pr.update(state='open', draft=False, labels=[],
                          churn={'commits': 10, 'review_rounds': 0, 'max_finding': 0, 'diff_lines': 1})
                with patch.object(supervisor, 'enqueue', side_effect=CommandError('offline')):
                    self.cycle(1)
                self.assertEqual(len(state.read(self.c, 'supervisor')['pending']), 1)
                github = self.s.pop('github')
                self.cycle(2)
                self.assertEqual(self.calls, [])
                pr.update(updates)
                self.s['github'] = github
                self.cycle(3)
                self.assertEqual(self.calls, [])
                self.assertEqual(state.read(self.c, 'supervisor')['pending'], [])

    def test_churn_retry_requires_a_current_signal(self):
        pr = self.s['github']['prs'][0]
        pr['churn'] = {'commits': 10, 'review_rounds': 0, 'max_finding': 0, 'diff_lines': 1}
        self.c['github'] = {'pr_churn': {'commits': 10}}
        with patch.object(supervisor, 'enqueue', side_effect=CommandError('offline')):
            self.cycle(0)
        self.c['github']['pr_churn']['commits'] = 0
        self.cycle(1)
        self.assertEqual(self.calls, [])
        pr['churn']['divergence'] = {'rounds': 4}
        self.cycle(2)
        self.assertIn('signals=divergence marker', self.urgent_calls()[0][0]['body'])

    def test_failed_hook_does_not_starve_later_notices_and_retries_with_capped_backoff(self):
        self.s['github']['prs'].clear()
        notices = [{'key': key, 'subject': key, 'body': key, 'branch': None}
                   for key in ('main:first', 'main:second')]
        state.write(self.c, 'supervisor', {'github': {}, 'pending': notices,
                                          'sent': {}, 'active_alerts': {}})
        self.c.update(root='.', hooks={'event': ['optional-hook']})
        error = CommandError('hook failed')
        with patch.object(supervisor, 'run', side_effect=[error, '', *([error] * 5), '']) as hook:
            _, first = self.cycle(100)
            self.assertEqual([(e['key'], r) for e, r in self.calls],
                             [('main:first', 'run:r'), ('main:second', 'run:r')])
            self.assertEqual(first['pending'], 0)
            self.assertEqual(first['event_hook_failures'],
                             {'msg_1': {'attempts': 1, 'code': 'command_failed', 'retry_at': 160}})
            _, waiting = self.cycle(159)
            self.assertEqual(waiting['event_hook_failures'], first['event_hook_failures'])
            self.assertEqual(hook.call_count, 2)

            retry_at = 160
            for attempts, delay in enumerate((120, 240, 480, 900, 900), start=2):
                _, retried = self.cycle(retry_at)
                failure = retried['event_hook_failures']['msg_1']
                self.assertEqual(failure['attempts'], attempts)
                self.assertEqual(failure['retry_at'], retry_at + delay)
                retry_at += delay
            _, recovered = self.cycle(retry_at)
            self.assertNotIn('event_hook_failures', recovered)
            self.assertEqual(hook.call_count, 8)
            self.assertEqual(len(self.calls), 2)

    def test_slow_hook_yields_to_next_delivery_pass(self):
        self.s['github']['prs'].clear()
        notices = [{'key': key, 'subject': key, 'body': key, 'branch': None}
                   for key in ('main:first', 'main:second')]
        state.write(self.c, 'supervisor', {'github': {}, 'pending': notices,
                                          'sent': {}, 'active_alerts': {}})
        self.c.update(root='.', hooks={'event': ['optional-hook']})
        elapsed = 0

        def slow_hook(*args, **kwargs):
            nonlocal elapsed
            elapsed += 60
            raise CommandError('timed out')

        with patch.object(supervisor.time, 'monotonic', side_effect=lambda: elapsed), \
                patch.object(supervisor, 'run', side_effect=slow_hook) as hook:
            _, first = self.cycle(100)
            self.assertEqual(set(first['event_hook_failures']), {'msg_1'})
            self.assertEqual(len(self.calls), 2)
            _, later = self.cycle(160)
            self.assertEqual({key: job['attempts'] for key, job in later['event_hook_failures'].items()},
                             {'msg_1': 1, 'msg_2': 1})
            self.assertEqual(hook.call_count, 2)

    def test_churn_hook_survives_interruption_and_reopened_pr_has_own_job(self):
        pr = self.s['github']['prs'][0]
        pr['churn'] = {'commits': 10, 'review_rounds': 0, 'max_finding': 0, 'diff_lines': 1}
        self.c.update(root='.', hooks={'event': ['optional-hook']})
        later = {'key': 'main:later', 'subject': 'Later', 'body': 'Later', 'branch': None}

        def interrupt_after_churn(c, event, recipient):
            if not event['key'].startswith('pr_churn:'):
                raise KeyboardInterrupt
            return self.enqueue(c, event, recipient)

        with patch.object(supervisor, 'wake_main', return_value=[later]), \
                patch.object(supervisor, 'enqueue', side_effect=interrupt_after_churn), \
                self.assertRaises(KeyboardInterrupt):
            self.cycle(100)

        with patch.object(supervisor, 'run', side_effect=CommandError('hook failed')):
            pr['state'] = 'closed'
            _, closed = self.cycle(101)
            pr['state'] = 'open'
            _, reopened = self.cycle(102)
        self.assertEqual(closed['event_hook_failures']['msg_1']['retry_at'], 161)
        self.assertEqual(reopened['event_hook_failures']['msg_1']['retry_at'], 161)
        self.assertEqual(reopened['event_hook_failures']['msg_3']['retry_at'], 162)
        self.assertEqual(len(self.urgent_calls()), 2)

    def test_churn_retry_uses_live_urgency_and_publication_hold_does_not_pause_it(self):
        self.c['publication'] = {'mode': 'auto_merge', 'hold_label': 'hold'}
        pr = self.s['github']['prs'][0]
        pr['churn'] = {'commits': 10, 'review_rounds': 0, 'max_finding': 0, 'diff_lines': 1}
        with patch.object(supervisor, 'enqueue', side_effect=CommandError('offline')):
            self.cycle(0)
        pr['labels'] = ['hold']
        self.c['urgent'] = {'events': []}
        self.cycle(1)
        self.cycle(2)
        self.assertEqual([(e['subject'], e.get('type', 'status'), r) for e, r in self.calls],
                         [('PR #1 churn advisory', 'status', 'run:r')])

    def test_large_local_churn_marker_does_not_enter_central_snapshot(self):
        pr = self.s['github']['prs'][0]
        pr['churn'] = {'divergence': {'files': ['file-' + str(n) for n in range(500)]}}
        self.c['status'] = {'url': 'https://example.test', 'token_env': 'TEST_CHURN_TOKEN',
                            'push_seconds': 60}
        with patch.dict(os.environ, {'TEST_CHURN_TOKEN': 'fixture'}), patch.object(
                supervisor.urllib.request, 'build_opener') as opener:
            opener.return_value.open.return_value.__enter__.return_value.status = 200
            supervisor.push(self.c, self.s, {})
        pushed = json.loads(opener.return_value.open.call_args.args[0].data)
        self.assertEqual(pushed['github']['prs'], [{k: v for k, v in pr.items() if k != 'churn'}])
        self.assertEqual(len(pr['churn']['divergence']['files']), 500)

    def test_review_round_and_finding_thresholds_trigger_independently_at_default(self):
        for field, threshold in (('review_rounds', 6), ('max_finding', 15)):
            with self.subTest(field=field):
                pr = self.s['github']['prs'][0]
                pr['churn'] = {'commits': 0, 'review_rounds': 0, 'max_finding': 0, 'diff_lines': 0}
                pr['churn'][field] = threshold - 1
                self.assertEqual(supervisor.alerts(self.s, self.c), [])
                pr['churn'][field] += 1
                event, = supervisor.alerts(self.s, self.c)
                self.assertIn(f'signals={field}>={threshold}', event['body'])

    def test_expected_scratch_is_status_once_and_unmatched_stray_stays_urgent(self):
        self.s['inventory'].update(stray_worktrees=['/scratch/wt', '/other'],
                                   expected_worktrees=['/scratch/wt'])
        self.cycle(0)
        self.cycle(1)
        self.assertEqual([(e.get('type', 'status'), e['subject']) for e, _ in self.calls],
                         [('status', 'expected scratch worktree: /scratch/wt'),
                          ('question', '[urgent] Stray project worktree')])
        self.assertEqual(self.urgent_calls()[0][0]['body'], '/other')

    def test_declaring_scratch_discards_pending_urgent_retry(self):
        self.s['inventory']['stray_worktrees'] = ['/scratch/wt']
        with patch.object(supervisor, 'enqueue', side_effect=CommandError('offline')):
            self.cycle(0)
        self.s['inventory']['expected_worktrees'] = ['/scratch/wt']
        self.cycle(1)
        self.cycle(2)
        self.assertEqual([(e.get('type', 'status'), e['subject']) for e, _ in self.calls],
                         [('status', 'expected scratch worktree: /scratch/wt')])
        self.assertEqual(state.read(self.c, 'supervisor')['pending'], [])

    def test_default_health_and_stray_events_are_urgent_and_other_alerts_ordinary(self):
        self.s['inventory']['builders'][0]['flags'] = [
            'provider_stalled', 'idle', 'wrong_model', 'waiting_dialog']
        self.s['inventory']['stray_worktrees'] = ['/stray']
        self.cycle(0)
        self.cycle(1)
        self.assertEqual(len(self.urgent_calls()), 4)
        self.assertTrue(all(e['subject'].startswith('[urgent] ') for e, _ in self.urgent_calls()))
        ordinary = [e for e, _ in self.calls if e.get('type', 'status') == 'status']
        self.assertEqual([e['subject'] for e in ordinary], ['Builder waiting_dialog: TASK-37'])
        self.s['inventory']['builders'][0]['flags'] = []
        self.s['inventory']['stray_worktrees'] = []
        self.cycle(2)
        self.cycle(2.5)
        self.s['inventory']['builders'][0]['flags'] = ['wrong_model']
        self.cycle(3)
        self.assertEqual(len(self.urgent_calls()), 5)

    def test_configured_event_subset_and_empty_list_keep_other_relays_status(self):
        self.c['urgent'] = {'events': ['wrong_model']}
        self.s['inventory']['builders'][0]['flags'] = ['wrong_model', 'provider_stalled']
        self.cycle(0)
        self.assertEqual(len(self.urgent_calls()), 1)
        self.c['urgent']['events'] = []
        self.cycle(1)
        self.assertEqual(self.calls[-1][0]['subject'], 'Builder wrong_model: TASK-37')
        self.assertEqual(self.calls[-1][0].get('type', 'status'), 'status')

    def test_stuck_boundary_ignores_comment_churn_and_persists_dedup(self):
        self.cycle(100)
        self.cycle(2799)
        self.assertEqual(self.urgent_calls(), [])
        self.s['github']['prs'][0].update(updated_at='later', comments=[{'id': 9}])
        self.cycle(2800)
        self.assertEqual([(e['subject'], r) for e, r in self.calls],
                         [('[urgent] PR #1 stuck', r) for r in ('run:r', 'builder')])
        self.assertEqual(state.read(self.c, 'supervisor')['pr_progress']['1']['since'], 100)
        self.cycle(5000)
        self.assertEqual(len(self.urgent_calls()), 2)
        del self.s['github']
        self.cycle(5100)
        self.s['github'] = snapshot()['github']
        self.cycle(5200)
        self.assertEqual(len(self.urgent_calls()), 2)

    def test_reused_state_and_legacy_timers_restart_the_stall_interval(self):
        for old_id in (456, None):
            with self.subTest(old_id=old_id):
                self.calls.clear()
                current = self.s['github']
                ledger = {'github': {}, 'pending': [], 'sent': {}, 'active_alerts': {}}
                supervisor.stuck_pr_alerts(self.c, ledger, current, 0)
                timer = ledger['pr_progress']['1']
                if old_id is None:
                    timer.pop('repo_id', None)
                else:
                    timer['repo_id'] = old_id
                state.write(self.c, 'supervisor', ledger)

                self.cycle(2700)
                self.cycle(5399)
                self.assertEqual(self.urgent_calls(), [])
                self.cycle(5400)
                self.assertEqual([e['subject'] for e, _ in self.urgent_calls()],
                                 ['[urgent] PR #1 stuck'] * 2)

    def test_critical_path_replaces_ordinary_alert_until_progress(self):
        pr = self.s['github']['prs'][0]
        with patch.dict('os.environ', {'ORCA_TERMINAL_HANDLE': 'main'}):
            self.cycle(0)
            self.assertEqual(self.manage_critical('add', 1), [1])
            self.assertEqual(self.manage_critical('list', None), [1])
            for now, pause in ((3600, {'draft': True}), (7201, {'labels': ['Parked']})):
                pr.update(**pause)
                self.cycle(now)
                pr.update(draft=False, labels=[])
                self.cycle(now + 1)
            self.assertEqual(self.urgent_calls(), [])
            self.cycle(9902)  # The ordinary 45-minute threshold.
            self.cycle(10801)
            self.assertEqual(self.urgent_calls(), [])
            self.cycle(10802)
            self.cycle(10902)
            self.assertEqual(self.manage_critical('remove', 1), [])
            self.assertEqual(self.manage_critical('list', None), [])
            self.cycle(11002)
            self.assertEqual(
                [(e['subject'], e['body'], r) for e, r in self.urgent_calls()],
                [('[urgent] Critical path stalled: PR #1, 60m since last activity', pr['url'], r)
                 for r in ('run:r', 'builder')])
            self.manage_critical('add', 1)
        pr['head'] = 'newsha'
        self.cycle(12000)
        self.cycle(15599)
        self.assertEqual(len(self.urgent_calls()), 2)
        self.cycle(15660)
        self.assertEqual([e['subject'] for e, _ in self.urgent_calls()[2:]],
                         ['[urgent] Critical path stalled: PR #1, 61m since last activity'] * 2)

    def test_replacement_repo_does_not_inherit_the_critical_threshold(self):
        self.c['urgent'] = {'critical_path_stall_minutes': 5}
        with patch.dict('os.environ', {'ORCA_TERMINAL_HANDLE': 'main'}):
            self.cycle(0)
            self.assertEqual(self.manage_critical('add', 1), [1])
            self.cycle(300)
            self.assertEqual([e['subject'] for e, _ in self.urgent_calls()],
                             ['[urgent] Critical path stalled: PR #1, 5m since last activity'] * 2)

            self.calls.clear()
            self.s['github']['repo_id'] = 456
            self.cycle(301)
            self.cycle(601)
            self.cycle(3000)
            self.assertEqual(self.calls, [])
            self.assertEqual(self.manage_critical('list', None), [])
            self.cycle(3001)
            self.assertEqual([e['subject'] for e, _ in self.urgent_calls()],
                             ['[urgent] PR #1 stuck'] * 2)

    def test_legacy_designations_are_inert_until_readded(self):
        self.c['urgent'] = {'critical_path_stall_minutes': 5}
        state.write(self.c, 'critical-path', [1, 2])
        with patch.dict('os.environ', {'ORCA_TERMINAL_HANDLE': 'main'}):
            self.cycle(0)
            self.cycle(300)
            self.assertEqual(self.calls, [])
            self.assertEqual(self.manage_critical('list', None), [])
            self.assertEqual(self.manage_critical('add', 1), [1])
        self.cycle(301)
        self.assertEqual([e['subject'] for e, _ in self.urgent_calls()],
                         ['[urgent] Critical path stalled: PR #1, 5m since last activity'] * 2)

    def test_failed_identity_lookup_leaves_designations_unchanged(self):
        self.cycle(0)
        with patch.dict('os.environ', {'ORCA_TERMINAL_HANDLE': 'main'}):
            self.assertEqual(self.manage_critical('add', 1), [1])
            with patch.object(critical_path, 'gh', side_effect=CommandError('offline')):
                with self.assertRaisesRegex(CommandError, 'offline'):
                    self.manage_critical('remove', 1)
            self.assertEqual(self.manage_critical('list', None), [1])

    def test_designations_require_fresh_matching_supervisor_authority(self):
        self.cycle(60)
        saved = {'repo_id': 123, 'prs': [2]}
        state.write(self.c, 'critical-path', saved)
        observation = state.read(self.c, 'snapshot', {})
        with patch.dict('os.environ', {'ORCA_TERMINAL_HANDLE': 'main'}):
            for github_data, now in (({'repo_id': None}, 60), ({'repo_id': 456}, 60),
                                     (None, 60), ({'repo_id': 123}, 10000)):
                self.now = now
                state.write(self.c, 'snapshot', {**observation, 'github': github_data})
                for action, pr in (('add', 1), ('remove', 2), ('list', None)):
                    with self.subTest(github_data=github_data, now=now, action=action):
                        with self.assertRaisesRegex(CommandError, 'restart or repair the project supervisor'):
                            self.manage_critical(action, pr)
                        self.assertEqual(state.read(self.c, 'critical-path', None), saved)

    def test_enterprise_project_cannot_designate_a_github_com_namesake(self):
        def metadata(c, command, endpoint):
            host = 'api.github.com' if endpoint.startswith('https://api.github.com/') else 'git.example'
            return {'id': 123, 'url': f'https://{host}/repos/{c["repo"]}'}

        saved = {'repo_id': 123, 'prs': [2]}
        state.write(self.c, 'critical-path', saved)
        with (patch.dict('os.environ', {'ORCA_TERMINAL_HANDLE': 'main', 'GH_HOST': 'git.example'}),
              patch.object(critical_path, 'gh', side_effect=metadata)):
            for action, pr in (('add', 1), ('remove', 2), ('list', None)):
                with self.subTest(action=action):
                    with self.assertRaisesRegex(CommandError, 'GitHub.com repository ID unavailable'):
                        self.manage_critical(action, pr)
                    self.assertEqual(state.read(self.c, 'critical-path', None), saved)

    def test_existing_stall_can_upgrade_to_urgent_without_progress(self):
        self.c['urgent'] = {'events': []}
        self.cycle(0)
        self.cycle(2700)
        self.assertEqual([e['subject'] for e, _ in self.calls], ['PR #1 stuck'] * 2)
        self.c['urgent']['events'] = ['pr_stuck']
        self.cycle(2701)
        self.c['urgent']['events'] = []
        self.cycle(2702)
        self.c['urgent']['events'] = ['pr_stuck']
        self.cycle(2703)
        self.assertEqual([e['subject'] for e, _ in self.calls],
                         ['PR #1 stuck'] * 2 + ['[urgent] PR #1 stuck'] * 2)

    def test_legacy_ordinary_stall_preserves_urgency_across_upgrade(self):
        for already_urgent in (False, True):
            with self.subTest(already_urgent=already_urgent):
                self.calls.clear()
                self.c['urgent'] = {'events': []}
                self.cycle(0)
                ledger = {'github': {}, 'pending': [], 'sent': {}, 'active_alerts': {}}
                current = self.s['github']
                supervisor.stuck_pr_alerts(self.c, ledger, current, 0)
                alert, = supervisor.stuck_pr_alerts(self.c, ledger, current, 2700)
                if already_urgent:
                    alert = supervisor.urgent_event({}, alert)
                ledger['active_alerts'][alert['key']] = supervisor.event_signature(alert)
                state.write(self.c, 'supervisor', ledger)
                with patch.dict('os.environ', {'ORCA_TERMINAL_HANDLE': 'main'}):
                    self.manage_critical('add', 1)
                self.cycle(3600)
                self.c['urgent']['events'] = ['pr_stuck']
                self.cycle(3601)
                expected = [] if already_urgent else [
                    '[urgent] Critical path stalled: PR #1, 60m since last activity'] * 2
                self.assertEqual([e['subject'] for e, _ in self.urgent_calls()], expected)

    def test_invalid_critical_path_state_does_not_stop_supervision(self):
        state.write(self.c, 'critical-path', None)
        self.s['inventory']['builders'][0]['flags'] = ['wrong_model']
        self.cycle(0)
        observed, _ = self.cycle(2700)
        self.assertIn('critical-path.json unavailable', observed['errors'][-1])
        self.assertEqual([e['subject'] for e, _ in self.urgent_calls()],
                         ['[urgent] Builder wrong_model: TASK-37', '[urgent] PR #1 stuck',
                          '[urgent] PR #1 stuck'])
        with patch.dict('os.environ', {'ORCA_TERMINAL_HANDLE': 'main'}):
            with self.assertRaisesRegex(ValueError, r'critical-path\.json'):
                self.manage_critical('list', None)
            self.assertEqual(self.manage_critical('add', 1), [1])
        self.cycle(3600)
        self.assertEqual(len(self.urgent_calls()), 3)

    def test_paused_prs_clear_timers_and_resume_with_full_interval(self):
        for pause in ({'draft': True}, {'labels': ['Parked']},
                      {'draft': True, 'labels': ['parked']}):
            with self.subTest(pause=pause):
                current = snapshot()['github']
                pr = current['prs'][0]
                ledger = {}
                supervisor.stuck_pr_alerts(self.c, ledger, current, 0)
                pr.update(pause)
                self.assertEqual(supervisor.stuck_pr_alerts(self.c, ledger, current, 2700), [])
                self.assertEqual(ledger['pr_progress'], {})
                self.assertEqual(supervisor.stuck_pr_alerts(self.c, ledger, current, 9000), [])
                pr.update(draft=False, labels=[])
                self.assertEqual(supervisor.stuck_pr_alerts(self.c, ledger, current, 9001), [])
                self.assertEqual(supervisor.stuck_pr_alerts(self.c, ledger, current, 11700), [])
                self.assertEqual([e['pr'] for e in supervisor.stuck_pr_alerts(
                    self.c, ledger, current, 11701)], [1])

    def test_configured_parked_labels_and_empty_override(self):
        current = snapshot()['github']
        current['prs'][0]['labels'] = ['On Hold']
        self.c['github'] = {'parked_labels': ['on hold']}
        ledger = {}
        supervisor.stuck_pr_alerts(self.c, ledger, current, 0)
        self.assertEqual(supervisor.stuck_pr_alerts(self.c, ledger, current, 2700), [])
        self.c['github']['parked_labels'] = []
        supervisor.stuck_pr_alerts(self.c, ledger, current, 2701)
        self.assertEqual([e['pr'] for e in supervisor.stuck_pr_alerts(
            self.c, ledger, current, 5401)], [1])
        current['prs'][0]['draft'] = True
        self.assertEqual(supervisor.stuck_pr_alerts(self.c, ledger, current, 8101), [])

    def test_auto_merge_hold_resets_timer_without_hiding_failures(self):
        self.c['publication'] = {'mode': 'auto_merge', 'hold_label': 'release hold'}
        self.c['github'] = {'parked_labels': [], 'relay_status_events': True}
        self.cycle(0)
        with patch.object(supervisor, 'enqueue', side_effect=CommandError('offline')):
            self.cycle(2700)
        self.s['github']['prs'][0].update(
            labels=['RELEASE HOLD'],
            checks=[{'id': 1, 'name': 'CI', 'status': 'completed', 'conclusion': 'failure'}])
        self.cycle(2701)
        self.assertFalse(any(e['key'].startswith('pr_stuck:') for e, _ in self.calls))
        self.assertTrue(any('failing checks: CI' in e['subject'] for e, _ in self.calls))
        self.assertEqual(state.read(self.c, 'supervisor')['pr_progress'], {})
        self.s['github']['prs'][0]['labels'] = []
        self.cycle(3000)
        self.cycle(5699)
        self.assertFalse(any(e['key'].startswith('pr_stuck:') for e, _ in self.calls))
        self.cycle(5700)
        self.assertEqual([r for e, r in self.calls if e['key'].startswith('pr_stuck:')],
                         ['run:r', 'builder'])

    def test_manual_hold_does_not_pause_unless_explicitly_parked(self):
        self.c['publication'] = {'mode': 'manual', 'hold_label': 'hold'}
        current = snapshot()['github']
        current['prs'][0]['labels'] = ['hold']
        ledger = {}
        supervisor.stuck_pr_alerts(self.c, ledger, current, 0)
        self.assertEqual([e['pr'] for e in supervisor.stuck_pr_alerts(
            self.c, ledger, current, 2700)], [1])

    def test_pause_discards_pending_stuck_but_keeps_other_relays(self):
        self.c['github'] = {'relay_status_events': True}
        for pause, legacy in (({'draft': True}, False), ({'labels': ['parked']}, False),
                              ({'labels': ['parked']}, True)):
            with self.subTest(pause=pause, legacy=legacy):
                self.s = snapshot()
                self.calls.clear()
                state.write(self.c, 'supervisor', {
                    'pending': [], 'sent': {}, 'github': {}, 'active_alerts': {}})
                self.cycle(0)
                with patch.object(supervisor, 'enqueue', side_effect=CommandError('offline')):
                    self.cycle(2700)
                ledger = state.read(self.c, 'supervisor')
                notice, = ledger['pending']
                if legacy:
                    del notice['repo_id']
                    state.write(self.c, 'supervisor', ledger)
                self.s['github']['prs'][0].update(
                    **pause, checks=[{'id': 1, 'name': 'CI', 'conclusion': 'failure'}])
                self.cycle(2701)
                self.assertFalse(any(e['key'].startswith('pr_stuck:') for e, _ in self.calls))
                self.assertTrue(any(e['key'].startswith('pr:') for e, _ in self.calls))
                self.assertEqual(state.read(self.c, 'supervisor')['pending'], [])

    def test_progress_recovers_then_stuck_can_recur(self):
        for field, value in [('state', 'closed'), ('head', 'newsha'), ('merge_state', 'CLEAN'),
                             ('checks', [{'id': 1, 'name': 'CI', 'status': 'completed', 'conclusion': 'success'}]),
                             ('reviews', [{'id': 2, 'state': 'APPROVED', 'submitted_at': 'later'}])]:
            with self.subTest(field=field):
                ledger = {}
                current = snapshot()['github']
                self.assertEqual(supervisor.stuck_pr_alerts(self.c, ledger, current, 0), [])
                self.assertEqual(len(supervisor.stuck_pr_alerts(self.c, ledger, current, 2700)), 1)
                current['prs'][0][field] = value
                self.assertEqual(supervisor.stuck_pr_alerts(self.c, ledger, current, 2701), [])
                if field == 'state':
                    self.assertEqual(ledger['pr_progress'], {})
                    current['prs'][0]['state'] = 'open'
                    supervisor.stuck_pr_alerts(self.c, ledger, current, 2701)
                self.assertEqual(supervisor.stuck_pr_alerts(self.c, ledger, current, 5400), [])
                self.assertEqual(len(supervisor.stuck_pr_alerts(self.c, ledger, current, 5401)), 1)
        self.cycle(0)
        self.cycle(2700)
        self.s['github']['prs'][0]['head'] = 'newsha'
        self.cycle(2701)
        self.cycle(5401)
        self.assertEqual(len(self.urgent_calls()), 4)

    def test_check_and_review_order_is_not_progress_and_queue_change_is(self):
        ledger = {}
        current = snapshot()['github']
        current['prs'][0].update(checks=[{'id': 2}, {'id': 1}], reviews=[{'id': 4}, {'id': 3}])
        supervisor.stuck_pr_alerts(self.c, ledger, current, 0)
        current['prs'][0]['checks'].reverse()
        current['prs'][0]['reviews'].reverse()
        self.assertEqual(len(supervisor.stuck_pr_alerts(self.c, ledger, current, 2700)), 1)
        current['merge_queue'] = [{'state': 'QUEUED', 'pullRequest': {'number': 1}}]
        self.assertEqual(supervisor.stuck_pr_alerts(self.c, ledger, current, 2701), [])
        current['prs'] = []
        supervisor.stuck_pr_alerts(self.c, ledger, current, 2800)
        self.assertEqual(ledger['pr_progress'], {})

    def test_short_threshold_retry_survives_recovery_without_resending_run(self):
        self.c['urgent'] = {'pr_stuck_minutes': 0.5}
        self.cycle(0)
        def fail_builder(c, event, recipient):
            self.enqueue(c, event, recipient)
            if recipient == 'builder':
                raise CommandError('offline')
        with patch.object(supervisor, 'enqueue', side_effect=fail_builder):
            _, report = self.cycle(30)
            self.assertEqual(report['pending'], 1)
        self.s['github']['prs'][0]['head'] = 'progress'
        self.cycle(31)
        stuck = [(e, r) for e, r in self.urgent_calls() if e['key'].startswith('pr_stuck:')]
        self.assertEqual([r for _, r in stuck], ['run:r', 'builder', 'builder'])
        self.assertEqual(stuck[0][0]['key'], stuck[-1][0]['key'])
        self.assertEqual(state.read(self.c, 'supervisor')['pending'], [])

    def test_stuck_retry_drops_only_on_known_repository_mismatch(self):
        for case in ('replacement', 'legacy', 'github_unavailable'):
            with self.subTest(case=case):
                self.s = snapshot()
                self.calls.clear()
                state.write(self.c, 'supervisor', {'github': {}, 'pending': [], 'sent': {},
                                                   'active_alerts': {}})
                self.cycle(0)

                def fail_builder(c, event, recipient):
                    if recipient == 'builder':
                        raise CommandError('offline')
                    return self.enqueue(c, event, recipient)

                with patch.object(supervisor, 'enqueue', side_effect=fail_builder):
                    _, report = self.cycle(2700)
                    self.assertEqual(report['pending'], 1)
                if case == 'github_unavailable':
                    del self.s['github']
                else:
                    self.s['github']['repo_id'] = 456
                    if case == 'legacy':
                        ledger = state.read(self.c, 'supervisor')
                        ledger['pending'][0].pop('repo_id')
                        state.write(self.c, 'supervisor', ledger)
                self.cycle(2701)
                expected = ['run:r'] if case == 'replacement' else ['run:r', 'builder']
                self.assertEqual([r for e, r in self.calls if e['key'].startswith('pr_stuck:')],
                                 expected)
                self.assertEqual(state.read(self.c, 'supervisor')['pending'], [])

    def test_pending_stuck_retry_after_hook_failure_and_github_outage(self):
        for case in ('replacement', 'parked', 'active', 'unknown_repo', 'legacy_notice'):
            with self.subTest(case=case):
                self.s = snapshot()
                self.calls.clear()
                state.write(self.c, 'supervisor', {'github': {}, 'pending': [], 'sent': {},
                                                   'active_alerts': {}})
                self.cycle(0)
                with patch.object(supervisor, 'enqueue', side_effect=CommandError('offline')):
                    self.cycle(2700)
                ledger = state.read(self.c, 'supervisor')
                notice, = ledger['pending']
                if case == 'legacy_notice':
                    del notice['repo_id']
                ledger['pending'].insert(0, {'key': 'unrelated', 'subject': 'Other notice',
                                             'body': 'Other notice', 'branch': None})
                state.write(self.c, 'supervisor', ledger)
                if case == 'replacement':
                    self.s['github']['repo_id'] = 456
                elif case != 'active':
                    self.s['github']['prs'][0]['labels'] = ['parked']
                    if case == 'unknown_repo':
                        del self.s['github']['repo_id']
                self.c.update(root=self.c['_state'],
                              hooks={'event': [sys.executable, '-c', 'raise SystemExit(23)']})
                _, report = self.cycle(2701)
                self.assertIn('msg_1', report['event_hook_failures'])
                expected = [('unrelated', 'run:r')]
                if case == 'active':
                    expected.extend((notice['key'], r) for r in ('run:r', 'builder'))
                self.assertEqual([(e['key'], r) for e, r in self.calls], expected)

                self.c['hooks'].clear()
                del self.s['github']
                self.cycle(2702)  # Reload the on-disk ledger without a fresh PR observation.
                self.assertEqual([(e['key'], r) for e, r in self.calls], expected)

    def test_parked_stuck_retry_after_wake_and_snapshot_write_failure(self):
        self.cycle(0)
        with patch.object(supervisor, 'enqueue', side_effect=CommandError('offline')):
            self.cycle(2700)
        self.s['github']['prs'][0]['labels'] = ['parked']
        write = state.write

        def fail_snapshot(c, key, value):
            if key == 'snapshot':
                raise OSError('snapshot write failed')
            return write(c, key, value)

        question = {'id': 'q', 'type': 'question', 'created_at': '1970-01-01T00:00:00Z',
                    'run_id': 'r', 'to_handle': 'run:r', 'delivery_contract': 'current_delivery'}
        mailbox = {'valid': True, 'run': {'coordinator_handle': 'main'}, 'messages': [question]}
        pending = {'messages': [question], 'count': 1, 'runId': 'r'}

        def native(_, group, verb, *args):
            if (group, verb) == ('orchestration', 'check') and '--peek' in args:
                return pending
            if (group, verb) == ('terminal', 'send'):
                return {'accepted': True}
            self.fail((group, verb, args))

        with (patch('fleet.orca_capture._mailbox', return_value=mailbox),
              patch.object(health, 'main_wake_proof', return_value={'incarnation_id': 'main-inc'}),
              patch.object(supervisor, 'orca', side_effect=native),
              patch.object(state, 'write', side_effect=fail_snapshot),
              self.assertRaisesRegex(OSError, 'snapshot write failed')):
            self.cycle(2701)
        attempt, = state.read(self.c, 'supervisor')['main_wakes']['attempts']
        self.assertEqual(attempt['status'], 'sent')

        self.c['coordinator']['wake'] = False
        del self.s['github']
        self.cycle(2702)
        self.assertEqual(self.calls, [])

    def test_unknown_queue_holds_pending_stuck_delivery(self):
        self.cycle(0)
        with patch.object(supervisor, 'enqueue', side_effect=CommandError('offline')):
            self.cycle(2700)
        before = len(self.calls)
        self.s['github']['merge_queue_unknown'] = True
        self.cycle(3000)
        self.assertEqual(len(self.calls), before)
        self.s['github']['merge_queue_unknown'] = False
        self.cycle(3001)
        self.assertEqual([r for e, r in self.calls if e['key'].startswith('pr_stuck:')],
                         ['run:r', 'builder'])

    def test_unknown_queue_preserves_partial_receipts_past_retention(self):
        self.cycle(0)

        def fail_builder(c, event, recipient):
            if recipient == 'builder':
                raise CommandError('offline')
            return self.enqueue(c, event, recipient)

        with patch.object(supervisor, 'enqueue', side_effect=fail_builder):
            self.cycle(2700)
        self.s['github']['merge_queue_unknown'] = True
        self.cycle(8 * 86400)
        self.s['github']['merge_queue_unknown'] = False
        self.cycle(8 * 86400 + 1)
        self.assertEqual([r for e, r in self.calls if e['key'].startswith('pr_stuck:')],
                         ['run:r', 'builder'])

    def test_merge_group_failure_initial_delivery_dedup_recovery_and_recurrence(self):
        group = {'id': 42, 'conclusion': 'failure', 'prs': [1],
                 'url': 'https://example/group/42', 'membership_complete': True}
        for conclusion in ['failure', 'failure', 'success', 'failure', 'failure']:
            self.s['github']['merge_group_runs'] = [{**group, 'conclusion': conclusion}]
            self.cycle(0)
        self.assertEqual([r for _, r in self.urgent_calls()], ['run:r'] * 2)
        self.assertTrue(all(e['key'].startswith('group:') for e, _ in self.urgent_calls()))

    def test_superseded_cancelled_group_is_one_status_per_run(self):
        self.s['github']['merge_queue'] = [
            {'headCommit': {'oid': 'current'}, 'pullRequest': {'number': 1}}]
        group = {'id': 42, 'head_sha': 'old', 'conclusion': 'cancelled',
                 'prs': [1, 2], 'url': 'https://example/group/42',
                 'membership_complete': True}
        self.s['github']['merge_group_runs'] = [group]
        self.cycle(0)
        # Later-discovered membership must not produce another run relay.
        group['prs'].append(3)
        self.cycle(1)
        self.cycle(2)
        self.assertEqual(len(self.calls), 1)
        event, recipient = self.calls[0]
        self.assertEqual(recipient, 'run:r')
        self.assertEqual(event.get('type', 'status'), 'status')
        self.assertEqual(event['subject'], 'Merge group 42 superseded, cancelled')
        self.assertIn('superseded, cancelled', event['body'])

    def test_current_cancelled_real_failure_and_unknown_queue_remain_urgent(self):
        cases = [
            ('cancelled', 'current', False, True),
            ('failure', 'old', False, True),
            ('timed_out', 'old', False, True),
            ('cancelled', 'old', True, True),
            ('cancelled', 'old', False, False),
            ('cancelled', None, False, True),
        ]
        for index, (conclusion, head, unknown, has_queue) in enumerate(cases):
            with self.subTest(case=cases[index]):
                self.calls.clear()
                self.s['github']['merge_queue_unknown'] = unknown
                if has_queue:
                    self.s['github']['merge_queue'] = [
                        {'headCommit': {'oid': 'current'}}]
                else:
                    self.s['github'].pop('merge_queue', None)
                self.s['github']['merge_group_runs'] = [{
                    'id': index, 'head_sha': head, 'conclusion': conclusion, 'prs': [1],
                    'url': 'https://example/group', 'membership_complete': True}]
                self.cycle(index)
                self.assertEqual([r for _, r in self.urgent_calls()], ['run:r'])
                self.assertTrue(all(e['subject'].startswith('[urgent] Merge group')
                                    for e, _ in self.calls))

    def test_pending_cancelled_group_downgrades_after_supersession(self):
        self.s['github']['merge_queue'] = [{'headCommit': {'oid': 'old'}}]
        self.s['github']['merge_group_runs'] = [{
            'id': 42, 'head_sha': 'old', 'conclusion': 'cancelled', 'prs': [1, 2],
            'url': 'https://example/group/42', 'membership_complete': True}]
        with patch.object(supervisor, 'enqueue', side_effect=CommandError('offline')):
            self.cycle(0)
        self.s['github']['merge_queue'] = []
        self.cycle(1)
        self.cycle(2)
        self.assertEqual([(e['type'], r) for e, r in self.calls], [('status', 'run:r')])
        self.assertIn('superseded, cancelled', self.calls[0][0]['body'])
        self.assertEqual(state.read(self.c, 'supervisor')['pending'], [])

    def test_supersession_retry_preserves_successful_coordinator_receipt(self):
        self.s['github']['merge_queue'] = [{'headCommit': {'oid': 'old'}}]
        self.s['github']['merge_group_runs'] = [{
            'id': 42, 'head_sha': 'old', 'conclusion': 'cancelled', 'prs': [1],
            'url': 'https://example/group/42', 'membership_complete': True}]

        def fail_builder(c, event, recipient):
            if recipient == 'builder':
                raise CommandError('offline')
            return self.enqueue(c, event, recipient)

        with patch.object(supervisor, 'enqueue', side_effect=fail_builder):
            self.cycle(0)
        self.s['github']['merge_queue'] = []
        self.cycle(1)
        self.assertEqual([(e['type'], r) for e, r in self.calls], [('question', 'run:r')])
        self.assertEqual(state.read(self.c, 'supervisor')['pending'], [])

    def test_restart_reclassification_reuses_one_hook_job_for_the_urgent_receipt(self):
        self.s['github']['merge_queue'] = [{'headCommit': {'oid': 'old'}}]
        self.s['github']['merge_group_runs'] = [{
            'id': 42, 'head_sha': 'old', 'conclusion': 'cancelled', 'prs': [1],
            'url': 'https://example/group/42', 'membership_complete': True}]
        self.c.update(root='.', hooks={'event': ['optional-hook']})
        later = {'key': 'main:later', 'subject': 'Later', 'body': 'Later', 'branch': None}

        def interrupt_after_group(c, event, recipient):
            if event['key'] == later['key']:
                raise KeyboardInterrupt
            return self.enqueue(c, event, recipient)

        with patch.object(supervisor, 'wake_main', return_value=[later]), \
                patch.object(supervisor, 'enqueue', side_effect=interrupt_after_group), \
                self.assertRaises(KeyboardInterrupt):
            self.cycle(100)

        self.s['github']['merge_queue'] = []
        with patch.object(supervisor, 'run', side_effect=[CommandError('hook failed'), '', '']) as hook:
            _, restarted = self.cycle(101)
            self.assertEqual(restarted['event_hook_failures'],
                             {'msg_1': {'attempts': 1, 'code': 'command_failed', 'retry_at': 161}})
            self.assertEqual(hook.call_count, 2)  # The urgent receipt and the later notice.
            _, recovered = self.cycle(161)
            self.assertNotIn('event_hook_failures', recovered)
            self.assertEqual(hook.call_count, 3)  # Only the failed job retried.
        self.assertEqual([(e['type'], r) for e, r in self.urgent_calls()], [('question', 'run:r')])
        self.assertEqual(len(self.calls), 2)

    def test_existing_receipt_queues_hook_before_later_send_interrupts(self):
        self.c.update(root='.', hooks={'event': ['optional-hook']})
        self.s['inventory']['builders'].clear()
        self.cycle(0)
        inventory = self.s.pop('inventory')
        # Seed an older receipt: before the hook queue, owner discovery deferred completion.
        self.c['hooks'].clear()
        self.cycle(2700)
        self.c['hooks']['event'] = ['optional-hook']
        self.s['inventory'] = inventory
        later = {'key': 'main:later', 'subject': 'Later', 'body': 'Later', 'branch': None}
        with patch.object(supervisor, 'wake_main', return_value=[later]), \
                patch.object(supervisor, 'enqueue', side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.cycle(2701)

        self.s['github']['prs'][0]['draft'] = True
        with patch.object(supervisor, 'run', side_effect=[CommandError('hook failed'), '']):
            _, report = self.cycle(2702)
        self.assertEqual(set(report['event_hook_failures']), {'msg_1'})
        self.assertEqual([r for e, r in self.calls if e['key'].startswith('pr_stuck:')], ['run:r'])

    def test_restart_retries_only_unsent_relay_after_reclassification(self):
        self.s['github']['merge_queue'] = [{'headCommit': {'oid': 'old'}}]
        self.s['github']['merge_group_runs'] = [{
            'id': 42, 'head_sha': 'old', 'conclusion': 'cancelled', 'prs': [1, 2],
            'url': 'https://example/group/42', 'membership_complete': True}]
        unsent = {'key': 'main:other', 'subject': 'Other Main notice', 'body': 'Other',
                  'branch': None}
        state.write(self.c, 'supervisor', {'github': {}, 'pending': [unsent],
                                          'sent': {}, 'active_alerts': {}})
        with patch.object(supervisor, 'enqueue', side_effect=CommandError('offline')):
            self.cycle(0)

        self.s['github']['merge_queue'] = []
        self.c.update(root=self.c['_state'],
                      hooks={'event': [sys.executable, '-c', 'raise SystemExit(23)']})

        def partial_delivery(c, event, recipient):
            if event['key'] == unsent['key']:
                raise CommandError('offline')
            self.enqueue(c, event, recipient)
            return {'message': {'id': 'msg_queued'}}

        with patch.object(supervisor, 'enqueue', side_effect=partial_delivery):
            _, failed = self.cycle(1)
        retry_at = failed['event_hook_failures']['msg_queued']['retry_at']

        hook_log = Path(self.c['_state']) / 'hook.log'
        self.c['hooks']['event'] = [
            sys.executable, '-c', 'import sys; open(sys.argv[1], "a").write("event\\n")',
            str(hook_log)]
        del self.s['github']
        with patch.object(supervisor.time, 'time', return_value=retry_at - 1):
            _, no_delivery = supervisor.cycle(self.c, deliver=False)
        self.assertEqual(no_delivery['pending'], 1)
        self.assertFalse(hook_log.exists())
        _, report = self.cycle(retry_at)
        self.assertEqual(hook_log.read_text(), 'event\nevent\n')
        self.assertEqual([(e['key'], r) for e, r in self.calls], [
            ('group:42:cancelled:superseded', 'run:r'), (unsent['key'], 'run:r')])
        self.assertEqual(report['pending'], 0)

    def test_interruption_before_send_keeps_original_urgent_relay(self):
        queue = [{'headCommit': {'oid': 'old'}}]
        self.s['github']['merge_queue'] = queue
        self.s['github']['merge_group_runs'] = [{
            'id': 42, 'head_sha': 'old', 'conclusion': 'cancelled', 'prs': [1],
            'url': 'https://example/group/42', 'membership_complete': True}]
        earlier = {'key': 'main:earlier', 'subject': 'Earlier notice', 'body': 'Earlier',
                   'branch': None}
        state.write(self.c, 'supervisor', {'github': {}, 'pending': [earlier],
                                          'sent': {}, 'active_alerts': {}})
        with patch.object(supervisor, 'enqueue', side_effect=CommandError('offline')):
            self.cycle(0)

        self.s['github']['merge_queue'] = []

        def interrupt_before_group(c, event, recipient):
            if event['key'].startswith('group:'):
                raise KeyboardInterrupt
            return self.enqueue(c, event, recipient)

        with patch.object(supervisor, 'enqueue', side_effect=interrupt_before_group), \
                self.assertRaises(KeyboardInterrupt):
            self.cycle(1)
        self.assertEqual([e['subject'] for e, _ in self.calls], ['Earlier notice'])

        self.s['github']['merge_queue'] = queue
        self.cycle(2)
        self.assertEqual([(e['type'], r) for e, r in self.calls[1:]], [('question', 'run:r')])

    def test_failed_downgrade_retries_as_urgent_when_queue_recovers(self):
        queue = [{'headCommit': {'oid': 'old'}}]
        self.s['github']['merge_queue'] = queue
        self.s['github']['merge_group_runs'] = [{
            'id': 42, 'head_sha': 'old', 'conclusion': 'cancelled', 'prs': [1, 2],
            'url': 'https://example/group/42', 'membership_complete': True}]
        with patch.object(supervisor, 'enqueue', side_effect=CommandError('offline')):
            self.cycle(0)

        self.s['github']['merge_queue'] = []
        with patch.object(supervisor, 'enqueue', side_effect=CommandError('offline')) as send:
            self.cycle(1)
        self.assertEqual([(call.args[1]['type'], call.args[2]) for call in send.call_args_list],
                         [('status', 'run:r')])

        self.s['github']['merge_queue'] = queue
        _, report = self.cycle(2)
        self.assertEqual([(e['type'], e['pr'], r) for e, r in self.calls],
                         [('question', 1, 'run:r'), ('question', 2, 'run:r')])
        self.assertEqual(report['pending'], 0)

    def test_pending_real_failure_is_not_downgraded_by_later_cancellation(self):
        self.s['github']['merge_queue'] = []
        group = {'id': 42, 'head_sha': 'old', 'conclusion': 'failure', 'prs': [1],
                 'url': 'https://example/group/42', 'membership_complete': True}
        self.s['github']['merge_group_runs'] = [group]
        with patch.object(supervisor, 'enqueue', side_effect=CommandError('offline')):
            self.cycle(0)
        group['conclusion'] = 'cancelled'
        self.cycle(1)
        failures = [(e, r) for e, r in self.calls if ':failure:' in e['key']]
        self.assertEqual([(e['type'], r) for e, r in failures],
                         [('question', 'run:r')])
        self.assertEqual([(e['type'], r) for e, r in self.calls if ':cancelled:' in e['key']],
                         [('status', 'run:r')])


class CompletedIdleTests(unittest.TestCase):
    enqueue = UrgentRelayTests.enqueue
    cycle = UrgentRelayTests.cycle
    urgent_calls = UrgentRelayTests.urgent_calls

    def setUp(self):
        UrgentRelayTests.setUp(self)
        self.c.update(root='/project', pad_workspace='workspace')
        self.builder = self.s['inventory']['builders'][0]
        self.builder.update(flags=['idle'], incarnation_id='incarnation')
        self.launch = {'id': 'attempt', 'ref': 'TASK-37', 'terminal': 'builder',
                       'pad_workspace': 'workspace', 'pad_workspace_id': 'workspace-id', 'pad_item_id': 'TASK-37',
                       'terminal_incarnation_id': 'incarnation', 'at': 1767225600}
        state.write(self.c, 'launches', {'/slot': self.launch})
        self.attempt = {'slot': '/slot', 'terminal': 'builder', 'settled': True,
                        'result': 'Published. Next TASK-38.'}
        self.save_attempt()
        self.item = {'fields': {'status': 'done'}, 'id': 'TASK-37', 'workspace_id': 'workspace-id'}
        self.comments = []
        self.pad_calls = []
        pad = patch.object(supervisor, 'json_run', side_effect=self.pad)
        pad.start()
        self.addCleanup(pad.stop)
        from fleet import restart
        gh = patch.object(restart, 'gh', side_effect=CommandError('offline'))
        gh.start()
        self.addCleanup(gh.stop)
        restart_pad = patch.object(restart, 'json_run',
                                   side_effect=lambda argv, cwd: self.item if 'show' in argv
                                   else self.comments)
        restart_pad.start()
        self.addCleanup(restart_pad.stop)

    def save_attempt(self):
        state.write(self.c, 'threads-TASK-37',
                    {'TASK-37': {'id': 'thread', 'attempts': {'attempt': self.attempt}}})

    def pad(self, argv, cwd):
        self.pad_calls.append(argv)
        return self.item if 'show' in argv else self.comments

    def test_reopen_invalidates_completed_cache_and_settlement_restores_it(self):
        self.assertTrue(supervisor._completed_idle(self.c, self.builder))
        self.attempt.update(attempt_id='attempt/continuation', settled=False)
        self.save_attempt()
        self.assertFalse(supervisor._completed_idle(self.c, self.builder))
        self.attempt.update(settled=True, result='Continuation published')
        self.save_attempt()
        self.assertTrue(supervisor._completed_idle(self.c, self.builder))

    def test_settled_done_suppresses_only_idle(self):
        self.builder['flags'] += ['wrong_model', 'provider_stalled']
        self.cycle(0)
        self.assertEqual([e['subject'] for e, _ in self.urgent_calls()],
                         ['[urgent] Builder wrong_model: TASK-37',
                          '[urgent] Builder provider_stalled: TASK-37'])

    def test_unsettled_or_resultless_attempt_keeps_idle_urgent(self):
        for change in ({'settled': False}, {'result': ''}):
            with self.subTest(change=change):
                self.attempt.update(settled=True, result='Published')
                self.attempt.update(change)
                self.save_attempt()
                state.write(self.c, 'supervisor', {'github': {}, 'pending': [], 'sent': {},
                                                  'active_alerts': []})
                self.calls.clear()
                self.cycle(0)
                self.assertEqual([e['subject'] for e, _ in self.urgent_calls()],
                                 ['[urgent] Builder idle: TASK-37'])
        self.assertEqual(self.pad_calls, [])

    def test_unknown_settlement_keeps_idle_urgent(self):
        for raw in ('{', '[]', '{"TASK-37": null}'):
            with self.subTest(raw=raw):
                (Path(self.c['_state']) / 'threads-TASK-37.json').write_text(raw)
                state.write(self.c, 'supervisor', {'github': {}, 'pending': [], 'sent': {},
                                                  'active_alerts': []})
                self.calls.clear()
                self.cycle(0)
                self.assertEqual([e['subject'] for e, _ in self.urgent_calls()],
                                 ['[urgent] Builder idle: TASK-37'])

    def test_replacement_terminal_or_launch_does_not_inherit_settlement(self):
        for change in ({'terminal': 'replacement'}, {'id': 'new-attempt'},
                       {'terminal_incarnation_id': 'replacement'}):
            with self.subTest(change=change):
                state.write(self.c, 'launches', {'/slot': {**self.launch, **change}})
                state.write(self.c, 'supervisor', {'github': {}, 'pending': [], 'sent': {},
                                                  'active_alerts': []})
                self.calls.clear()
                self.cycle(0)
                self.assertEqual([e['subject'] for e, _ in self.urgent_calls()],
                                 ['[urgent] Builder idle: TASK-37'])

    def test_unreadable_pad_keeps_idle_urgent(self):
        with patch.object(supervisor, 'json_run', side_effect=CommandError('offline')):
            self.cycle(0)
        self.assertEqual([e['subject'] for e, _ in self.urgent_calls()],
                         ['[urgent] Builder idle: TASK-37'])

    def test_positive_completion_is_cached_only_until_launch_changes(self):
        self.cycle(0)
        with patch.object(supervisor, 'json_run', side_effect=CommandError('offline')):
            self.cycle(1)
            self.assertEqual(self.urgent_calls(), [])
            state.write(self.c, 'launches', {'/slot': {**self.launch, 'id': 'new'}})
            self.cycle(2)
        self.assertEqual([e['subject'] for e, _ in self.urgent_calls()],
                         ['[urgent] Builder idle: TASK-37'])
        self.assertEqual(len([argv for argv in self.pad_calls if 'show' in argv]), 1)

    def test_negative_completion_is_retried(self):
        self.item['fields']['status'] = 'in-progress'
        self.attempt['result'] = 'Published without next ref'
        self.save_attempt()
        self.cycle(0)
        self.item['fields']['status'] = 'done'
        self.cycle(1)
        self.cycle(2)
        self.assertEqual(len(self.urgent_calls()), 1)
        self.assertEqual(len([argv for argv in self.pad_calls if 'show' in argv]), 2)

    def test_handoff_requires_later_publication_evidence_on_next_item(self):
        from fleet import restart
        self.item['fields']['status'] = 'in-progress'
        for body, created, suppress in (
                ('TASK-37 handoff: next CLI piece', '2026-01-02T00:00:00Z', True),
                ('TASK-37 handoff: next CLI piece', '2025-12-31T00:00:00Z', False),
                ('TASK-370 handoff: unrelated', '2026-01-02T00:00:00Z', False)):
            with self.subTest(body=body, created=created):
                self.c.pop('_completed_idle_launches', None)
                self.calls.clear()
                state.write(self.c, 'supervisor', {'github': {}, 'pending': [], 'sent': {},
                                                  'active_alerts': []})
                comments = [{'id': 'handoff', 'body': body, 'created_at': created,
                             'workspace_id': 'workspace-id', 'item_id': 'TASK-38'}]
                def pad(argv, cwd):
                    return dict(self.item, id=argv[5]) if 'show' in argv else comments
                pr = {'number': 1, 'title': 'TASK-37', 'body': '',
                      'url': 'https://example/pr/1', 'mergedAt': '2026-01-01T00:00:00Z'}
                page = {'data': {'search': {'issueCount': 1, 'nodes': [pr],
                        'pageInfo': {'hasNextPage': False, 'endCursor': None}}}}
                with patch.object(restart, 'json_run', side_effect=pad), \
                        patch.object(restart, 'gh', return_value=page):
                    self.cycle(0)
                self.assertEqual(self.urgent_calls() == [], suppress)

    def test_finished_comments_can_supply_next_ref_but_api_failure_keeps_alert(self):
        from fleet import restart
        self.item['fields']['status'] = 'in-progress'
        self.attempt['result'] = 'Published'
        self.save_attempt()
        self.comments = [{'body': 'Next TASK-38 handoff'}]
        with patch.object(restart, 'json_run', side_effect=self.pad), \
                patch.object(restart, 'gh', side_effect=CommandError('offline')):
            self.cycle(0)
        self.assertEqual([e['subject'] for e, _ in self.urgent_calls()],
                         ['[urgent] Builder idle: TASK-37'])


class MissingReadyReportTests(unittest.TestCase):
    enqueue = UrgentRelayTests.enqueue
    cycle = UrgentRelayTests.cycle
    urgent_calls = UrgentRelayTests.urgent_calls
    save_attempt = CompletedIdleTests.save_attempt
    pad = CompletedIdleTests.pad

    def setUp(self):
        CompletedIdleTests.setUp(self)
        from fleet import restart
        def completion(c, ref, finished, launch, **kwargs):
            if ref == finished:
                raise ValueError('no same-ref handoff')
            return {'handoff': 'handoff'}
        proof = patch.object(restart, '_completion', side_effect=completion)
        self.proof = proof.start()
        self.addCleanup(proof.stop)
        # Keep these tests focused on missing-ready delivery, not PR-stuck timers.
        self.s.pop('github')

    def fallback_calls(self):
        return [(event, recipient) for event, recipient in self.calls
                if event['key'].startswith('missing_ready:')]

    def test_default_timer_boundary_and_nonurgent_status(self):
        self.cycle(100)
        self.cycle(999)
        self.assertEqual(self.fallback_calls(), [])
        self.cycle(1000)
        calls = self.fallback_calls()
        self.assertEqual(len(calls), 1)
        event, recipient = calls[0]
        self.assertIn('settled, no ready report', event['subject'])
        self.assertEqual(event['type'], 'status')
        self.assertEqual(recipient, 'run:r')
        self.assertEqual(self.urgent_calls(), [])

    def test_settled_timestamp_and_configured_boundary(self):
        self.c['builder'] = {'ready_report_minutes': 0.5}
        self.attempt['settled_at'] = 100
        self.save_attempt()
        self.cycle(129)
        self.assertEqual(self.fallback_calls(), [])
        self.cycle(130)
        self.assertEqual(len(self.fallback_calls()), 1)

    def test_invalid_legacy_timestamps_start_at_verified_observation(self):
        for value in (None, True, -1, float('nan'), float('inf'), 2000):
            with self.subTest(value=value):
                self.attempt['settled_at'] = value
                self.save_attempt()
                ledger = {}
                self.assertEqual(supervisor.missing_ready_reports(self.c, self.s, ledger, 100), [])
                self.assertEqual(next(iter(ledger['missing_ready_reports'].values()))['since'], 100)

    def test_once_survives_restart_disappearance_and_receipt_expiry(self):
        self.cycle(0)
        self.cycle(900)
        self.c.pop('_completed_idle_launches', None)
        self.c.pop('_verified_ready_handoffs', None)
        self.s['inventory']['builders'] = []
        self.cycle(901)
        self.s['inventory']['builders'] = [self.builder]
        self.cycle(8 * 86400)
        self.cycle(9 * 86400)
        self.assertEqual(len(self.fallback_calls()), 1)

    def test_ready_receipt_is_reread_despite_positive_cache(self):
        self.cycle(0)
        self.attempt['ready'] = {'message_id': 'native-message', 'recorded': False}
        self.save_attempt()
        self.cycle(900)
        self.assertEqual(self.fallback_calls(), [])

    def test_ready_without_message_id_does_not_prove_delivery(self):
        self.attempt['ready'] = {'recorded': True, 'next_ref': 'TASK-38'}
        self.save_attempt()
        self.cycle(0)
        self.cycle(900)
        self.assertEqual(len(self.fallback_calls()), 1)

    def test_no_deliver_persists_single_pending_identity_until_retry(self):
        self.cycle(0)
        with patch.object(supervisor.time, 'time', return_value=900):
            _, report = supervisor.cycle(self.c, deliver=False)
        self.assertEqual(report['pending'], 1)
        self.assertEqual(self.fallback_calls(), [])
        key = state.read(self.c, 'supervisor')['pending'][0]['key']
        self.c.pop('_verified_ready_handoffs', None)
        self.cycle(901)
        self.cycle(902)
        self.assertEqual([event['key'] for event, _ in self.fallback_calls()], [key])

    def test_failed_enqueue_retries_same_event(self):
        self.cycle(0)
        with patch.object(supervisor, 'enqueue', side_effect=CommandError('offline')):
            _, report = self.cycle(900)
        self.assertEqual(report['pending'], 1)
        key = state.read(self.c, 'supervisor')['pending'][0]['key']
        self.cycle(901)
        self.assertEqual([event['key'] for event, _ in self.fallback_calls()], [key])

    def test_pending_is_discarded_if_ready_arrives_or_launch_replaced(self):
        for replacement in (False, True):
            with self.subTest(replacement=replacement):
                state.write(self.c, 'supervisor', {'github': {}, 'pending': [], 'sent': {},
                                                  'active_alerts': []})
                state.write(self.c, 'launches', {'/slot': self.launch})
                self.attempt.pop('ready', None)
                self.save_attempt()
                self.cycle(0)
                with patch.object(supervisor.time, 'time', return_value=900):
                    supervisor.cycle(self.c, deliver=False)
                if replacement:
                    state.write(self.c, 'launches', {'/slot': {**self.launch, 'id': 'replacement'}})
                else:
                    self.attempt['ready'] = {'message_id': 'native-message'}
                    self.save_attempt()
                self.cycle(901)
                self.assertEqual(self.fallback_calls(), [])
                self.assertFalse(any(event.get('missing_ready') for event in
                                     state.read(self.c, 'supervisor')['pending']))

    def test_done_without_handoff_never_starts_timer(self):
        self.proof.return_value = {'handoff': None}
        self.proof.side_effect = None
        self.cycle(0)
        self.cycle(900)
        self.assertEqual(self.fallback_calls(), [])
        self.assertEqual(state.read(self.c, 'supervisor')['missing_ready_reports'], {})
        self.assertEqual(self.urgent_calls(), [])

    def test_same_ref_handoff_can_trigger_missing_ready_fallback(self):
        self.attempt['result'] = 'Published. Next TASK-37 handoff: implement the next piece.'
        self.save_attempt()
        self.proof.side_effect = None
        self.proof.return_value = {'handoff': 'same-ref-handoff'}
        self.cycle(0)
        self.cycle(900)
        calls = self.fallback_calls()
        self.assertEqual(len(calls), 1)
        self.assertIn('handoff to TASK-37', calls[0][0]['body'])

    def test_unknown_handoff_keeps_idle_alert_and_no_fallback(self):
        self.item['fields']['status'] = 'in-progress'
        self.proof.side_effect = CommandError('offline')
        self.cycle(0)
        self.cycle(900)
        self.assertEqual(self.fallback_calls(), [])
        self.assertEqual([e['subject'] for e, _ in self.urgent_calls()],
                         ['[urgent] Builder idle: TASK-37'])

    def test_unsettled_attempt_does_not_start_fallback_timer(self):
        self.attempt['settled'] = False
        self.save_attempt()
        self.cycle(0)
        self.cycle(900)
        self.assertEqual(self.fallback_calls(), [])
        self.assertEqual([e['subject'] for e, _ in self.urgent_calls()],
                         ['[urgent] Builder idle: TASK-37'])

    def test_replacement_launch_earns_its_own_fallback(self):
        self.cycle(0)
        self.cycle(900)
        replacement = {**self.launch, 'id': 'replacement'}
        state.write(self.c, 'launches', {'/slot': replacement})
        state.write(self.c, 'threads-TASK-37',
                    {'TASK-37': {'id': 'thread', 'attempts': {'replacement': self.attempt}}})
        self.cycle(901)
        self.cycle(1801)
        events = [event for event, _ in self.fallback_calls()]
        self.assertEqual(len(events), 2)
        self.assertNotEqual(events[0]['key'], events[1]['key'])
    def test_reopened_attempt_restarts_ready_timer_and_invalidates_pending_report(self):
        self.cycle(0)
        with patch.object(supervisor.time, 'time', return_value=900):
            supervisor.cycle(self.c, deliver=False)
        self.attempt.update(attempt_id='attempt/continuation', settled=False)
        self.save_attempt()
        self.cycle(901)
        self.assertEqual(self.fallback_calls(), [])
        self.attempt.update(settled=True, settled_at=1000, result='Continued. Next TASK-38.')
        self.save_attempt()
        self.cycle(1000)
        self.cycle(1899)
        self.assertEqual(self.fallback_calls(), [])
        self.cycle(1900)
        self.assertEqual(len(self.fallback_calls()), 1)


    def test_pending_unknown_attempt_is_retained_without_delivery(self):
        self.cycle(0)
        with patch.object(supervisor.time, 'time', return_value=900):
            supervisor.cycle(self.c, deliver=False)
        (Path(self.c['_state']) / 'threads-TASK-37.json').write_text('{')
        self.cycle(901)
        self.assertEqual(self.fallback_calls(), [])
        self.assertTrue(any(event.get('missing_ready') for event in
                            state.read(self.c, 'supervisor')['pending']))
        self.save_attempt()
        self.cycle(902)
        self.assertEqual(len(self.fallback_calls()), 1)


class LaneFreeReportTests(unittest.TestCase):
    enqueue = UrgentRelayTests.enqueue
    cycle = UrgentRelayTests.cycle
    urgent_calls = UrgentRelayTests.urgent_calls
    save_attempt = CompletedIdleTests.save_attempt
    pad = CompletedIdleTests.pad

    def setUp(self):
        CompletedIdleTests.setUp(self)
        self.s.pop('github')
        self.builder['ui_state'] = 'idle'
        from fleet import restart
        self.finished_completion = restart._finished_completion
        proof = patch.object(restart, '_finished_completion', return_value={'pr': 'merged'})
        self.proof = proof.start()
        self.addCleanup(proof.stop)

    def lane_calls(self):
        return [(event, recipient) for event, recipient in self.calls if event.get('lane_free')]

    def queue(self):
        with patch.object(supervisor.time, 'time', return_value=100):
            supervisor.cycle(self.c, deliver=False)

    def test_once_per_launch_independent_of_sent_expiry_and_no_generic_idle(self):
        self.cycle(100)
        self.cycle(8 * 86400)
        self.cycle(9 * 86400)
        self.assertEqual(len(self.calls), 1)
        event, recipient = self.lane_calls()[0]
        self.assertEqual(event['type'], 'question')
        self.assertEqual(event['subject'], 'Lane free: /slot finished TASK-37; needs next task')
        self.assertEqual(recipient, 'run:r')
        from fleet.mailbox import classify
        rows, counts = classify([{'type': 'question', 'subject': event['subject'],
                                 'body': '[fleet owner/project] ' + event['body'],
                                 'from_handle': 'main'}], 'main')
        self.assertEqual(rows[0]['classification'], 'builder_decision_request')
        self.assertEqual(counts['builder_decision_request'], 1)

    def test_supported_shell_also_qualifies(self):
        self.builder.update(ui_state='unknown', shell_ready=True, flags=[])
        self.cycle(100)
        self.assertEqual(len(self.lane_calls()), 1)

    def test_unsettled_blocked_stalled_or_unknown_idle_never_qualify(self):
        for change in ({'ui_state': 'unknown'}, {'connected': False},
                       {'flags': ['idle', 'stalled']}, {'flags': ['idle', 'provider_stalled']},
                       {'flags': ['idle', 'blocked']}):
            with self.subTest(change=change):
                builder = {**self.builder, **change}
                self.assertIsNone(supervisor._lane_free_candidate(self.c, builder))
        self.attempt['settled'] = False
        self.save_attempt()
        self.cycle(100)
        self.assertEqual(self.lane_calls(), [])

    def test_unknown_completion_retains_generic_idle_fallback(self):
        self.item['fields']['status'] = 'in-progress'
        self.proof.side_effect = CommandError('offline')
        self.cycle(100)
        self.assertEqual(self.lane_calls(), [])
        self.assertEqual([event['subject'] for event, _ in self.urgent_calls()],
                         ['[urgent] Builder idle: TASK-37'])

    def test_ready_and_needs_next_receipts_suppress_before_and_after_queue(self):
        for queued in (False, True):
            for report in ('ready', 'needs_next', 'global'):
                with self.subTest(queued=queued, report=report):
                    state.write(self.c, 'supervisor', {'github': {}, 'pending': [],
                                                     'sent': {}, 'active_alerts': []})
                    state.write(self.c, 'needs-next', {})
                    self.attempt.pop('ready', None)
                    self.attempt.pop('needs_next', None)
                    self.save_attempt()
                    if queued:
                        self.queue()
                    if report == 'global':
                        state.write(self.c, 'needs-next', {'attempt': {'sending': True}})
                    else:
                        self.attempt[report] = {'message_id': 'native'}
                        self.save_attempt()
                    self.cycle(101)
                    self.assertEqual(self.lane_calls(), [])
                    self.assertEqual(state.read(self.c, 'supervisor')['pending'], [])

    def test_replacement_invalidates_pending_and_earns_own_report(self):
        self.queue()
        replacement = {**self.launch, 'id': 'replacement'}
        state.write(self.c, 'launches', {'/slot': replacement})
        self.cycle(101)
        self.assertEqual(self.lane_calls(), [])
        state.write(self.c, 'threads-TASK-37',
                    {'TASK-37': {'id': 'thread', 'attempts': {'replacement': self.attempt}}})
        self.cycle(102)
        self.assertEqual(len(self.lane_calls()), 1)
        self.assertEqual(self.lane_calls()[0][0]['lane_free']['id'], 'replacement')

    def test_pending_does_not_deliver_while_stalled_and_resumes_same_event(self):
        self.queue()
        key = state.read(self.c, 'supervisor')['pending'][0]['key']
        self.builder['flags'] = ['idle', 'stalled']
        self.cycle(101)
        self.assertEqual(self.lane_calls(), [])
        self.builder['flags'] = ['idle']
        self.cycle(102)
        self.assertEqual([event['key'] for event, _ in self.lane_calls()], [key])

    def test_deferred_lane_free_survives_reopened_attempt_until_settlement(self):
        self.queue()
        key = state.read(self.c, 'supervisor')['pending'][0]['key']
        self.attempt.update(attempt_id='attempt/continuation', settled=False)
        self.save_attempt()
        self.cycle(101)
        self.assertEqual(self.lane_calls(), [])
        self.attempt.update(settled=True, result='continuation complete')
        self.save_attempt()
        self.cycle(102)
        self.cycle(103)
        self.assertEqual([e['key'] for e, _ in self.lane_calls()], [key])
        self.assertEqual(self.lane_calls()[0][0]['lane_free']['attempt_id'], 'attempt/continuation')

    def test_lane_free_replaces_old_missing_ready_fallback(self):
        self.queue()
        ledger = state.read(self.c, 'supervisor')
        identity = ledger['pending'][0]['lane_free']
        ledger['pending'].insert(0, {'key': 'missing_ready:old', 'type': 'status',
                                     'subject': 'old fallback', 'body': 'old',
                                     'missing_ready': identity, 'branch': None})
        state.write(self.c, 'supervisor', ledger)
        self.cycle(1000)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(self.lane_calls()), 1)

    def test_no_pr_lane_free_checks_pad_again_after_completion(self):
        self.launch['worktree'] = {'path': '/slot'}
        state.write(self.c, 'launches', {'/slot': self.launch})
        self.attempt.update(settled_at=self.launch['at'] + 1, result='No-PR: Investigation complete')
        self.save_attempt()

        def complete_then_reopen(*args):
            proof = self.finished_completion(*args)
            self.item['fields']['status'] = 'in-progress'
            return proof

        self.proof.side_effect = complete_then_reopen
        _, report = self.cycle(100)
        self.assertEqual(self.lane_calls(), [])
        self.assertEqual(report['lane_free_skipped'],
                         [{'ref': 'TASK-37', 'reason': 'pad_not_done'}])
        self.assertEqual(state.read(self.c, 'supervisor')['pending'], [])
        self.assertEqual(state.read(self.c, 'needs-next', {}), {})

        self.item['fields']['status'] = 'done'
        self.proof.side_effect = self.finished_completion
        self.cycle(101)
        self.assertEqual(len(self.lane_calls()), 1)

    def test_merge_completion_does_not_require_pad_done(self):
        self.item['fields']['status'] = 'in-progress'
        self.cycle(100)
        self.assertEqual(len(self.lane_calls()), 1)

    def test_explicit_successful_park_receipt_counts_without_merge(self):
        self.item['fields']['status'] = 'in-progress'
        self.c['builder'] = {'slots': ['/slot']}
        self.launch['worktree'] = {'path': '/slot'}
        state.write(self.c, 'launches', {'/slot': self.launch})
        at = self.launch['at'] + 1
        self.attempt.update(settled_at=at, result='PARKED pushed WIP', branch='task-37-wip')
        self.save_attempt()
        receipt = {'launch_id': 'attempt', 'ref': 'TASK-37', 'slot': '/slot',
                   'terminal': 'builder', 'terminal_incarnation_id': 'incarnation',
                   'head': 'a' * 40, 'branch': 'task-37-wip', 'resume_note': 'note',
                   'at': at, 'message_id': 'park-message', 'recorded': True,
                   'attempt': 'attempt', 'body': self.attempt['result']}
        state.write(self.c, 'parks', {'attempt': receipt})
        self.proof.side_effect = self.finished_completion
        self.cycle(100)
        self.assertEqual(len(self.lane_calls()), 1)
        self.assertEqual(self.lane_calls()[0][0]['type'], 'question')


class UrgentConfigAndDeliveryTests(unittest.TestCase):
    def test_native_type_is_question_only_for_explicit_urgent_events(self):
        c = {'coordinator': {'terminal': 'main', 'run': 'r'}, 'repo': 'owner/project'}
        event = {'key': 'health:w:wrong_model', 'subject': 'Wrong model', 'body': 'detail'}
        with patch.object(supervisor, 'orca') as send:
            supervisor.enqueue(c, supervisor.urgent_event(c, event), 'run:r')
            argv = send.call_args.args
            self.assertEqual(argv[argv.index('--type') + 1], 'question')
            self.assertEqual(argv[argv.index('--subject') + 1], '[urgent] Wrong model')
            supervisor.enqueue(c, event, 'run:r')
            argv = send.call_args.args
            self.assertEqual(argv[argv.index('--type') + 1], 'status')

    def test_existing_idle_threshold_is_strictly_exceeded(self):
        terminal = {'connected': True, 'lastOutputAt': 1000,
                    'projection': {'provider': {'model': 'provider/model'}}}
        for now, idle in [(2701, False), (2702, True)]:
            _, flags, _ = health.classify(terminal, '', None, 2700, now)
            self.assertEqual('idle' in flags, idle)

    def test_config_defaults_overrides_and_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'fleet.yml'
            c = {'version': 1, 'repo': 'owner/project', 'root': directory,
                 'orca_repo_id': 'repo', 'pad_workspace': 'workspace', 'orca': '/orca',
                 'builder': {'model': 'model', 'resolved_model': 'provider/model',
                             'rules_file': 'rules', 'slots': [directory]},
                 'coordinator': {'run': 'r', 'terminal': 'main'}}
            path.write_text(yaml.safe_dump(c))
            self.assertEqual(config.load(path)['urgent'],
                             {'events': list(config.URGENT_EVENTS), 'pr_stuck_minutes': 45,
                              'critical_path_stall_minutes': 60})
            for github in (None, [], {'parked_labels': 'parked'},
                           {'parked_labels': [None]}, {'parked_labels': [' ']}):
                c['github'] = github
                path.write_text(yaml.safe_dump(c))
                with self.subTest(github=github), self.assertRaisesRegex(ValueError, 'github'):
                    config.load(path)
            for labels in ([], ['parked'], ['on hold', 'paused']):
                c['github'] = {'parked_labels': labels}
                path.write_text(yaml.safe_dump(c))
                self.assertEqual(config.load(path)['github']['parked_labels'], labels)
            self.assertIs(config.load(path)['github']['relay_status_events'], False)
            for value in (True, False, 'true', 'false', 0, 1, None, [], {}):
                with self.subTest(relay_status_events=value):
                    c['github'] = {'relay_status_events': value}
                    path.write_text(yaml.safe_dump(c))
                    if isinstance(value, bool):
                        self.assertIs(config.load(path)['github']['relay_status_events'], value)
                    else:
                        with self.assertRaisesRegex(ValueError, 'github.relay_status_events'):
                            config.load(path)
            for value, expected in (
                    ({}, {'enabled': True, 'commits': 10, 'review_rounds': 6,
                          'max_finding': 15, 'diff_lines': 0}),
                    ({'enabled': False, 'commits': None, 'review_rounds': 0, 'diff_lines': 50},
                     {'enabled': False, 'commits': None, 'review_rounds': 0,
                      'max_finding': 15, 'diff_lines': 50})):
                c['github'] = {'pr_churn': value}
                path.write_text(yaml.safe_dump(c))
                self.assertEqual(config.load(path)['github']['pr_churn'], expected)
            for value in (None, [], {'enabled': 0}, {'commits': True}, {'max_finding': -1},
                          {'diff_lines': '30'}, {'review_rounds': 2.5}, {'typo': 1}):
                c['github'] = {'pr_churn': value}
                path.write_text(yaml.safe_dump(c))
                with self.subTest(churn=value), self.assertRaisesRegex(ValueError, 'github.pr_churn'):
                    config.load(path)
            c.pop('github')
            for urgent in [{'events': []}, {'events': ['wrong_model'], 'pr_stuck_minutes': 0.5,
                                            'critical_path_stall_minutes': 1.5}]:
                c['urgent'] = urgent
                path.write_text(yaml.safe_dump(c))
                loaded = config.load(path)['urgent']
                self.assertEqual(loaded['events'], urgent['events'])
                for key in ('pr_stuck_minutes', 'critical_path_stall_minutes'):
                    if key in urgent:
                        self.assertEqual(loaded[key], urgent[key])
            for urgent in [None, [], {'events': 'all'}, {'events': ['unknown']},
                           {'events': ['idle', 'idle']}, {'events': [None]},
                           *({key: x} for key in ('pr_stuck_minutes', 'critical_path_stall_minutes')
                             for x in [0, -1, True, '45', None, float('inf'), float('nan'), 10**309])]:
                with self.subTest(urgent=urgent):
                    c['urgent'] = urgent
                    path.write_text(yaml.safe_dump(c))
                    with self.assertRaisesRegex(ValueError, 'urgent'):
                        config.load(path)
            c.pop('urgent')
            for patterns in (None, '', '/scratch/*', [''], [' '], ['relative/*'], [None], [1]):
                c['coordinator']['expected_worktree_globs'] = patterns
                path.write_text(yaml.safe_dump(c))
                with self.subTest(patterns=patterns), self.assertRaisesRegex(
                        ValueError, 'coordinator.expected_worktree_globs'):
                    config.load(path)
            for patterns in ([], ['/scratch/TASK-*/wt*']):
                c['coordinator']['expected_worktree_globs'] = patterns
                path.write_text(yaml.safe_dump(c))
                self.assertEqual(config.load(path)['coordinator']['expected_worktree_globs'], patterns)
            for key in ('ready_report_minutes', 'stall_minutes', 'stall_after_ci_minutes'):
                for minutes in (0.5, 15):
                    c['builder'][key] = minutes
                    path.write_text(yaml.safe_dump(c))
                    self.assertEqual(config.load(path)['builder'][key], minutes)
                for minutes in (0, -1, True, '15', None, float('inf'), float('nan')):
                    with self.subTest(key=key, minutes=minutes):
                        c['builder'][key] = minutes
                        path.write_text(yaml.safe_dump(c))
                        with self.assertRaisesRegex(ValueError, 'builder.' + key):
                            config.load(path)
                c['builder'].pop(key)


if __name__ == '__main__':
    unittest.main()
