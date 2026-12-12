from contextlib import contextmanager, ExitStack
from copy import deepcopy
import errno
import fcntl
from pathlib import Path
import json
import os
import shlex
import shutil
import sys
import tempfile
import unittest
import subprocess
from unittest.mock import patch
from uuid import UUID
import yaml
from fleet import dispatcher, health, launcher, restart, snapshot, state
from fleet import service_env
from fleet.commands import CommandError, orca as native_orca


class RestartTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name).resolve()
        self.slot = str(root / 'slot')
        Path(self.slot).mkdir()
        (Path(self.slot) / 'RULES.md').write_text('rules')
        subprocess.run(['git', 'init', self.slot], check=True, capture_output=True)
        self.omp = root / '.local/bin/omp'
        self.omp.parent.mkdir(parents=True)
        home = patch.object(service_env.Path, 'home', return_value=root)
        home.start()
        self.addCleanup(home.stop)
        shutil.copyfile('/bin/echo', self.omp)
        self.omp.chmod(0o700)
        self.version = b'omp/19.4.2\n'
        self.c = {'root': self.directory.name, '_state': str(root / 'state'), 'repo': 'owner/project',
                  'orca': '/orca', 'orca_repo_id': 'repo', 'pad_workspace': 'workspace',
                  'coordinator': {'terminal': 'main', 'run': 'run'}, 'hooks': {},
                  'quota': {'reserve_percent': 10},
                  'builder': {'slots': [self.slot], 'max': 8, 'model': 'provider/model',
                              'resolved_model': 'provider/model', 'thinking': 'medium',
                              'rules_file': 'RULES.md', 'footer': '', 'idle_seconds': 2700}}
        self.s = {'errors': [], 'quota': {'may_start': True}, 'disk': {'low': False},
                  'inventory': {'errors': [], 'worktrees': [{'id': 'tree', 'path': self.slot, 'branch': 'work'}],
                                'builders': [dict(terminal='old-shell', incarnation_id='inc', path=self.slot, worktree='tree', connected=True, shell_ready=True,
                                                  binding={'state': 'none', 'run_id': None})] +
                                            [dict(terminal=f'live-{i}', path=f'/other-{i}', worktree=f'other-{i}', connected=True) for i in range(7)]}}
        self.created = 0
        self.sent = []
        self.prompt = 'user@host:~/slot$ '
        self.binding = {'run': None}
        self.calls = []
        self.incarnation = 'inc'
        self.create_incarnation = 'new-incarnation'
        self.startup_log = 'valid'
        self.startup_encoding = 'utf-8'
        self.current_branch = 'task-123'
        self.reset_settings = {
            'codexResets.autoRedeem5h': {'value': 'no'},
            'codexResets.autoRedeemWeekly': {'value': 'no'},
            'codexResets.expirySalvage': {'value': False},
            'claudeResets.autoRedeem5h': {'value': 'no'},
            'claudeResets.autoRedeemWeekly': {'value': 'no'},
            'claudeResets.autoRedeemFable': {'value': 'no'},
        }
        ancestry = patch.object(dispatcher, 'pad', side_effect=lambda c, *args: {
            'ref': args[2], 'parent_ref': 'PLAN-1'} if args[2] != 'PLAN-1' else {'ref': 'PLAN-1'})
        ancestry.start()
        self.addCleanup(ancestry.stop)
        proof = patch.object(restart, '_foreground')
        proof.start()
        self.addCleanup(proof.stop)

    def orca(self, config, *args, **kwargs):
        self.calls.append(args)
        if args[:2] == ('orchestration', 'run-current'):
            if isinstance(self.binding, Exception):
                raise self.binding
            return self.binding
        if args[:2] == ('terminal', 'show'):
            handle = args[args.index('--terminal') + 1]
            incarnation = self.create_incarnation if handle == 'new-terminal' else self.incarnation
            return {'terminal': {'handle': handle, 'connected': True, 'writable': True,
                                 'worktreeId': 'tree', 'incarnationId': incarnation}}
        if args[:2] == ('terminal', 'read'):
            return {'terminal': {'tail': ['old omp footer', self.prompt]}}
        if args[:2] == ('terminal', 'create'):
            self.write_startup_log(args[args.index('--command') + 1])
            self.created += 1
            terminal = {'handle': 'new-terminal'}
            if self.create_incarnation is not None:
                terminal['incarnationId'] = self.create_incarnation
            return {'terminal': terminal}
        if args[:2] == ('terminal', 'send'):
            handle = args[args.index('--terminal') + 1]
            self.sent.append(handle)
            self.write_startup_log(args[args.index('--text') + 1])
            self.prompt = '◑ model >'
            return {'send': {'handle': handle, 'accepted': True}}
        return {}

    def write_startup_log(self, command):
        if self.startup_log == 'absent':
            return
        args = shlex.split(command)
        session_id = args[args.index('--session-id') + 1]
        directory = Path(args[args.index('--session-dir') + 1])
        header = {'type': 'session', 'id': session_id, 'cwd': self.slot}
        if self.startup_log == 'wrong-id':
            header['id'] = 'another-session'
        events = [{'type': 'title'}, header]
        if self.startup_log != 'no-model':
            events.append({'type': 'model_change', 'model': 'provider/model'})
        (directory / f'2026-01-01_{session_id}.jsonl').write_text(
            ''.join(json.dumps(event) + '\n' for event in events), encoding=self.startup_encoding)

    def command(self, argv, cwd, **kwargs):
        if argv[:2] == ['git', 'ls-files']:
            return subprocess.run(argv, cwd=cwd, check=True, capture_output=True).stdout
        return ''

    def reset_probe(self, *args, **kwargs):
        if args[0][1:] == ['--version']:
            return subprocess.CompletedProcess(args[0], 0, self.version)
        if isinstance(self.reset_settings, bytes):
            return subprocess.CompletedProcess(args[0], 0, self.reset_settings)
        return subprocess.CompletedProcess(args[0], 0, json.dumps(self.reset_settings))

    def launch(self, snapshots=None, automatic=False, preparation=None, **selection):
        with patch.object(service_env, 'run', side_effect=self.reset_probe):
            return self.launch_with_probe(snapshots, automatic, preparation, **selection)

    def launch_with_probe(self, snapshots, automatic, preparation, **selection):
        with patch.object(launcher, '_prepare_branch', return_value='task-123-test', side_effect=preparation), patch.object(launcher.snapshot, 'collect', side_effect=snapshots or [self.s, self.s]), patch.object(launcher, 'orca', side_effect=self.orca), patch.object(health, 'orca', side_effect=self.orca), patch.object(launcher, 'run', side_effect=self.command), patch.object(dispatcher, 'status_policy', return_value=dispatcher.config.STATUS_DEFAULTS), patch.object(dispatcher, 'pad', side_effect=lambda c, *args: {'ref': args[2], 'title': 'Test', 'fields': {'status': 'active' if args[2] == 'PLAN-1' else 'open'}, 'parent_ref': 'PLAN-1'} if args[1] == 'show' else []), patch.object(dispatcher, 'run', return_value=self.current_branch):
            return launcher.launch(self.c, 'TASK-123', None if automatic else self.slot, **selection)

    def test_unusable_builder_executable_refuses_before_preparation_or_input(self):
        self.c['hooks']['before_launch'] = ['before-launch']
        for case, reason in (('old', 'requires omp 19.4.2 or newer'), ('script', 'native ELF or Mach-O'),
                             ('absent', 'cannot run')):
            with self.subTest(case=case):
                self.version = b'omp/19.4.1\n' if case == 'old' else b'omp/19.4.2\n'
                if case == 'script':
                    self.omp.write_text('#!/bin/sh\nprintf "omp/19.4.2\\n"\n')
                elif case == 'absent':
                    self.omp.unlink()
                with patch.object(self, 'command', wraps=self.command) as command:
                    with self.assertRaisesRegex(ValueError, reason):
                        self.launch(preparation=AssertionError('branch must not be prepared'))
                command.assert_not_called()
                self.assertEqual((self.sent, self.created), ([], 0))
                self.assertIsNone(state.read(self.c, 'launch-preparations'))

    def test_active_pane_during_stock_preflight_withholds_create(self):
        self.s['inventory']['builders'] = []
        original = self.reset_probe
        def probe(*args, **kwargs):
            if args[0][1:] == ['--version']:
                self.s['inventory']['builders'].append({
                    'path': self.slot, 'terminal': 'native-omp', 'worktree': 'tree',
                    'connected': True, 'shell_ready': False})
            return original(*args, **kwargs)

        with patch.object(self, 'reset_probe', side_effect=probe):
            with self.assertRaisesRegex(ValueError, 'slot has a live or unconfirmed omp session'):
                self.launch()
        self.assertEqual((self.sent, self.created), ([], 0))

    def test_versioned_stock_symlink_refuses_before_launch_input(self):
        target = self.omp.rename(self.omp.with_name('omp-19.4.2'))
        self.omp.symlink_to(target)
        with self.assertRaisesRegex(ValueError, 'regular file, not a symlink'):
            self.launch(preparation=AssertionError('branch must not be prepared'))
        self.assertEqual((self.sent, self.created), ([], 0))
        self.assertIsNone(state.read(self.c, 'launch-preparations'))

    def test_unset_model_policy_preserves_default_omp_argv(self):
        receipt = self.launch()
        session_id = receipt['session_id']
        self.assertEqual(str(UUID(session_id, version=4)), session_id)
        self.assertEqual(receipt['argv'], [
            str(self.omp), '--model', 'provider/model', '--thinking', 'medium',
            '--config', receipt['overlay'], '--session-dir', receipt['session_dir'],
            '--session-id', session_id, '@' + receipt['prompt']])
        self.assertEqual(state.read(self.c, 'launches')[self.slot]['session_id'], session_id)
        send = next(args for args in self.calls if args[:2] == ('terminal', 'send'))
        command = send[send.index('--text') + 1]
        self.assertEqual(shlex.split(command.removesuffix(')'))[-len(receipt['argv']):], receipt['argv'])
        self.c['_state'] = str(Path(self.directory.name) / 'other-launch')
        self.prompt = 'user@host:~/slot$ '
        second = self.launch()
        self.assertNotEqual(second['session_id'], session_id)
        self.assertEqual(str(UUID(second['session_id'], version=4)), second['session_id'])
        self.assertEqual(state.read(self.c, 'launches')[self.slot]['session_id'], second['session_id'])

    def test_accepted_command_without_matching_startup_stays_unconfirmed(self):
        self.c['hooks']['after_launch'] = ['after-launch']
        for kind in ('absent', 'wrong-id', 'no-model'):
            with self.subTest(kind=kind):
                self.startup_log = kind
                self.prompt = 'user@host:~/slot$ '
                self.calls.clear()
                state.write(self.c, 'last-launch', {})
                state.write(self.c, 'launches', {})
                state.write(self.c, 'launch-preparations', {})
                real_wait = launcher._wait_for_session_start
                with ExitStack() as contender, patch.object(launcher, 'SESSION_START_TIMEOUT', 0):
                    def observe(*args):
                        contender.enter_context(state.lock(self.c, 'launch-preparations'))
                        return real_wait(*args)

                    with patch.object(launcher, '_wait_for_session_start', side_effect=observe):
                        with self.assertRaisesRegex(ValueError, 'launch_unconfirmed.*do not retry blindly.*launches.json receipt'):
                            self.launch()
                receipt = state.read(self.c, 'launches')[self.slot]
                self.assertEqual(receipt, state.read(self.c, 'last-launch'))
                self.assertEqual(receipt['startup'], 'pending')
                self.assertEqual(state.launch_startup(self.c, receipt), 'launch_unconfirmed')
                self.assertEqual(state.read(self.c, 'launch-preparations')[self.slot]['stage'],
                                 'launch-attempted')
                cards = [call for call in self.calls if call[:2] == ('worktree', 'set')]
                self.assertEqual(cards, [('worktree', 'set', '--worktree', 'id:tree',
                                          '--workspace-status', 'todo',
                                          '--comment', 'TASK-123: builder startup unconfirmed')])

    def test_failed_unconfirmed_card_update_preserves_startup_error_and_evidence(self):
        self.startup_log = 'absent'
        self.c['hooks']['after_launch'] = ['after-launch']
        original = self.orca

        def fail_card(config, *args):
            if args[:2] == ('worktree', 'set'):
                raise CommandError('card update rejected')
            return original(config, *args)

        with patch.object(self, 'orca', side_effect=fail_card), \
                patch.object(self, 'command', wraps=self.command) as command, \
                patch.object(launcher, 'SESSION_START_TIMEOUT', 0):
            with self.assertRaisesRegex(ValueError, 'launch_unconfirmed: .*worktree card update failed'):
                self.launch()
        receipt = state.read(self.c, 'launches')[self.slot]
        self.assertEqual(state.launch_startup(self.c, receipt), 'launch_unconfirmed')
        self.assertNotIn(['after-launch'], [call.args[0] for call in command.call_args_list])

    def test_outcome_write_failure_preserves_cause_and_attempts_card_reset(self):
        self.startup_log = 'absent'
        self.c['hooks']['after_launch'] = ['after-launch']
        original = self.orca

        def fail_card(config, *args):
            result = original(config, *args)
            if args[:2] == ('worktree', 'set'):
                raise CommandError('card update rejected')
            return result

        with patch.object(self, 'orca', side_effect=fail_card), \
                patch.object(self, 'command', wraps=self.command) as command, \
                patch.object(state, 'record_launch_startup', side_effect=OSError('outcome write failed')), \
                patch.object(launcher, 'SESSION_START_TIMEOUT', 0):
            with self.assertRaisesRegex(ValueError, 'launch_unconfirmed: no startup evidence.*'
                                        'outcome write failed.*card update rejected.*do not retry blindly'):
                self.launch()
        receipt = state.read(self.c, 'launches')[self.slot]
        self.assertEqual(state.launch_startup(self.c, receipt), 'pending')
        self.assertEqual([row['launch_id'] for row in snapshot._pending_starts(self.c)], [receipt['id']])
        self.assertIn(('worktree', 'set', '--worktree', 'id:tree', '--workspace-status', 'todo',
                       '--comment', 'TASK-123: builder startup unconfirmed'), self.calls)
        self.assertNotIn(['after-launch'], [call.args[0] for call in command.call_args_list])

    def test_contended_pre_dispatch_locks_refuse_input(self):
        for lock, message in ((state.launch_authority_name(self.slot), 'launch publishing; retry'),
                              ('launch-preparations', 'already running')):
            with self.subTest(lock=lock), state.lock(self.c, lock):
                with self.assertRaisesRegex(ValueError, message):
                    self.launch()
                self.assertEqual((self.sent, self.created), ([], 0))
                self.assertIsNone(state.read(self.c, 'launches'))

    def test_canonical_write_failure_retains_exact_pre_send_attempt(self):
        real_write = state.write

        def write(c, key, value):
            if key == 'launches':
                raise OSError('canonical write failed')
            return real_write(c, key, value)

        with patch.object(state, 'write', side_effect=write):
            with self.assertRaisesRegex(OSError, 'canonical write failed') as failure:
                self.launch()
        attempt = state.read(self.c, 'launch-preparations')[self.slot]
        self.assertIn(f"launch {attempt['launch_id']}; terminal {self.sent[0]}", str(failure.exception))
        self.assertIsNone(state.read(self.c, 'launches'))
        self.assertIsNone(state.read(self.c, 'last-launch'))
        self.assertEqual([r['id'] for r in dispatcher.unresolved(self.c, self.s['inventory'])],
                         [attempt['launch_id']])
        fresh = {**self.s, 'pending_starts': snapshot._pending_starts(self.c)}
        self.c['builder']['max'] = 1
        self.assertIn('builder cap reached', snapshot.may_start(self.c, fresh)['reasons'])
        self.s['inventory']['builders'][0]['shell_ready'] = False
        self.assertIn('builder cap reached', snapshot.may_start(self.c, fresh)['reasons'])

    def test_lost_native_reply_retains_exact_reservation_without_inventing_a_terminal(self):
        for action in ('send', 'create'):
            with self.subTest(action=action):
                self.c['_state'] = str(Path(self.directory.name) / action)
                self.binding = {'run': {'id': 'run_new'}} if action == 'create' else {'run': None}
                self.prompt = 'user@host:~/slot$ '
                real_orca = self.orca
                first_attempt = None

                def lost_reply(c, *args):
                    nonlocal first_attempt
                    result = real_orca(c, *args)
                    if args[:2] == ('terminal', action):
                        first_attempt = state.read(c, 'launch-preparations')[self.slot]
                        raise CommandError('Orca reply timed out')
                    return result

                unlink = Path.unlink

                def fail_holder(path, *args, **kwargs):
                    if action == 'send' and path.name == 'launcher-holder.json' and not self.sent:
                        attempt = state.read(self.c, 'launch-preparations', {}).get(self.slot, {})
                        if attempt.get('stage') == 'launch-attempted':
                            raise OSError(errno.EIO, 'fixture launcher holder unlink')
                    return unlink(path, *args, **kwargs)

                with patch.object(self, 'orca', side_effect=lost_reply), patch.object(Path, 'unlink', fail_holder):
                    with self.assertRaisesRegex(CommandError, 'Orca reply timed out.*do not retry blindly') as failure:
                        self.launch()
                if action == 'send':
                    self.assertIn('fixture launcher holder unlink', str(failure.exception))
                attempt = state.read(self.c, 'launch-preparations')[self.slot]
                self.assertEqual(attempt, first_attempt)
                handle = None if action == 'create' else 'old-shell'
                self.assertEqual(attempt['terminal'], handle)
                self.assertEqual(attempt['terminal_incarnation_id'], 'inc' if handle else None)
                self.assertIn(f"launch {attempt['launch_id']}; terminal {handle or 'not returned'}",
                              str(failure.exception))
                cmd = next(call[-1 if action == 'create' else 5] for call in self.calls
                           if call[:2] == ('terminal', action))
                argv = shlex.split(cmd.removesuffix(')'))
                self.assertEqual(attempt['argv'], argv[argv.index(str(self.omp)):])
                self.assertEqual(attempt['session_id'], argv[argv.index('--session-id') + 1])
                self.assertEqual(attempt['session_dir'], argv[argv.index('--session-dir') + 1])
                self.assertEqual(attempt['prompt'], argv[-1].removeprefix('@'))
                self.assertEqual(attempt['overlay'], argv[argv.index('--config') + 1])
                self.assertIsNone(state.read(self.c, 'launches'))
                self.assertEqual([r['launch_id'] for r in snapshot._pending_starts(self.c)], [attempt['launch_id']])
                with self.assertRaisesRegex(ValueError, 'unresolved launch receipt'):
                    self.launch()
        self.assertEqual((self.sent, self.created), (['old-shell'], 1))

    def test_dispatch_holder_unlink_failure_does_not_strand_reservation(self):
        unlink = Path.unlink

        for ledger in ('launch-preparations', 'launcher'):
            with self.subTest(ledger=ledger):
                self.c['_state'] = str(Path(self.directory.name) / ledger)
                self.sent.clear()
                self.prompt = 'user@host:~/slot$ '

                def fail_after_reservation(path, *args, **kwargs):
                    if path.name == ledger + '-holder.json':
                        attempt = state.read(self.c, 'launch-preparations', {}).get(self.slot, {})
                        if attempt.get('stage') == 'launch-attempted':
                            raise OSError(errno.EIO, 'fixture dispatch holder unlink')
                    return unlink(path, *args, **kwargs)

                with patch.object(Path, 'unlink', fail_after_reservation):
                    receipt = self.launch()
                self.assertEqual(self.sent, ['old-shell'])
                attempt = state.read(self.c, 'launch-preparations')[self.slot]
                self.assertEqual(attempt['launch_id'], receipt['id'])
                self.assertEqual(state.launch_startup(self.c, receipt), 'session_started')
                self.assertIn(ledger + ' lock cleanup failed', receipt['warnings'][0])

    def test_reservation_write_failure_withholds_native_input(self):
        write = state.write

        def fail_reservation(c, name, data):
            if (name == 'launch-preparations'
                    and data[self.slot].get('stage') == 'launch-attempted'):
                raise OSError(errno.ENOSPC, 'fixture reservation write')
            return write(c, name, data)

        with patch.object(state, 'write', fail_reservation):
            with self.assertRaisesRegex(OSError, 'fixture reservation write'):
                self.launch()
        self.assertEqual((self.sent, self.created), ([], 0))
        self.assertIsNone(state.read(self.c, 'launches'))
        self.assertEqual(snapshot._pending_starts(self.c), [])

    def test_non_utf8_journal_is_not_startup_evidence(self):
        self.startup_encoding = 'utf-16-be'
        self.c['hooks']['after_launch'] = ['after-launch']
        with patch.object(launcher, 'SESSION_START_TIMEOUT', 0), \
                patch.object(self, 'command', wraps=self.command) as command:
            with self.assertRaisesRegex(ValueError, 'launch_unconfirmed: no startup evidence'):
                self.launch()
        receipt = state.read(self.c, 'launches')[self.slot]
        self.assertEqual(state.launch_startup(self.c, receipt), 'launch_unconfirmed')
        self.assertEqual([call[4:6] for call in self.calls if call[:2] == ('worktree', 'set')],
                         [('--workspace-status', 'todo')])
        self.assertNotIn(['after-launch'], [call.args[0] for call in command.call_args_list])

    def test_native_startup_proof_decodes_strict_utf8_independently_of_locale(self):
        child = Path(self.directory.name) / 'orca-fixture'
        self.c['orca'] = str(child)
        fake_orca = self.orca

        def observe(c, *args, **kwargs):
            if self.sent and args[:2] == ('terminal', 'show'):
                return native_orca(c, *args, **kwargs)
            return fake_orca(c, *args, **kwargs)

        for title, expected in ((r'\0303\0251', 'session_started'),
                                (r'\0377', 'launch_unconfirmed')):
            with self.subTest(expected=expected):
                self.c['_state'] = str(Path(self.directory.name) / expected)
                self.sent.clear()
                self.calls.clear()
                self.prompt = 'user@host:~/slot$ '
                child.write_text(
                    "#!/bin/sh\nprintf '%b\\n' "
                    "'{\"ok\":true,\"result\":{\"terminal\":{\"handle\":\"old-shell\","
                    '"connected":true,"writable":true,"worktreeId":"tree",'
                    f'"incarnationId":"inc","title":"{title}"' + "}}}'\n")
                child.chmod(0o700)
                with patch.object(self, 'orca', side_effect=observe), \
                        patch.object(subprocess, '_text_encoding', return_value='ascii'):
                    if expected == 'session_started':
                        self.assertEqual(self.launch()['startup'], expected)
                    else:
                        with self.assertRaisesRegex(ValueError, 'launch_unconfirmed: .*UnicodeDecodeError'):
                            self.launch()
                receipt = state.read(self.c, 'launches')[self.slot]
                self.assertEqual(state.launch_startup(self.c, receipt), expected)
                status = 'in-progress' if expected == 'session_started' else 'todo'
                self.assertEqual([call[4:6] for call in self.calls if call[:2] == ('worktree', 'set')],
                                 [('--workspace-status', status)])

    def test_auto_selection_never_prepares_a_missing_slot_with_unresolved_attempt(self):
        missing = str(Path(self.slot) / 'removed-slot')
        self.c['builder']['slots'] = [missing]
        self.s['inventory'].update(builders=[], worktrees=[])
        attempt = {'launch_id': 'previous-attempt', 'stage': 'launch-attempted', 'ref': 'TASK-999',
                   'slot': missing, 'worktree': {'path': missing}}
        state.write(self.c, 'launch-preparations', {missing: attempt})
        with self.assertRaisesRegex(ValueError, 'no free configured slot'):
            self.launch(automatic=True)
        self.assertNotIn(('worktree', 'create'), [call[:2] for call in self.calls])
        self.assertEqual(state.read(self.c, 'launch-preparations')[missing], attempt)

    def test_postaccept_lock_teardown_failure_still_finalizes_startup_and_card(self):
        self.startup_log = 'absent'
        unlink = Path.unlink
        failed_holders = {'launch-publication-holder.json',
                          state.launch_authority_name(self.slot) + '-holder.json'}

        def fail(path, *args, **kwargs):
            if path.name in failed_holders:
                raise OSError('fixture launch lock teardown')
            return unlink(path, *args, **kwargs)

        with patch.object(Path, 'unlink', fail), patch.object(launcher, 'SESSION_START_TIMEOUT', 0):
            with self.assertRaisesRegex(ValueError, 'launch_unconfirmed: .*launch-publication lock cleanup failed'
                                        '.*fixture launch lock teardown.*launch-authority-.*lock cleanup failed'):
                self.launch()
        receipt = state.read(self.c, 'launches')[self.slot]
        self.assertEqual(state.launch_startup(self.c, receipt), 'launch_unconfirmed')
        self.assertEqual([call[4:6] for call in self.calls if call[:2] == ('worktree', 'set')],
                         [('--workspace-status', 'todo')])

    def test_positive_proof_with_unwritable_outcome_resets_card_without_success_hook(self):
        self.c['hooks']['after_launch'] = 'fixture success hook'
        with patch.object(state, 'record_launch_startup', side_effect=OSError('fixture outcome full')):
            with self.assertRaisesRegex(ValueError, 'launch_unconfirmed: .*fixture outcome full'):
                self.launch()
        receipt = state.read(self.c, 'launches')[self.slot]
        self.assertEqual(state.launch_startup(self.c, receipt), 'pending')
        self.assertEqual([call[4:6] for call in self.calls if call[:2] == ('worktree', 'set')],
                         [('--workspace-status', 'todo')])

    def test_unreadable_matching_journal_reports_io_cause_and_resets_card(self):
        open_file = Path.open

        def fail(path, *args, **kwargs):
            if path.name.endswith('.jsonl') and args == ('rb',):
                raise OSError('fixture journal read EIO')
            return open_file(path, *args, **kwargs)

        with patch.object(Path, 'open', fail), patch.object(launcher, 'SESSION_START_TIMEOUT', 0):
            with self.assertRaisesRegex(ValueError, 'launch_unconfirmed: .*fixture journal read EIO'):
                self.launch()
        receipt = state.read(self.c, 'launches')[self.slot]
        self.assertEqual(state.launch_startup(self.c, receipt), 'launch_unconfirmed')
        self.assertEqual([call[4:6] for call in self.calls if call[:2] == ('worktree', 'set')],
                         [('--workspace-status', 'todo')])

    def test_journal_enumeration_error_finalizes_unconfirmed_and_resets_card(self):
        scandir = os.scandir

        def fail(directory):
            if os.path.basename(os.path.normpath(directory)).startswith('sessions-'):
                raise OSError(errno.EIO, 'fixture journal enumeration')
            return scandir(directory)

        with patch.object(os, 'scandir', fail), patch.object(launcher, 'SESSION_START_TIMEOUT', 0):
            with self.assertRaisesRegex(ValueError, 'launch_unconfirmed: .*fixture journal enumeration'):
                self.launch()
        receipt = state.read(self.c, 'launches')[self.slot]
        self.assertEqual(state.launch_startup(self.c, receipt), 'launch_unconfirmed')
        self.assertEqual([call[4:6] for call in self.calls if call[:2] == ('worktree', 'set')],
                         [('--workspace-status', 'todo')])

    def test_pointer_write_failure_does_not_skip_startup_verdict_or_card_update(self):
        real_write = state.write

        def write(c, key, value):
            if key == 'last-launch':
                raise OSError('convenience pointer write failed')
            return real_write(c, key, value)

        with patch.object(state, 'write', side_effect=write), \
                patch.object(launcher, 'SESSION_START_TIMEOUT', 0):
            for outcome, card in (('session_started', 'in-progress'), ('launch_unconfirmed', 'todo')):
                with self.subTest(outcome=outcome):
                    self.c['_state'] = str(Path(self.directory.name) / outcome)
                    self.calls.clear()
                    self.prompt = 'user@host:~/slot$ '
                    self.startup_log = 'valid' if outcome == 'session_started' else 'absent'
                    if outcome == 'session_started':
                        result = self.launch()
                        self.assertEqual(result['startup'], outcome)
                        self.assertIn('convenience pointer write failed', result['warnings'][0])
                    else:
                        with self.assertRaisesRegex(ValueError, 'launch_unconfirmed: no startup evidence.*'
                                                    'convenience pointer write failed'):
                            self.launch()
                    receipt = state.read(self.c, 'launches')[self.slot]
                    self.assertEqual(receipt['terminal'], self.sent[-1])
                    self.assertEqual(state.launch_startup(self.c, receipt), outcome)
                    self.assertIsNone(state.read(self.c, 'last-launch'))
                    self.assertEqual([call[4:6] for call in self.calls if call[:2] == ('worktree', 'set')],
                                     [('--workspace-status', card)])

    def test_late_pointer_read_or_classification_error_preserves_legacy_receipt(self):
        read_text = Path.read_text
        orphan = {'id': 'orphan', 'terminal': 'legacy', 'ref': 'TASK-999',
                  'worktree': {'path': '/other-slot'}}
        self.c['builder']['max'] += 1
        for ledger in ('last-launch.json', 'retirements.json'):
            with self.subTest(ledger=ledger):
                self.c['_state'] = str(Path(self.directory.name) / ledger)
                state.write(self.c, 'last-launch', orphan)
                pointer = state.directory(self.c) / 'last-launch.json'
                original = pointer.read_bytes()
                self.calls.clear()
                self.sent.clear()
                self.prompt = 'user@host:~/slot$ '

                def fail(path, *args, **kwargs):
                    if path.name == ledger and self.sent:
                        raise OSError(errno.EIO, f'fixture late read of {ledger}')
                    return read_text(path, *args, **kwargs)

                # Keep the classification ledger present for the file-level fault.
                state.write(self.c, 'retirements', {})
                with patch.object(Path, 'read_text', fail):
                    result = self.launch()
                receipt = state.read(self.c, 'launches')[self.slot]
                self.assertEqual(receipt['id'], result['id'])
                self.assertEqual(state.launch_startup(self.c, receipt), 'session_started')
                self.assertIn(f'fixture late read of {ledger}', result['warnings'][0])
                self.assertEqual(self.sent, ['old-shell'])
                self.assertEqual(pointer.read_bytes(), original)
                self.assertEqual({row['id'] for row in dispatcher.unresolved(self.c, self.s['inventory'])},
                                 {receipt['id'], orphan['id']})
                self.assertEqual([call[4:6] for call in self.calls if call[:2] == ('worktree', 'set')],
                                 [('--workspace-status', 'in-progress')])

    def test_late_malformed_pointer_does_not_block_canonical_publication(self):
        native = self.orca
        for index, malformed in enumerate((
                b'{"id":"old"}', b'{"id":"old","terminal":"old-pane","worktree":[]}',
                b'{"id":42,"terminal":"old-pane","worktree":{"path":"/other"}}', b'null')):
            with self.subTest(pointer=malformed):
                self.c['_state'] = str(Path(self.directory.name) / str(index))
                self.prompt = 'user@host:~/slot$ '
                self.calls.clear()
                pointer = state.directory(self.c) / 'last-launch.json'

                def accept(c, *args, **kwargs):
                    result = native(c, *args, **kwargs)
                    if args[:2] == ('terminal', 'send'):
                        pointer.write_bytes(malformed)
                    return result

                with patch.object(self, 'orca', side_effect=accept):
                    receipt = self.launch()
                self.assertEqual(state.read(self.c, 'launches')[self.slot]['id'], receipt['id'])
                self.assertEqual(state.launch_startup(self.c, receipt), 'session_started')
                self.assertIn('last-launch.json pointer not classified', receipt['warnings'][0])
                self.assertEqual(pointer.read_bytes(), malformed)
                self.assertEqual([call[4:6] for call in self.calls if call[:2] == ('worktree', 'set')],
                                 [('--workspace-status', 'in-progress')])

    def test_lost_reuse_reply_keeps_one_occupied_slot_despite_stale_attribution(self):
        builder = self.s['inventory']['builders'][0]
        old = {'id': 'old', 'ref': 'TASK-999', 'terminal': builder['terminal'],
               'terminal_incarnation_id': builder['incarnation_id'], 'worktree': {'path': self.slot}}
        self.c['builder'].update(slots=[self.slot, '/second-slot'], max=1)
        state.write(self.c, 'last-launch', old)
        state.write(self.c, 'launches', {self.slot: old})
        self.s['inventory']['builders'] = [builder]
        self.s['pending_starts'] = snapshot._pending_starts(self.c)
        native = self.orca

        def lost_reply(c, *args):
            result = native(c, *args)
            if args[:2] == ('terminal', 'send'):
                raise CommandError('fixture native reuse reply lost')
            return result

        with patch.object(self, 'orca', side_effect=lost_reply):
            with self.assertRaisesRegex(CommandError, 'fixture native reuse reply lost'):
                self.launch()
        builder.update(shell_ready=False, launch_id='old')
        attempt = state.read(self.c, 'launch-preparations')[self.slot]
        observed = {**self.s, 'pending_starts': snapshot._pending_starts(self.c)}
        self.assertEqual({row['launch_id'] for row in observed['pending_starts']},
                         {'old', attempt['launch_id']})
        self.assertEqual(snapshot.may_start(self.c, observed)['reasons'],
                         ['builder cap reached', 'occupied slots with ambiguous ownership: ' + self.slot])
        self.c['builder']['max'] = 2
        self.assertTrue(snapshot.may_start(self.c, observed)['may_start'])

    def test_late_same_slot_pointer_failure_occupies_one_slot(self):
        builder = self.s['inventory']['builders'][0]
        old = {'id': 'old', 'ref': 'TASK-999', 'terminal': builder['terminal'],
               'terminal_incarnation_id': builder['incarnation_id'], 'worktree': {'path': self.slot}}
        self.c['builder'].update(slots=[self.slot, '/second-slot'], max=1)
        state.write(self.c, 'last-launch', old)
        state.write(self.c, 'launches', {self.slot: old})
        self.s['inventory']['builders'] = [builder]
        self.s['pending_starts'] = snapshot._pending_starts(self.c)
        read_text = Path.read_text

        def fail(path, *args, **kwargs):
            if path.name == 'last-launch.json' and self.sent:
                raise OSError(errno.EIO, 'fixture late pointer read')
            return read_text(path, *args, **kwargs)

        with patch.object(Path, 'read_text', fail):
            new = self.launch()
        builder.update(shell_ready=False, launch_id=new['id'])
        observed = {**self.s, 'pending_starts': snapshot._pending_starts(self.c)}
        self.assertEqual({row['launch_id'] for row in observed['pending_starts']},
                         {'old', new['id']})
        self.assertEqual(snapshot.may_start(self.c, observed)['reasons'],
                         ['builder cap reached', 'occupied slots with ambiguous ownership: ' + self.slot])
        self.c['builder']['max'] = 2
        self.assertTrue(snapshot.may_start(self.c, observed)['may_start'])

    def test_interrupted_same_slot_replacement_does_not_resurrect_stale_pointer(self):
        previous = self.launch()
        self.prompt = 'user@host:~/slot$ '
        state.write(self.c, 'reconciliations', {
            previous['id']: {'slot': self.slot, 'launch_id': previous['id']}})
        real_write = state.write

        def write(c, key, value):
            if key == 'last-launch':
                raise OSError('interrupted convenience pointer write')
            return real_write(c, key, value)

        with patch.object(state, 'write', side_effect=write):
            result = self.launch()
        self.assertEqual(result['startup'], 'session_started')
        self.assertIn('interrupted convenience pointer', result['warnings'][0])
        accepted = state.read(self.c, 'launches')[self.slot]
        self.assertNotEqual(accepted['id'], previous['id'])
        self.assertEqual(state.read(self.c, 'last-launch')['id'], previous['id'])
        self.assertEqual([row['launch_id'] for row in snapshot._pending_starts(self.c)],
                         [accepted['id']])
        self.assertEqual([row['id'] for row in dispatcher.unresolved(self.c, self.s['inventory'])],
                         [accepted['id']])

    def test_other_slot_launch_does_not_replace_only_pointer_receipt(self):
        orphan = {'id': 'orphan', 'terminal': 'old', 'ref': 'TASK-999',
                  'worktree': {'path': '/other-slot'}}
        state.write(self.c, 'last-launch', orphan)
        self.c['builder']['max'] += 1
        result = self.launch()
        self.assertEqual(state.read(self.c, 'last-launch'), orphan)
        self.assertEqual(state.read(self.c, 'launches')[self.slot]['id'], result['id'])

    def test_startup_finalizes_while_another_lane_holds_launch_ledgers(self):
        real_wait = launcher._wait_for_session_start
        self.c['hooks']['after_launch'] = ['after-launch']
        with ExitStack() as contender:
            def observe(*args):
                contender.enter_context(state.lock(self.c, 'launch-publication'))
                contender.enter_context(state.lock(self.c, 'launch-preparations'))
                return real_wait(*args)

            with patch.object(launcher, '_wait_for_session_start', side_effect=observe), \
                    patch.object(self, 'command', wraps=self.command) as command:
                result = self.launch()
            self.assertIn(['after-launch'], [call.args[0] for call in command.call_args_list])

        receipt = state.read(self.c, 'launches')[self.slot]
        self.assertEqual(receipt, state.read(self.c, 'last-launch'))
        self.assertEqual(receipt['startup'], 'pending')
        self.assertEqual(state.launch_startup(self.c, receipt), 'session_started')
        self.assertEqual(result['startup'], 'session_started')
        self.assertIn(('worktree', 'set'), [call[:2] for call in self.calls])

    def test_linux_journal_without_matching_foreground_is_unconfirmed(self):
        with patch.object(launcher.sys, 'platform', 'linux'), \
                patch.object(launcher, 'SESSION_START_TIMEOUT', 0), \
                patch.object(restart, '_foreground', side_effect=ValueError('argv mismatch')):
            with self.assertRaisesRegex(ValueError, 'launch_unconfirmed: foreground identity unknown'):
                self.launch()
        receipt = state.read(self.c, 'launches')[self.slot]
        self.assertEqual(state.launch_startup(self.c, receipt), 'launch_unconfirmed')
        self.assertIn(('worktree', 'set', '--worktree', 'id:tree', '--workspace-status', 'todo',
                       '--comment', 'TASK-123: builder startup unconfirmed'), self.calls)

    def test_linux_startup_retries_transient_foreground_loss(self):
        samples = [ValueError('process not ready'), {'pid': 412, 'start': '5'}, {'pid': 412, 'start': '5'}]
        with patch.object(launcher.sys, 'platform', 'linux'), \
                patch.object(launcher, 'time', wraps=launcher.time) as clock, \
                patch.object(restart, '_foreground', side_effect=samples):
            clock.sleep.return_value = None
            self.assertEqual(self.launch()['startup'], 'session_started')

    def test_macos_confirms_startup_without_linux_foreground_proof(self):
        with patch.object(launcher.sys, 'platform', 'darwin'), \
                patch.object(restart, '_foreground', side_effect=AssertionError('no Linux /proc')):
            self.assertEqual(self.launch()['startup'], 'session_started')

    def test_delayed_startup_publishes_ownership_before_wait_and_reports_success(self):
        self.startup_log = 'absent'

        def start(_):
            pending = state.read(self.c, 'launches')[self.slot]
            self.assertEqual(pending['startup'], 'pending')
            other = {'id': 'other-lane', 'worktree': {'path': '/other-slot'}, 'startup': 'pending'}
            with state.lock(self.c, 'launcher', operation='other-lane STOP'):
                with state.slot_lock(self.c, '/other-slot', operation='other-lane STOP'):
                    with self.assertRaises(state.LauncherBusy):
                        with state.slot_lock(self.c, self.slot):
                            self.fail('startup wait released the active slot lease')
                with state.lock(self.c, 'launch-publication'):
                    launcher._publish_launch(self.c, other, {})
                launcher._record_slot(self.c, 'launch-preparations', '/other-slot', {'stage': 'launch-attempted'})
            self.startup_log = 'valid'
            send = next(args for args in self.calls if args[:2] == ('terminal', 'send'))
            self.write_startup_log(send[send.index('--text') + 1])

        with patch.object(launcher, 'time', wraps=launcher.time) as clock:
            clock.sleep.side_effect = start
            receipt = self.launch()
        self.assertEqual(receipt['startup'], 'session_started')
        launches = state.read(self.c, 'launches')
        self.assertEqual({**launches[self.slot], 'startup': state.launch_startup(self.c, launches[self.slot])},
                         receipt)
        self.assertEqual(state.read(self.c, 'last-launch'), launches['/other-slot'])
        self.assertEqual(state.read(self.c, 'launch-preparations')['/other-slot']['stage'], 'launch-attempted')

    def native_omp(self, executable, label):
        source = executable.with_suffix('.c')
        source.write_text(r'''
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static const char *env(const char *key) {
    const char *value = getenv(key);
    return value ? value : "";
}

int main(int argc, char **argv) {
    if (argc > 1 && strcmp(argv[1], "--version") == 0) {
        puts("omp/19.4.2");
    } else if (argc > 3 && strcmp(argv[3], "config") == 0) {
        char cwd[4096], path[4096];
        if (!getcwd(cwd, sizeof cwd)) return 3;
        snprintf(path, sizeof path, "%s.probe", argv[0]);
        FILE *probe = fopen(path, "w");
        if (!probe) return 4;
        fprintf(probe, "%s\n%s\n", cwd, env("LD_LIBRARY_PATH"));
        fclose(probe);
        snprintf(path, sizeof path, "%s.next", argv[0]);
        if (access(path, F_OK) == 0 && rename(path, argv[0]) != 0) return 5;
        snprintf(path, sizeof path, "%s.unsafe", argv[0]);
        puts(access(path, F_OK) == 0 ?
             "{\"codexResets.autoRedeemWeekly\":{\"value\":\"yes\"},\"claudeResets.autoRedeemWeekly\":{\"value\":\"no\"}}" :
             "{\"codexResets.autoRedeemWeekly\":{\"value\":\"no\"},\"claudeResets.autoRedeemWeekly\":{\"value\":\"no\"}}");
    } else {
        printf("%s\n%s\n%s\n%s\n", LABEL, env("PATH"), argv[1], env("LD_LIBRARY_PATH"));
    }
    return 0;
}
''')
        subprocess.run(['cc', f'-DLABEL="{label}"', str(source), '-o', str(executable)],
                       capture_output=True, check=True)

    @unittest.skipUnless(shutil.which('cc'), 'native executable fixture requires cc')
    def test_injected_command_uses_filtered_lane_path_and_exact_preflight_image(self):
        with tempfile.TemporaryDirectory(prefix='.mount_fleet-test-', dir='/tmp') as mount:
            root = Path(self.directory.name).resolve()
            stable = root / 'lane tools'
            stable.mkdir()
            omp = self.omp
            self.native_omp(omp, 'approved')
            first = str(root / "loader's path")
            second = str(root / 'other loader path')
            separator = ';' if sys.platform == 'linux' else ':'
            # The runner's Python may require its inherited shared-library directories.
            inherited = os.environ.get('LD_LIBRARY_PATH', '')
            library_path = f':relative:{first}{separator}relative2{separator}{second}::{inherited}'
            inherited_absolute = [entry for entry in inherited.replace(separator, ':').split(':')
                                  if entry.startswith('/')]
            expected_library_path = ':'.join([first, second, *inherited_absolute])
            dyld_path = str(root / 'dyld;path')
            with patch.dict(os.environ, {'LD_LIBRARY_PATH': library_path,
                                         'DYLD_LIBRARY_PATH': f'.:{dyld_path}::relative',
                                         'PATH': f'{stable}:/usr/bin:/bin'}), \
                    patch.object(service_env, 'run', wraps=subprocess.run) as probe:
                receipt = self.launch_with_probe(None, False, None)
            self.assertEqual(receipt['argv'][0], str(omp))
            # macOS may strip DYLD_* while starting protected system programs.
            version_env = next(call.kwargs['env'] for call in probe.call_args_list
                               if call.args[0] == [str(omp), '--version'])
            self.assertEqual(version_env['LD_LIBRARY_PATH'], expected_library_path)
            self.assertEqual(version_env['DYLD_LIBRARY_PATH'], dyld_path)
            self.assertEqual(omp.with_suffix('.probe').read_text().splitlines(),
                             [self.slot, expected_library_path])
            send = next(args for args in self.calls if args[:2] == ('terminal', 'send'))
            command = send[send.index('--text') + 1]
            self.assertIn(f'DYLD_LIBRARY_PATH={dyld_path}', shlex.split(command))
            # A different lane PATH binary must not replace the approved image.
            stale = stable / 'omp'
            stale.write_text('#!/bin/sh\nexit 99\n')
            stale.chmod(0o700)
            paths = f'{stable}:{mount}:{root / "missing"}:.:/usr/bin:/bin'
            pane_env = {**os.environ, 'HOME': str(root), 'PATH': paths}
            with omp.with_suffix('.lock').open('a+') as lock:
                acquire = fcntl.lockf if sys.platform.startswith('linux') else fcntl.flock
                acquire(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                result = subprocess.run(['/bin/sh', '-c', command], env=pane_env,
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines(),
                                 ['approved', f'{stable}:/usr/bin:/bin', '--model', expected_library_path])
                acquire(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                busy = subprocess.run(['/bin/sh', '-c', command], env=pane_env,
                                      capture_output=True, text=True)
            self.assertEqual(busy.returncode, 2)
            self.assertIn('stock omp updater lock is busy', busy.stderr)
            self.assertEqual(busy.stdout, '')
            omp.with_suffix('.unsafe').touch()
            result = subprocess.run(['/bin/sh', '-c', command], env=pane_env,
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 2)
            self.assertIn('codexResets.autoRedeemWeekly', result.stderr)
            self.assertEqual(result.stdout, '')
            omp.with_suffix('.unsafe').unlink()
            replacement = omp.with_name('omp.next')
            self.native_omp(replacement, 'unapproved')
            result = subprocess.run(['/bin/sh', '-c', command], env=pane_env,
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 2)
            self.assertIn('omp executable changed during saved-reset check', result.stderr)
            self.assertEqual(result.stdout, '')
            # The same command cannot subsequently preflight the replacement.
            result = subprocess.run(['/bin/sh', '-c', command], env=pane_env,
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 2)
            self.assertIn('omp executable changed since preflight', result.stderr)
            self.assertEqual(result.stdout, '')

    def test_injected_command_unsets_lane_loader_exports_without_absolute_entries(self):
        probe = Path(self.directory.name) / 'python probe'
        probe.write_text('#!/bin/sh\nprintf "%s\\n" "${LD_LIBRARY_PATH-unset}" "${DYLD_LIBRARY_PATH-unset}"\n')
        probe.chmod(0o755)
        with patch.dict(os.environ, {'LD_LIBRARY_PATH': ':.:relative::', 'DYLD_LIBRARY_PATH': ''}), \
                patch.object(sys, 'executable', str(probe)):
            self.launch()
        send = next(args for args in self.calls if args[:2] == ('terminal', 'send'))
        command = send[send.index('--text') + 1]
        result = subprocess.run(['/bin/sh', '-ec',
            'export LD_LIBRARY_PATH=lane-relative DYLD_LIBRARY_PATH=lane-relative\n'
            f'{command}\n'
            'printf "%s\\n" "$LD_LIBRARY_PATH" "$DYLD_LIBRARY_PATH"\n'],
            capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.splitlines(), ['unset', 'unset', 'lane-relative', 'lane-relative'])

    def test_manual_launch_does_not_require_review_bot_credentials(self):
        self.c['publication'] = {'mode': 'manual', 'release': 'none'}
        with patch.object(launcher.publication_guard, 'verify_live_ruleset',
                          side_effect=AssertionError('manual must not consult App protection')):
            receipt = self.launch()
        self.assertEqual(receipt['terminal'], 'old-shell')

    def test_auto_merge_unknown_protection_withholds_before_launch_side_effects(self):
        self.c['publication'] = {'mode': 'auto_merge'}
        with patch.object(launcher.publication_guard, 'verify_live_ruleset',
                          side_effect=ValueError('private credential failure')):
            with self.assertRaises(ValueError):
                self.launch()
        self.assertEqual(self.calls, [])
        self.assertFalse(Path(self.c['_state']).exists())

    def test_auto_merge_missing_snapshot_protection_withholds(self):
        self.c['publication'] = {'mode': 'auto_merge'}
        with patch.object(launcher.publication_guard, 'verify_live_ruleset',
                          return_value={'verified': True}):
            with self.assertRaises(ValueError):
                self.launch()
        self.assertEqual(self.calls, [])


    def test_auto_merge_protection_drift_withholds_after_preparation(self):
        self.c['publication'] = {'mode': 'auto_merge'}
        before = deepcopy(self.s)
        before['publication'] = {'verified': True}
        after = deepcopy(before)
        after['publication'] = {'verified': False, 'reason': 'live protection changed'}
        with patch.object(launcher.publication_guard, 'verify_live_ruleset',
                          return_value={'verified': True}):
            with self.assertRaises(ValueError):
                self.launch(snapshots=[before, after])
        self.assertEqual((self.sent, self.created), ([], 0))

    def test_builder_disables_auxiliary_widgets_and_title_refresh(self):
        overlay = Path(self.launch()['overlay'])
        settings = yaml.safe_load(overlay.read_text())
        self.assertIs(settings['async']['widgets'], False)
        self.assertIs(settings['title']['refreshOnReplan'], False)

    def test_plan_and_override_launches_keep_next_launch_default(self):
        self.c['builder'].update(
            plan_models={'PLAN-1': {'model': 'other/planned', 'thinking': 'high'}},
            allowed_models={'other/planned': ['high'], 'third/override': ['low']})
        planned = self.launch()
        self.assertEqual(planned['resolved_model'], 'other/planned')
        self.assertEqual(planned['model_source'], 'plan:PLAN-1')
        self.assertIn('model other/planned high (plan:PLAN-1)', Path(planned['prompt']).read_text())
        settings = yaml.safe_load(Path(planned['overlay']).read_text())
        self.assertEqual(settings['compaction']['modelThresholds'], {'other/planned': 'f200000'})
        self.c['_state'] = str(Path(self.directory.name) / 'override-state')
        self.prompt = 'user@host:~/slot$ '
        overridden = self.launch(model='third/override', thinking='low')
        self.assertEqual(overridden['model_source'], 'override')
        self.assertEqual(overridden['argv'][1:5], ['--model', 'third/override', '--thinking', 'low'])
        self.assertEqual(self.c['builder']['resolved_model'], 'provider/model')
        self.c['builder']['model'] = '@builder'
        self.c['builder']['plan_models'] = {}
        self.c['_state'] = str(Path(self.directory.name) / 'default-state')
        self.prompt = 'user@host:~/slot$ '
        default = self.launch()
        self.assertEqual((default['resolved_model'], default['thinking'], default['model_source']),
                         ('provider/model', 'medium', 'default'))
        for receipt, role_model in (
            (planned, 'other/planned:high'),
            (overridden, 'third/override:low'),
            (default, 'provider/model:medium'),
        ):
            with self.subTest(role_model=role_model):
                settings = yaml.safe_load(Path(receipt['overlay']).read_text())
                self.assertEqual(settings['modelRoles'], dict.fromkeys((
                    'default', 'smol', 'fast_worker', 'good_worker', 'task',
                    'review', 'designer', 'plan', 'advisor', 'widget',
                ), role_model))

    def test_disallowed_override_sends_no_terminal_input(self):
        with self.assertRaises(ValueError):
            self.launch(model='other/model', thinking='high')
        self.assertEqual((self.sent, self.created), ([], 0))

    def test_launch_preserves_and_reports_user_files(self):
        user = Path(self.slot) / 'user\nnotes'
        user.write_bytes(b'user\x00content')
        receipt = self.launch()
        self.assertIn(user.name, receipt['untracked_files'])
        self.assertEqual(receipt['untracked_count'], 2)
        prompt = Path(receipt['prompt']).read_text()
        self.assertIn('never stage, commit, move or delete them: ', prompt)
        self.assertIn(json.dumps(user.name), prompt)
        self.assertEqual(user.read_bytes(), b'user\x00content')

    def test_user_file_notice_survives_checkout_ignore_changes(self):
        user = Path(self.slot) / 'user-file'
        user.write_text('user content')
        def prepare(*args):
            (Path(self.slot) / '.git/info/exclude').write_text('user-file\n')
            return 'task-123-test'
        receipt = self.launch(preparation=prepare)
        self.assertIn(user.name, receipt['untracked_files'])
        self.assertIn(json.dumps(user.name), Path(receipt['prompt']).read_text())
        self.assertEqual(user.read_text(), 'user content')

    def test_launch_recovers_after_retirement_then_withheld_launch(self):
        old = {'id': 'old', 'ref': 'TASK-122', 'terminal': 'old-shell',
               'terminal_incarnation_id': 'inc', 'worktree': {'path': self.slot}}
        state.write(self.c, 'launches', {self.slot: old})
        state.write(self.c, 'retirements', {self.slot: {
            'launch_id': 'old', 'terminal': 'old-shell', 'terminal_incarnation_id': 'inc',
            'next_ref': 'TASK-123', 'stage': 'launch-attempted', 'failure': 'ValueError'}})
        self.assertEqual(self.launch()['terminal'], 'old-shell')
        self.assertEqual(self.sent, ['old-shell'])

    def test_builder_cannot_automatically_spend_saved_resets(self):
        self.launch()
        overlay, = Path(self.c['_state']).glob('omp-*.yml')
        for path in (overlay, Path('.omp/unadvised-review.yml')):
            settings = yaml.safe_load(path.read_text())
            self.assertEqual(settings['codexResets'], {
                'autoRedeem': 'no', 'autoRedeem5h': 'no', 'autoRedeemWeekly': 'no', 'expirySalvage': False})
            self.assertIs(settings['codexResets']['expirySalvage'], False)
            self.assertEqual(settings['claudeResets'], {
                'autoRedeem': 'no', 'autoRedeem5h': 'no', 'autoRedeemWeekly': 'no', 'autoRedeemFable': 'no'})

    def test_builder_and_reviewer_disable_composer_predictions(self):
        overlay = Path(self.launch()['overlay'])
        for path in (overlay, Path('.omp/unadvised-review.yml')):
            with self.subTest(overlay=path.name):
                settings = yaml.safe_load(path.read_text())
                self.assertIs(settings['composer']['predictions'], False)

    def test_reviewer_isolates_auxiliary_model_routing(self):
        settings = yaml.safe_load(Path('.omp/unadvised-review.yml').read_text())
        self.assertIs(settings['async']['widgets'], False)
        self.assertIs(settings['title']['refreshOnReplan'], False)
        self.assertEqual(settings['modelRoles'], dict.fromkeys((
            'default', 'smol', 'fast_worker', 'good_worker', 'task',
            'review', 'designer', 'plan', 'advisor', 'widget',
        ), 'openai-codex/gpt-6.2-sol:medium'))
        self.assertIs(settings['advisor']['enabled'], False)
        self.assertIs(settings['retry']['modelFallback'], False)
        self.assertIs(settings['retry']['usageAwareFallback'], False)
        self.assertEqual(settings['retry']['fallbackChains']['openai-codex/gpt-6.2-sol'], [])

    def test_legacy_reset_schema_is_accepted_when_both_providers_are_disabled(self):
        self.reset_settings = {
            'codexResets.autoRedeem': {'value': 'no'},
            'claudeResets.autoRedeem': {'value': 'no'},
        }
        self.assertEqual(self.launch()['terminal'], 'old-shell')

    def test_unsafe_or_unverified_reset_settings_withhold_before_terminal_input(self):
        safe = self.reset_settings
        for settings, reason in (
            ({**safe, 'codexResets.autoRedeemWeekly': {'value': 'yes'}}, 'codexResets.autoRedeemWeekly'),
            ({**safe, 'claudeResets.autoRedeemFable': {'value': 'unset'}}, 'claudeResets.autoRedeemFable'),
            ({**safe, 'claudeResets.autoRedeemNew': {}}, 'claudeResets.autoRedeemNew'),
            ({**safe, 'codexResets.expirySalvage': {'value': True}}, 'codexResets.expirySalvage'),
            ({key: entry for key, entry in safe.items() if key.startswith('codex')}, 'no recognized claudeResets'),
            ({}, 'no recognized codexResets'),
            ([], 'expected a JSON object'),
            (b'<invalid JSON>', 'invalid omp config JSON'),
        ):
            with self.subTest(reason=reason):
                self.reset_settings = settings
                with self.assertRaisesRegex(ValueError, 'saved-reset guard: .*' + reason):
                    self.launch()
                self.assertEqual((self.sent, self.created), ([], 0))

    def test_eight_connected_terminals_with_one_exited_session_reuse_its_shell(self):
        self.assertTrue(snapshot.may_start(self.c, self.s)['may_start'])
        receipt = self.launch()
        self.assertEqual(receipt['receipt']['send']['handle'], 'old-shell')
        self.assertEqual(self.sent, ['old-shell'])
        self.assertEqual(self.created, 0)
        self.assertEqual(health.owner(self.s['inventory'], 'work'), None)
        self.assertEqual(receipt['terminal_selection']['reason'], 'ready_unbound_shell')
        send_index = next(i for i, args in enumerate(self.calls) if args[:2] == ('terminal', 'send'))
        self.assertEqual(self.calls[send_index - 1], ('orchestration', 'run-current', '--from', 'old-shell'))

    def test_bound_ready_shell_creates_in_same_worktree_without_sending_or_binding(self):
        self.s['inventory']['builders'][0]['binding'] = {'state': 'bound', 'run_id': 'run_old'}
        receipt = self.launch()
        self.assertEqual((self.sent, self.created), ([], 1))
        self.assertEqual(receipt['terminal'], 'new-terminal')
        self.assertEqual(receipt['worktree']['path'], self.slot)
        self.assertEqual(receipt['terminal_selection'], {
            'action': 'create', 'reason': 'run_bound',
            'skipped_terminals': [{'terminal': 'old-shell', 'binding': {'state': 'bound', 'run_id': 'run_old'}}]})
        create = next(args for args in self.calls if args[:2] == ('terminal', 'create'))
        self.assertEqual(create[create.index('--worktree') + 1], 'id:tree')
        self.assertFalse(any(args[:2] == ('worktree', 'create') for args in self.calls))
        self.assertTrue(all(args[1] in ('run-show', 'run-current') for args in self.calls if args[0] == 'orchestration'))

    def test_unknown_or_missing_binding_is_never_permission_to_reuse(self):
        for value in ({'state': 'unknown', 'run_id': None}, None):
            with self.subTest(binding=value):
                self.c['_state'] = str(Path(self.directory.name) / f'state-case-{self.created}')
                shell = self.s['inventory']['builders'][0]
                if value is None:
                    shell.pop('binding', None)
                else:
                    shell['binding'] = value
                receipt = self.launch()
                self.assertEqual(receipt['terminal_selection']['reason'], 'binding_unknown')
                self.assertEqual(receipt['terminal'], 'new-terminal')
        self.assertEqual((self.sent, self.created), ([], 2))

    def test_binding_race_and_failed_recheck_create_fresh_instead_of_send(self):
        for value, reason in (({'run': {'id': 'run_new'}}, 'run_bound'),
                              (RuntimeError('unavailable'), 'binding_unknown'),
                              ({}, 'binding_unknown')):
            with self.subTest(binding=value):
                self.c['_state'] = str(Path(self.directory.name) / f'state-case-{self.created}')
                self.binding = value
                receipt = self.launch()
                self.assertEqual(receipt['terminal_selection']['reason'], reason)
                self.assertEqual(receipt['terminal'], 'new-terminal')
        self.assertEqual((self.sent, self.created), ([], 3))

    def test_startup_with_changed_or_unavailable_pane_stays_unconfirmed(self):
        self.c['hooks']['after_launch'] = ['after-launch']
        original = self.orca
        cases = (
            ({'incarnationId': 'replacement'}, 'identity changed'),
            ({'handle': 'different-terminal'}, 'identity changed'),
            ({'worktreeId': 'different-tree'}, 'identity changed'),
            ({'connected': False}, 'pane is unusable'),
            ({'writable': False}, 'pane is unusable'),
            ({'orphaned': True}, 'pane is unusable'),
            (None, 'identity unavailable'),
        )
        for index, (changes, reason) in enumerate(cases):
            with self.subTest(changes=changes):
                self.c['_state'] = str(Path(self.directory.name) / f'state-case-{index}')
                self.sent.clear()
                self.prompt = 'user@host:~/slot$ '

                def observe(c, *args, **kwargs):
                    if self.sent and args[:2] == ('terminal', 'show'):
                        if changes is None:
                            raise CommandError('terminal lookup unavailable')
                        result = original(c, *args, **kwargs)
                        result['terminal'].update(changes)
                        return result
                    return original(c, *args, **kwargs)

                with patch.object(self, 'orca', side_effect=observe), \
                        patch.object(self, 'command', wraps=self.command) as command:
                    with self.assertRaisesRegex(ValueError, 'launch_unconfirmed: Orca terminal ' + reason):
                        self.launch()
                receipt = state.read(self.c, 'launches')[self.slot]
                self.assertEqual(self.sent, ['old-shell'])
                self.assertEqual(receipt['terminal_incarnation_id'], 'inc')
                self.assertEqual(state.launch_startup(self.c, receipt), 'launch_unconfirmed')
                self.assertNotIn(['after-launch'], [call.args[0] for call in command.call_args_list])

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux foreground proof')
    def test_startup_foreground_exit_or_replacement_during_terminal_show_is_unconfirmed(self):
        self.c['hooks']['after_launch'] = ['after-launch']
        original = self.orca
        before = {'pid': 412, 'start': '5', 'tty': '9', 'pgrp': '412', 'boot_id': 'boot'}
        for index, after in enumerate((None, {**before, 'start': '6'})):
            with self.subTest(after=after):
                self.c['_state'] = str(Path(self.directory.name) / f'foreground-case-{index}')
                self.sent.clear()
                self.prompt = 'user@host:~/slot$ '
                current = before

                def observe(c, *args, **kwargs):
                    nonlocal current
                    if self.sent and args[:2] == ('terminal', 'show'):
                        current = after
                    return original(c, *args, **kwargs)

                def foreground(*args):
                    if current is None:
                        raise ValueError('recorded OMP is no longer in the foreground')
                    return current

                with patch.object(self, 'orca', side_effect=observe), \
                        patch.object(restart, '_foreground', side_effect=foreground), \
                        patch.object(self, 'command', wraps=self.command) as command:
                    with self.assertRaisesRegex(ValueError, 'launch_unconfirmed: foreground OMP process exited or changed'):
                        self.launch()
                receipt = state.read(self.c, 'launches')[self.slot]
                self.assertEqual(self.sent, ['old-shell'])
                self.assertEqual(state.launch_startup(self.c, receipt), 'launch_unconfirmed')
                self.assertNotIn(['after-launch'], [call.args[0] for call in command.call_args_list])

    def test_create_without_native_incarnation_keeps_unconfirmed_receipt(self):
        self.binding = {'run': {'id': 'bound'}}
        self.create_incarnation = None

        with self.assertRaisesRegex(ValueError, 'launch_unconfirmed: Orca did not return an exact terminal incarnation'):
            self.launch()

        self.assertEqual((self.sent, self.created), ([], 1))
        receipt = state.read(self.c, 'launches')[self.slot]
        self.assertEqual(receipt['terminal'], 'new-terminal')
        self.assertIsNone(receipt['terminal_incarnation_id'])
        self.assertEqual(state.launch_startup(self.c, receipt), 'launch_unconfirmed')
        self.assertEqual([row['launch_id'] for row in launcher.snapshot._pending_starts(self.c)],
                         [receipt['id']])

    def test_native_dispatch_does_not_hold_shared_ledgers_or_block_other_lane_admission(self):
        self.c['builder']['slots'] = [b['path'] for b in self.s['inventory']['builders']]
        original = self.orca
        dispatched = False

        def rpc(c, *args, **kwargs):
            nonlocal dispatched
            if args[:2] in (('terminal', 'read'), ('terminal', 'show'),
                            ('orchestration', 'run-current'), ('terminal', 'send')):
                with state.lock(c, 'launch-preparations'), state.lock(c, 'launch-publication'):
                    if args[:2] == ('terminal', 'send'):
                        with state.lock(c, 'launcher'), state.slot_lock(c, '/other-slot'):
                            observed = {**self.s, 'pending_starts': snapshot._pending_starts(c)}
                            self.assertIn('builder cap reached', snapshot.may_start(c, observed)['reasons'])
                            dispatched = True
            return original(c, *args, **kwargs)

        with patch.object(self, 'orca', side_effect=rpc):
            self.assertEqual(self.launch()['startup'], 'session_started')
        self.assertTrue(dispatched)

    def test_retired_bound_shell_does_not_prevent_reusing_one_unbound_shell(self):
        self.s['inventory']['builders'].append(dict(self.s['inventory']['builders'][0],
            terminal='retired-bound', binding={'state': 'bound', 'run_id': 'run_old'}))
        receipt = self.launch()
        self.assertEqual(receipt['terminal'], 'old-shell')
        self.assertEqual((self.sent, self.created), (['old-shell'], 0))

    def test_bound_live_session_is_still_occupied(self):
        self.s['inventory']['builders'].pop()
        self.s['inventory']['builders'][0].update(shell_ready=False, binding={'state': 'bound', 'run_id': 'run_old'})
        with self.assertRaisesRegex(ValueError, 'live or unconfirmed'):
            self.launch()
        self.assertEqual((self.sent, self.created), ([], 0))

    def test_automatic_slot_selection_accepts_its_prepared_task_branch(self):
        with patch.object(health, 'collect', return_value=self.s['inventory']):
            receipt = self.launch(automatic=True)
        self.assertEqual(receipt['worktree']['path'], self.slot)
        self.assertEqual(self.sent, ['old-shell'])

    def test_automatic_launch_refuses_a_slot_that_became_live_after_inventory(self):
        self.current_branch = 'task-999'
        self.c['hooks']['before_launch'] = ['before-launch']
        live = deepcopy(self.s['inventory'])
        live['builders'][0]['shell_ready'] = False

        def checkout(*args):
            self.fail('branch preparation ran before the refreshed inventory refused the slot')

        with patch.object(health, 'collect', return_value=live), \
                patch.object(self, 'command', wraps=self.command) as command:
            with self.assertRaisesRegex(ValueError, 'slot has a live or unconfirmed omp session; finish it first'):
                self.launch(automatic=True, preparation=checkout)
        self.assertNotIn(['before-launch'], [call.args[0] for call in command.call_args_list])
        self.assertEqual((self.sent, self.created), ([], 0))

    def test_full_live_cap_and_live_target_are_still_withheld(self):
        self.c['builder']['slots'] = [b['path'] for b in self.s['inventory']['builders']]
        self.s['inventory']['builders'][0]['shell_ready'] = False
        with self.assertRaisesRegex(ValueError, 'builder cap reached'):
            self.launch()
        self.s['inventory']['builders'].pop()
        with self.assertRaisesRegex(ValueError, 'live or unconfirmed'):
            self.launch()
        self.assertEqual((self.sent, self.created), ([], 0))

    def test_disconnected_session_never_frees_a_slot(self):
        self.s['inventory']['builders'].pop()
        self.s['inventory']['builders'][0].update(connected=False, shell_ready=False)
        with self.assertRaisesRegex(ValueError, 'live or unconfirmed'):
            self.launch()
        self.assertEqual((self.sent, self.created), ([], 0))
        self.assertIsNone(health.owner(self.s['inventory'], 'work'))

    def test_raced_or_ambiguous_shell_never_receives_input(self):
        self.prompt = '◑ model >'
        with self.assertRaisesRegex(ValueError, 'no longer a ready shell'):
            self.launch()
        self.s['inventory']['builders'].append(dict(self.s['inventory']['builders'][0], terminal='second-shell'))
        with self.assertRaisesRegex(ValueError, 'multiple ready shells'):
            self.launch()
        self.assertEqual((self.sent, self.created), ([], 0))

    def test_reserve_gate_cannot_be_bypassed_by_replacing_a_session(self):
        self.s['quota'] = {'may_start': False, 'reason': 'quota reserve reached'}
        with self.assertRaisesRegex(ValueError, 'quota reserve reached'):
            self.launch()
        self.assertEqual((self.sent, self.created), ([], 0))
    def test_preparation_rechecks_quota_and_terminal_identity(self):
        self.c['hooks']['before_launch'] = 'prepare-slot'
        fresh = deepcopy(self.s)
        fresh['quota'] = {'may_start': False, 'reason': 'reserve reached'}
        with self.assertRaisesRegex(ValueError, 'reserve reached'):
            self.launch([self.s, fresh])
        receipt = state.read(self.c, 'launch-preparations')[self.slot]
        self.assertEqual(receipt['safe_state'], 'no-builder-input-sent')
        self.assertEqual(receipt['admission']['reasons'], ['reserve reached'])
        self.assertIn('retry fleet launch', receipt['retry_guidance'])
        self.assertIsNone(state.read(self.c, 'launches'))
        fresh = deepcopy(self.s)
        fresh['inventory']['builders'][0]['terminal'] = 'replacement'
        with self.assertRaisesRegex(ValueError, 'identity changed'):
            self.launch([self.s, fresh])
        self.assertEqual((self.sent, self.created), ([], 0))

    def test_unknown_initial_admission_does_not_run_preparation_hook(self):
        self.c['hooks']['before_launch'] = 'prepare-slot'
        self.s['quota'] = {'may_start': False, 'reason': 'quota unknown'}
        with patch.object(launcher.snapshot, 'collect', return_value=self.s), patch.object(launcher, 'run') as hook, patch.object(launcher, 'orca') as orca, patch.object(dispatcher, 'run', return_value='task-123'):
            with self.assertRaisesRegex(ValueError, 'quota unknown'):
                launcher.launch(self.c, 'TASK-123', self.slot)
        hook.assert_not_called()
        orca.assert_not_called()
        self.assertIsNone(state.read(self.c, 'launch-preparations'))

    def test_hook_failure_records_prepared_slot_without_authorizing_launch(self):
        self.c['hooks']['before_launch'] = 'prepare-slot'
        with patch.object(service_env, 'run', side_effect=self.reset_probe), \
                patch.object(launcher.snapshot, 'collect', return_value=self.s), patch.object(launcher, 'orca', side_effect=self.orca), patch.object(dispatcher, 'check_launch'), patch.object(dispatcher, 'run', return_value='task-123'), patch.object(launcher, 'run', side_effect=CommandError('hook failed')):
            with self.assertRaisesRegex(CommandError, 'hook failed; no builder input sent.*retry fleet launch'):
                launcher.launch(self.c, 'TASK-123', self.slot)
        receipt = state.read(self.c, 'launch-preparations')[self.slot]
        self.assertEqual(receipt['stage'], 'preparation-attempted')
        self.assertEqual(receipt['action'], 'before-launch-hook')
        self.assertEqual(receipt['failure'], 'CommandError')
        self.assertIn('inspect prepared slot and hooks', receipt['retry_guidance'])
        self.assertEqual((self.sent, self.created), ([], 0))
        self.assertIsNone(state.read(self.c, 'launches'))

    def test_git_preparation_failure_retains_safe_diagnostics_without_builder_input(self):
        error = CommandError('git exited 128')
        error.command = 'git switch --no-track -c task-123-test origin/main'
        error.stderr = 'fatal: invalid reference: origin/main'
        with self.assertRaises(CommandError) as raised:
            self.launch(preparation=error)
        receipt = state.read(self.c, 'launch-preparations')[self.slot]
        self.assertEqual(receipt['failure_reason'], 'CommandError: git exited 128')
        self.assertEqual(receipt['command'], error.command)
        self.assertEqual(receipt['stderr'], error.stderr)
        self.assertEqual(raised.exception.command, error.command)
        self.assertEqual(raised.exception.stderr, error.stderr)
        self.assertIn(error.command, str(raised.exception))
        self.assertIn(error.stderr, str(raised.exception))
        self.assertEqual(receipt['safe_state'], 'no-builder-input-sent')
        self.assertEqual((self.sent, self.created), ([], 0))
        self.assertIsNone(state.read(self.c, 'launches'))

    def test_created_worktree_is_retained_on_post_preparation_refusal(self):
        missing = str(Path(self.directory.name).resolve() / 'new-slot')
        self.c['builder']['slots'] = [missing]
        initial = deepcopy(self.s)
        initial['inventory']['builders'] = []
        initial['inventory']['worktrees'] = []
        fresh = deepcopy(initial)
        fresh['quota'] = {'may_start': False, 'reason': 'quota unknown'}
        with patch.object(service_env, 'run', side_effect=self.reset_probe), \
                patch.object(launcher, '_prepare_branch', return_value='task-123-test'), patch.object(launcher.snapshot, 'collect', side_effect=[initial, fresh]), patch.object(launcher, 'orca', return_value={'worktree': {'id': 'new-tree', 'path': missing}}) as orca, patch.object(dispatcher, 'check_launch'), patch.object(launcher, 'run'):
            with self.assertRaisesRegex(ValueError, 'no builder input sent.*retry fleet launch'):
                launcher.launch(self.c, 'TASK-123', missing)
        receipt = state.read(self.c, 'launch-preparations')[missing]
        self.assertEqual(receipt['safe_state'], 'no-builder-input-sent')
        self.assertEqual(receipt['admission']['reasons'], ['quota unknown'])
        self.assertEqual([call.args[1:3] for call in orca.call_args_list],
                         [('terminal', 'show'), ('orchestration', 'run-show'), ('worktree', 'create')])
        self.assertIsNone(state.read(self.c, 'launches'))

    def test_missing_or_replaced_final_incarnation_never_receives_input(self):
        self.s['inventory']['builders'][0]['incarnation_id'] = None
        with self.assertRaisesRegex(ValueError, 'incarnation is unknown'):
            self.launch()
        self.s['inventory']['builders'][0]['incarnation_id'] = 'inc'
        self.incarnation = 'replacement'
        with self.assertRaisesRegex(ValueError, 'no longer a ready shell'):
            self.launch()
        self.assertEqual((self.sent, self.created), ([], 0))


    def test_shell_prompt_requires_current_positive_evidence(self):
        for prompt in ('user@host:~/slot$ ', '\x1b[32muser@host:~/slot$\x1b[0m ', 'bash-5.2$ '):
            self.assertTrue(health.shell_ready('old session\n' + prompt))
        for prompt in ('user@host:~/slot$\n◑ GPT >', 'user@host:~/slot$ sleep 600 #', 'user@host:~/slot$ echo %', 'approval required', 'waiting for input', '', '$', 'price is $'):
            self.assertFalse(health.shell_ready(prompt))

    def test_wrapped_shell_prompt_requires_bounded_complete_prompt(self):
        for prompt in (
                'dev@devhost:~/orca/workspaces/project-beta/task-17-fle\net-lane-2$',
                'dev@devhost:~/orca/\nworkspaces/project-beta/\ntask-17-fleet-lane-2$',
                'dev@devhost:~/orca/\nworkspaces/\nproject-beta/\ntask-17-fleet-lane-2$',
                'ba\nsh-5.2$'):
            with self.subTest(prompt=prompt):
                self.assertTrue(health.shell_ready(prompt))
        for prompt in (
                'output ending\nin $',
                'dev@host:~/slot$\necho hello\n$',
                'dev@host:~/slot\n\ncontinuation$',
                'dev@host:~/\none/\ntwo/\nthree/\nfour$',
                'dev@host:~/slot\ncontinuation',
                ' π > ◑ GPT-6.1 Sol >\n╰─',
                'dev@host:~/slot\ncontinuation$ echo command'):
            with self.subTest(prompt=prompt):
                self.assertFalse(health.shell_ready(prompt))

    def test_captured_screen_wrap_metadata(self):
        # Orca --screen captures, 2026-11-08: scratch terminal at 120 columns
        # and the live Email lane-2 omp UI. wrapped marks the continuation row.
        captures = json.loads((Path(__file__).parent / 'fixtures' /
                               'orca-wrapped-screens.json').read_text())
        for name, ready in (
                ('wrapped_prompt', True),
                ('clean_prompt_after_wrapped_command', True),
                ('wrapped_output', False),
                ('omp_ui', False)):
            with self.subTest(capture=name):
                self.assertEqual(health.shell_ready(captures[name]), ready)

    def test_clipped_wrapped_prompt_is_not_complete_shell_evidence(self):
        for tail in (['dev@host:~$'], ['dev@host:~/path/', 'continuation$']):
            with self.subTest(tail=tail):
                self.assertFalse(health.shell_ready({
                    'tail': tail, 'tailRows': [{'wrapped': True} for _ in tail]}))

    def test_screen_wrap_metadata_is_authoritative(self):
        # Email's original 51-column prompt and the command reported on TASK-78.
        tail = ['dev@devhost:~/orca/workspaces/project-beta/task-17-fle', 'et-lane-2$']
        rows = [{'wrapped': False}, {'wrapped': True}]
        self.assertTrue(health.shell_ready({'tail': tail, 'tailRows': rows}))
        self.assertTrue(health.shell_ready({
            'tail': [tail[0], tail[1] + ' cd ~', 'dev@devhost:~$'],
            'tailRows': rows + [{'wrapped': False}]}))
        self.assertFalse(health.shell_ready({
            'tail': tail, 'tailRows': [{'wrapped': False}, {'wrapped': False}]}))
        self.assertTrue(health.shell_ready({'tail': tail}))
        self.assertTrue(health.shell_ready({
            'tail': tail + [''], 'tailRows': rows + [{'wrapped': False}]}))
        self.assertFalse(health.shell_ready({
            'tail': ['dev@host:~$', '16;8t'],
            'tailRows': [{'wrapped': False}, {'wrapped': True}]}))
        for rows in ([], [{'wrapped': True}], [{'wrapped': 'false'}, {'wrapped': False}]):
            with self.subTest(rows=rows):
                self.assertFalse(health.shell_ready({'tail': tail, 'tailRows': rows}))


class BranchPreparationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.remote = self.root / 'origin.git'
        self.slot = self.root / 'lane'
        subprocess.run(['git', 'init', '--bare', str(self.remote)], check=True, capture_output=True)
        subprocess.run(['git', 'clone', str(self.remote), str(self.slot)], check=True, capture_output=True)
        self.git('config', 'user.email', 'test@example.invalid')
        self.git('config', 'user.name', 'Test')
        self.git('switch', '-c', 'main')
        (self.slot / 'file').write_text('base')
        self.git('add', '.')
        self.git('commit', '-m', 'base')
        self.git('push', '-u', 'origin', 'main')
        self.base = self.git('rev-parse', 'HEAD').strip()
        self.c = {'repo': 'owner/repo', '_state': str(self.root / 'state')}
        self.github = patch.object(launcher, 'gh', return_value=[])
        self.github.start()
        self.addCleanup(self.github.stop)

    def git(self, *args):
        return subprocess.run(['git', *args], cwd=self.slot, check=True,
                              capture_output=True, text=True).stdout

    def prepare(self):
        return launcher._prepare_branch(self.c, 'TASK-123', {'title': 'Fix branch!'}, str(self.slot))

    def commit(self):
        (self.slot / 'file').write_text('changed')
        self.git('add', '.')
        self.git('commit', '-m', 'change')

    def test_untracked_file_survives_preflight_and_switch(self):
        user = self.slot / 'user notes'
        user.write_bytes(b'private\x00bytes')
        before = self.git('rev-parse', 'HEAD')
        branch = launcher._prepare_branch(self.c, 'TASK-123', {'title': 'Fix branch!'},
                                          str(self.slot), dry_run=True)
        self.assertEqual(self.git('branch', '--show-current').strip(), 'main')
        self.assertEqual(self.git('rev-parse', 'HEAD'), before)
        self.assertEqual(self.prepare(), branch)
        self.assertEqual(user.read_bytes(), b'private\x00bytes')

    def test_conflicting_untracked_file_refuses_without_switching(self):
        self.git('switch', '-c', 'task-123-fix-branch')
        (self.slot / 'conflict').write_text('target content')
        self.git('add', 'conflict')
        self.git('commit', '-m', 'target')
        self.git('push', 'origin', 'HEAD')
        self.git('switch', 'main')
        (self.slot / 'conflict').write_text('user content')
        before = self.git('write-tree')
        with self.assertRaises(CommandError):
            launcher._prepare_branch(self.c, 'TASK-123', {'title': 'Fix branch!'},
                                     str(self.slot), dry_run=True)
        self.assertEqual(self.git('branch', '--show-current').strip(), 'main')
        self.assertEqual(self.git('write-tree'), before)
        self.assertEqual((self.slot / 'conflict').read_text(), 'user content')

    def test_rules_preflight_preserves_untracked_ignored_and_absolute_files(self):
        (self.slot / '.git/info/exclude').write_text('ignored-rules\n')
        paths = [self.slot / 'user-rules', self.slot / 'ignored-rules', self.root / 'private-rules']
        for path in paths:
            path.write_text('user instructions')
            self.c['builder'] = {'rules_file': str(path) if path.parent == self.root else path.name}
            branch = launcher._prepare_branch(self.c, 'TASK-123', {'title': 'Fix branch!'},
                                              str(self.slot), dry_run=True)
            self.assertEqual(branch, 'task-123-fix-branch')
            self.assertEqual(path.read_text(), 'user instructions')
            self.assertEqual(self.git('branch', '--show-current').strip(), 'main')

    def test_rules_added_on_target_are_available_but_removed_rules_refuse(self):
        self.git('switch', '-c', 'task-123-fix-branch')
        self.git('rm', 'file')
        (self.slot / 'new-rules').write_text('new instructions')
        self.git('add', 'new-rules')
        self.git('commit', '-m', 'replace rules')
        self.git('push', 'origin', 'HEAD')
        self.git('switch', 'main')
        self.c['builder'] = {'rules_file': 'new-rules'}
        self.assertEqual(launcher._prepare_branch(self.c, 'TASK-123', {'title': 'Fix branch!'},
                                                 str(self.slot), dry_run=True), 'task-123-fix-branch')
        self.assertFalse((self.slot / 'new-rules').exists())
        self.c['builder']['rules_file'] = 'file'
        with self.assertRaisesRegex(ValueError, 'rules_file would be absent'):
            launcher._prepare_branch(self.c, 'TASK-123', {'title': 'Fix branch!'},
                                     str(self.slot), dry_run=True)
        self.assertEqual((self.slot / 'file').read_text(), 'base')
        self.assertEqual(self.git('branch', '--show-current').strip(), 'main')

    def test_rules_symlinks_resolve_against_target_not_current_files(self):
        self.git('switch', '-c', 'task-123-fix-branch')
        (self.slot / 'rules-link').symlink_to('file')
        (self.slot / 'bad-link').symlink_to('missing')
        (self.slot / 'loop-link').symlink_to('loop-link')
        self.git('add', 'rules-link', 'bad-link', 'loop-link')
        self.git('commit', '-m', 'rules links')
        self.git('push', 'origin', 'HEAD')
        self.git('switch', 'main')
        self.c['builder'] = {'rules_file': 'rules-link'}
        self.assertEqual(launcher._prepare_branch(self.c, 'TASK-123', {'title': 'Fix branch!'},
                                                 str(self.slot), dry_run=True), 'task-123-fix-branch')
        for name in ('bad-link', 'loop-link'):
            self.c['builder']['rules_file'] = name
            with self.assertRaisesRegex(ValueError, 'rules_file would be absent'):
                launcher._prepare_branch(self.c, 'TASK-123', {'title': 'Fix branch!'},
                                         str(self.slot), dry_run=True)
        self.assertEqual(self.git('branch', '--show-current').strip(), 'main')

    def test_preserved_rules_symlinks_cannot_hide_deleted_target_files(self):
        self.git('switch', '-c', 'task-123-fix-branch')
        self.git('rm', 'file')
        self.git('commit', '-m', 'remove instructions')
        self.git('push', 'origin', 'HEAD')
        self.git('switch', 'main')
        links = [self.slot / 'user-rules', self.root / 'external-rules']
        for path in links:
            path.symlink_to(self.slot / 'file')
            self.c['builder'] = {'rules_file': str(path)}
            self.assertTrue(path.is_file())
            with self.assertRaisesRegex(ValueError, 'rules_file would be absent'):
                launcher._prepare_branch(self.c, 'TASK-123', {'title': 'Fix branch!'},
                                         str(self.slot), dry_run=True)
            self.assertTrue(path.is_symlink())
        self.assertEqual((self.slot / 'file').read_text(), 'base')
        self.assertEqual(self.git('branch', '--show-current').strip(), 'main')

    def test_rules_parent_components_require_real_target_directories(self):
        self.git('switch', '-c', 'task-123-fix-branch')
        (self.slot / 'bad-rules').symlink_to('missing/../file')
        (self.slot / 'good-rules').symlink_to('present/../file')
        (self.slot / 'present').mkdir()
        (self.slot / 'present/kept').write_text('kept')
        self.git('add', 'bad-rules', 'good-rules', 'present')
        self.git('commit', '-m', 'rules paths with parent components')
        self.git('push', 'origin', 'HEAD')
        self.git('switch', 'main')
        self.c['builder'] = {'rules_file': 'bad-rules'}
        with self.assertRaisesRegex(ValueError, 'rules_file would be absent'):
            launcher._prepare_branch(self.c, 'TASK-123', {'title': 'Fix branch!'},
                                     str(self.slot), dry_run=True)
        self.c['builder']['rules_file'] = 'good-rules'
        self.assertEqual(launcher._prepare_branch(self.c, 'TASK-123', {'title': 'Fix branch!'},
                                                 str(self.slot), dry_run=True), 'task-123-fix-branch')
        self.assertEqual(self.git('branch', '--show-current').strip(), 'main')

    def test_same_ref_dirty_unpushed_recovery_preserves_everything(self):
        for branch, previous_ref in (('task-123-original-title', 'TASK-122'),
                                     ('custom-existing-branch', 'TASK-123')):
            with self.subTest(branch=branch):
                self.git('switch', '-c', branch)
                self.git('commit', '--allow-empty', '-m', 'private WIP')
                state.write(self.c, 'launches', {str(self.slot): {'ref': previous_ref}})
                (self.slot / 'file').write_text('staged WIP')
                self.git('add', 'file')
                (self.slot / 'file').write_text('unstaged WIP')
                (self.slot / 'untracked').write_bytes(b'private\\x00bytes')
                before = {name: self.git(*args) for name, args in (
                    ('head', ('rev-parse', 'HEAD')),
                    ('index', ('diff', '--cached')),
                    ('worktree', ('diff',)),
                    ('status', ('status', '--porcelain')))}
                # Fetch would fail; same-ref recovery must not need the network.
                self.git('remote', 'set-url', 'origin', str(self.root / 'absent-origin'))
                with self.assertRaisesRegex(ValueError, 'uncommitted tracked'):
                    self.prepare()
                for name, args in (('head', ('rev-parse', 'HEAD')),
                                   ('index', ('diff', '--cached')),
                                   ('worktree', ('diff',)),
                                   ('status', ('status', '--porcelain'))):
                    self.assertEqual(self.git(*args), before[name])
                self.assertEqual((self.slot / 'untracked').read_bytes(), b'private\\x00bytes')
                self.assertEqual(self.git('branch', '--show-current').strip(), branch)
                self.git('add', '.')
                self.git('commit', '--allow-empty', '-m', 'retain fixture WIP')

    def test_merged_previous_branch_starts_at_fetched_main(self):
        self.git('switch', '-c', 'task-122-old')
        self.commit()
        self.git('push', 'origin', 'HEAD')
        self.git('switch', 'main')
        self.git('merge', '--ff-only', 'task-122-old')
        self.git('push', 'origin', 'main')
        self.git('switch', 'task-122-old')
        expected = self.git('rev-parse', 'origin/main').strip()
        self.assertEqual(self.prepare(), 'task-123-fix-branch')
        self.assertEqual(self.git('rev-parse', 'HEAD').strip(), expected)
        self.assertEqual(self.git('branch', '--show-current').strip(), 'task-123-fix-branch')

    def test_squash_merged_previous_branch_with_deleted_remote_is_safe(self):
        self.git('switch', '-c', 'task-122-old')
        self.commit()
        self.git('push', 'origin', 'HEAD')
        published = self.git('rev-parse', 'HEAD').strip()
        self.git('switch', 'main')
        self.git('merge', '--squash', 'task-122-old')
        self.git('commit', '-m', 'squash publication')
        self.git('push', 'origin', 'main')
        self.git('push', 'origin', '--delete', 'task-122-old')
        self.git('switch', 'task-122-old')
        def history(c, *args):
            return [{'headRefOid': published}] if args[args.index('--head') + 1] == 'task-122-old' else []
        with patch.object(launcher, 'gh', side_effect=history):
            self.assertEqual(self.prepare(), 'task-123-fix-branch')
        self.assertEqual(self.git('rev-parse', 'HEAD'), self.git('rev-parse', 'origin/main'))
        self.git('switch', 'task-122-old')
        self.git('commit', '--allow-empty', '-m', 'private after publication')
        with patch.object(launcher, 'gh', side_effect=history):
            with self.assertRaisesRegex(ValueError, 'unpushed'):
                self.prepare()
        self.assertEqual(self.git('branch', '--show-current').strip(), 'task-122-old')

    def test_retry_reuses_unused_prepared_branch(self):
        self.git('branch', 'task-123-fix-branch')
        self.assertEqual(self.prepare(), 'task-123-fix-branch')
        self.assertEqual(self.prepare(), 'task-123-fix-branch')
        self.assertEqual(self.git('rev-parse', 'HEAD').strip(), self.base)


    def test_dirty_and_unpushed_work_refuse_without_switching(self):
        (self.slot / 'file').write_text('user work')
        with self.assertRaisesRegex(ValueError, 'uncommitted'):
            self.prepare()
        self.assertEqual(self.git('branch', '--show-current').strip(), 'main')
        self.git('add', '.')
        self.git('commit', '-m', 'private')
        with self.assertRaisesRegex(ValueError, 'unpushed'):
            self.prepare()
        self.assertEqual((self.slot / 'file').read_text(), 'user work')
        self.assertEqual(self.git('branch', '--show-current').strip(), 'main')

    def test_reuses_pushed_unmerged_task_branch_without_repointing(self):
        self.git('switch', '-c', 'task-123-fix-branch')
        self.commit()
        expected = self.git('rev-parse', 'HEAD').strip()
        self.git('push', 'origin', 'HEAD')
        self.git('switch', 'main')
        self.assertEqual(self.prepare(), 'task-123-fix-branch')
        self.assertEqual(self.git('rev-parse', 'HEAD').strip(), expected)

    def test_merged_exact_name_is_preserved_and_new_suffix_starts_at_main(self):
        self.git('branch', 'task-123-fix-branch')
        with patch.object(launcher, 'gh', side_effect=lambda c, *args:
                          [{'number': 1}] if args[args.index('--head') + 1] == 'task-123-fix-branch' else []):
            self.assertEqual(self.prepare(), 'task-123-fix-branch-2')
        self.assertEqual(self.git('rev-parse', 'HEAD').strip(), self.base)
        self.assertEqual(self.git('rev-parse', 'task-123-fix-branch').strip(), self.base)

    def test_deleted_merged_name_is_not_recreated(self):
        def history(c, *args):
            return [{'number': 1}] if args[args.index('--head') + 1] == 'task-123-fix-branch' else []
        with patch.object(launcher, 'gh', side_effect=history):
            self.assertEqual(self.prepare(), 'task-123-fix-branch-2')
            self.assertEqual(self.prepare(), 'task-123-fix-branch-2')
        self.assertEqual(self.git('rev-parse', 'HEAD').strip(), self.base)

    def test_unpushed_existing_task_branch_refuses(self):
        self.git('switch', '-c', 'task-123-fix-branch')
        self.commit()
        self.git('switch', 'main')
        with self.assertRaisesRegex(ValueError, 'existing task branch has unpushed'):
            self.prepare()
        self.assertEqual(self.git('branch', '--show-current').strip(), 'main')


if __name__ == '__main__':
    unittest.main()
