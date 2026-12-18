from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from textwrap import dedent
import unittest
from unittest.mock import patch

from fleet import cli, lane_import, lanelog, state


class LaneImportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.a, self.b = '/work/left', '/work/right'
        self.c = {'repo': 'team/fleet', '_state': self.root, 'builder': {'slots': [self.a, self.b], 'max': 2}}
        self.live = {**self.c, '_state': self.root / 'live'}

    def import_scratch(self, path=None):
        return lane_import.import_legacy(self.live, self.c['_state'] if path is None else path)

    def launch(self, identity='A', *, at=1):
        return {'id': identity, 'ref': 'TASK-1', 'at': at, 'session_id': 'uuid-' + identity,
                'terminal': 'term-left', 'terminal_incarnation_id': 'inc-left',
                'worktree': {'path': self.a, 'id': 'left'}, 'receipt': {'send': {'accepted': True}},
                'argv': ['omp', 'never copy this'], 'prompt': 'never copy this'}

    def launch_records(self, row=None):
        row = self.launch() if row is None else row
        state.write(self.c, 'launches', {self.a: row})
        state.write(self.c, 'last-launch', row)
        return row

    def retire(self, *, stage='shell-verified', identity='A', **extra):
        state.write(self.c, 'retirements', {self.a: {'launch_id': identity, 'stage': stage, 'at': 2,
                    'terminal': 'term-left', 'terminal_incarnation_id': 'inc-left', **extra}})

    def preview(self, command, *args):
        out = StringIO()
        with (patch('sys.argv', ['fleet', command, '--lane-log', *args]),
              patch('fleet.config.load', return_value=self.c), redirect_stdout(out)):
            code = cli.main()
        return code, json.loads(out.getvalue()) if '--json' in args else out.getvalue()

    def assert_hold(self, phase='LEGACY_UNRESOLVED'):
        result = self.import_scratch()
        self.assertEqual(result[self.a], {'phase': phase, 'seq': 1})
        lane = lanelog.read_snapshot(self.c, self.a)
        self.assertIsNone(lane.launch_id)
        self.assertIsNone(lane.park)
        code, preview = self.preview('may-start', '--json')
        self.assertEqual(code, 1)
        self.assertFalse(preview['lane_capacity_available'])
        self.assertEqual(preview['lane_log']['lanes'][0]['phase'], phase)
        return lane.evidence['claims']

    def test_cannot_import_configured_live_directory_or_its_alias(self):
        live = self.live['_state']
        live.mkdir()
        alias = self.root / 'alias'
        alias.symlink_to(live, target_is_directory=True)
        for path in (live, alias):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, 'live state'):
                self.import_scratch(path)
        self.assertFalse(list(live.iterdir()))
        session = live / 'sessions-left'
        session.mkdir()
        with self.assertRaisesRegex(ValueError, 'under it'):
            self.import_scratch(session)
        self.assertFalse(list(session.iterdir()))

    def test_same_directory_identity_is_rejected_at_a_distinct_path(self):
        live = self.live['_state']
        live.mkdir()
        candidate = self.root / 'mount'
        candidate.mkdir()
        real_stat = Path.stat

        def mounted_stat(path, **kwargs):
            return real_stat(live if path == candidate else path, **kwargs)

        with patch.object(Path, 'stat', mounted_stat):
            with self.assertRaisesRegex(ValueError, 'live state'):
                self.import_scratch(candidate)
        self.assertFalse(list(candidate.iterdir()))

    def test_cannot_import_default_live_root_with_configured_override(self):
        with patch.object(Path, 'home', return_value=self.root):
            default = self.root / '.local/state/fleet/team--fleet'
            default.mkdir(parents=True)
            with self.assertRaisesRegex(ValueError, 'live state'):
                self.import_scratch(default)
            session = default / 'sessions-left'
            session.mkdir()
            with self.assertRaisesRegex(ValueError, 'under it'):
                self.import_scratch(session)
            self.assertFalse(list(session.iterdir()))

    def test_relative_scratch_path_is_rejected(self):
        with self.assertRaisesRegex(ValueError, 'absolute'):
            self.import_scratch('scratch')

    def test_dangling_or_nonregular_receipt_is_not_absent(self):
        receipt = self.root / 'retirements.json'
        receipt.symlink_to('not-in-copy')
        self.assertEqual(self.import_scratch()[self.a]['phase'], 'UNAVAILABLE')
        receipt.unlink()
        receipt.mkdir()
        self.assertEqual(self.import_scratch()[self.a]['phase'], 'UNAVAILABLE')
        self.assertEqual(self.preview('may-start', '--json')[0], 1)

    def test_unknown_former_slot_is_rejected_before_any_import(self):
        former = '/work/former'
        state.write(self.c, 'launches', {former: {
            **self.launch(), 'worktree': {'path': former, 'id': 'left'}}})
        state.write(self.c, 'park-reconciliations', {'request': {'slot': '/other/former'}})
        with self.assertRaisesRegex(ValueError, r'unconfigured slots: /other/former, /work/former'):
            self.import_scratch()
        self.assertEqual(self.preview('may-start', '--json')[0], 1)
        self.assertFalse(list(self.root.glob('slot-*')))

    def test_published_onboarding_seeds_the_state_root_used_by_later_commands(self):
        repo = Path(__file__).resolve().parents[1]
        guide = repo / '.omp/skills/fleet/references/onboarding.md'
        seed = dedent(guide.read_text().split('   ```bash\n   umask 077\n', 1)[1].split('   ```', 1)[0])
        bin_dir = self.root / 'bin'
        bin_dir.mkdir()
        wrong_python = bin_dir / 'python3'
        wrong_python.write_text('#!/bin/sh\nprintf "wrong python interpreter\\n" >&2\nexit 98\n')
        wrong_python.chmod(0o700)
        config = self.root / 'fleet.yml'
        config.write_text(json.dumps({
            'version': 1, 'repo': 'team/fleet', 'root': str(self.root), 'lane_log': 'log',
            'orca_repo_id': 'repo', 'pad_workspace': 'test',
            'builder': {'model': 'test', 'resolved_model': 'test/model',
                        'rules_file': 'rules', 'slots': [self.a, self.b]},
            'coordinator': {'terminal': 'main', 'run': 'run'},
        }))
        inspect_seed = '''
from fleet.config import load
from fleet.lanelog import read_snapshot
import sys
c = load(sys.argv[1], require_orca=False)
print(c['_state'])
for slot in c['builder']['slots']:
    lane = read_snapshot(c, slot)
    assert (lane.phase, lane.seq) == ('FREE', 1), lane
'''
        for name, value in (('unset', None), ('empty', ''), ('custom', str(self.root / 'custom state'))):
            with self.subTest(name=name):
                home = self.root / name
                home.mkdir()
                env = {**os.environ, 'HOME': str(home), 'CONFIG': str(config), 'FLEET_PYTHON': sys.executable,
                       'REPO': 'team/fleet', 'TMPDIR': str(home), 'PYTHONPATH': str(repo),
                       'PATH': os.pathsep.join((str(bin_dir), os.environ['PATH']))}
                if value is None:
                    env.pop('XDG_STATE_HOME', None)
                else:
                    env['XDG_STATE_HOME'] = value
                program = 'umask 077\n' + seed.rstrip() + ' &&\n"$1" -c "$2" "$CONFIG"'
                result = subprocess.run(['bash', '-e', '-c', program, 'seed', sys.executable, inspect_seed],
                                        cwd=home, env=env, text=True, capture_output=True, timeout=5)
                self.assertEqual(result.returncode, 0, result.stderr)
                expected = (Path(value) if value else home / '.local/state') / 'fleet/team--fleet'
                self.assertEqual(result.stdout.splitlines()[-1], str(expected))

    def test_real_preview_needs_no_orca_and_does_not_block_on_pipes(self):
        env = {**os.environ, 'PATH': str(self.root / 'no-bin'), 'XDG_STATE_HOME': str(self.root / 'xdg')}
        env.pop('ORCA_CLI_COMMAND', None)
        scratch = Path(env['XDG_STATE_HOME']) / 'fleet/team--fleet'
        scratch.mkdir(parents=True)
        config = self.root / 'fleet.yml'
        config.write_text(json.dumps({
            'version': 1, 'repo': 'team/fleet', 'root': str(self.root), 'lane_log': 'log',
            'orca_repo_id': 'repo', 'pad_workspace': 'test',
            'builder': {'model': 'test', 'resolved_model': 'test/model',
                        'rules_file': 'rules', 'slots': [self.a, self.b]},
            'coordinator': {'terminal': 'main', 'run': 'run'},
        }))
        self.import_scratch(scratch)

        def run(command):
            result = subprocess.run(
                [sys.executable, '-m', 'fleet.cli', '--config', str(config), command, '--lane-log', '--json'],
                cwd=Path(__file__).resolve().parents[1], env=env, capture_output=True, text=True, timeout=3)
            self.assertTrue(result.stdout, result.stderr)
            return result.returncode, [lane['phase'] for lane in json.loads(result.stdout)['lane_log']['lanes']]

        self.assertEqual(run('status'), (0, ['FREE', 'FREE']))
        self.assertEqual(run('may-start'), (0, ['FREE', 'FREE']))
        for suffix in ('.lock', '.jsonl'):
            with self.subTest(suffix=suffix):
                entry = scratch / (state.slot_key(self.a) + suffix)
                original = entry.read_bytes()
                entry.unlink()
                os.mkfifo(entry)
                self.assertEqual(run('status'), (1, ['UNAVAILABLE', 'FREE']))
                self.assertEqual(run('may-start'), (1, ['UNAVAILABLE', 'FREE']))
                source = self.root / suffix.removeprefix('.')
                source.mkdir()
                os.mkfifo(source / entry.name)
                child = subprocess.run(
                    [sys.executable, '-c',
                     'import json,sys; from fleet.config import load; from fleet.lane_import import import_legacy; '
                     'c=load(sys.argv[1],require_orca=False); c["_state"]=sys.argv[3]; '
                     'print(json.dumps(import_legacy(c,sys.argv[2])))',
                     str(config), str(source), str(self.live['_state'])],
                    cwd=Path(__file__).resolve().parents[1], env=env, capture_output=True, text=True, timeout=3)
                if suffix == '.lock':
                    self.assertEqual(child.returncode, 0, child.stderr)
                    results = json.loads(child.stdout)
                    self.assertEqual(results[self.a]['phase'], 'UNAVAILABLE')
                    self.assertEqual(results[self.b], {'phase': 'FREE', 'seq': 1})
                else:
                    self.assertEqual(child.returncode, 1, child.stderr)
                    self.assertIn('already contains a lane log', child.stderr)
                    self.assertEqual(list(source.iterdir()), [source / entry.name])
                entry.unlink()
                entry.write_bytes(original)

    def test_partial_preview_and_empty_import_work_without_live_state(self):
        with (patch('subprocess.Popen', side_effect=AssertionError('native command')),
              patch('fleet.snapshot.collect', side_effect=AssertionError('live snapshot')),
              patch('fleet.state.write', side_effect=AssertionError('cache write'))):
            code, result = self.preview('may-start', '--json')
            self.assertEqual(code, 1)
            self.assertEqual([x['phase'] for x in result['lane_log']['lanes']], ['UNAVAILABLE'] * 2)
            self.assertFalse(list(self.root.iterdir()))
            self.assertEqual(self.import_scratch()[self.a], {'phase': 'FREE', 'seq': 1})
            for cmd in ('status', 'may-start'):
                code, result = self.preview(cmd, '--json')
                self.assertEqual(code, 0)
                self.assertEqual(result['scope'], 'lane-log capacity preview (partial; full admission unchanged)')
                self.assertNotIn('may_start', result)
                self.assertNotIn('inventory', result)
                self.assertEqual(result['lane_log']['lanes'][0]['last_event'], 'import_free')
                self.assertEqual(result['lane_log']['lanes'][0]['seq'], 1)
            self.assertIn('Lane capacity available', self.preview('may-start')[1])
            self.assertIn('/work/left: FREE (import_free #1)', self.preview('status')[1])
        lock = self.root / (state.slot_key(self.a) + '.lock')
        lock.unlink()
        self.assertEqual(self.preview('may-start', '--json')[0], 1)
        self.assertFalse(lock.exists())

    def test_matching_canonical_and_pointer_hold_without_live_adoption(self):
        row = self.launch_records()
        with patch('subprocess.Popen', side_effect=AssertionError('native command')):
            claim = self.assert_hold()
        self.assertEqual(claim['launches'], claim['last-launch'])
        self.assertEqual(claim['launches']['session_id'], row['session_id'])
        self.assertEqual(claim['launches']['terminal_incarnation_id'], row['terminal_incarnation_id'])
        path = self.root / (state.slot_key(self.a) + '.jsonl')
        self.assertNotIn(b'never copy this', path.read_bytes())
        self.assertEqual(lanelog.read_snapshot(self.c, self.b).phase, 'FREE')

    def test_pointer_without_canonical_is_still_a_claim(self):
        state.write(self.c, 'last-launch', self.launch())
        self.assertEqual(self.assert_hold()['last-launch']['id'], 'A')

    def test_stale_canonical_with_newer_retirement_holds_both_identities(self):
        self.launch_records()
        self.retire(identity='B', retired=True)
        claims = self.assert_hold()
        self.assertEqual(claims['launches']['id'], 'A')
        self.assertEqual(claims['retirements']['launch_id'], 'B')

    def test_completed_restart_with_restored_predecessor_cannot_import_free(self):
        self.launch_records()
        self.retire(stage='launched', next_launch_id='B', retired=True)
        self.assertEqual(self.assert_hold()['retirements']['next_launch_id'], 'B')

    def test_completed_restart_with_no_canonical_keeps_recorded_successor(self):
        self.retire(stage='launched', next_launch_id='B', retired=True)
        self.assertEqual(self.assert_hold()['retirements']['next_launch_id'], 'B')

    def test_later_acceptance_does_not_clear_completed_restart_or_historical_reconcile(self):
        self.launch_records(self.launch('C', at=4))
        self.retire(stage='launched', next_launch_id='B', retired=True)
        state.write(self.c, 'reconciliations', {'B': {'slot': self.a, 'launch_id': 'B', 'at': 3}})
        claims = self.assert_hold()
        self.assertEqual(claims['launches']['id'], 'C')
        self.assertIn('B', claims['reconciliations'])

    def test_exact_durable_legacy_release_still_requires_explicit_reconcile(self):
        self.launch_records()
        self.retire(retired=True)
        state.write(self.c, 'reconciliations', {'A': {'slot': self.a, 'launch_id': 'A', 'at': 3}})
        self.assertIn('retirements', self.assert_hold())

    def test_matching_preparation_preserves_pending_uuid_and_worktree(self):
        row = self.launch_records()
        state.write(self.c, 'launch-preparations', {self.a: {'slot': self.a, 'stage': 'launch-attempted',
                    'worktree': row['worktree'], 'session_id': row['session_id']}})
        prep = self.assert_hold('LEGACY_INPUT_PENDING')['launch-preparations']
        self.assertEqual(prep['session_id'], 'uuid-A')
        self.assertEqual(prep['worktree_id'], 'left')
        self.assertEqual(prep['worktree_path'], self.a)
        self.assertNotIn('launch_id', prep)

    def test_same_ref_successor_does_not_clear_pending_replacement(self):
        self.launch_records(self.launch('C', at=4))
        self.retire(stage='launch-attempted', next_ref='TASK-1', retired=True)
        self.assertIn('retirements', self.assert_hold('LEGACY_INPUT_PENDING'))

    def test_exit_intent_stays_pending_without_live_shell(self):
        self.launch_records()
        self.retire(stage='exit-attempted', session={'id': 'uuid-A'})
        self.assertEqual(self.assert_hold('LEGACY_INPUT_PENDING')['retirements']['session_id'], 'uuid-A')

    def test_queued_ctrl_u_preserves_substep_and_original_uuid(self):
        self.launch_records()
        self.retire(stage='shell-verified-with-residue', session={'id': 'uuid-A'},
                    residue_cleanup={'stage': 'input-attempted', 'reply': 'never copy this'})
        claim = self.assert_hold('LEGACY_INPUT_PENDING')['retirements']
        self.assertEqual(claim['session_id'], 'uuid-A')
        self.assertEqual(claim['cleanup_stage'], 'input-attempted')

    def test_replacement_retirement_retains_both_task_refs(self):
        self.retire(stage='launch-attempted', finished_ref='TASK-1', next_ref='TASK-2')
        claim = self.assert_hold('LEGACY_INPUT_PENDING')['retirements']
        self.assertEqual((claim['finished_ref'], claim['next_ref']), ('TASK-1', 'TASK-2'))

    def test_supervisor_park_request_holds_only_its_named_slot(self):
        state.write(self.c, 'supervisor', {
            'governor': {'active': {'ref': 'TASK-9', 'path': self.a, 'terminal': 'term-left',
                                    'worktree': 'tree-left', 'incarnation_id': 'inc-park',
                                    'launch_id': 'term-left:TASK-9', 'launch_record_id': 'record-A',
                                    'key': 'park-window-A', 'status': 'requested'}},
            'inventory': {'builders': [{'path': self.b, 'connected': True}]},
        })
        claim = self.assert_hold()['supervisor']
        self.assertEqual(claim['slot'], self.a)
        self.assertEqual(claim['terminal'], 'term-left')
        self.assertEqual(claim['terminal_incarnation_id'], 'inc-park')
        self.assertEqual(claim['park_key'], 'park-window-A')
        self.assertEqual((claim['launch_id'], claim['launch_record_id']), ('term-left:TASK-9', 'record-A'))
        self.assertEqual(lanelog.read_snapshot(self.c, self.b).phase, 'FREE')

    def test_conflicting_active_park_paths_do_not_import_either_slot(self):
        for extra in ({'slot': self.b}, {'worktree': {'path': self.b}}):
            with self.subTest(extra=extra):
                state.write(self.c, 'supervisor', {
                    'governor': {'active': {'path': self.a, 'key': 'park-window-A', **extra}},
                })
                self.assertEqual([x['phase'] for x in self.import_scratch().values()],
                                 ['UNAVAILABLE', 'UNAVAILABLE'])
                self.assertFalse(list(self.root.glob('slot-*')))

    def test_empty_receipt_values_are_not_slotless_occupancy(self):
        for name in ('reconciliations', 'parks', 'park-reconciliations', 'stops'):
            state.write(self.c, name, {'old-launch': {}})
        self.assertEqual([x['phase'] for x in self.import_scratch().values()], ['FREE', 'FREE'])

    def test_park_claim_holds_regardless_of_thread_settlement(self):
        for settled, result in ((False, None), (True, 'Main authorized relaunch'), (True, 'PARKED')):
            with self.subTest(settled=settled, result=result), tempfile.TemporaryDirectory() as root:
                c = self.c
                self.c = {**c, '_state': root}
                try:
                    self.launch_records(self.launch('C', at=4))
                    state.write(self.c, 'parks', {'A': {'launch_id': 'A', 'slot': self.a, 'at': 3,
                                'attempt': 'A/reopened', 'message_id': 'msg_park', 'resume_note': 'pad-note',
                                'recorded': True, 'body': 'PARKED'}})
                    state.write(self.c, 'threads-TASK-1', {'TASK-1': {'attempts': {'A': {
                        'settled': settled, 'result': result}}}})
                    park = self.assert_hold()['parks']['A']
                    self.assertEqual(park['resume_note'], 'pad-note')
                    self.assertEqual(park['attempt'], 'A/reopened')
                    self.assertEqual(park['message_id'], 'msg_park')
                finally:
                    self.c = c

    def test_unlocated_stop_guard_holds_every_slot_without_a_launch_receipt(self):
        row = {'ref': 'TASK-1', 'token': 'stop-A', 'at': 1}
        state.write(self.c, 'stops', {'launch-A': row})
        claims = self.assert_hold('LEGACY_INPUT_PENDING')
        self.assertEqual(claims['stops'], {'launch-A': {
            'ref': 'TASK-1', 'token': 'stop-A', 'digest': lane_import.sha256(
                json.dumps(row, sort_keys=True).encode('ascii')).hexdigest(),
        }})
        other = lanelog.read_snapshot(self.c, self.b)
        self.assertEqual(other.phase, 'LEGACY_INPUT_PENDING')
        self.assertEqual(other.evidence['claims'], claims)

    def test_unlocated_park_reconciliation_cannot_prove_either_slot_empty(self):
        state.write(self.c, 'park-reconciliations', {'request': {
            'id': 'request', 'launch_id': 'A', 'park_key': 'park-window-A'}})
        result = self.import_scratch()
        self.assertEqual([row['phase'] for row in result.values()], ['LEGACY_UNRESOLVED'] * 2)
        claim = lanelog.read_snapshot(self.c, self.b).evidence['claims']['park-reconciliations']['request']
        self.assertEqual(claim['park_key'], 'park-window-A')

    def test_partial_import_refuses_a_second_import_before_filling_missing_lanes(self):
        blocker = self.root / (state.slot_key(self.b) + '.lock')
        blocker.mkdir()
        result = self.import_scratch()
        self.assertEqual(result[self.a], {'phase': 'FREE', 'seq': 1})
        self.assertEqual(result[self.b]['phase'], 'UNAVAILABLE')
        blocker.rmdir()
        path = self.root / (state.slot_key(self.a) + '.jsonl')
        contents = path.read_bytes()
        for refreshed in (False, True):
            with self.subTest(refreshed=refreshed):
                if refreshed:
                    self.launch_records()
                with self.assertRaisesRegex(ValueError, 'use a fresh copy'):
                    self.import_scratch()
                self.assertEqual(path.read_bytes(), contents)
                self.assertFalse(blocker.exists())
                self.assertFalse(blocker.with_suffix('.jsonl').exists())
                code, result = self.preview('may-start', '--json')
                self.assertEqual(code, 1)
                self.assertFalse(result['lane_capacity_available'])

    def test_corrupt_legacy_json_never_commits_a_free_event(self):
        (self.root / 'last-launch.json').write_text('{')
        self.assertEqual(self.import_scratch()[self.a]['phase'], 'UNAVAILABLE')
        self.assertEqual(self.preview('may-start', '--json')[0], 1)

    def test_duplicate_slot_member_cannot_hide_claim_from_import(self):
        (self.root / 'launches.json').write_text(
            '{' + json.dumps(self.a) + ':' + json.dumps(self.launch()) + ',' + json.dumps(self.a) + ':{}}')
        self.assertEqual(self.import_scratch()[self.a]['phase'], 'UNAVAILABLE')
        self.assertEqual(self.preview('may-start', '--json')[0], 1)

    def test_missing_source_is_not_created_or_imported_free(self):
        missing = self.root / 'not-copied'
        self.assertEqual(self.import_scratch(missing)[self.a]['phase'], 'UNAVAILABLE')
        self.c['_state'] = missing
        self.assertFalse(missing.exists())
        self.assertEqual(self.preview('may-start', '--json')[0], 1)

    def test_miskeyed_launch_cannot_disappear_from_declared_slot(self):
        for key in (self.b, '/work/former'):
            with self.subTest(key=key):
                state.write(self.c, 'launches', {key: self.launch()})
                self.assertEqual(self.import_scratch()[self.a]['phase'], 'UNAVAILABLE')
                self.assertEqual(self.preview('may-start', '--json')[0], 1)

    def test_bad_slot_map_key_cannot_hide_pending_exit(self):
        for key in ('', 'relative', '/work/left/..', '/work/left/', '//work/left'):
            with self.subTest(key=key):
                state.write(self.c, 'retirements', {key: {'launch_id': 'A', 'stage': 'exit-attempted'}})
                self.assertEqual(self.import_scratch()[self.a]['phase'], 'UNAVAILABLE')
                self.assertEqual(self.preview('may-start', '--json')[0], 1)

    def test_busy_slot_ignores_invalid_holder_diagnostics(self):
        with state.slot_lock(self.c, self.a):
            state.write(self.c, state.slot_key(self.a) + '-holder', ['bad sidecar'])
            result = self.import_scratch()
        self.assertEqual(result[self.a], {'phase': 'UNAVAILABLE', 'reason': 'LauncherBusy'})
        self.assertEqual(result[self.b], {'phase': 'FREE', 'seq': 1})

    def test_malformed_slot_lock_does_not_stop_other_slots(self):
        (self.root / (state.slot_key(self.a) + '.lock')).mkdir()
        result = self.import_scratch()
        self.assertEqual(result[self.a]['phase'], 'UNAVAILABLE')
        self.assertEqual(result[self.b], {'phase': 'FREE', 'seq': 1})

    def reserve_and_cancel(self, seq):
        with lanelog.locked(self.c, self.a) as log:
            log.append('reserve', {'launch_id': 'core', 'ref': 'TASK-1', 'session_id': 'uuid',
                                   'request': {'argv': ['omp', '--session-id', 'uuid'],
                                               'journal_dir': '/s', 'authority': {'proof': 1}}}, expected_seq=seq)
            log.append('cancel_reservation', {'launch_id': 'core', 'reason': 'cancelled'}, expected_seq=seq + 1)

    def test_core_reserve_then_cancel_is_not_a_completed_import(self):
        self.reserve_and_cancel(0)
        self.launch_records()
        path = self.root / (state.slot_key(self.a) + '.jsonl')
        unchanged = path.read_bytes()
        with self.assertRaisesRegex(ValueError, 'use a fresh copy'):
            self.import_scratch()
        self.assertEqual(self.preview('may-start', '--json')[0], 1)
        self.assertEqual(path.read_bytes(), unchanged)

    def test_later_events_do_not_erase_import_origin(self):
        self.import_scratch()
        self.reserve_and_cancel(1)
        code, result = self.preview('may-start', '--json')
        self.assertEqual(code, 0)
        self.assertEqual(result['lane_log']['lanes'][0]['last_event'], 'cancel_reservation')

    def test_native_pending_input_withholds_even_with_another_free_slot(self):
        self.import_scratch()
        slot = state.slot_key(self.a)
        launch = {'launch_id': 'A'}
        native = {'slot': slot, 'session_id': 'uuid'}
        target = {'terminal': 'left-terminal', 'incarnation': 'left-incarnation'}
        observation = {'observed_slot': slot, 'observed_session_id': 'uuid'}

        def assert_preview(phase, seq, kind):
            code, result = self.preview('may-start', '--json')
            self.assertEqual(code, 1)
            self.assertFalse(result['lane_capacity_available'])
            self.assertEqual(result['lane_log']['occupied'], 1)
            left, right = result['lane_log']['lanes']
            self.assertEqual((left['phase'], left['seq'], left['last_event']), (phase, seq, kind))
            self.assertEqual(right['phase'], 'FREE')
            self.assertIn('Lane capacity withheld', self.preview('may-start')[1])

        with lanelog.locked(self.c, self.a) as log:
            log.append('reserve', launch | {'ref': 'TASK-1', 'session_id': 'uuid',
                       'request': {'argv': ['omp', '--session-id', 'uuid'], 'journal_dir': '/s',
                                   'authority': {'proof': 1}}}, expected_seq=1)
            log.append('dispatch_intent', launch | {'intent': native | {'mode': 'create'}}, expected_seq=2)
        assert_preview('DISPATCHING', 3, 'dispatch_intent')

        with lanelog.locked(self.c, self.a) as log:
            log.append('dispatch_accepted', launch | target | observation | {'observed_seq': 3,
                       'evidence': launch | native | target | {'intent_seq': 3,
                       'disposition': 'DISPATCH-ACCEPTED', 'proof': {'native': 'exact'}}}, expected_seq=3)
            log.append('started', launch | observation | {'observed_seq': 4,
                       'proof': {'journal': 'uuid'}}, expected_seq=4)
        self.assertTrue(self.preview('may-start', '--json')[1]['lane_capacity_available'])

        with lanelog.locked(self.c, self.a) as log:
            log.append('retire_intent', launch | {'intent': native | target | {'mode': 'exit'}}, expected_seq=5)
        assert_preview('RETIRING', 6, 'retire_intent')

    def test_busy_or_corrupt_log_withholds_without_repair(self):
        self.import_scratch()
        with state.slot_lock(self.c, self.a):
            code, result = self.preview('may-start', '--json')
        self.assertEqual(code, 1)
        self.assertIn('slot lease busy', ' '.join(result['reasons']))
        path = self.root / (state.slot_key(self.a) + '.jsonl')
        corrupt = path.read_bytes() + b'not-json\n'
        path.write_bytes(corrupt)
        code, result = self.preview('status', '--json')
        self.assertEqual(code, 1)
        self.assertIn('lane log unreadable', ' '.join(result['lane_log']['errors']))
        self.assertEqual(path.read_bytes(), corrupt)

    def test_distinct_occupied_slots_count_even_with_duplicate_path_and_launch_id(self):
        self.c['builder']['slots'] = [self.a, self.a, self.b]
        state.write(self.c, 'launches', {self.a: self.launch(), self.b: {
            **self.launch(), 'worktree': {'path': self.b, 'id': 'right'}}})
        self.assertEqual(list(self.import_scratch()), [self.a, self.b])
        result = self.preview('may-start', '--json')[1]
        self.assertEqual(result['lane_log']['occupied'], 2)
        self.assertIn('builder cap reached', result['reasons'])
