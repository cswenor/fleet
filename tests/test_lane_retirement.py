from contextlib import ExitStack, nullcontext, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import StringIO
import json
import os
import tempfile
import unittest
from pathlib import Path
import sys
import time
from unittest.mock import patch

from fleet import cli, commands, lane_completion, lane_reconcile, lane_retirement, lane_threads, lanelog, launcher
from fleet import restart, state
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
        self.merge_check = self.enterContext(patch.object(lane_retirement, 'select_merge', return_value=self.merge))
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
        lane = self.fold()
        receipt = lane.evidence['proof'] if lane.phase == 'SETTLED' else lane.intent
        self.assertEqual(receipt['process'], process)
        return self.pty_exited

    def native(self, c, *args):
        self.assertEqual(args[:1], ('terminal',))
        self.assertEqual(args[2:4], ('--terminal', self.terminal['handle']))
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
        with self.assertRaisesRegex(ValueError, 'completed PARK retirement'):
            launcher._lane_admission(self.c, 'TASK-1', self.slot, resume_parked=True)

    def test_retire_ignores_recorded_readiness_for_a_different_ref(self):
        name, attempt = lane_threads._read_attempt(self.c, self.fold())
        attempt['next_report'] = {
            'status': 'sent', 'recorded': True, 'message_id': 'ready', 'next_ref': 'TASK-2',
            'handoff': 'comment', 'completion': self.merge | {'pr': 43, 'handoff': 'comment'},
        }
        state.write(self.c, name, attempt)

        self.assertEqual(self.retire()['phase'], 'FREE')
        self.assertEqual(self.fold().released_completion['pr'], 42)
        self.assertEqual(self.actions, [('--text', '/exit', '--enter')])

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

    def test_error_retirement_refuses_placeholder_next_action(self):
        _, _, _, note = self.error_checkout()
        _, backup_line = note['body'].split('\n', 1)
        before = self.journal.read_bytes()
        for action in ('<next step> / <validation>', '<outer <inner>> + <verification>',
                       'TODO: <test>', 'T.B.D.', '1. <next step>', 'To be  determined', 'TBC',
                       '_TBC_', '**T.** **B.** **D.**', '`T. B. D .`',
                       '**TBD**_TODO_', '`<` > TBD', '`<` > TBD / `TODO`',
                       r'<name with \` suffix> / `TODO`', 'Fix the TODO in the parser', '`_todo`',
                       'TODO½ day: verify the parser', 'Review TBDé before retry'):
            with self.subTest(action=action):
                note['body'] = f'TASK-1 resume: Next-Action: {action}\n{backup_line}'
                with self.assertRaisesRegex(ValueError, 'concrete Next-Action'):
                    self.retire_error()
                self.assertEqual(self.journal.read_bytes(), before)
                self.assertEqual(self.actions, [])
        for separator in ('\u2028', '\u2029'):
            with self.subTest(separator=ascii(separator)):
                note['body'] = f'TASK-1 resume: Next-Action: {separator}`<` should render literally\n{backup_line}'
                with self.assertRaisesRegex(ValueError, 'resume note must start'):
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

    def unpublished_checkout(self):
        git, _, head, _ = self.error_checkout()
        git('config', 'user.name', 'Fixture')
        git('config', 'user.email', 'fixture@example.invalid')
        main = git('commit-tree', f'{head}^{{tree}}', '-p', head, '-m', 'main advanced')
        git('update-ref', 'refs/remotes/origin/main', main)
        self.remote = {'databaseId': 9, 'task': None, 'pullRequests': {'totalCount': 0},
                       'main': {'prefix': 'refs/heads/', 'name': 'main', 'target': {'oid': main}}}
        self.github = self.enterContext(patch.object(
            lane_retirement, 'gh', return_value={'data': {'repository': self.remote}},
        ))
        self.pad_item = {'id': 'item', 'workspace_id': 'workspace', 'status': 'open'}
        self.comments = []

        def pad_read(args, _):
            self.assertEqual(args[:4], ['pad', '--workspace', 'test', 'item'])
            self.assertEqual(args[5:], ['TASK-1', '--format', 'json'])
            return self.pad_item if args[4] == 'show' else self.comments

        def pad_write(_, ref, body):
            self.assertEqual(ref, 'TASK-1')
            self.comments.append({'id': 'owner-hold-note', 'item_id': self.pad_item['id'],
                                  'workspace_id': self.pad_item['workspace_id'], 'body': body})

        self.enterContext(patch.object(lane_retirement, 'json_run', side_effect=pad_read))
        self.pad_write = self.enterContext(patch.object(lane_retirement.threads, 'pad', side_effect=pad_write))
        return git, head, main

    def abandon_cli(self, *extra, error=None):
        out, err = StringIO(), StringIO()
        argv = ['fleet', 'retire', '--slot', self.slot, '--launch', 'launch', '--abandon-unpublished',
                '--evidence', 'Owner hold approval 123', *extra]
        with (patch('fleet.config.load', return_value=self.c), patch.object(sys, 'argv', argv),
              redirect_stdout(out), redirect_stderr(err)):
            result = cli.main()
        if error is not None:
            self.assertEqual(result, 2, out.getvalue())
            self.assertIn(error, err.getvalue())
            return None
        self.assertEqual(result, 0, err.getvalue())
        return json.loads(out.getvalue())

    def test_abandon_cli_releases_legacy_launch_and_preserves_task_and_files(self):
        git, head, main = self.unpublished_checkout()
        private = Path(self.slot) / 'untracked.txt'
        private.write_text('user work')
        refs = git('show-ref')

        result = self.abandon_cli()

        self.assertEqual((result['phase'], result['outcome']), ('FREE', 'ABANDONED-UNPUBLISHED'))
        lane = self.fold()
        receipt = lane.evidence['abandoned_unpublished']
        self.assertEqual((receipt['head'], receipt['verified_main'], receipt['pad_comment']),
                         (head, main, 'owner-hold-note'))
        self.assertIn('Owner hold approval 123', self.comments[0]['body'])
        self.assertEqual(self.pad_item['status'], 'open')
        self.assertEqual(git('show-ref'), refs)
        self.assertEqual(private.read_text(), 'user work')
        self.assertEqual(self.actions, [('--text', '/exit', '--enter')])
        self.assertFalse(self.idle.call_args.kwargs.get('error_ended', False))
        self.assertIsNone(lane.released_completion)
        self.c['builder']['max'] = 1
        self.assertEqual(launcher._lane_admission(self.c, 'TASK-1', self.slot)[self.slot].phase, 'FREE')
        self.abandon_cli(error='exact current imported launch ID')
        self.assertEqual(len(self.actions), 1)
        self.pad_write.assert_called_once()

    def test_abandon_refuses_unproven_checkout_publication_or_authority(self):
        git, head, _ = self.unpublished_checkout()
        journal = self.journal.read_bytes()
        for change, error in (
                ({'databaseId': 999}, 'repository ID'), ({'task': {'name': 'task'}}, 'task branch to be absent'),
                ({'pullRequests': {'totalCount': 1}}, 'absence of open, closed or merged PRs'),
                ({'pullRequests': {}}, 'absence of open, closed or merged PRs'),
                ({'main': None}, 'exact live GitHub main')):
            with self.subTest(change=change), patch.dict(self.remote, change):
                self.abandon_cli(error=error)
        with patch.dict(self.pad_item, id='replaced'):
            self.abandon_cli(error='Pad workspace and item recorded at launch')
        with patch.dict(self.run_bindings, main={'run': None}):
            self.abandon_cli(error='caller_not_bound_to_configured_run')
        with patch.dict(self.github.return_value, errors=[{'message': 'partial observation'}]):
            self.abandon_cli(error='repository ID')

        tracked = Path(self.slot) / 'tracked.txt'
        tracked.write_text('uncommitted work')
        blob = git('hash-object', '-w', str(tracked))
        git('update-index', '--add', '--cacheinfo', f'100644,{blob},tracked.txt')
        self.abandon_cli(error='clean tracked worktree')
        git('update-index', '--force-remove', 'tracked.txt')
        local = git('commit-tree', f'{head}^{{tree}}', '-p', head, '-m', 'unique unpublished commit')
        git('update-ref', 'HEAD', local)
        self.abandon_cli(error='HEAD reachable from live GitHub main')
        self.assertEqual(git('rev-parse', 'HEAD'), local)
        self.assertEqual(tracked.read_text(), 'uncommitted work')
        self.assertEqual(self.journal.read_bytes(), journal)
        self.assertEqual(self.actions, [])
        self.pad_write.assert_not_called()

    def test_abandon_with_recorded_base_requires_equality_even_on_main(self):
        git, head, main = self.unpublished_checkout()
        lane = self.fold()
        recorded = replace(lane, request={**lane.request, 'base_head': head})
        self.assertEqual(lane_retirement._unpublished_checkout(self.c, recorded, self.slot)['base_head'], head)
        git('update-ref', 'HEAD', main)
        with self.assertRaisesRegex(ValueError, 'equal the recorded launch base'):
            lane_retirement._unpublished_checkout(self.c, recorded, self.slot)
        self.assertEqual(git('rev-parse', 'HEAD'), main)

    def test_abandon_recovers_lost_pad_and_exit_replies_without_replaying(self):
        self.unpublished_checkout()
        name, attempt = lane_threads._read_attempt(self.c, self.fold())
        attempt['steering'] = {'hold': {'status': 'sent', 'message_id': 'msg_hold'}}
        state.write(self.c, name, attempt)
        write = self.pad_write.side_effect

        def lost_reply(*args):
            write(*args)
            raise CommandError('lost Pad response')

        with patch.object(self.pad_write, 'side_effect', lost_reply):
            self.abandon_cli(error='Pad write unconfirmed')
        self.assertEqual(self.fold().phase, 'STARTED')
        self.assertEqual(self.actions, [])
        self.idle.side_effect = ValueError('idle composer not proven')
        self.abandon_cli(error='idle composer not proven')
        self.assertEqual(self.fold().phase, 'STARTED')
        self.assertEqual(self.actions, [])
        _, attempt = lane_threads._read_attempt(self.c, self.fold())
        lane_threads._check(attempt, lambda: state.write(self.c, name, attempt), 'hold')
        self.idle.side_effect = None
        self.sent = CommandError('lost exit reply')
        self.abandon_cli(error='exit delivery unknown')
        self.abandon_cli(error='RETIRING')
        self.assertEqual(self.reconcile(6)['outcome'], 'ABANDONED-UNPUBLISHED')
        self.assertEqual(self.reconcile(7)['outcome'], 'ABANDONED-UNPUBLISHED')
        lane = self.fold()
        self.assertEqual(lane.phase, 'FREE')
        self.assertEqual(lane.evidence['abandoned_unpublished']['outstanding_steering'], [])
        self.assertEqual(self.actions, [('--text', '/exit', '--enter')])
        self.pad_write.assert_called_once()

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

    def test_auto_merge_retirement_checks_current_repo_and_owner_after_verified_rename(self):
        self.c['repo'] = 'renamed/project'
        self.c['publication'] = {'mode': 'auto_merge'}
        root = 'https://api.github.com/repos/renamed/project'
        repo = {'id': 9, 'full_name': self.c['repo'], 'url': root}
        head = 'a' * 40
        finished_at = datetime.fromtimestamp(self.fold().accepted_at + 120, timezone.utc).isoformat()
        source = {'ref': 'task', 'repo': repo, 'sha': head}
        merged = {'number': 42, 'merged_at': finished_at, 'base': {'repo': repo}, 'head': source}
        open_pr = {'number': 43, 'state': 'open', 'base': {'repo': repo}, 'head': source}
        proof_reads = {
            'https://api.github.com/repos/test/project': repo, root: repo,
            f'{root}/pulls/42': merged,
            f'{root}/git/commits/{head}': {'sha': head, 'committer': {'date': finished_at}},
        }
        initial = self.journal.read_bytes()
        with (patch.object(lane_retirement, 'select_merge', lane_completion.select_merge),
              patch.object(lane_completion, '_require_clock'),
              patch.object(lane_completion, 'gh', side_effect=lambda c, api, url: proof_reads[url])):
            for blocked, reason in ((self.publication(armed={}), 'native auto-merge armed'),
                                    (self.publication(queued={}), 'native merge queue')):
                with (self.subTest(reason=reason),
                      patch.object(lane_retirement, 'gh', side_effect=[repo, [[open_pr]], blocked]),
                      self.assertRaisesRegex(ValueError, reason)):
                    self.retire()
                self.assertEqual((self.journal.read_bytes(), self.actions), (initial, []))
            self.idle.assert_not_called()
            with patch.object(lane_retirement, 'gh',
                              side_effect=[repo, [[open_pr]], self.publication()]) as github:
                self.assertEqual(self.retire()['phase'], 'FREE')
            github.assert_any_call(self.c, 'api', '--paginate', '--slurp',
                                   f'{root}/pulls?state=open&head=renamed%3Atask&per_page=100')
            self.assertEqual(github.call_args.args[-5:],
                             ('owner=renamed', '-f', 'name=project', '-F', 'pr=43'))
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
        self.c['builder']['max'] = 1
        with self.assertRaisesRegex(ValueError, 'ordinary PR retirement'):
            launcher._lane_admission(self.c, 'TASK-1', self.slot, continue_merged=True)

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

        def prove_idle(*args, **kwargs):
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
        with self.assertRaisesRegex(ValueError, 'ordinary PR retirement'):
            launcher._lane_admission(self.c, 'TASK-1', self.slot, continue_merged=True)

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

    def cutoff_fixture(self, *, write_error=True):
        self.journal_log = self.session_dir / 'session_uuid.jsonl'
        self.logs = Path(self.slot) / '.omp' / 'logs'
        self.logs.mkdir(parents=True)
        self.now = self.merge['merged_at'] + 10
        self.error_at = self.now - 20
        self.stamp = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat()
        self.header = {'type': 'session', 'id': 'uuid', 'cwd': self.slot, 'timestamp': self.stamp(self.now - 30)}
        self.write_session(self.now - 21)
        self.error = {'message': 'Session persistence error.', 'level': 'error', 'pid': 24,
                      'sessionId': 'uuid', 'sessionFile': str(self.journal_log),
                      'error': 'Another writer holds session:uuid; cannot enroll an offline session',
                      'timestamp': datetime.fromtimestamp(self.error_at, timezone(timedelta(hours=1))).isoformat()}
        if write_error:
            self.write_error(self.error)
        self.roster = {'terminals': [], 'truncated': False, 'totalCount': 0,
                       'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}
        self.close_error = None
        self.terminal['agentIdentity'] = 'omp'
        self.idle.side_effect = restart._idle
        self.enterContext(patch.object(lane_retirement, 'orca', side_effect=self.cutoff_native))
        self.enterContext(patch.object(restart, 'orca', side_effect=self.cutoff_native))
        self.enterContext(patch.object(commands, 'json_run', return_value={'held': ['uuid'], 'unknown': []}))
        self.enterContext(patch.object(restart, '_foreground', return_value=self.process))
        self.enterContext(patch.object(restart, 'Path', wraps=Path))
        restart.Path.home.return_value = Path(self.slot)
        self.enterContext(patch.object(restart.time, 'clock_gettime', return_value=40))
        self.enterContext(patch.object(restart.time, 'time', side_effect=lambda: self.now))

    def write_error(self, row, day='2026-12-21'):
        (self.logs / f'omp.{day}.24.log').write_text(json.dumps(row) + '\n')

    def write_session(self, stamp, *, reason='toolUse'):
        event = {'type': 'message', 'timestamp': self.stamp(stamp),
                 'message': {'role': 'assistant', 'stopReason': reason}}
        self.journal_log.write_text(''.join(json.dumps(row) + '\n' for row in (self.header, event)))

    def cutoff_native(self, c, *args, **kwargs):
        match args[:2]:
            case ('terminal', 'close'):
                self.assertEqual(args, ('terminal', 'close', '--terminal', 'pane'))
                self.actions.append(('close',))
                self.assertEqual(self.fold().phase, 'RETIRING')
                self.intent = self.fold().intent
                self.assertEqual(self.intent['mode'], 'close')
                self.inventory = {**self.inventory, 'panes': []}
                if self.close_error:
                    raise self.close_error
                return {'close': {'handle': 'pane', 'tabId': 'tab', 'ptyKilled': True}}
            case ('terminal', 'list'):
                return self.roster
            case ('terminal', 'read'):
                return {'terminal': {'tail': []}}
            case ('worktree', 'ps'):
                agent = {'paneKey': 'tab:leaf', 'agentType': 'omp', 'state': 'done',
                         'programStatus': {'state': 'done'}}
                return {'worktrees': [{'worktreeId': 'worktree', 'agents': [agent]}]}
            case _:
                return self.native(c, *args)

    def test_lease_cutoff_closes_finished_merge(self):
        self.cutoff_fixture()
        lane = self.fold()
        self.write_error({**self.error, 'timestamp': self.stamp(self.now - 5)}, day='2026-12-22')
        with patch.object(restart.health, 'omp_ui', return_value='idle'):
            self.assertEqual(self.retire()['phase'], 'FREE')
        self.assertEqual(self.actions, [('close',)])
        self.assertEqual(self.intent['lease_cutoff'], {
            'error_at': self.error_at, 'last_event_at': self.now - 21,
            'digest': sha256(self.journal_log.read_bytes()).hexdigest(),
        })
        self.assertEqual(self.fold().released_completion['pr'], 42)
        self.assertEqual(self.fold().released_merge_attempt, (
            lane.launch_id, lane.seq, lane.session_id, lane.terminal, lane.incarnation,
        ))

    def test_lease_cutoff_closes_recorded_investigation(self):
        self.cutoff_fixture()
        self.record_investigation('No-PR: no defect found')
        item = {'workspace_id': 'workspace', 'id': 'item', 'fields': {'status': 'done'}}
        with (patch.object(lane_completion, '_require_clock'),
              patch.object(lane_completion, 'json_run', return_value=item),
              patch.object(restart.health, 'omp_ui', return_value='idle')):
            self.assertEqual(self.retire(pr=None)['phase'], 'FREE')
        self.assertEqual(self.actions, [('close',)])
        self.assertEqual(self.fold().released_completion['kind'], 'investigation')
        self.assertIsNone(self.fold().released_merge_attempt)

    def test_lease_cutoff_closes_recorded_park(self):
        self.cutoff_fixture()
        with patch.object(lanelog, 'datetime', wraps=datetime) as journal_clock:
            journal_clock.now.return_value = datetime.fromtimestamp(self.now - 10, timezone.utc)
            self.record_park()
        with patch.object(restart.health, 'omp_ui', return_value='idle'):
            self.assertEqual(self.retire(pr=None)['phase'], 'FREE')
        self.assertEqual(self.actions, [('close',)])
        self.assertEqual(self.fold().released_completion['kind'], 'park')

    def test_lease_cutoff_refuses_unproven_error_chronology(self):
        self.cutoff_fixture(write_error=False)
        with patch.object(restart.health, 'omp_ui', return_value='idle'):
            for updates in (None, {'sessionId': 'other'}, {'sessionFile': '/other.jsonl'}, {'pid': 25},
                            {'timestamp': self.stamp(self.now - 41)}):
                with self.subTest(updates=updates):
                    if updates:
                        self.write_error({**self.error, **updates})
                    with self.assertRaisesRegex(ValueError, 'unfinished$'):
                        self.retire()
            self.write_error(self.error)
            self.write_error({**self.error, 'timestamp': self.stamp(self.now - 15)}, day='2026-12-22')
            self.write_session(self.now - 19)
            with self.assertRaisesRegex(ValueError, 'log cutoff or later completion is unproven'):
                self.retire()
            self.write_session(self.now - 21)
            self.write_error({**self.error, 'timestamp': self.stamp(self.now - 9)})
            self.write_error({**self.error, 'timestamp': self.stamp(self.now - 8)}, day='2026-12-22')
            with self.assertRaisesRegex(ValueError, 'log cutoff or later completion is unproven'):
                self.retire()
        self.assertEqual((self.fold().phase, self.actions), ('STARTED', []))

    def test_resumed_log_with_final_stop_uses_normal_exit(self):
        self.cutoff_fixture()
        self.write_session(self.now - 15, reason='stop')
        with patch.object(restart.health, 'omp_ui', return_value='idle'):
            self.assertEqual(self.retire()['phase'], 'FREE')
        self.assertEqual(self.actions, [('--text', '/exit', '--enter')])

    def test_changed_frozen_session_or_pane_refuses_before_close(self):
        self.cutoff_fixture()

        def recheck(*args, **kwargs):
            proof = restart._idle(*args, **kwargs)
            if 'previous' not in kwargs:
                self.terminal['incarnationId'] = 'changed'
            return proof

        self.idle.side_effect = recheck
        with patch.object(restart.health, 'omp_ui', return_value='idle'):
            with self.assertRaisesRegex(ValueError, 'pane disconnected, changed or unknown'):
                self.retire()
            self.terminal['incarnationId'] = 'inc'

            def append_on_recheck(*args, **kwargs):
                proof = restart._idle(*args, **kwargs)
                if 'previous' in kwargs:
                    with self.journal_log.open('a') as log:
                        log.write(json.dumps({'type': 'title_change', 'timestamp': self.stamp(self.now)}) + '\n')
                return proof

            self.idle.side_effect = append_on_recheck
            with self.assertRaisesRegex(ValueError, 'evidence changed'):
                self.retire()
        self.assertEqual((self.fold().phase, self.actions), ('STARTED', []))

    def test_unknown_close_reconciles_only_after_complete_roster_and_process_exit(self):
        self.cutoff_fixture()
        lane = self.fold()
        self.close_error = CommandError('lost close reply')
        self.pty_exited = False
        with patch.object(restart.health, 'omp_ui', return_value='idle'):
            with self.assertRaisesRegex(ValueError, 'close outcome unknown'):
                self.retire()
        self.assertEqual((self.fold().phase, self.actions), ('RETIRING', [('close',)]))
        with self.assertRaisesRegex(ValueError, 'process exit unconfirmed'):
            self.reconcile(6)
        self.pty_exited = True
        self.roster['truncated'] = True
        with self.assertRaisesRegex(ValueError, 'closure.*unconfirmed'):
            self.reconcile(6)
        self.roster['truncated'] = False
        self.roster['terminals'] = [{
            'executionHostId': 'local', 'handle': 'pane', 'incarnationId': 'inc',
            'worktreeId': 'worktree', 'worktreePath': self.slot,
        }]
        self.roster['totalCount'] = 1
        with self.assertRaisesRegex(ValueError, 'closure.*unconfirmed'):
            self.reconcile(6)
        self.roster.update(terminals=[], totalCount=0)
        self.assertEqual(self.reconcile(6)['phase'], 'SETTLED')
        self.assertEqual(self.fold().evidence['disposition'], 'EXITED')
        self.assertEqual(self.fold().evidence['proof']['source'], lane_retirement._CLOSE_SOURCE)
        self.assertEqual(self.reconcile(7)['phase'], 'FREE')
        self.assertEqual(self.actions, [('close',)])
        self.assertEqual(self.fold().released_merge_attempt, (
            lane.launch_id, lane.seq, lane.session_id, lane.terminal, lane.incarnation,
        ))

    def test_accepted_close_does_not_settle_while_process_lives(self):
        self.cutoff_fixture()
        self.pty_exited = False
        with patch.object(restart.health, 'omp_ui', return_value='idle'):
            with self.assertRaisesRegex(ValueError, 'process exit unconfirmed'):
                self.retire()
        self.assertEqual((self.fold().phase, self.actions), ('RETIRING', [('close',)]))

    def add_other_lane(self):
        other = str(Path(self.slot) / 'other')
        Path(other).mkdir()
        with lanelog.locked(self.c, other) as log:
            log.append('import_free', {'observed_slot': state.slot_key(other), 'observed_seq': 0,
                       'evidence': {'disposition': 'NO-LEGACY-OCCUPANCY',
                                    'proof': {'source': 'fixture'}}}, expected_seq=0)
        self.c['builder'].update(slots=[other, self.slot], max=2)
        return other

    def assert_successor_rejects_other_slots(self):
        other = self.add_other_lane()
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

    def record_park(self, note='note', **checkout):
        lane = self.fold()
        name, attempt = lane_threads._read_attempt(self.c, lane)
        state.write(self.c, name, {'scope': attempt['scope'], 'recorded': True, 'park': {
            'recorded': True, 'resume_note': note, 'message_id': 'park-message', **checkout,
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

    def test_cross_repo_park_does_not_authorize_an_old_fleet_head(self):
        self.record_park(branch='task', head='a' * 40, repo_checkout={'head': 'b' * 40})
        self.assertEqual(self.retire(pr=None)['phase'], 'FREE')
        self.assertNotIn('parked_head', self.fold().released_completion)

    def test_cross_repo_park_cannot_resume_after_another_launch_in_its_slot(self):
        self.record_park(branch='task', head='a' * 40, repo_checkout={'head': 'b' * 40})
        self.retire(pr=None)
        self.c['builder']['max'] = 1
        self.record_successor(self.slot, 'TASK-2', 'task-2')
        with self.assertRaisesRegex(ValueError, 'lane was reused after PARK.*cross-repo PARK'):
            launcher._lane_admission(self.c, 'TASK-1', self.slot, resume_parked=True)

    def test_park_retirement_fences_old_ref_until_replacement_is_accepted(self):
        self.record_park()
        with self.assertRaisesRegex(ValueError, 'does not accept --pr'):
            self.retire()
        self.assertEqual(self.actions, [])
        self.assertEqual(self.retire(pr=None)['phase'], 'FREE')
        self.assertEqual(self.actions, [('--text', '/exit', '--enter')])
        self.assertEqual(self.fold().released_completion, {
            'kind': 'park', 'finished_ref': 'TASK-1', 'launch_id': 'launch', 'resume_note': 'note',
            'branch': 'task', 'pad_workspace_id': 'workspace', 'pad_item_id': 'item',
        })
        self.assert_successor_rejects_other_slots()
        with self.assertRaisesRegex(ValueError, 'ordinary PR retirement'):
            launcher._lane_admission(self.c, 'TASK-1', self.slot, continue_merged=True)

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

    def record_successor(self, slot, ref, branch):
        """Append historical native events for a successor with no publication."""
        with lanelog.locked(self.c, slot, existing=True) as log:
            lane = log.snapshot()

            def record(kind, **payload):
                nonlocal lane
                lane = log.append(kind, payload, expected_seq=lane.seq)

            session = f'session-{lane.seq}'
            launch_id = f'launch-{lane.seq}'
            record('reserve', ref=ref, session_id=session, launch_id=launch_id,
                   request={'journal_dir': self.slot, 'branch': branch, 'worktree': slot,
                            'argv': ['/bin/omp', '--session-id', session], 'authority': {'executable': '/bin/omp'}})
            record('dispatch_intent', launch_id=launch_id,
                   intent={'mode': 'create', 'slot': lane.slot, 'session_id': session, 'worktree': slot})
            record('dispatch_accepted', **lanelog._native_launch_acceptance(lane, {'terminal': {
                'handle': 'successor-pane', 'incarnationId': 'successor-inc', 'worktreeId': slot,
            }}))
            exact = {'session_id': session, 'terminal': lane.terminal, 'incarnation': lane.incarnation}
            record('settled_outcome', **lanelog._launch_observation(lane),
                   evidence={**exact, 'disposition': 'EXITED', 'proof': {'source': 'fixture'}})
            record('release', launch_id=launch_id,
                   shell={**exact, 'observed_slot': lane.slot, 'observed_seq': lane.seq,
                          'state': 'WITNESSED-CLOSED', 'proof': {'source': 'fixture'}})

    def test_other_lane_acceptance_fences_park_even_after_other_lane_is_reused(self):
        self.record_park(branch='task', head='a' * 40)
        self.retire(pr=None)
        self.assert_successor_rejects_other_slots()
        other = self.c['builder']['slots'][0]
        self.record_successor(self.slot, 'TASK-2', 'task-2')
        self.record_successor(other, 'TASK-1', 'task-1')
        self.record_successor(other, 'TASK-3', 'task-3')
        self.assertEqual(lanelog.read_snapshot(self.c, other).phase, 'FREE')
        with self.assertRaisesRegex(ValueError, 'another lane accepted TASK-1'):
            launcher._lane_admission(self.c, 'TASK-1', self.slot, resume_parked=True)
        self.c['builder']['slots'] = [self.slot]
        with self.assertRaisesRegex(ValueError, 'another lane accepted TASK-1'):
            launcher._lane_admission(self.c, 'TASK-1', self.slot, resume_parked=True)

    def test_park_resume_refuses_acceptance_elsewhere_before_delayed_retirement(self):
        other = self.add_other_lane()
        self.record_park(branch='task', head='a' * 40)
        self.record_successor(other, 'TASK-1', 'task-1')
        self.retire(pr=None)
        with self.assertRaisesRegex(ValueError, 'another lane accepted TASK-1'):
            launcher._lane_admission(self.c, 'TASK-1', self.slot, resume_parked=True)

    def test_park_resume_allows_acceptance_elsewhere_before_the_parked_launch(self):
        other = self.add_other_lane()
        self.record_successor(other, 'TASK-1', 'task-1')
        bindings = self.fold().request
        self.journal.unlink()
        self.start(bindings)
        self.record_park(branch='task', head='a' * 40)
        self.retire(pr=None)
        folds = launcher._lane_admission(self.c, 'TASK-1', self.slot, resume_parked=True)
        self.assertEqual(folds[self.slot].phase, 'FREE')

    def test_unreadable_removed_lane_journal_withholds_park_resume(self):
        self.record_park(branch='task', head='a' * 40)
        self.retire(pr=None)
        self.assert_successor_rejects_other_slots()
        other = self.c['builder']['slots'][0]
        self.record_successor(other, 'TASK-2', 'task-2')
        self.c['builder']['slots'] = [self.slot]
        journal = Path(self.c['_state']) / (state.slot_key(other) + '.jsonl')
        journal.write_bytes(b'not a lane record\n')
        with self.assertRaisesRegex(ValueError, journal.name):
            launcher._lane_admission(self.c, 'TASK-1', self.slot, resume_parked=True)

    def test_cli_resumes_parked_branch_after_two_successors(self):
        self.enterContext(patch.object(launcher, 'require_descriptor_exec'))

        def git(*args):
            return run(['git', *args], self.slot).strip()

        git('init', '-q', '-b', 'task-1')
        rules = Path(self.slot) / 'rules.md'
        rules.write_text('Project rules\n')
        git('add', rules.name)
        commit = ('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm')
        git(*commit, 'Launch base')
        base = git('rev-parse', 'HEAD')
        candidate = Path(self.slot) / 'candidate'
        candidate.write_text('Parked work\n')
        rules.write_text('Parked rules\n')
        git('add', candidate.name, rules.name)
        git(*commit, 'Parked work')
        parked_head = git('rev-parse', 'HEAD')
        bindings = {**self.fold().request, 'branch': 'task-1', 'base_head': base}
        self.journal.unlink()
        self.start(bindings)
        self.record_park(branch='task-1', head=parked_head)
        self.c['builder'].update(max=2, rules_file=rules.name, footer='', model='test/model',
                                 resolved_model='test/model', thinking='medium')
        self.c.update(hooks={}, orca='/orca',
                      _model_selection={'plan_ref': None, 'model_description': 'test/model medium'})
        self.c['quota']['reserve_percent'] = 10

        def invoke(*args, error=None):
            stdout, stderr = StringIO(), StringIO()
            with (patch('fleet.config.load', return_value=self.c),
                  patch.object(sys, 'argv', ['fleet', 'launch', *args]),
                  redirect_stdout(stdout), redirect_stderr(stderr)):
                code = cli.main()
            self.assertEqual(code, 2 if error else 0, stderr.getvalue())
            if error:
                self.assertIn(error, stderr.getvalue())
                return
            return json.loads(stdout.getvalue())

        resume = ('TASK-1', '--slot', self.slot, '--resume-parked')
        invoke(*resume, error='PARKED')
        self.retire(pr=None)
        self.assert_successor_rejects_other_slots()
        self.inventory['worktrees'].append({'path': self.c['builder']['slots'][0], 'id': 'other-tree'})
        seed = self.journal.read_bytes()
        invoke('TASK-1', '--resume-parked', error='explicit --slot')
        invoke('TASK-2', *resume[1:], error='completed PARK retirement')
        invoke('TASK-1', '--slot', self.c['builder']['slots'][0], '--resume-parked',
               error='completed PARK retirement')
        with patch.dict(self.c, {'lane_log': 'legacy'}):
            invoke(*resume, error='requires log mode')
        with patch.dict('os.environ', {'ORCA_TERMINAL_HANDLE': 'builder'}):
            invoke(*resume, error='configured Main terminal identity')
        for hook in ('before_launch', 'after_launch'):
            with self.subTest(hook=hook), patch.dict(self.c['hooks'], {hook: ['git', 'switch', '-c', 'hook-ran']}):
                invoke(*resume, error=f'does not allow configured launch hooks: {hook}')
        self.assertEqual(git('branch', '--list', 'hook-ran'), '')

        fresh = {'inventory': self.inventory, 'github': {'repo_id': 9},
                 'quota': {'provider': 'test', 'fetched_at': time.time()}}
        new_pane = {'handle': 'new-pane', 'incarnationId': 'new-inc', 'worktreeId': 'worktree'}
        item = {'workspace_id': 'workspace', 'id': 'item'}
        with (patch.object(launcher, 'resolve_model', return_value=self.c),
              patch.object(launcher.snapshot, 'collect', return_value=fresh),
              patch.object(launcher, '_log_project_admission', return_value=9),
              patch.object(launcher, '_log_snapshot_admission', return_value={'may_start': True}),
              patch.object(launcher, '_require_log_main'),
              patch.object(launcher.dispatcher, 'check_launch', return_value=item) as pad_item,
              patch.object(launcher, 'require_session_id_support', return_value=('/bin/omp', [1, 2, 3, 4])),
              patch.object(launcher, 'pin_executable', return_value=nullcontext(4)),
              patch.object(launcher, 'check_saved_resets'),
              patch.object(launcher, 'orca', return_value={'terminal': new_pane}) as native,
              patch.object(launcher, '_observe_startup', side_effect=lambda accepted, *_: (
                  'started', {**lanelog._launch_observation(accepted), 'proof': {'source': 'journal'}},
              ))):
            pad_item.side_effect = [item | {'workspace_id': 'different-workspace'}]
            invoke(*resume, error='current Pad workspace and item must match')
            pad_item.side_effect = [item, item | {'id': 'replacement-item'}]
            invoke(*resume, error='current Pad workspace and item must match')
            self.assertEqual(self.journal.read_bytes(), seed)
            native.assert_not_called()
            pad_item.side_effect = None

            for ref in ('TASK-2', 'TASK-3'):
                git('switch', '-qc', ref.lower(), base)
                (Path(self.slot) / '.gitignore').write_text('visible-after-switch\n')
                git('add', '.gitignore')
                git(*commit, ref)
                self.record_successor(self.slot, ref, ref.lower())
            outgoing = git('rev-parse', 'HEAD')
            git('switch', '-q', 'task-1')
            with (patch.object(launcher, '_check_launch_origin'),
                  patch.object(launcher, '_ordinary_origin_heads', return_value=(base, None)),
                  patch.object(launcher, 'gh', return_value=[])):
                invoke('TASK-1', '--slot', self.slot, error='--resume-parked in the original slot')
            git('switch', '-q', 'task-3')
            seed = self.journal.read_bytes()

            def refuses_without_switch(error):
                invoke(*resume, error=error)
                self.assertEqual((git('branch', '--show-current'), git('rev-parse', 'HEAD')), ('task-3', outgoing))
                self.assertEqual(self.journal.read_bytes(), seed)
                native.assert_not_called()

            git('branch', '-m', 'task-1', 'preserved')
            refuses_without_switch('does not exist locally')
            git('branch', '-m', 'preserved', 'task-1')
            git('branch', '-f', 'task-1', base)
            refuses_without_switch('does not match recorded head')
            git('branch', '-f', 'task-1', parked_head)
            with tempfile.TemporaryDirectory() as sibling:
                linked = str(Path(sibling) / 'checkout')
                git('worktree', 'add', '-q', linked, 'task-1')
                refuses_without_switch('checked out in another worktree')
                git('worktree', 'remove', linked)
            rules.write_text('Dirty rules\n')
            refuses_without_switch('uncommitted tracked work')
            rules.write_text('Project rules\n')
            git('config', 'core.trustctime', 'false')
            git('config', 'core.checkStat', 'minimal')
            older = time.time() - 10
            os.utime(rules, (older, older))
            git('add', rules.name)  # Seed a non-racy, clean index stat entry.
            original = rules.stat()
            rules.write_text('Unsaved rules\n')
            os.utime(rules, ns=(original.st_atime_ns, original.st_mtime_ns))
            self.assertEqual(git('status', '--porcelain', '--untracked-files=no'), '')
            refuses_without_switch('uncommitted tracked work')
            self.assertEqual(rules.read_text(), 'Unsaved rules\n')
            rules.write_text('Project rules\n')
            candidate.write_text('User data\n')
            refuses_without_switch('would overwrite ignored or untracked paths')
            (Path(self.slot) / '.git/info/exclude').write_text('candidate\n')
            refuses_without_switch('would overwrite ignored or untracked paths')
            self.assertEqual(candidate.read_text(), 'User data\n')
            candidate.unlink()
            git('bisect', 'start')
            refuses_without_switch('Git operation in progress')
            git('bisect', 'reset')
            hook = Path(self.slot) / '.git/hooks/post-checkout'
            hook.write_text("#!/bin/sh\nprintf '%s\\n' 'Hook edit' > rules.md\n")
            hook.chmod(0o700)
            invoke(*resume, error='uncommitted tracked work')
            self.assertEqual(rules.read_text(), 'Hook edit\n')
            self.assertEqual(self.journal.read_bytes(), seed)
            native.assert_not_called()
            hook.unlink()
            rules.write_text('Parked rules\n')
            git('switch', '-q', 'task-3')
            kept = Path(self.slot) / 'keep'
            kept.write_text('Keep me\n')
            newly_visible = Path(self.slot) / 'visible-after-switch'
            newly_visible.write_text('Private data\n')
            self.assertNotIn(newly_visible.name, git('ls-files', '--others', '--exclude-standard').splitlines())
            git('replace', parked_head, base)
            receipt = invoke(*resume)
            invoke(*resume, error='STARTED')
            self.assertEqual(kept.read_text(), 'Keep me\n')
            self.assertEqual(newly_visible.read_text(), 'Private data\n')
            self.assertEqual(candidate.read_text(), 'Parked work\n')
            self.assertEqual(rules.read_text(), 'Parked rules\n')
            prompt = Path(self.slot) / f'prompt-{receipt["id"]}.txt'
            notice = next(line for line in prompt.read_text().splitlines()
                          if line.startswith('Pre-existing untracked files'))
            self.assertIn('"keep"', notice)
            self.assertIn('"visible-after-switch"', notice)

        self.assertEqual((receipt['phase'], receipt['branch']), ('STARTED', 'task-1'))
        self.assertNotEqual(receipt['session_id'], 'uuid')
        self.assertEqual((git('branch', '--show-current'), git('rev-parse', 'HEAD')), ('task-1', parked_head))
        resumed = self.fold()
        self.assertEqual(resumed.request['base_head'], base)
        self.assertIsNone(resumed.released_completion)
        self.assertEqual(resumed.request['resumed_park'], {'launch_id': 'launch', 'head': parked_head})

        # Ordinary retirement reads the new attempt and journal, not the old PARK receipt.
        old_attempt, = Path(self.slot).glob('slot-*-thread-*.json')
        old_attempt.unlink()
        name, attempt = lane_threads._read_attempt(self.c, resumed)
        merged_at = resumed.accepted_at + 120
        state.write(self.c, name, attempt | {'result': {
            'recorded': True, 'message_id': 'resumed-result', 'body': 'Merged the candidate.',
            'settled_at': merged_at,
        }})
        self.inventory['panes'] = [{'path': self.slot, 'terminal': 'new-pane', 'incarnation_id': 'new-inc'}]
        self.terminal.update(new_pane)
        self.sent['send'].update(handle='new-pane', prompt={'processIncarnation': 'new-inc'})
        self.witness['wait']['handle'] = 'new-pane'
        repo = {'id': 9, 'full_name': self.c['repo']}
        pull = {'number': 42, 'merged_at': datetime.fromtimestamp(merged_at, timezone.utc).isoformat(),
                'head': {'ref': 'task-1', 'repo': repo, 'sha': parked_head}, 'base': {'repo': repo}}
        commit_proof = {'sha': parked_head, 'committer': {'date': git('show', '-s', '--format=%cI', parked_head)}}
        self.merge_check.side_effect = lane_completion.select_merge
        with (patch.object(lane_completion, 'run', return_value='yes'),
              patch.object(lane_completion, 'gh', side_effect=[pull, commit_proof])):
            self.assertEqual(lane_retirement.retire(self.c, self.slot, resumed.launch_id, pr=42)['phase'], 'FREE')
        self.assertEqual(self.fold().released_completion['head_sha'], parked_head)
        invoke(*resume, error='completed PARK retirement')

    def test_cli_continues_exact_retired_merge_with_same_ref_ready_on_a_new_branch(self):
        def git(*args):
            return run(['git', *args], self.slot).strip()

        git('init', '-q', '-b', 'main')
        git('config', 'user.name', 'Fixture')
        git('config', 'user.email', 'fixture@example.invalid')
        rules = Path(self.slot) / 'rules.md'
        rules.write_text('Project rules\n')
        git('add', rules.name)
        git('commit', '-qm', 'main')
        git('clone', '-q', '--bare', '.', 'origin.git')
        git('remote', 'add', 'origin', 'origin.git')
        git('fetch', '-q', 'origin')
        git('config', 'remote.origin.fetch', '+refs/heads/task-1-first:refs/remotes/origin/task-1-first')
        git('switch', '-qc', 'task-1-first')
        git('commit', '-qm', 'first piece', '--allow-empty')
        published = git('rev-parse', 'HEAD')
        git('push', '-q', 'origin', 'task-1-first')
        git('switch', '-q', 'main')
        git('commit', '-qm', 'squash first piece', '--allow-empty')
        main = git('rev-parse', 'HEAD')
        git('push', '-q', 'origin', 'main')
        git('switch', '-q', 'task-1-first')
        launch_request = self.fold().request | {'branch': 'task-1-first'}
        self.journal.unlink()
        self.start(launch_request)
        second_merge_at = self.merge['merged_at'] + 60
        self.merge.update(head_sha=published, merged_at=second_merge_at, committed_at=second_merge_at)
        self.c['builder'].update(max=2, rules_file=rules.name, footer='', model='test/model',
                                 resolved_model='test/model', thinking='medium')
        self.c.update(hooks={}, orca='/orca',
                      _model_selection={'plan_ref': None, 'model_description': 'test/model medium'})
        self.c['quota']['reserve_percent'] = 10

        def invoke(*args, error=None, command='launch'):
            stdout, stderr = StringIO(), StringIO()
            with (patch('fleet.config.load', return_value=self.c),
                  patch.object(sys, 'argv', ['fleet', command, *args]),
                  redirect_stdout(stdout), redirect_stderr(stderr)):
                code = cli.main()
            self.assertEqual(code, 2 if error else 0, stderr.getvalue())
            if error:
                self.assertIn(error, stderr.getvalue())
                return
            return json.loads(stdout.getvalue())

        lane = self.fold()
        name, attempt = lane_threads._read_attempt(self.c, lane)
        attempt.update(thread_id='fixture-thread', recorded=True)
        note = {'id': 'handoff', 'workspace_id': 'workspace', 'item_id': 'item',
                'body': 'TASK-1 handoff: Next-Action: <component> Update the checkout guard for <marker>',
                'created_at': datetime.fromtimestamp(self.merge['merged_at'] + 60, timezone.utc).isoformat()}
        fresh = {'inventory': self.inventory, 'github': {'repo_id': 9},
                 'quota': {'provider': 'test', 'fetched_at': time.time()}}
        item = {'workspace_id': 'workspace', 'id': 'item'}
        new_pane = {'handle': 'new-pane', 'incarnationId': 'new-inc', 'worktreeId': 'worktree'}
        args = ('TASK-1', '--slot', self.slot, '--continue-merged')
        pull = {'number': 42, 'head': {'sha': published, 'repo': {'id': 9}},
                'base': {'ref': 'main', 'repo': {'id': 9}}, 'merge_commit_sha': main,
                'merged_at': datetime.fromtimestamp(self.merge['merged_at'], timezone.utc).isoformat()}

        def send_ready(*_, before_submit):
            before_submit()
            return {'message': {'id': 'ready'}}

        with ExitStack() as mocks:
            for context in (
                patch.object(launcher, 'require_descriptor_exec'),
                patch.object(launcher, 'resolve_model', return_value=self.c),
                patch.object(launcher.snapshot, 'collect', return_value=fresh),
                patch.object(launcher, '_log_project_admission', return_value=9),
                patch.object(launcher, '_require_log_main'),
                patch.object(launcher, '_check_launch_origin'),  # Local bare origin, real Git checkout.
                patch.object(lane_completion, 'gh', return_value=pull),
                patch.object(launcher, 'gh', return_value={'data': {'repository': {
                    'databaseId': 9, 'ref': {'prefix': 'refs/heads/', 'name': 'main', 'target': {'oid': main}},
                }}}),
                patch.object(launcher, 'require_session_id_support', return_value=('/bin/omp', [1, 2, 3, 4])),
                patch.object(launcher, 'pin_executable', return_value=nullcontext(4)),
                patch.object(launcher, 'check_saved_resets'),
                patch.object(launcher, '_observe_startup', side_effect=lambda accepted, *_: (
                    'started', {**lanelog._launch_observation(accepted), 'proof': {'source': 'journal'}},
                )),
            ):
                mocks.enter_context(context)
            admission = mocks.enter_context(patch.object(
                launcher, '_log_snapshot_admission', return_value={'may_start': True}))
            pad_item = mocks.enter_context(patch.object(launcher.dispatcher, 'check_launch', return_value=item))
            native = mocks.enter_context(patch.object(launcher, 'orca', return_value={'terminal': new_pane}))
            comments = mocks.enter_context(patch.object(lane_completion, 'json_run', return_value=[note]))
            invoke(*args, error='STARTED')
            with (patch.object(lane_threads, 'resolve_model', return_value=self.c),
                  patch.object(lane_completion, 'select_merge', return_value=self.merge),
                  patch.object(lane_threads, '_live'),
                  patch.object(lane_threads, 'request', side_effect=send_ready),
                  patch.object(lane_threads.threads, 'pad')):
                ready = lane_threads._next(self.c, lane, self.slot, attempt,
                                           lambda: state.write(self.c, name, attempt), 'TASK-1', '', 42)

            first_merge = self.merge | {'pr': 41, 'head_sha': 'a' * 40,
                                        'merged_at': second_merge_at - 60, 'committed_at': second_merge_at - 60}
            seed = self.journal.read_bytes()
            retire_args = ('--slot', self.slot, '--launch', lane.launch_id, '--pr')
            with patch.object(lane_retirement, 'select_merge',
                              side_effect=lambda _, __, *, pr: {41: first_merge, 42: self.merge}[pr]):
                invoke(*retire_args, '41', command='retire', error='same-ref FRESH-READY names PR #42; use --pr 42')
                self.assertEqual(self.journal.read_bytes(), seed)
                self.assertEqual(self.actions, [])
                self.idle.assert_not_called()
                # Outside-exit replay reconstructs this STARTED view and must
                # still reproduce the proof for its already settled PR.
                self.assertEqual(lane_retirement._completion(self.c, lane, 41), first_merge | {
                    'launch_id': lane.launch_id, **{key: lane.request[key] for key in
                                                  ('repo_id', 'pad_workspace', 'pad_workspace_id', 'pad_item_id')},
                })
                self.assertEqual(invoke(*retire_args, '42', command='retire')['phase'], 'FREE')
            self.assertEqual(self.fold().released_completion['pr'], 42)
            fresh['inventory'] = self.inventory
            self.assert_successor_rejects_other_slots()
            other = self.c['builder']['slots'][0]
            self.inventory['worktrees'].append({'path': other, 'id': 'other-tree'})
            seed = self.journal.read_bytes()
            invoke('TASK-1', '--continue-merged', error='explicit --slot')
            invoke('TASK-1', '--slot', other, '--continue-merged', error='ordinary PR retirement')
            invoke('TASK-2', *args[1:], error='ordinary PR retirement')
            invoke('TASK-1', '--slot', self.slot, '--resume-parked', error='completed PARK retirement')
            with patch.dict(self.c, {'lane_log': 'legacy'}):
                invoke(*args, error='requires log mode')
            with patch.dict('os.environ', {'ORCA_TERMINAL_HANDLE': 'builder'}):
                invoke(*args, error='configured Main terminal identity')

            for bad_report in (None, ready | {'status': 'sending'}, ready | {'recorded': False},
                               ready | {'next_ref': None}, ready | {'next_ref': 'TASK-2'},
                               ready | {'completion': ready['completion'] | {'pr': 41}}):
                with self.subTest(report=bad_report):
                    state.write(self.c, name, self.attempt if bad_report is None else
                                attempt | {'next_report': bad_report})
                    invoke(*args, error='recorded same-ref FRESH-READY')
            state.write(self.c, name, attempt)
            for bad_note in (note | {'id': 'other'}, note | {'item_id': 'other'},
                             note | {'body': 'TASK-1 handoff: Next-Action: TBD'},
                             note | {'body': 'TASK-1 handoff: Next-Action: <action>\nShip the second piece'},
                             note | {'body': 'TASK-1 handoff: Next-Action: 1. <action>'},
                             note | {'created_at': datetime.fromtimestamp(
                                 self.merge['merged_at'] + 59, timezone.utc).isoformat()}):
                comments.return_value = [bad_note]
                invoke(*args, error='no structured handoff')
            comments.return_value = [note]
            pad_item.return_value = item | {'id': 'replacement-item'}
            invoke(*args, error='current Pad workspace and item must match')
            pad_item.return_value = item
            with patch.dict(pull['base'], {'ref': 'release'}):
                invoke(*args, error='exact merge into main')
            with patch.dict(pull, {'merge_commit_sha': published}):
                invoke(*args, error='merge commit is not reachable from fetched main')
            self.assertEqual(self.journal.read_bytes(), seed)
            self.assertEqual(git('branch', '--show-current'), 'task-1-first')
            native.assert_not_called()

            git('commit', '-qm', 'Unpublished work on the retired branch', '--allow-empty')
            unpublished = git('rev-parse', 'HEAD')
            invoke(*args, error='current branch has unpushed work')
            git('push', '-q', 'origin', 'HEAD:refs/heads/temporary')
            tracking = 'refs/remotes/origin/temporary'
            git('fetch', '-q', 'origin', f'refs/heads/temporary:{tracking}')
            git('push', '-q', 'origin', '--delete', 'temporary')
            self.assertEqual(git('rev-parse', tracking), unpublished)
            invoke(*args, error='current branch has unpushed work')
            self.assertEqual(git('branch', '--show-current'), 'task-1-first')
            self.assertEqual(git('rev-parse', 'HEAD'), unpublished)
            self.assertEqual(git('branch', '--list', 'task-1-piece-launch'), '')
            self.assertEqual(self.journal.read_bytes(), seed)
            native.assert_not_called()
            git('switch', '-q', '--detach', published)
            git('branch', '-f', 'task-1-first', published)
            git('switch', '-q', 'task-1-first')

            admission.return_value = {'may_start': False, 'reasons': ['quota expired']}
            invoke(*args, error='quota expired')
            self.assertEqual(git('rev-parse', 'HEAD'), main)
            self.assertEqual(self.journal.read_bytes(), seed)
            native.assert_not_called()
            admission.return_value = {'may_start': True}

            # A divergent empty commit leaves a clean index but still has a
            # second parent waiting to be committed on the pinned branch.
            git('merge', '--no-commit', '--no-ff', 'task-1-first')
            self.assertEqual(git('status', '--porcelain', '--untracked-files=no'), '')
            invoke(*args, error='Git operation in progress (MERGE_HEAD)')
            self.assertEqual(git('rev-parse', 'MERGE_HEAD'), published)
            self.assertEqual(git('branch', '--show-current'), 'task-1-piece-launch')
            self.assertEqual(git('rev-parse', 'HEAD'), main)
            git('merge', '--abort')

            editor = """sh -c 'printf "break\\n" > "$1"' --"""
            with patch.dict('os.environ', {'GIT_SEQUENCE_EDITOR': editor}):
                git('rebase', '-i', 'HEAD^')
            rebase = Path(self.slot) / git('rev-parse', '--git-path', 'rebase-merge')
            self.assertTrue(rebase.is_dir())
            self.assertEqual(git('status', '--porcelain', '--untracked-files=no'), '')
            rebase_head = git('rev-parse', 'HEAD')
            invoke(*args, error='Git operation in progress (rebase-merge)')
            self.assertTrue(rebase.is_dir())
            self.assertEqual(git('rev-parse', 'HEAD'), rebase_head)
            git('rebase', '--abort')

            for marker in ('CHERRY_PICK_HEAD', 'REVERT_HEAD', 'rebase-apply', 'BISECT_LOG', 'sequencer'):
                with self.subTest(operation=marker):
                    path = Path(self.slot) / git('rev-parse', '--git-path', marker)
                    path.touch()
                    invoke(*args, error=f'Git operation in progress ({marker})')
                    self.assertTrue(path.exists())
                    path.unlink()
            self.assertEqual(self.journal.read_bytes(), seed)
            native.assert_not_called()

            git('commit', '-qm', 'Unpublished work on the prepared branch', '--allow-empty')
            invoke(*args, error='already exists outside its pinned base')
            native.assert_not_called()
            git('switch', '-q', 'main')
            git('branch', '-f', 'task-1-piece-launch', main)
            receipt = invoke(*args)
            invoke(*args, error='STARTED')

        self.assertEqual((receipt['phase'], receipt['branch']), ('STARTED', 'task-1-piece-launch'))
        self.assertNotEqual(receipt['session_id'], 'uuid')
        self.assertEqual(git('rev-parse', 'HEAD'), main)
        self.assertEqual(self.fold().request['base_head'], main)
        self.assertEqual(git('rev-parse', 'task-1-first'), published)
        self.assertIsNone(self.fold().released_completion)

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

    def reconcile(self, seq, launch='launch'):
        with patch.dict('os.environ', {'ORCA_TERMINAL_HANDLE': 'main'}):
            return lane_reconcile.reconcile(self.c, self.slot, launch, seq)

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
              patch('fleet.lane_threads._park_remote_branch', return_value=None)):
            self.assertEqual(lane_completion.select_merge(self.c, lane, pr=11)['head_sha'], head)
            evidence, _, _ = lane_threads._park_evidence(self.c, lane, self.slot, 'note')
            self.assertEqual((evidence['branch'], evidence['head']), ('task', head))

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
