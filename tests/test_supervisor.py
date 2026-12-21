import json
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
import time
import yaml
from fleet import config, snapshot, state, supervisor, watcher


def pr(state_name='open'):
    return {'number': 1, 'url': 'https://example/pr/1', 'branch': 'feature', 'head': 'sha',
            'state': state_name, 'checks': [], 'comments': [], 'reviews': []}


def sample(p):
    return {'version': 1, 'repo': 'owner/project', 'errors': [], 'lane_log': {'lanes': []},
            'github': {'prs': [p], 'merge_group_runs': []},
            'inventory': {'errors': [], 'stray_worktrees': [], 'worktrees': [{'id': 'w', 'branch': 'feature'}],
                          'builders': [{'terminal': 'builder', 'worktree': 'w', 'connected': True, 'flags': []}]},
            'quota': {'known': True, 'may_start': True}, 'disk': {'low': False}}


class ObservationTests(unittest.TestCase):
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
                    supervisor.cycle(c)
                timing = state.read(c, 'snapshot')['collection']
                self.assertEqual(timing['started_at'], 900)
                self.assertEqual(timing['finished_at'], 1000)
                self.assertEqual(timing['period_seconds'], expected)
                self.assertEqual(timing['expected_next_at'], 1000 + expected)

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
                    patch.object(supervisor, 'push', return_value={}) as push:
                supervisor.cycle(c, push_status=True)
                with patch.object(watcher, 'gh', return_value={'id': 1234}), \
                        patch.object(watcher, 'time', wraps=time) as clock:
                    clock.monotonic.side_effect = (0, 0, 0, 0, 0, 1)
                    clock.sleep.side_effect = lambda _: supervisor.cycle(c, push_status=True)
                    watched = watcher.watch(c, 1, timeout=1, interval=0, terminal='builder')
                self.assertEqual(push.call_args.args[1]['github'], changed['github'])
                self.assertEqual(state.read(c, 'snapshot')['github'], changed['github'])
                self.assertEqual([e['subject'] for e in watched['events']],
                                 ['PR #1 ' + detail for detail in (
                                     'head changed: open', 'merge_state changed: open',
                                     'checks changed: pending', 'comments changed: open',
                                     'reviews changed: open')])

    def test_drill_cannot_override_real_launch_gate(self):
        with tempfile.TemporaryDirectory() as directory:
            c = {'_state': directory, '_drill_usage_file': 'fixture', 'builder': {'max': 3}}
            s = sample(pr())
            s['real_quota'] = {'may_start': False, 'reason': 'usage unavailable or stale'}
            admission = snapshot.may_start(c, s)
            self.assertFalse(admission['may_start'])
            self.assertIn('real quota: usage unavailable or stale', admission['reasons'])

    def test_supervisor_ignores_historical_delivery_state(self):
        old = json.dumps({
            'pending': [{'key': 'other:legacy', 'body': 'retry'}],
            'sent': {'receipt': {'at': 1}},
            'pending_receipts': {'launch': {'message_id': 'msg_historical'}},
            'governor': {'active': {'key': 'quota:launch'}},
        }).encode()
        for contents in (old, b'not JSON'):
            with self.subTest(contents=contents), tempfile.TemporaryDirectory() as directory:
                c = {'_state': directory, 'status': {'url': '', 'token_env': ''}, 'builder': {'max': 3}}
                ledger = Path(directory) / 'supervisor.json'
                ledger.write_bytes(contents)
                s = sample(pr())
                s.update(coordinator={'terminal': 'main', 'state': 'down', 'reason': 'missing'},
                         quota={'known': False, 'may_start': False, 'reason': 'usage stale'},
                         disk={'low': True}, errors=['quota collection unavailable'],
                         error_details={'quota collection unavailable': 'usage stale'})
                s['github']['unavailable'] = ['optional data unknown']
                s['inventory'].update(builders=[], errors=['terminal collection unavailable'])
                with patch.object(supervisor.snapshot, 'collect', return_value=s):
                    supervisor.cycle(c)
                self.assertEqual(ledger.read_bytes(), contents)
                self.assertFalse((Path(directory) / 'needs-next.json').exists())
                saved = state.read(c, 'snapshot')
                for field in ('coordinator', 'quota',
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


class StallNoticeConfigTests(unittest.TestCase):
    def test_stall_defaults_and_invalid_values(self):
        with tempfile.TemporaryDirectory() as directory:
            root = str(Path(directory).resolve())
            candidate = yaml.safe_load(Path('fleet.example.yml').read_text())
            candidate.update(root=root, lane_log='log')
            candidate['builder']['slots'] = [root]
            candidate['builder'].pop('stall_notify_seconds')
            candidate['builder'].pop('unavailable_notify_seconds')
            candidate['coordinator'].pop('escalate_after_seconds')
            path = Path(directory) / 'fleet.yml'
            path.write_text(yaml.safe_dump(candidate))
            loaded = config.load(path, require_orca=False)
            self.assertEqual(loaded['builder']['stall_notify_seconds'], 600)
            self.assertEqual(loaded['builder']['unavailable_notify_seconds'], 900)
            self.assertEqual(loaded['coordinator']['escalate_after_seconds'], 1800)
            for section, key, bad in (
                    ('builder', 'stall_notify_seconds', True),
                    ('builder', 'stall_notify_seconds', 0),
                    ('builder', 'unavailable_notify_seconds', True),
                    ('builder', 'unavailable_notify_seconds', 0),
                    ('builder', 'unavailable_notify_seconds', 15.5),
                    ('coordinator', 'escalate_after_seconds', -1),
                    ('coordinator', 'escalation_run', 'term_wrong'),
                    ('coordinator', 'escalation_run', candidate['coordinator']['run'])):
                with self.subTest(key=key, bad=bad):
                    path.write_text(yaml.safe_dump({
                        **candidate, section: {**candidate[section], key: bad}}))
                    with self.assertRaisesRegex(ValueError, f'{section}.{key}'):
                        config.load(path, require_orca=False)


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
            candidate['urgent'] = {'events': ['stray_worktree', 'builder_turn_limit', 'main_down',
                                              'pr_churn', 'provider_stalled', 'idle', 'wrong_model',
                                              'stalled']}
            path = Path(directory) / 'fleet.yml'
            path.write_text(yaml.safe_dump(candidate))
            self.assertEqual(config.load(path, require_orca=False)['root'], root)


if __name__ == '__main__':
    unittest.main()
