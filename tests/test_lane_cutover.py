from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from fleet import lane_cutover, lane_import, lane_preview, lanelog, state


class LaneCutoverTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name).resolve()
        self.slots = [str(self.root / name) for name in ('left', 'right')]
        for path in self.slots:
            Path(path).mkdir()
        self.c = {'repo': 'team/fleet', 'orca_repo_id': 'orca-repo',
                  '_state': self.root / 'legacy', 'builder': {'slots': self.slots, 'max': 2}}
        self.left = self.slots[0]
        self.launch = {'id': 'current', 'ref': 'TASK-2', 'terminal': 'current-pane',
                       'session_id': 'session', 'worktree': {'path': self.left}}
        self.reconciliation = {'slot': self.left, 'launch_id': 'current'}
        self.inventory = {'worktrees': [{'path': slot, 'id': slot} for slot in self.slots],
                          'panes': [], 'errors': []}
        state.write(self.c, 'last-launch', self.launch)
        state.write(self.c, 'launches', {self.left: self.launch})
        state.write(self.c, 'reconciliations', {'current': self.reconciliation})
        state.write(self.c, 'launch-preparations', {self.left: {'stage': 'launched',
                                                               'session_id': 'session'}})
        state.write(self.c, 'retirements', {self.left: {'stage': 'launched', 'launch_id': 'old',
                                                        'next_launch_id': 'current'}})
        state.write(self.c, 'stops', {'old': {'ref': 'TASK-1', 'token': 'old-stop'}})
        state.write(self.c, 'parks', {'older': {'slot': self.left, 'resume_note': 'pad-note'}})

    def attest(self, evidence='STOP old settled by replacement; parked WIP handed off on Pad'):
        with (patch.object(lane_cutover.steering, '_main', return_value='main'),
              patch.object(lane_cutover.health, 'collect', return_value=self.inventory)):
            return lane_cutover.attest(self.c, evidence)

    def test_exact_disposition_imports_free_without_rewriting_history(self):
        stops = state.read(self.c, 'stops')
        parks = state.read(self.c, 'parks')
        self.attest()
        scratch = self.root / 'scratch'
        shutil.copytree(self.c['_state'], scratch)
        imported = lane_import.import_legacy(self.c, scratch)
        self.assertEqual(list(imported.values()), [{'phase': 'FREE', 'seq': 1}] * 2)
        logged = {**self.c, '_state': scratch}
        self.assertEqual(lanelog.read_snapshot(logged, self.left).evidence['disposition'], 'LEGACY-RELEASED')
        self.assertTrue(lane_preview.supervise(logged, self.inventory)['lane_capacity_available'])
        self.inventory['panes'] = [{'path': self.left, 'terminal': 'unexpected-shell'}]
        self.assertFalse(lane_preview.supervise(logged, self.inventory)['lane_capacity_available'])
        self.assertEqual(state.read(self.c, 'stops'), stops)
        self.assertEqual(state.read(self.c, 'parks'), parks)

    def test_stale_missing_or_malformed_attestation_retains_holds(self):
        self.attest()
        for change in ('receipt changed', 'attestation missing', 'attestation ambiguous', 'repo changed'):
            with self.subTest(change=change), tempfile.TemporaryDirectory(dir=self.root) as dest:
                scratch = Path(dest) / 'copy'
                shutil.copytree(self.c['_state'], scratch)
                receipt = scratch / 'lane-cutover.json'
                config = self.c
                if change == 'receipt changed':
                    state.write({**self.c, '_state': scratch}, 'parks', {})
                elif change == 'attestation missing':
                    receipt.unlink()
                elif change == 'attestation ambiguous':
                    receipt.write_text(receipt.read_text().replace('{', '{"version":1,', 1))
                else:
                    config = {**self.c, 'orca_repo_id': 'other'}
                rows = lane_import.import_legacy(config, scratch)
                self.assertEqual([row['phase'] for row in rows.values()], ['LEGACY_INPUT_PENDING'] * 2)

    def test_log_mode_and_non_main_cannot_attest(self):
        for config, reason in (({**self.c, 'lane_log': 'log'}, 'requires legacy mode'),
                               ({**self.c, 'coordinator': {'terminal': 'main'}}, 'configured Main')):
            with self.subTest(reason=reason), patch.dict('os.environ', ORCA_TERMINAL_HANDLE='builder'):
                with self.assertRaisesRegex(ValueError, reason):
                    lane_cutover.attest(config, 'STOP old')
                self.assertIsNone(state.read(self.c, 'lane-cutover'))

    def test_requires_all_slots_empty_and_exact_stop_named(self):
        self.inventory['panes'] = [{'path': self.slots[1], 'terminal': 'ready-shell'}]
        with self.assertRaisesRegex(ValueError, 'complete and empty'):
            self.attest()
        self.inventory['panes'].clear()
        worktree = self.inventory['worktrees'].pop()
        with self.assertRaisesRegex(ValueError, 'exact registered worktree'):
            self.attest()
        self.inventory['worktrees'].append(worktree)
        with self.assertRaisesRegex(ValueError, 'exact STOP launch IDs: old'):
            self.attest('STOP older is not proof')
        self.assertIsNone(state.read(self.c, 'lane-cutover'))

    def test_later_exact_exit_reconciliation_settles_only_exit(self):
        for stage, slot, at, cleanup, accepted in (
                ('exit-attempted', self.left, 11, None, True),
                ('exit-sent', self.left, 11, None, True),
                ('exit-attempted', self.left, 9, None, False),
                ('exit-attempted', self.slots[1], 11, None, False),
                ('launch-attempted', self.left, 11, None, False),
                ('shell-verified-with-residue', self.left, 11, 'input-attempted', False)):
            with self.subTest(stage=stage, slot=slot, reconciled_at=at, cleanup=cleanup):
                retirement = {'stage': stage, 'launch_id': 'current', 'at': 10}
                if cleanup:
                    retirement['residue_cleanup'] = {'stage': cleanup}
                state.write(self.c, 'retirements', {self.left: retirement})
                state.write(self.c, 'reconciliations', {
                    'current': {**self.reconciliation, 'slot': slot, 'at': at},
                })
                scratch = Path(tempfile.mkdtemp(dir=self.root))
                if accepted:
                    self.attest()
                else:
                    with self.assertRaisesRegex(ValueError, 'unresolved legacy retirement input'):
                        self.attest()
                shutil.copytree(self.c['_state'], scratch, dirs_exist_ok=True)
                result = lane_import.import_legacy(self.c, scratch)
                self.assertEqual([row['phase'] for row in result.values()],
                                 ['FREE' if accepted else 'LEGACY_INPUT_PENDING'] * 2)

    def test_refuses_unresolved_legacy_claims_even_with_empty_inventory(self):
        for name, value, reason in (
                ('supervisor', {'governor': {'active': {'path': self.left}}}, 'active legacy PARK'),
                ('launch-preparations', {self.left: {'stage': 'launch-attempted'}}, 'unresolved legacy dispatch'),
                ('retirements', {self.left: {'stage': 'exit-attempted'}}, 'unresolved legacy retirement input'),
                ('reconciliations', {}, 'unresolved legacy launch')):
            with self.subTest(name=name):
                prior = state.read(self.c, name, {})
                state.write(self.c, name, value)
                with self.assertRaisesRegex(ValueError, reason):
                    self.attest()
                self.assertIsNone(state.read(self.c, 'lane-cutover'))
                state.write(self.c, name, prior)
