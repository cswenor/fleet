from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fleet import cli, lane_replacement, lane_retirement, lane_threads, lanelog, launcher, publication, state
from fleet.commands import CommandError, run


class LaneReplacementTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.old = str(root / 'old')
        self.new = str(root / 'new')
        Path(self.old).mkdir()
        Path(self.new).mkdir()
        self.c = {'_state': str(root / 'state'), 'root': self.old, 'lane_log': 'log', 'repo': 'test/project',
                  'orca_repo_id': 'orca-repo', 'pad_workspace': 'test',
                  'pad': {'statuses': {'not_started': ['open'], 'in_progress': ['in-progress'], 'terminal': ['done']}},
                  'coordinator': {'terminal': 'main', 'run': 'run_test'}, 'builder': {'slots': [self.old], 'max': 1}}
        self.session = Path(self.old, 'sessions-launch')
        self.session.mkdir()
        self.new_log = Path(self.c['_state'], state.slot_key(self.new) + '.jsonl')
        self.item = {'ref': 'TASK-1', 'id': 'item', 'workspace_id': 'workspace', 'fields': {'status': 'in-progress'}}
        self.trees = [self.tree(self.old, 'old'), self.tree(self.new, 'new')]
        self.panes = []
        self.proc = root / 'proc'
        self.proc.mkdir()
        (self.proc / 'self').mkdir()
        (self.proc / 'self/cmdline').write_bytes(b'fleet\0')
        (self.proc / 'self/mountinfo').write_text(f'1 2 0:1 / {self.proc} rw - proc proc rw\n')
        self.enterContext(patch.object(lane_replacement, '_PROC', self.proc))
        self.enterContext(patch.object(lane_replacement.sys, 'platform', 'linux'))
        self.main = self.enterContext(patch('fleet.lane_replacement.steering._main', return_value='main'))
        self.enterContext(patch.object(lane_replacement, 'orca', side_effect=self.orca))
        self.enterContext(patch.object(lane_replacement.dispatcher, 'pad', side_effect=self.pad))
        self.lease = self.enterContext(patch.object(lane_replacement, 'json_run', return_value={'held': [], 'unknown': []}))
        self.gh = self.enterContext(patch.object(lane_retirement, 'gh', side_effect=self.github))
        self.queue = self.auto = None
        self.git('init', '-q', '-b', 'task')
        tree = self.git('hash-object', '-t', 'tree', '-w', '/dev/null')
        self.head = self.git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                             'commit-tree', tree, '-m', 'local work')
        self.backup = 'refs/heads/fleet-backup/TASK-1-launch'
        self.git('update-ref', 'HEAD', self.head)
        self.git('update-ref', self.backup, self.head)
        self.untracked = Path(self.old, 'untracked.txt')
        self.untracked.write_text('leave me alone')

    def git(self, *args):
        return run(['git', *args], self.old).strip()

    def tree(self, path, tree_id):
        return {'id': tree_id, 'path': path, 'repoId': 'orca-repo', 'hostId': 'local', 'isArchived': False}

    def orca(self, c, resource, action, *args):
        self.assertEqual((action, args), ('list', ('--environment', 'local', '--limit', '1000')))
        rows = self.trees if resource == 'worktree' else self.panes
        return {resource + 's': rows, 'totalCount': len(rows), 'truncated': False,
                'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}

    def pad(self, c, *args):
        self.assertEqual(args[::2], ('item', 'TASK-1'))
        return self.item if args[1] == 'show' else self.comments

    def github(self, c, *args):
        if len(args) == 2:
            return {'id': 42, 'full_name': 'test/project'}
        if args[1] == '--paginate':
            self.assertIn('head=test%3Atask', args[-1])
            return [[{'number': 11, 'state': 'open', 'head': {'ref': 'task', 'repo': {'id': 42}, 'sha': 'head'},
                      'base': {'repo': {'id': 42}}}]]
        return {'data': {'repository': {'databaseId': 42, 'pullRequest': {
            'state': 'OPEN', 'headRefOid': 'head', 'headRefName': 'task', 'headRepository': {'databaseId': 42},
            'autoMergeRequest': self.auto, 'mergeQueueEntry': self.queue,
        }}}}

    def launch(self, *, phase='STARTED'):
        key = state.slot_key(self.old)
        request = {'argv': ['omp', '--session-id', 'session'], 'journal_dir': str(self.session),
                   'authority': {'executable': 'omp'}, 'worktree': 'old', 'repo': self.c['repo'], 'repo_id': 42,
                   'branch': 'task', 'run': 'run_test', 'pty_process': 'exec-omp', 'pad_workspace': 'test',
                   'pad_workspace_id': 'workspace', 'pad_item_id': 'item'}
        with lanelog.locked(self.c, self.old) as log:
            log.append('import_free', {'observed_slot': key, 'observed_seq': 0, 'evidence': {
                'disposition': 'NO-LEGACY-OCCUPANCY', 'proof': {'source': 'fixture'},
            }}, expected_seq=0)
            log.append('reserve', {'launch_id': 'launch', 'session_id': 'session', 'ref': 'TASK-1',
                                   'request': request}, expected_seq=1)
            pending = log.append('dispatch_intent', {'launch_id': 'launch', 'intent': {
                'mode': 'create', 'slot': key, 'session_id': 'session', 'worktree': 'old',
            }}, expected_seq=2)
            accepted = log.append('dispatch_accepted', lanelog._native_launch_acceptance(pending, {'terminal': {
                'worktreeId': 'old', 'handle': 'pane', 'incarnationId': 'inc',
            }}), expected_seq=3)
            proof = {'proof': {'source': 'startup'}} if phase == 'STARTED' else {'reason': 'startup unconfirmed'}
            lane = log.append('started' if phase == 'STARTED' else 'startup_unconfirmed',
                              lanelog._launch_observation(accepted) | proof, expected_seq=4)
        scope = (f'Slot: {self.old}\nWorktree: old\nLaunch: launch\nPhase: {phase}\nSeq: 5\nSession: session\n'
                 'Terminal: pane\nIncarnation: inc\nRepo-ID: 42\nBranch: task\n')
        stamp = datetime.fromtimestamp(lane.accepted_at, timezone.utc) + timedelta(seconds=60)
        binding = {'item_id': 'item', 'workspace_id': 'workspace', 'created_at': stamp.isoformat()}
        self.comments = [binding | {'id': 'approval', 'body': 'TASK-1 outside-exit owner approval\n' + scope +
                          'Decision: APPROVED ABANDONMENT\nClose: WITNESSED\nClose-Evidence: observed exact pane exit\n'
                          'Attestation: FINAL'},
                         binding | {'id': 'custody', 'body': 'TASK-1 outside-exit Main custody\n' + scope +
                          'Publication: FROZEN\nGO: NONE\nRELEASE: DRAINED\nArmers: DRAINED\nIn-Flight: NONE\n'
                          'Publication-Evidence: Main and prior armer confirmed permission surrendered and request finished\n'
                          'Host: VERIFIED EXITED\nHost-Evidence: exact process and detached helpers checked\n'
                          f'Next-Action: Inspect unpublished commits\n{self.backup} {self.head}\nAttestation: FINAL'}]
        return lane

    def abandon(self, seq=5):
        return lane_replacement.abandon(self.c, self.old, 'launch', seq, 'approval', 'custody')

    def enroll(self):
        return lane_replacement.enroll(self.c, self.new, self.old)

    def old_lane(self):
        return lanelog.read_snapshot(self.c, self.old)

    def test_abandonment_is_terminal_and_old_omp_inodes_do_not_affect_replacement(self):
        self.launch()
        old_journal = self.session / 'journal.jsonl'
        old_journal.write_text('original OMP bytes')
        # A detached helper can still create and replace files relative to the old
        # directory in the final window, without the launch identity in its argv.
        def late_files(*_):
            old_journal.unlink()
            old_journal.write_text('replacement inode')
            (self.session / 'new.jsonl').write_text('late inode')
            return {'held': [], 'unknown': []}

        self.lease.side_effect = late_files
        self.assertEqual(self.abandon()['phase'], 'ABANDONED')
        self.assertEqual(old_journal.read_text(), 'replacement inode')
        self.assertIsNone(self.old_lane().released_completion)
        self.assertEqual(self.git('rev-parse', self.backup), self.head)
        self.assertEqual(self.untracked.read_text(), 'leave me alone')
        self.assertEqual((self.enroll()['seq'], self.old_lane().phase), (1, 'ABANDONED'))
        self.c['builder']['slots'] = [self.new]
        folds = launcher._lane_admission(self.c, 'TASK-1', self.new)
        snapshot = lanelog.read_snapshot(self.c, self.new)
        self.assertEqual(snapshot.phase, 'FREE')
        self.assertIsNone(snapshot.session_id)
        with self.assertRaisesRegex(ValueError, 'differs from the enrollment'):
            launcher._log_slot_admission(self.c, {'worktrees': [self.tree(self.new, 'replacement')]}, folds, self.new)
        self.c['builder']['slots'] = [self.old, self.new]
        with self.assertRaisesRegex(ValueError, 'permanently ABANDONED'):
            launcher._lane_admission(self.c, 'TASK-1', self.new)

    def test_unconfirmed_requires_positive_witness_and_never_promotes_startup(self):
        self.launch(phase='UNCONFIRMED')
        approval = self.comments[0]['body']
        self.comments[0]['body'] = approval.replace('Close: WITNESSED', 'Close: PANE MISSING')
        with self.assertRaisesRegex(ValueError, 'positive close witness'):
            self.abandon()
        self.assertEqual(self.old_lane().phase, 'UNCONFIRMED')
        self.comments[0]['body'] = approval
        self.abandon()
        self.assertEqual(self.old_lane().phase, 'ABANDONED')
        self.assertIsNone(self.old_lane().proof)

    def test_unresolved_publication_and_native_states_hold(self):
        self.launch()
        body = self.comments[1]['body']
        for field, yes in [('GO', 'NONE'), ('RELEASE', 'DRAINED'), ('Armers', 'DRAINED'), ('In-Flight', 'NONE')]:
            with self.subTest(field=field):
                self.comments[1]['body'] = body.replace(f'{field}: {yes}', f'{field}: UNKNOWN')
                with self.assertRaisesRegex(ValueError, 'publication freeze'):
                    self.abandon()
                self.assertEqual(self.old_lane().seq, 5)
        self.gh.assert_not_called()
        self.comments[1]['body'] = body
        self.auto = {'enabledAt': 'now'}
        with self.assertRaisesRegex(ValueError, 'armed'):
            self.abandon()
        self.auto, self.queue = None, {'id': 'queue'}
        with self.assertRaisesRegex(ValueError, 'merge queue'):
            self.abandon()
        with patch.object(lane_retirement, 'gh', side_effect=CommandError('unavailable')):
            with self.assertRaisesRegex(ValueError, 'state unavailable'):
                self.abandon()
        self.assertEqual(self.old_lane().seq, 5)

    def test_retry_refuses_new_publication_grants_even_when_not_armed(self):
        self.launch()
        approval = self.comments[0]
        at = datetime.fromisoformat(approval['created_at'])

        def grant(kind, stamp):
            return approval | {'id': 'grant', 'created_at': stamp.isoformat(),
                               'body': f'{kind} PR 11 HEAD {self.head}'}

        self.comments.append(grant('MERGE GO', at - timedelta(seconds=1)))
        with patch.object(lanelog._LockedLog, 'append', side_effect=OSError('interrupted')):
            with self.assertRaisesRegex(OSError, 'interrupted'):
                self.abandon()
        self.assertEqual(self.old_lane().seq, 5)
        for kind, stamp in [('MERGE GO', at + timedelta(seconds=1)), ('RELEASE', at)]:
            with self.subTest(kind=kind):
                self.comments[-1] = grant(kind, stamp)
                with self.assertRaisesRegex(ValueError, 'publication grant recorded'):
                    self.abandon()
                self.assertEqual(self.old_lane().seq, 5)
        # Reapproval only after the grant is drained and the freeze is restored.
        for comment in self.comments[:2]:
            comment['created_at'] = (at + timedelta(seconds=2)).isoformat()
        self.assertEqual(self.abandon()['phase'], 'ABANDONED')

    def test_native_arming_and_abandonment_cannot_overlap(self):
        self.launch()
        with patch.object(publication, '_arm', side_effect=lambda *_: self.abandon()):
            with self.assertRaisesRegex(ValueError, 'outside-exit-publication already running'):
                publication.arm(self.c, 11, 'a' * 40)
        self.assertEqual(self.old_lane().seq, 5)
        with patch.object(lane_retirement, 'gh',
                          side_effect=lambda *_: publication.arm(self.c, 11, 'a' * 40)):
            with self.assertRaisesRegex(ValueError, 'outside-exit-publication already running'):
                self.abandon()
        self.assertEqual(self.old_lane().seq, 5)

    def test_pad_approval_is_affirmative_and_matches_live_item_and_receipts(self):
        lane = self.launch()
        approval = self.comments[0]['body']
        for old, new in [('APPROVED ABANDONMENT', 'PENDING APPROVAL'), ('Incarnation: inc', 'Incarnation: other'),
                         ('observed exact pane exit', 'UNKNOWN — nobody witnessed the pane close'),
                         ('Attestation: FINAL', 'Attestation: DRAFT'),
                         ('Decision: APPROVED ABANDONMENT', 'DRAFT\nDecision: APPROVED ABANDONMENT')]:
            self.comments[0]['body'] = approval.replace(old, new)
            with self.assertRaisesRegex(ValueError, 'owner approval|exact launch|positive close|draft|unexpected'):
                self.abandon()
        self.comments[0]['body'] = approval
        self.item['id'] = 'recreated'
        with self.assertRaisesRegex(ValueError, 'launch-bound Pad item'):
            self.abandon()
        self.item['id'] = 'item'
        name, attempt = lane_threads._read_attempt(self.c, lane)
        attempt['steering'] = {'1': {'status': 'sent', 'message_id': 'msg_steer'}}
        attempt['question'] = {'status': 'sent', 'question_recorded': True, 'message_id': 'msg_decision'}
        state.write(self.c, name, attempt)
        with self.assertRaisesRegex(ValueError, 'msg_decision, msg_steer'):
            self.abandon()
        self.comments[1]['body'] = self.comments[1]['body'].replace(
            'Attestation: FINAL', 'msg_steer: carry into new brief\nmsg_decision: resolved on Pad by Main\nAttestation: FINAL')
        before = state.read(self.c, name)
        self.abandon()
        self.assertEqual(self.old_lane().evidence['proof']['outstanding_messages'], ['msg_decision', 'msg_steer'])
        self.assertEqual(state.read(self.c, name), before)

    def test_interruption_holds_old_fold_and_committed_abandonment_is_not_replayed(self):
        self.launch()
        with self.assertRaisesRegex(ValueError, 'sequence'):
            self.abandon(seq=4)
        with patch.object(lanelog._LockedLog, 'append', side_effect=OSError('interrupted')):
            with self.assertRaisesRegex(OSError, 'interrupted'):
                self.abandon()
        self.assertEqual(self.old_lane().phase, 'STARTED')
        with self.assertRaisesRegex(ValueError, 'ABANDONED predecessor'):
            self.enroll()
        self.abandon()
        with self.assertRaisesRegex(ValueError, 'sequence'):
            self.abandon()
        self.assertEqual(self.old_lane().seq, 6)

    def test_enrollment_refuses_alias_occupied_path_and_existing_log(self):
        self.launch()
        self.abandon()
        alias = Path(self.new).with_name('alias')
        alias.symlink_to(self.old, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'canonical slot'):
            lane_replacement.enroll(self.c, str(alias), self.old)
        self.panes = [{'handle': 'other', 'incarnationId': 'inc2', 'executionHostId': 'local',
                       'worktreePath': None, 'worktreeId': 'new'}]
        with self.assertRaisesRegex(ValueError, 'vacant slot'):
            self.enroll()
        self.assertFalse(self.new_log.exists())
        self.panes.clear()
        self.enroll()
        committed = self.new_log.read_bytes()
        with self.assertRaisesRegex(ValueError, 'never overwrites'):
            self.enroll()
        self.assertEqual(self.new_log.read_bytes(), committed)

    def test_cli_abandons_then_enrolls_without_mutating_scratch_checkout(self):
        self.launch()

        def invoke(*args):
            with (patch.object(cli, 'load', return_value=self.c),
                  patch.object(cli.sys, 'argv', ['fleet', *args]),
                  redirect_stdout(io.StringIO()) as output):
                self.assertEqual(cli.main(), 0)
                return json.loads(output.getvalue())

        abandoned = invoke('abandon-slot', '--slot', self.old, '--launch', 'launch', '--seq', '5',
                           '--approval', 'approval', '--custody', 'custody')
        enrolled = invoke('enroll-slot', '--slot', self.new, '--replaces', self.old)
        self.assertEqual((abandoned['phase'], enrolled['phase']), ('ABANDONED', 'FREE'))
        self.assertEqual(self.c['builder']['slots'], [self.old])
        self.assertEqual(self.git('rev-parse', 'HEAD'), self.head)

    def test_enrollment_rejects_legacy_claims_without_any_lane_log(self):
        self.launch()
        self.abandon()
        state.write(self.c, 'last-launch', {'id': 'former-launch'})
        with self.assertRaisesRegex(ValueError, 'cannot exclude'):
            self.enroll()
        state.write(self.c, 'last-launch', {})
        state.write(self.c, 'launches', {self.new: {'id': 'former-launch', 'slot': self.new}})
        with self.assertRaisesRegex(ValueError, 'legacy receipts'):
            self.enroll()
        self.assertFalse(self.new_log.exists())

    def test_enrollment_worktree_binding_survives_cancelled_reservation(self):
        lane = self.launch()
        self.abandon()
        self.enroll()
        with lanelog.locked(self.c, self.new, existing=True) as log:
            log.append('reserve', {'launch_id': 'new-launch', 'ref': 'TASK-9', 'session_id': 'new-session',
                       'request': lane.request | {'argv': ['omp', '--session-id', 'new-session'], 'worktree': 'new'}},
                       expected_seq=1)
            log.append('cancel_reservation', {'launch_id': 'new-launch', 'reason': 'interrupted'}, expected_seq=2)
        self.c['builder']['slots'] = [self.new]
        folds = launcher._lane_admission(self.c, None, self.new)
        with self.assertRaisesRegex(ValueError, 'differs from the enrollment'):
            launcher._log_slot_admission(self.c, {'worktrees': [self.tree(self.new, 'replacement')]}, folds, self.new)

    def test_partial_enrollment_is_not_free_or_reinitialized(self):
        self.launch()
        self.abandon()
        with patch.object(lanelog._LockedLog, 'append', side_effect=OSError('interrupted')):
            with self.assertRaisesRegex(OSError, 'interrupted'):
                self.enroll()
        self.assertFalse(lanelog.read_snapshot(self.c, self.new).imported)
        with self.assertRaisesRegex(ValueError, 'never overwrites'):
            self.enroll()

    def test_known_process_or_pane_and_unknown_lease_hold(self):
        self.launch()
        self.panes = [{'handle': 'other', 'incarnationId': 'inc', 'executionHostId': 'local',
                       'worktreePath': self.new, 'worktreeId': 'new'}]
        with self.assertRaisesRegex(ValueError, 'no recorded pane'):
            self.abandon()
        self.panes.clear()
        self.lease.return_value = {'held': [], 'unknown': ['session']}
        with self.assertRaisesRegex(ValueError, 'cannot verify local process ownership'):
            self.abandon()
        self.lease.return_value = {'held': [], 'unknown': []}
        (self.proc / '123').mkdir()
        (self.proc / '123/cmdline').write_bytes(b'helper\0--session-id=session\0')
        with self.assertRaisesRegex(ValueError, 'local process names the exact launch or session'):
            self.abandon()
        self.assertEqual(self.old_lane().phase, 'STARTED')
