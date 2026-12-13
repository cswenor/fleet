from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import shlex
import tempfile
import unittest
from unittest.mock import patch

from fleet import cli, health, lane_import, lane_threads, lanelog, mailbox, snapshot, state, supervisor, threads


class LaneSupervisorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.a, self.b = str(root / 'left'), str(root / 'right')
        for path in (self.a, self.b):
            Path(path).mkdir()
        self.directory = root / 'state'
        self.directory.mkdir(mode=0o700)
        self.c = {'lane_log': 'log', '_state': self.directory, 'root': str(root),
                  'repo': 'owner/scratch', 'orca_repo_id': 'scratch', 'pad_workspace': 'scratch',
                  '_path': str(root / 'config with spaces.yml'),
                  'builder': {'slots': [self.a, self.b], 'max': 2},
                  'coordinator': {'terminal': 'main', 'run': 'run-scratch', 'wake': False},
                  'interval_seconds': 60, 'disk': {'path': str(root), 'min_free_gb': 0}}
        lane_import.import_legacy({**self.c, '_state': root / 'unused'}, self.directory)
        # If any old lane authority is consulted at all, parsing fails.
        for key in ('supervisor', 'launches', 'last-launch', 'launch-preparations',
                    'retirements', 'needs-next'):
            (self.directory / (key + '.json')).write_text('not JSON')
        self.trees = [{'id': tree, 'path': path, 'repoId': 'scratch'}
                      for tree, path in (('left', self.a), ('right', self.b))]
        self.terminals = []
        self.inventory_omitted = []

    def run_cli(self, *args):
        def native(_, group, verb, *rest):
            if (group, verb) == ('worktree', 'list'):
                return {'worktrees': self.trees}
            if (group, verb) == ('terminal', 'list'):
                return {'terminals': self.terminals,
                        'hostScope': {'omittedHostIds': self.inventory_omitted}}
            raise AssertionError(f'unexpected Orca command: {group} {verb}')

        out, err = StringIO(), StringIO()
        with (patch('sys.argv', ['fleet', *args]),
              patch.object(cli, 'load', return_value=self.c),
              patch.object(health, 'orca', side_effect=native),
              patch.object(health, 'coordinator', return_value={}),
              patch.object(snapshot, '_github', return_value={'repo_id': 123}),
              patch.object(snapshot.quota, 'collect', return_value={'may_start': True}),
              patch('fleet.supervisor.enqueue', side_effect=AssertionError('unexpected delivery')),
              patch('fleet.supervisor.push', side_effect=AssertionError('unexpected push')),
              redirect_stdout(out), redirect_stderr(err)):
            return cli.main(), out.getvalue(), err.getvalue()

    def observe(self):
        before = {p.name: p.read_bytes() for p in self.directory.iterdir()}
        code, out, err = self.run_cli('serve', '--once', '--no-deliver')
        self.assertEqual(code, 0, err)
        view = json.loads(out)['lane_log']
        saved = state.read(self.c, 'snapshot')
        self.assertEqual(saved['lane_log'], view)
        for error in view['errors']:
            self.assertIn(error, saved['errors'])
        after = {p.name: p.read_bytes() for p in self.directory.iterdir()}
        after.pop('snapshot.json')
        before.pop('snapshot.json', None)
        before.setdefault('supervisor.lock', b'')
        self.assertEqual(after, before)
        return view

    def dispatch(self, *, accepted=False, started=False):
        with lanelog.locked(self.c, self.a, existing=True) as log:
            reserved = log.append('reserve', {'launch_id': 'L', 'ref': 'TASK-1',
                                  'session_id': 'S', 'request': {'argv': ['omp', '--session-id', 'S'],
                                  'journal_dir': '/journal', 'authority': {'id': 'approved'},
                                  'worktree': 'left', 'pty_process': 'exec-omp',
                                  'run': 'run-scratch', 'pad_workspace': 'scratch'}}, expected_seq=1)
            pending = log.append('dispatch_intent', {'launch_id': 'L', 'intent': {
                'mode': 'create', 'slot': reserved.slot, 'session_id': 'S', 'worktree': 'left'}},
                expected_seq=reserved.seq)
            if accepted or started:
                dispatched = log.append('dispatch_accepted', lanelog._launch_acceptance(
                    pending, 'pane', 'exact', {'source': 'native'}), expected_seq=pending.seq)
            if started:
                return log.append('started', {'launch_id': 'L', 'observed_slot': dispatched.slot,
                                             'observed_seq': dispatched.seq, 'observed_session_id': 'S',
                                             'proof': {'source': 'journal'}}, expected_seq=dispatched.seq)

    def test_imported_free_then_in_flight_withholds_even_with_another_free_slot(self):
        view = self.observe()
        self.assertEqual([row['phase'] for row in view['lanes']], ['FREE', 'FREE'])
        self.assertTrue(view['lane_capacity_available'])
        self.dispatch()
        view = self.observe()
        self.assertEqual([row['phase'] for row in view['lanes']], ['DISPATCHING', 'FREE'])
        self.assertEqual(view['lanes'][0]['seq'], 3)
        self.assertEqual(view['lanes'][0]['launch_id'], 'L')
        self.assertEqual(view['occupied'], 1)
        self.assertFalse(view['lane_capacity_available'])

    def test_busy_absent_invalid_and_unimported_folds_are_not_vacant(self):
        with lanelog.locked(self.c, self.a, existing=True):
            view = self.observe()
        self.assertEqual(view['lanes'][0]['reason'], 'slot lease busy')
        self.assertFalse(view['lane_capacity_available'])
        path = self.directory / (state.slot_key(self.a) + '.jsonl')
        for raw in (None, b'{broken}\n', b'{uncommitted'):
            with self.subTest(raw=raw):
                if raw is None:
                    path.unlink()
                else:
                    path.write_bytes(raw)
                view = self.observe()
                self.assertEqual([row['phase'] for row in view['lanes']], ['UNAVAILABLE', 'FREE'])
                self.assertFalse(view['lane_capacity_available'])

    def test_inventory_may_veto_but_cannot_replace_the_fold(self):
        pane = {'handle': 'pane', 'incarnationId': 'exact',
                'worktreeId': 'left', 'worktreePath': self.a}
        self.terminals = [pane]
        view = self.observe()
        self.assertEqual(view['lanes'][0]['phase'], 'UNAVAILABLE')
        self.assertEqual(view['lanes'][0]['folded_phase'], 'FREE')
        self.assertFalse(view['lane_capacity_available'])

        self.dispatch(accepted=True)
        view = self.observe()
        self.assertEqual(view['lanes'][0]['phase'], 'DISPATCHED')
        self.assertTrue(view['lane_capacity_available'])
        for observed in ([], [{**pane, 'incarnationId': 'replacement'}], [pane, pane]):
            with self.subTest(observed=observed):
                self.terminals = observed
                view = self.observe()
                self.assertEqual(view['lanes'][0]['phase'], 'UNAVAILABLE')
                self.assertEqual(view['occupied'], 1)
                self.assertFalse(view['lane_capacity_available'])
        self.inventory_omitted = ['missing-host']
        view = self.observe()
        self.assertEqual([row['phase'] for row in view['lanes']], ['UNAVAILABLE'] * 2)
        self.assertFalse(view['lane_capacity_available'])

    def test_attributed_native_conflict_does_not_hide_unrelated_free_slot(self):
        self.terminals = [{'handle': 'pane', 'incarnationId': 'new',
                           'worktreeId': 'new-left', 'worktreePath': self.a}]
        view = self.observe()
        self.assertEqual([row['phase'] for row in view['lanes']], ['UNAVAILABLE', 'FREE'])
        self.assertIn('membership', view['lanes'][0]['reason'])
        self.assertFalse(view['lane_capacity_available'])

        self.terminals = []
        self.trees.append({**self.trees[0], 'id': 'new-left'})
        view = self.observe()
        self.assertEqual([row['phase'] for row in view['lanes']], ['UNAVAILABLE', 'FREE'])
        self.assertIn('registration', view['lanes'][0]['reason'])
        self.assertFalse(view['lane_capacity_available'])

    def test_status_and_admission_use_the_supervised_fold(self):
        for in_flight in (False, True):
            with self.subTest(in_flight=in_flight):
                if in_flight:
                    self.dispatch()
                view = self.observe()
                status, output, err = self.run_cli('status', '--json')
                self.assertEqual(status, int(in_flight), err)
                self.assertEqual(json.loads(output)['lane_log'], view)
                admission, output, err = self.run_cli('may-start', '--json')
                self.assertEqual(admission, int(in_flight), err)
                result = json.loads(output)
                self.assertEqual(result['lane_log'], view)
                self.assertEqual(result['may_start'], not in_flight)
                if in_flight:
                    self.assertTrue(any('dispatch input is unresolved' in r for r in result['reasons']))

    def test_main_wait_preserves_native_batch_even_during_unresolved_dispatch(self):
        self.dispatch()
        letters = [{'id': 'msg_question', 'type': 'question', 'from_handle': 'pane'},
                   {'id': 'msg_status', 'type': 'status', 'from_handle': 'pane'}]

        def request(_, verb, *args, **kwargs):
            if verb == 'run-current':
                return {'run': {'id': 'run-scratch', 'coordinator_handle': 'main'}}
            if verb == 'check':
                self.assertIn('run-scratch', args)
                return {'runId': 'run-scratch', 'deliveryId': 'delivery_native',
                        'messages': letters, 'count': len(letters), 'timedOut': False}
            self.assertEqual(verb, 'inbox')
            return {'messages': [], 'count': 0}

        with (patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': 'main', 'XDG_STATE_HOME': str(self.directory)}),
              patch.object(mailbox, 'request', side_effect=request)):
            code, out, err = self.run_cli('wait', '--timeout', '1')
        self.assertEqual(code, 0, err)
        batch, = json.loads(out)['batches']
        self.assertEqual(batch['deliveryId'], 'delivery_native')
        self.assertEqual([m['id'] for m in batch['messages']], [m['id'] for m in letters])

    def test_only_exact_idle_reply_wakes_and_lost_send_is_not_replayed(self):
        lane = self.dispatch(started=True)
        self.terminals = [{'handle': 'pane', 'incarnationId': 'exact',
                           'worktreeId': 'left', 'worktreePath': self.a}]
        name, attempt = lane_threads._read_attempt(self.c, lane)
        question = {'thread_id': 'thread/question', 'message_id': 'msg_question', 'status': 'sent',
                    'subject': 'TASK-1: decision'}
        state.write(self.c, name, {**attempt, 'recorded': True, 'question': question})
        reply = {'id': 'msg_reply', 'thread_id': question['thread_id'], 'from_handle': 'main',
                 'to_handle': 'pane', 'run_id': 'run-scratch', 'type': 'status', 'subject': question['subject'],
                 'body': 'Proceed', 'created_at': '2026-01-01T00:00:00Z'}
        self.c['coordinator']['unwakeable_after_seconds'] = float('inf')

        def lose_after_intent(_, *args):
            self.assertEqual(args[:4], ('terminal', 'send', '--terminal', 'pane'))
            self.assertIn(shlex.quote(self.c['_path']), args[5])
            with self.assertRaises(state.LauncherBusy), lanelog.locked(self.c, self.a, existing=True):
                self.fail('send must hold the lane lease')
            memo = state.read(self.c, 'log-supervisor')['builder_wakes'][self.a]
            wake, = memo['attempts'].values()
            self.assertEqual((wake['status'], wake['reply_id']), ('attempted', 'msg_reply'))
            raise ValueError('transport lost after send')

        with (patch.object(threads, 'request', return_value={'messages': [reply], 'count': 1}),
              patch.object(lane_threads, '_live'),
              patch.object(health, 'builder_wake_proof', side_effect=ValueError('composer draft')) as idle,
              patch.object(supervisor, 'orca', side_effect=lose_after_intent) as send):
            self.assertEqual(self.run_cli('serve', '--once')[0], 0)
            idle.assert_not_called()  # In-thread status is not a native reply.
            reply['subject'] = 'Re: ' + question['subject']
            self.assertEqual(self.run_cli('serve', '--once')[0], 0)
            idle.assert_called_once()
            send.assert_not_called()
            idle.side_effect = None
            idle.return_value = {'ui': 'idle', 'composer': 'empty'}
            with lanelog.locked(self.c, self.a, existing=True):
                self.assertEqual(self.run_cli('serve', '--once')[0], 0)
            self.assertEqual(self.run_cli('serve', '--once', '--no-deliver')[0], 0)
            send.assert_not_called()
            self.assertEqual(self.run_cli('serve', '--once')[0], 0)
            self.assertEqual(self.run_cli('serve', '--once')[0], 0)
            send.assert_called_once()
        memo = state.read(self.c, 'log-supervisor')['builder_wakes'][self.a]
        self.assertEqual([r['status'] for r in memo['attempts'].values()], ['unknown'])
