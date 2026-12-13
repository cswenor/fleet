from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from fleet import cli, critical_path, dispatcher, health, lane_import, lanelog, launcher, mailbox, relays, snapshot, state
from fleet.commands import CommandError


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
                  'repo': 'owner/scratch', 'orca_repo_id': 'scratch',
                  'builder': {'slots': [self.a, self.b], 'max': 2, 'resolved_model': 'default/model'},
                  'pad': {'statuses': {'not_started': ['open'], 'in_progress': ['in-progress'],
                                       'terminal': ['done']}},
                  'coordinator': {'terminal': 'main', 'run': 'run-scratch'},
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
        self.main = {'state': 'up', 'incarnation_id': 'main-inc'}
        self.strict_main = None
        self.run_id = 'run-scratch'
        self.run_owner = 'main'
        self.on_run_read = None
        self.github = {'repo_id': 123}
        self.quota = {'may_start': True}
        self.quota_by_provider = {}

    def run_cli(self, *args):
        def native(_, group, verb, *rest):
            if (group, verb) == ('worktree', 'list'):
                return {'worktrees': self.trees}
            if (group, verb) == ('terminal', 'list'):
                return {'terminals': self.terminals,
                        'hostScope': {'omittedHostIds': self.inventory_omitted}}
            if group == 'orchestration' and verb in ('run-show', 'run-current'):
                if callback := self.on_run_read:
                    self.on_run_read = None
                    callback()
                if self.run_id is None:
                    raise CommandError('run_not_found')
                return {'run': {'id': self.run_id, 'coordinator_handle': self.run_owner}}
            raise AssertionError(f'unexpected Orca command: {group} {verb}')

        out, err = StringIO(), StringIO()
        with (patch('sys.argv', ['fleet', *args]),
              patch.object(cli, 'load', return_value=self.c),
              patch.object(health, 'orca', side_effect=native),
              patch.object(launcher, 'orca', side_effect=native),
              patch.object(launcher, 'require_descriptor_exec'),
              patch.object(health, 'coordinator', side_effect=lambda _, require_current_agent=False:
                           (self.strict_main if require_current_agent else None) or self.main),
              patch.object(snapshot, '_github', return_value=self.github),
              patch.object(snapshot.quota, 'collect', side_effect=lambda c: self.quota_by_provider.get(
                  c['builder']['resolved_model'].split('/')[0], self.quota)),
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

    def dispatch(self, *, accepted=False):
        with lanelog.locked(self.c, self.a, existing=True) as log:
            reserved = log.append('reserve', {'launch_id': 'L', 'ref': 'TASK-1',
                                  'session_id': 'S', 'request': {'argv': ['omp', '--session-id', 'S'],
                                  'journal_dir': '/journal', 'authority': {'id': 'approved'},
                                  'worktree': 'left'}}, expected_seq=1)
            pending = log.append('dispatch_intent', {'launch_id': 'L', 'intent': {
                'mode': 'create', 'slot': reserved.slot, 'session_id': 'S', 'worktree': 'left'}},
                expected_seq=reserved.seq)
            if accepted:
                log.append('dispatch_accepted', lanelog._launch_acceptance(
                    pending, 'pane', 'exact', {'source': 'native'}), expected_seq=pending.seq)

    def proposal_pad(self, _, *args):
        if args[:2] == ('item', 'list'):
            return [{'ref': f'TASK-{i}', 'title': f'Task {i}', 'parent_ref': f'PLAN-{i}',
                     'created_at': str(i), 'fields': {'status': 'open', 'priority': 'high'}}
                    for i in (1, 2)]
        if args[:2] == ('item', 'show') and args[2] in ('PLAN-1', 'PLAN-2'):
            return {'ref': args[2], 'fields': {'status': 'active'}}
        if args[:2] == ('item', 'deps'):
            return []
        self.fail(f'unexpected Pad call: {args}')

    def test_log_next_uses_journal_claims_and_vacant_worktrees(self):
        with (patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': 'main'}),
              patch.object(dispatcher, 'pad', side_effect=self.proposal_pad)):
            code, out, err = self.run_cli('next')
            self.assertEqual(code, 0, err)
            self.assertIn(f'Proposed: TASK-1 --slot {self.a}', out)
            self.assertIn('verified vacant worktree', out)
            self.dispatch()
            code, out, err = self.run_cli('next', '--json')
            self.assertEqual(code, 1, err)
            data = json.loads(out)
            self.assertIsNone(data['proposal'])
            self.assertIn('unresolved ownership or native input', ' '.join(data['admission']['reasons']))

            with lanelog.locked(self.c, self.a, existing=True) as log:
                lane = log.snapshot()
                lane = log.append('dispatch_accepted', lanelog._launch_acceptance(
                    lane, 'pane', 'exact', {'source': 'native'}), expected_seq=lane.seq)
            code, out, err = self.run_cli('next', '--json')
            self.assertEqual(code, 0, err)
            data = json.loads(out)
            self.assertEqual(data['proposal'], {'slot': self.b, 'ref': 'TASK-2'})
            self.assertIn('current lane log', ' '.join(data['tasks'][0]['reasons']))
            self.assertEqual(data['slots'][0]['reasons'], ['slot is DISPATCHED'])

            with lanelog.locked(self.c, self.a, existing=True) as log:
                exact = {'launch_id': lane.launch_id, 'session_id': lane.session_id,
                         'terminal': lane.terminal, 'incarnation': lane.incarnation}
                lane = log.append('settled_outcome', {**lanelog._launch_observation(lane), 'evidence': {
                    **exact, 'disposition': 'EXITED', 'proof': {'source': 'native'},
                    'completion': {'kind': 'park', 'finished_ref': 'TASK-1'}}}, expected_seq=lane.seq)
                log.append('release', {'launch_id': lane.launch_id, 'shell': {
                    **exact, 'observed_slot': lane.slot, 'observed_seq': lane.seq,
                    'state': 'WITNESSED-CLOSED', 'proof': {'source': 'native'}}}, expected_seq=lane.seq)
            code, out, err = self.run_cli('next', '--json')
            self.assertEqual(code, 0, err)
            data = json.loads(out)
            self.assertEqual(data['proposal'], {'slot': self.a, 'ref': 'TASK-2'})
            self.assertIn('different task after log-mode retirement', ' '.join(data['tasks'][0]['reasons']))

    def test_log_next_checks_quota_for_each_eligible_tasks_plan_provider(self):
        self.c['builder']['plan_models'] = {'PLAN-1': {'model': 'alternate/model', 'thinking': 'medium'}}
        with (patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': 'main'}),
              patch.object(dispatcher, 'pad', side_effect=self.proposal_pad)):
            for blocked, wanted in (('alternate', 'TASK-2'), ('default', 'TASK-1')):
                with self.subTest(blocked=blocked):
                    self.quota_by_provider = {blocked: {'may_start': False, 'reason': 'quota reserve reached'}}
                    code, out, err = self.run_cli('next', '--json')
                    self.assertEqual(code, 0, err)
                    result = json.loads(out)
                    self.assertEqual(result['proposal']['ref'], wanted)
                    rejected = next(task for task in result['tasks'] if task['ref'] != wanted)
                    self.assertIn(f'{blocked}: quota reserve reached', rejected['reasons'])

            self.quota_by_provider['alternate'] = {'may_start': False, 'reason': 'quota reserve reached'}
            code, out, err = self.run_cli('next', '--json')
            self.assertEqual(code, 1, err)
            self.assertIsNone(json.loads(out)['proposal'])

    def test_log_next_reads_lane_capacity_after_pad_dependencies(self):
        self.c['builder']['max'] = 1

        def pad(c, *args):
            if args == ('item', 'deps', 'TASK-1'):
                self.dispatch(accepted=True)
            return self.proposal_pad(c, *args)

        with (patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': 'main'}),
              patch.object(dispatcher, 'pad', side_effect=pad)):
            code, out, err = self.run_cli('next', '--json')
            self.assertEqual(code, 1, err)
            result = json.loads(out)
            self.assertIsNone(result['proposal'])
            self.assertIn('builder cap reached in the lane log', ' '.join(result['admission']['reasons']))

    def test_log_relay_assessment_uses_dispatch_intent_and_refuses_a_replaced_pane(self):
        self.dispatch(accepted=True)
        with lanelog.locked(self.c, self.a, existing=True) as log:
            lane = log.snapshot()

        def relay(at):
            return {'created_at': datetime.fromtimestamp(at, timezone.utc).isoformat(),
                    'type': 'status', 'to_handle': 'pane', 'from_handle': 'main',
                    'run_id': self.c['coordinator']['run'], 'body': '[fleet owner/scratch] notice'}

        def native(_, verb, *args):
            if verb == 'run-current':
                return {'run': {'id': self.run_id, 'coordinator_handle': self.run_owner}}
            self.assertEqual((verb, *args), ('inbox', '--terminal', 'pane', '--limit', '1000'))
            return {'messages': [relay(lane.dispatch_intent_at - 10), relay(lane.dispatch_intent_at)]}

        pane = {'handle': 'pane', 'worktreePath': self.a, 'worktreeId': 'left',
                'incarnationId': 'exact', 'connected': True, 'orphaned': False}
        args = ('relays', 'clear-stale', '--terminal', 'pane', '--dry-run')
        with (patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': 'main'}),
              patch.object(relays, 'request', side_effect=native),
              patch.object(relays, 'orca', return_value={'terminal': pane})):
            code, out, err = self.run_cli(*args)
            self.assertEqual(code, 0, err)
            data = json.loads(out)
            self.assertEqual(data['stale_relays'], 1)
            self.assertFalse(data['would_be_all_stale'])
            self.assertFalse(data['mutation_supported'])
            pane['incarnationId'] = 'replacement'
            code, out, err = self.run_cli(*args)
            self.assertEqual(code, 2)
            self.assertIn('current journal terminal incarnation', err)

    def test_log_critical_path_manages_only_matching_github_designations(self):
        now = time.time()
        state.write(self.c, 'snapshot', {'repo': self.c['repo'], 'generated_at': now,
                                       'github': self.github, 'collection': {'finished_at': now}})
        with (patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': 'main'}),
              patch.object(critical_path, 'gh', return_value={
                  'id': 123, 'url': 'https://api.github.com/repos/owner/scratch'}) as repo):
            for args, expected in ((('add', '42'), [42]), (('list',), [42]), (('remove', '42'), [])):
                code, out, err = self.run_cli('critical-path', *args)
                self.assertEqual(code, 0, err)
                self.assertEqual(json.loads(out), expected)
            repo.return_value['id'] = 456
            code, _, err = self.run_cli('critical-path', 'add', '42')
            self.assertEqual(code, 2)
            self.assertIn('No fresh matching GitHub.com snapshot', err)
            self.assertEqual(state.read(self.c, 'critical-path'), {'repo_id': 123, 'prs': []})

    def test_log_mode_still_refuses_legacy_mutations_and_supervisor_delivery(self):
        for args in (
            ('restart', 'TASK-2', '--slot', self.a, '--finished-ref', 'TASK-1'),
            ('relaunch', 'TASK-1', '--slot', self.a, '--reason', 'replace'),
            ('carry', '--slot', self.a, '--launch', 'L', '--ref', 'TASK-2', '--evidence', 'approved'),
            ('park-reconcile', '--launch', 'L', '--evidence', 'approved'),
            ('review-bot', 'status'),
            ('serve', '--once'),
        ):
            with self.subTest(args=args):
                code, _, err = self.run_cli(*args)
                self.assertEqual(code, 2)
                self.assertIn('requires --no-deliver' if args[0] == 'serve' else
                              'command unavailable in disposable log mode', err)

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

    def test_status_uses_the_supervised_fold(self):
        for in_flight in (False, True):
            with self.subTest(in_flight=in_flight):
                if in_flight:
                    self.dispatch()
                view = self.observe()
                status, output, err = self.run_cli('status', '--json')
                self.assertEqual(status, int(in_flight), err)
                self.assertEqual(json.loads(output)['lane_log'], view)

    def assertAdmission(self, reason=None):
        code, out, err = self.run_cli('may-start', '--json')
        self.assertEqual(code, int(reason is not None), err)
        result = json.loads(out)
        self.assertEqual(result['may_start'], reason is None)
        if reason is not None:
            self.assertIn(reason, ' '.join(result['reasons']))
        else:
            self.assertEqual(result['reasons'], [])

    def test_plain_admission_requires_positive_main_and_exact_run_binding(self):
        self.assertAdmission()
        before = {p.name: p.read_bytes() for p in self.directory.iterdir()}
        for main in ({}, {'state': 'down'}, {'state': 'suspect'}, {'state': 'unknown'}):
            with self.subTest(main=main):
                self.main = main
                self.assertAdmission('configured Main not proven up')
        self.main = {'state': 'up', 'incarnation_id': 'main-inc'}
        self.run_id = None
        self.assertAdmission('configured Main Run binding unproven')
        self.run_id = 'run-other'
        self.assertAdmission('configured Main Run binding unproven')
        self.run_id = 'run-scratch'
        self.run_owner = 'old-main'
        self.assertAdmission('configured Main Run binding unproven')
        after = {p.name: p.read_bytes() for p in self.directory.iterdir()}
        self.assertEqual(after, before)

    def test_plain_admission_cannot_borrow_nonstrict_snapshot_for_main_bracket(self):
        self.strict_main = {**self.main, 'state': 'unknown'}

        def main_recovers_during_binding():
            self.strict_main = None

        self.on_run_read = main_recovers_during_binding
        self.assertAdmission('Main not proven up (unknown)')

    def test_plain_admission_requires_same_live_main_across_binding_read(self):
        for after, reason in (
            ({'state': 'suspect', 'incarnation_id': 'main-inc'}, 'Main not proven up (suspect)'),
            ({'state': 'up', 'incarnation_id': 'new-inc'}, 'Main incarnation changed or unproven'),
        ):
            with self.subTest(after=after):
                self.main = {'state': 'up', 'incarnation_id': 'main-inc'}
                self.on_run_read = lambda: setattr(self, 'main', after)
                self.assertAdmission(reason)

    def test_plain_admission_counts_missing_journaled_pane_towards_cap(self):
        self.dispatch(accepted=True)
        self.assertAdmission()
        self.c['builder']['max'] = 1
        self.assertAdmission('builder cap reached in the lane log')

    def test_plain_admission_refreshes_inventory_after_main_proof(self):
        def open_diagnostic_shell():
            self.terminals.append({
                'handle': 'shell', 'worktreeId': 'left', 'worktreePath': self.a,
                'incarnationId': 'shell-inc', 'connected': True,
            })

        self.on_run_read = open_diagnostic_shell
        self.assertAdmission('unjournaled or ambiguous pane')

    def test_plain_admission_sees_dispatch_started_during_native_read(self):
        self.c['builder']['max'] = 1
        self.on_run_read = self.dispatch
        self.assertAdmission('unresolved ownership or native input')
        self.assertEqual(lanelog.read_snapshot(self.c, self.a).phase, 'DISPATCHING')
        self.assertEqual(self.terminals, [])

    def test_plain_admission_does_not_inherit_legacy_auto_merge_or_file_capacity(self):
        self.c['publication'] = {'mode': 'auto_merge'}
        with patch.object(snapshot.publication, 'guard', return_value={'verified': True}):
            self.assertAdmission('auto-merge launch is unavailable')
        code, out, err = self.run_cli('may-start', '--lane-log', '--json')
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)['lane_capacity_available'])

    def test_plain_admission_checks_fresh_github_quota_and_disk(self):
        state.write(self.c, 'snapshot', {'repo': self.c['repo'], 'github': self.github})
        for repo_id in (None, True, 0):
            with self.subTest(repo_id=repo_id):
                self.github = {'repo_id': repo_id}
                self.assertAdmission('GitHub repository ID unavailable')
        self.github = {'repo_id': 123}
        self.quota = {'may_start': False, 'reason': 'quota unavailable'}
        self.assertAdmission('quota unavailable')
        self.quota = {'may_start': False, 'reason': 'quota reserve reached'}
        self.assertAdmission('quota reserve reached')
        self.quota = {'may_start': True}
        self.c['disk']['min_free_gb'] = float('inf')
        self.assertAdmission('disk reserve reached')
        self.c['disk']['path'] += '/missing'
        self.assertAdmission('disk collection unavailable')

    def test_plain_admission_refuses_incomplete_or_conflicting_inventory(self):
        self.inventory_omitted = ['missing-host']
        self.assertAdmission('Orca inventory unavailable')
        self.inventory_omitted = []
        self.terminals = [{'handle': 'occupied', 'incarnationId': 'inc',
                           'worktreeId': 'right', 'worktreePath': self.b}]
        self.assertAdmission('unjournaled or ambiguous pane')
        self.terminals[0]['worktreePath'] = self.a
        self.assertAdmission('Orca inventory unavailable')
        self.terminals = []
        tree = self.trees.pop(0)
        self.assertAdmission('exactly one Orca worktree')
        self.trees.insert(0, tree)
        self.dispatch(accepted=True)
        pane = {'handle': 'pane', 'incarnationId': 'exact',
                'worktreeId': 'left', 'worktreePath': self.a}
        self.terminals = [pane]
        self.assertAdmission()
        self.terminals.append(pane)
        self.assertAdmission('unjournaled or ambiguous pane')
        self.terminals.pop()
        self.c['builder']['max'] = 1
        self.assertAdmission('builder cap reached')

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

    def test_rebound_main_with_stale_config_cannot_check_or_ack_run_mail(self):
        def request(_, verb, *args, **kwargs):
            if verb == 'run-current':
                return {'run': {'id': 'run-scratch', 'coordinator_handle': 'replacement'}}
            if verb == 'inbox':
                return {'messages': [], 'count': 0}
            self.fail(f'unexpected native {verb} with stale Main config')

        with (patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': 'replacement',
                                     'XDG_STATE_HOME': str(self.directory)}),
              patch.object(mailbox, 'request', side_effect=request)):
            code, out, err = self.run_cli('wait', '--timeout', '1', '--ack-run', 'delivery_old')
        self.assertEqual(code, 2, err)
        result = json.loads(out)
        self.assertEqual(result['error'], 'caller_not_configured_main')
        self.assertEqual(result['batches'], [])

    def test_delivery_is_refused_before_any_snapshot(self):
        code, _, err = self.run_cli('serve', '--once')
        self.assertEqual(code, 2)
        self.assertIn('requires --no-deliver', err)
        self.assertFalse((self.directory / 'snapshot.json').exists())
