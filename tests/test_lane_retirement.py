from datetime import datetime, timezone
import json
import os
import tempfile
import unittest
from pathlib import Path
import time
from unittest.mock import patch

from fleet import lane_completion, lane_reconcile, lane_retirement, lane_threads, lanelog, launcher, state
from fleet.commands import CommandError, run


class LaneRetirementTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.slot = str(Path(temp.name).resolve())
        self.c = {'_state': self.slot, 'lane_log': 'log', 'builder': {'slots': [self.slot]},
                  'coordinator': {'terminal': 'main', 'run': 'run_test'}, 'repo': 'test/project',
                  'pad_workspace': 'test', 'root': self.slot, 'quota': {'max_age_seconds': 900}}
        key = state.slot_key(self.slot)
        self.journal = Path(self.slot) / (key + '.jsonl')
        self.session_dir = Path(self.slot) / 'sessions'
        self.session_dir.mkdir()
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

        self.start({'repo': self.c['repo'], 'repo_id': 9, 'run': 'run_test',
                    'pad_workspace': 'test', 'pad_workspace_id': 'workspace', 'pad_item_id': 'item'})
        self.enterContext(patch.dict('os.environ', {'ORCA_TERMINAL_HANDLE': 'main'}))
        lane = self.fold()
        name, attempt = lane_threads._read_attempt(self.c, lane)
        self.merge = {'kind': 'merge', 'finished_ref': 'TASK-1', 'pr': 42,
                      'merged_at': lane.accepted_at + 60}
        self.enterContext(patch.object(lane_retirement, 'select_merge', return_value=self.merge))
        self.attempt = attempt | {'result': {
            'recorded': True, 'status': 'sent', 'message_id': 'result',
            'body': 'Verified behavior in PR 42.', 'settled_at': self.merge['merged_at'],
        }}
        state.write(self.c, name, self.attempt)
        self.process = {'pid': 24, 'start': '12', 'boot_id': 'boot', 'tty': '7', 'pgrp': '24'}
        self.idle = self.enterContext(patch('fleet.lane_retirement._idle', return_value={'process': self.process}))
        self.enterContext(patch('fleet.lane_retirement.sys.platform', 'linux'))
        self.enterContext(patch('fleet.lane_retirement._process_exited', side_effect=self.exited))
        self.enterContext(patch('fleet.lane_retirement.health.collect', side_effect=lambda _: self.inventory))
        self.enterContext(patch('fleet.lane_retirement.orca', side_effect=self.native))

    def start(self, bindings):
        key = state.slot_key(self.slot)
        with lanelog.locked(self.c, self.slot) as log:
            log.append('import_free', {'observed_slot': key, 'observed_seq': 0, 'evidence': {
                'disposition': 'NO-LEGACY-OCCUPANCY', 'proof': {'source': 'fixture'},
            }}, expected_seq=0)
            log.append('reserve', {'launch_id': 'launch', 'ref': 'TASK-1', 'session_id': 'uuid',
                       'request': {'worktree': 'worktree', 'journal_dir': str(self.session_dir),
                                   'branch': 'task', **bindings,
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
                phase = self.fold().phase
                if phase == 'SETTLED':
                    self.show_after_exit = True
                    self.assertEqual(self.fold().evidence['disposition'], 'EXITED')
                if phase == 'SETTLED' or (phase == 'RETIRING' and not self.inventory['panes']):
                    return {'terminal': self.terminal | {'connected': False, 'writable': False}}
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

    def retire(self, *, pr=42):
        return lane_retirement.retire(self.c, self.slot, 'launch', pr=pr)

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
        self.assertEqual(self.fold().released_completion['kind'], 'merge')
        self.assertFalse((Path(self.slot) / 'retirements.json').exists())

    def error_checkout(self):
        def git(*args):
            return run(['git', *args], self.slot).strip()

        git('init', '-q', '-b', 'task')
        tree = git('hash-object', '-t', 'tree', '-w', '/dev/null')
        head = git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                   'commit-tree', tree, '-m', 'local work')
        git('update-ref', 'HEAD', head)
        backup = 'refs/heads/fleet-backup/TASK-1-launch'
        git('update-ref', backup, head)
        lane = self.fold()
        name, attempt = lane_threads._read_attempt(self.c, lane)
        state.write(self.c, name, {'scope': attempt['scope'], 'recorded': True})
        self.run_bindings = {'main': {'run': {'id': 'run_test', 'coordinator_handle': 'main'}},
                             'pane': {'run': None}}
        self.enterContext(patch.object(lane_retirement.steering, 'request', side_effect=self.run_current))
        self.enterContext(patch.object(lane_retirement.threads, 'request', side_effect=self.run_current))
        self.enterContext(patch.object(lane_completion, '_require_clock'))
        note = {'id': 'note', 'workspace_id': 'workspace', 'item_id': 'item',
                'created_at': datetime.fromtimestamp(lane.accepted_at + 70, timezone.utc).isoformat(),
                'body': f'TASK-1 resume: Next-Action: Finish the test\n{backup} {head}'}
        self.enterContext(patch.object(lane_threads, 'json_run', return_value=[note]))
        self.idle.return_value = {'process': self.process, 'digest': 'session-digest'}
        return git, backup, head, note

    def run_current(self, c, command, option, terminal):
        self.assertEqual((command, option), ('run-current', '--from'))
        return self.run_bindings[terminal]

    def retire_error(self, **kwargs):
        return lane_retirement.retire(self.c, self.slot, 'launch', **{
            'error_ended': True, 'resume_note': 'note', 'evidence': 'Verified terminal error and steering custody',
            **kwargs,
        })

    def test_error_exit_and_release_preserve_backup_without_completion_credit(self):
        git, backup, head, _ = self.error_checkout()
        before = git('show-ref')
        result = self.retire_error()
        self.assertEqual((result['phase'], result['outcome']), ('FREE', 'ERROR-ENDED'))
        lane = self.fold()
        self.assertEqual(lane.evidence['error_ended']['backup_ref'], backup)
        self.assertEqual(lane.evidence['error_ended']['head'], head)
        self.assertEqual(lane.evidence['error_ended']['attestation']['run'], 'run_test')
        self.assertIsNone(lane.released_completion)
        self.assertIsNone(lane.park)
        self.assertEqual(git('show-ref'), before)
        self.assertEqual(self.actions, [('--text', '/exit', '--enter')])
        self.assertTrue(self.idle.call_args.kwargs['error_ended'])
        self.c['builder']['max'] = 1
        self.assertEqual(launcher._lane_admission(self.c, 'TASK-1', self.slot)[self.slot].phase, 'FREE')

    def test_error_exit_with_lost_receipt_can_only_reconcile(self):
        self.error_checkout()
        self.sent = CommandError('lost exit reply')
        with self.assertRaisesRegex(ValueError, 'exit delivery unknown'):
            self.retire_error()
        with self.assertRaisesRegex(ValueError, 'RETIRING'):
            self.retire_error()
        self.c['builder']['max'] = 1
        with self.assertRaisesRegex(ValueError, 'RETIRING'):
            launcher._lane_admission(self.c, 'TASK-1', self.slot)
        self.assertEqual(self.reconcile(6)['outcome'], 'ERROR-ENDED')
        self.assertEqual(self.reconcile(7)['outcome'], 'ERROR-ENDED')
        self.assertEqual(self.fold().phase, 'FREE')
        self.assertEqual(self.actions, [('--text', '/exit', '--enter')])

    def test_error_retirement_refuses_bound_or_unverified_target_before_exit_intent(self):
        self.error_checkout()
        before = self.journal.read_bytes()
        for binding, reason in (
            ({'run': {'id': 'run_other', 'coordinator_handle': 'pane'}}, 'must not be Run-bound'),
            ({}, 'Run binding is unknown'),
        ):
            with self.subTest(binding=binding):
                self.run_bindings['pane'] = binding
                with self.assertRaisesRegex(ValueError, reason):
                    self.retire_error()
                self.assertEqual(self.journal.read_bytes(), before)
                self.assertEqual(self.actions, [])
        self.run_bindings['pane'] = {'run': None}
        self.terminal['incarnationId'] = 'replacement'
        with self.assertRaisesRegex(ValueError, 'exact retirement pane disconnected, changed or unknown'):
            self.retire_error()
        self.assertEqual(self.journal.read_bytes(), before)
        self.assertEqual(self.actions, [])

    def test_error_retirement_refuses_if_main_loses_run_binding_during_preflight(self):
        self.error_checkout()
        before = self.journal.read_bytes()

        def collect(_):
            self.run_bindings['main'] = {'run': None}
            return self.inventory

        with patch.object(lane_retirement.health, 'collect', side_effect=collect):
            with self.assertRaisesRegex(CommandError, 'caller_not_bound_to_configured_run'):
                self.retire_error()
        self.assertEqual(self.journal.read_bytes(), before)
        self.assertEqual(self.actions, [])

    def test_error_retirement_refuses_if_target_exits_during_final_main_lookup(self):
        self.error_checkout()
        before = self.journal.read_bytes()

        def main_binding(c, *args):
            if lookup.call_count == 2:
                self.terminal.update(connected=False, writable=False)
            return self.run_current(c, *args)

        with patch.object(lane_retirement.steering, 'request', side_effect=main_binding) as lookup:
            with self.assertRaisesRegex(ValueError, 'exact retirement pane disconnected'):
                self.retire_error()
        self.assertEqual(self.journal.read_bytes(), before)
        self.assertEqual(self.actions, [])

    def test_error_retirement_preserves_unfinished_thread_open_receipt(self):
        self.error_checkout()
        before = self.journal.read_bytes()
        name, attempt = lane_threads._read_attempt(self.c, self.fold())
        attempt = {**attempt, 'thread_id': 'fleet-registered-locally'}
        del attempt['recorded']
        state.write(self.c, name, attempt)
        with self.assertRaisesRegex(ValueError, 'unfinished thread open receipt'):
            self.retire_error()
        self.assertEqual(self.journal.read_bytes(), before)
        self.assertEqual(state.read(self.c, name, {}), attempt)
        self.assertEqual(self.actions, [])

    def test_error_retirement_refuses_placeholder_only_next_action(self):
        _, _, _, note = self.error_checkout()
        _, backup_line = note['body'].split('\n', 1)
        before = self.journal.read_bytes()
        for action in ('<next step> / <validation>', '<outer <inner>> + <verification>'):
            with self.subTest(action=action):
                note['body'] = f'TASK-1 resume: Next-Action: {action}\n{backup_line}'
                with self.assertRaisesRegex(ValueError, 'concrete Next-Action'):
                    self.retire_error()
                self.assertEqual(self.journal.read_bytes(), before)
                self.assertEqual(self.actions, [])
        note['body'] = f'TASK-1 resume: Next-Action: <branch> Re-run the regression <test>\n{backup_line}'
        self.assertEqual(self.retire_error()['outcome'], 'ERROR-ENDED')

    def test_error_retirement_requires_dispositions_for_all_unacknowledged_steering(self):
        _, _, _, note = self.error_checkout()
        name, attempt = lane_threads._read_attempt(self.c, self.fold())
        state.write(self.c, name, {**attempt, 'steering': {
            'first': {'status': 'sent', 'message_id': 'msg_first'},
            'second': {'status': 'sent', 'message_id': 'msg_second'},
            'ack': {'status': 'sent', 'message_id': 'msg_ack', 'acknowledged_at': 1},
        }})
        note['body'] += '\nmsg_first: Carry forward the approved change'
        with_first = note['body']
        before = self.journal.read_bytes()
        for invalid in (
            '', 'Steering: msg_second', 'msg_second', 'msg_second:', 'msg_second: \t',
            'msg_second:\nDefer until Main confirms', 'msg_second_extra: Defer',
            'See msg_second: Defer',
        ):
            with self.subTest(invalid=invalid):
                note['body'] = f'{with_first}\n{invalid}'
                with self.assertRaisesRegex(ValueError, r'Pad note for: msg_second$'):
                    self.retire_error()
                self.assertEqual(self.journal.read_bytes(), before)
                self.assertEqual(self.actions, [])
        note['body'] = f'{with_first}\nmsg_second: Superseded: use the updated brief'
        self.assertEqual(self.retire_error()['outcome'], 'ERROR-ENDED')
        self.assertEqual(self.fold().evidence['error_ended']['outstanding_steering'], ['msg_first', 'msg_second'])

    def test_error_retirement_refuses_without_bound_main_backup_and_exact_pad_note(self):
        git, backup, _, note = self.error_checkout()
        with patch.object(lane_retirement.steering, 'request', return_value={'run': None}):
            with self.assertRaisesRegex(CommandError, 'caller_not_bound_to_configured_run'):
                self.retire_error()
        with self.assertRaisesRegex(ValueError, 'mutually exclusive'):
            self.retire_error(pr=42)
        with patch.dict(note, item_id='other'):
            with self.assertRaisesRegex(ValueError, 'exact resume-note'):
                self.retire_error()
        name, attempt = lane_threads._read_attempt(self.c, self.fold())
        for key, receipt, diagnostic in (
            ('question', {'status': 'sent'}, 'pending or ambiguous thread actions'),
            ('steering', {'token': {'status': 'sending'}}, 'pending or ambiguous thread actions'),
            ('park', {'status': 'sending'}, 'PARK in progress'),
        ):
            with self.subTest(key=key):
                state.write(self.c, name, {**attempt, key: receipt})
                with self.assertRaisesRegex(ValueError, diagnostic):
                    self.retire_error()
        state.write(self.c, name, attempt)
        path = Path(self.slot) / 'staged.txt'
        path.write_text('work not represented by the backup')
        blob = git('hash-object', '-w', str(path))
        git('update-index', '--add', '--cacheinfo', f'100644,{blob},staged.txt')
        with self.assertRaisesRegex(ValueError, 'clean tracked worktree'):
            self.retire_error()
        git('symbolic-ref', backup, 'refs/heads/task')
        with self.assertRaisesRegex(ValueError, 'direct local backup'):
            self.retire_error()
        self.assertEqual((self.fold().phase, self.actions), ('STARTED', []))

    @staticmethod
    def publication(*, head='a' * 40, armed=None, queued=None, repo_id=9):
        return {'data': {'repository': {'databaseId': repo_id, 'pullRequest': {
            'state': 'OPEN', 'headRefOid': head, 'headRefName': 'task',
            'headRepository': {'databaseId': repo_id}, 'autoMergeRequest': armed, 'mergeQueueEntry': queued,
        }}}}

    def test_auto_merge_retirement_requires_clear_publication_on_entire_launch_branch(self):
        self.c['publication'] = {'mode': 'auto_merge'}
        repo = {'id': 9, 'full_name': self.c['repo']}
        head = 'a' * 40
        pull = {'number': 43, 'state': 'open', 'auto_merge': None,
                'base': {'repo': repo, 'ref': 'release'},
                'head': {'ref': 'task', 'repo': repo, 'sha': head}}
        fork = {**pull, 'number': 44, 'auto_merge': {},
                'head': {**pull['head'], 'repo': {'id': 10}}}
        initial = self.journal.read_bytes()
        partial = self.publication()
        del partial['data']['repository']['pullRequest']['autoMergeRequest']
        cases = [
            # REST saw an unarmed PR; the same head is now armed but not queued.
            (self.publication(armed={'enabledAt': 'now', 'enabledBy': {'login': 'builder'}}),
             'native auto-merge armed'),
            (self.publication(queued={'id': 'queued'}), 'native merge queue'),
            (CommandError('queue denied'), 'state unavailable'),
            ({**self.publication(), 'errors': [{'message': 'partial observation'}]}, 'state unavailable'),
            (self.publication(head='b' * 40), 'state unavailable'),
            (self.publication(repo_id=10), 'state unavailable'),
            (partial, 'state unavailable'),
        ]
        for observation, reason in cases:
            with (self.subTest(reason=reason, observation=observation),
                  patch.object(lane_retirement, 'gh', side_effect=[repo, [[fork], [pull]], observation])):
                with self.assertRaisesRegex(ValueError, reason):
                    self.retire()
                self.assertEqual((self.journal.read_bytes(), self.actions), (initial, []))
        self.idle.assert_not_called()

        with patch.object(lane_retirement, 'gh', side_effect=[repo, [[fork], [pull]], self.publication()]) as gh:
            self.assertEqual(self.retire()['phase'], 'FREE')
            gh.assert_any_call(self.c, 'api', '--paginate', '--slurp',
                               'https://api.github.com/repos/test/project/pulls?state=open&head=test%3Atask&per_page=100')
            self.assertEqual(gh.call_args.args[-1], 'pr=43')
        self.assertEqual(self.fold().released_completion['pr'], 42)

    def attest(self, evidence='Verified #42 against the exact launch and result.'):
        return lane_retirement.retire(self.c, self.slot, 'launch', attest_pr=42, evidence=evidence)

    def test_run_bound_main_attestation_survives_exit_intent_and_release(self):
        lane = self.fold()
        head, branch = 'a' * 40, 'replacement'
        finished_at = datetime.fromtimestamp(lane.accepted_at + 120, timezone.utc).isoformat()
        pull = {'number': 42, 'merged_at': finished_at, 'base': {'repo': {'id': 9}},
                'head': {'ref': branch, 'sha': head, 'repo': {'id': 9, 'full_name': self.c['repo']}}}
        fork = {**pull, 'head': {**pull['head'], 'repo': {'id': 42, 'full_name': 'fork/project'}}}
        expected = {'terminal': 'main', 'run': 'run_test', 'result_message_id': 'result',
                    'evidence': 'Verified #42 against the exact launch and result.'}

        def observe_intent(c, *args):
            if args[1] == 'send':
                self.assertEqual(self.fold().intent['completion']['attestation'], expected)
            return self.native(c, *args)

        with (patch.object(lane_completion, '_require_clock'),
              patch.object(lane_completion, 'gh', side_effect=[fork, pull]),
              patch.object(lane_retirement, 'orca', side_effect=observe_intent),
              patch.object(lane_retirement.steering, 'request', return_value={
                  'run': {'id': 'run_test', 'coordinator_handle': 'main'},
              })):
            with self.assertRaisesRegex(ValueError, 'exact PR base and source repository IDs'):
                self.attest()
            self.assertEqual((self.fold().phase, self.actions), ('STARTED', []))
            self.assertEqual(self.attest()['phase'], 'FREE')
        self.assertEqual(self.fold().released_completion['source_branch'], branch)
        self.assertEqual(self.fold().released_completion['attestation'], expected)

    def test_attestation_rejects_bad_evidence_unbound_main_and_unsettled_result(self):
        with patch.object(lane_retirement.steering, 'request', return_value={'run': None}) as binding:
            for evidence in (None, '', 'not\nprintable', 'x' * 2001):
                with self.subTest(evidence=evidence), self.assertRaisesRegex(ValueError, 'printable line'):
                    self.attest(evidence)
            with patch.dict('os.environ', {'ORCA_TERMINAL_HANDLE': 'builder'}):
                with self.assertRaisesRegex(ValueError, 'configured Main terminal'):
                    self.attest()
            binding.assert_not_called()
            with self.assertRaisesRegex(CommandError, 'caller_not_bound_to_configured_run'):
                self.attest()
            binding.return_value = {'run': {'id': 'run_test', 'coordinator_handle': 'main'}}
            name, _ = lane_threads._read_attempt(self.c, self.fold())
            state.write(self.c, name, {**self.attempt, 'result': {'status': 'sending'}})
            with self.assertRaisesRegex(ValueError, 'canonical attempt to be settled'):
                self.attest()
        self.assertEqual((self.fold().phase, self.actions), ('STARTED', []))

    def attest_no_pr(self):
        return lane_retirement.retire(self.c, self.slot, 'launch', attest_no_pr=True,
                                      evidence='PR #42 closed without merge.')

    def test_no_pr_attestation_refuses_unbound_main_and_unsettled_result(self):
        with patch.object(lane_retirement.steering, 'request', return_value={'run': None}) as binding:
            with self.assertRaisesRegex(CommandError, 'caller_not_bound_to_configured_run'):
                self.attest_no_pr()
            binding.return_value = {'run': {'id': 'run_test', 'coordinator_handle': 'main'}}
            name, _ = lane_threads._read_attempt(self.c, self.fold())
            state.write(self.c, name, {**self.attempt, 'result': {'status': 'sending'}})
            with self.assertRaisesRegex(ValueError, 'canonical attempt to be settled'):
                self.attest_no_pr()
        self.idle.assert_not_called()
        self.assertEqual((self.fold().phase, self.actions), ('STARTED', []))

    def test_no_pr_attestation_requires_done_and_all_branch_pages_before_exit(self):
        lane = self.fold()
        stamp = datetime.fromtimestamp(lane.accepted_at + 1, timezone.utc).isoformat()
        merged = {'number': 42, 'merged_at': stamp, 'base': {'repo': {'id': 9}},
                  'head': {'ref': 'task', 'repo': {'id': 9}}}
        recent = {**merged, 'merged_at': datetime.fromtimestamp(
            lane.accepted_at - 59, timezone.utc).isoformat(timespec='seconds')}
        historical = {**merged, 'merged_at': datetime.fromtimestamp(
            lane.accepted_at - 61, timezone.utc).isoformat(timespec='seconds')}
        closed = {**merged, 'merged_at': None}
        fork = {**merged, 'head': {'ref': 'task', 'repo': {'id': 99}}}
        item = {'workspace_id': 'workspace', 'id': 'item', 'fields': {'status': 'in-progress'}}
        repo = {'id': 9, 'full_name': 'test/project'}
        expected = {'terminal': 'main', 'run': 'run_test', 'result_message_id': 'result',
                    'evidence': 'PR #42 closed without merge.'}

        def observe_intent(c, *args):
            if args[1] == 'send':
                self.assertEqual(self.fold().intent['completion']['attestation'], expected)
            return self.native(c, *args)

        with (patch.object(lane_retirement.steering, 'request', return_value={
                  'run': {'id': 'run_test', 'coordinator_handle': 'main'},
              }),
              patch.object(lane_completion, '_require_clock'),
              patch.object(lane_completion, 'json_run', return_value=item),
              patch.object(lane_completion, 'gh', side_effect=[
                  {**repo, 'full_name': 'new-owner/project'},
                  repo, [[closed], [merged]],
                  repo, [[closed], [recent]],
                  repo, CommandError('unavailable'),
                  repo, [[closed, historical], [fork]],
              ]) as github,
              patch.object(lane_retirement, 'orca', side_effect=observe_intent)):
            with self.assertRaisesRegex(ValueError, 'standalone No-PR marker'):
                self.retire(pr=None)
            with self.assertRaisesRegex(ValueError, 'finished Pad task to be done'):
                self.attest_no_pr()
            github.assert_not_called()
            item['fields']['status'] = 'done'
            with self.assertRaisesRegex(ValueError, 'GitHub repository identity changed'):
                self.attest_no_pr()
            github.assert_called_once_with(self.c, 'api', 'https://api.github.com/repos/test/project')
            for case in ('post-launch merge', 'recent pre-launch merge'):
                with self.subTest(case=case), self.assertRaisesRegex(ValueError, 'PR #42 merged from the launch branch'):
                    self.attest_no_pr()
            with self.assertRaisesRegex(ValueError, 'could not verify merged PR history'):
                self.attest_no_pr()
            self.idle.assert_not_called()
            self.assertEqual((self.fold().phase, self.actions), ('STARTED', []))
            self.assertEqual(self.attest_no_pr()['phase'], 'FREE')
            github.assert_called_with(
                self.c, 'api', '--paginate', '--slurp',
                'https://api.github.com/repos/test/project/pulls?state=closed&head=test%3Atask&per_page=100',
            )
        self.assertEqual(self.actions, [('--text', '/exit', '--enter')])
        self.assertEqual(self.fold().released_completion['attestation'], expected)
        self.assertEqual(self.fold().released_completion['kind'], 'investigation')
        self.assert_successor_rejects_other_slots()

    def test_refuses_non_main_unsettled_and_no_pr_with_pr_before_input(self):
        with patch.dict('os.environ', {'ORCA_TERMINAL_HANDLE': 'builder'}):
            with self.assertRaisesRegex(ValueError, 'configured Main'):
                self.retire()
        name, _ = lane_threads._read_attempt(self.c, self.fold())
        state.write(self.c, name, {**self.attempt, 'result': {'status': 'sending'}})
        for pr in (42, None):
            with self.assertRaisesRegex(ValueError, 'canonical attempt to be settled'):
                self.retire(pr=pr)
        state.write(self.c, name, {**self.attempt, 'result': {
            **self.attempt['result'], 'body': 'No-PR: verified behavior',
        }})
        with self.assertRaisesRegex(ValueError, 'No-PR result does not qualify'):
            self.retire(pr=42)
        self.assertEqual(self.actions, [])
        self.assertEqual(self.fold().phase, 'STARTED')

    def record_investigation(self, body):
        name, _ = lane_threads._read_attempt(self.c, self.fold())
        state.write(self.c, name, {**self.attempt, 'result': {
            **self.attempt['result'], 'body': body,
            'handoff_boundary': self.attempt['result']['settled_at'],
        }})

    def test_investigation_reads_pad_before_idle_proof_and_fences_same_ref(self):
        self.record_investigation('Verified behavior.\nNo-PR: no defect found')
        timeline = []

        def observe_pad(argv, _cwd):
            self.assertEqual(argv, ['pad', '--workspace', 'test', 'item', 'show', 'TASK-1', '--format', 'json'])
            timeline.append('pad')
            return {'workspace_id': 'workspace', 'id': 'item', 'fields': {'status': 'done'}}

        def prove_idle(*args):
            timeline.append('idle')
            return {'process': self.process}

        def native(c, *args):
            if args[1] == 'send':
                timeline.append('exit')
            return self.native(c, *args)

        self.idle.side_effect = prove_idle
        with (patch.object(lane_completion, '_require_clock'),
              patch.object(lane_completion, 'json_run', side_effect=observe_pad),
              patch.object(lane_retirement, 'orca', side_effect=native)):
            self.assertEqual(self.retire(pr=None)['phase'], 'FREE')
        self.assertEqual(timeline, ['pad', 'idle', 'exit'])
        self.assertEqual(self.fold().released_completion, {
            'kind': 'investigation', 'finished_ref': 'TASK-1', 'launch_id': 'launch',
            'evidence': 'no defect found', 'settled_at': self.attempt['result']['settled_at'],
        })
        self.assert_successor_rejects_other_slots()

    def test_investigation_refuses_missing_standalone_marker_or_open_pad_before_idle(self):
        item = {'workspace_id': 'workspace', 'id': 'item', 'fields': {'status': 'in-progress'}}
        with (patch.object(lane_completion, '_require_clock'),
              patch.object(lane_completion, 'json_run', return_value=item) as pad):
            self.record_investigation('Inline No-PR: does not count')
            with self.assertRaisesRegex(ValueError, 'standalone No-PR marker'):
                self.retire(pr=None)
            pad.assert_not_called()
            self.record_investigation('No-PR: no defect found')
            with self.assertRaisesRegex(ValueError, 'finished Pad task to be done'):
                self.retire(pr=None)
        self.idle.assert_not_called()
        self.assertEqual((self.fold().phase, self.actions), ('STARTED', []))

    def test_historical_probe_without_run_can_drain_without_task_completion(self):
        self.journal.unlink()
        self.start({})
        name, attempt = lane_threads._read_attempt(self.c, self.fold())
        state.write(self.c, name, {'scope': attempt['scope']})
        with self.assertRaisesRegex(ValueError, 'startup probe does not accept a PR'):
            self.retire(pr=42)
        self.assertEqual(self.actions, [])
        self.assertEqual(self.retire(pr=None)['phase'], 'FREE')
        self.assertEqual(self.actions, [('--text', '/exit', '--enter')])
        self.assertIsNone(self.fold().released_completion)

    def assert_successor_rejects_other_slots(self):
        other = str(Path(self.slot) / 'other')
        Path(other).mkdir()
        with lanelog.locked(self.c, other) as log:
            log.append('import_free', {'observed_slot': state.slot_key(other), 'observed_seq': 0,
                       'evidence': {'disposition': 'NO-LEGACY-OCCUPANCY',
                                    'proof': {'source': 'fixture'}}}, expected_seq=0)
        self.c['builder'].update(slots=[other, self.slot], max=2)
        for selected in (self.slot, other, None):
            with (self.subTest(slot=selected), patch.object(launcher, 'require_descriptor_exec'),
                  patch.object(launcher, 'resolve_model') as model):
                model.side_effect = AssertionError('unsafe successor reached model selection')
                with self.assertRaisesRegex(ValueError, 'different task after log-mode retirement'):
                    launcher.launch(self.c, 'TASK-1', selected)
        launcher._lane_admission(self.c, 'TASK-2', self.slot)
        self.assertEqual(lanelog.read_snapshot(self.c, other).phase, 'FREE')
        self.assertEqual(self.fold().phase, 'FREE')

    def test_merge_completion_survives_lost_exit_reply_reconcile_and_reservation_cancel(self):
        self.sent = CommandError('lost exit reply')
        with self.assertRaisesRegex(ValueError, 'exit delivery unknown'):
            self.retire()
        self.assertEqual(self.reconcile(6)['phase'], 'SETTLED')
        self.assertEqual(self.reconcile(7)['phase'], 'FREE')
        release = self.fold().released_completion
        self.assertEqual(release['kind'], 'merge')
        self.assertEqual(release['launch_id'], 'launch')
        self.assertEqual(release['pr'], 42)
        with lanelog.locked(self.c, self.slot, existing=True) as log:
            log.append('reserve', {'launch_id': 'new', 'ref': 'TASK-2', 'session_id': 'new-uuid',
                                   'request': {'journal_dir': self.slot, 'authority': {'executable': '/bin/omp'},
                                               'worktree': 'worktree', 'pty_process': 'exec-omp',
                                               'argv': ['/bin/omp', '--session-id', 'new-uuid']}}, expected_seq=8)
        self.assertEqual(self.reconcile(9, launch='new')['phase'], 'FREE')
        self.assertEqual(self.fold().released_completion, release)
        self.assertEqual(self.actions, [('--text', '/exit', '--enter')])
        self.assert_successor_rejects_other_slots()

    def record_park(self, note='note'):
        lane = self.fold()
        name, attempt = lane_threads._read_attempt(self.c, lane)
        state.write(self.c, name, {'scope': attempt['scope'], 'recorded': True, 'park': {
            'recorded': True, 'resume_note': note, 'message_id': 'park-message',
        }})
        with lanelog.locked(self.c, self.slot, existing=True) as log:
            log.append('parked', {**lanelog._launch_observation(lane), 'resume_note': 'note'},
                       expected_seq=lane.seq)

    def test_park_retire_still_checks_recorded_auto_merge_after_switch_to_manual(self):
        bindings = {**self.fold().request, 'auto_merge': True}
        self.journal.unlink()
        self.start(bindings)
        self.record_park()
        self.c['publication'] = {'mode': 'manual'}
        initial = self.journal.read_bytes()
        repo = {'id': 9, 'full_name': self.c['repo']}
        head = 'a' * 40
        pull = {'number': 42, 'state': 'open', 'base': {'repo': repo},
                'head': {'ref': 'task', 'repo': repo, 'sha': head}}
        reads = [repo, [[pull]]]
        with patch.object(lane_retirement, 'gh', side_effect=[
            *reads, self.publication(armed={}),
            *reads, self.publication(queued={'id': 'queued'}),
            *reads, self.publication(),
        ]):
            with self.assertRaisesRegex(ValueError, 'native auto-merge armed'):
                self.retire(pr=None)
            self.assertEqual((self.journal.read_bytes(), self.actions), (initial, []))

            with self.assertRaisesRegex(ValueError, 'native merge queue'):
                self.retire(pr=None)
            self.assertEqual((self.journal.read_bytes(), self.actions), (initial, []))

            self.assertEqual(self.retire(pr=None)['phase'], 'FREE')
        self.assertEqual(self.fold().released_completion['kind'], 'park')

    def test_park_retire_refuses_mismatched_receipt(self):
        self.record_park(note='different-note')
        with self.assertRaisesRegex(ValueError, 'exact recorded PARK receipt'):
            self.retire(pr=None)
        self.assertEqual(self.actions, [])
        self.assertEqual(self.fold().phase, 'PARKED')

    def test_park_retirement_fences_old_ref_until_replacement_is_accepted(self):
        self.record_park()
        with self.assertRaisesRegex(ValueError, 'does not accept --pr'):
            self.retire()
        self.assertEqual(self.actions, [])
        self.assertEqual(self.retire(pr=None)['phase'], 'FREE')
        self.assertEqual(self.actions, [('--text', '/exit', '--enter')])
        self.assertEqual(self.fold().released_completion, {
            'kind': 'park', 'finished_ref': 'TASK-1', 'launch_id': 'launch', 'resume_note': 'note',
        })
        self.assert_successor_rejects_other_slots()

        new_tree = {**self.tree, 'branch': 'task-2'}
        new_pane = {'handle': 'new-pane', 'incarnationId': 'new-inc', 'worktreeId': new_tree['id']}

        def create(*args):
            self.assertEqual(self.fold().phase, 'DISPATCHING')
            self.assertEqual(self.fold().released_completion['finished_ref'], 'TASK-1')
            return {'terminal': new_pane}

        with (lanelog.locked(self.c, self.slot, existing=True) as log,
              patch.object(launcher, 'orca', side_effect=create),
              patch.object(launcher, '_observe_startup', side_effect=lambda accepted, *_: (
                  'started', {**lanelog._launch_observation(accepted), 'proof': {'source': 'journal'}},
              ))):
            launched = launcher._dispatch_logged(
                self.c, log, new_tree, self.inventory, 'TASK-2', 'new', 'new-uuid',
                ['/bin/omp', '--session-id', 'new-uuid'], self.session_dir,
                [1, 2, 3, 4], 'exec omp',
                {'workspace_id': 'workspace', 'id': 'new-item'}, 9,
                quota_snapshot={'quota': {'provider': 'test', 'fetched_at': time.time()}},
            )
        self.assertEqual((launched.phase, launched.ref, launched.terminal), ('STARTED', 'TASK-2', 'new-pane'))
        launcher._lane_admission(self.c, 'TASK-1', self.c['builder']['slots'][0])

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

    def reconcile(self, seq, launch='launch', **kwargs):
        with patch.dict('os.environ', {'ORCA_TERMINAL_HANDLE': 'main'}):
            return lane_reconcile.reconcile(self.c, self.slot, launch, seq, **kwargs)

    def outside_exit(self):
        self.c['orca_repo_id'] = 'repo'
        scope = {'hostIds': ['local'], 'omittedHostIds': []}
        self.rosters = {
            'worktrees': {'worktrees': [self.tree | {'repoId': 'repo', 'hostId': 'local', 'isArchived': False}],
                          'totalCount': 1, 'truncated': False, 'hostScope': scope},
            'terminals': {'terminals': [], 'totalCount': 0, 'truncated': False, 'hostScope': scope},
        }

        def roster(c, resource, action, *args):
            self.assertEqual(action, 'list')
            self.assertEqual(args[-2:], ('--environment', 'local'))
            return self.rosters['worktrees' if resource == 'worktree' else 'terminals']

        self.enterContext(patch.object(lane_reconcile, 'orca', side_effect=roster))
        self.lease = self.enterContext(patch.object(lane_reconcile, 'json_run',
                                                  return_value={'held': [], 'unknown': []}))
        proc = Path(self.slot) / 'proc'
        (proc / 'self').mkdir(parents=True)
        (proc / 'self/cmdline').write_bytes(b'fleet\0')
        (proc / 'self/mountinfo').write_text(f'1 2 0:1 / {proc} rw - proc proc rw\n')
        self.enterContext(patch.object(lane_reconcile, 'PROC', proc))
        self.evidence = 'Main verified the builder exited outside Fleet'

    def test_outside_exit_merged_pr_settles_then_releases_without_input(self):
        self.outside_exit()
        self.run_bindings = {'main': {'run': {'id': 'run_test', 'coordinator_handle': 'main'}}}
        with patch.object(lane_retirement.steering, 'request', side_effect=self.run_current):
            # Interrupt after the first commit by observing a newly held lease.
            first_lease = self.lease.return_value
            self.lease.side_effect = [first_lease, {'held': ['uuid'], 'unknown': []}, first_lease]
            with self.assertRaisesRegex(ValueError, 'session still has an owner'):
                self.reconcile(5, pr=42, evidence=self.evidence)
            self.assertEqual(self.fold().phase, 'SETTLED')
            self.assertEqual(self.fold().evidence['completion']['pr'], 42)
            with self.assertRaisesRegex(ValueError, 'stale lane sequence'):
                self.reconcile(5, pr=42, evidence=self.evidence)
            self.assertEqual(self.reconcile(6)['phase'], 'FREE')
            self.assertEqual(self.fold().released_completion['pr'], 42)
        self.assertEqual(self.actions, [])

    def test_outside_exit_refuses_pane_opened_after_release_process_proof(self):
        self.outside_exit()
        bound = {'run': {'id': 'run_test', 'coordinator_handle': 'main'}}
        self.enterContext(patch.object(lane_retirement.steering, 'request', return_value=bound))
        lease = self.lease.return_value
        shell = self.terminal | {'handle': 'new-shell', 'incarnationId': 'new-incarnation',
                                 'executionHostId': 'local'}

        def session_lease(*args):
            if self.lease.call_count == 2:
                terminals = self.rosters['terminals']
                terminals['terminals'].append(shell)
                terminals['totalCount'] = 1
            return lease

        self.lease.side_effect = session_lease
        with self.assertRaisesRegex(ValueError, 'vacant slot'):
            self.reconcile(5, pr=42, evidence=self.evidence)
        self.assertEqual(self.fold().phase, 'SETTLED')
        self.assertEqual(self.actions, [])

    def test_outside_exit_refuses_unscoped_pane_with_incomplete_identity(self):
        self.outside_exit()
        bound = {'run': {'id': 'run_test', 'coordinator_handle': 'main'}}
        roster = self.rosters['terminals']
        row = {'handle': 'different-pane', 'executionHostId': 'local',
               'worktreeId': None, 'worktreePath': None}
        clear = self.lease.return_value
        with patch.object(lane_retirement.steering, 'request', return_value=bound):
            before = self.journal.read_bytes()
            for row_change in ({}, {'incarnationId': None}, {'incarnationId': ''}):
                with self.subTest(row_change=row_change), patch.dict(
                        roster, terminals=[row | row_change], totalCount=1):
                    with self.assertRaisesRegex(ValueError, 'known local pane identities'):
                        self.reconcile(5, pr=42, evidence=self.evidence)
                    self.assertEqual(self.journal.read_bytes(), before)

            self.lease.side_effect = [clear, {'held': ['uuid'], 'unknown': []}, clear, clear]
            with self.assertRaisesRegex(ValueError, 'session still has an owner'):
                self.reconcile(5, pr=42, evidence=self.evidence)
            self.assertEqual(self.fold().phase, 'SETTLED')
            before = self.journal.read_bytes()
            with patch.dict(roster, terminals=[row | {'incarnationId': None}], totalCount=1):
                with self.assertRaisesRegex(ValueError, 'known local pane identities'):
                    self.reconcile(6)
            self.assertEqual(self.journal.read_bytes(), before)

            with patch.dict(roster, terminals=[row | {'incarnationId': 'other-inc'}], totalCount=1):
                self.assertEqual(self.reconcile(6)['phase'], 'FREE')
        self.assertEqual(self.actions, [])

    def test_outside_exit_rechecks_run_authority_at_both_writes(self):
        self.outside_exit()
        bound = {'run': {'id': 'run_test', 'coordinator_handle': 'main'}}
        rebound = {'run': {'id': 'run_test', 'coordinator_handle': 'different-main'}}

        with patch.object(lane_retirement.steering, 'request') as native:
            with self.assertRaisesRegex(ValueError, 'stale lane sequence'):
                self.reconcile(4, pr=42, evidence=self.evidence)
            native.assert_not_called()

        with patch.object(lane_retirement.steering, 'request', side_effect=[bound, rebound]):
            with self.assertRaisesRegex(CommandError, 'caller_not_bound_to_configured_run'):
                self.reconcile(5, pr=42, evidence=self.evidence)
        self.assertEqual(self.fold().phase, 'STARTED')

        with patch.object(lane_retirement.steering, 'request', side_effect=[bound, bound, rebound]):
            with self.assertRaisesRegex(CommandError, 'caller_not_bound_to_configured_run'):
                self.reconcile(5, pr=42, evidence=self.evidence)
        self.assertEqual(self.fold().phase, 'SETTLED')

        with patch.object(lane_retirement.steering, 'request', return_value=bound):
            self.assertEqual(self.reconcile(6)['phase'], 'FREE')
        self.assertEqual(self.actions, [])

    def test_outside_exit_resume_refuses_main_bound_to_another_configured_run(self):
        self.outside_exit()
        bound = {'run': {'id': 'run_test', 'coordinator_handle': 'main'}}
        clear = self.lease.return_value
        self.lease.side_effect = [clear, {'held': ['uuid'], 'unknown': []}, clear]

        with patch.object(lane_retirement.steering, 'request', return_value=bound) as native:
            with self.assertRaisesRegex(ValueError, 'session still has an owner'):
                self.reconcile(5, pr=42, evidence=self.evidence)
            self.assertEqual(self.fold().phase, 'SETTLED')
            before = self.journal.read_bytes()
            native.return_value = {'run': {'id': 'run_other', 'coordinator_handle': 'main'}}
            with patch.dict(self.c['coordinator'], run='run_other'):
                with self.assertRaisesRegex(ValueError, 'configured Run recorded at launch'):
                    self.reconcile(6)
            self.assertEqual(self.journal.read_bytes(), before)
            native.return_value = bound
            self.assertEqual(self.reconcile(6)['phase'], 'FREE')
        self.assertEqual(self.actions, [])

    def test_outside_exit_resume_rechecks_ownership_after_main_lookup(self):
        self.outside_exit()
        bound = {'run': {'id': 'run_test', 'coordinator_handle': 'main'}}
        clear = self.lease.return_value
        held = {'held': ['uuid'], 'unknown': []}
        self.lease.side_effect = [clear, held]
        with patch.object(lane_retirement.steering, 'request', return_value=bound) as native:
            with self.assertRaisesRegex(ValueError, 'session still has an owner'):
                self.reconcile(5, pr=42, evidence=self.evidence)
            self.assertEqual(self.fold().phase, 'SETTLED')
            before = self.journal.read_bytes()
            self.lease.side_effect = None

            def late_owner(*args):
                # The resumed owner does not appear in the slot roster.
                self.lease.return_value = held
                return bound

            native.side_effect = late_owner
            with self.assertRaisesRegex(ValueError, 'session still has an owner'):
                self.reconcile(6)
            self.assertEqual(self.journal.read_bytes(), before)

            native.side_effect = None
            self.lease.return_value = clear
            self.assertEqual(self.reconcile(6)['phase'], 'FREE')
        self.assertEqual(self.actions, [])

    def test_outside_exit_resume_revalidates_exact_pad_note_and_its_custody(self):
        _, backup, head, note = self.error_checkout()
        self.outside_exit()
        name, attempt = lane_threads._read_attempt(self.c, self.fold())
        state.write(self.c, name, {**attempt, 'steering': {
            'first': {'status': 'sent', 'message_id': 'msg_first'},
        }})
        next_action = 'TASK-1 resume: Next-Action: Finish the test'
        backup_line = f'{backup} {head}'
        steer_line = 'msg_first: Carry the scope into the fresh brief'
        note['body'] = '\n'.join((next_action, backup_line, steer_line))
        clear = self.lease.return_value
        self.lease.side_effect = [clear, {'held': ['uuid'], 'unknown': []}]

        with self.assertRaisesRegex(ValueError, 'session still has an owner'):
            self.reconcile(5, evidence=self.evidence, resume_note='note')
        self.assertEqual(self.fold().phase, 'SETTLED')
        before = self.journal.read_bytes()
        self.lease.side_effect = None

        for comments, reason in (
            ([], 'exact resume-note comment'),
            ([note | {'id': 'replacement'}], 'exact resume-note comment'),
            ([note | {'body': note['body'].replace('Finish the test', 'TBD')}], 'Next-Action'),
            ([note | {'body': note['body'].replace(head, '0' * len(head))}], 'matching Pad line'),
            ([note | {'body': note['body'].replace(steer_line, 'msg_first:')}], 'msg_first'),
        ):
            with self.subTest(reason=reason), patch.object(lane_threads, 'json_run', return_value=comments):
                with self.assertRaisesRegex(ValueError, reason):
                    self.reconcile(6)
                self.assertEqual(self.journal.read_bytes(), before)

        self.assertEqual(self.reconcile(6)['phase'], 'FREE')
        self.assertIsNone(self.fold().released_completion)
        self.assertEqual(self.actions, [])

    def test_outside_exit_unfinished_requires_local_backup_and_is_not_completion(self):
        git, backup, head, _ = self.error_checkout()
        self.outside_exit()
        with self.assertRaisesRegex(ValueError, 'canonical attempt to be settled'):
            self.reconcile(5, evidence=self.evidence)
        git('update-ref', '-d', backup)
        with self.assertRaisesRegex(ValueError, 'requires a direct local backup'):
            self.reconcile(5, evidence=self.evidence, resume_note='note')
        self.assertEqual(self.fold().phase, 'STARTED')
        git('update-ref', backup, head)
        lane = self.fold()
        name, attempt = lane_threads._read_attempt(self.c, lane)
        state.write(self.c, name, attempt | {'result': {
            'recorded': True, 'message_id': 'result', 'body': 'Work cut short; publication incomplete.',
            'settled_at': lane.accepted_at + 70,
        }})
        clear = self.lease.return_value
        self.lease.side_effect = [clear, {'held': ['uuid'], 'unknown': []}, clear, clear]
        with self.assertRaisesRegex(ValueError, 'session still has an owner'):
            self.reconcile(5, evidence=self.evidence, resume_note='note')
        self.assertEqual(self.fold().phase, 'SETTLED')
        git('update-ref', '-d', backup)
        with self.assertRaisesRegex(ValueError, 'requires a direct local backup'):
            self.reconcile(6)
        self.assertEqual(self.fold().phase, 'SETTLED')
        git('update-ref', backup, head)
        self.assertEqual(self.reconcile(6)['outcome'], 'EXITED-OUTSIDE')
        self.assertEqual(self.fold().phase, 'FREE')
        self.assertIsNone(self.fold().released_completion)
        self.assertEqual(self.fold().evidence['resume']['head'], head)
        self.assertEqual(self.actions, [])

    def test_outside_exit_releases_exact_no_pr_completion(self):
        self.outside_exit()
        self.record_investigation('Verified behavior.\nNo-PR: no defect found')
        self.run_bindings = {'main': {'run': {'id': 'run_test', 'coordinator_handle': 'main'}}}
        item = {'workspace_id': 'workspace', 'id': 'item', 'fields': {'status': 'open'}}
        with (patch.object(lane_retirement.steering, 'request', side_effect=self.run_current),
              patch.object(lane_completion, '_require_clock'),
              patch.object(lane_completion, 'json_run', return_value=item)):
            with self.assertRaisesRegex(ValueError, 'done'):
                self.reconcile(5, evidence=self.evidence)
            self.assertEqual(self.fold().phase, 'STARTED')
            item['fields']['status'] = 'done'
            self.assertEqual(self.reconcile(5, evidence=self.evidence)['phase'], 'FREE')
            self.assertEqual(self.fold().released_completion['kind'], 'investigation')
        self.assertEqual(self.actions, [])

    def test_outside_exit_releases_recorded_park_without_another_report(self):
        self.outside_exit()
        self.record_park()
        self.run_bindings = {'main': {'run': {'id': 'run_test', 'coordinator_handle': 'main'}}}
        with patch.object(lane_retirement.steering, 'request', side_effect=self.run_current):
            with self.assertRaisesRegex(ValueError, 'PARK retirement does not accept --pr'):
                self.reconcile(6, evidence=self.evidence, pr=42)
            self.assertEqual(self.fold().phase, 'PARKED')
            self.assertEqual(self.reconcile(6, evidence=self.evidence)['phase'], 'FREE')
            self.assertEqual(self.fold().released_completion['resume_note'], 'note')
        self.assertEqual(self.actions, [])

    def test_outside_exit_of_unconfirmed_startup_requires_wip_custody(self):
        self.cut_journal(4)
        with lanelog.locked(self.c, self.slot, existing=True) as log:
            lane = log.snapshot()
            log.append('startup_unconfirmed', {**lanelog._launch_observation(lane),
                       'reason': 'header not yet written'}, expected_seq=4)
        self.error_checkout()
        self.outside_exit()
        with self.assertRaisesRegex(ValueError, 'requires --resume-note'):
            self.reconcile(5, evidence=self.evidence, pr=42)
        self.assertEqual(self.fold().phase, 'UNCONFIRMED')
        self.assertEqual(self.reconcile(5, evidence=self.evidence, resume_note='note')['outcome'], 'EXITED-OUTSIDE')
        self.assertEqual(self.fold().phase, 'FREE')
        self.assertIsNone(self.fold().released_completion)
        self.assertEqual(self.actions, [])

    def test_outside_exit_refuses_live_or_incompletely_observed_lanes(self):
        self.outside_exit()
        self.run_bindings = {'main': {'run': {'id': 'run_test', 'coordinator_handle': 'main'}}}
        terminal = self.terminal | {'executionHostId': 'local'}
        roster = self.rosters['terminals']
        with patch.object(lane_retirement.steering, 'request', side_effect=self.run_current):
            for changes, diagnostic in (
                ({'truncated': True}, 'complete local Orca roster'),
                ({'totalCount': 1}, 'complete local Orca roster'),
                ({'hostScope': {'hostIds': ['local'], 'omittedHostIds': ['remote']}}, 'complete local Orca roster'),
                ({'terminals': [terminal], 'totalCount': 1}, 'not live'),
                ({'terminals': [terminal | {'handle': 'other', 'incarnationId': 'next'}], 'totalCount': 1},
                 'vacant slot'),
            ):
                with self.subTest(diagnostic=diagnostic), patch.dict(roster, changes):
                    with self.assertRaisesRegex(ValueError, diagnostic):
                        self.reconcile(5, pr=42, evidence=self.evidence)
                    self.assertEqual(self.fold().phase, 'STARTED')
            proc = lane_reconcile.PROC / '42'
            proc.mkdir()
            (proc / 'cmdline').write_bytes(b'/bin/omp\0--session-dir\0' + bytes(self.session_dir) + b'\0')
            with self.assertRaisesRegex(ValueError, 'process still names the session or journal'):
                self.reconcile(5, pr=42, evidence=self.evidence)
            self.assertEqual(self.fold().phase, 'STARTED')
            (proc / 'cmdline').write_bytes(b'/bin/omp\0--resume\0')
            (proc / 'status').write_text('Uid:\t' + '\t'.join([str(os.getuid())] * 4) + '\n')
            (proc / 'fd').mkdir()
            (proc / 'fd/3').symlink_to(self.session_dir / 'session.jsonl')
            with self.assertRaisesRegex(ValueError, 'still has the journal open'):
                self.reconcile(5, pr=42, evidence=self.evidence)
            self.assertEqual(self.fold().phase, 'STARTED')
            (proc / 'fd/3').unlink()

            disconnected = terminal | {'worktreeId': None, 'worktreePath': None,
                                       'connected': False, 'writable': False}
            with patch.dict(roster, terminals=[disconnected], totalCount=1):
                self.assertEqual(self.reconcile(5, pr=42, evidence=self.evidence)['phase'], 'FREE')
                self.assertEqual(self.fold().shell['proof']['pane'], 'disconnected')
        self.assertEqual(self.actions, [])

    def cut_journal(self, seq):
        # Model interruption before the next record reaches its commit LF.
        lines = self.journal.read_bytes().splitlines(keepends=True)
        self.journal.write_bytes(b''.join(lines[:seq]) + lines[seq][:5])

    def test_reconcile_cancels_only_the_reservation_without_dispatch_intent(self):
        self.cut_journal(2)
        with patch('fleet.lane_retirement.health.collect', side_effect=AssertionError('unexpected Orca read')):
            self.assertEqual(self.reconcile(2)['event'], 'cancel_reservation')
        self.assertEqual(self.fold().phase, 'FREE')
        self.assertEqual(self.actions, [])

    def test_lost_create_reply_needs_exact_session_and_foreground_process(self):
        self.cut_journal(3)
        journal = self.session_dir / 'startup_uuid.jsonl'
        with patch('fleet.lane_reconcile._foreground') as foreground:
            with self.assertRaisesRegex(ValueError, 'no complete startup journal'):
                self.reconcile(3)
            journal.write_text('{"type":"session","id":"other"}\n')
            with self.assertRaisesRegex(ValueError, 'does not match launch'):
                self.reconcile(3)
            self.assertEqual(self.fold().phase, 'DISPATCHING')
            foreground.assert_not_called()
            journal.write_text(json.dumps({'type': 'session', 'id': 'uuid', 'cwd': self.slot}) + '\n')
            foreground.side_effect = ValueError('foreground proof missing')
            with self.assertRaisesRegex(ValueError, 'foreground proof missing'):
                self.reconcile(3)
            self.assertEqual(self.fold().phase, 'DISPATCHING')
            foreground.side_effect = None
            foreground.return_value = self.process
            with self.assertRaisesRegex(ValueError, 'requires the exact OMP startup timestamp'):
                self.reconcile(3)
            header = {'type': 'session', 'id': 'uuid', 'cwd': self.slot}
            for invalid in ('2025-01-01T00:00:00Z', '2035-01-01T00:00:00Z', '2025-01-01T01:00:00+01:00'):
                with self.subTest(timestamp=invalid):
                    journal.write_text(json.dumps(header | {'timestamp': invalid}) + '\n')
                    with self.assertRaisesRegex(ValueError, 'intent <= UTC startup <= recovery append'):
                        self.reconcile(3)
                    self.assertEqual(self.fold().phase, 'DISPATCHING')
            self.recover_with_historical_startup(journal, header)
            self.assertEqual(self.fold().evidence['proof']['process'], self.process)
            with self.assertRaisesRegex(ValueError, 'stale lane sequence'):
                self.reconcile(3)
            with patch.dict(self.terminal, incarnationId='replacement'):
                with self.assertRaisesRegex(ValueError, 'pane disconnected, changed or unknown'):
                    self.reconcile(4)
            self.assertEqual(self.reconcile(4)['event'], 'reconcile_started')
        self.assertEqual(self.actions, [])
        self.assert_historical_completion_evidence(self.fold())

    def recover_with_historical_startup(self, journal, header):
        records = self.journal.read_bytes().splitlines(keepends=True)
        for index, record in enumerate(records[:3]):
            event = json.loads(record)
            event['timestamp'] = '2025-01-01T00:00:00+00:00'
            records[index] = (json.dumps(event) + '\n').encode()
        self.journal.write_bytes(b''.join(records))
        startup = '2025-01-01T00:00:01Z'
        journal.write_text(json.dumps(header | {'timestamp': startup}) + '\n')
        self.assertEqual(self.reconcile(3)['phase'], 'DISPATCHED')
        recovered = json.loads(self.journal.read_bytes().splitlines()[-1])
        self.assertEqual(self.fold().accepted_at, datetime.fromisoformat(startup).timestamp())
        self.assertGreater(datetime.fromisoformat(recovered['timestamp']).timestamp(),
                           self.fold().accepted_at + 120)

    def assert_historical_completion_evidence(self, lane):
        head = 'a' * 40
        finished_at = '2025-01-01T00:02:00Z'
        pull = {'number': 11, 'merged_at': finished_at, 'base': {'repo': {'id': 9}},
                'head': {'ref': 'task', 'sha': head, 'repo': {'id': 9, 'full_name': self.c['repo']}}}
        commit = {'sha': head, 'committer': {'date': finished_at}}
        note = {'id': 'note', 'workspace_id': 'workspace', 'item_id': 'item',
                'created_at': finished_at, 'body': 'TASK-1 resume: Next-Action: Finish the patch'}

        def git(command, _, *, text=True, **kwargs):
            if not text:
                return b''
            if '--show-toplevel' in command:
                return self.slot
            if '--show-current' in command:
                return 'task'
            if command[-2:] == ['rev-parse', 'HEAD']:
                return head
            return ''

        with (patch('fleet.lane_completion._require_clock'),
              patch('fleet.lane_completion.gh', side_effect=[pull, commit]),
              patch('fleet.lane_threads.json_run', return_value=[note]),
              patch('fleet.lane_threads.run', side_effect=git),
              patch('fleet.lane_threads._require_pushed')):
            self.assertEqual(lane_completion.select_merge(self.c, lane, pr=11)['head_sha'], head)
            self.assertEqual(lane_threads._park_evidence(self.c, lane, self.slot, 'note'),
                             ('task', head, b''))

    def test_reconcile_unconfirmed_startup_does_not_repeat_launch(self):
        self.cut_journal(4)
        with lanelog.locked(self.c, self.slot, existing=True) as log:
            lane = log.snapshot()
            log.append('startup_unconfirmed', {**lanelog._launch_observation(lane),
                       'reason': 'header not yet written'}, expected_seq=4)
        (self.session_dir / 'startup_uuid.jsonl').write_text(
            json.dumps({'type': 'session', 'id': 'uuid', 'cwd': self.slot}) + '\n')
        with patch('fleet.lane_reconcile._foreground', return_value=self.process):
            self.assertEqual(self.reconcile(5)['phase'], 'STARTED')
        self.assertEqual(self.actions, [])

    def test_reconcile_rechecks_closed_pane_after_recording_lost_exit(self):
        self.sent = CommandError('lost exit reply')
        with self.assertRaisesRegex(ValueError, 'exit delivery unknown'):
            self.retire()
        self.witness['wait']['exitCause'] = {'kind': 'signaled', 'signal': 9}
        with self.assertRaisesRegex(ValueError, 'clean terminal exit unconfirmed'):
            self.reconcile(6)
        self.witness['wait']['exitCause'] = {'kind': 'exited', 'exitCode': 0}
        self.pty_exited = False
        with self.assertRaisesRegex(ValueError, 'clean terminal exit unconfirmed'):
            self.reconcile(6)
        self.pty_exited = True
        with patch.dict(self.terminal, incarnationId='replacement'):
            with self.assertRaisesRegex(ValueError, 'pane disconnected, changed or unknown'):
                self.reconcile(6)
        self.assertEqual(self.reconcile(6)['phase'], 'SETTLED')
        self.assertNotIn('exit_input', self.fold().evidence['proof'])
        self.assertFalse(self.show_after_exit)
        with patch('fleet.lane_retirement.health.collect', return_value={
            **self.inventory, 'panes': [{'path': self.slot, 'terminal': 'new', 'incarnation_id': 'inc2'}],
        }):
            with self.assertRaisesRegex(ValueError, 'slot vacancy unconfirmed'):
                self.reconcile(7)
        self.assertTrue(self.show_after_exit)
        self.assertEqual(self.reconcile(7)['phase'], 'FREE')
        self.assertEqual(self.actions, [('--text', '/exit', '--enter')])

    def test_empty_inventory_cannot_release_an_unproved_dispatch(self):
        self.cut_journal(3)
        with patch.dict('os.environ', {'ORCA_TERMINAL_HANDLE': 'other'}):
            with self.assertRaisesRegex(ValueError, 'configured Main'):
                lane_reconcile.reconcile(self.c, self.slot, 'launch', 3)
        with self.assertRaisesRegex(ValueError, 'exact current imported launch'):
            self.reconcile(3, launch='predecessor')
        self.inventory['panes'] = []
        with self.assertRaisesRegex(ValueError, 'requires exactly one worktree pane'):
            self.reconcile(3)
        self.assertEqual(self.fold().phase, 'DISPATCHING')
        self.assertEqual(self.actions, [])

    def test_reconcile_cannot_bypass_exact_pending_park_receipt(self):
        lane = self.fold()
        name, attempt = lane_threads._read_attempt(self.c, lane)
        self.inventory['panes'] = []
        for receipt in ({'state': 'SENDING'}, {'state': 'SENT', 'message_id': 'msg_1'}):
            state.write(self.c, name, {**attempt, 'park': receipt})
            with self.assertRaisesRegex(ValueError, 'PARK in progress'):
                self.reconcile(lane.seq)
        self.assertEqual(self.fold().phase, 'STARTED')
        self.assertEqual(self.actions, [])
