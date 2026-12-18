import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
import time
import yaml
from fleet import config, snapshot, state, supervisor, watcher
from fleet.commands import CommandError


def pr(state_name='open'):
    return {'number': 1, 'url': 'https://example/pr/1', 'branch': 'feature', 'head': 'sha',
            'state': state_name, 'checks': [], 'comments': [], 'reviews': []}


def sample(p):
    return {'version': 1, 'repo': 'owner/project', 'errors': [],
            'github': {'prs': [p], 'merge_group_runs': []},
            'inventory': {'errors': [], 'stray_worktrees': [], 'worktrees': [{'id': 'w', 'branch': 'feature'}],
                          'builders': [{'terminal': 'builder', 'worktree': 'w', 'connected': True, 'flags': []}]},
            'quota': {'known': True, 'may_start': True}, 'disk': {'low': False}}


class DeliveryTests(unittest.TestCase):
    def test_snapshot_completion_period_includes_collection_and_observed_spacing(self):
        with tempfile.TemporaryDirectory() as directory:
            c = {'_state': directory, 'repo': 'owner/project', 'interval_seconds': 60,
                 'hooks': {}, 'status': {'url': '', 'token_env': ''},
                 'coordinator': {}}
            current = sample(pr())
            current['generated_at'] = 900
            current['inventory']['builders'] = []
            for prior, expected in ((800, 200), (0, 160)):
                state.write(c, 'snapshot', {'collection': {
                    'finished_at': prior, 'period_seconds': 160}})
                with patch.object(supervisor.snapshot, 'collect', return_value=current), \
                        patch.object(supervisor.time, 'time', return_value=1000):
                    supervisor.cycle(c, deliver=False)
                timing = state.read(c, 'snapshot')['collection']
                self.assertEqual(timing['started_at'], 900)
                self.assertEqual(timing['finished_at'], 1000)
                self.assertEqual(timing['period_seconds'], expected)
                self.assertEqual(timing['expected_next_at'], 1000 + expected)

    def test_lane_free_reserves_before_unlocked_delivery_and_deduplicates(self):
        with tempfile.TemporaryDirectory() as directory:
            c = {'_state': directory, 'repo': 'owner/project',
                 'coordinator': {'terminal': 'main', 'run': 'run'}}
            identity = {'id': 'launch', 'slot': '/slot', 'ref': 'TASK-1',
                        'terminal': 'builder', 'terminal_incarnation_id': 'inc'}
            state.write(c, 'launches', {'/slot': identity})
            state.write(c, 'threads-TASK-1', {'TASK-1': {'id': 'thread', 'attempts': {
                'launch': {'slot': '/slot', 'terminal': 'builder',
                           'settled': True, 'result': 'Published'}}}})
            event = {'key': 'lane_free:launch', 'subject': 'Lane free', 'body': 'Done',
                     'lane_free': identity}
            def native(*args):
                with state.lock(c, 'launcher', operation='test native checkpoint'), state.lock(c, 'needs-next'):
                    self.assertEqual(state.read(c, 'needs-next')['launch']['status'], 'sending')
                return {'message': {'id': 'msg_notice'}}
            with patch.object(supervisor, 'orca', side_effect=native) as send:
                supervisor.enqueue(c, event, 'run:run')
                self.assertEqual(state.read(c, 'needs-next')['launch']['message_id'], 'msg_notice')
                self.assertTrue(supervisor.enqueue(c, event, 'run:run')['deduplicated'])
                self.assertEqual(send.call_count, 1)

    def test_lane_free_lost_reply_looks_up_once_and_keeps_inconclusive_send_fenced(self):
        for completed in (True, False):
            with self.subTest(completed=completed), tempfile.TemporaryDirectory() as directory:
                c = {'_state': directory, 'repo': 'owner/project',
                     'coordinator': {'terminal': 'main', 'run': 'run'}}
                identity = {'id': 'launch', 'slot': '/slot', 'ref': 'TASK-1',
                            'terminal': 'builder', 'terminal_incarnation_id': 'inc'}
                state.write(c, 'launches', {'/slot': identity})
                state.write(c, 'threads-TASK-1', {'TASK-1': {'id': 'thread', 'attempts': {
                    'launch': {'slot': '/slot', 'terminal': 'builder',
                               'settled': True, 'result': 'Published'}}}})
                event = {'key': 'lane_free:launch', 'subject': 'Lane free', 'body': 'Done',
                         'lane_free': identity}
                def native(_, group, verb, *args):
                    self.assertEqual(group, 'orchestration')
                    with state.lock(c, 'launcher'), state.lock(c, 'needs-next'):
                        notice = state.read(c, 'needs-next')['launch']
                        self.assertEqual(notice['status'], 'sending')
                        if verb == 'send':
                            self.assertNotIn('--retry-request', args)
                            raise CommandError('lost reply', ambiguous_request_id='native-id')
                        self.assertEqual((verb, args), ('request-show', ('--request', 'native-id')))
                        self.assertEqual(notice['request_id'], 'native-id')
                        if completed:
                            return {'requestId': 'native-id', 'state': 'completed', 'method': 'orchestration.send',
                                    'receipt': {'message': {'id': 'msg_notice'}}}
                        return {'requestId': 'native-id', 'state': 'absent'}

                with patch.object(supervisor, 'orca', side_effect=native) as transport:
                    if completed:
                        supervisor.enqueue(c, event, 'run:run')
                        self.assertEqual(state.read(c, 'needs-next')['launch']['message_id'], 'msg_notice')
                        self.assertTrue(supervisor.enqueue(c, event, 'run:run')['deduplicated'])
                    else:
                        with self.assertRaisesRegex(CommandError, 'lost reply'):
                            supervisor.enqueue(c, event, 'run:run')
                        with self.assertRaisesRegex(ValueError, 'ambiguous lane-free send'):
                            supervisor.enqueue(c, event, 'run:run')
                    self.assertEqual([call.args[2] for call in transport.call_args_list],
                                     ['send', 'request-show'])

    def test_known_lane_receipt_survives_launcher_or_report_contention(self):
        for held in ('launcher', 'needs-next'):
            with self.subTest(held=held), tempfile.TemporaryDirectory() as directory:
                c = {'_state': directory, 'repo': 'owner/project', 'hooks': {},
                     'status': {'url': '', 'token_env': ''}, 'builder': {'max': 0},
                     'coordinator': {'terminal': 'main', 'run': 'run'}}
                identity = {'id': 'launch', 'slot': '/slot', 'ref': 'TASK-1',
                            'terminal': 'builder', 'terminal_incarnation_id': 'inc'}
                state.write(c, 'launches', {'/slot': identity})
                state.write(c, 'threads-TASK-1', {'TASK-1': {'id': 'thread', 'attempts': {
                    'launch': {'slot': '/slot', 'terminal': 'builder',
                               'settled': True, 'result': 'Published'}}}})
                event = {'key': 'lane_free:launch', 'subject': 'Lane free', 'body': 'Done',
                         'lane_free': identity}
                lease = state.lock(c, held)
                def native(*args):
                    lease.__enter__()
                    return {'message': {'id': 'msg_known'}}
                try:
                    with patch.object(supervisor, 'orca', side_effect=native) as send:
                        supervisor.enqueue(c, event, 'run:run')
                        if held == 'needs-next':
                            saved = state.read(c, 'supervisor')['pending_receipts']['launch']
                            self.assertEqual(saved['message_id'], 'msg_known')
                        else:
                            self.assertEqual(state.read(c, 'needs-next')['launch']['message_id'], 'msg_known')
                        self.assertEqual(send.call_count, 1)
                finally:
                    lease.__exit__(None, None, None)
                if held == 'needs-next':
                    snapshot = sample(pr())
                    snapshot['inventory']['builders'] = []
                    with patch.object(supervisor.snapshot, 'collect', return_value=snapshot), patch.object(
                            supervisor, 'orca', side_effect=AssertionError('must not resend')):
                        supervisor.cycle(c)
                    self.assertEqual(state.read(c, 'supervisor')['pending_receipts'], {})
                self.assertEqual(state.read(c, 'needs-next')['launch']['message_id'], 'msg_known')
                with patch.object(supervisor, 'orca', side_effect=AssertionError('must not resend')):
                    self.assertTrue(supervisor.enqueue(c, event, 'run:run')['deduplicated'])

    def test_alert_recovery_allows_a_new_warning(self):
        with tempfile.TemporaryDirectory() as directory:
            c = {'_state': directory, 'coordinator': {'run': 'r'}, 'hooks': {}, 'status': {'url': '', 'token_env': ''}}
            s = sample(pr())
            s['inventory']['builders'] = []
            calls = []
            with patch.object(supervisor.snapshot, 'collect', return_value=s), patch.object(supervisor, 'enqueue', side_effect=lambda c, e, r: calls.append(e['subject'])):
                s['quota'] = {'known': True, 'may_start': False, 'reason': 'reserve'}
                supervisor.cycle(c)
                supervisor.cycle(c)
                s['quota'] = {'known': True, 'may_start': True}
                supervisor.cycle(c)
                s['quota'] = {'known': True, 'may_start': False, 'reason': 'reserve'}
                supervisor.cycle(c)
            self.assertEqual([subject for subject in calls if subject == 'Fleet quota reserve: new builders withheld'],
                             ['Fleet quota reserve: new builders withheld'] * 2)

    def test_alert_content_change_notifies_without_repeating_identical_content(self):
        with tempfile.TemporaryDirectory() as directory:
            c = {'_state': directory, 'coordinator': {'run': 'r'}, 'hooks': {}, 'status': {'url': '', 'token_env': ''}}
            s = sample(pr())
            s['disk'] = {'low': True, 'available': 10}
            calls = []
            with patch.object(supervisor.snapshot, 'collect', return_value=s), patch.object(supervisor, 'enqueue', side_effect=lambda c, e, r: calls.append(e['body'])):
                supervisor.cycle(c)
                supervisor.cycle(c)
                s['disk']['available'] = 5
                supervisor.cycle(c)
                supervisor.cycle(c)
                s['disk']['low'] = False
                supervisor.cycle(c)
                s['disk']['low'] = True
                supervisor.cycle(c)
            self.assertEqual(len(calls), 3)
            self.assertNotEqual(calls[0], calls[1])
            self.assertEqual(calls[1], calls[2])

    def test_pr_transitions_stay_visible_to_watch_and_snapshot_consumers(self):
        with tempfile.TemporaryDirectory() as directory:
            c = {'_state': directory, 'repo': 'owner/project', 'hooks': {},
                 'coordinator': {'run': 'r', 'terminal': 'main'},
                 'status': {'url': '', 'token_env': ''}}
            before = sample({**pr(), 'merge_state': 'CLEAN'})
            changed = sample({**pr(), 'head': 'new', 'merge_state': 'BLOCKED',
                              'checks': [{'name': 'CI', 'status': 'in_progress'}],
                              'comments': [{'id': 1}], 'reviews': [{'id': 2}]})
            for observation in (before, changed):
                observation['generated_at'] = time.time()
                observation['github']['repo_id'] = 1234
            with patch.object(supervisor.snapshot, 'collect',
                              side_effect=[before, changed]), \
                    patch.object(supervisor, 'orca', return_value={}) as native, \
                    patch.object(supervisor, 'push', return_value={}) as push:
                supervisor.cycle(c)
                with patch.object(watcher, 'gh', return_value={'id': 1234}), \
                        patch.object(watcher, 'time', wraps=time) as clock:
                    clock.monotonic.side_effect = (0, 0, 0, 0, 0, 1)
                    clock.sleep.side_effect = lambda _: supervisor.cycle(c)
                    watched = watcher.watch(c, 1, timeout=1, interval=0, terminal='builder')
                native.assert_not_called()
                self.assertEqual(push.call_args.args[1]['github'], changed['github'])
                self.assertEqual(state.read(c, 'snapshot')['github'], changed['github'])
                self.assertEqual([e['subject'] for e in watched['events']],
                                 ['PR #1 ' + detail for detail in (
                                     'head changed: open', 'merge_state changed: open',
                                     'checks changed: pending', 'comments changed: open',
                                     'reviews changed: open')])

    def test_upgrade_drops_only_retired_retries_during_github_outage(self):
        with tempfile.TemporaryDirectory() as directory:
            c = {'_state': directory, 'coordinator': {'run': 'r'}, 'hooks': {'event': ['hook']},
                 'root': directory, 'status': {'url': '', 'token_env': ''}}
            current = sample(pr())
            del current['github']
            only_supported = 'health:w:wrong_model:100'
            keys = ('pr:1:checks:relay:10', 'group:42:failure:1:relay:10',
                    'group:43:cancelled:superseded', 'github-budget:1000',
                    'pr_stuck:1:100', only_supported)
            state.write(c, 'supervisor', {
                'github': {}, 'active_alerts': {},
                'pending': [{'key': key, 'pr': 1} for key in keys], 'sent': {},
            })
            with patch.object(supervisor.snapshot, 'collect', return_value=current), \
                    patch.object(supervisor, 'enqueue', return_value={}) as enqueue, \
                    patch.object(supervisor, 'run') as hook:
                _, observed = supervisor.cycle(c, deliver=False)
                enqueue.assert_not_called()
                hook.assert_not_called()
                self.assertEqual(observed['pending'], 1)
                _, delivered = supervisor.cycle(c)
            self.assertEqual([(event['key'], recipient) for _, event, recipient in
                              (call.args for call in enqueue.call_args_list)],
                             [(only_supported, 'run:r')])
            hook.assert_called_once_with(['hook'], directory)
            self.assertEqual(delivered['pending'], 0)

    def test_retired_park_retries_cannot_resume_partial_delivery(self):
        with tempfile.TemporaryDirectory() as directory:
            c = {'_state': directory, 'coordinator': {'run': 'r'}, 'hooks': {},
                 'status': {'url': '', 'token_env': ''}}
            current = sample(pr())
            current['inventory']['builders'] = []
            key = 'quota:12345:launch'
            active = {'key': key, 'status': 'requested'}
            history = {'active': active, 'parked': [], 'reconciliations': {}}
            receipt = {'at': time.time(), 'receipt': {'message': {'id': 'native-id'}}}
            receipt_key = supervisor.digest([key, 'builder'])
            requests = {'receipt-id': {'park_key': key, 'launch_id': 'launch'}}
            state.write(c, 'park-reconciliations', requests)
            state.write(c, 'supervisor', {
                'github': {}, 'active_alerts': {}, 'governor': history,
                'sent': {receipt_key: receipt},
                'pending': [
                    {'key': key, 'park': key, 'recipients': ['builder', 'run:r', 'pad:TASK-1']},
                    {'key': key + ':timeout'},
                    {'key': 'quota:12345:recovery'},
                    {'key': 'park-reconciliation:receipt-id'},
                    {'key': 'quota:reserve: ordinary health alert'},
                ],
            })
            with patch.object(supervisor.snapshot, 'collect', return_value=current), \
                    patch.object(supervisor, 'enqueue', return_value={}) as enqueue:
                saved, report = supervisor.cycle(c)
            self.assertEqual([(event['key'], recipient) for _, event, recipient in
                              (call.args for call in enqueue.call_args_list)],
                             [('quota:reserve: ordinary health alert', 'run:r')])
            self.assertEqual(report['pending'], 0)
            self.assertNotIn('governor', saved)
            ledger = state.read(c, 'supervisor')
            self.assertEqual(ledger['governor'], history)
            self.assertEqual(ledger['sent'][receipt_key], receipt)
            self.assertEqual(state.read(c, 'park-reconciliations'), requests)

    def test_drill_cannot_override_real_launch_gate(self):
        with tempfile.TemporaryDirectory() as directory:
            c = {'_state': directory, '_drill_usage_file': 'fixture', 'builder': {'max': 3}}
            s = sample(pr())
            s['real_quota'] = {'may_start': False, 'reason': 'usage unavailable or stale'}
            admission = snapshot.may_start(c, s)
            self.assertFalse(admission['may_start'])
            self.assertIn('real quota: usage unavailable or stale', admission['reasons'])


