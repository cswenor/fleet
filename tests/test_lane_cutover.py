import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from fleet import lane_cutover, lane_import, lane_preview, lanelog, launcher, state


class LaneCutoverTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name).resolve()
        self.slots = [str(self.root / name) for name in ('left', 'right')]
        for path in self.slots:
            Path(path).mkdir()
        self.c = {'repo': 'team/fleet', 'orca_repo_id': 'orca-repo', 'pad_workspace': 'test-space',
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

    def claims(self, pad_ref='TASK-9'):
        with patch.object(lane_cutover.steering, '_main', return_value='main'):
            return lane_cutover.claims(self.c, pad_ref=pad_ref)

    def attest(self, evidence='STOP old settled by replacement; PARK older handed off on Pad',
               *, digest=None, pad_ref='TASK-9'):
        with (patch.object(lane_cutover.steering, '_main', return_value='main'),
              patch.object(lane_cutover.health, 'collect', return_value=self.inventory)):
            return lane_cutover.attest(self.c, self.claims()['claim_digest'] if digest is None else digest,
                                      evidence, pad_ref=pad_ref)

    def native_roster(self, panes=(), *, omitted=()):
        trees = [{**row, 'repoId': self.c['orca_repo_id']} for row in self.inventory['worktrees']]

        def query(_, target, *args):
            field, rows = ('worktrees', trees) if target == 'worktree' else ('terminals', list(panes))
            return {field: rows, 'totalCount': len(rows), 'truncated': False,
                    'hostScope': {'omittedHostIds': list(omitted)}}

        return patch.multiple(lane_cutover, resolve_orca=lambda _: 'test-native'), patch.object(
            lane_cutover.health, 'orca', side_effect=query)

    def former_lane(self):
        former = str(self.root / 'matters-lane3')
        launch = {**self.launch, 'id': 'former-last', 'terminal': 'former-pane',
                  'terminal_incarnation_id': 'former-incarnation', 'session_id': 'former-session',
                  'worktree': {'path': former, 'id': 'former-tree'}}
        state.write(self.c, 'last-launch', launch)
        state.write(self.c, 'launches', {self.left: self.launch, former: launch})
        state.write(self.c, 'launch-preparations', {former: {'stage': 'launched', 'action': 'task-branch'}})
        state.write(self.c, 'retirements', {former: {
            'stage': 'launched', 'launch_id': 'former-old', 'next_launch_id': 'former-last',
            'terminal': 'former-old-pane', 'terminal_incarnation_id': 'former-old-incarnation'}})
        return former

    def attest_former(self, *, extra=''):
        reviewed = self.claims()
        resolver, roster = self.native_roster()
        with resolver, roster:
            self.attest(' '.join(('STOP old PARK older', extra, *reviewed['former_receipt_digests'])),
                        digest=reviewed['claim_digest'])
        return reviewed

    def scratch(self, label):
        return shutil.copytree(self.c['_state'], self.root / label, ignore=shutil.ignore_patterns('*.lock'))

    def import_child(self, scratch, *, env=None):
        config = {**self.c, '_state': str(self.c['_state'])}
        return subprocess.run(
            [sys.executable, '-c', 'import json, sys; from fleet.lane_import import import_legacy; '
             'print(import_legacy(json.loads(sys.argv[1]), sys.argv[2]))', json.dumps(config), str(scratch)],
            capture_output=True, text=True, timeout=5, env=env)

    def test_former_disposition_fresh_import_checks_exact_receipts_and_never_touches_canonical(self):
        former = self.former_lane()
        reviewed = self.claims()
        self.assertEqual({row['source'] for row in reviewed['former_slots'][former]},
                         {'last-launch', 'launches', 'launch-preparations', 'retirements'})
        resolver, roster = self.native_roster()
        with resolver, roster, self.assertRaisesRegex(ValueError, 'exact former receipt digests'):
            self.attest(digest=reviewed['claim_digest'])
        self.attest_former()
        scratch = self.scratch('valid')
        canonical = self.c['_state']
        canonical.chmod(0o750)  # Legacy directory() would reset this even with an existing lock.
        before = {p.name: (p.read_bytes(), p.stat().st_mode, p.stat().st_mtime_ns) for p in canonical.iterdir()}
        resolver, roster = self.native_roster()
        with resolver, roster:
            imported = lane_import.import_legacy(self.c, scratch)
        self.assertEqual(imported, {slot: {'phase': 'FREE', 'seq': 1} for slot in self.slots})
        self.assertFalse((scratch / (state.slot_key(former) + '.jsonl')).exists())
        self.assertEqual(stat.S_IMODE(canonical.stat().st_mode), 0o750)
        self.assertEqual({p.name: (p.read_bytes(), p.stat().st_mode, p.stat().st_mtime_ns)
                          for p in canonical.iterdir()}, before)

    def test_old_scratch_proof_cannot_import_during_real_lease_or_after_uncertain_native_check(self):
        self.former_lane()
        self.attest_former()
        scratch = self.scratch('old-proof')
        for name in ('supervisor', 'launcher'):
            with self.subTest(held=name), state.lock(self.c, name, track_holder=False):
                refused = self.import_child(scratch)
                self.assertEqual(refused.returncode, 1, refused.stdout)
                self.assertIn(f'fleet {name} already running', refused.stderr)
                self.assertFalse(list(scratch.glob('slot-*')))
        env = {**os.environ, 'PATH': str(self.root / 'no-bin')}
        env.pop('ORCA_CLI_COMMAND', None)
        refused = self.import_child(scratch, env=env)
        self.assertEqual(refused.returncode, 1, refused.stdout)
        self.assertIn('set orca to the absolute Orca CLI path', refused.stderr)
        self.assertFalse(list(scratch.glob('slot-*')))
        for pane in (
                {'handle': 'former-pane', 'incarnationId': 'other', 'worktreePath': None, 'worktreeId': None},
                {'handle': 'other', 'incarnationId': 'former-old-incarnation', 'worktreePath': None, 'worktreeId': None},
                {'handle': 'other', 'incarnationId': 'other', 'worktreePath': None, 'worktreeId': 'former-tree'}):
            resolver, roster = self.native_roster([pane])
            with resolver, roster, self.assertRaisesRegex(ValueError, 'matching Orca pane'):
                lane_import.import_legacy(self.c, scratch)
            self.assertFalse(list(scratch.glob('slot-*')))
        resolver, roster = self.native_roster(omitted=('other-host',))
        with resolver, roster, self.assertRaisesRegex(ValueError, 'incomplete Orca roster'):
            lane_import.import_legacy(self.c, scratch)
        self.assertFalse(list(scratch.glob('slot-*')))

    def test_former_import_refuses_changed_canonical_receipt_and_missing_lease_or_root(self):
        former = self.former_lane()
        self.attest_former()
        scratch = self.scratch('old-copy')
        canonical = self.c['_state']
        prep = state.read(self.c, 'launch-preparations')
        state.write(self.c, 'launch-preparations', {**prep, former: {**prep[former], 'changed': True}})
        with self.assertRaisesRegex(ValueError, 'canonical claims or disposition changed'):
            lane_import.import_legacy(self.c, scratch)
        state.write(self.c, 'launch-preparations', prep)
        (canonical / 'launcher.lock').unlink()
        with self.assertRaisesRegex(ValueError, 'existing canonical state'):
            lane_import.import_legacy(self.c, scratch)
        self.assertFalse((canonical / 'launcher.lock').exists())
        canonical.rename(self.root / 'saved-canonical')
        with self.assertRaisesRegex(ValueError, 'existing canonical state'):
            lane_import.import_legacy(self.c, scratch)
        self.assertFalse(canonical.exists())
        self.assertFalse(list(scratch.glob('slot-*')))

    def test_superseded_governor_park_cannot_hide_older_pending_retirement(self):
        former = self.former_lane()
        row = {'key': 'former-request', 'path': former, 'status': 'superseded',
               'launch_id': 'governor-launch', 'launch_record_id': 'older-launch',
               'terminal': 'older-pane', 'incarnation_id': 'older-incarnation',
               'resolution': {'next_launch_id': 'interrupted-successor', 'retirement': {
                   'stage': 'launch-attempted', 'launch_id': 'older-launch', 'terminal': 'older-pane',
                   'terminal_incarnation_id': 'older-incarnation'}}}
        state.write(self.c, 'supervisor', {'governor': {'parked': [row]}})
        reviewed = self.claims()
        archived = next(r for r in reviewed['former_slots'][former] if r['key'] == row['key'])
        self.assertEqual(archived['next_launch_id'], 'interrupted-successor')
        self.assertEqual((archived['retirement']['launch_id'], archived['retirement']['stage']),
                         ('older-launch', 'launch-attempted'))
        with self.assertRaisesRegex(ValueError, 'unresolved archived governor PARK former-request'):
            self.attest_former(extra='governor-launch former-request')
        self.assertFalse((self.c['_state'] / 'lane-cutover.json').exists())

    def test_former_builder_park_requires_a_recorded_native_send_outcome(self):
        former = self.former_lane()
        parks = state.read(self.c, 'parks')
        pending = {'slot': former, 'launch_id': 'former-last', 'status': 'sending',
                   'resume_note': 'former-note'}
        state.write(self.c, 'parks', {**parks, 'former-last': pending})
        with self.assertRaisesRegex(ValueError, 'unresolved former builder PARK'):
            self.attest_former(extra='former-last')
        resolved = {**pending, 'status': 'sent', 'message_id': 'msg-former'}
        state.write(self.c, 'parks', {**parks, 'former-last': resolved})
        reviewed = self.attest_former(extra='former-last')
        claim = next(row for row in reviewed['former_slots'][former] if row['source'] == 'parks')
        self.assertEqual((claim['stage'], claim['message_id']), ('sent', 'msg-former'))
        scratch = self.scratch('park-resolved')
        resolver, roster = self.native_roster()
        with resolver, roster:
            self.assertEqual([row['phase'] for row in lane_import.import_legacy(self.c, scratch).values()],
                             ['FREE', 'FREE'])

    def test_exact_disposition_imports_free_without_rewriting_history(self):
        stops = state.read(self.c, 'stops')
        parks = state.read(self.c, 'parks')
        self.attest()
        scratch = self.root / 'scratch'
        shutil.copytree(self.c['_state'], scratch)
        imported = lane_import.import_legacy(self.c, scratch)
        self.assertEqual(list(imported.values()), [{'phase': 'FREE', 'seq': 1}] * 2)
        logged = {**self.c, '_state': scratch}
        proof = lanelog.read_snapshot(logged, self.left).evidence
        self.assertEqual(proof['disposition'], 'LEGACY-RELEASED')
        self.assertEqual((proof['proof']['pad_workspace'], proof['proof']['pad_ref']), ('test-space', 'TASK-9'))
        view, _ = lane_preview.supervise(logged, self.inventory, repo_id=None)
        self.assertTrue(view['lane_capacity_available'])
        self.inventory['panes'] = [{'path': self.left, 'terminal': 'unexpected-shell'}]
        view, _ = lane_preview.supervise(logged, self.inventory, repo_id=None)
        self.assertFalse(view['lane_capacity_available'])
        self.assertEqual(state.read(self.c, 'stops'), stops)
        self.assertEqual(state.read(self.c, 'parks'), parks)

    def test_stale_missing_or_malformed_attestation_retains_holds(self):
        self.attest()
        for change in ('receipt changed', 'attestation missing', 'attestation ambiguous', 'repo changed',
                       'pad ref missing', 'pad ref malformed', 'pad ref changed', 'pad workspace changed',
                       'receipt workspace missing', 'unbound receipt version'):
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
                elif change.startswith('pad ref'):
                    document = json.loads(receipt.read_text())
                    if change == 'pad ref missing':
                        del document['pad_ref']
                    else:
                        document['pad_ref'] = 'PLAN-9' if change == 'pad ref malformed' else 'TASK-10'
                    receipt.write_text(json.dumps(document))
                elif change == 'pad workspace changed':
                    config = {**self.c, 'pad_workspace': 'another-space'}
                elif change in ('receipt workspace missing', 'unbound receipt version'):
                    document = json.loads(receipt.read_text())
                    if change == 'receipt workspace missing':
                        del document['pad_workspace']
                    else:
                        document['version'] = 1
                    receipt.write_text(json.dumps(document))
                else:
                    config = {**self.c, 'orca_repo_id': 'other'}
                rows = lane_import.import_legacy(config, scratch)
                self.assertEqual([row['phase'] for row in rows.values()], ['LEGACY_INPUT_PENDING'] * 2)

    def test_log_mode_and_non_main_cannot_review_or_attest(self):
        for config, reason in (({**self.c, 'lane_log': 'log'}, 'requires legacy mode'),
                               ({**self.c, 'coordinator': {'terminal': 'main'}}, 'configured Main')):
            with self.subTest(reason=reason), patch.dict('os.environ', ORCA_TERMINAL_HANDLE='builder'):
                with self.assertRaisesRegex(ValueError, reason):
                    lane_cutover.claims(config, pad_ref='TASK-9')
                with self.assertRaisesRegex(ValueError, reason):
                    lane_cutover.attest(config, 'unreviewed', 'STOP old', pad_ref='TASK-9')
                self.assertIsNone(state.read(self.c, 'lane-cutover'))

    def test_rejects_missing_or_malformed_pad_ref(self):
        for pad_ref in ('', 'PLAN-9', 'TASK-0', 'TASK-9 ', 'TASK-９'):
            with self.subTest(pad_ref=pad_ref):
                with self.assertRaisesRegex(ValueError, 'claims requires --pad-ref TASK-N'):
                    self.claims(pad_ref)
                with self.assertRaisesRegex(ValueError, 'attest requires --pad-ref TASK-N'):
                    self.attest(pad_ref=pad_ref)
        self.assertIsNone(state.read(self.c, 'lane-cutover'))

    def test_attest_rejects_digest_for_another_pad_task(self):
        reviewed = self.claims('TASK-9')
        self.assertEqual((reviewed['pad_workspace'], reviewed['pad_ref']), ('test-space', 'TASK-9'))
        with self.assertRaisesRegex(ValueError, 'check the Pad workspace and --pad-ref'):
            self.attest(pad_ref='TASK-10', digest=reviewed['claim_digest'])
        self.assertIsNone(state.read(self.c, 'lane-cutover'))
        self.attest(pad_ref='TASK-9', digest=reviewed['claim_digest'])

    def test_log_projection_and_admission_use_workspace_even_after_a_reservation(self):
        self.attest()
        scratch = self.root / 'scratch'
        shutil.copytree(self.c['_state'], scratch)
        lane_import.import_legacy(self.c, scratch)
        logged = {**self.c, '_state': scratch, 'lane_log': 'log'}
        stale = {**logged, 'pad_workspace': 'other-space'}
        for seq in (1, 2, 3):
            with self.subTest(seq=seq):
                view, _ = lane_preview.supervise(stale, self.inventory, repo_id=None)
                self.assertFalse(view['lane_capacity_available'])
                self.assertEqual([row['phase'] for row in view['lanes']], ['UNAVAILABLE'] * 2)
                self.assertIn("expected 'test-space'", view['errors'][0])
                with self.assertRaisesRegex(ValueError, 'pad_workspace does not match'):
                    launcher._lane_admission(stale, None, None)
                view, _ = lane_preview.supervise(logged, self.inventory, repo_id=None)
                self.assertTrue(view['lane_capacity_available'])
                launcher._lane_admission(logged, None, None)
            if seq == 1:
                with lanelog.locked(logged, self.left, existing=True) as log:
                    log.append('reserve', {'launch_id': 'launch', 'ref': 'TASK-42', 'session_id': 'session',
                                           'request': {'argv': ['omp', '--session-id', 'session'],
                                                       'journal_dir': '/journal',
                                                       'authority': {'id': 'approved'}, 'branch': 'task-42',
                                                       'worktree': self.left}}, expected_seq=seq)
            elif seq == 2:
                with lanelog.locked(logged, self.left, existing=True) as log:
                    log.append('cancel_reservation', {'launch_id': 'launch', 'reason': 'not dispatched'},
                               expected_seq=seq)

    def test_requires_all_slots_empty_and_exact_stop_named(self):
        self.inventory['panes'] = [{'path': self.slots[1], 'terminal': 'ready-shell'}]
        with self.assertRaisesRegex(ValueError, 'complete and empty'):
            self.attest()
        self.inventory['panes'].clear()
        worktree = self.inventory['worktrees'].pop()
        with self.assertRaisesRegex(ValueError, 'exact registered worktree'):
            self.attest()
        self.inventory['worktrees'].append(worktree)
        with self.assertRaisesRegex(ValueError, 'exact STOP launch IDs: old; .* EXACT-IDS: old'):
            self.attest('STOP old, PARK older')
        with self.assertRaisesRegex(ValueError, 'one line of printable'):
            self.attest('STOP old\nPARK older')
        with self.assertRaisesRegex(ValueError, 'exact PARK launch IDs: older'):
            self.attest('STOP old is settled')
        self.assertIsNone(state.read(self.c, 'lane-cutover'))

    def test_new_historical_park_cannot_be_covered_by_stale_review(self):
        before = self.claims()
        self.assertEqual(before['stop_ids'], ['old'])
        self.assertEqual(before['park_ids'], ['older'])
        self.assertEqual(before['slots'][self.left]['launches']['id'], 'current')
        parks = state.read(self.c, 'parks')
        state.write(self.c, 'parks', {**parks, 'later': {'slot': self.slots[1], 'resume_note': 'later-note'}})
        with self.assertRaisesRegex(ValueError, 'claim digest changed'):
            self.attest(digest=before['claim_digest'])
        self.assertIsNone(state.read(self.c, 'lane-cutover'))
        after = self.claims()
        self.assertEqual(after['park_ids'], ['later', 'older'])
        with self.assertRaisesRegex(ValueError, 'exact PARK launch IDs: later'):
            self.attest(digest=after['claim_digest'])
        self.attest('STOP old and PARK older and later released per Pad', digest=after['claim_digest'])

    def test_park_reconciliation_without_builder_park_requires_its_launch_id(self):
        state.write(self.c, 'park-reconciliations', {
            'request': {'id': 'request', 'launch_id': 'governor-park', 'park_key': 'window'},
        })
        reviewed = self.claims()
        self.assertEqual(reviewed['park_ids'], ['governor-park', 'older'])
        with self.assertRaisesRegex(ValueError, 'exact PARK launch IDs: governor-park'):
            self.attest('STOP old and PARK older and request disposed on Pad', digest=reviewed['claim_digest'])
        self.assertIsNone(state.read(self.c, 'lane-cutover'))
        with self.assertRaisesRegex(ValueError, 'exact PARK request IDs: window'):
            self.attest('STOP old PARK older governor-park disposed on Pad', digest=reviewed['claim_digest'])
        self.attest('STOP old PARK older governor-park window disposed on Pad', digest=reviewed['claim_digest'])

    def test_governor_parked_history_is_bound_even_without_park_receipts(self):
        before = self.claims()
        row = {'key': 'window-park', 'path': self.left, 'ref': 'TASK-3', 'status': 'parked',
               'launch_record_id': 'governor-only', 'launch_id': 'governor-only',
               'resolution': {'evidence': 'not part of public claim summary'}}
        state.write(self.c, 'supervisor', {'governor': {'active': None, 'parked': [row]}})
        with self.assertRaisesRegex(ValueError, 'claim digest changed'):
            self.attest(digest=before['claim_digest'])
        reviewed = self.claims()
        self.assertEqual(reviewed['park_ids'], ['governor-only', 'older'])
        claim = reviewed['slots'][self.left]['governor-park-history']['window-park']
        self.assertEqual(claim['launch_record_id'], 'governor-only')
        self.assertEqual(claim['stage'], 'parked')
        self.assertNotIn('resolution', claim)
        with self.assertRaisesRegex(ValueError, 'exact PARK launch IDs: governor-only'):
            self.attest(digest=reviewed['claim_digest'])
        self.attest('STOP old PARK older governor-only window-park disposed on Pad', digest=reviewed['claim_digest'])

        for label, entries, phase in (
                ('exact', [row], 'FREE'),
                ('changed history', [{**row, 'status': 'superseded'}], 'LEGACY_INPUT_PENDING'),
                ('duplicate key', [row, row], 'UNAVAILABLE')):
            with self.subTest(label=label), tempfile.TemporaryDirectory(dir=self.root) as dest:
                scratch = Path(dest) / 'copy'
                shutil.copytree(self.c['_state'], scratch)
                state.write({**self.c, '_state': scratch}, 'supervisor', {'governor': {'parked': entries}})
                self.assertEqual(lane_import.import_legacy(self.c, scratch)[self.left]['phase'], phase)

    def test_archived_governor_park_alone_requires_former_disposition_without_live_slot(self):
        former = str(self.root / 'retired')
        row = {'key': 'former-request', 'path': former, 'status': 'parked',
               'launch_id': 'former-pane:TASK-1', 'incarnation_id': 'former-incarnation'}
        state.write(self.c, 'supervisor', {'governor': {'active': None, 'parked': [row]}})
        reviewed = self.claims()
        claim = reviewed['former_slots'][former][0]
        self.assertEqual((claim['source'], claim['key']), ('governor-park-history', 'former-request'))
        scratch = self.scratch('before-former')
        with self.assertRaisesRegex(ValueError, 'matching former-slot disposition'):
            lane_import.import_legacy(self.c, scratch)
        self.assertFalse(list(scratch.glob('slot-*')))
        self.attest_former(extra='former-pane:TASK-1 former-request')
        scratch = self.scratch('after-former')
        resolver, roster = self.native_roster()
        with resolver, roster:
            self.assertEqual(list(lane_import.import_legacy(self.c, scratch).values()),
                             [{'phase': 'FREE', 'seq': 1}] * 2)

    def test_governor_park_uses_request_identity_not_absent_or_stale_receipt(self):
        for slot_receipt in (None, 'stale-receipt'):
            with self.subTest(slot_receipt=slot_receipt), tempfile.TemporaryDirectory(dir=self.root) as dest:
                row = {'key': 'quota:1:pane:TASK-3', 'path': self.left, 'ref': 'TASK-3',
                       'launch_record_id': slot_receipt, 'launch_id': 'pane:TASK-3',
                       'terminal': 'pane', 'incarnation_id': 'original-pane', 'status': 'parked'}
                state.write(self.c, 'supervisor', {'governor': {'active': None, 'parked': [row]}})
                reviewed = self.claims()
                self.assertEqual(reviewed['park_ids'], ['older', 'pane:TASK-3'])
                self.assertEqual(reviewed['park_request_ids'], [row['key']])
                with self.assertRaisesRegex(ValueError, 'exact PARK launch IDs'):
                    self.attest('STOP old PARK older stale-receipt', digest=reviewed['claim_digest'])
                with self.assertRaisesRegex(ValueError, 'exact PARK request IDs'):
                    self.attest('STOP old PARK older pane:TASK-3', digest=reviewed['claim_digest'])
                self.attest(f"STOP old PARK older pane:TASK-3 {row['key']} disposed on Pad",
                            digest=reviewed['claim_digest'])
                scratch = Path(dest) / 'copy'
                shutil.copytree(self.c['_state'], scratch)
                self.assertEqual(lane_import.import_legacy(self.c, scratch)[self.left]['phase'], 'FREE')

    def test_attestation_releases_reviewed_retirement_history_without_rewriting_it(self):
        retirements = {self.left: {'stage': 'launch-attempted', 'launch_id': 'old',
                                   'next_ref': 'TASK-2', 'at': 10}}
        state.write(self.c, 'retirements', retirements)
        reviewed = self.claims()
        self.assertEqual(reviewed['slots'][self.left]['retirements']['stage'], 'launch-attempted')
        scratch = self.root / 'before'
        shutil.copytree(self.c['_state'], scratch)
        self.assertEqual(lane_import.import_legacy(self.c, scratch)[self.left]['phase'], 'LEGACY_INPUT_PENDING')

        self.attest('STOP old and PARK older plus interrupted retirement dispositions on Pad',
                    digest=reviewed['claim_digest'])
        scratch = self.root / 'after'
        shutil.copytree(self.c['_state'], scratch)
        self.assertEqual(lane_import.import_legacy(self.c, scratch)[self.left]['phase'], 'FREE')
        self.assertEqual(state.read(self.c, 'retirements'), retirements)

    def test_refuses_unresolved_legacy_claims_even_with_empty_inventory(self):
        for name, value, reason in (
                ('supervisor', {'governor': {'active': {'path': self.left}}}, 'active legacy PARK'),
                ('launch-preparations', {self.left: {'stage': 'launch-attempted'}}, 'unresolved legacy dispatch'),
                ('reconciliations', {}, 'unresolved legacy launch')):
            with self.subTest(name=name):
                prior = state.read(self.c, name, {})
                state.write(self.c, name, value)
                with self.assertRaisesRegex(ValueError, reason):
                    self.attest()
                self.assertIsNone(state.read(self.c, 'lane-cutover'))
                state.write(self.c, name, prior)
