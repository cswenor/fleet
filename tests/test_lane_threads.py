from contextlib import contextmanager
import errno
import mmap
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from fleet import lane_threads, lanelog, mailbox, state
from fleet.commands import CommandError


class LaneThreadTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        slot_path = Path(temp, 'slot')
        slot_path.mkdir()
        self.slot = str(slot_path.resolve())
        self.c = {'_state': temp, 'builder': {'slots': [self.slot]}, 'coordinator': {'run': 'main'},
                  'root': temp, 'pad_workspace': 'test', 'lane_log': 'log', 'repo': 'repo/project'}
        slot = state.slot_key(self.slot)
        self.journal = Path(temp, slot + '.jsonl')
        self.row = {'handle': 'pane', 'incarnationId': 'inc', 'worktreeId': 'tree',
                    'worktreePath': self.slot, 'connected': True, 'writable': True}
        journal_dir = Path(temp, 'session')
        journal_dir.mkdir()
        (journal_dir / 'fixture_uuid.jsonl').touch()

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.now(tz) - timedelta(minutes=5)

        with patch.object(lanelog, 'datetime', Clock), lanelog.locked(self.c, self.slot) as log:
            log.append('import_free', {'observed_slot': slot, 'observed_seq': 0, 'evidence': {
                'disposition': 'NO-LEGACY-OCCUPANCY', 'proof': {'source': 'fixture'},
            }}, expected_seq=0)
            log.append('reserve', {'launch_id': 'launch', 'ref': 'TASK-1', 'session_id': 'uuid', 'request': {
                'argv': ['/bin/omp', '--session-id', 'uuid'], 'journal_dir': str(journal_dir), 'worktree': 'tree',
                'branch': 'task-1', 'pty_process': 'exec-omp',
                'delivery': {'run': 'main', 'pad_workspace': 'test'},
                'authority': {'executable': '/bin/omp', 'file_identity': [1, 2, 3, 4]},
            }}, expected_seq=1)
            lane = log.append('dispatch_intent', {'launch_id': 'launch', 'intent': {
                'mode': 'create', 'slot': slot, 'worktree': 'tree', 'session_id': 'uuid',
            }}, expected_seq=2)
            lane = log.append('dispatch_accepted', lanelog._native_launch_acceptance(
                lane, {'terminal': self.row}), expected_seq=3)
            log.append('started', {**lanelog._launch_observation(lane),
                                   'proof': {'source': 'journal'}}, expected_seq=4)
        self.base = self.fold()
        self.enterContext(patch.dict('os.environ', ORCA_TERMINAL_HANDLE='pane'))
        self.enterContext(patch.object(lane_threads.threads, 'request', return_value={'run': None}))
        self.enterContext(patch('fleet.lane_threads.orca', return_value={'terminal': self.row}))
        self.clock_sync = 'yes'
        self.enterContext(patch('fleet.lane_threads.run', side_effect=self.local_command))
        self.enterContext(patch('fleet.restart._foreground'))
        self.enterContext(patch('fleet.lane_threads.resolve_model', return_value={
            '_model_selection': {'model_description': 'Sol medium'},
        }))
        self.pad = self.enterContext(patch('fleet.lane_threads.threads.pad'))
        self.send = Mock(side_effect=self.deliver)
        self.enterContext(patch('fleet.lane_threads.request', side_effect=self.submit))
        self.merges = self.enterContext(patch('fleet.restart._merged_prs', return_value=[]))
        self.comments = []
        self.pad_status = 'done'
        self.active_session = 'uuid'
        self.enterContext(patch('fleet.restart.json_run', side_effect=self.pad_read))
        # Invalid legacy files make accidental reads as well as writes fail this fixture.
        self.legacy = [Path(temp, name + '.json') for name in (
            'launches', 'last-launch', 'retirements', 'reconciliations', 'parks', 'needs-next')]
        for path in self.legacy:
            path.write_text('not json')
        self.addCleanup(self.assert_legacy_intact)

    def assert_legacy_intact(self):
        for path in self.legacy:
            self.assertEqual(path.read_text(), 'not json')

    def fold(self):
        with self.journal.open('rb') as lines:
            return lanelog.fold(lines)

    def submit(self, c, *args, before_submit):
        before_submit()
        return self.send(c, *args)

    def deliver(self, c, *args):
        with self.assertRaises(state.LauncherBusy):
            with lanelog.locked(c, self.slot, existing=True):
                self.fail('send must hold the slot lease')
        return {'message': {'id': f'msg_{self.send.call_count}'}}

    def local_command(self, argv, cwd):
        return self.clock_sync if argv[0] == 'timedatectl' else 'task-1\n'

    def pad_read(self, argv, root):
        if argv[:3] == ['omp', 'session', 'lease']:
            return {'held': [argv[-1]] if argv[-1] == self.active_session else [], 'unknown': []}
        return self.comments if argv[4] == 'comments' else {'fields': {'status': self.pad_status}}

    def command(self, command, ref='TASK-1', **kwargs):
        return lane_threads.execute(self.c, SimpleNamespace(thread_command=command, ref=ref, **kwargs))

    def settle(self, body='done'):
        return self.command('result', body=body)

    def verify_after(self, moment):
        self.comments[:] = [{'id': 'handoff', 'created_at': self.when(moment),
                             'body': 'TASK-1 handoff: continue the probe'}]

    @staticmethod
    def when(stamp):
        return datetime.fromtimestamp(stamp, timezone.utc).isoformat()

    def test_exact_attempt_and_live_incarnation_required(self):
        with self.assertRaisesRegex(ValueError, 'exact canonical attempt'):
            self.settle()
        with self.assertRaisesRegex(ValueError, 'primary journal launch'):
            self.command('open', 'TASK-2')
        self.command('open')
        self.row['incarnationId'] = 'another'
        with self.assertRaisesRegex(ValueError, 'ownership'):
            self.settle()
        self.send.assert_not_called()
        self.assertEqual(self.fold(), self.base)

    def test_first_open_refuses_a_different_launch_delivery_context(self):
        for config in (dict(self.c, coordinator={'run': 'other-run'}),
                       dict(self.c, pad_workspace='another-pad')):
            with self.subTest(config=config), self.assertRaisesRegex(ValueError, 'delivery context'):
                lane_threads.execute(config, SimpleNamespace(thread_command='open', ref='TASK-1'))
        self.pad.assert_not_called()
        self.command('open')

    def test_cannot_read_or_replay_ready_from_another_delivery_context(self):
        self.command('open')
        result = self.settle('Finished\nNo-PR: investigated the log')
        self.verify_after(result['handoff_boundary'] + 60)
        configs = [dict(self.c, coordinator={'run': 'other-run'}),
                   dict(self.c, pad_workspace='another-pad')]
        for c in configs:
            with self.subTest(config=c), patch('fleet.restart.json_run', wraps=self.pad_read) as reader:
                with self.assertRaisesRegex(ValueError, 'delivery context'):
                    lane_threads.execute(c, SimpleNamespace(thread_command='ready', ref='TASK-1'))
                reader.assert_called_once_with(['omp', 'session', 'lease', '--json', '--', 'uuid'], self.c['root'])
        receipt = self.command('ready')
        for c in configs:
            with self.subTest(config=c):
                with self.assertRaisesRegex(ValueError, 'delivery context'):
                    lane_threads.execute(c, SimpleNamespace(thread_command='ready', ref='TASK-1'))
        self.assertEqual(self.command('ready'), receipt)
        self.assertEqual(self.send.call_count, 2)

    def test_same_pane_without_exact_live_session_cannot_settle(self):
        self.command('open')
        self.active_session = 'other-uuid'
        with self.assertRaisesRegex(ValueError, 'positively owned'):
            self.settle()
        self.send.assert_not_called()

    def test_unsynchronized_clock_cannot_record_a_thread(self):
        self.clock_sync = 'no'
        with self.assertRaisesRegex(ValueError, 'NTP-synchronized'):
            self.command('open')
        self.pad.assert_not_called()

    def test_early_no_pr_result_does_not_send(self):
        self.command('open')
        at = self.base.accepted_at
        result = 'Finished\nNo-PR: investigated the log'
        with patch.object(lane_threads, 'time', SimpleNamespace(time=lambda: at + 59)):
            with self.assertRaisesRegex(ValueError, 'wait at least 60 seconds'):
                self.settle(result)
        self.send.assert_not_called()
        with patch.object(lane_threads, 'time', SimpleNamespace(time=lambda: at + 60)):
            self.assertTrue(self.settle(result)['recorded'])

    def test_run_bound_before_lease_cannot_open(self):
        actual_lock = lanelog.locked
        bound = {}

        @contextmanager
        def bind(*args, **kwargs):
            bound['run'] = {'id': 'wrong-run'}
            with actual_lock(*args, **kwargs) as log:
                yield log

        with patch.object(lane_threads.threads, 'request', side_effect=lambda *a: {'run': bound.get('run')}), \
                patch.object(lanelog, 'locked', side_effect=bind):
            with self.assertRaisesRegex(ValueError, 'must not be Run-bound'):
                self.command('open')
        self.pad.assert_not_called()

    def test_relinked_slot_while_waiting_for_lease_cannot_settle(self):
        self.command('open')
        actual_lock = lanelog.locked

        @contextmanager
        def relink(*args, **kwargs):
            path = Path(self.slot)
            moved = path.with_name('moved')
            if not path.is_symlink():
                path.rename(moved)
                path.symlink_to(moved, target_is_directory=True)
            with actual_lock(*args, **kwargs) as log:
                yield log

        with patch.object(lanelog, 'locked', side_effect=relink):
            with self.assertRaisesRegex(ValueError, 'slot path changed'):
                self.settle()
        self.send.assert_not_called()
        self.assertEqual(self.fold(), self.base)

    def test_no_pr_handoff_after_send_but_before_settlement_is_stale(self):
        self.command('open')
        result = 'Finished\nNo-PR: investigated the log'
        at = self.base.accepted_at
        self.pad.side_effect = OSError('Pad offline')
        with patch.object(lane_threads, 'time', SimpleNamespace(time=lambda: at + 61)):
            with self.assertRaisesRegex(OSError, 'Pad offline'):
                self.settle(result)
        self.verify_after(at + 152)
        self.pad.side_effect = None
        with patch.object(lane_threads, 'time', SimpleNamespace(time=lambda: at + 153)):
            self.settle(result)
        with self.assertRaisesRegex(ValueError, 'later handoff'):
            self.command('ready')
        self.verify_after(at + 213)
        self.assertTrue(self.command('ready')['recorded'])
        self.assertEqual(self.send.call_count, 2)

    def test_no_pr_handoff_during_settlement_save_is_stale(self):
        opened = self.command('open')
        write = state.write
        clock = self.base.accepted_at + 61

        def overlap(c, key, value):
            nonlocal clock
            if key == 'threads-TASK-1':
                attempt = value['TASK-1']['attempts'][opened['attempt']]
                if attempt['settled'] and not self.comments:
                    self.verify_after(clock + 61)
                    clock += 62
            write(c, key, value)

        with patch.object(state, 'write', side_effect=overlap), \
                patch.object(lane_threads, 'time', SimpleNamespace(time=lambda: clock)):
            self.settle('Finished\nNo-PR: investigated the log')
        with self.assertRaisesRegex(ValueError, 'later handoff'):
            self.command('ready')
        self.verify_after(clock + 60)
        self.assertTrue(self.command('ready')['recorded'])

    def test_interrupted_no_pr_boundary_requires_result_retry_and_fresh_handoff(self):
        opened = self.command('open')
        write = state.write
        result = 'Finished\nNo-PR: investigated the log'
        at = self.base.accepted_at

        def interrupt(c, key, value):
            write(c, key, value)
            if key == 'threads-TASK-1' and value['TASK-1']['attempts'][opened['attempt']]['settled']:
                raise OSError('stopped after settlement')

        with patch.object(state, 'write', side_effect=interrupt), \
                patch.object(lane_threads, 'time', SimpleNamespace(time=lambda: at + 61)):
            with self.assertRaisesRegex(OSError, 'stopped after settlement'):
                self.settle(result)
        self.verify_after(at + 152)
        for command in ('ready', 'needs-next'):
            with self.subTest(command=command), self.assertRaisesRegex(ValueError, 'handoff boundary'):
                self.command(command)
        with patch.object(lane_threads, 'time', SimpleNamespace(time=lambda: at + 153)):
            self.settle(result)
        with self.assertRaisesRegex(ValueError, 'later handoff'):
            self.command('ready')
        self.verify_after(at + 213)
        self.assertTrue(self.command('ready')['recorded'])
        self.assertEqual(self.send.call_count, 2)

    def test_capability_failure_does_not_consume_result_or_next_intent(self):
        self.command('open')
        self.c['orca'] = 'test-orca'
        error = CommandError('capability lookup timed out', code='orca_capability_timeout')
        self.merges.return_value = [{
            'title': 'TASK-1 result', 'body': '', 'url': 'https://example.test/1',
            'headRefName': 'task-1', 'headRepository': {'nameWithOwner': self.c['repo']},
            'mergedAt': self.when(self.base.accepted_at + 90),
        }]
        for action in (self.settle, lambda: self.command('needs-next')):
            with patch.object(lane_threads, 'request', mailbox.request), \
                    patch.object(mailbox, 'orchestration_args', side_effect=error), \
                    patch.object(mailbox.subprocess, 'Popen') as native:
                with self.assertRaisesRegex(mailbox.MailboxError, 'orca_unavailable'):
                    action()
                native.assert_not_called()
            self.assertTrue(action()['recorded'])
        self.assertEqual(self.send.call_count, 2)

    def test_log_ready_refuses_unfilled_handoff(self):
        self.command('open')
        result = self.settle('Finished\nNo-PR: investigated the log')
        self.verify_after(result['handoff_boundary'] + 61)
        for placeholder in ('<next step>', '<next piece>'):
            self.comments[0]['body'] = f'TASK-1 handoff: {placeholder}\nDetails belong here.'
            with self.subTest(placeholder=placeholder), self.assertRaisesRegex(ValueError, 'later handoff'):
                self.command('ready')
        self.send.assert_called_once()
        self.verify_after(result['handoff_boundary'] + 61)
        self.assertTrue(self.command('ready')['recorded'])

    def test_definite_native_spawn_failure_allows_explicit_retry(self):
        self.command('open')
        self.c['orca'] = 'test-orca'
        self.merges.return_value = [{
            'title': 'TASK-1 result', 'body': '', 'url': 'https://example.test/1',
            'headRefName': 'task-1', 'headRepository': {'nameWithOwner': self.c['repo']},
            'mergedAt': self.when(self.base.accepted_at + 90),
        }]
        for action in (self.settle, lambda: self.command('needs-next')):
            with patch.object(lane_threads, 'request', mailbox.request), \
                    patch.object(mailbox, 'orchestration_args', side_effect=lambda _, args, **kw: args), \
                    patch.object(mailbox.subprocess, 'Popen',
                                 side_effect=OSError(errno.EAGAIN, 'process limit')) as spawn:
                with self.assertRaisesRegex(mailbox.NativeProcessNotStarted, 'orca_execution_failed'):
                    action()
                spawn.assert_called_once()
            self.assertTrue(action()['recorded'])
        self.assertEqual(self.send.call_count, 2)

    def test_next_retry_rechecks_current_completion(self):
        self.command('open')
        self.settle('Finished\nNo-PR: investigated the log')
        self.c['orca'] = 'test-orca'
        with patch.object(lane_threads, 'request', mailbox.request), \
                patch.object(mailbox, 'orchestration_args', side_effect=lambda _, args, **kw: args), \
                patch.object(mailbox.subprocess, 'Popen', side_effect=OSError(errno.EAGAIN, 'process limit')):
            with self.assertRaises(mailbox.NativeProcessNotStarted):
                self.command('needs-next')
        self.pad_status = 'in-progress'
        with self.assertRaisesRegex(ValueError, 'Pad.*done'):
            self.command('needs-next')
        self.send.assert_called_once()

    @unittest.skipUnless(sys.platform == 'linux', 'uses the Linux per-argument size limit')
    def test_oversize_native_argument_can_be_corrected_after_os_refusal(self):
        self.command('open')
        result = self.settle('Finished\nNo-PR: investigated the log')
        self.verify_after(result['handoff_boundary'] + 61)
        self.c['orca'] = '/bin/true'
        with patch.object(lane_threads, 'request', mailbox.request), \
                patch.object(mailbox, 'orchestration_args', side_effect=lambda _, args, **kw: args):
            with self.assertRaises(mailbox.NativeProcessNotStarted) as refused:
                self.command('ready', body='x' * (32 * mmap.PAGESIZE))
        self.assertEqual(refused.exception.__cause__.errno, errno.E2BIG)
        updated = self.command('ready', body='Smaller report')
        self.assertTrue(updated['recorded'])
        self.assertTrue(updated['body'].endswith('Smaller report'))

    def test_interrupted_spawn_refusal_recovery_keeps_unknown_intent(self):
        opened = self.command('open')
        self.c['orca'] = 'test-orca'
        write = state.write

        def fail_before_removal(c, key, value):
            if key == 'threads-TASK-1' and 'result_report' not in value['TASK-1']['attempts'][opened['attempt']]:
                raise OSError('stopped before clearing intent')
            write(c, key, value)

        with patch.object(state, 'write', side_effect=fail_before_removal), \
                patch.object(lane_threads, 'request', mailbox.request), \
                patch.object(mailbox, 'orchestration_args', side_effect=lambda _, args, **kw: args), \
                patch.object(mailbox.subprocess, 'Popen', side_effect=OSError(errno.EAGAIN, 'process limit')):
            with self.assertRaisesRegex(OSError, 'stopped before clearing intent'):
                self.settle()
        with self.assertRaisesRegex(ValueError, 'ambiguous native send'):
            self.settle()
        self.send.assert_not_called()

    def test_post_start_timeout_leaves_result_unknown(self):
        self.command('open')
        self.c['orca'] = 'test-orca'
        process = MagicMock()
        process.communicate.side_effect = subprocess.TimeoutExpired('orca', 1)
        with patch.object(lane_threads, 'request', mailbox.request), \
                patch.object(mailbox, 'orchestration_args', side_effect=lambda _, args, **kw: args), \
                patch.object(mailbox.subprocess, 'Popen', return_value=process) as spawn:
            with self.assertRaisesRegex(mailbox.MailboxError, 'orca_unavailable'):
                self.settle()
            with self.assertRaisesRegex(ValueError, 'ambiguous native send'):
                self.settle()
            spawn.assert_called_once()
        self.send.assert_not_called()

    def test_lost_result_reply_never_resends_or_unlocks_next(self):
        self.command('open')
        self.send.side_effect = OSError('lost reply')
        with self.assertRaisesRegex(OSError, 'lost reply'):
            self.settle()
        with self.assertRaisesRegex(ValueError, 'never resend'):
            self.settle()
        with self.assertRaisesRegex(ValueError, 'to be settled'):
            self.command('needs-next')
        self.send.assert_called_once()
        self.assertEqual(self.fold(), self.base)

    def test_parked_fold_cannot_report_next(self):
        self.command('open')
        self.settle()
        with lanelog.locked(self.c, self.slot) as log:
            log.append('parked', {**lanelog._launch_observation(self.base), 'resume_note': 'note'},
                       expected_seq=self.base.seq)
        for command in ('ready', 'needs-next'):
            with self.subTest(command=command), self.assertRaisesRegex(ValueError, 'primary journal launch'):
                self.command(command)
        self.send.assert_called_once()

    def test_ready_requires_new_merge_and_later_handoff(self):
        self.command('open')
        self.settle()
        at = self.base.accepted_at
        pr = {'title': 'TASK-1 result', 'body': '', 'url': 'https://example.test/1',
              'headRefName': 'task-1', 'headRepository': {'nameWithOwner': self.c['repo']}}
        self.verify_after(at + 3)
        self.merges.return_value = [pr | {'mergedAt': self.when(at)}]
        with self.assertRaisesRegex(ValueError, 'new merge'):
            self.command('ready')
        self.merges.return_value = [pr | {'mergedAt': self.when(at + 30)}]
        self.verify_after(at + 300)
        with self.assertRaisesRegex(ValueError, 'new merge'):
            self.command('ready')
        self.merges.return_value = [pr | {'mergedAt': self.when(at + 90)}]
        self.verify_after(at + 120)
        with self.assertRaisesRegex(ValueError, 'later handoff'):
            self.command('ready')
        self.verify_after(at + 150)
        self.assertEqual(self.command('ready')['pr'], pr['url'])
        self.assertEqual(self.command('ready')['message_id'], 'msg_2')
        with self.assertRaisesRegex(ValueError, 'different next report'):
            self.command('needs-next')
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.fold(), self.base)

    def test_unrelated_branch_merge_and_informal_comment_cannot_send_ready(self):
        self.command('open')
        self.settle()
        at = self.base.accepted_at
        pr = {'title': 'TASK-1 result', 'body': '', 'url': 'https://example.test/1',
              'mergedAt': self.when(at + 90), 'headRepository': {'nameWithOwner': self.c['repo']},
              'headRefName': 'earlier-branch'}
        self.verify_after(at + 152)
        self.merges.return_value = [pr]
        with self.assertRaisesRegex(ValueError, 'new merge'):
            self.command('ready')
        pr['headRefName'] = 'task-1'
        pr['headRepository'] = {'nameWithOwner': 'fork/project'}
        with self.assertRaisesRegex(ValueError, 'new merge'):
            self.command('ready')
        pr['headRepository'] = {'nameWithOwner': self.c['repo']}
        self.comments[0]['body'] = 'TASK-1 handoff pending; waiting for Main'
        with self.assertRaisesRegex(ValueError, 'later handoff'):
            self.command('ready')
        self.verify_after(at + 152)
        self.assertEqual(self.command('ready')['pr'], pr['url'])

    def _settle_no_pr_with_independent_merge(self):
        self.command('open')
        self.settle('Finished\nNo-PR: investigated the log')
        self.pad_status = 'in-progress'
        at = self.base.accepted_at
        self.merges.return_value = [{
            'title': 'TASK-1 result', 'body': '', 'url': 'https://example.test/1',
            'headRefName': 'task-1', 'headRepository': {'nameWithOwner': self.c['repo']},
            'mergedAt': self.when(at + 90),
        }]
        self.verify_after(at + 150)

    def test_ready_can_use_merge_when_no_pr_is_ineligible(self):
        self._settle_no_pr_with_independent_merge()
        self.assertEqual(self.command('ready')['pr'], 'https://example.test/1')

    def test_needs_next_can_use_merge_when_no_pr_is_ineligible(self):
        self._settle_no_pr_with_independent_merge()
        self.assertEqual(self.command('needs-next')['completion']['pr'], 'https://example.test/1')

    def test_crlf_result_supports_ready_without_changing_the_body(self):
        self.command('open')
        body = 'Finished\r\nNo-PR: investigated the log\r\nEvidence above'
        result = self.settle(body)
        self.assertEqual(result['body'], body)
        self.verify_after(result['handoff_boundary'] + 60)
        self.assertEqual(self.command('ready')['completion']['evidence'], 'investigated the log')
        self.merges.assert_not_called()

    def test_crlf_result_supports_needs_next_without_a_handoff(self):
        self.command('open')
        self.settle('Finished\r\nNo-PR: investigated the log\r\n')
        self.assertEqual(self.command('needs-next')['completion']['evidence'], 'investigated the log')
        self.merges.assert_not_called()

    def test_no_pr_and_ambiguous_ready_exclude_other_next_report(self):
        self.command('open')
        result = self.settle('Finished\nNo-PR: investigated the log')
        self.verify_after(result['handoff_boundary'] + 60)
        self.pad_status = 'in-progress'
        with self.assertRaisesRegex(ValueError, 'Pad done'):
            self.command('ready')
        self.pad_status = 'done'
        self.send.side_effect = OSError('lost reply')
        with self.assertRaisesRegex(OSError, 'lost reply'):
            self.command('ready')
        with self.assertRaisesRegex(ValueError, 'never resend'):
            self.command('ready')
        with self.assertRaisesRegex(ValueError, 'different next report'):
            self.command('needs-next')
        self.assertEqual(self.send.call_count, 2)
        self.merges.assert_called_once()