class StartupAlertTests(unittest.TestCase):
    def test_in_progress_preparation_graces_observation_before_final_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            c = {'_state': directory}
            preparation = {'slot': '/lane', 'ref': 'TASK-1', 'stage': 'launch-attempted',
                           'started_at': 1000, 'at': 1039}
            state.write(c, 'launch-preparations', {'/lane': preparation})
            s = sample(pr())
            b = s['inventory']['builders'][0]
            b.update(path='/lane', model=None, task='TASK-1', title='builder',
                     flags=['model_unknown', 'progress_unknown', 'disconnected', 'wrong_model'])
            s['generated_at'] = 1040
            # The receipt can still be absent, or published 0.35s after collection.
            for receipt_at in (None, 1040.35):
                with self.subTest(receipt_at=receipt_at):
                    b['launch_at'] = receipt_at
                    events = supervisor.alerts(s, c)
                    self.assertEqual([e['subject'] for e in events],
                                     ['Builder disconnected: TASK-1', 'Builder wrong_model: TASK-1'])
            self.assertEqual(b['flags'],
                             ['model_unknown', 'progress_unknown', 'disconnected', 'wrong_model'])

    def test_preparation_grace_uses_start_time_and_exact_boundary(self):
        with tempfile.TemporaryDirectory() as directory:
            c = {'_state': directory}
            state.write(c, 'launch-preparations', {'/lane': {
                'slot': '/lane', 'ref': 'TASK-1', 'stage': 'launch-attempted',
                'started_at': 1000, 'at': 1119}})
            s = sample(pr())
            s['inventory']['builders'][0].update(
                path='/lane', model=None, task='TASK-1', title='builder',
                flags=['model_unknown', 'progress_unknown'])
            for observed, graced in ((999.99, False), (1000, True), (1119.99, True),
                                     (1120, False), (1120.01, False)):
                with self.subTest(observed=observed):
                    s['generated_at'] = observed
                    self.assertEqual(len(supervisor.alerts(s, c)), 0 if graced else 2)
            # Once published, the existing receipt grace has its own unchanged anchor.
            s['generated_at'] = 1130
            s['inventory']['builders'][0]['launch_at'] = 1040.35
            self.assertEqual(supervisor.alerts(s, c), [])

    def test_missing_stale_mismatched_or_invalid_preparation_never_graces(self):
        with tempfile.TemporaryDirectory() as directory:
            c = {'_state': directory}
            s = sample(pr())
            s['generated_at'] = 1040
            s['inventory']['builders'][0].update(
                path='/lane', model=None, task='TASK-1', title='builder',
                flags=['model_unknown', 'progress_unknown'])
            proof = {'slot': '/lane', 'ref': 'TASK-1', 'stage': 'launch-attempted',
                     'started_at': 1000}
            records = [
                {}, {'/other': proof}, {'/lane': dict(proof, slot='/other')},
                {'/lane': dict(proof, ref='TASK-2')},
                {'/lane': dict(proof, stage='prepared')},
                {'/lane': dict(proof, stage='launched')},
                {'/lane': dict(proof, failure='CommandError')},
                {'/lane': None}, None,
            ]
            records.extend({'/lane': dict(proof, started_at=value)} for value in (
                None, True, '1000', 0, float('nan'), float('inf'), 1041, 920))
            for record in records:
                with self.subTest(record=record):
                    state.write(c, 'launch-preparations', record)
                    self.assertEqual([e['subject'] for e in supervisor.alerts(s, c)],
                                     ['Builder model_unknown: TASK-1',
                                      'Builder progress_unknown: TASK-1'])
            state.write(c, 'launch-preparations', {'/lane': proof})
            for task in (None, '', 'unknown', 'TASK-2'):
                with self.subTest(task=task):
                    s['inventory']['builders'][0]['task'] = task
                    self.assertEqual(len(supervisor.alerts(s, c)), 2)
            s['inventory']['builders'][0]['task'] = 'TASK-1'
            with patch.object(supervisor.state, 'read', side_effect=OSError('unreadable')):
                self.assertEqual(len(supervisor.alerts(s, c)), 2)

    def test_receipt_grace_expires_without_hiding_other_health_failures(self):
        s = sample(pr())
        b = s['inventory']['builders'][0]
        b.update(path='/lane', model=None, task='TASK-1', title='builder',
                 incarnation_id='inc', launch_at=1000,
                 flags=['model_unknown', 'progress_unknown', 'disconnected'])
        for observed, expected in ((1000, ['disconnected']),
                                   (1119.9, ['disconnected']),
                                   (1120, ['model_unknown', 'progress_unknown', 'disconnected'])):
            with self.subTest(observed=observed):
                s['generated_at'] = observed
                events = supervisor.alerts(s, {})
                self.assertEqual([e['subject'].split(':')[0] for e in events],
                                 ['Builder ' + flag for flag in expected])
        self.assertEqual(b['flags'], ['model_unknown', 'progress_unknown', 'disconnected'])

    def test_missing_invalid_or_future_receipt_never_grants_grace(self):
        s = sample(pr())
        b = s['inventory']['builders'][0]
        b.update(path='/lane', model=None, task='TASK-1', title='builder',
                 flags=['model_unknown', 'progress_unknown'])
        s['generated_at'] = 1000
        for launched in (None, True, '1000', 0, float('nan'), float('inf'), 1001):
            with self.subTest(launched=launched):
                b['launch_at'] = launched
                events = supervisor.alerts(s, {})
                self.assertEqual([e['subject'] for e in events],
                                 ['Builder model_unknown: TASK-1',
                                  'Builder progress_unknown: TASK-1'])

    def test_delayed_unknown_relay_retains_observation_time_without_realerting(self):
        s = sample(pr())
        b = s['inventory']['builders'][0]
        b.update(path='/lane', model=None, task='TASK-1', title='builder',
                 launch_id='launch', flags=['model_unknown', 'progress_unknown'])
        s['generated_at'] = 1000
        first = supervisor.alerts(s, {})
        s['generated_at'] = 2201
        later = supervisor.alerts(s, {})
        for old, new in zip(first, later):
            self.assertIn('observed at 1970-01-01T00:16:40+00:00', old['body'])
            self.assertIn('observed at 1970-01-01T00:36:41+00:00', new['body'])
            self.assertEqual(supervisor.event_signature(old), supervisor.event_signature(new))
        b['launch_id'] = 'replacement'
        replacement = supervisor.alerts(s, {})
        for old, new in zip(later, replacement):
            self.assertNotEqual(supervisor.event_signature(old), supervisor.event_signature(new))


class CollectionAlertTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.c = {'_state': directory.name, 'coordinator': {'run': 'r'},
                  'hooks': {}, 'status': {'url': '', 'token_env': ''}}
        self.s = sample(pr())
        self.s['inventory']['builders'] = []
        self.calls = []
        collect = patch.object(supervisor.snapshot, 'collect', return_value=self.s)
        collect.start()
        self.addCleanup(collect.stop)
        enqueue = patch.object(supervisor, 'enqueue',
                               side_effect=lambda c, event, recipient: self.calls.append(event))
        enqueue.start()
        self.addCleanup(enqueue.stop)

    def test_two_failures_persist_and_relay_latest_reason_once(self):
        for key in ('github', 'inventory', 'coordinator', 'disk', 'quota'):
            with self.subTest(key=key):
                state.write(self.c, 'supervisor', {
                    'github': {}, 'pending': [], 'sent': {}, 'active_alerts': {}})
                self.calls.clear()
                label = key + ' collection unavailable'
                self.s['errors'] = [label]
                self.s['error_details'] = {label: 'CommandError: first failure'}
                supervisor.cycle(self.c)
                self.assertEqual(self.calls, [])
                self.assertEqual(state.read(self.c, 'supervisor')['collection_failure_streaks'],
                                 {label: 1})
                self.s['error_details'][label] = 'CommandError: latest failure'
                supervisor.cycle(self.c)
                supervisor.cycle(self.c)
                self.assertEqual([e['body'] for e in self.calls],
                                 [label + ': CommandError: latest failure'])

    def test_recovery_and_different_key_break_consecutive_failures(self):
        for errors in (['github collection unavailable'], [],
                       ['github collection unavailable'], ['disk collection unavailable']):
            self.s['errors'] = errors
            supervisor.cycle(self.c)
        self.assertEqual(self.calls, [])
        self.s['errors'] = ['disk collection unavailable']
        supervisor.cycle(self.c)
        self.assertEqual([e['body'] for e in self.calls], ['disk collection unavailable'])



class QuotaAlertTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.c = {'_state': directory.name, 'coordinator': {'run': 'r'}, 'hooks': {},
                  'status': {'url': '', 'token_env': ''}, 'builder': {'max': 3}}
        self.s = sample(pr())
        self.s['quota'] = {'known': False, 'may_start': False, 'reason': 'usage unavailable or stale'}
        self.calls = []
        self.collect = patch.object(supervisor.snapshot, 'collect', return_value=self.s)
        self.collect.start()
        self.addCleanup(self.collect.stop)
        enqueue = patch.object(supervisor, 'enqueue',
                               side_effect=lambda c, event, recipient: self.calls.append(event))
        enqueue.start()
        self.addCleanup(enqueue.stop)

    def test_transient_unknown_withholds_starts_without_alerting(self):
        supervisor.cycle(self.c)
        self.assertFalse(supervisor.snapshot.may_start(self.c, self.s)['may_start'])
        self.assertEqual(self.calls, [])
        self.assertEqual(state.read(self.c, 'supervisor')['quota_unknown_cycles'], 1)
        self.s['quota'] = {'known': True, 'may_start': True}
        supervisor.cycle(self.c)
        self.assertEqual(self.calls, [])
        self.assertEqual(state.read(self.c, 'supervisor')['quota_unknown_cycles'], 0)

    def test_default_threshold_persists_and_deduplicates(self):
        for _ in range(2):
            supervisor.cycle(self.c)
            self.assertEqual(self.calls, [])
        supervisor.cycle(self.c)
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(self.calls[0]['key'].startswith('quota:'))
        supervisor.cycle(self.c)
        self.assertEqual(len(self.calls), 1)

    def test_quota_retry_details_do_not_realert_during_one_unknown_episode(self):
        primary = self.s['quota']
        alternate = {'provider': 'alternate', **primary}
        self.s['quota_by_provider'] = {'primary': primary, 'alternate': alternate}
        for _ in range(3):
            supervisor.cycle(self.c)
        self.assertEqual(len(self.calls), 2)
        for reason in ('usage refresh backed off', 'usage unavailable or stale'):
            primary['reason'] = alternate['reason'] = reason
            supervisor.cycle(self.c)
        self.assertEqual(len(self.calls), 2)

    def test_recovery_resets_configurable_threshold_and_recurrence(self):
        self.c['quota'] = {'unknown_alert_cycles': 2}
        supervisor.cycle(self.c)
        self.s['quota'] = {'known': True, 'may_start': True}
        supervisor.cycle(self.c)
        self.s['quota'] = {'known': False, 'may_start': False, 'reason': 'unknown'}
        supervisor.cycle(self.c)
        self.assertEqual(self.calls, [])
        supervisor.cycle(self.c)
        self.assertEqual(len(self.calls), 1)
        self.s['quota'] = {'known': True, 'may_start': True}
        supervisor.cycle(self.c)
        self.s['quota'] = {'known': False, 'may_start': False, 'reason': 'unknown'}
        supervisor.cycle(self.c)
        self.assertEqual(len(self.calls), 1)
        supervisor.cycle(self.c)
        self.assertEqual(len(self.calls), 2)

    def test_known_reserve_alerts_immediately_and_resets_unknown_streak(self):
        self.s['inventory']['builders'] = []
        supervisor.cycle(self.c)
        self.s['quota'] = {'known': True, 'may_start': False, 'reason': 'reserve'}
        supervisor.cycle(self.c)
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(self.calls[0]['key'].startswith('quota:reserve:'))
        self.assertEqual(state.read(self.c, 'supervisor')['quota_unknown_cycles'], 0)

    def test_quota_collection_exception_uses_same_debounce(self):
        self.collect.stop()
        self.c.update(root=self.c['_state'], repo='owner/project',
                      quota={}, disk={'path': self.c['_state'], 'min_free_gb': 0})
        with patch.object(supervisor.snapshot.quota, 'collect', side_effect=CommandError('unavailable')), \
                patch.object(supervisor.snapshot.health, 'collect', return_value=self.s['inventory']), \
                patch.object(supervisor.snapshot.health, 'coordinator', return_value={
                    'terminal': 'main', 'state': 'up'}), \
                patch.object(supervisor.snapshot.github, 'collect', return_value=self.s['github']):
            for _ in range(2):
                s, _ = supervisor.cycle(self.c)
                self.assertIn('quota collection unavailable', s['errors'])
                self.assertFalse(supervisor.snapshot.may_start(self.c, s)['may_start'])
                self.assertEqual(self.calls, [])
            supervisor.cycle(self.c)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual({e['subject'] for e in self.calls},
                         {'Fleet collection error', 'Fleet quota reserve: new builders withheld'})

    def test_unrelated_errors_do_not_wait_for_quota_threshold(self):
        self.s['errors'] = ['github collection unavailable']
        self.s['inventory']['errors'] = ['terminal collection unavailable']
        supervisor.cycle(self.c)
        self.assertEqual([e['body'] for e in self.calls], ['terminal collection unavailable'])
        supervisor.cycle(self.c)
        self.assertEqual([e['body'] for e in self.calls],
                         ['terminal collection unavailable', 'github collection unavailable'])

    def test_threshold_one_alerts_on_first_unknown(self):
        self.c['quota'] = {'unknown_alert_cycles': 1}
        supervisor.cycle(self.c)
        self.assertEqual(len(self.calls), 1)


