import copy
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from fleet import cli, dispatcher, health, lanelog, launcher, quota, snapshot, state
from fleet.commands import CommandError


class ProviderQuotaTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.c = {'_state': tmp.name, 'root': tmp.name, 'repo': 'owner/repo',
                  'builder': {'resolved_model': 'default/model', 'max': 3},
                  'quota': {}, 'disk': {'path': tmp.name, 'min_free_gb': 0}}
        self.builders = [{'path': '/lane', 'terminal': 'builder', 'task': 'TASK-1',
                          'incarnation_id': 'one', 'connected': True, 'shell_ready': False}]
        self.receipt = {'terminal': 'builder', 'ref': 'TASK-1',
                        'terminal_incarnation_id': 'one', 'resolved_model': 'alternate/model'}
        state.write(self.c, 'launches', {'/lane': self.receipt})
        self.pools = {'default': {'provider': 'default', 'known': True, 'may_start': True},
                      'alternate': {'provider': 'alternate', 'known': False, 'may_start': False}}

    def collect(self):
        def quota(config):
            pool = self.pools[config['builder']['resolved_model'].split('/')[0]]
            if isinstance(pool, Exception):
                raise pool
            return copy.deepcopy(pool)
        with patch.object(snapshot.health, 'collect', return_value={
                'builders': self.builders, 'errors': []}), patch.object(
                snapshot.health, 'coordinator', return_value={}), patch.object(
                snapshot.health, 'add_pr_stalls'), patch.object(
                snapshot, '_github', return_value={}), patch.object(
                snapshot.quota, 'collect', side_effect=quota):
            return snapshot.collect(self.c)

    def test_unknown_alternate_does_not_block_default_admission(self):
        result = self.collect()
        self.assertEqual(result['quota_by_provider'], self.pools)
        self.assertTrue(snapshot.may_start(self.c, result)['may_start'])
        self.c['builder']['resolved_model'] = 'alternate/model'
        result = self.collect()
        self.assertFalse(snapshot.may_start(self.c, result)['may_start'])

    def test_cli_status_and_admission_use_the_bound_session_model_event(self):
        path = self.c['root']
        self.c.update(orca_repo_id='repo', coordinator={'terminal': 'main'})
        self.c['builder'].update(slots=[path, path + '/other-lane'], idle_seconds=600,
                                 resolved_model='prospective/model')
        overlay = Path(path, 'overlay.yml')
        overlay.write_text('compaction:\n  modelThresholds:\n    default/model: f200000\n')
        self.receipt.update(id='launch', session_dir=path, worktree={'path': path},
                            overlay=str(overlay))
        tree = {'id': 'tree', 'repoId': 'repo', 'path': path, 'branch': 'task-2-renamed'}
        terminal = {'handle': 'builder', 'worktreeId': 'tree',
                    'incarnationId': 'one', 'connected': True}
        replies = {'worktree': {'worktrees': [tree]}, ('terminal', 'list'): {'terminals': [terminal]},
                   ('terminal', 'read'): {'terminal': {}}, 'orchestration': {'run': None}}
        header = {'type': 'session', 'id': 'exact', 'cwd': path, 'timestamp': '2026-01-01T00:00:00Z'}
        event = {'type': 'model_change', 'timestamp': '2026-01-01T00:00:01Z'}
        with patch.object(cli, 'load', return_value=self.c), patch.object(
                health, 'orca', side_effect=lambda _, group, cmd, *args:
                replies.get((group, cmd), replies.get(group))), patch.object(
                health, 'coordinator', return_value={}), patch.object(
                snapshot, '_github', return_value={}), patch.object(
                quota, 'collect') as usage:
            usage.side_effect = lambda c: (
                {'provider': 'prospective', 'known': True, 'may_start': True,
                 'reason': 'capacity available', 'windows': []}
                if c['builder']['resolved_model'] == 'prospective/model'
                else self.fail('unexpected provider lookup'))
            for pin in ('default/model', None):
                self.receipt['resolved_model'] = pin
                self.receipt['session_id'] = 'exact' if pin else None
                state.write(self.c, 'launches', {path: self.receipt})
                for observed, lane_state, blocked in (
                        ('prospective/model', 'live', True), ('default/model', 'live', False),
                        ('default/different-model', 'live', False), (None, 'live', False),
                        ('prospective/model', 'pending', False),
                        ('prospective/model', 'reconciled', False),
                        ('prospective/model', 'other-reconciliation', True),
                        ('prospective/model', 'retired', False),
                        ('prospective/model', 'other-retirement', True),
                        ('prospective/model', 'residue-retired', False),
                        ('prospective/model', 'residue-unproven', True),
                        ('prospective/model', 'residue-other-retirement', True),
                        ('prospective/model', 'partial-tail', True),
                        ('prospective/model', 'wrong-header', not pin),
                        ('prospective/model', 'wrong-file', not pin)):
                    with self.subTest(pin=pin, observed=observed, lane_state=lane_state):
                        state.write(self.c, 'launch-preparations', {path: {
                            'stage': 'launch-attempted', 'session_id': 'replacement',
                            'ref': 'TASK-2'}} if lane_state == 'pending' else {})
                        state.write(self.c, 'reconciliations', {'launch': {
                            'slot': path if lane_state == 'reconciled' else path + '/other-lane',
                            'launch_id': 'launch',
                        }} if lane_state in ('reconciled', 'other-reconciliation') else {})
                        residue = lane_state.startswith('residue-')
                        state.write(self.c, 'retirements', {path: {
                            'launch_id': 'launch', 'terminal': 'builder',
                            'stage': 'shell-verified-with-residue' if residue else 'shell-verified',
                            'retired': lane_state != 'residue-unproven',
                            'terminal_incarnation_id': 'other' if 'other-retirement' in lane_state else 'one',
                        }} if residue or lane_state in ('retired', 'other-retirement') else {})
                        session_header = dict(header, id='other') if lane_state == 'wrong-header' else header
                        events = [session_header, dict(event, model=observed)] if observed else [session_header]
                        journal = Path(path, 'log_exact.jsonl')
                        if lane_state == 'wrong-file':
                            journal.unlink()
                            journal = Path(path, 'log_other.jsonl')
                        journal.write_text(''.join(json.dumps(row) + '\n' for row in events) +
                                           ('{"type":"message",' if lane_state == 'partial-tail' else ''))
                        status, gate = io.StringIO(), io.StringIO()
                        with patch('sys.argv', ['fleet', 'status']), redirect_stdout(status):
                            self.assertEqual(cli.main(), 0)
                        with patch('sys.argv', ['fleet', 'may-start']), redirect_stdout(gate):
                            self.assertEqual(cli.main(), int(blocked))
                        self.assertEqual('wrong_model: quota unknown' in status.getvalue(), blocked)
                        admission = json.loads(gate.getvalue())
                        self.assertEqual(admission['may_start'], not blocked)
                        if blocked:
                            self.assertIn('observed provider prospective, expected default',
                                          admission['reasons'][0])
                        if lane_state == 'wrong-file':
                            journal.unlink()

    @unittest.skipUnless(sys.platform == 'linux', 'disposable launch requires descriptor exec')
    def test_log_cli_admission_uses_only_the_current_panes_exact_session(self):
        path = self.c['root']
        spare = Path(path, 'spare')
        spare.mkdir()
        self.c.update(lane_log='log', orca_repo_id='repo', coordinator={'terminal': 'main'})
        self.c['builder'].update(slots=[path, str(spare)], resolved_model='prospective/model')
        self.c['quota']['max_age_seconds'] = 60
        overlay = Path(path, 'overlay.yml')
        overlay.write_text('compaction:\n  modelThresholds:\n    default/model: f200000\n')
        trees = [{'id': tree, 'repoId': 'repo', 'path': slot}
                 for slot, tree in ((path, 'tree'), (str(spare), 'spare-tree'))]
        terminal = {'handle': 'builder', 'worktreeId': 'tree', 'worktreePath': path,
                    'incarnationId': 'one'}
        for slot in self.c['builder']['slots']:
            key = state.slot_key(slot)
            with lanelog.locked(self.c, slot) as log:
                log.append('import_free', {
                    'evidence': {'disposition': 'NO-LEGACY-OCCUPANCY', 'proof': {'source': 'fixture'}},
                    'observed_slot': key, 'observed_seq': 0,
                }, expected_seq=0)
        session_dir = Path(path, 'session')
        session_dir.mkdir()
        journal = session_dir / 'log_exact.jsonl'
        with lanelog.locked(self.c, path, existing=True) as log:
            reserved = log.append('reserve', {
                'launch_id': 'launch', 'ref': 'TASK-1', 'session_id': 'exact',
                'request': {'argv': ['omp', '--model', 'alias', '--config', str(overlay), '--session-id', 'exact'],
                            'journal_dir': str(session_dir), 'worktree': 'tree',
                            'authority': {'executable': '/bin/omp'}},
            }, expected_seq=1)
            pending = log.append('dispatch_intent', {'launch_id': 'launch', 'intent': {
                'mode': 'create', 'slot': reserved.slot, 'session_id': 'exact', 'worktree': 'tree',
            }}, expected_seq=reserved.seq)
            accepted = log.append('dispatch_accepted', lanelog._native_launch_acceptance(
                pending, {'terminal': terminal}), expected_seq=pending.seq)
            header = {'type': 'session', 'id': 'exact', 'cwd': path, 'timestamp': '2026-01-01T00:00:00Z'}
            kind, proof = lanelog._launch_startup_evidence(
                accepted, path, journal.name, [json.dumps(header).encode() + b'\n'])
            started = log.append(kind, proof, expected_seq=accepted.seq)

        def native(_, group, verb, *args):
            if (group, verb) == ('worktree', 'list'):
                return {'worktrees': trees}
            if (group, verb) == ('terminal', 'list'):
                return {'terminals': [terminal]}
            self.fail(f'unexpected Orca operation: {group} {verb}')

        def usage(c):
            self.assertEqual(c['builder']['resolved_model'], 'prospective/model')
            return {'provider': 'prospective', 'known': True, 'may_start': True}

        def invoke(*args):
            out, err = io.StringIO(), io.StringIO()
            with (patch('sys.argv', ['fleet', *args]), redirect_stdout(out), redirect_stderr(err)):
                code = cli.main()
            return code, out.getvalue(), err.getvalue()

        with (patch.object(cli, 'load', return_value=self.c),
              patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': 'main'}),
              patch.object(health, 'orca', side_effect=native),
              patch.object(health, 'coordinator', return_value={'state': 'up'}),
              patch.object(launcher, '_require_log_main'),
              patch.object(launcher, 'resolve_model', return_value=self.c),
              patch.object(snapshot, '_github', return_value={'repo_id': 123}),
              patch.object(quota, 'collect', side_effect=usage)):
            reason = 'wrong_model: quota unknown'
            for observed, session_id, tail, blocked in (
                    (None, 'exact', '', False),
                    ('default/model', 'exact', '{"type":"model_change",', False),
                    ('unexpected/model', 'other', '', False),
                    ('unexpected/model', 'exact', '{"type":"message",', True)):
                with self.subTest(observed=observed, session_id=session_id):
                    events = [dict(header, id=session_id)]
                    if observed is not None:
                        events.append({'type': 'model_change', 'model': observed,
                                       'timestamp': '2026-01-01T00:00:01Z'})
                    journal.write_text(''.join(json.dumps(row) + '\n' for row in events) + tail)
                    code, output, _ = invoke('may-start')
                    self.assertEqual(code, int(blocked))
                    self.assertEqual(reason in output, blocked)
                    self.assertEqual(reason in invoke('status')[1], blocked)
            code, _, error = invoke('launch', 'TASK-2', '--slot', str(spare))
            self.assertEqual(code, 2)
            self.assertIn(reason, error)
            self.assertEqual(lanelog.read_snapshot(self.c, str(spare)).phase, 'FREE')
            with (patch.object(dispatcher, '_proposal_tasks',
                               return_value=([{'ref': 'TASK-2', 'reasons': []}], {})),
                  patch.object(dispatcher, '_sample_proposal_pools', return_value=(
                      {'TASK-2': 'prospective'},
                      {'prospective': {'may_start': True, 'fetched_at': time.time()}}))):
                code, output, _ = invoke('next', '--json')
                self.assertEqual(code, 1)
                self.assertIn(reason, output)
            # The pane and stale journal may still be visible after a verified exit.
            with lanelog.locked(self.c, path, existing=True) as log:
                log.append('settled_outcome', {**lanelog._launch_observation(started),
                    'evidence': {'disposition': 'EXITED', 'session_id': 'exact', 'terminal': 'builder',
                                 'incarnation': 'one', 'proof': {'source': 'fixture'}},
                }, expected_seq=started.seq)
            self.assertEqual(invoke('may-start')[0], 0)
            self.assertNotIn(reason, invoke('status')[1])

    def test_failed_alternate_collection_is_unknown_without_global_error(self):
        self.pools['alternate'] = CommandError('unavailable')
        result = self.collect()
        self.assertFalse(result['quota_by_provider']['alternate']['known'])
        self.assertTrue(snapshot.may_start(self.c, result)['may_start'])
        self.assertEqual(result['errors'], [])

    def test_no_alternate_preserves_single_pool_snapshot(self):
        self.receipt['resolved_model'] = 'default/model'
        state.write(self.c, 'launches', {'/lane': self.receipt})
        result = self.collect()
        self.assertNotIn('quota_by_provider', result)
        self.assertEqual(result['quota'], self.pools['default'])

    def test_replaced_receipt_never_binds_provider_to_new_incarnation(self):
        self.builders[0]['incarnation_id'] = 'replacement'
        self.assertNotIn('quota_by_provider', self.collect())

    def test_alternate_failure_backoff_is_shared_without_blocking_healthy_pool(self):
        base = Path(self.c['_state'])
        self.c['_state'] = base / 'first'
        self.c['quota'] = {'reserve_percent': 10, 'max_age_seconds': 900}
        other = {**self.c, '_state': base / 'second', 'repo': 'owner/second'}
        for project in (self.c, other):
            state.write(project, 'launches', {'/lane': self.receipt})
        reports = {'reports': [{'provider': 'default', 'fetchedAt': 1000000,
                                'limits': [{'id': 'weekly', 'amount': {'remainingFraction': .81}}]}]}
        with patch.object(snapshot.health, 'collect', return_value={
                'builders': self.builders, 'errors': []}), patch.object(
                snapshot.health, 'coordinator', return_value={}), patch.object(
                snapshot.health, 'add_pr_stalls'), patch.object(
                snapshot, '_github', return_value={}), patch.object(
                quota, 'json_run', side_effect=[reports, CommandError('429')]) as usage, patch.object(
                quota.time, 'time', return_value=1000):
            for project in (self.c, other):
                result = snapshot.collect(project)
                self.assertTrue(snapshot.may_start(project, result)['may_start'])
                self.assertFalse(result['quota_by_provider']['alternate']['known'])
                self.assertFalse(result['quota_by_provider']['alternate']['may_start'])
                self.assertEqual(result['quota_by_provider']['alternate']['error'],
                                 'OMP usage command failed')
                self.assertEqual(result['errors'], [])
            self.assertEqual([call.args[0][-1] for call in usage.call_args_list],
                             ['default', 'alternate'])

    def test_primary_command_failure_is_a_collection_error_even_during_backoff(self):
        base = Path(self.c['_state'])
        self.c['_state'] = base / 'first'
        self.c['quota'] = {'reserve_percent': 10, 'max_age_seconds': 900}
        other = {**self.c, '_state': base / 'second', 'repo': 'owner/second'}
        with patch.object(snapshot.health, 'collect', return_value={
                'builders': [], 'errors': []}), patch.object(
                snapshot.health, 'coordinator', return_value={}), patch.object(
                snapshot.health, 'add_pr_stalls'), patch.object(
                snapshot, '_github', return_value={}), patch.object(
                quota, 'json_run', side_effect=CommandError('sensitive diagnostic')) as usage, patch.object(
                quota.time, 'time', return_value=1000):
            for project in (self.c, other):
                result = snapshot.collect(project)
                self.assertFalse(snapshot.may_start(project, result)['may_start'])
                self.assertIn('quota collection unavailable', result['errors'])
                self.assertEqual(result['error_details']['quota collection unavailable'],
                                 'OMP usage command failed')
            usage.assert_called_once()
