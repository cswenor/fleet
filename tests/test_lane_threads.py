from argparse import Namespace
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import DEFAULT, call, patch

from fleet import cli, commands, lane_completion, lane_retirement, lane_threads, lanelog, launcher, mailbox, restart, state
from fleet.commands import CommandError, run


foreground = restart._foreground


class LaneThreadTests(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.slot = str(tmp)
        self.c = {'root': self.slot, '_state': str(tmp / 'state'), 'lane_log': 'log',
                  'builder': {'slots': [self.slot]}, 'coordinator': {'terminal': 'main', 'run': 'run_test'},
                  'pad_workspace': 'scratch', 'repo': 'owner/project'}
        self.pane = {'handle': 'pane', 'worktreePath': self.slot, 'worktreeId': 'tree',
                     'incarnationId': 'inc', 'connected': True, 'writable': True}
        self.lane = self.start_lane(self.pane, 'TASK-1', 'launch', 'uuid')
        (tmp / 'scratch_uuid.jsonl').touch()
        # Invalid legacy receipts must never be read or changed.
        for name in ('threads-TASK-1', 'launches', 'needs-next'):
            (tmp / 'state' / (name + '.json')).write_text('legacy')
        self.enterContext(patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': 'pane'}))
        self.thread_orca = self.enterContext(patch.object(lane_threads, 'orca', return_value={'terminal': self.pane}))
        self.bind = self.enterContext(patch.object(lane_threads.threads, 'request', return_value={'run': None}))
        self.lease = self.enterContext(patch.object(commands, 'json_run',
                                                  return_value={'held': ['uuid'], 'unknown': []}))
        self.foreground = self.enterContext(patch.object(lane_threads.restart, '_foreground'))
        self.branch = self.enterContext(patch.object(lane_threads, 'run', return_value='task-1\n'))
        self.pad = self.enterContext(patch.object(lane_threads.threads, 'pad'))
        self.enterContext(patch.object(lane_completion, 'run', return_value='yes\n'))
        self.pad_item = {'workspace_id': 'workspace', 'id': 'item', 'fields': {'status': 'done'}}
        self.enterContext(patch.object(lane_completion, 'json_run', return_value=self.pad_item))
        self.enterContext(patch.object(lane_threads, 'resolve_model', return_value={
            '_model_selection': {'model_description': 'Sol medium (default)'}}))
        self.enterContext(patch.object(lane_threads.time, 'time', return_value=self.lane.accepted_at + 70))
        self.native = self.enterContext(patch.object(lane_threads, 'request', side_effect=self.send))
        self.investigation = self.enterContext(patch.object(
            lane_completion, 'select', wraps=lane_completion.select, return_value={
                'kind': 'investigation', 'evidence': 'inspected the lane', 'handoff': 'comment'}))
        self.merge = self.enterContext(patch.object(
            lane_completion, 'select_merge', wraps=lane_completion.select_merge, return_value={
                'kind': 'merge', 'pr': 42, 'merged_at': self.lane.accepted_at + 120}))
        self.handoff = self.enterContext(patch.object(lane_completion, 'select_handoff', return_value='merged-next'))
        self.delivered = []

    def start_lane(self, pane, ref, launch_id, session_id, *, base_head=None, resumed_park=None):
        slot, tree = pane['worktreePath'], pane['worktreeId']
        key = state.slot_key(slot)
        with lanelog.locked(self.c, slot) as log:
            log.append('import_free', {'observed_slot': key, 'observed_seq': 0, 'evidence': {
                'disposition': 'NO-LEGACY-OCCUPANCY', 'proof': {'source': 'fixture'},
            }}, expected_seq=0)
            log.append('reserve', {'launch_id': launch_id, 'ref': ref, 'session_id': session_id,
                       'request': {'worktree': tree, 'branch': ref.lower(), 'journal_dir': slot,
                                   'argv': ['/bin/omp', '--session-dir', slot, '--session-id', session_id],
                                   'pty_process': 'exec-omp',
                                   'authority': {'executable': '/bin/omp', 'file_identity': [1, 2, 3, 4]},
                                   'run': 'run_test', 'pad_workspace': 'scratch',
                                   'pad_workspace_id': 'workspace', 'pad_item_id': 'item',
                                   'repo': 'owner/project', 'repo_id': 123,
                                   **({'base_head': base_head} if base_head else {}),
                                   **({'resumed_park': resumed_park} if resumed_park else {})}}, expected_seq=1)
            pending = log.append('dispatch_intent', {'launch_id': launch_id, 'intent': {
                'mode': 'create', 'slot': key, 'session_id': session_id, 'worktree': tree,
            }}, expected_seq=2)
            log.append('dispatch_accepted', lanelog._native_launch_acceptance(pending, {'terminal': pane}),
                       expected_seq=3)
            return log.append('started', {'launch_id': launch_id, 'observed_slot': key, 'observed_seq': 4,
                                          'observed_session_id': session_id, 'proof': {'source': 'journal'}},
                              expected_seq=4)

    def receipt(self):
        path, = Path(self.c['_state']).glob('slot-*-thread-*.json')
        return json.loads(path.read_text())

    def send(self, c, command, *args, before_submit=None):
        self.assertEqual(command, 'send')
        with self.assertRaises(state.LauncherBusy), state.slot_lock(c, self.slot, existing=True):
            self.fail('send must hold the lane lease')
        before_submit()
        receipt = self.receipt()
        message = dict(zip(args[::2], args[1::2]))
        if message['--to'] == 'pane':
            item, = (r for r in receipt['steering'].values() if r['status'] == 'sending')
            self.assertEqual(message['--from'], 'main')
            self.assertEqual(message['--thread-id'], receipt['thread_id'])
        else:
            key = {'TASK-1: result': 'result', 'TASK-1: PARKED': 'park'}.get(message['--subject'])
            if key is None:
                key = 'question' if message['--thread-id'] != receipt['thread_id'] else 'next_report'
            item = receipt[key]
            self.assertEqual(message['--to'], 'run:run_test')
            self.assertEqual(message['--thread-id'], item.get('thread_id', receipt['thread_id']))
        self.assertEqual(item['status'], 'sending')
        self.delivered.append(message)
        return {'message': {'id': f'message-{len(self.delivered)}'}}

    def thread(self, command, ref='TASK-1', *, body='', pr=None, repo_checkout=None, **options):
        return lane_threads.execute(self.c, Namespace(thread_command=command, ref=ref, body=body,
                                                      pr=pr, repo_checkout=repo_checkout, **options))

    def settle(self):
        self.thread('open')
        return self.thread('result', body='Probe complete\r\nNo-PR: inspected the lane\r\n')

    def test_open_retries_only_explicit_unknown_for_its_session(self):
        unknown = {'held': [], 'unknown': ['uuid']}
        for answer in ({'held': [], 'unknown': []}, {'held': [], 'unknown': ['other']},
                       {'held': ['other'], 'unknown': ['uuid']},
                       {'held': ['uuid'], 'unknown': ['uuid']}, [], {},
                       CommandError('invalid command JSON'), CommandError('omp exited 1')):
            error = CommandError if isinstance(answer, CommandError) else ValueError
            self.lease.reset_mock()
            self.lease.side_effect = [answer, self.lease.return_value]
            with self.subTest(answer=answer), self.assertRaises(error):
                self.thread('open')
            self.assertEqual(self.lease.call_count, 1)
        self.lease.reset_mock()
        self.lease.side_effect = [unknown] * 3
        with patch.object(commands.time, 'sleep'), self.assertRaisesRegex(
                ValueError, 'omp daemon did not answer.*rerun the command'):
            self.thread('open')
        self.assertEqual(self.lease.call_count, 3)
        self.pad.assert_not_called()

        self.lease.reset_mock()
        self.lease.side_effect = [unknown, self.lease.return_value]
        with patch.object(commands.time, 'sleep'):
            self.assertTrue(self.thread('open')['recorded'])
        self.assertEqual(self.lease.call_count, 2)

    def test_live_lease_attempts_share_the_callers_remaining_time(self):
        now = 0

        def advance(seconds):
            nonlocal now
            now += seconds

        def unanswered(argv, cwd, *, timeout):
            advance(min(10, timeout))
            return {'held': [], 'unknown': ['uuid']}

        self.lease.side_effect = unanswered
        with patch.object(commands, 'time') as clock:
            clock.monotonic.side_effect = lambda: now
            clock.sleep.side_effect = advance
            with self.assertRaisesRegex(ValueError, 'omp daemon did not answer'):
                lane_threads._live(self.c, self.lane, self.slot, timeout=lambda: 21 - now)
        self.assertEqual([call.kwargs['timeout'] for call in self.lease.call_args_list], [21, 10])
        self.assertEqual(now, 21)
        self.foreground.assert_not_called()

    def test_open_reuses_its_id_and_refuses_wrong_authority_before_writing(self):
        for record, key, wrong, reason in (
            (self.pane, 'incarnationId', 'other', 'ownership'),
            (self.pane, 'worktreeId', 'other', 'ownership'),
            (self.c['coordinator'], 'run', 'another_run', 'workspace recorded'),
            (self.c, 'pad_workspace', 'another_workspace', 'workspace recorded'),
        ):
            with self.subTest(key=key), patch.dict(record, {key: wrong}), self.assertRaisesRegex(ValueError, reason):
                self.thread('open')
        self.bind.return_value = {'run': {'id': 'elsewhere'}}
        with self.assertRaisesRegex(ValueError, 'must not be Run-bound'):
            self.thread('open')
        self.bind.return_value = {'run': None}
        self.lease.return_value = {'held': [], 'unknown': []}
        with self.assertRaisesRegex(ValueError, 'not positively live'):
            self.thread('open')
        self.lease.return_value = {'held': ['uuid'], 'unknown': []}
        self.branch.return_value = 'wrong'
        with self.assertRaisesRegex(ValueError, 'journaled task branch'):
            self.thread('open')
        self.pad.assert_not_called()
        self.assertEqual(list(Path(self.c['_state']).glob('slot-*-thread-*.json')), [])

        self.branch.return_value = 'task-1'
        self.pad.side_effect = OSError('Pad response lost')
        with self.assertRaises(OSError):
            self.thread('open')
        thread_id = self.receipt()['thread_id']
        self.pad.side_effect = None
        self.assertEqual(self.thread('open')['thread_id'], thread_id)
        self.assertEqual(self.thread('open')['thread_id'], thread_id)
        self.assertEqual(self.pad.call_count, 2)
        self.native.assert_not_called()

    def test_result_records_native_id_before_pad_then_settles_without_resending(self):
        self.thread('open')
        self.pad.side_effect = OSError('Pad unavailable')
        with self.assertRaises(OSError):
            self.thread('result', body='completed')
        self.assertEqual(self.receipt()['result']['message_id'], 'message-1')
        with self.assertRaisesRegex(ValueError, 'to be settled'):
            self.thread('needs-next')
        self.pad.side_effect = None
        result = self.thread('result', body='completed')
        self.assertTrue(result['settled'])
        self.assertGreaterEqual(result['handoff_boundary'], result['settled_at'])
        self.assertEqual(self.delivered[0]['--type'], 'status')
        self.assertEqual(len(self.delivered), 1)
        self.assertIn('message-1', self.pad.call_args.args[-1])
        with self.assertRaisesRegex(ValueError, 'different body'):
            self.thread('result', body='do not replace')

    def cut_off_send(self, operation):
        def lose_reply(*_, before_submit):
            before_submit()
            return {}

        self.native.side_effect = lose_reply
        with self.assertRaisesRegex(ValueError, 'never resend'):
            operation()
        self.native.reset_mock()
        self.native.side_effect = None

    def native_history_row(self, *, message_id='msg_original', **fields):
        return {'id': message_id, 'from_handle': 'pane', 'to_handle': 'run:run_test', 'run_id': 'run_test',
                'thread_id': self.receipt()['thread_id'], 'type': 'status', 'subject': 'TASK-1: result',
                'body': 'completed', 'payload': None, **fields}

    def run_history(self, *rows, **fields):
        def read(c, command, *args, **kwargs):
            self.assertEqual((command, args), ('inbox', ('--terminal', 'run:run_test', '--limit',
                                                         str(lane_threads._INBOX_LIMIT))))
            with self.assertRaises(state.LauncherBusy), state.slot_lock(c, self.slot, existing=True):
                self.fail('history must be read under the exact slot lease')
            return {'count': len(rows), 'messages': list(rows), **fields}

        self.native.side_effect = read

    def reconcile_result(self, launch='launch', *, advance=70, error=None):
        with (patch.dict(os.environ, ORCA_TERMINAL_HANDLE='main'),
              patch.object(lane_threads.steering, 'request', return_value={
                  'run': {'id': 'run_test', 'coordinator_handle': 'main'}}),
              patch.object(lane_threads.time, 'time', return_value=self.lane.accepted_at + advance)):
            return self.invoke_cli('thread', 'reconcile-result', 'TASK-1', '--slot', self.slot,
                                   '--launch', launch, error=error)

    def test_reconcile_one_result_finishes_after_pad_failure_without_another_native_call(self):
        self.thread('open')
        self.cut_off_send(lambda: self.thread('result', body='completed'))
        self.run_history(self.native_history_row())
        with patch.object(lane_threads, '_sender_stopped'), patch.dict(self.pane, connected=False):
            self.pad.side_effect = OSError('Pad unavailable')
            self.reconcile_result(error='Pad unavailable')
            self.assertEqual(self.receipt()['result']['message_id'], 'msg_original')
            self.assertNotIn('settled_at', self.receipt()['result'])
            self.pad.side_effect = None
            self.assertTrue(self.reconcile_result()['settled'])
        self.native.assert_called_once()
        self.assertIn('Result report: msg_original', self.pad.call_args.args[-1])
        self.assertEqual(self.receipt()['result']['reconciliation']['history'],
                         {'count': 1, 'incomplete': False, 'matching_message_id': 'msg_original'})

    def test_reconcile_without_match_settles_without_allowing_a_builder_resend(self):
        self.thread('open')
        self.cut_off_send(lambda: self.thread('result', body='completed'))
        with self.assertRaisesRegex(ValueError, 'ambiguous native send'):
            self.thread('result', body='completed')
        self.run_history(self.native_history_row(message_id='msg_other', from_handle='other'),
                         self.native_history_row(message_id='msg_unrelated', thread_id='prior'))
        with patch.object(lane_threads, '_sender_stopped'):
            report = self.reconcile_result()
        self.assertNotIn('message_id', report)
        self.assertEqual(report['status'], 'settled_by_main')
        self.assertEqual(report['reconciliation']['history'],
                         {'count': 2, 'incomplete': False, 'matching_message_id': None})
        self.assertIn('native message not confirmed; settled by Main from the saved text\ncompleted',
                      self.pad.call_args.args[-1])
        self.native.assert_called_once()
        self.native.reset_mock()
        self.assertTrue(self.thread('result', body='completed')['settled'])
        with self.assertRaisesRegex(ValueError, 'different body'):
            self.thread('result', body='replace')
        self.native.assert_not_called()

        with patch.object(lane_retirement, 'select_merge', return_value=self.merge.return_value):
            self.assertEqual(lane_retirement._completion(self.c, self.lane, 42)['pr'], 42)
        for pr in (42, None):
            with self.subTest(pr=pr), self.assertRaisesRegex(ValueError, 'confirmed native ID'):
                lane_retirement._completion(self.c, self.lane, pr, attestation={'evidence': 'Main attests'})
        self.native.side_effect = self.send
        self.assertTrue(self.thread('needs-next', pr=42)['recorded'])
        self.assertEqual([row['--subject'] for row in self.delivered], ['TASK-1: NEEDS-NEXT-REF'])

    def test_reconcile_truncated_history_keeps_result_unconfirmed_even_with_one_visible_match(self):
        self.thread('open')
        self.cut_off_send(lambda: self.thread('result', body='completed'))
        self.run_history(self.native_history_row(), truncated=True)
        with patch.object(lane_threads, '_sender_stopped'):
            report = self.reconcile_result()
        self.assertNotIn('message_id', report)
        self.assertEqual(report['reconciliation']['history'],
                         {'count': 1, 'incomplete': True, 'matching_message_id': 'msg_original'})
        self.native.assert_called_once()
        self.native.side_effect = self.send
        self.assertTrue(self.thread('ready', 'TASK-2', pr=42)['recorded'])
        self.assertEqual([row['--subject'] for row in self.delivered], ['TASK-1: FRESH-READY TASK-2'])

    def test_reconcile_refuses_conflicting_duplicate_or_unreadable_history(self):
        self.thread('open')
        self.cut_off_send(lambda: self.thread('result', body='completed'))
        before = self.receipt()
        match = self.native_history_row()
        missing_body = {key: value for key, value in match.items() if key != 'body'}
        for rows, fields, reason in (
            ((match, dict(match, id='msg_duplicate')), {}, 'several native messages'),
            ((match,), {'count': 9}, 'invalid terminal inbox'),
            ((match,), {'count': True}, 'invalid terminal inbox'),
            ((match,), {'truncated': 0}, 'invalid completeness fields'),
            ((missing_body,), {}, 'unreadable message in the task thread'),
            ((dict(match, body='different'),), {}, 'conflicts with the journaled result'),
            ((dict(match, from_handle=None),), {}, 'unreadable message identity'),
        ):
            with self.subTest(reason=reason), patch.object(lane_threads, '_sender_stopped'):
                self.run_history(*rows, **fields)
                self.reconcile_result(error=reason)
                self.assertEqual(self.receipt(), before)

    def test_reconcile_requires_exact_launch_and_main_binding(self):
        self.thread('open')
        self.cut_off_send(lambda: self.thread('result', body='completed'))
        before = self.receipt()
        self.invoke_cli('thread', 'reconcile-result', 'TASK-1', '--slot', self.slot, '--launch', 'launch',
                        error='requires the configured Main terminal identity')
        with (patch.dict(os.environ, ORCA_TERMINAL_HANDLE='main'),
              patch.object(lane_threads.steering, 'request', return_value={'run': None})):
            self.invoke_cli('thread', 'reconcile-result', 'TASK-1', '--slot', self.slot, '--launch', 'launch',
                            error='caller_not_bound_to_configured_run')
        self.reconcile_result(launch='other', error='exact current launch ID')
        self.native.assert_not_called()
        self.assertEqual(self.receipt(), before)

    def test_reconcile_checks_no_pr_time_boundary_and_fences_during_failed_pad_write(self):
        self.thread('open')
        body = 'Checked.\nNo-PR: no defect found'
        self.cut_off_send(lambda: self.thread('result', body=body))
        before = self.receipt()
        self.reconcile_result(advance=59, error='wait at least 60 seconds')
        self.native.assert_not_called()
        self.assertEqual(self.receipt(), before)
        self.run_history()
        with patch.object(lane_threads, '_sender_stopped'):
            self.pad.side_effect = OSError('Pad unavailable')
            self.reconcile_result(error='Pad unavailable')
            with self.assertRaisesRegex(ValueError, 'rerun thread reconcile-result from Main'):
                self.thread('result', body=body)
            self.pad.side_effect = None
            self.assertTrue(self.reconcile_result()['settled'])
        self.native.assert_called_once()
        self.assertEqual(self.thread('result', body=body)['status'], 'settled_by_main')

    def test_reconcile_rechecks_external_merge_instead_of_trusting_saved_proof(self):
        self.thread('open')
        head = 'a' * 40
        options = dict(repo='owner/other', pr=7, branch='task-1-external', head=head)
        proof = dict(repo=options['repo'], pr=7, source_branch=options['branch'], head_sha=head, pr_repo_id=2)
        with patch.object(lane_completion, 'select_external_merge', return_value=proof) as select:
            self.cut_off_send(lambda: self.thread('result', body='completed', **options))
            before = self.receipt()
            select.return_value = dict(proof, pr_repo_id=3)
            self.reconcile_result(error='does not match the ordinary result evidence')
            self.native.assert_not_called()
            self.assertEqual(self.receipt(), before)
            select.return_value = proof
            self.run_history()
            with patch.object(lane_threads, '_sender_stopped'):
                self.assertTrue(self.reconcile_result()['settled'])
        self.assertEqual(self.thread('result', body='completed', **options)['external_merge'], proof)

    @unittest.skipUnless(sys.platform == 'linux', 'native sender proof uses Linux /proc')
    def test_reconcile_refuses_live_orphan_sender(self):
        self.thread('open')
        self.cut_off_send(lambda: self.thread('result', body='completed'))
        before = self.receipt()
        argv = ['orchestration', 'send', '--from', 'pane', '--to', 'run:run_test', '--type', 'status',
                '--thread-id', before['thread_id']]
        with subprocess.Popen([sys.executable, '-c', 'import sys; print("ready", flush=True); sys.stdin.read()', *argv],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as process:
            self.assertEqual(process.stdout.readline().strip(), 'ready')
            try:
                self.reconcile_result(error='native sender is still live')
            finally:
                process.stdin.close()
        self.native.assert_not_called()
        self.assertEqual(self.receipt(), before)

    def test_external_merge_settlement_drives_same_ref_ready_and_retirement(self):
        self.thread('open')
        url = 'https://api.github.com/repos/owner/consumer'
        head = 'a' * 40
        date = datetime.fromtimestamp(self.lane.accepted_at + 65, timezone.utc).isoformat()
        repo = {'id': 456, 'full_name': 'Owner/Consumer', 'url': url}
        pull = {'number': 42, 'merged_at': date, 'base': {'repo': repo},
                'head': {'ref': 'task-1-external', 'repo': repo, 'sha': head}}
        flags = ('thread', 'result', 'TASK-1', '--body', 'Merged and verified',
                 '--repo', 'Owner/Consumer', '--pr', '42', '--branch', 'task-1-external', '--head', head)
        with patch.object(lane_completion, 'gh', side_effect=[
                repo, pull, {'sha': head, 'committer': {'date': date}}]) as github:
            self.invoke_cli(*flags[:-2], error='together')
            self.pad.side_effect = OSError('Pad unavailable')
            self.invoke_cli(*flags, error='Pad unavailable')
            self.pad.side_effect = None
            self.invoke_cli(*flags[:-1], 'b' * 40, error='different external merge')
            result = self.invoke_cli(*flags)
            self.assertIn('https://github.com/owner/consumer/pull/42', self.pad.call_args.args[2])
            self.invoke_cli('thread', 'ready', 'TASK-1', '--pr', '43', error='canonical external merge')
            ready = self.invoke_cli('thread', 'ready', 'TASK-1')
            retired = lane_retirement._completion(self.c, self.lane, None, match_ready_pr=True)

        proof = result['external_merge']
        self.assertEqual(github.call_count, 3)
        self.assertEqual(ready['completion'], {**proof, 'handoff': 'merged-next'})
        self.assertEqual(retired['repo_id'], 123)
        self.assertEqual(retired['pr_repo_id'], 456)
        self.assertIn('https://github.com/owner/consumer/pull/42', ready['body'])
        self.assertEqual([msg['--type'] for msg in self.delivered], ['status', 'question'])
        self.handoff.assert_called_once_with(self.c, self.lane, next_ref='TASK-1',
                                             boundary=proof['merged_at'])
        self.merge.assert_not_called()
        self.investigation.assert_not_called()

    def test_investigation_ready_and_needs_next_share_a_single_question(self):
        result = self.settle()
        ready = self.thread('ready', 'TASK-2')
        self.assertEqual(ready['handoff'], 'comment')
        self.assertEqual(ready['message_id'], self.thread('ready', 'TASK-2')['message_id'])
        self.assertEqual([msg['--type'] for msg in self.delivered], ['status', 'question'])
        self.assertIn('FRESH-READY TASK-2', self.delivered[1]['--body'])
        settlement = self.investigation.call_args.kwargs['settlement']
        self.assertEqual((settlement.launch_id, settlement.result, settlement.settled_at),
                         ('launch', result['body'], result['settled_at']))
        self.investigation.assert_called_once()
        self.merge.assert_not_called()
        with self.assertRaisesRegex(ValueError, 'different next report'):
            self.thread('needs-next')
        for name in ('threads-TASK-1', 'launches', 'needs-next'):
            self.assertEqual((Path(self.c['_state']) / (name + '.json')).read_text(), 'legacy')

    def test_pad_reopen_during_native_preflight_refuses_before_sending(self):
        self.settle()
        def reopen_during_preflight(*args, before_submit):
            self.pad_item['fields']['status'] = 'in-progress'
            return self.send(*args, before_submit=before_submit)

        self.native.side_effect = reopen_during_preflight
        for command, ref in (('ready', 'TASK-2'), ('needs-next', 'TASK-1')):
            with self.subTest(command=command):
                self.pad_item['fields']['status'] = 'done'
                with self.assertRaisesRegex(ValueError, 'requires the finished Pad task to be done'):
                    self.thread(command, ref)
                self.assertNotIn('next_report', self.receipt())
                self.assertEqual(len(self.delivered), 1)

    def test_explicit_merge_needs_next_ignores_no_pr_marker_and_requires_no_handoff(self):
        self.settle()
        report = self.thread('needs-next', pr=42)
        self.assertIn('https://github.com/owner/project/pull/42', report['body'])
        self.assertIn('NEEDS-NEXT-REF', report['body'])
        self.handoff.assert_not_called()
        self.investigation.assert_not_called()
        self.merge.assert_called_once_with(self.c, self.lane, pr=42, allow_closed=True)
        with self.assertRaisesRegex(ValueError, 'different next report'):
            self.thread('needs-next', pr=43)

    def test_exact_resumed_head_supports_needs_next_and_ready(self):
        journal = Path(self.c['_state']) / (self.lane.slot + '.jsonl')
        head = 'a' * 40
        for command, ref in (('needs-next', 'TASK-1'), ('ready', 'TASK-2')):
            with self.subTest(command=command):
                journal.unlink()
                launch_id = f'resumed-{command}'
                lane = self.start_lane(self.pane, 'TASK-1', launch_id, 'uuid',
                                       resumed_park={'launch_id': 'prior', 'head': head})
                self.thread('open')
                self.thread('result', body='Merged the candidate.')

                def date(offset):
                    return datetime.fromtimestamp(lane.accepted_at + offset, timezone.utc).isoformat()

                repo = {'id': 123, 'full_name': self.c['repo']}
                pull = {'number': 42, 'merged_at': date(120), 'base': {'repo': repo},
                        'head': {'ref': 'task-1', 'repo': repo, 'sha': head}}
                commit = {'sha': head, 'committer': {'date': date(-120)}}
                self.merge.return_value = DEFAULT
                with patch.object(lane_completion, 'gh', side_effect=[pull, commit]):
                    report = self.thread(command, ref, pr=42)
                self.assertEqual((report['completion']['head_sha'], report['completion']['pr']), (head, 42))
                self.assertIn('https://github.com/owner/project/pull/42', report['body'])
                if command == 'ready':
                    self.assertEqual(report['handoff'], 'merged-next')
                receipt, = Path(self.c['_state']).glob('slot-*-thread-*.json')
                receipt.unlink()

    def closed_pr_cli(self, result, *, pr_state='closed', pad_status='done', command='needs-next',
                      error=None, branch='task-1', closed_offset=65, preflight_change=None):
        def date(offset):
            return datetime.fromtimestamp(self.lane.accepted_at + offset, timezone.utc).isoformat()

        pull = {'number': 42, 'state': pr_state, 'merged_at': None, 'closed_at': date(closed_offset),
                'head': {'ref': branch, 'sha': '1' * 40,
                         'repo': {'id': 123, 'full_name': 'owner/project'}},
                'base': {'repo': {'id': 123}}}
        self.merge.return_value = DEFAULT
        self.investigation.return_value = DEFAULT
        self.pad_item['fields']['status'] = pad_status
        self.thread('open')
        self.thread('result', body=result)
        if preflight_change:
            def change_during_preflight(*args, before_submit):
                pull.update(preflight_change)
                return self.send(*args, before_submit=before_submit)

            self.native.side_effect = change_during_preflight
        target = 'TASK-1' if command == 'needs-next' else 'TASK-2'
        with (patch.object(lane_completion, 'gh', return_value=pull) as github,
              patch('fleet.config.load', return_value=self.c),
              patch.object(sys, 'argv', ['fleet', 'thread', command, target, '--pr', '42']),
              redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err):
            self.assertEqual(cli.main(), 2 if error else 0)
            if error:
                self.assertIn(error, err.getvalue())
                self.assertNotIn('next_report', self.receipt())
            else:
                first = json.loads(out.getvalue())
                self.assertEqual(first['completion']['closed_pr'], 42)
                self.assertEqual(first['completion']['kind'], 'investigation')
                self.assertIn('Closed without merge: https://github.com/owner/project/pull/42', first['body'])
                self.assertNotIn('Published:', first['body'])
                self.assertEqual(self.thread('needs-next', pr=42)['message_id'], first['message_id'])
            api = (self.c, 'api', 'https://api.github.com/repos/owner/project/pulls/42')
            expected_reads = 2 if not error or preflight_change else 1
            self.assertEqual([call.args for call in github.call_args_list], [api] * expected_reads)
        self.assertEqual([msg['--type'] for msg in self.delivered],
                         ['status'] if error else ['status', 'question'])

    def test_cli_needs_next_accepts_closed_pr_with_standalone_no_pr_and_done(self):
        self.closed_pr_cli('Closed without merge\r\nNo-PR: closed after investigation\r\n')

    def test_cli_needs_next_refuses_closed_pr_without_standalone_no_pr(self):
        self.closed_pr_cli('Closed without merge (No-PR: closed)', error='standalone No-PR marker')

    def test_cli_needs_next_refuses_closed_pr_when_pad_is_not_done(self):
        self.closed_pr_cli('No-PR: closed', pad_status='in-progress', error='finished Pad task to be done')

    def test_cli_needs_next_refuses_explicit_open_pr_even_with_no_pr(self):
        self.closed_pr_cli('No-PR: investigation', pr_state='open', error='merged GitHub PR evidence unavailable')

    def test_cli_needs_next_refuses_unrelated_closed_pr(self):
        self.closed_pr_cli('No-PR: closed', branch='different-branch', error='exact PR base and source')

    def test_cli_needs_next_refuses_closed_pr_inherited_from_previous_launch(self):
        self.closed_pr_cli('No-PR: closed', closed_offset=0, error='closed after launch acceptance')

    def test_cli_needs_next_refuses_pr_reopened_during_send_preflight(self):
        self.closed_pr_cli('No-PR: closed', preflight_change={'state': 'open', 'closed_at': None},
                           error='merged GitHub PR evidence unavailable')

    def test_cli_ready_does_not_accept_explicit_closed_pr(self):
        self.closed_pr_cli('No-PR: closed', command='ready', error='merged GitHub PR evidence unavailable')

    def test_explicit_merge_ready_uses_merge_boundary_and_rejects_missing_handoff(self):
        self.settle()
        self.handoff.side_effect = ValueError('no timely comment')
        with self.assertRaisesRegex(ValueError, 'no timely comment'):
            self.thread('ready', 'TASK-2', pr=42)
        self.assertNotIn('next_report', self.receipt())
        self.handoff.side_effect = None
        self.assertEqual(self.thread('ready', 'TASK-2', pr=42)['handoff'], 'merged-next')
        self.handoff.assert_called_with(self.c, self.lane, next_ref='TASK-2',
                                        boundary=self.lane.accepted_at + 120)

    def test_cold_refusal_and_proven_nonstart_leave_no_stale_proof(self):
        self.settle()
        self.native.side_effect = mailbox.MailboxError('orca_capabilities_unavailable')
        with self.assertRaisesRegex(mailbox.MailboxError, 'capabilities'):
            self.thread('ready', 'TASK-2')
        self.assertNotIn('next_report', self.receipt())

        def no_spawn(*_, before_submit):
            before_submit()
            raise mailbox.NativeProcessNotStarted('not started')

        self.native.side_effect = no_spawn
        with self.assertRaises(mailbox.NativeProcessNotStarted):
            self.thread('ready', 'TASK-2')
        self.assertNotIn('next_report', self.receipt())
        self.native.side_effect = self.send
        self.investigation.side_effect = ValueError('Pad task reopened')
        with self.assertRaisesRegex(ValueError, 'reopened'):
            self.thread('ready', 'TASK-2')
        self.assertEqual(len(self.delivered), 1)
        self.assertEqual(self.investigation.call_count, 3)

    def test_ready_recovers_original_native_receipt_and_records_it_once(self):
        self.settle()
        sent = []

        def native(c, verb, *args, before_submit=None):
            sent.append(verb)
            if verb == 'send':
                before_submit()
                raise mailbox.MailboxError('runtime_timeout', ambiguous_request_id='ready-request')
            self.assertEqual((verb, args), ('request-show', ('--request', 'ready-request')))
            report = self.receipt()['next_report']
            self.assertEqual(report['request_id'], 'ready-request')
            self.assertNotIn('message_id', report)
            return {'requestId': 'ready-request', 'state': 'completed', 'method': 'orchestration.send',
                    'receipt': {'message': {'id': 'msg_original_ready'}}}

        self.native.side_effect = native
        first = self.thread('ready', 'TASK-2')
        self.assertEqual(self.thread('ready', 'TASK-2'), first)
        self.assertEqual(first['message_id'], 'msg_original_ready')
        self.assertIn('Ready report: msg_original_ready', self.pad.call_args.args[2])
        self.assertEqual(sent, ['send', 'request-show'])

    def test_missing_native_id_fences_even_the_other_next_command(self):
        self.settle()

        def lose_reply(*_, before_submit):
            before_submit()
            return {}

        self.native.side_effect = lose_reply
        with self.assertRaisesRegex(ValueError, 'never resend'):
            self.thread('needs-next')
        self.native.reset_mock()
        with self.assertRaisesRegex(ValueError, 'ambiguous native send'):
            self.thread('needs-next')
        with self.assertRaisesRegex(ValueError, 'different next report'):
            self.thread('ready', 'TASK-2')
        self.assertEqual(self.receipt()['next_report']['status'], 'sending')
        self.native.assert_not_called()

    def test_crash_before_commit_of_native_id_or_intent_removal_fences_retry(self):
        self.settle()
        write = state.write
        for nonstart in (False, True):
            with self.subTest(nonstart=nonstart):
                # Replay each crash branch from the same settled attempt.
                name, = Path(self.c['_state']).glob('slot-*-thread-*.json')
                prior = name.read_bytes()

                def interrupted(c, key, attempt):
                    if attempt.get('next_report', {}).get('status') != 'sending':
                        raise OSError('interrupted replacement')
                    write(c, key, attempt)

                def submit(*a, before_submit):
                    if not nonstart:
                        return self.send(*a, before_submit=before_submit)
                    before_submit()
                    raise mailbox.NativeProcessNotStarted('not started')

                self.native.side_effect = submit
                with patch.object(state, 'write', side_effect=interrupted), self.assertRaises(OSError):
                    self.thread('needs-next')
                self.assertEqual(self.receipt()['next_report']['status'], 'sending')
                self.native.reset_mock()
                with self.assertRaisesRegex(ValueError, 'ambiguous native send'):
                    self.thread('needs-next')
                self.native.assert_not_called()
                name.write_bytes(prior)

    def park_checkout(self, *, record_base=False):
        def git(*args):
            return subprocess.check_output(['git', *args], cwd=self.slot, text=True,
                                           stderr=subprocess.PIPE).strip()

        git('init', '-b', 'task-1')
        git('config', 'user.name', 'Fleet test')
        git('config', 'user.email', 'fleet-test@example.invalid')
        tracked = Path(self.slot, 'tracked')
        tracked.write_text('initial\n')
        os.utime(tracked, (1_000_000_000, 1_000_000_000))
        git('add', 'tracked')
        git('commit', '-m', 'Initial')
        head = git('rev-parse', 'HEAD')
        if record_base:
            self.c['_state'] = str(Path(self.slot, 'base-state'))
            self.lane = self.start_lane(self.pane, 'TASK-1', 'base-launch', 'uuid', base_head=head)
        self.remote = {'databaseId': 123, 'ref': {'name': 'task-1', 'prefix': 'refs/heads/',
                                                 'target': {'oid': head}}}
        self.github = self.enterContext(patch.object(lane_threads, 'gh', return_value={
            'data': {'repository': self.remote}}))
        self.enterContext(patch.object(lane_threads, 'run', side_effect=run))
        note = {'id': 'resume', 'workspace_id': 'workspace', 'item_id': 'item',
                'created_at': datetime.fromtimestamp(self.lane.accepted_at + 60, timezone.utc).isoformat(),
                'body': 'TASK-1 resume: Next-Action: rerun the checks'}
        self.enterContext(patch.object(lane_threads, 'json_run', return_value=[note]))
        self.thread('open')
        return git, tracked, note

    def park(self, note='resume'):
        return self.thread('parked', resume_note=note)

    def invoke_cli(self, *args, error=None, expected_stderr=None):
        stdout, stderr = StringIO(), StringIO()
        with (patch('fleet.config.load', return_value=self.c),
              patch.object(sys, 'argv', ['fleet', *args]),
              redirect_stdout(stdout), redirect_stderr(stderr)):
            code = cli.main()
        self.assertEqual(code, 2 if error else 0, stderr.getvalue())
        if error:
            self.assertIn(error, stderr.getvalue())
            return
        if expected_stderr is not None:
            self.assertEqual(stderr.getvalue(), expected_stderr)
        return json.loads(stdout.getvalue())

    def resumed_builder(self):
        self.enterContext(patch.object(sys, 'platform', 'linux'))
        pane = self.pane | {'handle': 'resumed', 'incarnationId': 'new-inc'}
        self.thread_orca.return_value = {'terminal': pane}
        proc_root = Path(self.slot, 'proc')
        (proc_root / 'sys/kernel/random').mkdir(parents=True)
        (proc_root / 'sys/kernel/random/boot_id').write_text('scratch-boot\n')
        proc = proc_root / '101'
        proc.mkdir()
        (Path(self.slot) / 'omp').write_text('updated executable')
        (proc / 'exe').symlink_to(Path(self.slot) / 'omp')
        (proc / 'cwd').symlink_to(self.slot, target_is_directory=True)
        args = ['/bin/omp', '--session-dir', self.slot, '--resume', str(Path(self.slot, 'scratch_uuid.jsonl')),
                '@continue']
        (proc / 'cmdline').write_bytes(b'\0'.join(os.fsencode(arg) for arg in args) + b'\0')
        (proc / 'environ').write_bytes(b'ORCA_TERMINAL_HANDLE=resumed\0')
        (proc / 'stat').write_text('101 (omp) S 1 101 101 7 101' + ' 0' * 13 + ' 123\n')
        self.enterContext(patch.object(restart, 'PROC', proc_root))
        self.foreground.side_effect = foreground
        return pane, proc

    def reattach_fixture(self, pane):
        from fleet import lane_reattach

        panes = [{'terminal': pane['handle'], 'incarnation_id': pane['incarnationId'], 'path': self.slot}]
        inventory = {'worktrees': [{'id': 'tree', 'path': self.slot}], 'panes': panes}
        self.enterContext(patch.object(lane_reattach.health, 'collect', return_value=inventory))

        def show(_, *args):
            self.assertEqual(args[:3], ('terminal', 'show', '--terminal'))
            if args[3] == 'pane':
                raise CommandError('terminal_handle_stale', code='terminal_handle_stale')
            self.assertEqual(args[3], 'resumed')
            return {'terminal': pane}

        old = self.enterContext(patch.object(lane_reattach, 'orca', side_effect=show))
        self.enterContext(patch.object(lane_reattach.steering, 'request', return_value={
            'run': {'id': 'run_test', 'coordinator_handle': 'main'}}))
        return inventory, old

    def reattach(self, launch='launch', *, error=None):
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE='main'):
            return self.invoke_cli('reattach', '--slot', self.slot, '--launch', launch, error=error)

    def reply_to(self, question, *, error=None):
        reply = {'id': 'msg_answer', 'thread_id': question['thread_id'], 'body': 'Proceed',
                 'from_handle': 'main', 'to_handle': os.environ['ORCA_TERMINAL_HANDLE'], 'type': 'status',
                 'run_id': 'run_test', 'subject': 'Re: ' + question['subject']}

        def inbox(_, command, *args, **kwargs):
            self.assertEqual((command, args), ('inbox', ('--terminal', reply['to_handle'], '--limit', '1000')))
            return {'messages': [reply], 'count': 1}

        self.native.side_effect = inbox
        try:
            result = self.invoke_cli('thread', 'wait', 'TASK-1', '--timeout', '1', error=error)
            if error is None:
                self.assertEqual(result['reply'], reply)
        finally:
            self.native.side_effect = self.send
        return reply

    def test_reattach_allows_resumed_cli_question_reply_result_and_retirement(self):
        self.invoke_cli('thread', 'open', 'TASK-1', '--slot', self.slot)
        first = self.invoke_cli('thread', 'question', 'TASK-1', '--body', 'Initial scope?')
        original = self.receipt()['question']
        pane, _ = self.resumed_builder()
        question = ('thread', 'question', 'TASK-1', '--body', 'Resume scope?')
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE='resumed'):
            self.invoke_cli(*question, error='exact current primary journal launch')
        self.reattach_fixture(pane)
        self.assertEqual(self.reattach(), {'launch_id': 'launch', 'ref': 'TASK-1', 'slot': self.slot,
                                          'phase': 'STARTED', 'seq': 6, 'event': 'reattached',
                                          'terminal': 'resumed', 'previous_terminal': 'pane',
                                          'set_aside_question': 'message-1'})
        self.assertEqual(self.receipt()['set_aside'], [original])
        self.invoke_cli(*question, error='exact current primary journal launch')
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE='resumed'):
            asked = self.invoke_cli(*question)
            self.assertEqual(self.delivered[-1]['--from'], 'resumed')
            self.assertNotEqual(asked['thread_id'], first['thread_id'])
            self.reply_to(asked)
            self.assertTrue(self.invoke_cli('thread', 'result', 'TASK-1', '--body', 'Done')['settled'])
        self.pane = pane
        with patch.object(lane_retirement, 'select_merge', return_value={
                'kind': 'merge', 'finished_ref': 'TASK-1', 'pr': 42, 'merged_at': self.lane.accepted_at + 65}):
            retired = self.retire_via_cli(pr=42)
        self.assertEqual((retired['phase'], retired['terminal']), ('FREE', 'resumed'))

    def test_reattach_keeps_answer_result_and_readiness(self):
        self.thread('open')
        self.reply_to(self.invoke_cli('thread', 'question', 'TASK-1', '--body', 'Scope?'))
        attempt = self.invoke_cli('thread', 'result', 'TASK-1', '--body', 'Done')
        ready = self.invoke_cli('thread', 'ready', 'TASK-2', '--pr', '42')
        original = self.receipt()
        pane, _ = self.resumed_builder()
        _, old = self.reattach_fixture(pane)
        old.side_effect = None
        old.return_value = {'terminal': self.pane | {'connected': False}}
        self.assertIsNone(self.reattach()['set_aside_question'])
        self.assertEqual(self.receipt(), original | {
            'scope': original['scope'] | {'terminal': 'resumed', 'incarnation': 'new-inc', 'seq': 6}})
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE='resumed'):
            self.assertEqual(self.invoke_cli('thread', 'result', 'TASK-1', '--body', 'Done'), attempt)
            self.assertEqual(self.invoke_cli('thread', 'ready', 'TASK-2', '--pr', '42'), ready)
        self.assertEqual(len(self.delivered), 3)

    def test_reattach_keeps_cached_reply_when_pad_recording_was_interrupted(self):
        self.thread('open')
        question = self.invoke_cli('thread', 'question', 'TASK-1', '--body', 'Scope?')
        self.pad.side_effect = OSError('Pad unavailable after native reply')
        reply = self.reply_to(question, error='Pad unavailable after native reply')
        original = self.receipt()['question']
        self.assertEqual(original['reply'], reply)
        self.assertFalse(original.get('reply_recorded'))
        self.pad.side_effect = None

        pane, _ = self.resumed_builder()
        self.reattach_fixture(pane)
        self.assertIsNone(self.reattach()['set_aside_question'])
        self.assertEqual(self.receipt()['question'], original)
        self.native.side_effect = lambda *a, **kw: {'messages': [], 'count': 0}
        with (patch.dict(os.environ, ORCA_TERMINAL_HANDLE='resumed'),
              patch.object(lane_threads, 'json_run', return_value=[])):
            result = self.invoke_cli('thread', 'wait', 'TASK-1', '--timeout', '1')
        self.assertEqual(result['reply'], reply)
        self.assertTrue(self.receipt()['question']['reply_recorded'])
        self.assertEqual(len(self.delivered), 1)

    def test_reattach_retries_only_the_unfinished_receipt_after_event(self):
        self.thread('open')
        self.invoke_cli('thread', 'question', 'TASK-1', '--body', 'Scope?')
        original = self.receipt()
        pane, _ = self.resumed_builder()
        self.reattach_fixture(pane)
        write_state = state.write

        def interrupted(c, name, attempt):
            if '-thread-' in name:
                raise OSError('interrupted thread write')
            return write_state(c, name, attempt)

        with patch.object(state, 'write', side_effect=interrupted):
            self.reattach(error='interrupted thread write')
        lane = lanelog.read_snapshot(self.c, self.slot)
        self.assertEqual((lane.last_event, lane.seq, lane.terminal), ('reattached', 6, 'resumed'))
        self.assertEqual(self.receipt(), original)
        committed = self.reattach_bytes()[0]
        result = self.reattach()
        self.assertEqual(result['set_aside_question'], 'message-1')
        self.assertEqual(self.receipt()['set_aside'], [original['question']])
        self.assertEqual(self.reattach_bytes()[0], committed)
        before = self.reattach_bytes()
        with patch.object(state, 'write', wraps=write_state) as write:
            self.assertEqual(self.reattach(), result)
            self.assertFalse(any('-thread-' in recorded.args[1] for recorded in write.call_args_list))
        self.assertEqual(self.reattach_bytes(), before)

    def reattach_bytes(self):
        paths = Path(self.c['_state'])
        log, = paths.glob('slot-*.jsonl')
        thread, = paths.glob('slot-*-thread-*.json')
        return log.read_bytes(), thread.read_bytes()

    def test_reattach_refusals_do_not_change_either_file(self):
        self.thread('open')
        pane, proc = self.resumed_builder()
        inventory, _ = self.reattach_fixture(pane)

        def refuse(reason, launch='launch'):
            before = self.reattach_bytes()
            self.reattach(launch, error=reason)
            self.assertEqual(self.reattach_bytes(), before)

        refuse('exact STARTED imported', launch='other')
        with patch.dict(self.c, lane_log='legacy'):
            refuse('only in disposable log mode')
        with patch('fleet.steering.request', return_value={'run': None}):
            refuse('not_bound_to_configured_run')
        with patch.object(sys, 'platform', 'darwin'):
            refuse('Linux process proof')
        before = self.reattach_bytes()
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE='main'):
            self.invoke_cli('reattach', '--slot', self.slot + '/.', '--launch', 'launch',
                            error='exact canonical configured slot')
        self.assertEqual(self.reattach_bytes(), before)
        for observation, reason in (
            ({'terminal': self.pane}, 'still connected'),
            ({'terminal': {'handle': 'other', 'connected': False}}, 'connection state'),
            ({'terminal': {'handle': 'pane'}}, 'connection state'),
            (CommandError('runtime_unavailable', code='runtime_unavailable'), 'runtime_unavailable'),
        ):
            with self.subTest(observation=observation), patch('fleet.lane_reattach.orca', side_effect=[observation]):
                refuse(reason)
        with patch.dict(inventory, panes=inventory['panes'] * 2):
            refuse('exactly one pane')
        with patch.dict(inventory, panes=[inventory['panes'][0] | {'terminal': 'main'}]):
            refuse('pane other than Main')
        with patch.dict(pane, {'writable': False}):
            refuse('terminal ownership is unknown or changed')
        duplicate = proc.with_name('102')
        duplicate.mkdir()
        cmd = duplicate / 'cmdline'
        cmd.write_bytes((proc / 'cmdline').read_bytes())
        refuse('More than one local process')
        cmd.unlink()
        duplicate.rmdir()

        name, attempt = lane_threads._read_attempt(self.c, lanelog.read_snapshot(self.c, self.slot))
        sending = {'status': 'sending'}
        for key, value in (('question', sending), ('result', sending), ('next_report', sending),
                           ('steering', {'token': sending}), ('park', {'status': 'sent'})):
            with self.subTest(key=key):
                state.write(self.c, name, attempt | {key: value})
                refuse('PARK has already begun' if key == 'park' else 'unresolved sending receipt')

    def test_reattach_refuses_a_different_bound_run_without_writing(self):
        self.thread('open')
        pane, _ = self.resumed_builder()
        self.reattach_fixture(pane)

        def refuse():
            before = self.reattach_bytes()
            with (patch.dict(self.c['coordinator'], run='new_run'),
                  patch('fleet.steering.request', return_value={
                      'run': {'id': 'new_run', 'coordinator_handle': 'main'}})):
                self.reattach(error='Configured coordinator Run differs from the Run recorded at launch.')
            self.assertEqual(self.reattach_bytes(), before)

        refuse()
        self.reattach()
        refuse()

    def test_reattach_refuses_a_different_pad_workspace_without_writing(self):
        self.thread('open')
        pane, _ = self.resumed_builder()
        self.reattach_fixture(pane)

        def refuse():
            before = self.reattach_bytes()
            with patch.dict(self.c, pad_workspace='another-workspace'):
                self.reattach(error='Configured Pad workspace differs from the workspace recorded at launch.')
            self.assertEqual(self.reattach_bytes(), before)

        refuse()
        self.reattach()
        refuse()

    def test_reattach_does_not_create_a_missing_thread_file(self):
        pane, _ = self.resumed_builder()
        self.reattach_fixture(pane)
        self.assertIsNone(self.reattach()['set_aside_question'])
        self.assertFalse(list(Path(self.c['_state']).glob('slot-*-thread-*.json')))
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE='resumed'):
            self.assertTrue(self.invoke_cli('thread', 'open', 'TASK-1', '--slot', self.slot)['recorded'])

    def test_absent_remote_parks_and_retires_at_recorded_base_via_cli(self):
        git, tracked, note = self.park_checkout(record_base=True)
        head = git('rev-parse', 'HEAD')
        original_ref = self.remote['ref']
        park = ('thread', 'parked', 'TASK-1', '--resume-note', 'resume')
        for remote, reason in (
            ({'databaseId': 123}, 'HEAD pushed'),
            ({'databaseId': 999, 'ref': None}, 'repository ID recorded at launch'),
            ({'databaseId': 123, 'ref': original_ref | {'target': {'oid': 'f' * 40}}}, 'HEAD pushed'),
        ):
            with (self.subTest(remote=remote),
                  patch.dict(self.github.return_value, {'data': {'repository': remote}})):
                self.invoke_cli(*park, error=reason)
        self.remote['ref'] = None
        with patch.dict(self.github.return_value, {'errors': [{'message': 'incomplete lookup'}]}):
            self.invoke_cli(*park, error='repository ID recorded at launch')
        with patch.dict(note, {'item_id': 'elsewhere'}):
            self.invoke_cli(*park, error='exact resume-note comment')
        tracked.write_text('dirty\n')
        self.invoke_cli(*park, error='clean tracked worktree')
        tracked.write_text('initial\n')
        self.assertNotIn('park', self.receipt())
        self.native.assert_not_called()
        self.assertEqual(lanelog.read_snapshot(self.c, self.slot).phase, 'STARTED')

        parked = self.invoke_cli(*park)
        self.assertEqual(parked['remote_branch_absent'], {
            'repo': 'owner/project', 'repo_id': 123, 'ref': 'refs/heads/task-1', 'base_head': head,
        })
        self.assertEqual(self.receipt()['park']['remote_branch_absent'], parked['remote_branch_absent'])
        self.assertIn('No remote branch: owner/project (ID 123) refs/heads/task-1', self.delivered[-1]['--body'])
        self.assertNotIn('WIP is pushed', parked['body'])
        self.assertEqual(lanelog.read_snapshot(self.c, self.slot).phase, 'PARKED')
        self.assertEqual(self.invoke_cli(*park), parked)
        self.assertEqual(len(self.delivered), 1)
        self.assertEqual(self.retire_via_cli()['phase'], 'FREE')
        self.assertEqual(lanelog.read_snapshot(self.c, self.slot).released_completion['base_head'], head)

    def assert_absent_remote_requires_push(self):
        self.remote['ref'] = None
        self.invoke_cli('thread', 'parked', 'TASK-1', '--resume-note', 'resume', error='HEAD pushed')
        self.assertEqual(lanelog.read_snapshot(self.c, self.slot).phase, 'STARTED')
        self.assertNotIn('park', self.receipt())
        self.native.assert_not_called()

    def test_absent_remote_refuses_without_recorded_base(self):
        self.park_checkout()
        self.assert_absent_remote_requires_push()

    def test_absent_remote_refuses_unique_local_commit(self):
        git, _, _ = self.park_checkout(record_base=True)
        git('commit', '--allow-empty', '-m', 'Unique local work')
        self.assert_absent_remote_requires_push()

    def test_cross_repo_note_cannot_park_only_the_pushed_fleet_checkout(self):
        _, _, note = self.park_checkout()
        for marker in ('GitHub WIP:', '  GitHub WIP:', '- github wip:', 'Inline GitHub WIP'):
            body = f'{note["body"]}\n{marker} owner/bot task-1-bot {"a" * 40}'
            with (self.subTest(marker=marker), patch.dict(note, {'body': body}),
                  self.assertRaisesRegex(ValueError, 'requires --repo-checkout')):
                self.park()
        self.assertEqual(lanelog.read_snapshot(self.c, self.slot).phase, 'STARTED')
        self.native.assert_not_called()

    def test_cross_repo_park_and_retire_via_cli_with_real_git(self):
        _, fleet_file, note = self.park_checkout()
        Path(self.slot, '.git', 'info', 'exclude').write_text('/state/\n/scratch_uuid.jsonl\n')
        fleet_local = Path(self.slot, 'keep')
        fleet_local.write_text('Fleet local file')
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        checkout, remote = scratch / 'bot', scratch / 'remote.git'
        checkout.mkdir()

        def git(*args):
            return subprocess.check_output(['git', *args], cwd=checkout, text=True,
                                           stderr=subprocess.PIPE).strip()

        git('init', '--bare', str(remote))
        branch, repo = 'task-1-bot-retry', 'owner/bot'
        git('init', '-b', branch)
        git('config', 'user.name', 'Fleet test')
        git('config', 'user.email', 'fleet-test@example.invalid')
        bot_file = checkout / 'tracked'
        bot_file.write_text('bot committed\n')
        git('add', 'tracked')
        git('commit', '-m', 'Bot WIP')
        git('push', str(remote), f'HEAD:refs/heads/{branch}')
        git('remote', 'add', 'origin', f'https://github.com/{repo}.git')
        (checkout / 'keep').write_text('Bot local file')

        def pin_note():
            head = git('rev-parse', 'HEAD')
            note['body'] = f'TASK-1 resume: Next-Action: Finish the bot retry\nGitHub WIP: {repo} {branch} {head}'
            return head

        pin_note()

        def github(c, *args):
            self.assertEqual((c['repo'], args[7:]), (repo, ('owner=owner', '-f', 'name=bot', '-f',
                                                            f'ref=refs/heads/{branch}')))
            pushed, _ = git('ls-remote', '--exit-code', '--refs', str(remote), f'refs/heads/{branch}').split()
            return {'data': {'repository': {'databaseId': 456, 'nameWithOwner': repo, 'ref': {
                'name': branch, 'prefix': 'refs/heads/', 'target': {'oid': pushed},
            }}}}

        self.github.side_effect = github

        invoke = self.invoke_cli
        park = ('thread', 'parked', 'TASK-1', '--resume-note', 'resume')
        cross = (*park, '--repo-checkout', str(checkout))
        pause = self.thread('result', body='Paused with the bot PR open.')
        invoke(*park, error='requires an unsettled canonical attempt')
        with patch.dict(self.c, {'lane_log': 'legacy'}):
            invoke(*cross, error='only in manual disposable log mode')
        with patch.dict(self.c, {'publication': {'mode': 'auto_merge'}}):
            invoke(*cross, error='requires manual publication')
        action, wip = note['body'].splitlines()
        for malformed in (action, f'{action}\n {wip}', f'{action}\n{wip}\n{wip}',
                          f'{action}\n{wip}\n- github wip missing branch'):
            with self.subTest(note=malformed), patch.dict(note, {'body': malformed}):
                invoke(*cross, error='GitHub WIP')
        name, attempt = lane_threads._read_attempt(self.c, self.lane)
        for override, error in (
            ({'question': {'message_id': 'pending'}}, 'pending decision'),
            ({'next_report': {'status': 'sending'}}, 'cannot replace a next report'),
            ({'result': {**attempt['result'], 'body': 'No-PR: completed'}}, 'pause without No-PR'),
        ):
            with self.subTest(override=override):
                state.write(self.c, name, attempt | override)
                invoke(*cross, error=error)
        state.write(self.c, name, attempt)
        git('remote', 'set-url', '--push', 'origin', 'https://github.com/owner/fork')
        invoke(*cross, error='matching GitHub fetch and sole push URLs')
        git('config', '--unset', 'remote.origin.pushurl')
        bot_file.write_text('bot dirty\n')
        invoke(*cross, error='cross-repo park requires a clean tracked worktree')
        bot_file.write_text('bot committed\n')
        fleet_file.write_text('Fleet dirty\n')
        invoke(*cross, error='park requires a clean tracked worktree')
        fleet_file.write_text('initial\n')
        git('commit', '--allow-empty', '-m', 'Another local commit')
        invoke(*cross, error='HEAD does not match the resume note')
        head = pin_note()
        invoke(*cross, error='HEAD pushed to the exact GitHub task branch')
        self.assertEqual(lanelog.read_snapshot(self.c, self.slot).phase, 'STARTED')
        self.assertNotIn('park', self.receipt())
        self.assertEqual(len(self.delivered), 1)  # Only the preceding pause result.

        git('push', str(remote), f'HEAD:refs/heads/{branch}')
        parked = invoke(*cross)
        self.assertEqual(parked['repo_checkout'], {
            'path': str(checkout), 'repo': repo, 'repo_id': 456, 'branch': branch, 'head': head,
            'untracked_count': 1, 'untracked_files': ['keep'],
        })
        self.assertEqual((parked['untracked_count'], parked['untracked_files']), (1, ['keep']))
        self.assertIn(f'GitHub WIP: {repo} {branch} {head}', self.delivered[-1]['--body'])
        self.assertEqual(self.receipt()['result']['message_id'], pause['message_id'])
        self.assertEqual(invoke(*cross), parked)
        invoke(*park, '--repo-checkout', str(scratch), error='different checkout')
        self.assertEqual(len(self.delivered), 2)

        self.assertEqual(self.retire_via_cli()['phase'], 'FREE')
        self.c['builder']['max'] = 1
        lanes = launcher._lane_admission(self.c, 'TASK-1', self.slot, resume_parked=True)
        self.assertEqual(lanes[self.slot].released_completion['branch'], 'task-1')
        self.assertEqual((fleet_local.read_text(), (checkout / 'keep').read_text()),
                         ('Fleet local file', 'Bot local file'))

    def retire_via_cli(self, *, pr=None):
        tree = {'id': 'tree', 'path': self.slot}
        pane = self.pane | {'tabId': 'tab', 'leafId': 'leaf'}
        handle, incarnation = pane['handle'], pane['incarnationId']
        process = {'pid': 24, 'start': '12', 'boot_id': 'boot', 'tty': '7', 'pgrp': '24'}
        with (patch.object(lane_retirement.sys, 'platform', 'linux'),
              patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': 'main'}),
              patch.object(lane_retirement.health, 'collect', side_effect=[
                  {'worktrees': [tree], 'panes': [{'path': self.slot, 'terminal': handle, 'incarnation_id': incarnation}]},
                  {'worktrees': [tree], 'panes': []},
              ]),
              patch.object(lane_retirement, '_idle', return_value={'process': process}),
              patch.object(lane_retirement, '_process_exited', return_value=True),
              patch.object(lane_retirement, 'orca', side_effect=[
                  {'terminal': pane},
                  {'send': {'handle': handle, 'accepted': True, 'prompt': {'processIncarnation': incarnation}}},
                  {'wait': {'handle': handle, 'condition': 'exit', 'satisfied': True, 'status': 'exited',
                            'exitCode': 0, 'exitCause': {'kind': 'exited', 'exitCode': 0}}},
                  {'terminal': pane | {'connected': False, 'writable': False}},
              ]) as native):
            result = self.invoke_cli('retire', '--slot', self.slot, '--launch', self.lane.launch_id,
                                     *(['--pr', str(pr)] if pr is not None else ()))
            self.assertIn(call(self.c, 'terminal', 'send', '--terminal', handle, '--text', '/exit', '--enter'),
                          native.call_args_list)
            return result

    def test_park_records_once_and_finishes_after_append_failure(self):
        git, _, _ = self.park_checkout()
        # Ignore the private test fixture files so the bound is observable.
        Path(self.slot, '.git', 'info', 'exclude').write_text('/state/\n/scratch_uuid.jsonl\n')
        for n in range(52):
            Path(self.slot, f'local-{n:02d}').write_text('keep me')
        with patch.object(lanelog._LockedLog, 'append', side_effect=OSError('interrupted append')):
            with self.assertRaisesRegex(OSError, 'interrupted append'):
                self.park()
        self.assertEqual(lanelog.read_snapshot(self.c, self.slot).phase, 'STARTED')
        self.assertIn('message-1', self.pad.call_args.args[-1])
        with (patch.object(lane_retirement.sys, 'platform', 'linux'),
              patch.dict('os.environ', {'ORCA_TERMINAL_HANDLE': self.c['coordinator']['terminal']}),
              patch.object(lane_retirement.health, 'collect') as inventory,
              self.assertRaisesRegex(ValueError, 'PARK in progress')):
            lane_retirement.retire(self.c, self.slot, self.lane.launch_id)
        inventory.assert_not_called()
        result = self.park()
        self.assertEqual(result['head'], git('rev-parse', 'HEAD'))
        self.assertEqual(result['untracked_count'], 52)
        self.assertEqual(result['untracked_files'], [f'local-{n:02d}' for n in range(50)])
        self.assertEqual(Path(self.slot, 'local-51').read_text(), 'keep me')
        self.assertEqual(lanelog.read_snapshot(self.c, self.slot).phase, 'PARKED')
        self.assertEqual(self.park(), result)
        self.assertEqual(len(self.delivered), 1)
        with self.assertRaisesRegex(ValueError, 'different resume note'):
            self.park('another-note')
        for command in ('ready', 'needs-next', 'result'):
            with self.subTest(command=command), self.assertRaisesRegex(ValueError, 'current primary'):
                self.thread(command, body='cannot replace park')

    def test_park_withholds_when_git_inspection_reports_an_error_with_exit_zero(self):
        self.park_checkout()
        from fleet import commands

        execute = commands._execute
        for match in ('status', 'fresh status', '--others'):
            def diagnostic(argv, *args, **kwargs):
                if (match == 'status' and argv[0] == 'git' and 'status' in argv
                        or match == 'fresh status' and argv[0] == 'env' and 'status' in argv
                        or match == '--others' and '--others' in argv):
                    text = kwargs.get('text', True)
                    error = 'work/file: Permission denied'
                    return subprocess.CompletedProcess(argv, 0, '' if text else b'',
                                                       error if text else error.encode())
                return execute(argv, *args, **kwargs)

            with (self.subTest(inspection=match),
                  patch.object(commands, '_execute', side_effect=diagnostic),
                  self.assertRaisesRegex(commands.CommandError, 'reported diagnostics on stderr')):
                self.park()
        self.assertEqual(lanelog.read_snapshot(self.c, self.slot).phase, 'STARTED')
        self.native.assert_not_called()

    def test_park_preserves_all_long_paths_but_bounds_escaped_receipt_inventory(self):
        self.park_checkout()
        Path(self.slot, '.git', 'info', 'exclude').write_text('/state/\n/scratch_uuid.jsonl\n')
        directory = Path(self.slot).joinpath('d' * 100, 'e' * 100)
        directory.mkdir(parents=True)
        for n in range(50):
            (directory / (f'{n:02d}-' + 'é' * 45)).write_text('keep me')
        result = self.park()
        files = result['untracked_files']
        self.assertEqual(result['untracked_count'], 50)
        self.assertGreater(len(files), 0)
        self.assertLess(len(files), 50)
        self.assertIn(f'50 total; listing {len(files)}', result['body'])
        listing = result['body'].split('):\n', 1)[1]
        self.assertLessEqual(len(listing.encode('ascii')), 8192)
        self.assertEqual(len(list(directory.iterdir())), 50)
        self.assertEqual(lanelog.read_snapshot(self.c, self.slot).phase, 'PARKED')

    def test_park_refuses_untrusted_note_dirty_hidden_gitlink_and_unpushed_wip(self):
        git, tracked, note = self.park_checkout()
        for change, reason in (
            ({'item_id': 'elsewhere'}, 'recorded Pad item'),
            ({'workspace_id': 'elsewhere'}, 'recorded Pad item'),
            ({'body': 'TASK-1 resume: Next-Action: <next step>'}, 'must start'),
            ({'created_at': datetime.fromtimestamp(self.lane.accepted_at + 59, timezone.utc).isoformat()},
             'at least 60 seconds'),
        ):
            with self.subTest(change=change), patch.dict(note, change), self.assertRaisesRegex(ValueError, reason):
                self.park()
        tracked.write_text('dirty\n')
        with self.assertRaisesRegex(ValueError, 'clean tracked worktree'):
            self.park()
        for flag in ('assume-unchanged', 'skip-worktree'):
            git('update-index', '--' + flag, 'tracked')
            with self.subTest(flag=flag), self.assertRaisesRegex(ValueError, 'assume-unchanged or skip-worktree'):
                self.park()
            git('update-index', '--no-' + flag, 'tracked')
        tracked.write_text('initial\n')
        git('update-index', '--add', '--cacheinfo', f'160000,{git("rev-parse", "HEAD")},submodule')
        with self.assertRaisesRegex(ValueError, 'does not support Git submodules'):
            self.park()
        git('update-index', '--force-remove', 'submodule')
        git('commit', '--allow-empty', '-m', 'Ahead')
        with self.assertRaisesRegex(ValueError, 'exact GitHub task branch'):
            self.park()
        self.assertEqual(lanelog.read_snapshot(self.c, self.slot).phase, 'STARTED')
        self.native.assert_not_called()

    def test_park_refuses_alternate_index_even_when_it_hides_staged_wip(self):
        git, tracked, _ = self.park_checkout()
        alternate = str(Path(self.slot, '.git', 'alternate-index'))
        Path(alternate).write_bytes(Path(self.slot, '.git', 'index').read_bytes())
        stamp = tracked.stat()
        tracked.write_text('staged!\n')
        git('add', 'tracked')
        tracked.write_text('initial\n')
        os.utime(tracked, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        with patch.dict(os.environ, {'GIT_INDEX_FILE': alternate}):
            self.assertEqual(git('status', '--porcelain', '--untracked-files=no'), '')
            with self.assertRaisesRegex(ValueError, 'unset GIT_INDEX_FILE'):
                self.park()
        self.assertIn('tracked', git('status', '--porcelain', '--untracked-files=no'))
        self.native.assert_not_called()

    def test_park_detects_same_size_edit_with_restored_mtime(self):
        git, tracked, _ = self.park_checkout()
        git('config', 'core.trustctime', 'false')
        git('config', 'core.checkStat', 'minimal')
        stamp = tracked.stat()
        tracked.write_text('changed\n')
        os.utime(tracked, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        with self.assertRaisesRegex(ValueError, 'clean tracked worktree'):
            self.park()
        self.native.assert_not_called()

    def test_park_detects_executable_mode_and_symlink_type_only_changes(self):
        git, tracked, _ = self.park_checkout()
        git('config', 'core.fileMode', 'false')
        git('config', 'core.symlinks', 'false')
        tracked.chmod(0o755)
        self.assertEqual(git('status', '--porcelain', '--untracked-files=no'), '')
        with self.assertRaisesRegex(ValueError, 'clean tracked worktree'):
            self.park()
        tracked.chmod(0o644)

        link = Path(self.slot, 'link')
        link.symlink_to('tracked')
        git('-c', 'core.symlinks=true', 'add', 'link')
        git('commit', '-m', 'Track a symlink')
        self.remote['ref']['target']['oid'] = git('rev-parse', 'HEAD')
        link.unlink()
        link.write_text('tracked')
        self.assertEqual(git('status', '--porcelain', '--untracked-files=no'), '')
        with self.assertRaisesRegex(ValueError, 'clean tracked worktree'):
            self.park()
        self.native.assert_not_called()

    def test_park_ignores_local_origin_and_requires_exact_github_repository_and_ref(self):
        git, _, _ = self.park_checkout()
        with patch.dict(self.remote, {'databaseId': 456}):
            with self.assertRaisesRegex(ValueError, 'GitHub repository ID'):
                self.park()
        with patch.dict(self.remote, {'ref': None}):
            with self.assertRaisesRegex(ValueError, 'exact GitHub task branch'):
                self.park()
        git('config', 'remote.origin.fetch', '+refs/heads/*:refs/remotes/origin/*')
        self.assertEqual(self.park()['head'], self.remote['ref']['target']['oid'])

    def test_park_refuses_sparse_checkout_even_if_excluded_files_are_present(self):
        git, _, _ = self.park_checkout()
        other = Path(self.slot, 'other')
        other.write_text('also tracked\n')
        git('add', 'other')
        git('commit', '-m', 'Track an excluded file')
        self.remote['ref']['target']['oid'] = git('rev-parse', 'HEAD')
        git('sparse-checkout', 'set', '--no-cone', '/tracked')
        other.write_text('also tracked\n')
        with self.assertRaisesRegex(ValueError, 'does not support sparse checkouts'):
            self.park()
        self.assertEqual(lanelog.read_snapshot(self.c, self.slot).phase, 'STARTED')
        self.native.assert_not_called()

    def test_unknown_park_send_fences_retries_and_other_results(self):
        self.park_checkout()

        def lost(*a, before_submit):
            self.send(*a, before_submit=before_submit)
            raise mailbox.MailboxError('timeout')

        self.native.side_effect = lost
        with self.assertRaisesRegex(ValueError, 'outcome unknown'):
            self.park()
        with self.assertRaisesRegex(ValueError, 'ambiguous native send'):
            self.park()
        with self.assertRaisesRegex(ValueError, 'PARK report in progress'):
            self.thread('result', body='do not replace')
        with (patch.object(lane_retirement.sys, 'platform', 'linux'),
              patch.dict('os.environ', {'ORCA_TERMINAL_HANDLE': self.c['coordinator']['terminal']}),
              patch.object(lane_retirement.health, 'collect') as inventory,
              self.assertRaisesRegex(ValueError, 'PARK in progress')):
            lane_retirement.retire(self.c, self.slot, self.lane.launch_id)
        inventory.assert_not_called()
        self.assertEqual(lanelog.read_snapshot(self.c, self.slot).phase, 'STARTED')
        self.assertEqual(len(self.delivered), 1)

    def answer_oid_probe(self, question):
        reply = {'id': 'msg_probe_answer', 'thread_id': question['thread_id'], 'body': 'Proceed',
                 'from_handle': 'main', 'to_handle': 'pane', 'type': 'status',
                 'run_id': self.c['coordinator']['run'], 'subject': 'Re: ' + question['subject']}
        self.native.side_effect = [{'messages': [reply], 'count': 1}]
        self.assertEqual(self.thread('wait', timeout=1)['reply'], reply)
        self.native.side_effect = self.send

    def test_cli_sends_unknown_object_note_once_per_body(self):
        subprocess.run(['git', 'init', '-q', self.slot], check=True)
        subprocess.run(['git', '-c', 'user.name=Fleet Test', '-c', 'user.email=test@example.com',
                        'commit', '-q', '--allow-empty', '-m', 'known'], cwd=self.slot, check=True)
        known = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=self.slot, text=True).strip()
        blob = subprocess.check_output(['git', 'hash-object', '-w', '--stdin'], input='object not a commit',
                                       cwd=self.slot, text=True).strip()
        unknown = '1234567890abcdef1234567890abcdef12345678'
        self.thread('open')
        self.branch.return_value = known + '\n'
        body = (f'Known: {known} {blob}\nUnknown: {unknown} ({unknown})\nShort: {unknown[:10]}\n'
                f'Uppercase: {unknown.upper()}\nLong: {unknown}{"a" * 24}\n')
        wire = body + ("Fleet: not found in the lane's repository or on GitHub (owner/project): "
                       "1234567890abcdef1234567890abcdef12345678")
        stderr = ("Fleet: not found in the lane's repository or on GitHub (owner/project): "
                  "1234567890abcdef1234567890abcdef12345678\n"
                  'Copy the value from the command that reads it, or name the repository it belongs to.\n')
        for command, args in (
            ('question', ('--body', body)),
            ('report', ('--kind', 'ci_failed', '--pr', '42', '--head', known, body)),
            ('result', ('--body', body)),
        ):
            with self.subTest(command=command):
                with (patch.object(subprocess, 'run', wraps=subprocess.run) as git,
                      patch.object(lane_threads.threads, 'gh', side_effect=commands.GhError(
                          'commits', 422, 'gh: No commit found for SHA: ' + unknown)) as gh):
                    receipt = self.invoke_cli('thread', command, 'TASK-1', *args, expected_stderr=stderr)
                gh.assert_called_once_with(
                    self.c, 'api',
                    'https://api.github.com/repos/owner/project/commits/1234567890abcdef1234567890abcdef12345678')
                self.assertEqual(self.delivered[-1]['--body'], wire)
                batch, = git.call_args_list
                self.assertIn('--batch-check', batch.args[0])
                self.assertCountEqual(batch.kwargs['input'].splitlines(), [known, blob, unknown])
                if command != 'result':
                    self.answer_oid_probe(receipt)

    def test_cli_sends_original_body_for_known_object_or_git_failure(self):
        subprocess.run(['git', 'init', '-q', self.slot], check=True)
        known = subprocess.check_output(['git', 'hash-object', '-w', '--stdin'], input='known',
                                        cwd=self.slot, text=True).strip()
        other = Path(self.slot) / 'foreign'
        subprocess.run(['git', 'init', '-q', str(other)], check=True)
        self.thread('open')
        body = f'Known: {known}'
        with (patch.dict(os.environ, {'GIT_DIR': str(other / '.git')}),
              patch.object(lane_threads.threads, 'gh') as gh):
            question = self.invoke_cli('thread', 'question', 'TASK-1', '--body', body, expected_stderr='')
        gh.assert_not_called()
        self.assertEqual(self.delivered[-1]['--body'], body)
        self.answer_oid_probe(question)

        body = 'Git unavailable: 1234567890abcdef1234567890abcdef12345678'
        subprocess.run(['git', 'config', 'core.repositoryformatversion', '999'], cwd=self.slot, check=True)
        with patch.object(subprocess, 'run', wraps=subprocess.run) as git:
            self.invoke_cli('thread', 'result', 'TASK-1', '--body', body, expected_stderr='')
        git.assert_called_once()
        self.assertEqual(self.delivered[-1]['--body'], body)

    def test_question_keeps_unknown_or_github_known_values_silent(self):
        subprocess.run(['git', 'init', '-q', self.slot], check=True)
        self.thread('open')
        oid = '1234567890abcdef1234567890abcdef12345678'
        body = f'Evidence: {oid}'
        for label, status, response, stderr in (
            ('found', 200, '{"sha":"' + oid + '"}', ''),
            ('network', None, '', 'gh: dial tcp: network unreachable'),
            ('rate limit', 429, '{"message":"rate limit exceeded"}', ''),
            ('server', 503, '{"message":"unavailable"}', ''),
            ('other 422', 422, '{"message":"Validation Failed"}', 'gh: Validation Failed (HTTP 422)'),
            ('unreadable repository', 404, '{"message":"Not Found"}', 'gh: Not Found (HTTP 404)'),
        ):
            with self.subTest(label=label):
                stdout = f'HTTP/2 {status}\r\n\r\n{response}' if status else ''
                completed = subprocess.CompletedProcess([], int(status != 200), stdout, stderr)
                with patch.object(commands, '_execute', return_value=completed) as execute:
                    receipt = self.invoke_cli('thread', 'question', 'TASK-1', '--body', body, expected_stderr='')
                if status == 404:
                    self.assertEqual([attempt.args[0][-1] for attempt in execute.call_args_list], [
                        'https://api.github.com/repos/owner/project/commits/1234567890abcdef1234567890abcdef12345678',
                        'https://api.github.com/repos/owner/project/commits?per_page=1',
                    ])
                else:
                    execute.assert_called_once()
                self.assertEqual(self.delivered[-1]['--body'], body)
                self.answer_oid_probe(receipt)

    def test_question_names_only_confirmed_missing_values(self):
        subprocess.run(['git', 'init', '-q', self.slot], check=True)
        local = subprocess.check_output(['git', 'hash-object', '-w', '--stdin'], input='local',
                                        cwd=self.slot, text=True).strip()
        remote = 'd307e0c9988e20d18c2da8d5c4ca07c1bc3e340b'
        missing = '1234567890abcdef1234567890abcdef12345678'
        body = f'Evidence: {remote} {local} {missing}'
        note = ("Fleet: not found in the lane's repository or on GitHub (owner/project): "
                "1234567890abcdef1234567890abcdef12345678")
        self.thread('open')
        with patch.object(lane_threads.threads, 'gh', side_effect=[
                {'sha': remote}, commands.GhError('commits', 404), []]) as gh:
            self.invoke_cli('thread', 'question', 'TASK-1', '--body', body, expected_stderr=(
                note + '\nCopy the value from the command that reads it, or name the repository it belongs to.\n'))
        self.assertEqual(gh.call_args_list, [
            call(self.c, 'api', 'https://api.github.com/repos/owner/project/commits/' + remote),
            call(self.c, 'api', 'https://api.github.com/repos/owner/project/commits/' + missing),
            call(self.c, 'api', 'https://api.github.com/repos/owner/project/commits?per_page=1'),
        ])
        self.assertEqual(self.delivered[-1]['--body'], body + '\n' + note)

    def test_question_does_not_wait_for_hung_gh(self):
        subprocess.run(['git', 'init', '-q', self.slot], check=True)
        gh = Path(self.slot) / 'gh'
        gh.write_text('#!/bin/sh\nprintf "%s\\n" "$5" >> requests\nexec sleep 20\n')
        gh.chmod(0o700)
        self.thread('open')
        body = 'Evidence: 1234567890abcdef1234567890abcdef12345678 d307e0c9988e20d18c2da8d5c4ca07c1bc3e340b'
        with (patch.dict(os.environ, {'PATH': f'{self.slot}:{os.environ["PATH"]}'}),
              patch.object(lane_threads.threads, '_OBJECT_LOOKUP_SECONDS', 0.5)):
            started = time.monotonic()
            self.invoke_cli('thread', 'question', 'TASK-1', '--body', body, expected_stderr='')
            self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(self.delivered[-1]['--body'], body)
        self.assertEqual((gh.parent / 'requests').read_text(),
                         'https://api.github.com/repos/owner/project/commits/1234567890abcdef1234567890abcdef12345678\n')

    def test_result_notes_at_most_ten_and_recovers_the_exact_native_body(self):
        subprocess.run(['git', 'init', '-q', self.slot], check=True)
        values = [f'{n + 100:040x}' for n in range(12)]
        body = 'Report: ' + ' '.join(values)
        wire = body + (
            "\nFleet: not found in the lane's repository or on GitHub (owner/project): "
            "0000000000000000000000000000000000000064, 0000000000000000000000000000000000000065, "
            "0000000000000000000000000000000000000066, 0000000000000000000000000000000000000067, "
            "0000000000000000000000000000000000000068, 0000000000000000000000000000000000000069, "
            "000000000000000000000000000000000000006a, 000000000000000000000000000000000000006b, "
            "000000000000000000000000000000000000006c, 000000000000000000000000000000000000006d"
        )
        self.thread('open')
        with (redirect_stderr(StringIO()) as stderr,
              patch.object(lane_threads.threads, 'gh', side_effect=[
                  commands.GhError('commits', 404), [], *[commands.GhError('commits', 404)] * 9]) as gh):
            self.cut_off_send(lambda: self.thread('result', body=body))
        endpoints = [f'https://api.github.com/repos/owner/project/commits/{oid}' for oid in values[:10]]
        endpoints.insert(1, 'https://api.github.com/repos/owner/project/commits?per_page=1')
        self.assertEqual(gh.call_args_list, [call(self.c, 'api', endpoint) for endpoint in endpoints])
        self.assertEqual(stderr.getvalue(), wire.removeprefix(body + '\n')
                         + '\nCopy the value from the command that reads it, or name the repository it belongs to.\n')
        self.run_history(dict(self.native_history_row(), body=wire))
        with patch.object(lane_threads, '_sender_stopped'):
            self.assertEqual(self.reconcile_result()['message_id'], 'msg_original')
        self.native.side_effect = AssertionError('settled result must not resend')
        with redirect_stderr(StringIO()) as stderr:
            self.assertTrue(self.thread('result', body=body)['settled'])
        self.assertEqual(stderr.getvalue(), '')

    def test_question_fences_settlement_and_uses_only_exact_nonconsuming_reply(self):
        self.thread('open')
        q = self.thread('question', body='Change scope?', subject=None)
        with self.assertRaisesRegex(ValueError, 'pending decision'):
            self.thread('result', body='done')
        with self.assertRaisesRegex(ValueError, 'pending decision'):
            self.park()
        reply = {'id': 'msg_right', 'thread_id': q['thread_id'], 'body': 'Proceed',
                 'from_handle': 'main', 'to_handle': 'pane', 'type': 'status',
                 'run_id': self.c['coordinator']['run'], 'subject': 'Re: ' + q['subject']}
        messages = [
            dict(reply, id='msg_old', thread_id='prior'),
            dict(reply, id='msg_other', from_handle='other'),
            dict(reply, id='msg_status', thread_id='prior', subject='Scope update', body=reply['body']),
            dict(reply, id='msg_wrong_run', run_id='other-run'),
        ]

        def inbox(c, *args, **kwargs):
            self.assertEqual(args, ('inbox', '--terminal', 'pane', '--limit', '1000'))
            with lanelog.locked(c, self.slot, existing=True):
                pass  # The blocking native read does not own the lane lease.
            return {'messages': messages, 'count': len(messages)}

        self.native.side_effect = inbox
        with (patch.object(lane_threads.time, 'monotonic', return_value=0) as clock,
              patch.object(lane_threads.time, 'sleep', side_effect=lambda _: setattr(clock, 'return_value', 1)),
              patch('fleet.config.load', return_value=self.c),
              patch.object(sys, 'argv', ['fleet', 'thread', 'wait', 'TASK-1', '--timeout', '1']),
              redirect_stdout(StringIO()) as out):
            self.assertEqual(cli.main(), 3)
        timed_out = json.loads(out.getvalue())
        self.assertEqual(timed_out['event'], 'timeout')
        self.assertEqual(timed_out['question'], q['message_id'])
        self.assertEqual(timed_out['messages'], messages)
        self.assertIn(f'orchestration reply --id {q["message_id"]}', timed_out.get('notice', ''))
        self.assertNotIn('reply', self.receipt()['question'])
        with self.assertRaisesRegex(ValueError, 'pending decision'):
            self.thread('result', body='done')
        messages.append(reply)
        self.pad.side_effect = OSError('Pad unavailable after native reply')
        with self.assertRaisesRegex(OSError, 'Pad unavailable'):
            self.thread('wait', timeout=1)
        self.assertEqual(self.receipt()['question']['reply'], reply)
        self.pad.side_effect = None
        messages.pop()  # The cached reply has aged out of native history.
        with patch.object(lane_threads, 'json_run', return_value=[]):
            self.assertEqual(self.thread('wait', timeout=1)['reply'], reply)
        self.native.side_effect = self.send
        other = self.thread('question', body='Next decision?', subject=None)
        self.assertNotEqual(other['thread_id'], q['thread_id'])
        self.assertEqual(len(self.delivered), 2)

    def test_pending_report_is_not_sent_again_until_its_reply_is_recorded(self):
        self.thread('open')
        head = 'd' * 40
        self.branch.return_value = head + '\n'
        earlier = self.thread('report', kind='review_request', pr=42, head=head, text='Review please')
        reply = {'id': 'msg_right', 'thread_id': earlier['thread_id'], 'body': 'Proceed',
                 'from_handle': 'main', 'to_handle': 'pane', 'type': 'status',
                 'run_id': self.c['coordinator']['run'], 'subject': 'Re: ' + earlier['subject'],
                 'created_at': '2026-12-17T16:29:48Z', 'sequence': 2}
        messages = [dict(reply, id='msg_other', thread_id='prior', sequence=4),
                    dict(reply, id='msg_other_sender', from_handle='other', sequence=3)]
        reads = []

        def native(c, command, *args, **kwargs):
            if command == 'inbox':
                reads.append(args)
                return {'messages': messages, 'count': len(messages)}
            self.assertTrue(self.receipt()['question']['reply_recorded'])
            self.assertIn('Reply: msg_right\n', self.pad.call_args.args[-1])
            return self.send(c, command, *args, **kwargs)

        self.native.side_effect = native
        argv = ['fleet', 'thread', 'question', 'TASK-1', '--body', 'Change scope?']
        with (patch('fleet.config.load', return_value=self.c), patch.object(sys, 'argv', argv),
              redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err):
            self.assertEqual(cli.main(), 2)
        self.assertEqual(out.getvalue(), '')
        self.assertIn(f'orchestration reply --id {earlier["message_id"]}', err.getvalue())
        self.assertTrue(err.getvalue().startswith(
            f'not sent: Question {earlier["message_id"]} ({earlier["subject"]!r})'))
        self.assertIn('fleet thread wait TASK-1', err.getvalue())
        self.assertEqual(len(self.delivered), 1)
        self.assertEqual(reads, [('--terminal', 'pane', '--limit', '1000')])
        messages.extend([reply, dict(reply, id='msg_older', sequence=1)])
        followup = self.thread('question', body='Change scope?', subject=None)
        self.assertEqual(len(self.delivered), 2)
        self.assertEqual(len(reads), 2)
        self.assertNotEqual(followup['thread_id'], earlier['thread_id'])
        self.assertTrue(followup['sent'])
        self.assertEqual(followup['previous_answer'], {
            'question': earlier['message_id'], 'question_subject': earlier['subject'], 'reply': reply})

    def test_question_and_report_name_earlier_question_when_liveness_cannot_be_proved(self):
        self.thread('open')
        earlier = self.thread('question', body='Change scope?', subject='Scope')
        self.native.reset_mock()
        self.lease.return_value = {'held': [], 'unknown': []}
        expected = (f'not sent: earlier question {earlier["message_id"]} ({earlier["subject"]!r}) '
                    f'on {earlier["thread_id"]}: could not verify builder liveness')
        self.invoke_cli('thread', 'question', 'TASK-1', '--body', 'More?', error=expected)
        self.invoke_cli('thread', 'report', 'TASK-1', '--kind', 'release_ready', '--pr', '42',
                        '--head', 'a' * 40, 'Release?', error=expected)
        self.native.assert_not_called()

    def test_question_refuses_unreadable_or_incomplete_history_and_failed_recording(self):
        self.thread('open')
        earlier = self.thread('question', body='Change scope?', subject='Scope')
        reply = {'id': 'msg_right', 'thread_id': earlier['thread_id'], 'body': 'Proceed',
                 'from_handle': 'main', 'to_handle': 'pane', 'type': 'status',
                 'run_id': self.c['coordinator']['run'], 'subject': 'Re: Scope'}

        def report():
            head = 'd' * 40
            self.branch.return_value = head + '\n'
            return self.thread('report', kind='review_request', pr=42, head=head, text='Review please')

        for history in (mailbox.MailboxError('orca_unavailable'),
                        {'messages': [reply], 'count': 2},
                        {'messages': [reply], 'count': 1, 'truncated': True},
                        {'messages': [reply] * 1000, 'count': 1000}):
            with self.subTest(history_type=type(history).__name__):
                self.native.reset_mock()
                self.native.side_effect = [history]
                with self.assertRaisesRegex(ValueError, '^not sent: .*could not read complete terminal history'):
                    report()
                self.native.assert_called_once()
                self.assertNotIn('reply', self.receipt()['question'])

        self.native.side_effect = [{'messages': [reply], 'count': 1}]
        self.pad.side_effect = OSError('Pad write unavailable')
        with self.assertRaisesRegex(ValueError, '^not sent: .*could not record the earlier answer'):
            report()
        self.assertEqual(len(self.delivered), 1)
        self.assertEqual(self.receipt()['question']['reply'], reply)
        self.assertFalse(self.receipt()['question'].get('reply_recorded', False))

    def test_wait_records_native_reply_to_prefixed_subject_and_allows_settlement(self):
        self.thread('open')
        subject = 'Re: Churn: Matter-page Start feedback (5b)'
        q = self.thread('question', body='Change scope?', subject=subject)
        reply = {'id': 'msg_right', 'thread_id': q['thread_id'], 'body': 'Proceed',
                 'from_handle': 'main', 'to_handle': 'pane', 'type': 'status',
                 'run_id': self.c['coordinator']['run'], 'subject': subject, 'sequence': 1}
        wrong = dict(reply, id='msg_wrong', subject='Re: ' + subject, sequence=2)
        self.native.side_effect = None
        self.native.return_value = {'messages': [reply, wrong], 'count': 2}

        with (patch('fleet.config.load', return_value=self.c),
              patch.object(sys, 'argv', ['fleet', 'thread', 'wait', 'TASK-1', '--timeout', '1']),
              redirect_stdout(StringIO()) as out):
            self.assertEqual(cli.main(), 0)
        fresh = json.loads(out.getvalue())
        self.assertEqual(fresh['question'], q['message_id'])
        self.assertEqual(fresh['question_subject'], subject)
        self.assertEqual(fresh['reply'], reply)
        self.assertEqual(fresh['messages'], [reply, wrong])
        self.assertNotIn('notice', fresh)
        self.assertIs(fresh['reply_already_recorded'], False)
        self.assertIn('Reply: msg_right\n', self.pad.call_args.args[-1])
        self.native.reset_mock()
        replay = self.thread('wait', timeout=1)
        self.assertEqual(replay['question'], q['message_id'])
        self.assertEqual(replay['question_subject'], subject)
        self.assertEqual(replay['reply'], reply)
        self.assertNotIn('notice', replay)
        self.assertIs(replay['reply_already_recorded'], True)
        self.native.assert_not_called()
        self.native.side_effect = self.send
        self.assertTrue(self.thread('result', body='done')['settled'])

    def test_retry_records_fresh_authorized_reply_instead_of_unrecorded_cache(self):
        self.thread('open')
        q = self.thread('question', body='Change scope?', subject=None)
        old = {'id': 'msg_old', 'thread_id': q['thread_id'], 'body': 'Proceed',
               'from_handle': 'main', 'to_handle': 'pane', 'type': 'status',
               'run_id': self.c['coordinator']['run'], 'subject': 'Re: ' + q['subject'],
               'created_at': '2026-12-17T16:29:48Z', 'sequence': 117340}
        fresh = dict(old, id='msg_fresh', body='Hold', sequence=117341)
        messages = [old]
        self.native.side_effect = lambda *a, **k: {'messages': messages[:], 'count': len(messages)}
        self.pad.reset_mock()
        self.pad.side_effect = OSError('Pad unavailable after native reply')
        with self.assertRaisesRegex(OSError, 'Pad unavailable'):
            self.thread('wait', timeout=1)
        self.assertIn('Reply: msg_old\n', self.pad.call_args.args[-1])

        messages.extend([fresh, dict(fresh, id='msg_other', from_handle='other', sequence=117342)])
        self.pad.side_effect = None
        with (patch.object(lane_threads, 'json_run', return_value=[]),
              patch('fleet.config.load', return_value=self.c),
              patch.object(sys, 'argv', ['fleet', 'thread', 'wait', 'TASK-1', '--timeout', '1']),
              redirect_stdout(StringIO()) as out):
            self.assertEqual(cli.main(), 0)
        self.assertEqual(json.loads(out.getvalue())['reply'], fresh)
        self.assertIn('Reply: msg_fresh\n', self.pad.call_args.args[-1])
        self.assertTrue(self.pad.call_args.args[-1].endswith('Decision: Hold'))

    def test_retry_recovers_a_committed_pad_decision_without_recording_a_correction(self):
        self.thread('open')
        q = self.thread('question', body='Change scope?', subject=None)
        old = {'id': 'msg_old', 'thread_id': q['thread_id'], 'body': 'Proceed',
               'from_handle': 'main', 'to_handle': 'pane', 'type': 'status',
               'run_id': self.c['coordinator']['run'], 'subject': 'Re: ' + q['subject'],
               'created_at': '2026-12-17T16:29:48Z', 'sequence': 117340}
        self.native.side_effect = None
        self.native.return_value = {'messages': [old], 'count': 1}
        self.pad.side_effect = OSError('Pad response lost')
        with self.assertRaisesRegex(OSError, 'Pad response lost'):
            self.thread('wait', timeout=1)
        committed = self.pad.call_args.args[-1]
        self.pad.reset_mock(side_effect=True)
        self.native.reset_mock()
        fresh = dict(old, id='msg_fresh', body='Hold', sequence=117341)
        self.native.return_value = {'messages': [fresh, old], 'count': 2}

        def read_pad(argv, *args, **kwargs):
            if argv[0] != 'pad':
                return self.lease.return_value
            raise OSError('cannot check Pad')

        with patch.object(lane_threads, 'json_run', side_effect=read_pad):
            with self.assertRaisesRegex(OSError, 'cannot check Pad'):
                self.thread('wait', timeout=1)
        self.pad.assert_not_called()
        with self.assertRaisesRegex(ValueError, 'pending decision'):
            self.thread('result', body='done')

        with patch.object(lane_threads, 'json_run', side_effect=lambda argv, *a, **k:
                          [{'body': committed}] if argv[0] == 'pad' else self.lease.return_value):
            self.assertEqual(self.thread('wait', timeout=1)['reply'], old)
        self.assertEqual(self.thread('wait', timeout=1)['reply'], old)
        self.pad.assert_not_called()
        self.native.assert_not_called()

    def test_overlapping_wait_recovers_same_reply_write_with_lost_response(self):
        self.check_overlapping_wait(use_baseline_writer=False)

    def test_overlapping_pre_upgrade_wait_recovers_its_committed_reply(self):
        self.check_overlapping_wait(use_baseline_writer=True)

    def check_overlapping_wait(self, *, use_baseline_writer):
        self.thread('open')
        q = self.thread('question', body='Change scope?', subject=None)
        old = {'id': 'msg_old', 'thread_id': q['thread_id'], 'body': 'Proceed',
               'from_handle': 'main', 'to_handle': 'pane', 'type': 'status',
               'run_id': self.c['coordinator']['run'], 'subject': 'Re: ' + q['subject'],
               'created_at': '2026-12-17T16:29:48Z', 'sequence': 117340}
        fresh = dict(old, id='msg_fresh', body='Hold', sequence=117341)
        self.native.side_effect = None
        self.native.return_value = {'messages': [old], 'count': 1}
        self.pad.side_effect = OSError('Pad unavailable')
        with self.assertRaisesRegex(OSError, 'Pad unavailable'):
            self.thread('wait', timeout=1)

        comments = []

        def pad_write(c, ref, body, **kwargs):
            comments.append({'body': body})
            if len(comments) == 1:
                raise OSError('Pad response lost')

        attempted = self.pad.call_args.args[-1]

        def inbox(*args, **kwargs):
            self.native.side_effect = None
            with self.assertRaisesRegex(OSError, 'Pad response lost'):
                if use_baseline_writer:
                    # Pre-upgrade wait wrote the cached ruling under the lease
                    # without changing its local receipt before the Pad call.
                    with lanelog.locked(self.c, self.slot, existing=True):
                        self.pad(self.c, 'TASK-1', attempted)
                else:
                    self.thread('wait', timeout=1)
            return {'messages': [fresh, old], 'count': 2}

        self.pad.side_effect = pad_write
        self.native.side_effect = inbox
        with patch.object(lane_threads, 'json_run', side_effect=lambda argv, *a, **k:
                          comments[:] if argv[0] == 'pad' else self.lease.return_value):
            decision = self.thread('wait', timeout=1)
        self.assertEqual(decision['reply'], old)
        comment, = comments
        self.assertTrue(comment['body'].endswith('Decision: Proceed'))

    def test_late_reply_under_slot_contention_returns_timeout_and_can_be_retried(self):
        self.thread('open')
        q = self.thread('question', body='Change scope?', subject=None)
        reply = {'id': 'msg_right', 'thread_id': q['thread_id'], 'body': 'Proceed',
                 'from_handle': 'main', 'to_handle': 'pane', 'type': 'status',
                 'run_id': self.c['coordinator']['run'], 'subject': 'Re: ' + q['subject']}
        now = 0

        def advance(seconds):
            nonlocal now
            now += seconds

        with ExitStack() as held:
            def inbox(*args, **kwargs):
                held.enter_context(lanelog.locked(self.c, self.slot, existing=True))
                advance(0.9)
                return {'messages': [reply], 'count': 1}

            self.native.side_effect = inbox
            with (patch.object(lane_threads.time, 'monotonic', side_effect=lambda: now),
                  patch.object(lane_threads.time, 'sleep', side_effect=advance)):
                timed_out = self.thread('wait', timeout=1)
                self.assertEqual(timed_out['event'], 'timeout')
                self.assertNotIn('notice', timed_out)
                self.assertLessEqual(now, 1)
        self.assertNotIn('reply', self.receipt()['question'])
        self.native.side_effect = None
        self.native.return_value = {'messages': [reply], 'count': 1}
        self.assertEqual(self.thread('wait', timeout=1)['reply'], reply)

    def test_wait_rejects_reply_observed_before_lane_transition(self):
        self.thread('open')
        q = self.thread('question', body='Change scope?', subject=None)
        reply = {'id': 'msg_right', 'thread_id': q['thread_id'], 'body': 'Proceed',
                 'from_handle': 'main', 'to_handle': 'pane', 'type': 'status',
                 'run_id': self.c['coordinator']['run'], 'subject': 'Re: ' + q['subject']}

        def inbox(*args, **kwargs):
            with lanelog.locked(self.c, self.slot, existing=True) as log:
                log.append('retire_intent', {'launch_id': self.lane.launch_id, 'intent': {
                    'mode': 'exit', 'slot': self.lane.slot, 'session_id': self.lane.session_id,
                    'terminal': self.lane.terminal, 'incarnation': self.lane.incarnation,
                }}, expected_seq=self.lane.seq)
            return {'messages': [reply], 'count': 1}

        self.native.side_effect = inbox
        with self.assertRaisesRegex(ValueError, 'exact current primary journal launch'):
            self.thread('wait', timeout=1)
        self.assertNotIn('reply', self.receipt()['question'])

    def test_unknown_question_send_refuses_retry_wait_and_park(self):
        self.thread('open')

        def lose_reply(*args, before_submit):
            before_submit()
            raise mailbox.MailboxError('timeout')

        self.native.side_effect = lose_reply
        with self.assertRaisesRegex(ValueError, 'outcome unknown'):
            self.thread('question', body='Change scope?', subject=None)
        self.native.reset_mock()
        with self.assertRaisesRegex(ValueError, 'never resend'):
            self.thread('question', body='Change scope?', subject=None)
        with self.assertRaisesRegex(ValueError, 'never resend'):
            self.thread('wait', timeout=1)
        with self.assertRaisesRegex(ValueError, 'pending decision'):
            self.park()
        self.native.assert_not_called()

    def test_typed_report_checks_head_and_uses_decision_subthread(self):
        self.thread('open')
        full_sha = 'd' * 40
        options = dict(kind='release_ready', pr=42, head=full_sha, text='Gate evidence')
        with self.assertRaisesRegex(ValueError, 'differs from current task slot HEAD'):
            self.thread('report', **options)
        self.native.assert_not_called()
        self.branch.return_value = full_sha + '\n'
        report = self.thread('report', **options)
        self.assertEqual(json.loads(self.delivered[0]['--payload']),
                         {'fleet_report': {'ref': 'TASK-1', 'kind': 'release_ready', 'pr': 42, 'head': full_sha}})
        self.assertEqual(report['thread_id'], self.delivered[0]['--thread-id'])

    def test_typed_report_refuses_tracked_changes_except_ci_failed(self):
        self.thread('open')
        full_sha = 'd' * 40
        self.branch.return_value = full_sha + '\n'
        receipt_path = next(Path(self.c['_state']).glob('slot-*-thread-*.json'))
        before = receipt_path.read_text()
        for kind in ('release_ready', 'review_request', 'result'):
            with self.subTest(kind=kind), patch.object(
                    lane_threads, '_inspect_git', return_value=' M tracked.txt\n'):
                with self.assertRaisesRegex(ValueError, r'tracked\.txt.*commit and push.*restore them'):
                    self.thread('report', kind=kind, pr=42, head=full_sha, text='Gate evidence')
            self.assertEqual(receipt_path.read_text(), before)
        with patch.object(lane_threads, '_inspect_git', return_value='M  staged.txt\n'):
            self.thread('report', kind='ci_failed', pr=42, head=full_sha, text='CI failed during fix')
        self.assertEqual(len(self.delivered), 1)

    def test_typed_report_notes_untracked_and_shortens_file_lists(self):
        self.thread('open')
        full_sha = 'd' * 40
        self.branch.return_value = full_sha + '\n'
        stderr = StringIO()
        with redirect_stderr(stderr), patch.object(
                lane_threads, '_inspect_git', side_effect=['', '?? new.txt\n']):
            self.thread('report', kind='release_ready', pr=42, head=full_sha, text='Gate evidence')
        self.assertIn('untracked files: new.txt', stderr.getvalue())
        self.assertEqual(len(self.delivered), 1)

        names = [f' M file-{index}.txt' for index in range(12)]
        with patch.object(lane_threads, '_inspect_git', return_value='\n'.join(names) + '\n'):
            with self.assertRaisesRegex(ValueError, r'file-0\.txt.*file-9\.txt.*and 2 more'):
                self.thread('report', kind='review_request', pr=42, head=full_sha, text='Review')

    def test_report_checkout_state_uses_authoritative_git_status(self):
        with patch.object(lane_threads, 'run', side_effect=run):
            with tempfile.TemporaryDirectory() as temp:
                repo = Path(temp)
                subprocess.run(['git', 'init', '-q', str(repo)], check=True)
                subprocess.run(['git', '-C', str(repo), 'config', 'user.email', 'test@example.com'], check=True)
                subprocess.run(['git', '-C', str(repo), 'config', 'user.name', 'Test'], check=True)
                (repo / 'tracked.txt').write_text('base\n')
                (repo / '.gitignore').write_text('ignored.txt\n')
                subprocess.run(['git', '-C', str(repo), 'add', '.'], check=True)
                subprocess.run(['git', '-C', str(repo), 'commit', '-qm', 'base'], check=True)

                (repo / 'tracked.txt').write_text('unstaged\n')
                with self.assertRaisesRegex(ValueError, 'tracked.txt'):
                    lane_threads._report_checkout_state(str(repo))
                subprocess.run(['git', '-C', str(repo), 'restore', 'tracked.txt'], check=True)

                (repo / 'tracked.txt').write_text('staged\n')
                subprocess.run(['git', '-C', str(repo), 'add', 'tracked.txt'], check=True)
                with self.assertRaisesRegex(ValueError, 'tracked.txt'):
                    lane_threads._report_checkout_state(str(repo))
                subprocess.run(['git', '-C', str(repo), 'reset', '-q', '--hard', 'HEAD'], check=True)

                stderr = StringIO()
                (repo / 'new.txt').write_text('new\n')
                with redirect_stderr(stderr):
                    lane_threads._report_checkout_state(str(repo))
                self.assertIn('new.txt', stderr.getvalue())

                stderr = StringIO()
                (repo / 'ignored.txt').write_text('ignored\n')
                with redirect_stderr(stderr):
                    lane_threads._report_checkout_state(str(repo))
                self.assertNotIn('ignored.txt', stderr.getvalue())

                with patch.dict(os.environ, {'GIT_INDEX_FILE': str(repo / '.git' / 'alternate-index')}):
                    with self.assertRaisesRegex(ValueError, 'GIT_INDEX_FILE'):
                        lane_threads._report_checkout_state(str(repo))

    def test_external_typed_report_verifies_live_pr_before_recording_one_question(self):
        self.thread('open')
        self.branch.side_effect = AssertionError('external report must not read slot HEAD')
        root = 'https://api.github.com/repos/owner/consumer'
        head = 'a' * 40
        repo = {'id': 456, 'full_name': 'Owner/Consumer', 'url': root}
        source = {'repo': {'id': 456}, 'ref': 'task-1-external', 'sha': head}
        pull = {'number': 42, 'base': {'repo': {'id': 456}}, 'head': source}
        flags = ('thread', 'report', 'TASK-1', '--kind', 'release_ready', '--repo',
                 'Owner/Consumer', '--pr', '42', '--head', head.upper(), 'Gate evidence')

        def execute(argv, cwd, *, env):
            self.assertEqual(env['GH_HOST'], 'github.com')
            body = {root: repo, f'{root}/pulls/42': pull}[argv[5]]
            return subprocess.CompletedProcess(argv, 0, 'HTTP/2 200\n\n' + json.dumps(body), '')

        with (patch.dict(os.environ, GH_HOST='api.github.com'),
              patch('fleet.commands._execute', side_effect=execute)):
            for row, changes, reason in (
                (repo, {'full_name': 'owner/renamed'}, 'repository name changed'),
                (repo, {'id': 123}, 'different repository ID'),
                (pull, {'number': 43}, 'exact PR number'),
                (pull, {'base': {'repo': {'id': 123}}}, 'base and source repository IDs'),
                (source, {'repo': {'id': 123}}, 'base and source repository IDs'),
                (source, {'repo': None}, 'PR evidence unavailable'),
                (source, {'sha': 'b' * 40}, 'differs from current GitHub PR head'),
                (source, {'ref': 'task-10-external'}, 'must start with task-1-'),
            ):
                with self.subTest(changes=changes), patch.dict(row, changes):
                    self.invoke_cli(*flags, error=reason)
                    self.assertNotIn('question', self.receipt())
            self.native.assert_not_called()
            self.pad.assert_called_once()  # Only thread open, no rejected report.
            report = self.invoke_cli(*flags)
            self.native.side_effect = [{'messages': [], 'count': 0}]
            self.invoke_cli(*flags, error=f'not sent: Question {report["message_id"]}')

        message, = self.delivered
        payload = json.loads(message['--payload'])
        self.assertEqual(payload, {'fleet_report': {
            'ref': 'TASK-1', 'kind': 'release_ready', 'pr': 42, 'head': head.upper(), 'repo': 'owner/consumer'}})
        self.assertEqual(message['--type'], 'question')
        self.assertEqual(report['payload'], payload)
        self.assertEqual(report['thread_id'], message['--thread-id'])
        self.assertFalse(report['settled'])
        self.assertIn('"repo": "owner/consumer"', self.pad.call_args.args[-1])
        rows, counts = mailbox.classify([{'id': report['message_id'], 'type': message['--type'],
                                         'subject': message['--subject'], 'payload': message['--payload']}], 'main')
        summary = mailbox.summary({'event': 'messages', 'counts': counts, 'batches': [
            {'deliveryId': 'd', 'source': 'run', 'messages': rows}]})
        self.assertIn('repo="owner/consumer"', summary)

    def test_external_typed_report_refuses_unsafe_targets_without_stock_fallback(self):
        self.thread('open')
        flags = ('thread', 'report', 'TASK-1', '--kind', 'ci_failed', '--pr', '42',
                 '--head', 'a' * 40, 'CI evidence', '--repo')
        with patch('fleet.commands._execute') as execute:
            self.invoke_cli(*flags, 'https://github.com/owner/consumer', error='OWNER/REPO')
            self.invoke_cli(*flags, 'OWNER/PROJECT', error='omit --repo')
            with patch.dict(os.environ, GH_HOST='enterprise.example'):
                self.invoke_cli(*flags, 'owner/consumer', error='require GitHub.com')
            with (patch.dict(os.environ, GH_HOST='github.com'),
                  patch.dict(self.c, {'github': {'read_auth': {'external_repos': []}}})):
                self.invoke_cli(*flags, 'owner/consumer', error='App read identity unavailable')
            execute.assert_not_called()
        self.assertNotIn('question', self.receipt())
        self.native.assert_not_called()

    def test_steering_requires_main_and_check_does_not_ack_until_requested(self):
        self.thread('open')
        with self.assertRaisesRegex(ValueError, 'configured Main'):
            self.thread('send', body='Pause before publication', priority=False)

        def native(c, command, *args, **kwargs):
            if command == 'run-current':
                return {'run': {'id': 'run_test', 'coordinator_handle': 'main'}
                        if args[-1] == 'main' else None}
            return self.send(c, command, *args, **kwargs)

        self.native.side_effect = native
        with (patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': 'main'}),
              patch.object(lane_threads.steering, 'request', side_effect=native),
              patch.object(lane_threads, 'uuid4', side_effect=['z-first', 'a-second'])):
            first = self.thread('send', body='Resume edits', priority=False)
            second = self.thread('send', body='Hold edits', priority=False)
        self.assertEqual(self.thread('check', ack=None)['messages'], [first, second])
        self.assertEqual(self.thread('check', ack=None)['messages'], [first, second])
        with self.assertRaisesRegex(ValueError, 'unknown or unsent'):
            self.thread('check', ack='old-attempt-token')
        self.assertEqual(self.thread('check', ack=first['token'])['messages'], [second])
        self.assertEqual(self.thread('check', ack=second['token'])['messages'], [])
        self.assertEqual(self.thread('check', ack=None)['messages'], [])

    def test_cli_steers_only_with_the_target_lane_lease(self):
        self.thread('open')
        other = Path(self.slot, 'other')
        other.mkdir()
        self.start_lane(self.pane | {'worktreePath': str(other), 'worktreeId': 'other-tree',
                                    'handle': 'other-pane', 'incarnationId': 'other-inc'},
                        'TASK-2', 'other-launch', 'other-uuid')
        self.c['builder']['slots'].insert(0, str(other))
        with (patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': 'main'}),
              patch.object(lane_threads.steering, 'request', return_value={
                  'run': {'id': 'run_test', 'coordinator_handle': 'main'}}),
              patch('fleet.config.load', return_value=self.c),
              patch.object(sys, 'argv', ['fleet', 'thread', 'send', 'TASK-1', '--body', 'Hold edits'])):
            with (state.slot_lock(self.c, str(other), existing=True),
                  redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err):
                self.assertEqual(cli.main(), 0, err.getvalue())
            sent = json.loads(out.getvalue())
            with (state.slot_lock(self.c, self.slot, existing=True),
                  patch.object(state.time, 'monotonic', side_effect=[0, 15]),
                  redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err):
                self.assertEqual(cli.main(), 4)
                self.assertIn(f'slot {self.slot} busy:', err.getvalue())
                self.assertEqual(out.getvalue(), '')
        self.assertEqual([msg['--to'] for msg in self.delivered], ['pane'])
        self.assertEqual(self.thread('check', ack=None)['messages'], [sent])

    def test_cli_routes_disposable_threads_and_keeps_pr_flag_log_only(self):
        with patch('fleet.config.load', return_value=self.c), redirect_stdout(StringIO()) as out:
            with patch.object(sys, 'argv', ['fleet', 'thread', 'open', 'TASK-1']):
                self.assertEqual(cli.main(), 0)
            self.assertTrue(json.loads(out.getvalue())['recorded'])
            with redirect_stderr(StringIO()) as error, patch.object(sys, 'argv', ['fleet', 'thread', 'wait', 'TASK-1']):
                self.assertEqual(cli.main(), 2)
            self.assertIn('no question to wait for', error.getvalue())
            with redirect_stdout(StringIO()) as checks, patch.object(
                    sys, 'argv', ['fleet', 'thread', 'check', 'TASK-1']):
                self.assertEqual(cli.main(), 0)
            self.assertEqual(checks.getvalue(), '')
            with redirect_stderr(StringIO()) as error, patch.object(
                    sys, 'argv', ['fleet', 'thread', 'reopen', 'TASK-1', '--authorized-by', 'msg_1']):
                self.assertEqual(cli.main(), 2)
            self.assertIn('unavailable in disposable log mode', error.getvalue())
            with patch.dict(self.c, {'lane_log': 'legacy'}), redirect_stderr(StringIO()) as error, patch.object(
                    sys, 'argv', ['fleet', 'thread', 'needs-next', 'TASK-1', '--pr', '42']):
                self.assertEqual(cli.main(), 2)
            self.assertIn('only in disposable log mode', error.getvalue())