class WakeConfigTests(unittest.TestCase):
    def test_existing_wake_settings_keep_their_config_validation(self):
        for key, bad in [('wake', 'yes'), ('builder_wake', 'yes'), ('wake_after_seconds', 0),
                         ('wake_after_seconds', True), ('wake_cooldown_seconds', float('inf')),
                         ('wake_cooldown_seconds', -1), ('unwakeable_after_seconds', 0),
                         ('unwakeable_after_seconds', True),
                         ('unwakeable_after_seconds', float('nan'))]:
            with self.subTest(key=key, bad=bad), tempfile.TemporaryDirectory() as directory:
                candidate = yaml.safe_load(Path('fleet.example.yml').read_text())
                candidate['root'] = directory
                candidate['lane_log'] = 'log'
                candidate['coordinator'][key] = bad
                path = Path(directory) / 'config.yml'
                path.write_text(yaml.safe_dump(candidate))
                with self.assertRaisesRegex(ValueError, 'coordinator.' + key):
                    config.load(path)


class QuotaConfigTests(unittest.TestCase):
    def test_unknown_alert_cycles_default_and_positive_integer_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'fleet.yml'
            c = {'version': 1, 'repo': 'owner/project', 'root': directory, 'lane_log': 'log',
                 'orca_repo_id': 'repo', 'pad_workspace': 'workspace', 'orca': '/orca',
                 'builder': {'model': 'model', 'resolved_model': 'provider/model',
                             'rules_file': 'rules', 'slots': [str(Path(directory).resolve())]},
                 'coordinator': {'run': 'r', 'terminal': 'main'}}
            path.write_text(yaml.safe_dump(c))
            self.assertEqual(config.load(path)['quota']['unknown_alert_cycles'], 3)
            for value in (1, 5):
                c['quota'] = {'unknown_alert_cycles': value}
                path.write_text(yaml.safe_dump(c))
                self.assertEqual(config.load(path)['quota']['unknown_alert_cycles'], value)
            for value in (0, -1, True, False, 1.5, '3', None):
                with self.subTest(value=value):
                    c['quota'] = {'unknown_alert_cycles': value}
                    path.write_text(yaml.safe_dump(c))
                    with self.assertRaisesRegex(ValueError, 'unknown_alert_cycles'):
                        config.load(path)


if __name__ == '__main__':
    unittest.main()
