import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from fleet import lane_cutover, lane_import, lane_preview, lanelog, launcher, state
from fleet.commands import CommandError


class LaneCutoverTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name).resolve()
        self.slots = [str(self.root / name) for name in ('left', 'right')]
        for path in self.slots:
            Path(path).mkdir()
        self.enterContext(patch.dict('os.environ', ORCA_TERMINAL_HANDLE='main'))
        self.c = {'repo': 'team/fleet', 'orca_repo_id': 'orca-repo', 'pad_workspace': 'test-space',
                  'root': str(self.root), 'coordinator': {'terminal': 'main', 'run': 'run'},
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

    def claims(self, pad_ref='TASK-9', *, former_slots=()):
        with patch.object(lane_cutover.steering, '_main', return_value='main'):
            return lane_cutover.claims(self.c, pad_ref=pad_ref, former_slots=former_slots)

    def attest(self, evidence='STOP old settled by replacement; PARK older handed off on Pad',
               *, digest=None, pad_ref='TASK-9', former_slots=(), native=None):
        if digest is None:
            digest = self.claims(former_slots=former_slots)['claim_digest']
        inventory = (patch.object(lane_cutover.health, 'collect', return_value=self.inventory)
                     if native is None else patch.object(lane_cutover.health, 'orca', side_effect=native))
        with patch.object(lane_cutover.steering, '_main', return_value='main'), inventory:
            return lane_cutover.attest(self.c, digest, evidence, pad_ref=pad_ref, former_slots=former_slots)

    def import_copy(self, name):
        scratch = self.root / name
        shutil.copytree(self.c['_state'], scratch)
        return lane_import.import_legacy(self.c, scratch)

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
        claim = reviewed['former_slots'][former]['claims']['governor-park-history']['former-request']
        self.assertEqual(claim['slot'], former)
        with self.assertRaisesRegex(ValueError, 'exact PARK request IDs: former-request'):
            self.attest('STOP old PARK older former-pane:TASK-1', digest=reviewed['claim_digest'])
        # Valid under v2, which did not prove that the former scope was scanned.
        sources = lane_import._read_sources(self.c['_state'])
        attestation = {'version': 2, 'actor': 'main', 'pad_ref': 'TASK-9', 'pad_workspace': 'test-space',
                       'evidence': 'STOP old PARK older former-pane:TASK-1 former-request disposed on Pad',
                       'claim_digest': lane_import._claim_digest(self.c, sources, 'TASK-9', {}, {})}
        state.write(self.c, 'lane-cutover', attestation)
        with self.assertRaisesRegex(ValueError, 'fresh matching cutover attestation'):
            self.import_copy('before-former')
        self.assertFalse(list((self.root / 'before-former').glob('slot-*')))
        self.attest(attestation['evidence'], digest=reviewed['claim_digest'])
        self.assertEqual(self.import_copy('after-former'), dict.fromkeys(self.slots, {'phase': 'FREE', 'seq': 1}))
        state.write(self.c, 'supervisor', {'governor': {'parked': [{**row, 'status': 'superseded'}]}})
        with self.assertRaisesRegex(ValueError, 'fresh matching cutover attestation'):
            self.import_copy('changed-former')
        self.assertFalse(list((self.root / 'changed-former').glob('slot-*')))
        state.write(self.c, 'supervisor', {})
        with self.assertRaisesRegex(ValueError, 'former slot claims changed'):
            self.import_copy('missing-former')
        self.assertFalse(list((self.root / 'missing-former').glob('slot-*')))

    def test_exact_former_dispositions_bind_last_launch_and_retirement(self):
        former = str(self.root / 'matters-lane3')
        launch = {**self.launch, 'id': 'former-current', 'worktree': {'path': former}}
        pointer = {**launch, 'id': 'former-pointer'}
        state.write(self.c, 'last-launch', pointer)
        state.write(self.c, 'launches', {self.left: self.launch, former: launch})
        state.write(self.c, 'reconciliations', {
            'current': self.reconciliation,
            'former-current': {'launch_id': 'former-current', 'slot': former},
        })
        state.write(self.c, 'retirements', {
            former: {'stage': 'launched', 'launch_id': 'former-retired', 'next_launch_id': 'former-current'},
        })
        required = self.claims()['former_slots'][former]['required_launch_ids']
        self.assertEqual(required, ['former-current', 'former-pointer', 'former-retired'])
        current = (former, 'former-current', 'RECONCILED', 'Exact legacy reconciliation')
        pointer = (former, 'former-pointer', 'EXITED-ATTESTED', 'Positive pointer exit proof')
        retired = (former, 'former-retired', 'EXITED-ATTESTED', 'Recorded shell verification')
        with self.assertRaisesRegex(ValueError, 'missing former slot disposition.*former-pointer'):
            self.attest(former_slots=[current, retired])
        with self.assertRaisesRegex(ValueError, 'no exact reconciliation.*former-pointer'):
            self.claims(former_slots=[(former, 'former-pointer', 'RECONCILED', 'Wrong launch')])
        dispositions = [current, pointer, retired]
        with self.assertRaisesRegex(ValueError, 'claim digest changed'):
            self.attest(former_slots=dispositions, digest=self.claims()['claim_digest'])
        self.attest(former_slots=dispositions)
        self.assertEqual(self.import_copy('disposition-copy'), dict.fromkeys(self.slots, {'phase': 'FREE', 'seq': 1}))

    def test_failed_inventory_refresh_revokes_an_already_copied_attestation(self):
        former = str(self.root / 'matters-lane3')
        state.write(self.c, 'reconciliations', {
            'current': self.reconciliation,
            'historical': {'slot': former, 'launch_id': 'historical'},
        })
        tree = {'worktrees': [{'id': slot, 'path': slot, 'repoId': self.c['orca_repo_id']} for slot in self.slots]}
        for case, native, reason in (
                ('occupied', [tree, {'terminals': [{'handle': 'pane', 'incarnationId': 'i',
                                                   'worktreeId': None, 'worktreePath': former}]}], 'membership'),
                ('unknown', [tree, {'terminals': [], 'truncated': True}], 'inventory truncated')):
            with self.subTest(case=case):
                first = self.attest()
                scratch = self.root / case
                shutil.copytree(self.c['_state'], scratch)
                with self.assertRaisesRegex(ValueError, reason):
                    self.attest(digest=first['claim_digest'], native=native)
                with self.assertRaisesRegex(ValueError, 'no longer current'):
                    lane_import.import_legacy(self.c, scratch)
                self.assertFalse(list(scratch.glob('slot-*.jsonl')))
                # Republishing the same claim digest must not reauthorize a stale copy.
                self.attest(digest=first['claim_digest'])
                with self.assertRaisesRegex(ValueError, 'no longer current'):
                    lane_import.import_legacy(self.c, scratch)
        self.assertEqual(self.import_copy('fresh-proof'), dict.fromkeys(self.slots, {'phase': 'FREE', 'seq': 1}))

    def test_unknown_main_binding_revokes_former_proof_without_authorizing_attest(self):
        former = str(self.root / 'former')
        state.write(self.c, 'reconciliations', {
            'current': self.reconciliation,
            'historical': {'slot': former, 'launch_id': 'historical'},
        })
        proof = self.attest()
        scratch = self.root / 'copied-proof'
        shutil.copytree(self.c['_state'], scratch)
        with patch.object(lane_cutover.steering, 'request', side_effect=CommandError('Orca unavailable')):
            with self.assertRaisesRegex(CommandError, 'Orca unavailable'):
                lane_cutover.attest(self.c, proof['claim_digest'], proof['evidence'], pad_ref='TASK-9')
        with self.assertRaisesRegex(ValueError, 'no longer current'):
            lane_import.import_legacy(self.c, scratch)
        self.assertFalse(list(scratch.glob('slot-*.jsonl')))

    def test_former_retirement_needs_exact_verified_replacement(self):
        former = str(self.root / 'matters-lane3')
        retirement = {'stage': 'launch-attempted', 'at': 10, 'retired': True, 'launch_id': 'old',
                      'finished_ref': 'TASK-1', 'next_ref': 'TASK-2', 'session': {'id': 'old-session'}}
        preparation = {'stage': 'launched', 'started_at': 20, 'session_id': 'new-session',
                       'ref': 'TASK-2', 'worktree': {'path': former}}
        successor = {**self.launch, 'id': 'new', 'at': 30, 'worktree': {'path': former},
                     'session_id': 'new-session'}
        state.write(self.c, 'launches', {self.left: self.launch, former: successor})
        state.write(self.c, 'reconciliations', {
            'current': self.reconciliation, 'new': {'slot': former, 'launch_id': 'new'},
        })
        for changed in (
                {'next_ref': 'TASK-3'}, {'at': 25}, {'retired': False},
                {'session': {'id': 'new-session'}}, {'residue_cleanup': {'stage': 'input-attempted'}}):
            with self.subTest(changed=changed):
                state.write(self.c, 'retirements', {former: {**retirement, **changed}})
                state.write(self.c, 'launch-preparations', {former: preparation})
                with self.assertRaisesRegex(ValueError, 'unresolved (replacement|retirement or input)'):
                    self.claims()
        state.write(self.c, 'retirements', {former: retirement})
        # An exactly reconciled dispatch without a matching accepted successor
        # can settle preparation, but is not evidence this replacement started.
        wrong = {**preparation, 'stage': 'launch-attempted', 'session_id': 'other-session'}
        state.write(self.c, 'launch-preparations', {former: wrong})
        state.write(self.c, 'reconciliations', {
            'current': self.reconciliation, 'new': {'slot': former, 'launch_id': 'new'},
            'other-session': {'slot': former, 'launch_id': 'other-session'},
        })
        with self.assertRaisesRegex(ValueError, 'unresolved (replacement|retirement or input)'):
            self.claims()
        state.write(self.c, 'launch-preparations', {former: {**preparation, 'stage': 'launch-attempted'}})
        self.assertEqual(self.claims()['former_slots'][former]['required_launch_ids'], ['new', 'old'])
        with self.assertRaisesRegex(ValueError, 'missing former slot disposition.*new'):
            self.attest(former_slots=[(former, 'old', 'EXITED-ATTESTED', 'Recorded exact old exit')])
        self.attest(former_slots=[(former, 'old', 'EXITED-ATTESTED', 'Recorded exact old exit'),
                                 (former, 'new', 'RECONCILED', 'Exact successor reconciliation')])
        self.assertEqual(self.import_copy('replacement-proof'),
                         dict.fromkeys(self.slots, {'phase': 'FREE', 'seq': 1}))

        # The launcher can fail after writing last-launch but before publishing
        # launches[slot]. Keep the old launch receipt and prove both exact exits.
        old = {**successor, 'id': 'old', 'ref': 'TASK-1', 'session_id': 'old-session', 'at': 5}
        state.write(self.c, 'launches', {self.left: self.launch, former: old})
        state.write(self.c, 'last-launch', {**successor, 'worktree': {'path': self.slots[1]}})
        with self.assertRaisesRegex(ValueError, 'unresolved legacy dispatch'):
            self.claims()
        state.write(self.c, 'last-launch', successor)
        self.assertEqual(self.claims()['former_slots'][former]['required_launch_ids'], ['new', 'old'])
        self.attest(former_slots=[(former, 'old', 'EXITED-ATTESTED', 'Recorded exact old exit'),
                                 (former, 'new', 'RECONCILED', 'Exact successor reconciliation')])
        self.assertEqual(self.import_copy('pointer-only-replacement'),
                         dict.fromkeys(self.slots, {'phase': 'FREE', 'seq': 1}))
        self.assertEqual(state.read(self.c, 'retirements'), {former: retirement})

        state.write(self.c, 'launches', {self.left: self.launch, former: {**successor, 'id': 'conflicting'}})
        with self.assertRaisesRegex(ValueError, 'conflicting accepted dispatch'):
            self.claims()

    def test_former_task_branch_failure_requires_no_fake_launch(self):
        former = str(self.root / 'not-launched')
        prep = {'stage': 'preparation-attempted', 'action': 'task-branch', 'ref': 'TASK-10',
                'safe_state': 'no-builder-input-sent', 'worktree': {'path': former, 'id': 'former-tree'}}
        state.write(self.c, 'launch-preparations', {former: prep})
        self.assertEqual(self.claims()['former_slots'][former]['required_launch_ids'], [])
        self.attest()
        self.assertEqual(self.import_copy('prep-copy'), dict.fromkeys(self.slots, {'phase': 'FREE', 'seq': 1}))

        launch = {**self.launch, 'id': 'older-launch', 'worktree': {'path': former}}
        state.write(self.c, 'launches', {self.left: self.launch, former: launch})
        with self.assertRaisesRegex(ValueError, 'missing former slot disposition.*older-launch'):
            self.attest()
        self.attest(former_slots=[(former, 'older-launch', 'EXITED-ATTESTED', 'Exact older launch exit')])

        state.write(self.c, 'launch-preparations', {former: {**prep, 'action': 'before-launch-hook'}})
        with self.assertRaisesRegex(ValueError, 'unknown preparation'):
            self.claims()

    def test_former_dispatch_needs_same_slot_session_or_exact_reconciliation(self):
        former = str(self.root / 'former-dispatch')
        prep = {'stage': 'launch-attempted', 'session_id': 'session', 'ref': 'TASK-10'}
        state.write(self.c, 'launch-preparations', {former: prep})
        for row in ({'slot': self.left, 'launch_id': 'session'}, {'slot': former, 'launch_id': 'wrong'}):
            state.write(self.c, 'reconciliations', {'current': self.reconciliation, 'session': row})
            with self.assertRaisesRegex(ValueError, 'unresolved legacy dispatch.*session'):
                self.claims()
        state.write(self.c, 'reconciliations', {
            'current': self.reconciliation, 'session': {'slot': former, 'launch_id': 'session'},
        })
        self.attest()
        self.assertEqual(self.import_copy('dispatch-copy'), dict.fromkeys(self.slots, {'phase': 'FREE', 'seq': 1}))

        state.write(self.c, 'reconciliations', {'current': self.reconciliation})
        state.write(self.c, 'launches', {self.left: self.launch, former: {
            **self.launch, 'id': 'accepted-former', 'worktree': {'path': former},
        }})
        self.attest(former_slots=[(former, 'accepted-former', 'EXITED-ATTESTED', 'Exact accepted launch exit')])

    def test_former_pane_checks_include_archived_only_path_and_historical_park(self):
        parked, archived = (str(self.root / name) for name in ('parked', 'archived'))
        history = {'key': 'former-request', 'path': archived, 'worktree': 'old-tree',
                   'terminal': 'old-handle', 'incarnation_id': 'old-incarnation',
                   'launch_id': 'former-governor-launch', 'status': 'parked'}
        state.write(self.c, 'supervisor', {'governor': {'parked': [history]}})
        state.write(self.c, 'parks', {'former-pk': {'slot': parked, 'launch_id': 'former-pk',
                                                  'terminal': 'parked-handle'}})
        dispositions = [(parked, 'former-pk', 'EXITED-ATTESTED', 'Positive exit proof for parked launch')]
        evidence = 'STOP and PARK exact IDs old older former-pk former-request former-governor-launch'
        tree = {'worktrees': [{'id': slot, 'path': slot, 'repoId': self.c['orca_repo_id']} for slot in self.slots]}
        pane = {'handle': 'other', 'incarnationId': 'other-incarnation',
                'worktreePath': None, 'worktreeId': None, 'connected': False}
        for change in ({'worktreePath': archived},
                       {'worktreeId': 'old-tree'}, {'handle': 'old-handle'},
                       {'incarnationId': 'old-incarnation'}, {'handle': 'parked-handle'},
                       {'incarnationId': None}):
            with self.subTest(change=change):
                with self.assertRaisesRegex(ValueError, 'membership|matching Orca pane|identity is unknown'):
                    self.attest(evidence, former_slots=dispositions, native=[tree, {'terminals': [{**pane, **change}]}])
                self.assertIsNone(state.read(self.c, 'lane-cutover'))
        self.attest(evidence, former_slots=dispositions, native=[tree, {'terminals': [pane]}])
        self.assertEqual(self.import_copy('former-park-copy'), dict.fromkeys(self.slots, {'phase': 'FREE', 'seq': 1}))

    def test_former_pane_checks_include_skipped_shell_and_archived_registration(self):
        former, archived = (str(self.root / name) for name in ('former', 'archived'))
        state.write(self.c, 'launches', {self.left: self.launch, former: {
            **self.launch, 'id': 'former-launch', 'worktree': {'path': former},
            'terminal_selection': {'action': 'create', 'reason': 'run_bound',
                                   'skipped_terminals': [{'terminal': 'skipped-shell', 'binding': {'state': 'bound'}}]},
        }})
        state.write(self.c, 'reconciliations', {
            'current': self.reconciliation,
            'historical': {'slot': archived, 'launch_id': 'historical'},
        })
        evidence = [(former, 'former-launch', 'EXITED-ATTESTED', 'Accepted builder exited')]
        trees = {'worktrees': [{'id': slot, 'path': slot, 'repoId': self.c['orca_repo_id']} for slot in self.slots] + [
            {'id': 'archived-tree', 'path': archived, 'repoId': self.c['orca_repo_id'], 'isArchived': True},
        ]}
        pane = {'handle': 'reparented', 'incarnationId': 'other-incarnation',
                'worktreePath': str(self.root / 'elsewhere'), 'worktreeId': 'elsewhere', 'connected': False}
        for change in ({'handle': 'skipped-shell'}, {'worktreeId': 'archived-tree'}):
            with self.subTest(change=change):
                with self.assertRaisesRegex(ValueError, 'matching Orca pane'):
                    self.attest(former_slots=evidence, native=[trees, {'terminals': [{**pane, **change}]}])
                self.assertIsNone(state.read(self.c, 'lane-cutover'))
        self.attest(former_slots=evidence, native=[trees, {'terminals': [pane]}])
        self.assertEqual(self.import_copy('skipped-shell-copy'), dict.fromkeys(self.slots, {'phase': 'FREE', 'seq': 1}))

    def test_mixed_cutover_vetoes_reparented_skipped_shell_from_configured_lane(self):
        former = str(self.root / 'former')
        launch = {**self.launch, 'terminal_selection': {
            'action': 'create', 'reason': 'run_bound',
            'skipped_terminals': [{'terminal': 'skipped-configured', 'binding': {'state': 'bound'}}],
        }}
        state.write(self.c, 'last-launch', launch)
        state.write(self.c, 'launches', {self.left: launch})
        trees = {'worktrees': [{'id': slot, 'path': slot, 'repoId': self.c['orca_repo_id']} for slot in self.slots]}
        reparented = {'handle': 'skipped-configured', 'incarnationId': 'original',
                      'worktreePath': str(self.root / 'elsewhere'), 'worktreeId': 'elsewhere', 'connected': True}
        native = [trees, {'terminals': [reparented]}]
        self.assertEqual(self.attest(native=native)['version'], 2)
        state.write(self.c, 'reconciliations', {
            'current': self.reconciliation,
            'historical': {'slot': former, 'launch_id': 'historical'},
        })
        only_former = self.claims()['former_slots']
        self.assertEqual(set(only_former), {former})
        with self.assertRaisesRegex(ValueError, 'matching Orca pane'):
            self.attest(native=native)
        self.assertEqual(self.attest(native=[trees, {'terminals': []}])['version'], 4)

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
