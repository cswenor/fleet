import fcntl
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import yaml

from fleet import cli, config, lane_completion, lane_replacement, lane_retirement, lane_threads, lanelog, launcher, state


class LaneReplacementTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict('os.environ', {'XDG_STATE_HOME': str(root / 'state')}))
        self.old, self.new, self.other = (str(root / name) for name in ('old', 'new', 'other'))
        for path in (self.old, self.new, self.other):
            Path(path).mkdir()
        self.config = root / 'fleet.yml'
        self.raw = {'version': 1, 'root': str(root), 'repo': 'test/project', 'orca_repo_id': 'repo',
                    'pad_workspace': 'pad', 'lane_log': 'log', 'orca': '/scratch/orca',
                    'builder': {'slots': [self.old, self.other], 'rules_file': 'AGENTS.md',
                                'model': 'openai-codex/gpt-6.2-sol', 'resolved_model': 'openai-codex/gpt-6.2-sol'},
                    'coordinator': {'terminal': 'main', 'run': 'run_test'}}
        self.save_config()
        self.c = config.load(self.config)
        self.trees = [{'id': name, 'path': path, 'repoId': 'repo', 'hostId': 'local', 'isArchived': False}
                      for name, path in zip(('old-tree', 'new-tree', 'other-tree'), (self.old, self.new, self.other))]
        self.panes = []
        self.truncated = False
        self.note = 'TASK-1 abandon: Launch: launch Seq: 5\nApproved-By: Main\nNext-Action: Recover the old checkout.'
        self.proc = root / 'proc'
        (self.proc / 'self').mkdir(parents=True)
        (self.proc / 'self/cmdline').write_bytes(b'test\x00')
        (self.proc / 'self/mountinfo').write_text(f'1 2 0:1 / {self.proc} rw - proc proc rw\n')
        self.journal = root / 'journals'
        self.journal.mkdir()
        self.enterContext(patch.object(lane_replacement, '_PROC', self.proc))
        self.enterContext(patch.object(lane_replacement.sys, 'platform', 'linux'))
        self.enterContext(patch.object(lane_replacement.steering, '_main', return_value='main'))
        self.enterContext(patch.object(lane_replacement, 'orca', side_effect=self.orca))
        self.enterContext(patch.object(lane_replacement, 'json_run', side_effect=self.external))
        self.armed = False
        self.enterContext(patch.object(lane_retirement, 'gh', side_effect=self.github))

    def save_config(self):
        self.config.write_text(yaml.safe_dump(self.raw))

    def external(self, args, _cwd):
        if args[:3] == ['omp', 'session', 'lease']:
            return {'unknown': [], 'held': []}
        if args[:5] == ['pad', '--workspace', 'pad', 'item', 'comments']:
            return [{'id': 'comment', 'workspace_id': 'p', 'item_id': 'i', 'body': self.note}]
        self.fail(f'unexpected external call {args[0]}')

    def orca(self, _c, noun, verb, *args):
        self.assertEqual(verb, 'list')  # No input, close or create calls.
        self.assertIn('--environment', args)
        field, rows = ('worktrees', self.trees) if noun == 'worktree' else ('terminals', self.panes)
        return {field: rows, 'totalCount': len(rows), 'truncated': self.truncated,
                'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}

    def github(self, _c, *args):
        if args == ('api', 'https://api.github.com/repos/test/project'):
            return {'id': 42, 'full_name': 'test/project'}
        if args[:3] == ('api', '--paginate', '--slurp'):
            return [[{'state': 'open', 'number': 7, 'base': {'repo': {'id': 42}},
                      'head': {'ref': 'task-1', 'repo': {'id': 42}, 'sha': 'head'}}]]
        if args[:2] == ('api', 'graphql'):
            return {'data': {'repository': {'databaseId': 42, 'pullRequest': {
                'state': 'OPEN', 'headRefOid': 'head', 'headRefName': 'task-1',
                'headRepository': {'databaseId': 42}, 'mergeQueueEntry': None,
                'autoMergeRequest': {'enabledAt': 'now'} if self.armed else None,
            }}}}
        self.fail('unexpected GitHub action')

    def start(self, *, confirmed=True):
        key = state.slot_key(self.old)
        with lanelog.locked(self.c, self.old) as log:
            log.append('import_free', {'observed_slot': key, 'observed_seq': 0, 'evidence': {
                'disposition': 'NO-LEGACY-OCCUPANCY', 'proof': {'source': 'fixture'},
            }}, expected_seq=0)
            log.append('reserve', {'launch_id': 'launch', 'ref': 'TASK-1', 'session_id': 'uuid',
                       'request': {'worktree': 'old-tree', 'journal_dir': str(self.journal),
                                   'branch': 'task-1', 'repo': 'test/project', 'repo_id': 42,
                                   'run': 'run_test', 'pad_workspace': 'pad', 'pad_workspace_id': 'p',
                                   'pad_item_id': 'i', 'argv': ['/bin/omp', '--session-id', 'uuid'],
                                   'pty_process': 'exec-omp', 'authority': {'executable': '/bin/omp',
                                                                          'file_identity': [1, 2, 3, 4]},
                                   }}, expected_seq=1)
            pending = log.append('dispatch_intent', {'launch_id': 'launch', 'intent': {
                'mode': 'create', 'slot': key, 'session_id': 'uuid', 'worktree': 'old-tree',
            }}, expected_seq=2)
            accepted = log.append('dispatch_accepted', lanelog._native_launch_acceptance(pending, {'terminal': {
                'handle': 'old-pane', 'incarnationId': 'old-inc', 'worktreeId': 'old-tree',
            }}), expected_seq=3)
            return log.append('started' if confirmed else 'startup_unconfirmed', {
                **lanelog._launch_observation(accepted),
                **({'proof': {'source': 'fixture'}} if confirmed else {'reason': 'journal not confirmed'}),
            }, expected_seq=4)

    def abandon(self, seq=5, **kwargs):
        return lane_replacement.abandon(self.c, self.old, 'launch', seq, 'comment', **kwargs)

    def test_outside_exit_keeps_wip_and_config_cannot_readd_retired_path(self):
        lane = self.start()
        name, attempt = lane_threads._read_attempt(self.c, lane)
        attempt['steering'] = {'token': {'status': 'sent', 'message_id': 'msg_1'}}
        state.write(self.c, name, attempt)
        wip = Path(self.old) / 'user-wip'
        wip.write_text('leave intact')
        with self.assertRaisesRegex(ValueError, 'custody: msg_1'):
            self.abandon()
        self.note += '\nmsg_1: Carry the requested changes into the fresh brief.'
        with patch.object(lane_completion, 'select_merge', return_value={'kind': 'merge', 'pr': 7}):
            self.assertEqual(self.abandon(pr=7)['completion']['pr'], 7)
        abandoned = lanelog.read_snapshot(self.c, self.old)
        self.assertEqual((abandoned.phase, abandoned.seq), ('ABANDONED', 6))
        self.assertEqual(abandoned.evidence['outstanding_messages'], ['msg_1'])
        self.assertEqual(state.read(self.c, name), attempt)
        self.assertEqual(wip.read_text(), 'leave intact')
        with self.assertRaisesRegex(ValueError, 'permanently abandoned'):
            config.load(self.config)
        with patch('builtins.print') as output, patch('sys.argv', [
            'fleet', '--config', str(self.config), 'lane-slot', 'enroll', '--slot', self.new,
        ]):
            self.assertEqual(cli.main(), 0)
        self.assertEqual(json.loads(output.call_args.args[0])['seq'], 1)
        with self.assertRaisesRegex(ValueError, 'no prior lane log'):
            lane_replacement.enroll(self.c, self.new)
        self.raw['builder']['slots'] = [self.new]
        self.save_config()
        replaced = config.load(self.config)
        self.assertEqual(launcher._lane_admission(replaced, 'TASK-2', self.new)[self.new].phase, 'FREE')
        self.assertEqual(lanelog.read_snapshot(replaced, self.old), abandoned)

    def test_unconfirmed_never_counts_as_completion(self):
        self.start(confirmed=False)
        with self.assertRaisesRegex(ValueError, 'accepted STARTED'):
            self.abandon(pr=7)
        self.assertIsNone(self.abandon()['completion'])

    def test_stale_identity_publication_and_unknown_inventory_leave_log_unchanged(self):
        before = self.start()
        with self.assertRaisesRegex(ValueError, 'exact STARTED or UNCONFIRMED'):
            self.abandon(4)
        self.armed = True
        with self.assertRaisesRegex(ValueError, 'PR #7.*armed'):
            self.abandon()
        self.armed, self.truncated = False, True
        with self.assertRaisesRegex(ValueError, 'complete local Orca roster'):
            self.abandon()
        self.assertEqual(lanelog.read_snapshot(self.c, self.old), before)

    def test_old_pane_cannot_be_hidden_by_lost_worktree_membership(self):
        before = self.start()
        self.panes.append({'executionHostId': 'local', 'worktreeId': None, 'worktreePath': None,
                           'handle': 'old-pane', 'incarnationId': 'old-inc', 'connected': False})
        with self.assertRaisesRegex(ValueError, 'no recorded pane'):
            self.abandon()
        self.assertEqual(lanelog.read_snapshot(self.c, self.old), before)

    def test_recorded_next_report_requires_message_custody(self):
        before = self.start()
        name, attempt = lane_threads._read_attempt(self.c, before)
        attempt['next_report'] = {'recorded': True, 'status': 'sent', 'message_id': 'msg_next'}
        state.write(self.c, name, attempt)
        with self.assertRaisesRegex(ValueError, 'custody: msg_next'):
            self.abandon()
        self.assertEqual(lanelog.read_snapshot(self.c, self.old), before)
        self.note += '\nmsg_next: Resolve the outstanding readiness decision.'
        self.abandon()
        self.assertEqual(lanelog.read_snapshot(self.c, self.old).evidence['outstanding_messages'], ['msg_next'])

    def test_unknown_pane_membership_withholds_enrollment(self):
        self.panes.append({'executionHostId': 'local', 'worktreeId': 'unknown', 'worktreePath': None,
                           'handle': 'new-pane', 'incarnationId': 'new-inc'})
        with self.assertRaisesRegex(ValueError, 'known local pane membership'):
            lane_replacement.enroll(self.c, self.new)
        with self.assertRaises(FileNotFoundError):
            lanelog.read_snapshot(self.c, self.new)

    @unittest.skipUnless(hasattr(fcntl, 'F_SETLEASE'), 'requires Linux file leases')
    def test_non_omp_journal_writer_blocks_abandonment(self):
        before = self.start()
        with (self.journal / 'journal.jsonl').open('wb'):
            with self.assertRaisesRegex(ValueError, 'journal writer'):
                self.abandon()
        self.assertEqual(lanelog.read_snapshot(self.c, self.old), before)
        self.assertEqual(self.abandon()['phase'], 'ABANDONED')

    @unittest.skipUnless(hasattr(fcntl, 'F_SETLEASE'), 'requires Linux file leases')
    def test_write_break_request_during_append_leaves_log_unchanged(self):
        before = self.start()
        journal = self.journal / 'journal.jsonl'
        journal.touch()
        append = lanelog._LockedLog.append

        def overlap(log, kind, payload, **kwargs):
            with self.assertRaises(BlockingIOError):
                fd = os.open(journal, os.O_WRONLY | os.O_NONBLOCK)
                os.close(fd)
            return append(log, kind, payload, **kwargs)

        with patch.object(lanelog._LockedLog, 'append', overlap):
            with self.assertRaisesRegex(ValueError, 'lease no longer stable'):
                self.abandon()
        self.assertEqual(lanelog.read_snapshot(self.c, self.old), before)
        self.assertEqual(self.abandon()['phase'], 'ABANDONED')

    def test_enrollment_refuses_occupied_path_without_journal_write(self):
        self.panes.append({'executionHostId': 'local', 'worktreeId': 'new-tree', 'worktreePath': None,
                           'handle': 'new-pane', 'incarnationId': 'new-inc'})
        with self.assertRaisesRegex(ValueError, 'vacant slot'):
            lane_replacement.enroll(self.c, self.new)
        with self.assertRaises(FileNotFoundError):
            lanelog.read_snapshot(self.c, self.new)
