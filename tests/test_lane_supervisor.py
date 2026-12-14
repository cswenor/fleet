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

from fleet import (
    central, cli, critical_path, dispatcher, github, health, lane_import, lanelog, launcher,
    mailbox, relays, snapshot, state, supervisor,
)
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
                  'builder': {'slots': [self.a, self.b], 'max': 2},
                  'coordinator': {'terminal': 'main', 'run': 'run-scratch'},
                  'interval_seconds': 60, 'disk': {'path': str(root), 'min_free_gb': 0},
                  'status': {'url': '', 'token_env': '', 'push_seconds': 300}}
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
        self.notice_checks = {}
        self.collect_github = self.github_collection
        self.collect_quota = lambda *_, **__: self.quota


    def github_collection(self, *_, notice_checks=None, **kwargs):
        if notice_checks is not None:
            notice_checks.update(self.notice_checks)
        return self.github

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
              patch.object(snapshot, '_github', side_effect=self.collect_github),
              patch.object(snapshot.quota, 'collect', side_effect=self.collect_quota),
              patch('fleet.supervisor.enqueue', side_effect=AssertionError('unexpected delivery')),
              redirect_stdout(out), redirect_stderr(err)):
            return cli.main(), out.getvalue(), err.getvalue()

    def observe(self):
        before = {p.name: p.read_bytes() for p in self.directory.iterdir()}
        code, out, err = self.run_cli('serve', '--once', '--no-deliver')
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(report['delivery_failures'], [])
        view = report['lane_log']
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
                                  'branch': 'task-1-builder', 'worktree': 'left'}}, expected_seq=1)
            pending = log.append('dispatch_intent', {'launch_id': 'L', 'intent': {
                'mode': 'create', 'slot': reserved.slot, 'session_id': 'S', 'worktree': 'left'}},
                expected_seq=reserved.seq)
            if accepted:
                log.append('dispatch_accepted', lanelog._launch_acceptance(
                    pending, 'pane', 'exact', {'source': 'native'}), expected_seq=pending.seq)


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

    def proposal_cli(self, tasks, *, list_error=None):
        def pad(_, group, verb, *args):
            if (group, verb) == ('item', 'list'):
                if list_error:
                    raise list_error
                return tasks
            if (group, verb) == ('item', 'show'):
                return {'ref': args[0], 'fields': {'status': 'active'}}
            if (group, verb) == ('item', 'deps'):
                return []
            raise AssertionError(f'unexpected Pad command: {group} {verb}')

        self.c['pad'] = {'statuses': {'not_started': ['open'], 'in_progress': ['in-progress'],
                                    'terminal': ['done']}}
        self.c['builder'].update(resolved_model='default/model',
                                 plan_models={'PLAN-2': {'model': 'alternate/model'}})
        self.c['quota'] = {'max_age_seconds': 30}
        with (patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': 'main'}),
              patch.object(dispatcher, 'pad', side_effect=pad)):
            return self.run_cli('next', '--json')

    @staticmethod
    def queued(ref, plan='PLAN-1', priority='high'):
        return {'ref': ref, 'parent_ref': plan, 'title': ref, 'created_at': '2026-01-01',
                'fields': {'status': 'open', 'priority': priority}}

    def test_log_next_proposes_free_lane_without_appending_events(self):
        self.collect_quota = lambda *_, **__: {'may_start': True, 'fetched_at': time.time()}
        before = {p: p.read_bytes() for p in self.directory.glob('*.jsonl')}
        code, out, err = self.proposal_cli([self.queued('TASK-1')])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)['proposal'], {'ref': 'TASK-1', 'slot': self.a})
        self.assertEqual({p: p.read_bytes() for p in self.directory.glob('*.jsonl')}, before)

    def test_log_next_keeps_pad_inventory_errors_distinct_from_no_proposal(self):
        for tasks, error, expected in (
                ([], CommandError('Pad unavailable'), 'Pad unavailable'),
                ([None] * 1000, None, 'Pad inventory may be truncated')):
            with self.subTest(expected=expected):
                code, out, err = self.proposal_cli(tasks, list_error=error)
                self.assertEqual(code, 2)
                self.assertIn(expected, err)
                self.assertEqual(out, '')

    def test_log_next_samples_each_provider_after_github_and_rechecks_after_folds(self):
        now = time.time()
        observed = []

        def github(*_):
            nonlocal now
            observed.append('github')
            now += 5
            return self.github

        def collect(c, *, with_timestamp):
            provider = c['builder']['resolved_model'].split('/')[0]
            observed.append(provider)
            return {'may_start': True, 'fetched_at': now - 29 if provider == 'default' else now}

        read_lanes = launcher.log_proposal_lanes

        def lanes(*args):
            nonlocal now
            observed.append('folds')
            result = read_lanes(*args)
            now += 2
            return result

        self.collect_github, self.collect_quota = github, collect
        tasks = [self.queued('TASK-1'), self.queued('TASK-2'),
                 self.queued('TASK-3', 'PLAN-2', 'medium')]
        with (patch.object(dispatcher.time, 'time', side_effect=lambda: now),
              patch.object(launcher, 'log_proposal_lanes', side_effect=lanes)):
            code, out, err = self.proposal_cli(tasks)
        self.assertEqual(code, 0, err)
        result = json.loads(out)
        self.assertEqual(observed, ['github', 'default', 'alternate', 'folds'])
        self.assertEqual(result['proposal']['ref'], 'TASK-3')
        for row in result['tasks'][:2]:
            self.assertIn('default: usage expired before proposal', row['reasons'])

    def test_log_next_excludes_quota_that_expires_during_candidate_exclusions(self):
        now = time.time()
        duplicate_reasons = dispatcher.duplicate_reasons

        def check_claims(ref, claims):
            nonlocal now
            if ref == 'TASK-1':
                now += 2
            return duplicate_reasons(ref, claims)

        def collect(c, *, with_timestamp):
            model = c['builder']['resolved_model']
            return {'may_start': True, 'fetched_at': now - 29 if model == 'default/model' else now}

        self.collect_quota = collect
        with (patch.object(dispatcher.time, 'time', side_effect=lambda: now),
              patch.object(dispatcher, 'duplicate_reasons', side_effect=check_claims)):
            code, out, err = self.proposal_cli([self.queued('TASK-1'),
                                               self.queued('TASK-2', 'PLAN-2', 'medium')])
        self.assertEqual(code, 0, err)
        result = json.loads(out)
        self.assertEqual(result['proposal']['ref'], 'TASK-2')
        self.assertIn('default: usage expired before proposal', result['tasks'][0]['reasons'])

    def test_log_next_observes_dispatch_that_overlaps_quota_collection(self):
        def collect(*_, **__):
            self.dispatch()
            return {'may_start': True, 'fetched_at': time.time()}

        self.collect_quota = collect
        code, out, err = self.proposal_cli([self.queued('TASK-2')])
        self.assertEqual(code, 1, err)
        result = json.loads(out)
        self.assertIsNone(result['proposal'])
        self.assertIn('unresolved ownership or native input', result['admission']['reasons'][0])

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

    def notice_pr(self):
        return {'number': 4, 'state': 'open', 'head': 'a' * 40, 'branch': 'scratch',
                'url': 'https://github.com/owner/scratch/pull/4',
                'churn': {'commits': 100, 'review_rounds': 0, 'max_finding': 0, 'diff_lines': 0}}

    def test_producer_rebuild_retains_active_notice_ids(self):
        review = {'id': 42, 'state': 'APPROVED', 'submitted_at': '2026-01-01T00:00:00Z',
                  'commit_id': 'c' * 40, 'carrier': {'reviewed_head': 'c' * 40},
                  'classification': 'carrier_of_reviewed_head'}
        pr = {**self.notice_pr(), 'reviews': [review], 'merge_state': 'CLEAN'}
        self.c['urgent'] = {'pr_stuck_minutes': 1, 'events': ['pr_stuck']}
        read = patch.object(github, 'gh', side_effect=AssertionError('unexpected producer GitHub read'))
        read.start()
        self.addCleanup(read.stop)

        def produce(now, prs, *, repo_id=123, check_progress='raw-observation'):
            self.github = {'repo_id': repo_id, 'prs': prs}
            self.notice_checks = {4: check_progress}
            with patch.object(supervisor.time, 'time', return_value=now):
                code, out, err = self.run_cli('serve', '--once', '--no-deliver')
            self.assertEqual(code, 0, err)
            self.assertNotIn('local_notice_error', json.loads(out))
            return state.read(self.c, 'local-notices', {}).get('notices', [])

        initial = produce(100, [pr])
        self.assertEqual([row['kind'] for row in initial], ['pr_churn'])
        no_carrier = {**pr, 'reviews': [{**review, 'carrier': None, 'classification': 'stale'}]}
        original = produce(161, [no_carrier])
        self.assertEqual([row['kind'] for row in original], ['pr_churn', 'pr_stuck'])
        self.assertEqual(produce(220, [], repo_id=None), original)
        journal = self.directory / 'local-notices.json'
        journal.unlink()
        checkpoint = state.read(self.c, 'local-notice-progress')
        self.assertEqual(produce(221, []), [])
        self.assertEqual(state.read(self.c, 'local-notice-progress'), checkpoint)
        # A cold workflow-history lookup can retain a superseded check. The
        # directly observed raw runs are unchanged, so the episode survives.
        fallback = {**pr, 'merge_state': 'UNKNOWN',
                    'checks': [{'id': 42, 'status': 'completed', 'conclusion': 'cancelled'}]}
        rebuilt = produce(230, [fallback])
        self.assertEqual(state.read(self.c, 'local-notice-progress'), checkpoint)
        self.assertEqual({row['kind']: row['id'] for row in rebuilt},
                         {row['kind']: row['id'] for row in original})

        # The manual publication hold label must not pause the episode.
        self.assertEqual(produce(235, [{**pr, 'labels': ['hold']}]), rebuilt)
        self.assertEqual(state.read(self.c, 'local-notice-progress'), checkpoint)
        self.assertEqual(produce(240, [{**pr, 'draft': True}]), rebuilt)
        self.assertEqual(produce(250, [pr]), rebuilt)
        resumed = produce(311, [pr])
        self.assertEqual([row['kind'] for row in resumed[len(rebuilt):]], ['pr_stuck'])
        self.assertNotIn(resumed[-1]['id'], {row['id'] for row in rebuilt})

        # Even a long absence cannot distinguish pagination from an unobserved
        # same-head close and reopen. Only a collected closure ends the episode.
        self.assertEqual(produce(99_900, []), resumed)
        self.assertEqual(produce(99_970, [pr]), resumed)
        after_close = 100_000
        self.assertEqual(produce(after_close, [{**pr, 'state': 'closed'}]), resumed)
        self.assertEqual(produce(after_close + 1, [pr]), resumed)
        reopened = produce(after_close + 62, [pr])
        self.assertEqual([row['kind'] for row in reopened[len(resumed):]], ['pr_stuck'])
        self.assertNotIn(reopened[-1]['id'], {row['id'] for row in resumed})

        changed = {**pr, 'head': 'b' * 40}
        churn = produce(after_close + 70, [changed])
        self.assertEqual(churn[len(reopened):][0]['kind'], 'pr_churn')
        final = produce(after_close + 131, [changed])
        self.assertEqual([row['kind'] for row in final[len(reopened):]], ['pr_churn', 'pr_stuck'])
        self.assertEqual(len({row['id'] for row in final}), len(final))
        fresh, = produce(after_close + 150, [changed], repo_id=456)
        self.assertEqual(fresh['kind'], 'pr_churn')
        self.assertNotIn(fresh['id'], {row['id'] for row in final})
        self.assertEqual(produce(after_close + 151, [changed], repo_id=456,
                                 check_progress='real-new-run'), [fresh])
        self.assertEqual(state.read(self.c, 'local-notice-progress')['4']['since'], after_close + 151)

    def test_waiting_pr_timer_uses_observed_predecessor_progress(self):
        self.c['urgent'] = {'pr_stuck_minutes': 1}
        self.c['github'] = {'pr_churn': {'enabled': False}}
        for status in ('queued', 'in_progress'):
            with self.subTest(status=status):
                run = {'id': 42, 'status': status, 'jobs': [{'id': 43, 'status': status}]}
                waiting = {**self.notice_pr(), 'merge_queue_entry': {'id': 'waiting'}}
                self.github = {'repo_id': 123, 'prs': [waiting], 'merge_queue': [
                    {'pullRequest': {'number': 3}, 'state': 'AWAITING_CHECKS',
                     'headCommit': {'oid': 'group'}, 'runs': [run]},
                    {'pullRequest': {'number': 4}, 'state': 'QUEUED', 'runs': []},
                ]}

                def observe(now):
                    with patch.object(supervisor.time, 'time', return_value=now):
                        code, _, err = self.run_cli('serve', '--once', '--no-deliver')
                    self.assertEqual(code, 0, err)
                    return state.read(self.c, 'local-notices', {}).get('notices', [])

                self.assertEqual(observe(100), [])
                self.assertEqual(observe(159), [])
                first, = observe(160)
                self.assertEqual((first['pr'], first['kind']), (4, 'pr_stuck'))
                (self.directory / 'local-notices.json').unlink()
                self.assertEqual(observe(161), [first])
                # Advancing a job is real progress even if the group stays busy.
                run['jobs'][0]['status'] = 'completed'
                self.assertEqual(observe(170), [first])
                self.assertEqual(observe(229), [first])
                _, second = observe(230)
                self.assertNotEqual(first['id'], second['id'])
                (self.directory / 'local-notices.json').unlink()
                (self.directory / 'local-notice-progress.json').unlink()

    def test_mixed_head_and_uncovered_queue_withhold_notice(self):
        self.c['urgent'] = {'pr_stuck_minutes': 1}
        pr = self.notice_pr()

        def observe(now, pr, check_progress='observed-checks'):
            self.github = {'repo_id': 123, 'prs': [pr], 'merge_queue': []}
            self.notice_checks = {4: check_progress}
            with patch.object(supervisor.time, 'time', return_value=now):
                code, _, err = self.run_cli('serve', '--once', '--no-deliver')
            self.assertEqual(code, 0, err)
            return state.read(self.c, 'local-notices', {}).get('notices', [])

        self.assertEqual(observe(100, pr, None), [])  # No churn for the stale head.
        self.assertEqual([row['kind'] for row in observe(101, pr)], ['pr_churn'])
        checkpoint = state.read(self.c, 'local-notice-progress')
        for at, row, progress in (
                (161, pr, None),
                (162, {**pr, 'draft': True}, None),  # Mixed evidence cannot clear the timer.
                (163, {**pr, 'merge_queue_entry': {'id': 'outside-default'}}, 'observed-checks'),
                (164, {**pr, 'merge_queue_unknown': True}, 'observed-checks')):
            with self.subTest(at=at):
                self.assertEqual([notice['kind'] for notice in observe(at, row, progress)], ['pr_churn'])
                self.assertEqual(state.read(self.c, 'local-notice-progress'), checkpoint)
        self.assertEqual([row['kind'] for row in observe(165, pr)], ['pr_churn', 'pr_stuck'])

    def test_episode_starts_when_slow_github_observation_finishes(self):
        self.c['urgent'] = {'pr_stuck_minutes': 1}
        self.c['github'] = {'pr_churn': {'enabled': False}}
        self.github['prs'] = [self.notice_pr()]
        now = 100

        def slow_github(*args, **kwargs):
            nonlocal now
            now = 180
            return self.github_collection(*args, **kwargs)

        def slow_quota(*args, **kwargs):
            nonlocal now
            now = 260
            return self.quota

        with (patch.object(supervisor.time, 'time', side_effect=lambda: now),
              patch.object(self, 'collect_github', slow_github),
              patch.object(self, 'collect_quota', slow_quota)):
            code, _, err = self.run_cli('serve', '--once', '--no-deliver')
        self.assertEqual(code, 0, err)
        self.assertEqual(state.read(self.c, 'snapshot')['generated_at'], 100)
        self.assertFalse((self.directory / 'local-notices.json').exists())
        for at, kinds in ((239, []), (240, ['pr_stuck'])):
            with patch.object(supervisor.time, 'time', return_value=at):
                code, _, err = self.run_cli('serve', '--once', '--no-deliver')
            self.assertEqual(code, 0, err)
            rows = state.read(self.c, 'local-notices', {}).get('notices', [])
            self.assertEqual([row['kind'] for row in rows], kinds)

    def test_public_status_omits_producer_evidence_live_and_reused(self):
        self.github['prs'] = [self.notice_pr()]
        self.notice_checks = {4: 'private-progress-hash'}
        code, live, err = self.run_cli('status', '--json')
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(live)['github'], self.github)
        code, _, err = self.run_cli('serve', '--once', '--no-deliver')
        self.assertEqual(code, 0, err)
        with patch.object(self, 'collect_github', side_effect=AssertionError('expected fresh snapshot reuse')):
            code, reused, err = self.run_cli('status', '--json')
        self.assertEqual(code, 0, err)
        status = json.loads(reused)
        self.assertEqual(status['github_snapshot']['source'], 'fresh')
        self.assertEqual(status['github'], self.github)

    def test_collected_auto_merge_hold_ends_stuck_episode(self):
        pr = self.notice_pr()
        self.c['publication'] = {'mode': 'auto_merge', 'hold_label': 'hold'}
        self.c['urgent'] = {'pr_stuck_minutes': 1}
        self.github['prs'] = [pr]
        with (patch.object(supervisor.time, 'time', return_value=100),
              patch.object(snapshot.publication, 'guard', return_value={})):
            code, _, err = self.run_cli('serve', '--once', '--no-deliver')
        self.assertEqual(code, 0, err)
        self.github['prs'] = [{**pr, 'labels': ['hold']}]
        with (patch.object(supervisor.time, 'time', return_value=161),
              patch.object(snapshot.publication, 'guard', return_value={})):
            code, _, err = self.run_cli('serve', '--once', '--no-deliver')
        self.assertEqual(code, 0, err)
        self.github['prs'] = [pr]
        with (patch.object(supervisor.time, 'time', return_value=162),
              patch.object(snapshot.publication, 'guard', return_value={})):
            code, _, err = self.run_cli('serve', '--once', '--no-deliver')
        self.assertEqual(code, 0, err)
        self.assertEqual([row['kind'] for row in state.read(self.c, 'local-notices')['notices']],
                         ['pr_churn'])

    def test_notice_write_failure_does_not_restart_the_stuck_clock(self):
        self.github['prs'] = [self.notice_pr()]
        self.c['urgent'] = {'pr_stuck_minutes': 1}
        write = state.write

        def fail_journal(c, name, value):
            if name == 'local-notices':
                raise OSError('disk write interrupted')
            write(c, name, value)

        with (patch.object(supervisor.time, 'time', return_value=100),
              patch.object(state, 'write', side_effect=fail_journal)):
            code, out, err = self.run_cli('serve', '--once', '--no-deliver')
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)['local_notice_error'], 'local notice write unavailable')
        self.assertFalse((self.directory / 'local-notices.json').exists())
        with patch.object(supervisor.time, 'time', return_value=161):
            code, _, err = self.run_cli('serve', '--once', '--no-deliver')
        self.assertEqual(code, 0, err)
        rows = state.read(self.c, 'local-notices')['notices']
        self.assertCountEqual([row['kind'] for row in rows], ['pr_stuck', 'pr_churn'])

    def test_log_push_restores_central_builder_rows_without_mutating_lanes(self):
        self.dispatch(accepted=True)
        self.terminals = [{'handle': 'pane', 'worktreeId': 'left', 'worktreePath': self.a,
                           'incarnationId': 'exact'}]
        self.github['prs'] = [{'number': 4, 'state': 'open', 'branch': 'task-1-builder', 'draft': True}]
        self.c['status'].update(url='https://localhost/snapshots', token_env='FLEET_TEST_TOKEN')
        before = {p.name: p.read_bytes() for p in self.directory.iterdir()}
        args = ('serve', '--once', '--no-deliver', '--push-status')

        with (patch.dict(os.environ, {'FLEET_TEST_TOKEN': 'test-token'}),
              patch.object(supervisor.urllib.request, 'build_opener') as opener):
            transport = opener.return_value.open
            transport.return_value.__enter__.return_value.status = 204
            code, out, err = self.run_cli(*args)
            self.assertEqual(code, 0, err)
            report = json.loads(out)
            self.assertFalse(report['delivery_enabled'])
            self.assertEqual(report['delivery_failures'], [])
            req = transport.call_args.args[0]
            self.assertEqual((req.method, req.selector), ('POST', '/snapshots'))
            self.assertEqual(req.get_header('Authorization'), 'Bearer test-token')
            payload = json.loads(req.data)
            self.assertEqual(payload['lane_log'], report['lane_log'])
            projected = central.project(payload, central.SCHEMA)
            row, = projected['inventory']['builders']
            self.assertEqual((row['task'], row['state']), ('TASK-1', 'DISPATCHED'))
            self.assertNotEqual(row.get('branch'), projected['github']['prs'][0]['branch'])
            self.assertEqual(payload['generated_at'], state.read(self.c, 'snapshot')['generated_at'])

            journal = self.directory / 'local-notices.json'
            journal.write_text('broken')
            transport.reset_mock()
            code, out, err = self.run_cli(*args)
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)['local_notice_error'], 'local-notices.json unavailable')
            transport.assert_called_once()
            self.assertEqual(journal.read_text(), 'broken')
            journal.unlink()

            with lanelog.locked(self.c, self.a, existing=True):
                code, out, err = self.run_cli(*args)
            self.assertEqual(code, 0, err)
            row, = json.loads(transport.call_args.args[0].data)['inventory']['builders']
            self.assertEqual((row['state'], row['flags']), ('UNAVAILABLE', ['slot lease busy']))
            self.assertNotIn('task', row)

            self.terminals.clear()
            code, out, err = self.run_cli(*args)
            self.assertEqual(code, 0, err)
            row, = json.loads(transport.call_args.args[0].data)['inventory']['builders']
            self.assertEqual(row['state'], 'UNAVAILABLE')
            self.assertIn('journaled Orca pane missing from inventory', row['flags'])

            receipt = state.read(self.c, 'snapshot-push')
            last_snapshot = state.read(self.c, 'snapshot')
            transport.side_effect = OSError('private transport detail')
            code, out, err = self.run_cli(*args)
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)['delivery_failures'], ['snapshot push unavailable'])
            self.assertNotIn('private transport detail', out + err)
            self.assertEqual(state.read(self.c, 'snapshot-push'), receipt)
            self.assertNotEqual(state.read(self.c, 'snapshot'), last_snapshot)

        after = {p.name: p.read_bytes() for p in self.directory.iterdir()}
        for name in ('snapshot.json', 'snapshot-push.json', 'supervisor.lock'):
            after.pop(name)
        self.assertEqual(after, before)

    def test_scratch_serve_does_not_push_with_inherited_central_credentials(self):
        self.c['status'].update(url='https://central.example/snapshots', token_env='FLEET_TEST_TOKEN')
        with (patch.dict(os.environ, {'FLEET_TEST_TOKEN': 'test-token'}),
              patch.object(supervisor.urllib.request, 'build_opener') as opener):
            self.observe()
        opener.assert_not_called()

    def test_delivery_is_refused_before_any_snapshot(self):
        for options in ((), ('--push-status',)):
            code, _, err = self.run_cli('serve', '--once', *options)
            self.assertEqual(code, 2)
            self.assertIn('requires --no-deliver', err)
            self.assertFalse((self.directory / 'snapshot.json').exists())
