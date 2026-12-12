import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fleet import lane_retirement, lanelog, state
from fleet.commands import CommandError


class LaneRetirementTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.slot = str(Path(temp.name).resolve())
        self.c = {'_state': self.slot, 'lane_log': 'log', 'builder': {'slots': [self.slot]},
                  'coordinator': {'terminal': 'main'}}
        key = state.slot_key(self.slot)
        self.journal = Path(self.slot) / (key + '.jsonl')
        self.identity = {'session_id': 'uuid', 'terminal': 'pane', 'incarnation': 'inc'}
        target = {'terminal': 'pane', 'incarnation_id': 'inc', 'path': self.slot}
        self.tree = {'id': 'worktree', 'path': self.slot}
        self.inventory = {'worktrees': [self.tree], 'panes': [target]}
        self.terminal = {'handle': 'pane', 'incarnationId': 'inc', 'worktreeId': 'worktree',
                         'worktreePath': self.slot, 'tabId': 'tab', 'leafId': 'leaf',
                         'connected': True, 'writable': True}
        self.sent = {'send': {'handle': 'pane', 'accepted': True,
                              'prompt': {'processIncarnation': 'inc'}}}
        self.witness = {'wait': {'handle': 'pane', 'condition': 'exit', 'satisfied': True,
                                 'status': 'exited', 'exitCode': 0,
                                 'exitCause': {'kind': 'exited', 'exitCode': 0}}}
        self.actions = []
        self.show_after_exit = False
        self.pty_exited = True

        with lanelog.locked(self.c, self.slot) as log:
            log.append('import_free', {'observed_slot': key, 'observed_seq': 0, 'evidence': {
                'disposition': 'NO-LEGACY-OCCUPANCY', 'proof': {'source': 'fixture'},
            }}, expected_seq=0)
            log.append('reserve', {'launch_id': 'launch', 'ref': 'TASK-1', 'session_id': 'uuid',
                       'request': {'worktree': 'worktree', 'journal_dir': self.slot,
                                   'argv': ['/bin/omp', '--session-id', 'uuid'], 'pty_process': 'exec-omp',
                                   'authority': {'executable': '/bin/omp', 'file_identity': [1, 2, 3, 4]},
                                   }}, expected_seq=1)
            pending = log.append('dispatch_intent', {'launch_id': 'launch', 'intent': {
                'mode': 'create', 'slot': key, 'session_id': 'uuid', 'worktree': 'worktree',
            }}, expected_seq=2)
            accepted = lanelog._native_launch_acceptance(pending, {'terminal': {
                'handle': 'pane', 'incarnationId': 'inc', 'worktreeId': 'worktree',
            }})
            log.append('dispatch_accepted', accepted, expected_seq=3)
            log.append('started', {'launch_id': 'launch', 'observed_slot': key, 'observed_seq': 4,
                                   'observed_session_id': 'uuid', 'proof': {'source': 'journal'}}, expected_seq=4)

        self.process = {'pid': 24, 'start': '12', 'boot_id': 'boot', 'tty': '7', 'pgrp': '24'}
        self.idle = self.enterContext(patch('fleet.lane_retirement._idle', return_value={'process': self.process}))
        self.enterContext(patch('fleet.lane_retirement.sys.platform', 'linux'))
        self.enterContext(patch('fleet.lane_retirement._process_exited', side_effect=self.exited))
        self.enterContext(patch('fleet.lane_retirement.health.collect', side_effect=lambda _: self.inventory))
        self.enterContext(patch('fleet.lane_retirement.orca', side_effect=self.native))

    def fold(self):
        with self.journal.open('rb') as lines:
            return lanelog.fold(lines)

    def exited(self, process):
        self.assertEqual(self.fold().phase, 'RETIRING')
        self.assertEqual(self.fold().intent['process'], process)
        return self.pty_exited

    def native(self, c, *args):
        self.assertEqual(args[:1], ('terminal',))
        self.assertEqual(args[2:4], ('--terminal', 'pane'))
        with self.assertRaises(state.LauncherBusy):
            with lanelog.locked(c, self.slot, existing=True):
                self.fail('Orca action escaped the slot lease')
        match args[1]:
            case 'show':
                if self.fold().phase == 'SETTLED':
                    self.show_after_exit = True
                    self.assertEqual(self.fold().evidence['disposition'], 'EXITED')
                    return {'terminal': self.terminal | {'connected': False, 'writable': False}}
                self.assertEqual(self.fold().phase, 'STARTED')
                return {'terminal': self.terminal}
            case 'send':
                self.actions.append(args[4:])
                self.assertEqual(self.fold().phase, 'RETIRING')
                if isinstance(self.sent, Exception):
                    raise self.sent
                return self.sent
            case 'wait':
                self.assertEqual(self.fold().phase, 'RETIRING')
                self.assertEqual(args[4:], ('--for', 'exit', '--timeout-ms', '15000'))
                if isinstance(self.witness, Exception):
                    raise self.witness
                self.inventory = {**self.inventory, 'panes': []}
                return self.witness
            case _:
                self.fail(f'unexpected Orca action: {args}')

    def retire(self):
        return lane_retirement.retire(self.c, self.slot, 'launch')

    def assert_no_replay(self, phase, actions, *, diagnostic=None):
        self.assertEqual(self.fold().phase, phase)
        with self.assertRaisesRegex(ValueError, diagnostic or phase):
            self.retire()
        self.assertEqual(self.actions, actions)

    def test_retire_releases_only_after_observing_exact_pty_exit_and_vacancy(self):
        result = self.retire()
        self.assertEqual((result['phase'], self.fold().phase), ('FREE', 'FREE'))
        self.assertEqual(self.fold().shell['state'], 'WITNESSED-CLOSED')
        self.assertTrue(self.show_after_exit)
        self.assertEqual(self.actions, [('--text', '/exit', '--enter')])
        self.assertEqual({p.name for p in Path(self.slot).iterdir()},
                         {self.journal.name, self.journal.with_suffix('.lock').name})

    def test_rejects_stale_id_wrong_incarnation_and_busy_composer_before_input(self):
        with self.assertRaisesRegex(ValueError, 'current imported launch'):
            lane_retirement.retire(self.c, self.slot, 'stale')
        with patch.dict(self.terminal, incarnationId='other'):
            with self.assertRaisesRegex(ValueError, 'pane disconnected, changed or unknown'):
                self.retire()
        self.idle.side_effect = ValueError('no positive idle OMP composer')
        with self.assertRaisesRegex(ValueError, 'idle OMP composer'):
            self.retire()
        self.assertEqual((self.fold().phase, self.actions), ('STARTED', []))

    def test_lost_exit_reply_cannot_retry_or_close(self):
        self.sent = CommandError('timed out')
        with self.assertRaisesRegex(ValueError, 'exit delivery unknown'):
            self.retire()
        self.assert_no_replay('RETIRING', [('--text', '/exit', '--enter')])

    def test_wrong_input_incarnation_stays_retiring(self):
        self.sent['send']['prompt']['processIncarnation'] = 'other'
        with self.assertRaisesRegex(ValueError, 'exit reply does not match'):
            self.retire()
        self.assert_no_replay('RETIRING', [('--text', '/exit', '--enter')])

    def test_missing_native_exit_witness_stays_retiring(self):
        self.witness = CommandError('timed out')
        with self.assertRaisesRegex(ValueError, 'clean terminal exit unconfirmed'):
            self.retire()
        self.assertFalse(self.show_after_exit)
        self.assert_no_replay('RETIRING', [('--text', '/exit', '--enter')])

    def test_crash_exit_even_with_an_input_receipt_stays_retiring(self):
        # Stock Orca can report exitCode 0 above a signaled exit cause.
        self.witness['wait'].update(exitCode=0, exitCause={'kind': 'signaled', 'signal': 9})
        with self.assertRaisesRegex(ValueError, 'clean terminal exit unconfirmed'):
            self.retire()
        self.assertFalse(self.show_after_exit)
        self.assert_no_replay('RETIRING', [('--text', '/exit', '--enter')])

    def test_other_pane_exit_cannot_settle(self):
        self.witness['wait']['handle'] = 'other'
        with self.assertRaisesRegex(ValueError, 'clean terminal exit unconfirmed'):
            self.retire()
        self.assert_no_replay('RETIRING', [('--text', '/exit', '--enter')])

    def test_native_witness_cannot_settle_a_still_present_omp(self):
        self.pty_exited = False
        with self.assertRaisesRegex(ValueError, 'clean terminal exit unconfirmed'):
            self.retire()
        self.assert_no_replay('RETIRING', [('--text', '/exit', '--enter')])

    def test_uncommitted_exit_outcome_prevents_closure_observation(self):
        append = lanelog._LockedLog.append

        def fail_outcome(log, kind, payload, **kw):
            if kind == 'settled_outcome':
                raise OSError('exit outcome append failed')
            return append(log, kind, payload, **kw)

        with patch.object(lanelog._LockedLog, 'append', fail_outcome):
            with self.assertRaisesRegex(OSError, 'exit outcome append failed'):
                self.retire()
        self.assertFalse(self.show_after_exit)
        self.assert_no_replay('RETIRING', [('--text', '/exit', '--enter')])

    def test_nonempty_inventory_does_not_release_after_exact_exit(self):
        inventory = self.inventory
        with patch('fleet.lane_retirement.health.collect', return_value=inventory):
            with self.assertRaisesRegex(ValueError, 'slot vacancy unconfirmed'):
                self.retire()
        self.assertTrue(self.show_after_exit)
        self.assert_no_replay('SETTLED', [('--text', '/exit', '--enter')])
