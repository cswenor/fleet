import json
from pathlib import Path
import shutil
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
        self.c = {'repo': 'team/fleet', 'root': str(self.root), 'orca_repo_id': 'orca-repo',
                  'pad_workspace': 'test-space', 'coordinator': {'terminal': 'main'},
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

    def claims(self, pad_ref='TASK-9', **options):
        with patch.object(lane_cutover.steering, '_main', return_value='main'):
            return lane_cutover.claims(self.c, pad_ref=pad_ref, **options)

    def attest(self, evidence='STOP old settled by replacement; PARK older handed off on Pad',
               *, digest=None, pad_ref='TASK-9', **options):
        with (patch.object(lane_cutover.steering, '_main', return_value='main'),
              patch.object(lane_cutover.health, 'collect', return_value=self.inventory)):
            reviewed = self.claims(**options)['claim_digest'] if digest is None else digest
            return lane_cutover.attest(self.c, reviewed, evidence, pad_ref=pad_ref, **options)

    def former_launch(self):
        former = str(self.root / 'former')
        launch = {**self.launch, 'id': 'former-launch', 'terminal': 'former-pane',
                  'terminal_incarnation_id': 'former-incarnation', 'worktree': {'path': former}}
        state.write(self.c, 'launches', {self.left: self.launch, former: launch})
        return former, launch

    def test_former_dispositions_bind_history_without_importing_lanes(self):
        former, launch = self.former_launch()
        old_id = 'former-successor'
        reconciliations = {'current': self.reconciliation,
                           old_id: {'slot': former, 'launch_id': old_id}}
        state.write(self.c, 'reconciliations', reconciliations)
        state.write(self.c, 'retirements', {former: {
            'stage': 'launched', 'launch_id': 'predecessor', 'next_launch_id': old_id}})
        state.write(self.c, 'launch-preparations', {former: {'stage': 'launched', 'session_id': 'session'}})
        exited = (former, launch['id'], 'EXITED-ATTESTED', 'Observed the exact OMP process exit')
        reconciled = (former, old_id, 'RECONCILED', 'Exact reconciliation in legacy receipts')
        with self.assertRaisesRegex(ValueError, 'unconfigured slots'):
            self.claims()
        with self.assertRaisesRegex(ValueError, 'requires dispositions for .*former-successor'):
            self.claims(former_slots=[exited])
        with self.assertRaisesRegex(ValueError, 'no exact reconciliation'):
            self.claims(former_slots=[exited[:2] + reconciled[2:], reconciled])
        with self.assertRaisesRegex(ValueError, 'not a former slot'):
            self.claims(former_slots=[exited, reconciled, (self.left, 'current', *reconciled[2:])])
        reviewed = self.claims(former_slots=[reconciled, exited])
        self.assertEqual(reviewed['retired_slots'][former]['claims']['launches']['id'], launch['id'])
        changed = exited[:3] + ('Different exit evidence',)
        with self.assertRaisesRegex(ValueError, 'claim digest changed'):
            self.attest(digest=reviewed['claim_digest'], former_slots=[reconciled, changed])
        receipt = self.attest(digest=reviewed['claim_digest'], former_slots=[exited, reconciled])
        self.assertEqual(receipt['retired_slots'][former], {
            old_id: {'method': reconciled[2], 'evidence': reconciled[3]},
            launch['id']: {'method': exited[2], 'evidence': exited[3]},
        })
        for change in ('missing receipt', 'changed source', 'changed disposition', 'exact'):
            with self.subTest(change=change):
                scratch = self.root / change
                shutil.copytree(self.c['_state'], scratch)
                config = {**self.c, '_state': scratch}
                if change == 'exact':
                    self.assertEqual(lane_import.import_legacy(self.c, scratch),
                                     {slot: {'phase': 'FREE', 'seq': 1} for slot in self.slots})
                    self.assertFalse((scratch / (state.slot_key(former) + '.jsonl')).exists())
                    continue
                if change == 'missing receipt':
                    (scratch / 'lane-cutover.json').unlink()
                elif change == 'changed source':
                    state.write(config, 'launches', {self.left: self.launch, former: {**launch, 'at': 42}})
                else:
                    copied = state.read(config, 'lane-cutover')
                    copied['retired_slots'][former][launch['id']]['evidence'] = changed[3]
                    state.write(config, 'lane-cutover', copied)
                with self.assertRaisesRegex(ValueError, 'unconfigured slots|matching cutover attestation'):
                    lane_import.import_legacy(self.c, scratch)
                self.assertFalse(list(scratch.glob('slot-*.jsonl')))
        self.assertEqual(state.read(self.c, 'reconciliations'), reconciliations)

    def test_former_disposition_cannot_clear_other_ownership_or_pending_input(self):
        former, launch = self.former_launch()
        options = {'former_slots': [(former, launch['id'], 'EXITED-ATTESTED', 'Exact process exit')]}
        for name, value, reason in (
                ('launch-preparations', {former: {'stage': 'launch-attempted'}}, 'native input'),
                ('retirements', {former: {'stage': 'exit-attempted'}}, 'native input'),
                ('retirements', {former: {'stage': 'launch-attempted'}}, 'native input'),
                ('retirements', {former: {'stage': 'shell-verified',
                                          'residue_cleanup': {'stage': 'input-attempted'}}}, 'native input'),
                ('launches', {former: {**launch, 'terminal': None}}, 'unknown launch ownership'),
                ('supervisor', {'governor': {'active': {'path': former}}}, 'active legacy PARK'),
                ('reconciliations', {}, 'unresolved legacy launch')):
            with self.subTest(name=name, reason=reason):
                previous = state.read(self.c, name, {})
                state.write(self.c, name, value)
                with self.assertRaisesRegex(ValueError, reason):
                    self.attest(**options)
                self.assertIsNone(state.read(self.c, 'lane-cutover'))
                state.write(self.c, name, previous)

    def test_former_dispatch_uses_exact_legacy_settlement(self):
        former, launch = self.former_launch()
        options = {'former_slots': [(former, launch['id'], 'EXITED-ATTESTED', 'Exact process exit')]}
        for session_id in (launch['session_id'], 'abandoned-dispatch'):
            with self.subTest(session_id=session_id):
                prep = {'stage': 'launch-attempted', 'session_id': session_id}
                state.write(self.c, 'launch-preparations', {former: prep})
                if session_id != launch['session_id']:
                    with self.assertRaisesRegex(ValueError, 'native input'):
                        self.claims(**options)
                    state.write(self.c, 'reconciliations', {
                        'current': self.reconciliation,
                        session_id: {'slot': former, 'launch_id': session_id},
                    })
                reviewed = self.claims(**options)
                self.attest(digest=reviewed['claim_digest'], **options)
                self.assertEqual(state.read(self.c, 'launch-preparations'), {former: prep})

    def test_former_pane_withholds_even_when_reparented(self):
        former, launch = self.former_launch()
        options = {'former_slots': [(former, launch['id'], 'EXITED-ATTESTED', 'Exact process exit')]}
        state.write(self.c, 'parks', {'older': {'slot': former, 'launch_id': 'older',
                                               'terminal': 'park-pane',
                                               'terminal_incarnation_id': 'park-incarnation'}})
        archived_only = str(self.root / 'former-park-only')
        state.write(self.c, 'supervisor', {'governor': {'parked': [
            {'key': 'prior-request', 'path': archived_only, 'launch_id': 'older',
             'terminal': 'governor-pane', 'incarnation_id': 'governor-incarnation'},
        ]}})
        reviewed = self.claims(**options)
        trees = [{'path': slot, 'id': slot, 'repoId': self.c['orca_repo_id']}
                 for slot in [*self.slots, former, archived_only]]
        for pane in (
                {'handle': 'new-pane', 'worktreeId': former, 'worktreePath': former},
                {'handle': launch['terminal'], 'worktreeId': None, 'worktreePath': None},
                {'handle': 'restored-pane', 'worktreeId': None, 'worktreePath': None,
                 'incarnationId': launch['terminal_incarnation_id']},
                {'handle': 'park-pane', 'worktreeId': None, 'worktreePath': None},
                {'handle': 'new-pane', 'worktreeId': archived_only, 'worktreePath': archived_only},
                {'handle': 'governor-pane', 'worktreeId': None, 'worktreePath': None},
                {'handle': 'restored-park-pane', 'worktreeId': None, 'worktreePath': None,
                 'incarnationId': 'governor-incarnation'}):
            with (self.subTest(pane=pane),
                  patch.object(lane_cutover.steering, '_main', return_value='main'),
                  patch.object(lane_cutover.health, 'orca', side_effect=[
                      {'worktrees': trees}, {'terminals': [pane]}])):
                with self.assertRaisesRegex(ValueError, 'former lane inventory'):
                    lane_cutover.attest(self.c, reviewed['claim_digest'], 'STOP old PARK older prior-request disposed',
                                       pad_ref='TASK-9', **options)
        self.assertIsNone(state.read(self.c, 'lane-cutover'))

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
        self.assertTrue(lane_preview.supervise(logged, self.inventory)['lane_capacity_available'])
        self.inventory['panes'] = [{'path': self.left, 'terminal': 'unexpected-shell'}]
        self.assertFalse(lane_preview.supervise(logged, self.inventory)['lane_capacity_available'])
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
                view = lane_preview.supervise(stale, self.inventory)
                self.assertFalse(view['lane_capacity_available'])
                self.assertEqual([row['phase'] for row in view['lanes']], ['UNAVAILABLE'] * 2)
                self.assertIn("expected 'test-space'", view['errors'][0])
                with self.assertRaisesRegex(ValueError, 'pad_workspace does not match'):
                    launcher._lane_admission(stale, None, None)
                self.assertTrue(lane_preview.supervise(logged, self.inventory)['lane_capacity_available'])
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

    def test_archived_governor_park_on_former_slot_requires_disposition_without_live_slot(self):
        former = str(self.root / 'retired')
        row = {'key': 'former-request', 'path': former, 'status': 'parked',
               'launch_id': 'former-pane:TASK-1', 'incarnation_id': 'former-incarnation'}
        state.write(self.c, 'supervisor', {'governor': {'active': None, 'parked': [row]}})
        reviewed = self.claims()
        claim = reviewed['slots'][self.left]['governor-park-history']['former-request']
        self.assertEqual(claim['slot'], former)
        with self.assertRaisesRegex(ValueError, 'exact PARK request IDs: former-request'):
            self.attest('STOP old PARK older former-pane:TASK-1', digest=reviewed['claim_digest'])
        scratch = self.root / 'before-former'
        shutil.copytree(self.c['_state'], scratch)
        self.assertTrue(all(row['phase'] == 'LEGACY_INPUT_PENDING'
                            for row in lane_import.import_legacy(self.c, scratch).values()))
        self.attest('STOP old PARK older former-pane:TASK-1 former-request disposed on Pad',
                    digest=reviewed['claim_digest'])
        scratch = self.root / 'after-former'
        shutil.copytree(self.c['_state'], scratch)
        self.assertEqual(list(lane_import.import_legacy(self.c, scratch).values()), [{'phase': 'FREE', 'seq': 1}] * 2)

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
