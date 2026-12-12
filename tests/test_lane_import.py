from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fleet import cli, health, lane_import, lanelog, state
from fleet.commands import CommandError


class LaneImportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.a, self.b = '/work/left', '/work/right'
        self.c = {'_state': tmp.name, 'root': '.', 'repo': 'scratch/fleet', 'quota': {},
                  'builder': {'slots': [self.a, self.b], 'max': 2},
                  'disk': {'path': tmp.name, 'min_free_gb': 0}}
        self.inventory = {'worktrees': [{'path': self.a, 'id': 'left'}, {'path': self.b, 'id': 'right'}],
                          'builders': [self.builder(self.a, 'left'), self.builder(self.b, 'right')],
                          'errors': []}

    def builder(self, slot, tree, *, shell=True):
        return {'path': slot, 'worktree': tree, 'terminal': 'term-' + tree,
                'incarnation_id': 'inc-' + tree, 'shell_ready': shell, 'connected': True}

    def receipt(self, *, exe='/bin/omp', session='uuid-left', launch_id='launch-left'):
        return {'id': launch_id, 'at': 3, 'ref': 'TASK-1', 'branch': 'task-1',
                'worktree': {'path': self.a, 'id': 'left'}, 'terminal': 'term-left',
                'terminal_incarnation_id': 'inc-left', 'prompt': '/s/prompt', 'overlay': '/s/overlay',
                'session_id': session, 'session_dir': '/s/journal',
                'argv': [exe, '--model', 'provider/model', '--thinking', 'medium', '--config', '/s/overlay',
                         '--session-dir', '/s/journal', '--session-id', session, '@/s/prompt'],
                'terminal_selection': {'action': 'reuse'},
                'receipt': {'send': {'accepted': True, 'handle': 'term-left', 'prompt': 'never copy this'}}}

    def configure_launch(self, receipt=None, *, pointer=True):
        receipt = self.receipt() if receipt is None else receipt
        state.write(self.c, 'launches', {self.a: receipt})
        if pointer:
            state.write(self.c, 'last-launch', receipt)
        return receipt

    def preparation(self, session='uuid-left', **extra):
        row = {'slot': self.a, 'ref': 'TASK-1', 'stage': 'launch-attempted', 'session_id': session, **extra}
        state.write(self.c, 'launch-preparations', {self.a: row})

    def retirement(self, **extra):
        state.write(self.c, 'retirements', {self.a: {
            'stage': 'shell-verified', 'retired': True, 'launch_id': 'launch-left',
            'terminal': 'term-left', 'terminal_incarnation_id': 'inc-left', **extra}})

    def run_import(self, observe=None):
        return lane_import.import_legacy(self.c, observe=observe or (lambda _: self.inventory))

    def preview(self, command, *args):
        out = StringIO()
        with (patch('sys.argv', ['fleet', command, '--lane-log', *args]),
              patch.object(cli, 'load', return_value=self.c),
              redirect_stdout(out)):
            code = cli.main()
        return code, json.loads(out.getvalue()) if '--json' in args else out.getvalue()

    def test_explicit_free_and_read_only_missing_logs(self):
        code, result = self.preview('may-start', '--json')
        self.assertEqual(code, 1)
        self.assertFalse(result['lane_capacity_available'])
        self.assertEqual([x['phase'] for x in result['lane_log']['lanes']], ['UNAVAILABLE'] * 2)
        self.assertFalse(list(Path(self.c['_state']).glob('slot-*')))
        self.assertEqual(self.run_import()[self.a], {'phase': 'FREE', 'seq': 1})
        self.assertEqual(self.preview('may-start', '--json')[0], 0)
        self.assertIn('Lane capacity available', self.preview('may-start')[1])
        self.assertIn('/work/left: FREE', self.preview('status')[1])
        self.assertEqual(self.preview('status', '--json')[1]['lane_log']['occupied'], 0)

    def native_inventory(self, screen, *, incarnation='inc-left'):
        self.c.update(orca_repo_id='repo', coordinator={'terminal': 'main'})
        trees = [{**tree, 'repoId': 'repo'} for tree in self.inventory['worktrees']]
        terminal = {'handle': 'term-left', 'worktreeId': 'left', 'incarnationId': 'inc-left',
                    'connected': True, 'writable': True}

        def reply(_config, group, operation, *_):
            return {('worktree', 'list'): {'worktrees': trees},
                    ('terminal', 'list'): {'terminals': [terminal]},
                    ('terminal', 'read'): {'terminal': {**screen, 'handle': 'term-left'}},
                    ('terminal', 'show'): {'terminal': {**terminal, 'incarnationId': incarnation}}
                    }[group, operation]
        with patch.object(health, 'orca', side_effect=reply):
            return health.collect(self.c, observe_only=True)

    def test_reused_handle_between_list_and_screen_cannot_adopt_old_incarnation(self):
        self.configure_launch()
        result = self.run_import(lambda _: self.native_inventory(
            {'source': 'screen', 'tail': ['Working...']}, incarnation='inc-replacement'))
        self.assertEqual(result[self.a]['phase'], 'LEGACY_UNRESOLVED')

    def test_unavailable_or_incomplete_native_screen_cannot_adopt(self):
        self.configure_launch()
        captured = json.loads(Path(__file__).with_name('fixtures').joinpath(
            'orca-screen-unavailable.json').read_text())
        for screen in (captured['screen'], {'source': 'screen'}, {'source': 'screen', 'tail': [None]}):
            with self.subTest(screen=screen):
                result = self.run_import(lambda _: self.native_inventory(screen))
                self.assertEqual(result[self.a]['phase'], 'LEGACY_UNRESOLVED')

    def test_completed_restart_with_restored_predecessor_cannot_import_free(self):
        old = self.configure_launch()
        self.preparation(worktree=old['worktree'], stage='launched')
        self.retirement(stage='launched', next_launch_id='B', next_ref='TASK-2', at=4)
        self.assertEqual(self.run_import()[self.a]['phase'], 'LEGACY_UNRESOLVED')
        lane = lanelog.read_snapshot(self.c, self.a)
        self.assertEqual(lane.evidence['claims']['retirements']['next_launch_id'], 'B')
        self.assertEqual(self.preview('may-start', '--json')[0], 1)

    def test_completed_restart_with_only_predecessor_pointer_cannot_import_free(self):
        state.write(self.c, 'last-launch', self.receipt())
        self.retirement(stage='launched', next_launch_id='B', next_ref='TASK-2', at=4)
        self.assertEqual(self.run_import()[self.a]['phase'], 'LEGACY_UNRESOLVED')

    def test_completed_restart_requires_newer_canonical_even_if_exactly_accepted(self):
        self.configure_launch(self.receipt(launch_id='C'))
        self.retirement(stage='launched', next_launch_id='B', next_ref='TASK-2', at=4)
        self.inventory['builders'][0]['shell_ready'] = False
        self.assertEqual(self.run_import()[self.a]['phase'], 'LEGACY_UNRESOLVED')

    def test_completed_restart_can_adopt_exact_newer_successor(self):
        self.configure_launch(self.receipt(launch_id='B'))
        self.retirement(stage='launched', next_launch_id='B', next_ref='TASK-1', at=2)
        self.inventory['builders'][0]['shell_ready'] = False
        self.assertEqual(self.run_import()[self.a]['phase'], 'DISPATCHED')

    def test_completed_restart_does_not_require_immediate_successor_as_current(self):
        self.configure_launch(self.receipt(launch_id='C'))
        self.retirement(stage='launched', next_launch_id='B', next_ref='TASK-2', at=1)
        state.write(self.c, 'reconciliations', {'B': {
            'slot': self.a, 'launch_id': 'B', 'at': 2, 'evidence': 'positive exit proof'}})
        self.inventory['builders'][0]['shell_ready'] = False
        self.assertEqual(self.run_import()[self.a]['phase'], 'DISPATCHED')

    def test_replacement_intent_does_not_trust_id_without_accepted_dispatch(self):
        receipt = self.configure_launch(self.receipt(launch_id='B'))
        receipt['receipt']['send']['accepted'] = False
        self.configure_launch(receipt)
        self.retirement(stage='launch-attempted', next_launch_id='B', next_ref='TASK-1', at=1)
        self.inventory['builders'][0]['shell_ready'] = False
        self.assertEqual(self.run_import()[self.a]['phase'], 'LEGACY_INPUT_PENDING')

    def test_pending_replacement_survives_later_same_ref_launch(self):
        launch = self.configure_launch(self.receipt(launch_id='C'))
        self.preparation(worktree=launch['worktree'], started_at=2)
        self.retirement(stage='launch-attempted', next_ref='TASK-1', at=1)
        self.inventory['builders'][0]['shell_ready'] = False
        self.assertEqual(self.run_import()[self.a]['phase'], 'LEGACY_INPUT_PENDING')

    def test_partial_preview_works_with_network_and_shared_cache_disabled(self):
        self.run_import()
        with (patch('fleet.snapshot.collect', side_effect=AssertionError('live snapshot')),
              patch('fleet.state.write', side_effect=AssertionError('cache write')),
              patch('subprocess.Popen', side_effect=AssertionError('native command'))):
            for cmd in ('status', 'may-start'):
                code, result = self.preview(cmd, '--json')
                self.assertEqual(code, 0)
                self.assertNotIn('may_start', result)
                self.assertNotIn('inventory', result)
                self.assertEqual(result['lane_log']['lanes'][0]['last_event'], 'import_free')
                self.assertEqual(result['lane_log']['lanes'][0]['seq'], 1)
        lock = Path(self.c['_state'], state.slot_key(self.a) + '.lock')
        lock.unlink()
        self.assertEqual(self.preview('may-start', '--json')[0], 1)
        self.assertFalse(lock.exists())
        self.assertIn('lane-log capacity preview (partial; full admission unchanged)',
                      self.preview('may-start')[1])

    def test_historical_reconciliation_does_not_veto_exact_successor(self):
        self.configure_launch(self.receipt(launch_id='successor'))
        state.write(self.c, 'reconciliations', {'old': {
            'slot': self.a, 'launch_id': 'old', 'at': 2, 'evidence': 'positive exit proof'}})
        self.inventory['builders'][0]['shell_ready'] = False
        self.assertEqual(self.run_import()[self.a]['phase'], 'DISPATCHED')

    def test_duplicate_configured_path_only_counts_once_without_deduping_ids(self):
        self.configure_launch()
        self.inventory['builders'][0]['shell_ready'] = False
        self.c['builder']['slots'] = [self.a, self.a, self.b]
        self.assertEqual(self.run_import()[self.a]['phase'], 'DISPATCHED')
        code, result = self.preview('may-start', '--json')
        self.assertEqual(result['lane_log']['occupied'], 1)
        self.assertEqual(code, 0)

    def test_exact_acceptance_is_not_startup_and_uses_a_later_observation(self):
        self.configure_launch(pointer=False)
        self.preparation()
        self.inventory['builders'][0]['shell_ready'] = False
        observations = []

        def observe(_):
            path = Path(self.c['_state'], state.slot_key(self.a) + '.jsonl')
            observations.append(lanelog.fold(path.read_bytes().splitlines(keepends=True)).seq)
            return self.inventory

        self.assertEqual(self.run_import(observe)[self.a], {'phase': 'DISPATCHED', 'seq': 2})
        self.assertEqual(observations[:2], [0, 1])
        self.assertEqual(self.preview('may-start', '--json')[1]['lane_log']['occupied'], 1)
        self.assertIsNone(lanelog.read_snapshot(self.c, self.a).proof)
        self.assertNotIn(b'never copy this', Path(self.c['_state'], state.slot_key(self.a) + '.jsonl').read_bytes())

    def test_crash_after_import_then_repeat_does_not_duplicate_any_event(self):
        self.configure_launch()
        self.inventory['builders'][0]['shell_ready'] = False
        with patch.object(lane_import, '_adoption', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.run_import()
        self.assertEqual(lanelog.read_snapshot(self.c, self.a).phase, 'LEGACY_UNRESOLVED')
        self.assertEqual(self.preview('may-start', '--json')[0], 1)
        self.assertEqual(self.run_import()[self.a]['seq'], 2)
        self.assertEqual(self.run_import()[self.a]['seq'], 2)

    def test_ambiguous_dispatch_preserves_uuid_even_at_ready_shell(self):
        self.preparation(session='only-uuid', worktree={'id': 'old-tree', 'path': self.a})
        result = self.run_import()
        self.assertEqual(result[self.a]['phase'], 'LEGACY_INPUT_PENDING')
        lane = lanelog.read_snapshot(self.c, self.a)
        self.assertIsNone(lane.launch_id)
        claim = lane.evidence['claims']['launch-preparations']
        self.assertEqual(claim['session_id'], 'only-uuid')
        self.assertEqual(claim['worktree_id'], 'old-tree')
        self.assertEqual(claim['worktree_path'], self.a)
        self.assertIn('legacy native input is unresolved', self.preview('status')[1])
        self.assertIn('LEGACY_INPUT_PENDING', self.preview('may-start')[1])

    def test_unaccepted_native_reply_does_not_resolve_matching_preparation(self):
        receipt = self.receipt()
        receipt['receipt']['send']['accepted'] = False
        self.configure_launch(receipt)
        self.preparation()
        self.inventory['builders'][0]['shell_ready'] = False
        self.assertEqual(self.run_import()[self.a]['phase'], 'LEGACY_INPUT_PENDING')

    def test_multiple_ready_shells_do_not_prove_free_at_import(self):
        self.inventory['builders'].append({**self.inventory['builders'][0], 'terminal': 'another-shell'})
        self.assertEqual(self.run_import()[self.a]['phase'], 'LEGACY_UNRESOLVED')
        code, result = self.preview('may-start', '--json')
        self.assertEqual(code, 1)
        self.assertEqual(result['lane_log']['occupied'], 1)

    def test_ready_shell_does_not_release_conflicting_pointer(self):
        self.configure_launch(pointer=False)
        state.write(self.c, 'last-launch', self.receipt(launch_id='another'))
        self.retirement()
        self.assertEqual(self.run_import()[self.a]['phase'], 'LEGACY_UNRESOLVED')
        self.assertEqual(self.preview('may-start', '--json')[0], 1)

    def test_missing_canonical_pointer_alone_never_adopted(self):
        state.write(self.c, 'last-launch', self.receipt())
        self.inventory['builders'][0]['shell_ready'] = False
        self.assertEqual(self.run_import()[self.a]['phase'], 'LEGACY_UNRESOLVED')

    def test_exactly_released_stale_pointer_does_not_block_canonical_adoption(self):
        old = self.receipt()
        self.configure_launch(self.receipt(launch_id='next', session='uuid-next'), pointer=False)
        state.write(self.c, 'last-launch', old)
        self.retirement()
        self.inventory['builders'][0]['shell_ready'] = False
        self.assertEqual(self.run_import()[self.a]['phase'], 'DISPATCHED')
        self.assertEqual(lanelog.read_snapshot(self.c, self.a).launch_id, 'next')

    def test_lost_legacy_exit_reply_never_resolved_by_shell_or_inventory_outage(self):
        self.configure_launch()
        self.retirement(stage='exit-attempted', retired=False)
        result = self.run_import(lambda _: (_ for _ in ()).throw(CommandError('Orca unavailable')))
        self.assertEqual(result[self.a]['phase'], 'LEGACY_INPUT_PENDING')
        self.assertEqual(self.run_import()[self.a]['phase'], 'LEGACY_INPUT_PENDING')

    def test_queued_ctrl_u_at_ready_shell_occupies_slot(self):
        self.configure_launch()
        self.retirement(stage='shell-verified-with-residue', residue_cleanup={'stage': 'input-attempted'},
                        session={'id': 'original-uuid', 'process': {'private': 'do not copy'}})
        self.assertEqual(self.run_import()[self.a]['phase'], 'LEGACY_INPUT_PENDING')
        self.assertEqual(self.preview('may-start', '--json')[1]['lane_log']['occupied'], 1)
        claim = lanelog.read_snapshot(self.c, self.a).evidence['claims']['retirements']
        self.assertEqual(claim.get('session_id'), 'original-uuid')
        self.assertEqual(claim.get('cleanup_stage'), 'input-attempted')

    def test_retirement_only_releases_on_exact_completed_legacy_release(self):
        self.configure_launch()
        self.retirement()
        self.assertEqual(self.run_import()[self.a]['phase'], 'FREE')
        self.assertEqual(lanelog.read_snapshot(self.c, self.a).evidence['disposition'], 'LEGACY-RELEASED')

    def test_older_reconciliation_does_not_veto_exact_durable_release(self):
        self.configure_launch()
        self.retirement()
        state.write(self.c, 'reconciliations', {'old': {
            'slot': self.a, 'launch_id': 'old', 'at': 2, 'evidence': 'positive exit proof'}})
        self.assertEqual(self.run_import()[self.a]['phase'], 'FREE')

    def test_competing_reconciliation_still_withholds_exact_release(self):
        self.configure_launch()
        self.retirement()
        state.write(self.c, 'reconciliations', {'other': {
            'slot': self.a, 'launch_id': 'other', 'at': 4, 'evidence': 'positive exit proof'}})
        self.assertEqual(self.run_import()[self.a]['phase'], 'LEGACY_UNRESOLVED')

    def test_malformed_pointer_does_not_commit_import(self):
        Path(self.c['_state'], 'last-launch.json').write_text('{')
        self.assertEqual(self.run_import()[self.a]['phase'], 'UNAVAILABLE')
        self.assertEqual(self.preview('may-start', '--json')[0], 1)

    def test_busy_or_corrupt_log_withholds_without_repair(self):
        self.run_import()
        with state.slot_lock(self.c, self.a):
            result = self.preview('may-start', '--json')[1]
        self.assertIn('slot lease busy', ' '.join(result['reasons']))
        path = Path(self.c['_state'], state.slot_key(self.a) + '.jsonl')
        corrupt = path.read_bytes() + b'not-json\n'
        path.write_bytes(corrupt)
        code, result = self.preview('status', '--json')
        self.assertEqual(code, 1)
        self.assertIn('lane log unreadable', ' '.join(result['lane_log']['errors']))
        self.assertEqual(path.read_bytes(), corrupt)

    def test_incomplete_inventory_or_no_positive_free_observation_withholds(self):
        self.inventory['builders'] = [self.inventory['builders'][1]]
        self.assertEqual(self.run_import()[self.a]['phase'], 'LEGACY_UNRESOLVED')
        self.inventory['builders'].clear()
        self.assertIn('legacy ownership is unresolved', self.preview('may-start')[1])
        self.assertEqual(self.preview('status', '--json')[0], 1)

    def record_park(self, launch, **settlement):
        state.write(self.c, 'parks', {'launch-left': {'launch_id': 'launch-left', 'ref': 'TASK-1',
                    'terminal': launch['terminal'], 'terminal_incarnation_id': launch['terminal_incarnation_id'],
                    'slot': self.a, 'attempt': 'launch-left', 'branch': 'task-1', 'head': 'a' * 40,
                    'resume_note': 'pad-note', 'message_id': 'park-message', 'recorded': True,
                    'body': 'recorded PARK', 'at': 4}})
        attempt = {'terminal': launch['terminal'], 'slot': self.a, 'branch': 'task-1',
                   'settled': True, 'settled_at': 4, 'result': 'recorded PARK', **settlement}
        state.write(self.c, 'threads-TASK-1', {'TASK-1': {'id': 'thread', 'attempts': {'launch-left': attempt}}})

    def test_historical_park_is_preserved_with_pending_successor(self):
        self.record_park(self.configure_launch())
        self.preparation(session='next-ambiguous')
        self.assertEqual(self.run_import()[self.a]['phase'], 'LEGACY_INPUT_PENDING')
        self.assertEqual(lanelog.read_snapshot(self.c, self.a).park,
                         {'launch_id': 'launch-left', 'resume_note': 'pad-note'})

    def test_relaunch_settlement_rewrite_keeps_park_claim_unresolved(self):
        launch = self.configure_launch()
        relaunch = {'at': 5, 'reason': 'change model', 'old_launch_id': launch['id'],
                    'old_session_id': launch['session_id']}
        self.record_park(launch, settled_at=6, relaunch=relaunch,
                         result='Main authorized same-task relaunch: change model')
        self.retirement(stage='launch-attempted', at=5, next_ref='TASK-1', finished_ref='TASK-1',
                        completion={'kind': 'relaunch', 'reason': 'change model'},
                        session={'id': launch['session_id']}, relaunch=relaunch)
        self.assertEqual(self.run_import()[self.a]['phase'], 'LEGACY_INPUT_PENDING')
        self.assert_park_claim_without_completion()

    def test_park_crash_before_settlement_holds_even_at_proven_shell(self):
        self.record_park(self.configure_launch(), settled=False, settled_at=None, result=None)
        self.retirement()
        self.assertEqual(self.run_import()[self.a]['phase'], 'LEGACY_UNRESOLVED')
        self.assert_park_claim_without_completion()

    def test_exact_current_acceptance_does_not_clear_its_own_unsettled_park(self):
        self.record_park(self.configure_launch(), settled=False, settled_at=None, result=None)
        self.inventory['builders'][0]['shell_ready'] = False
        self.assertEqual(self.run_import()[self.a]['phase'], 'LEGACY_UNRESOLVED')
        self.assert_park_claim_without_completion()

    def test_exact_later_acceptance_clears_older_unsettled_park(self):
        self.record_park(self.receipt(), settled=False, settled_at=None, result=None)
        self.configure_launch({**self.receipt(launch_id='successor', session='uuid-next'), 'at': 5})
        self.inventory['builders'][0]['shell_ready'] = False
        self.assertEqual(self.run_import()[self.a]['phase'], 'DISPATCHED')
        self.assertIsNone(lanelog.read_snapshot(self.c, self.a).park)

    def assert_park_claim_without_completion(self):
        lane = lanelog.read_snapshot(self.c, self.a)
        self.assertIsNone(lane.park)
        self.assertEqual(lane.evidence['claims']['parks']['launch-left']['resume_note'], 'pad-note')
        code, result = self.preview('may-start', '--json')
        self.assertEqual(code, 1)
        self.assertEqual(result['lane_log']['occupied'], 1)

    def test_relaunch_of_different_incarnation_does_not_prove_park(self):
        launch = self.configure_launch()
        relaunch = {'at': 5, 'reason': 'change model', 'old_launch_id': launch['id'],
                    'old_session_id': launch['session_id']}
        self.record_park(launch, settled_at=6, relaunch=relaunch,
                         result='Main authorized same-task relaunch: change model')
        self.retirement(stage='launch-attempted', at=5, next_ref='TASK-1', finished_ref='TASK-1',
                        completion={'kind': 'relaunch', 'reason': 'change model'}, terminal_incarnation_id='other',
                        session={'id': launch['session_id']}, relaunch=relaunch)
        self.assertEqual(self.run_import()[self.a]['phase'], 'LEGACY_INPUT_PENDING')
        self.assertIsNone(lanelog.read_snapshot(self.c, self.a).park)

    def test_each_nonfree_slot_counts_even_with_same_id_and_no_inventory_rows(self):
        self.run_import()
        self.inventory['builders'].clear()
        for occupied, path in enumerate((self.a, self.b), start=1):
            key = state.slot_key(path)
            with lanelog.locked(self.c, path) as log:
                log.append('reserve', {'launch_id': 'same-id', 'ref': 'TASK-1', 'session_id': 'uuid',
                                       'request': {'argv': ['omp', '--session-id', 'uuid'],
                                                   'journal_dir': '/s', 'authority': {'proof': 1}}}, expected_seq=1)
            self.assertEqual(self.preview('may-start', '--json')[1]['lane_log']['occupied'], occupied)
            with lanelog.locked(self.c, path) as log:
                log.append('dispatch_intent', {'launch_id': 'same-id', 'intent': {
                    'slot': key, 'session_id': 'uuid', 'mode': 'create'}}, expected_seq=2)
            self.assertEqual(self.preview('may-start', '--json')[1]['lane_log']['occupied'], occupied)
            evidence = {'slot': key, 'launch_id': 'same-id', 'session_id': 'uuid', 'intent_seq': 3,
                        'terminal': 'term', 'incarnation': 'inc', 'proof': {'ack': 1},
                        'disposition': 'DISPATCH-ACCEPTED'}
            with lanelog.locked(self.c, path) as log:
                log.append('dispatch_accepted', {'launch_id': 'same-id', 'terminal': 'term',
                    'incarnation': 'inc', 'observed_slot': key, 'observed_seq': 3,
                    'observed_session_id': 'uuid', 'evidence': evidence}, expected_seq=3)
            self.assertEqual(self.preview('may-start', '--json')[1]['lane_log']['occupied'], occupied)
        result = self.preview('may-start', '--json')[1]
        self.assertEqual(result['lane_log']['occupied'], 2)
        self.assertIn('builder cap reached', result['reasons'])
