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

    def test_upgrade_recovers_historical_lane_free_receipt_without_sending(self):
        with tempfile.TemporaryDirectory() as directory:
            c = {'_state': directory, 'repo': 'owner/project', 'hooks': {},
                 'status': {'url': '', 'token_env': ''}, 'coordinator': {'run': 'run'}}
            current = sample(pr())
            current['inventory']['builders'] = []
            notice = {'ref': 'TASK-1', 'slot': '/slot', 'channel': 'supervisor',
                      'status': 'sent', 'message_id': 'msg_known', 'body': 'Finished'}
            state.write(c, 'needs-next', {'launch': {**notice, 'status': 'sending', 'message_id': None},
                                          'other': {'message_id': 'msg_other'}})
            state.write(c, 'supervisor', {'github': {}, 'pending': [], 'sent': {},
                                          'active_alerts': {}, 'pending_receipts': {'launch': notice}})
            with patch.object(supervisor.snapshot, 'collect', return_value=current), \
                    patch.object(supervisor, 'orca') as native:
                supervisor.cycle(c)
                native.assert_not_called()
            self.assertEqual(state.read(c, 'needs-next'),
                             {'launch': notice, 'other': {'message_id': 'msg_other'}})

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
            only_supported = 'stray:/scratch:100'
            keys = ('pr:1:checks:relay:10', 'group:42:failure:1:relay:10',
                    'group:43:cancelled:superseded', 'github-budget:1000',
                    'pr_stuck:1:100', only_supported)
            state.write(c, 'supervisor', {
                'github': {}, 'active_alerts': {},
                'pending': [{'key': key, 'body': '/scratch', 'pr': 1} for key in keys], 'sent': {},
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
                    {'key': 'stray:/scratch:100', 'body': '/scratch'},
                ],
            })
            with patch.object(supervisor.snapshot, 'collect', return_value=current), \
                    patch.object(supervisor, 'enqueue', return_value={}) as enqueue:
                saved, report = supervisor.cycle(c)
            self.assertEqual([(event['key'], recipient) for _, event, recipient in
                              (call.args for call in enqueue.call_args_list)],
                             [('stray:/scratch:100', 'run:r')])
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


class ObservationTests(unittest.TestCase):
    def test_retired_alerts_neither_send_nor_hide_observations(self):
        for deliver in (False, True):
            with self.subTest(deliver=deliver), tempfile.TemporaryDirectory() as directory:
                c = {'_state': directory, 'coordinator': {'run': 'r'}, 'hooks': {},
                     'status': {'url': '', 'token_env': ''}, 'builder': {'max': 3}}
                s = sample(pr())
                s.update(coordinator={'terminal': 'main', 'state': 'down', 'reason': 'missing'},
                         quota={'known': False, 'may_start': False, 'reason': 'usage stale'},
                         quota_by_provider={'other': {'known': True, 'may_start': False,
                                                      'reason': 'reserve'}},
                         disk={'low': True}, errors=['quota collection unavailable'],
                         error_details={'quota collection unavailable': 'usage stale'})
                s['github']['unavailable'] = ['optional data unknown']
                s['inventory'].update(builders=[], errors=['terminal collection unavailable'])
                keys = ('main:main_down:1', 'main:main_unknown:2', 'quota:unknown:3',
                        'quota:reserve:4', 'quota-provider:other:5', 'disk:6',
                        'error:quota collection unavailable:7', 'github-unknown:digest:8')
                state.write(c, 'supervisor', {
                    'github': {}, 'active_alerts': {}, 'sent': {},
                    'pending': [{'key': key, 'recipients': ['run:r', 'run:safety']} for key in keys],
                })
                with patch.object(supervisor.snapshot, 'collect', return_value=s), \
                        patch.object(supervisor, 'enqueue', return_value={}) as enqueue:
                    for _ in range(3):
                        _, report = supervisor.cycle(c, deliver=deliver)
                        self.assertEqual(report['pending'], 0)
                    enqueue.assert_not_called()
                saved = state.read(c, 'snapshot')
                for field in ('coordinator', 'quota', 'quota_by_provider',
                              'disk', 'errors', 'error_details', 'github', 'inventory'):
                    self.assertEqual(saved[field], s[field])
                self.assertEqual(snapshot.may_start(c, saved), {
                    'may_start': False,
                    'reasons': ['quota collection unavailable', 'usage stale',
                                'disk reserve reached or unavailable', 'terminal health incomplete'],
                })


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


class RetiredAlertConfigTests(unittest.TestCase):
    def test_existing_alert_settings_do_not_prevent_config_load(self):
        with tempfile.TemporaryDirectory() as directory:
            candidate = yaml.safe_load(Path('fleet.example.yml').read_text())
            root = str(Path(directory).resolve())
            candidate.update(root=root, lane_log='log')
            candidate['builder']['slots'] = [root]
            candidate['quota']['unknown_alert_cycles'] = 3
            candidate['coordinator'].update(liveness_minutes=5, unknown_alert_cycles=3,
                                            escalation_run='run_safety')
            candidate['builder']['alert_recovery_cycles'] = 3
            candidate['urgent']['events'].extend(['main_down', 'pr_churn', 'provider_stalled',
                                                  'idle', 'wrong_model', 'stalled'])
            path = Path(directory) / 'fleet.yml'
            path.write_text(yaml.safe_dump(candidate))
            self.assertEqual(config.load(path, require_orca=False)['root'], root)


if __name__ == '__main__':
    unittest.main()
