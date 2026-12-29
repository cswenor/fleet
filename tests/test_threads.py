import contextlib
import io
import json
import os
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
import unittest
from unittest.mock import patch
from fleet import cli, mailbox, state, threads


class ThreadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir()))
        self.addCleanup(self.temp.cleanup)
        self.c = {'_state': self.temp.name, 'root': self.temp.name, 'pad_workspace': 'scratch',
                  'repo': 'owner/project',
                  'builder': {'slots': [self.temp.name]},
                  'coordinator': {'run': 'run_main', 'terminal': 'term_main'}}
        state.write(self.c, 'launches', {self.temp.name: {'id': 'one', 'ref': 'TASK-1', 'terminal': 'term_builder'}})
        self.env = patch.dict(os.environ, ORCA_TERMINAL_HANDLE='term_builder')
        self.env.start()
        self.addCleanup(self.env.stop)
        self.pads = []
        self.native = patch.object(threads, 'request', side_effect=self.request)
        self.native.start()
        self.addCleanup(self.native.stop)
        self.pad = patch.object(threads, 'pad', side_effect=lambda c, r, b: self.pads.append((r, b)))
        self.pad.start()
        self.addCleanup(self.pad.stop)
        self.git = patch.object(threads, 'run', return_value='task-1\n')
        self.git.start()
        self.addCleanup(self.git.stop)
        self.messages = []
        self.sent = []

    def request(self, c, verb, *args, **kwargs):
        if verb == 'run-current':
            return {'run': None}
        if verb == 'send':
            self.sent.append(args)
            return {'message': {'id': 'q' + str(len(self.sent))}}
        if verb == 'inbox':
            return {'messages': self.messages, 'count': len(self.messages)}
        self.fail('thread must never consume native mail')

    def open(self, ref='TASK-1'):
        return threads.open_thread(self.c, ref, self.temp.name)

    def answer(self, q, ident='msg_reply', **changes):
        return {'id': ident, 'thread_id': q['thread_id'], 'from_handle': 'term_main',
                'to_handle': 'term_builder', 'type': 'status', 'body': 'approved',
                'run_id': self.c['coordinator']['run'], 'subject': 'Re: ' + q['subject'], **changes}

    def test_open_refuses_branch_changed_since_prepared_launch(self):
        launches = state.read(self.c, 'launches')
        launches[self.temp.name]['branch'] = 'task-1-prepared'
        state.write(self.c, 'launches', launches)
        with self.assertRaisesRegex(ValueError, 'differs from prepared launch branch'):
            self.open()
        self.assertEqual(self.pads, [])
        with patch.object(threads, 'run', return_value='task-1-prepared\n'):
            self.assertEqual(self.open()['branch'], 'task-1-prepared')

    def test_same_ref_dispatch_without_per_slot_publication_refuses_old_attempt(self):
        slot = self.temp.name
        first = state.read(self.c, 'launches')[slot]
        first['session_id'] = 'old-session'
        state.write(self.c, 'launches', {slot: first})
        self.open()
        threads.question(self.c, 'TASK-1', 'old launch question')
        old_ledger = state.read(self.c, 'threads-TASK-1')
        old_pads = self.pads.copy()

        # Native send used the old shell; only the new OMP session ID differs.
        state.write(self.c, 'launch-preparations', {slot: {
            'stage': 'launch-attempted', 'ref': 'TASK-1', 'session_id': 'new-session'}})
        for failure, last in (
                ('lost native reply on reused shell', first),
                ('failed canonical launch publication', {**first, 'id': 'two', 'session_id': 'new-session'})):
            with self.subTest(failure=failure):
                state.write(self.c, 'last-launch', last)
                with self.assertRaisesRegex(ValueError, 'unresolved dispatch; reconcile with --launch new-session'):
                    self.open()
                self.assertEqual(state.read(self.c, 'threads-TASK-1'), old_ledger)
                self.assertEqual(self.pads, old_pads)
                self.assertEqual(len(self.sent), 1)

    def test_exact_replacement_opens_own_attempt_without_changing_unsettled_predecessor(self):
        slot = self.temp.name
        opened = self.open()
        self.assertEqual(self.open(), opened)
        self.assertEqual(len(self.pads), 1)
        threads.question(self.c, 'TASK-1', 'old launch question')
        old = state.read(self.c, 'threads-TASK-1')['TASK-1']['attempts']['one']
        # The launcher accepted the new session, then exited before updating the marker.
        state.write(self.c, 'launch-preparations', {slot: {
            'stage': 'launch-attempted', 'ref': 'TASK-1', 'session_id': 'new-session'}})
        state.write(self.c, 'launches', {slot: {
            'id': 'two', 'ref': 'TASK-1', 'terminal': 'term_builder', 'session_id': 'new-session'}})
        fresh = self.open()
        self.assertEqual(fresh['attempt'], 'two')
        self.assertEqual(fresh['thread_id'], opened['thread_id'])
        self.assertEqual(fresh['questions'], {})
        self.assertEqual(state.read(self.c, 'threads-TASK-1')['TASK-1']['attempts']['one'], old)
        new_question = threads.question(self.c, 'TASK-1', 'new launch question')
        self.assertIn('/two/', new_question['thread_id'])

    def test_late_previous_task_reply_does_not_resolve_new_task(self):
        first = self.open()
        old = threads.question(self.c, 'TASK-1', 'old question')
        state.write(self.c, 'launches', {self.temp.name: {'id': 'two', 'ref': 'TASK-2', 'terminal': 'term_builder'}})
        second = self.open('TASK-2')
        new = threads.question(self.c, 'TASK-2', 'new question')
        self.assertNotEqual(first['thread_id'], second['thread_id'])
        self.messages = [self.answer(old), self.answer(new, 'msg_new_reply')]
        result = threads.wait(self.c, 'TASK-2', 1)
        self.assertEqual(result['reply']['id'], 'msg_new_reply')
        self.assertEqual({m['id'] for m in result['messages']}, {'msg_reply', 'msg_new_reply'})
        with self.assertRaisesRegex(ValueError, 'no unique current'):
            threads.wait(self.c, 'TASK-1', 1)

    def test_wait_ignores_same_subthread_status_until_native_reply(self):
        self.open()
        q = threads.question(self.c, 'TASK-1', 'approve?')
        status = self.answer(q, 'msg_status', subject='CI still running', body='Not a ruling')
        self.messages = [status]
        reply = self.answer(q)

        with patch.object(threads.time, 'sleep', side_effect=lambda _: self.messages.append(reply)):
            result = threads.wait(self.c, 'TASK-1', 1)

        self.assertEqual(result['reply'], reply)
        self.assertEqual(result['messages'], [status, reply])
        self.assertEqual([body.split('Decision: ')[1] for _, body in self.pads
                          if 'Decision: ' in body], ['approved'])

    def test_wait_does_not_record_an_old_cached_status(self):
        self.open()
        q = threads.question(self.c, 'TASK-1', 'approve?')
        ledger, _, _, attempt = threads.current(self.c, 'TASK-1', 'term_builder')
        attempt['questions'][q['thread_id']]['reply'] = self.answer(q, 'msg_status', subject='Progress')
        state.write(self.c, 'threads-TASK-1', ledger)
        self.messages = [self.answer(q, body='Actual ruling')]

        result = threads.wait(self.c, 'TASK-1', 1)

        self.assertEqual(result['reply']['body'], 'Actual ruling')
        self.assertIn('Decision: Actual ruling', self.pads[-1][1])

    def test_reply_is_durable_before_pad_retry_and_never_consumed(self):
        self.open()
        q = threads.question(self.c, 'TASK-1', 'approve?')
        self.messages = [self.answer(q), {'id': 'report', 'type': 'status', 'body': 'build done'}]
        with patch.object(threads, 'pad', side_effect=ValueError('pad unavailable')):
            with self.assertRaisesRegex(ValueError, 'pad unavailable'):
                threads.wait(self.c, 'TASK-1', 1)
        self.messages = []  # Native terminal history is no longer needed for this reply.
        result = threads.wait(self.c, 'TASK-1', 1)
        self.assertEqual(result['reply']['body'], 'approved')
        self.assertEqual({m['id'] for m in result['messages']}, {'msg_reply'})
        self.assertNotIn('body', result['messages'][0])
        self.assertTrue(any('Decision: approved' in body for _, body in self.pads))

    def test_migration_preserves_pending_question_and_inbox_only_unrecorded_reply(self):
        self.open()
        q = threads.question(self.c, 'TASK-1', 'approve?')
        ledger, _, _, attempt = threads.current(self.c, 'TASK-1', 'term_builder')
        attempt['inbox'] = {str(i): {'id': str(i), 'thread_id': 'unrelated',
                                    'body': 'noise' * 600} for i in range(1001)}
        attempt['inbox']['msg_other'] = self.answer(q, 'msg_other', from_handle='other')
        attempt['inbox']['msg_reply'] = self.answer(q)
        # Old versions wrote the complete mailbox, including unrelated bodies.
        path = state.directory(self.c) / 'threads-TASK-1.json'
        path.write_text(json.dumps(ledger))
        before = path.stat().st_size
        # A write by check/steering must rescue the reply before native history expires.
        state.write(self.c, 'threads-TASK-1', json.loads(path.read_text()))
        pending = state.read(self.c, 'threads-TASK-1')['TASK-1']['attempts']['one']
        self.assertEqual(pending['questions'][q['thread_id']]['body'], 'approve?')
        self.assertEqual(pending['questions'][q['thread_id']]['reply']['body'], 'approved')
        self.assertFalse(pending['questions'][q['thread_id']].get('reply_recorded', False))
        self.messages = []
        result = threads.wait(self.c, 'TASK-1', 1)
        self.assertEqual(result['reply']['body'], 'approved')
        migrated = state.read(self.c, 'threads-TASK-1')['TASK-1']['attempts']['one']
        self.assertEqual(set(migrated['inbox']), {'msg_reply', 'msg_other'})
        self.assertTrue(all('body' not in m for m in migrated['inbox'].values()))
        self.assertLess(path.stat().st_size, before // 100)
        self.assertTrue(migrated['questions'][q['thread_id']]['reply_recorded'])

    def test_inbox_bound_preserves_canonical_reply_and_archived_attempts(self):
        self.open()
        q = threads.question(self.c, 'TASK-1', 'approve?')
        ledger, task, _, attempt = threads.current(self.c, 'TASK-1', 'term_builder')
        rows = {f'msg_{i}': self.answer(q, f'msg_{i}', created_at=f'{i:05}')
                for i in range(threads.INBOX_LIMIT + 20)}
        attempt['inbox'] = rows
        task['history'] = {'old': json.loads(json.dumps(attempt))}
        for _ in range(2):
            state.write(self.c, 'threads-TASK-1', ledger)
        saved = state.read(self.c, 'threads-TASK-1')['TASK-1']
        expected = {f'msg_{i}' for i in range(20, threads.INBOX_LIMIT + 20)}
        for bounded in (saved['attempts']['one'], saved['history']['old']):
            self.assertEqual(set(bounded['inbox']), expected)
            self.assertTrue(all('body' not in m for m in bounded['inbox'].values()))
            self.assertEqual(bounded['questions'][q['thread_id']]['body'], 'approve?')
            self.assertEqual(bounded['questions'][q['thread_id']]['reply']['id'], 'msg_0')
            self.assertEqual(bounded['questions'][q['thread_id']]['reply']['body'], 'approved')

    def test_wait_retries_failed_question_pad_write_before_decision(self):
        self.open()
        with patch.object(threads, 'pad', side_effect=ValueError('pad unavailable')):
            with self.assertRaisesRegex(ValueError, 'pad unavailable'):
                threads.question(self.c, 'TASK-1', 'original proposal and risk')
        _, task, _, attempt = threads.current(self.c, 'TASK-1', 'term_builder')
        q = attempt['questions'][attempt['latest_question']]
        self.messages = [self.answer(q)]
        self.pads.clear()
        threads.wait(self.c, 'TASK-1', 1)
        self.assertEqual(len(self.pads), 2)
        self.assertIn('original proposal and risk', self.pads[0][1])
        self.assertIn('Decision: approved', self.pads[1][1])
        self.assertEqual(len(self.sent), 1)

    def test_only_latest_question_and_expected_sender_authorize_work(self):
        self.open()
        old = threads.question(self.c, 'TASK-1', 'first?')
        self.messages = [self.answer(old)]
        threads.wait(self.c, 'TASK-1', 1)
        new = threads.question(self.c, 'TASK-1', 'second?')
        self.messages = [self.answer(old, 'msg_late'), self.answer(new, 'msg_other', from_handle='other'),
                         self.answer(new, 'msg_real')]
        self.assertEqual(threads.wait(self.c, 'TASK-1', 1)['reply']['id'], 'msg_real')

    def test_two_lane_waits_do_not_abort_each_other_during_network_io(self):
        second_slot = os.path.join(self.temp.name, 'second-slot')
        os.mkdir(second_slot)
        self.c['builder']['slots'].append(second_slot)
        launches = state.read(self.c, 'launches')
        launches[second_slot] = {'id': 'two', 'ref': 'TASK-2', 'terminal': 'term_second'}
        state.write(self.c, 'launches', launches)
        caller = threading.local()
        with patch.object(threads, 'identity', side_effect=lambda c: caller.value):
            caller.value = 'term_builder'
            self.open()
            first = threads.question(self.c, 'TASK-1', 'first lane decision')
            caller.value = 'term_second'
            threads.open_thread(self.c, 'TASK-2', second_slot)
            second = threads.question(self.c, 'TASK-2', 'second lane decision')
            messages = [self.answer(first, 'msg_first_answer'),
                        self.answer(second, 'msg_second_answer', to_handle='term_second')]
            in_flight = threading.Barrier(2)
            def native(c, verb, *args, **kwargs):
                self.assertEqual(verb, 'inbox')
                in_flight.wait(timeout=5)
                return {'messages': messages, 'count': len(messages)}
            def lane(ref, terminal):
                caller.value = terminal
                return threads.wait(self.c, ref, 1)
            with patch.object(threads, 'request', side_effect=native), ThreadPoolExecutor(2) as pool:
                one = pool.submit(lane, 'TASK-1', 'term_builder')
                two = pool.submit(lane, 'TASK-2', 'term_second')
                self.assertEqual(one.result(timeout=10)['reply']['id'], 'msg_first_answer')
                self.assertEqual(two.result(timeout=10)['reply']['id'], 'msg_second_answer')

    def test_settled_attempt_cannot_accept_old_reply_or_reopen(self):
        opened = self.open()
        threads.result(self.c, 'TASK-1', 'published proof')
        with self.assertRaisesRegex(ValueError, 'settled'):
            self.open()
        with self.assertRaisesRegex(ValueError, 'no unique current'):
            threads.wait(self.c, 'TASK-1', 1)
        state.write(self.c, 'launches', {self.temp.name: {'id': 'two', 'ref': 'TASK-1', 'terminal': 'term_builder'}})
        fresh = self.open()
        self.assertEqual(fresh['thread_id'], opened['thread_id'])
        self.assertEqual(fresh['attempt'], 'two')

    def test_question_cli_confirms_send_and_refuses_pending_id_without_resending(self):
        self.open()
        argv = ['fleet', 'thread', 'question', 'TASK-1', '--body', 'approve?']
        output = io.StringIO()
        with patch('fleet.config.load', return_value=self.c), patch('sys.argv', argv):
            with contextlib.redirect_stdout(output):
                self.assertEqual(cli.main(), 0)
            receipt = json.loads(output.getvalue())
            self.assertTrue(receipt['sent'])
            self.assertEqual(receipt['message_id'], 'q1')
            self.assertIn(receipt['thread_id'], self.sent[0])
            self.assertIn('no separate direct send', receipt['notice'])
            error = io.StringIO()
            with contextlib.redirect_stderr(error):
                self.assertEqual(cli.main(), 2)
            self.assertIn(receipt['message_id'], error.getvalue())
            self.assertIn(receipt['thread_id'], error.getvalue())
        self.assertEqual(len(self.sent), 1)

    def test_pending_or_ambiguous_question_is_never_resent(self):
        self.open()
        with patch.object(threads, 'request', side_effect=[{'run': None}, ValueError('transport')]):
            with self.assertRaisesRegex(ValueError, 'transport'):
                threads.question(self.c, 'TASK-1', 'approve?')
        with self.assertRaisesRegex(ValueError, 'pending question'):
            threads.question(self.c, 'TASK-1', 'approve?')
        with self.assertRaisesRegex(ValueError, 'ambiguous question'):
            threads.wait(self.c, 'TASK-1', 1)
        with self.assertRaisesRegex(ValueError, 'pending decision'):
            threads.result(self.c, 'TASK-1', 'not actually done')

    def test_question_recovers_original_id_before_pad_and_stays_pending(self):
        self.open()
        calls = []

        def lost_reply(c, verb, *args):
            if verb == 'run-current':
                return {'run': None}
            calls.append(verb)
            if verb == 'send':
                raise mailbox.MailboxError('runtime_timeout', ambiguous_request_id='original-request')
            self.assertEqual(args, ('--request', 'original-request'))
            questions = state.read(c, 'threads-TASK-1')['TASK-1']['attempts']['one']['questions']
            q, = questions.values()
            self.assertEqual(q['request_id'], 'original-request')
            self.assertNotIn('message_id', q)
            return {'requestId': 'original-request', 'state': 'completed', 'method': 'orchestration.send',
                    'receipt': {'message': {'id': 'msg_original_question'}}}

        with patch.object(threads, 'request', side_effect=lost_reply):
            q = threads.question(self.c, 'TASK-1', 'approve?')
            with self.assertRaisesRegex(ValueError, 'pending question msg_original_question'):
                threads.question(self.c, 'TASK-1', 'approve?')
        self.assertEqual(q['message_id'], 'msg_original_question')
        self.assertIn('Question: msg_original_question', self.pads[-1][1])
        self.assertEqual(calls, ['send', 'request-show'])

    def test_rebinding_builder_refuses_thread_access(self):
        self.open()
        with patch.object(threads, 'request', return_value={'run': {'id': 'scratch'}}):
            with self.assertRaisesRegex(ValueError, 'must not be Run-bound'):
                threads.question(self.c, 'TASK-1', 'approve?')


    def test_typed_report_roundtrip_summary_and_pending_guard(self):
        self.open()
        git_head = patch.object(threads, 'run', return_value='a' * 40 + '\n')
        git_head.start()
        self.addCleanup(git_head.stop)
        argv = ['fleet', 'thread', 'report', 'TASK-1', '--kind', 'release_ready',
                '--pr', '91', '--head', 'a' * 40, 'Please release this head']
        with patch('fleet.config.load', return_value=self.c), patch('sys.argv', argv):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(cli.main(), 0)
        q = json.loads(output.getvalue())
        flags = dict(zip(self.sent[0][::2], self.sent[0][1::2]))
        payload = json.loads(flags['--payload'])
        self.assertEqual(payload['fleet_report'],
                         {'ref': 'TASK-1', 'kind': 'release_ready', 'pr': 91, 'head': 'a' * 40})
        rows, counts = mailbox.classify([{'id': q['message_id'], 'type': flags['--type'],
                                         'from_handle': 'term_builder', 'subject': flags['--subject'],
                                         'body': flags['--body'], 'payload': flags['--payload']}], 'term_main')
        text = mailbox.summary({'event': 'messages', 'counts': counts, 'batches': [
            {'deliveryId': 'd', 'source': 'run', 'messages': rows}]})
        self.assertIn('builder_decision_request', text)
        self.assertIn('kind="release_ready" PR=91 head="' + 'a' * 40 + '"', text)
        with self.assertRaisesRegex(ValueError, 'pending question'):
            threads.report(self.c, 'TASK-1', 'ci_failed', 91, 'a' * 40, 'CI failed')
        self.messages = [self.answer(q)]
        self.assertEqual(threads.wait(self.c, 'TASK-1', 1)['reply']['body'], 'approved')
        self.assertEqual(len(self.sent), 1)

    def test_legacy_question_report_and_result_send_unknown_object_note(self):
        subprocess.run(['git', 'init', '-q', self.temp.name], check=True)
        self.open()
        body = 'Evidence: 1234567890abcdef1234567890abcdef12345678'
        wire = body + ("\nFleet: not found in the lane's repository or on GitHub (owner/project): "
                       "1234567890abcdef1234567890abcdef12345678")
        self.enterContext(patch.object(threads, 'gh',
                                      side_effect=[threads.GhError('commits', 404), []] * 3))
        self.enterContext(patch.object(threads, 'run', return_value='a' * 40 + '\n'))
        for args in (
            ['question', 'TASK-1', '--body', body],
            ['report', 'TASK-1', '--kind', 'ci_failed', '--pr', '91', '--head', 'a' * 40, body],
            ['result', 'TASK-1', '--body', body],
        ):
            with (patch('fleet.config.load', return_value=self.c), patch('sys.argv', ['fleet', 'thread', *args]),
                  contextlib.redirect_stdout(io.StringIO()) as output,
                  contextlib.redirect_stderr(io.StringIO()) as stderr):
                self.assertEqual(cli.main(), 0, stderr.getvalue())
            sent = dict(zip(self.sent[-1][::2], self.sent[-1][1::2]))
            self.assertEqual(sent['--body'], wire)
            self.assertIn('Copy the value from the command that reads it', stderr.getvalue())
            if args[0] != 'result':
                self.messages = [self.answer(json.loads(output.getvalue()))]
                self.assertEqual(threads.wait(self.c, 'TASK-1', 1)['event'], 'reply')

    def test_report_and_result_help_require_acceptance_lines(self):
        phrase = (
            'one line per acceptance point—number or name, done with proof, or not done with reason, '
            'command tried and error; add one line for anything replaced, removed or repeated (tests/review runs).'
        )
        for command in ('report', 'result'):
            with self.subTest(command=command), patch('sys.argv', ['fleet', 'thread', command, '--help']):
                output = io.StringIO()
                with contextlib.redirect_stdout(output), self.assertRaises(SystemExit):
                    cli.main()
                self.assertIn(phrase, ' '.join(output.getvalue().split()))

    def test_report_rejects_wrong_head_before_sending_or_recording(self):
        self.open()
        before = state.read(self.c, 'threads-TASK-1')
        with patch.object(threads, 'run', return_value='b' * 40 + '\n'):
            with self.assertRaisesRegex(ValueError, 'differs from current task slot HEAD'):
                threads.report(self.c, 'TASK-1', 'release_ready', 91, 'a' * 40, 'release')
        self.assertEqual(self.sent, [])
        self.assertEqual(state.read(self.c, 'threads-TASK-1'), before)


class ReadyTests(unittest.TestCase):
    open = ThreadTests.open
    request = ThreadTests.request

    def setUp(self):
        ThreadTests.setUp(self)
        from fleet import restart
        from fleet import dispatcher
        self.c['builder'].update(model='provider/default', resolved_model='provider/default',
                                 thinking='medium', plan_models={
                                     'PLAN-2': {'model': 'other/model', 'thinking': 'high'}},
                                 allowed_models={'other/model': ['high']})
        self.c['quota'] = {}
        ancestry = patch.object(dispatcher, 'pad', side_effect=lambda c, *args: {
            'ref': args[2], 'parent_ref': 'PLAN-2'} if args[2] != 'PLAN-2' else {'ref': 'PLAN-2'})
        ancestry.start()
        self.addCleanup(ancestry.stop)
        self.launch = state.read(self.c, 'launches')[self.temp.name]
        self.launch.update(at=1767225599, pad_workspace='scratch',
                           pad_workspace_id='workspace', pad_item_id='TASK-1')
        self.launch['terminal_incarnation_id'] = 'builder-incarnation'
        self.launch['worktree'] = {'id': 'repo::' + self.temp.name, 'path': self.temp.name}
        self.terminal = {'handle': 'term_builder', 'incarnationId': 'builder-incarnation',
                         'worktreeId': self.launch['worktree']['id'],
                         'connected': True, 'writable': True, 'orphaned': False}
        self.live = patch.object(threads, 'orca', create=True,
                                 side_effect=lambda *args: {'terminal': self.terminal})
        self.live.start()
        self.addCleanup(self.live.stop)
        state.write(self.c, 'launches', {self.temp.name: self.launch})
        self.prs = [{'title': 'TASK-1 completed', 'body': '', 'url': 'https://example/pr/1',
                     'mergedAt': '2026-01-01T00:00:00Z'}]
        self.comments = [{'id': 'handoff-1', 'body': 'TASK-1 handoff: implement the next CLI piece',
                          'created_at': '2026-01-01T00:00:01Z'}]
        self.proof = patch.object(restart, '_merged_prs', side_effect=lambda *a, **k: self.prs)
        self.proof.start()
        self.addCleanup(self.proof.stop)
        def read_pad(argv, cwd):
            ref = argv[5]
            if 'comments' in argv:
                return [{'workspace_id': 'workspace', 'item_id': ref, **note} for note in self.comments]
            return {'workspace_id': 'workspace', 'id': ref, 'fields': {'status': 'done'}}

        self.enterContext(patch.object(restart, 'json_run', side_effect=read_pad))
        self.enterContext(patch.object(threads, 'json_run', side_effect=read_pad))
        self.open()
        threads.result(self.c, 'TASK-1', 'published')
        self.sent.clear()
        self.pads.clear()

    def investigation(self, body='No-PR: investigation closed below threshold'):
        self.prs = []
        ledger = state.read(self.c, 'threads-TASK-1')
        ledger['TASK-1']['attempts']['one'].update(result=body, settled_at=1767225600)
        state.write(self.c, 'threads-TASK-1', ledger)

    def test_no_pr_ready_requires_later_concrete_handoff_and_preserves_idempotency(self):
        self.investigation()
        self.comments[0]['body'] = 'TASK-1 handoff:'
        with self.assertRaisesRegex(ValueError, 'concrete handoff'):
            threads.ready(self.c, 'TASK-2')
        self.comments[0].update(body='TASK-1 handoff: implement next piece',
                                created_at='2026-01-01T00:00:00Z')
        with self.assertRaisesRegex(ValueError, 'after settlement'):
            threads.ready(self.c, 'TASK-2')
        self.comments[0]['created_at'] = '2026-01-01T00:00:01Z'
        first = threads.ready(self.c, 'TASK-2')
        second = threads.ready(self.c, 'TASK-2')
        self.assertEqual(first['message_id'], second['message_id'])
        self.assertEqual(first['completion']['kind'], 'investigation')
        self.assertEqual(first['handoff'], 'handoff-1')
        self.assertNotIn('pr', first)
        self.assertEqual(len(self.sent), 1)
        self.assertIn('Investigation complete (no PR)', first['body'])

    def test_no_pr_needs_next_accepts_closed_without_merge_result_and_no_handoff(self):
        self.investigation('Closed without merge\nNo-PR: closed after investigation\n')
        self.comments = []
        first = threads.needs_next(self.c, 'TASK-1')
        self.assertEqual(first['completion']['kind'], 'investigation')
        self.assertEqual(first['message_id'], threads.needs_next(self.c, 'TASK-1')['message_id'])
        self.assertEqual(len(self.sent), 1)

    def test_needs_next_refuses_closed_without_merge_without_standalone_no_pr(self):
        self.investigation('Closed without merge (No-PR: closed)')
        with self.assertRaisesRegex(ValueError, 'requires a new merged PR'):
            threads.needs_next(self.c, 'TASK-1')
        self.assertEqual(self.sent, [])

    def test_no_pr_reports_require_done_and_current_settled_result(self):
        from fleet import restart
        self.investigation()
        for report in (lambda: threads.ready(self.c, 'TASK-2'),
                       lambda: threads.needs_next(self.c, 'TASK-1')):
            with patch.object(restart, 'json_run', return_value={
                    'id': 'TASK-1', 'workspace_id': 'workspace', 'fields': {'status': 'in-progress'}}):
                with self.assertRaisesRegex(ValueError, 'Pad done'):
                    report()
        ledger = state.read(self.c, 'threads-TASK-1')
        ledger['TASK-1']['attempts']['one']['settled_at'] = self.launch['at']
        state.write(self.c, 'threads-TASK-1', ledger)
        for report in (lambda: threads.ready(self.c, 'TASK-2'),
                       lambda: threads.needs_next(self.c, 'TASK-1')):
            with self.assertRaisesRegex(ValueError, 'settlement after this launch'):
                report()
        self.assertEqual(self.sent, [])

    def test_no_pr_same_ref_ready_uses_post_settlement_handoff(self):
        self.investigation()
        self.assertEqual(threads.ready(self.c, 'TASK-1')['handoff'], 'handoff-1')

    def test_main_recorded_no_pr_evidence_qualifies_without_result_marker(self):
        self.investigation()
        ledger = state.read(self.c, 'threads-TASK-1')
        ledger['TASK-1']['attempts']['one']['result'] = 'Investigation complete'
        state.write(self.c, 'threads-TASK-1', ledger)
        state.write(self.c, 'retirements', {self.temp.name: {
            'launch_id': 'one', 'completion': {'kind': 'investigation',
                'actor': self.c['coordinator']['terminal'], 'result': 'Investigation complete',
                'evidence': 'Main confirms investigation closed without PR'}}})
        self.assertEqual(threads.needs_next(self.c, 'TASK-1')['completion']['evidence'],
                         'Main confirms investigation closed without PR')

    def test_ready_rejects_foreign_handoff_and_workspace(self):
        for ref in ('TASK-1', 'TASK-2'):
            with self.subTest(ref=ref), patch.dict(self.comments[0], item_id='other-item'):
                with self.assertRaisesRegex(ValueError, 'requires a concrete handoff'):
                    threads.ready(self.c, ref)
        with self.assertRaisesRegex(ValueError, 'configured Pad workspace does not match'):
            threads.ready(dict(self.c, pad_workspace='other'), 'TASK-2')
        self.assertEqual(self.sent, [])
        self.assertEqual(self.pads, [])
        self.assertEqual(threads.ready(self.c, 'TASK-2')['handoff'], 'handoff-1')

    def test_ready_cli_after_settle_is_idempotent_and_records_message_on_pad(self):
        argv = ['fleet', 'thread', 'ready', 'TASK-2', '--body', 'Ready to retire.']
        receipts = []
        with patch('fleet.config.load', return_value=self.c), patch('sys.argv', argv):
            for _ in range(2):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    self.assertEqual(cli.main(), 0)
                receipts.append(json.loads(output.getvalue()))
        self.assertEqual(receipts[0]['message_id'], receipts[1]['message_id'])
        self.assertEqual(receipts[0]['resolved_model'], 'other/model')
        self.assertEqual(receipts[0]['model_source'], 'plan:PLAN-2')
        self.assertIn('model other/model high (plan:PLAN-2)', receipts[0]['body'])
        self.assertEqual(len(self.sent), 1)
        flags = dict(zip(self.sent[0][::2], self.sent[0][1::2]))
        self.assertEqual(flags['--type'], 'question')
        self.assertEqual(flags['--to'], 'run:run_main')
        self.assertEqual(flags['--subject'], 'TASK-1: FRESH-READY TASK-2')
        self.assertIn('TASK-2 comment handoff-1', flags['--body'])
        self.assertEqual(len(self.pads), 1)
        self.assertEqual(self.pads[0][0], 'TASK-1')
        self.assertIn('Ready report: ' + receipts[0]['message_id'], self.pads[0][1])
        classified, _ = mailbox.classify(
            [{'id': receipts[0]['message_id'], 'type': flags['--type'],
              'subject': flags['--subject'], 'body': flags['--body'],
              'from_handle': 'term_builder'}], self.c['coordinator'])
        self.assertEqual(classified[0]['classification'], 'builder_decision_request')

    def test_ready_adds_selection_without_changing_legacy_report_lines(self):
        report = threads.ready(self.c, 'TASK-2', 'Ready to retire.')
        legacy_lines = [line for line in report['body'].splitlines()
                        if not line.startswith('Next model ')]
        self.assertEqual(legacy_lines, [
            'Pad-Ref: TASK-1', 'FRESH-READY TASK-2',
            'Handoff: TASK-2 comment handoff-1', 'Published: https://example/pr/1',
            'Ready to retire.'])
        for key in ('next_ref', 'handoff', 'pr', 'status', 'body', 'message_id', 'at', 'recorded'):
            self.assertIn(key, report)

    def test_existing_status_ready_receipt_remains_valid_without_resend(self):
        ledger = state.read(self.c, 'threads-TASK-1')
        ledger['TASK-1']['attempts']['one']['ready'] = {
            'next_ref': 'TASK-2', 'message_id': 'old-status', 'recorded': True,
            'status': 'sent'}
        state.write(self.c, 'threads-TASK-1', ledger)
        pre_upgrade = {key: value for key, value in self.launch.items() if not key.startswith('pad_')}
        state.write(self.c, 'launches', {self.temp.name: pre_upgrade})
        self.assertEqual(threads.ready(self.c, 'TASK-2')['message_id'], 'old-status')
        self.assertEqual(self.sent, [])
        self.assertEqual(self.pads, [])

    def test_reopen_continuation_is_idempotent_and_isolates_old_decisions(self):
        first = state.read(self.c, 'threads-TASK-1')['TASK-1']['attempts']['one']
        reopened = threads.reopen(self.c, 'TASK-1', 'msg_approval', 'Continue implementation')
        self.assertNotEqual(reopened['attempt'], 'one')
        self.assertEqual(reopened['previous_attempt'], 'one')
        self.assertFalse(reopened['settled'])
        repeated = threads.reopen(self.c, 'TASK-1', 'msg_approval')
        self.assertEqual(reopened['attempt'], repeated['attempt'])
        self.assertEqual(len(self.sent), 1)
        self.assertIn('authorized by msg_approval', self.pads[0][1])
        q = threads.question(self.c, 'TASK-1', 'new decision')
        self.messages = [ThreadTests.answer(self, q)]
        self.assertEqual(threads.wait(self.c, 'TASK-1', 1)['attempt'], reopened['attempt'])
        threads.result(self.c, 'TASK-1', 'continuation complete')
        ledger = state.read(self.c, 'threads-TASK-1')['TASK-1']
        self.assertEqual(ledger['history']['one'], first)
        next_attempt = threads.reopen(self.c, 'TASK-1', 'msg_second')
        self.assertEqual(next_attempt['previous_attempt'], reopened['attempt'])
        # An old authorization cannot reopen again or select its historical attempt.
        with self.assertRaisesRegex(ValueError, 'already used'):
            threads.reopen(self.c, 'TASK-1', 'msg_approval')

    def test_reopen_refuses_unsettled_or_missing_authorization(self):
        with self.assertRaisesRegex(ValueError, 'authorization'):
            threads.reopen(self.c, 'TASK-1', ' ')
        threads.reopen(self.c, 'TASK-1', 'msg_approval')
        with self.assertRaisesRegex(ValueError, 'unsettled'):
            threads.reopen(self.c, 'TASK-1', 'msg_different')

    def test_reopen_refuses_changed_launch_terminal_incarnation_or_binding(self):
        for changes in ({'incarnationId': 'replacement'}, {'worktreeId': 'other'},
                        {'connected': False}, {'writable': False}, {'orphaned': True}):
            with self.subTest(changes=changes), patch.dict(self.terminal, changes):
                with self.assertRaisesRegex(ValueError, 'terminal ownership'):
                    threads.reopen(self.c, 'TASK-1', 'msg_approval')
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE='other'):
            with self.assertRaisesRegex(ValueError, 'authoritative'):
                threads.reopen(self.c, 'TASK-1', 'msg_approval')
        with patch.object(threads, 'request', return_value={'run': {'id': 'bound'}}):
            with self.assertRaisesRegex(ValueError, 'Run-bound'):
                threads.reopen(self.c, 'TASK-1', 'msg_approval')
        state.write(self.c, 'launches', {self.temp.name: dict(self.launch, id='replacement')})
        with self.assertRaisesRegex(ValueError, 'settled'):
            threads.reopen(self.c, 'TASK-1', 'msg_approval')
        self.assertEqual(self.sent, [])

    def test_reopen_pad_retry_never_resends_and_ambiguous_send_blocks_questions(self):
        with patch.object(threads, 'pad', side_effect=ValueError('pad unavailable')):
            with self.assertRaisesRegex(ValueError, 'pad unavailable'):
                threads.reopen(self.c, 'TASK-1', 'msg_approval')
        threads.reopen(self.c, 'TASK-1', 'msg_approval')
        self.assertEqual(len(self.sent), 1)
        threads.result(self.c, 'TASK-1', 'second boundary')
        with patch.object(threads, 'request', side_effect=[{'run': None}, ValueError('transport')]):
            with self.assertRaisesRegex(ValueError, 'transport'):
                threads.reopen(self.c, 'TASK-1', 'msg_second')
        with self.assertRaisesRegex(ValueError, 'ambiguous reopen'):
            threads.reopen(self.c, 'TASK-1', 'msg_second')
        with self.assertRaisesRegex(ValueError, 'reopen'):
            threads.question(self.c, 'TASK-1', 'not yet notified')

    def test_ready_after_reopen_requires_settlement_and_post_launch_merge(self):
        continuation = threads.reopen(self.c, 'TASK-1', 'msg_approval')
        with self.assertRaisesRegex(ValueError, 'settled'):
            threads.ready(self.c, 'TASK-1')
        threads.result(self.c, 'TASK-1', 'continued')
        self.prs[0]['mergedAt'] = '2025-12-31T23:59:58Z'
        with self.assertRaisesRegex(ValueError, 'merged after this launch'):
            threads.ready(self.c, 'TASK-1')
        self.prs[0]['mergedAt'] = '2026-01-01T00:00:00Z'
        self.assertEqual(threads.ready(self.c, 'TASK-1')['handoff'], 'handoff-1')
        self.assertIn('Attempt: ' + continuation['attempt'] + '\n', self.pads[-1][1])
        self.assertIn('Fleet task thread: ' + continuation['thread_id'] + '\n', self.pads[-1][1])

    def test_pad_failure_retries_comment_not_native_send(self):
        with patch.object(threads, 'pad', side_effect=ValueError('pad unavailable')):
            with self.assertRaisesRegex(ValueError, 'pad unavailable'):
                threads.ready(self.c, 'TASK-2')
        report = threads.ready(self.c, 'TASK-2')
        self.assertEqual(len(self.sent), 1)
        self.assertIn(report['message_id'], self.pads[0][1])

    def test_ambiguous_native_send_never_resends(self):
        with patch.object(threads, 'request', side_effect=[{'run': None}, ValueError('transport')]):
            with self.assertRaisesRegex(ValueError, 'transport'):
                threads.ready(self.c, 'TASK-2')
        with self.assertRaisesRegex(ValueError, 'ambiguous ready send'):
            threads.ready(self.c, 'TASK-2')
        self.assertEqual(self.sent, [])
        self.assertEqual(self.pads, [])

    def test_same_ref_requires_new_merge_and_later_concrete_handoff(self):
        self.assertEqual(threads.ready(self.c, 'TASK-1')['handoff'], 'handoff-1')

    def test_old_publication_and_missing_or_marker_handoff_refuse_for_any_next_ref(self):
        for next_ref in ('TASK-1', 'TASK-2'):
            with self.subTest(next_ref=next_ref, boundary='old merge'):
                self.prs[0]['mergedAt'] = '2025-12-31T23:59:58Z'
                with self.assertRaisesRegex(ValueError, 'merged after this launch'):
                    threads.ready(self.c, next_ref)
            self.prs[0]['mergedAt'] = '2026-01-01T00:00:00Z'
            for body, at in (('TASK-1 handoff:', '2026-01-01T00:00:01Z'),
                             ('TASK-1 handoff: next piece', '2026-01-01T00:00:00Z')):
                with self.subTest(next_ref=next_ref, body=body, at=at):
                    self.comments[0].update(body=body, created_at=at)
                    with self.assertRaisesRegex(ValueError, 'concrete handoff on ' + next_ref):
                        threads.ready(self.c, next_ref)
        self.assertEqual(self.sent, [])

    def test_ready_requires_settlement_and_current_primary_launch(self):
        ledger = state.read(self.c, 'threads-TASK-1')
        ledger['TASK-1']['attempts']['one']['settled'] = False
        state.write(self.c, 'threads-TASK-1', ledger)
        with self.assertRaisesRegex(ValueError, 'settled'):
            threads.ready(self.c, 'TASK-2')
        state.write(self.c, 'launches', {self.temp.name: dict(self.launch, id='replacement')})
        with self.assertRaisesRegex(ValueError, 'settled'):
            threads.ready(self.c, 'TASK-2')
        self.assertEqual(self.sent, [])

    def test_report_cannot_change_next_ref_after_delivery(self):
        threads.ready(self.c, 'TASK-2')
        with self.assertRaisesRegex(ValueError, 'different next ref'):
            threads.ready(self.c, 'TASK-3')
        self.assertEqual(len(self.sent), 1)

    def test_changed_or_unknown_terminal_ownership_refuses_ready(self):
        original = dict(self.terminal)
        for change in ({'incarnationId': 'replacement'}, {'incarnationId': None},
                       {'worktreeId': 'another-worktree'}, {'connected': False},
                       {'writable': False}, {'orphaned': True}):
            with self.subTest(change=change):
                self.terminal = {**original, **change}
                with self.assertRaisesRegex(ValueError, 'terminal ownership'):
                    threads.ready(self.c, 'TASK-2')
                self.assertEqual(self.sent, [])
                self.assertEqual(self.pads, [])

    def test_needs_next_sends_one_decision_without_next_handoff(self):
        self.comments = []
        first = threads.needs_next(self.c, 'TASK-1')
        second = threads.needs_next(self.c, 'TASK-1')
        self.assertEqual(first['message_id'], second['message_id'])
        self.assertEqual(len(self.sent), 1)
        flags = dict(zip(self.sent[0][::2], self.sent[0][1::2]))
        self.assertEqual(flags['--type'], 'question')
        self.assertEqual(flags['--to'], 'run:run_main')
        self.assertIn('needs next ref', flags['--body'])
        with self.assertRaisesRegex(ValueError, 'already requested'):
            threads.ready(self.c, 'TASK-2')

    def test_cli_first_merged_needs_next_requires_launch_pad_identity(self):
        argv = ['fleet', 'thread', 'needs-next', 'TASK-1']
        before = state.read(self.c, 'threads-TASK-1')
        old_launch = {k: v for k, v in self.launch.items() if not k.startswith('pad_')}
        for launch, item_id, error in (
                (self.launch, 'replacement', 'current Pad item does not match'),
                (old_launch, 'TASK-1', 'legacy launch has no Pad identity; ask Main')):
            with self.subTest(error=error):
                state.write(self.c, 'launches', {self.temp.name: launch})
                with (patch.object(threads, 'json_run', return_value={'workspace_id': 'workspace', 'id': item_id}),
                      patch('fleet.config.load', return_value=self.c), patch('sys.argv', argv),
                      contextlib.redirect_stderr(io.StringIO()) as err,
                      contextlib.redirect_stdout(io.StringIO())):
                    self.assertEqual(cli.main(), 2, err.getvalue())
                self.assertIn(error, err.getvalue())
                self.assertEqual(state.read(self.c, 'needs-next', {}), {})
                self.assertEqual(state.read(self.c, 'threads-TASK-1'), before)
                self.assertEqual(self.sent, [])
                self.assertEqual(self.pads, [])

    def test_needs_next_requires_actual_queue_merge_not_auto_merge_arming(self):
        from fleet import restart
        self.c.update(repo='owner/project',
                      publication={'mode': 'auto_merge', 'review_app': 'review-app'})
        self.proof.stop()
        nodes = []
        def search(*args):
            return {'data': {'search': {'issueCount': len(nodes), 'nodes': nodes,
                    'pageInfo': {'hasNextPage': False, 'endCursor': None}}}}
        with patch.object(restart, 'gh', side_effect=search):
            with self.assertRaisesRegex(ValueError, 'requires a new merged PR'):
                threads.needs_next(self.c, 'TASK-1')
            self.assertEqual(self.sent, [])
            self.assertEqual(self.pads, [])
            nodes.append({'number': 1, **self.prs[0],
                          'mergedBy': {'login': 'github-merge-queue[bot]'}})
            receipt = threads.needs_next(self.c, 'TASK-1')
        self.assertTrue(receipt['recorded'])
        self.assertEqual(len(self.sent), 1)

    def test_needs_next_rejects_inherited_merge_and_unsettled_attempt(self):
        self.prs[0]['mergedAt'] = '2025-01-01T00:00:00Z'
        with self.assertRaises(ValueError):
            threads.needs_next(self.c, 'TASK-1')
        self.assertEqual(self.sent, [])
        ledger = state.read(self.c, 'threads-TASK-1')
        ledger['TASK-1']['attempts']['one']['settled'] = False
        state.write(self.c, 'threads-TASK-1', ledger)
        with self.assertRaisesRegex(ValueError, 'settled'):
            threads.needs_next(self.c, 'TASK-1')

    def test_needs_next_pad_failure_retries_only_on_launch_item(self):
        with patch.object(threads, 'pad', side_effect=ValueError('offline')):
            with self.assertRaisesRegex(ValueError, 'offline'):
                threads.needs_next(self.c, 'TASK-1')
        pending = state.read(self.c, 'needs-next')['one']
        with self.assertRaisesRegex(ValueError, 'configured Pad workspace does not match'):
            threads.needs_next(dict(self.c, pad_workspace='another'), 'TASK-1')
        with patch.object(threads, 'json_run', return_value={'workspace_id': 'workspace', 'id': 'replacement'}):
            with self.assertRaisesRegex(ValueError, 'current Pad item does not match'):
                threads.needs_next(self.c, 'TASK-1')
        self.assertEqual(self.pads, [])
        self.assertFalse(state.read(self.c, 'needs-next')['one'].get('recorded'))
        self.assertFalse(state.read(self.c, 'threads-TASK-1')['TASK-1']['attempts']['one']
                         ['needs_next'].get('recorded'))
        receipt = threads.needs_next(self.c, 'TASK-1')
        self.assertTrue(receipt['recorded'])
        self.assertEqual(receipt['message_id'], pending['message_id'])
        self.assertEqual(len(self.pads), 1)
        self.assertEqual(len(self.sent), 1)

    def test_needs_next_prebinding_launch_cannot_finish_pending_pad_write(self):
        with patch.object(threads, 'pad', side_effect=ValueError('offline')):
            with self.assertRaisesRegex(ValueError, 'offline'):
                threads.needs_next(self.c, 'TASK-1')
        old_launch = {k: v for k, v in self.launch.items() if not k.startswith('pad_')}
        state.write(self.c, 'launches', {self.temp.name: old_launch})
        with self.assertRaisesRegex(ValueError, 'legacy launch has no Pad identity'):
            threads.needs_next(self.c, 'TASK-1')
        self.assertEqual(self.pads, [])
        self.assertFalse(state.read(self.c, 'needs-next')['one'].get('recorded'))
        self.assertEqual(len(self.sent), 1)

    def test_needs_next_known_receipt_repairs_shared_copy_without_resending(self):
        original = threads._record_next_report
        failed = False
        def contended(c, key, report):
            nonlocal failed
            if report.get('message_id') and not failed:
                failed = True
                raise ValueError('needs-next already running')
            return original(c, key, report)
        with patch.object(threads, '_record_next_report', side_effect=contended):
            with self.assertRaisesRegex(ValueError, 'needs-next already running'):
                threads.needs_next(self.c, 'TASK-1')
        known = state.read(self.c, 'threads-TASK-1')['TASK-1']['attempts']['one']['needs_next']
        with self.assertRaisesRegex(ValueError, 'configured Pad workspace does not match'):
            threads.needs_next(dict(self.c, pad_workspace='another'), 'TASK-1')
        self.assertFalse(state.read(self.c, 'needs-next')['one'].get('message_id'))
        self.assertEqual(self.pads, [])
        receipt = threads.needs_next(self.c, 'TASK-1')
        self.assertEqual(receipt['message_id'], known['message_id'])
        self.assertEqual(state.read(self.c, 'needs-next')['one']['message_id'], known['message_id'])
        self.assertEqual(len(self.sent), 1)

    def test_needs_next_ambiguous_native_send_forbids_duplicate(self):
        original = self.request
        def failing(c, verb, *args):
            if verb == 'send':
                raise ValueError('transport lost')
            return original(c, verb, *args)
        with patch.object(threads, 'request', side_effect=failing):
            with self.assertRaisesRegex(ValueError, 'transport lost'):
                threads.needs_next(self.c, 'TASK-1')
        with self.assertRaisesRegex(ValueError, 'ambiguous'):
            threads.needs_next(self.c, 'TASK-1')
        self.assertEqual(self.sent, [])

    def test_historical_ready_blocks_needs_next_after_authorized_continuation(self):
        threads.ready(self.c, 'TASK-2')
        threads.reopen(self.c, 'TASK-1', 'msg_continue')
        threads.result(self.c, 'TASK-1', 'continuation published')
        sent_before = len(self.sent)
        with self.assertRaisesRegex(ValueError, 'ready report'):
            threads.needs_next(self.c, 'TASK-1')
        self.assertEqual(len(self.sent), sent_before)

    def test_ready_retry_after_continuation_reuses_launch_receipt(self):
        first = threads.ready(self.c, 'TASK-2')
        threads.reopen(self.c, 'TASK-1', 'msg_continue')
        threads.result(self.c, 'TASK-1', 'continuation published')
        sent_before = len(self.sent)
        retry = threads.ready(self.c, 'TASK-2')
        self.assertEqual(retry['message_id'], first['message_id'])
        self.assertEqual(len(self.sent), sent_before)

    def test_needs_next_reuses_historical_supervisor_decision(self):
        state.write(self.c, 'needs-next', {'one': {
            'ref': 'TASK-1', 'slot': self.temp.name, 'channel': 'supervisor',
            'status': 'sent', 'body': 'Finished; needs next task', 'message_id': 'lane-question',
        }})
        receipt = threads.needs_next(self.c, 'TASK-1')
        self.assertEqual(receipt['message_id'], 'lane-question')
        self.assertEqual(self.sent, [])

    def test_ambiguous_historical_supervisor_reservation_blocks_explicit_needs_next(self):
        state.write(self.c, 'needs-next', {'one': {
            'ref': 'TASK-1', 'slot': self.temp.name, 'channel': 'supervisor',
            'status': 'sending', 'body': 'Finished; needs next task',
        }})
        with self.assertRaisesRegex(ValueError, 'ambiguous'):
            threads.needs_next(self.c, 'TASK-1')
        self.assertEqual(self.sent, [])
