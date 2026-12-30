from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from io import StringIO
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from test_github_api import budget, response

from fleet import (
    central, cli, commands, critical_path, deployment, dispatcher, github_api, health, lane_import, lanelog, launcher,
    lane_threads, mailbox, relays, snapshot, stall_notices, state, supervisor, watcher,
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
        self.screens = {}
        self.screen_rows = {}
        self.on_screen_read = None
        self.inventory_omitted = []
        self.main = {'state': 'up', 'incarnation_id': 'main-inc'}
        self.strict_main = None
        self.run_id = 'run-scratch'
        self.run_owner = 'main'
        self.on_run_read = None
        self.github = {'repo_id': 123}
        self.quota = {'may_start': True}
        self.collect_github = lambda *_, **__: self.github
        self.collect_quota = lambda *_, **__: self.quota


    def run_cli(self, *args):
        def native(_, group, verb, *rest, **kwargs):
            if (group, verb) == ('terminal', 'read'):
                tail = self.screens.get(rest[1], [])
                if callback := self.on_screen_read:
                    self.on_screen_read = None
                    tail = tail.copy()
                    callback()
                return {'terminal': {'handle': rest[1], 'source': 'screen', 'tail': tail,
                                     'tailRows': self.screen_rows.get(rest[1])}}
            if (group, verb) == ('terminal', 'show'):
                return {'terminal': next(pane for pane in self.terminals if pane['handle'] == rest[1]).copy()}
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
              patch('fleet.config.load', return_value=self.c),
              patch.object(health, 'orca', side_effect=native),
              patch.object(launcher, 'orca', side_effect=native),
              patch.object(stall_notices, 'orca', side_effect=native),
              patch.object(launcher, 'require_descriptor_exec'),
              patch.object(health, 'coordinator', side_effect=lambda _, require_current_agent=False:
                           (self.strict_main if require_current_agent else None) or self.main),
              patch.object(snapshot, '_github', side_effect=self.collect_github),
              patch.object(snapshot.quota, 'collect', side_effect=self.collect_quota),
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
        before.pop('unavailable-notifications.json', None)
        after.pop('unavailable-notifications.json', None)
        before.setdefault('supervisor.lock', b'')
        self.assertEqual(after, before)
        return view

    def dispatch(self, *, accepted=False, task=False, journal_dir='/journal'):
        with lanelog.locked(self.c, self.a, existing=True) as log:
            reserved = log.append('reserve', {'launch_id': 'L', 'ref': 'TASK-1',
                                  'session_id': 'S', 'request': {'argv': ['omp', '--session-id', 'S'],
                                  'journal_dir': journal_dir, 'authority': {'id': 'approved'},
                                  'branch': 'task-1-builder', 'worktree': 'left',
                                  **({'run': self.run_id, 'repo_id': self.github['repo_id']} if task else {}),
                                  }}, expected_seq=1)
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

    def test_log_mode_review_bot_deploy_dry_run_reports_plan(self):
        code, out, err = self.run_cli('review-bot', 'deploy', '--dry-run')
        # An unconfigured bot still returns its read-only plan with blockers.
        self.assertEqual(code, 2)
        self.assertEqual(err, '')
        plan = json.loads(out)
        self.assertEqual(plan['operation'], 'deploy')
        self.assertFalse(plan['apply'])
        self.assertIn('configure a verified immutable release source/image pin', plan['blockers'])

    def test_log_mode_still_refuses_legacy_mutations_and_supervisor_delivery(self):
        for args in (
            ('restart', 'TASK-2', '--slot', self.a, '--finished-ref', 'TASK-1'),
            ('relaunch', 'TASK-1', '--slot', self.a, '--reason', 'replace'),
            ('carry', '--slot', self.a, '--launch', 'L', '--ref', 'TASK-2', '--evidence', 'approved'),
            ('serve', '--once'),
        ):
            with self.subTest(args=args):
                code, _, err = self.run_cli(*args)
                self.assertEqual(code, 2)
                self.assertIn('requires --no-deliver' if args[0] == 'serve' else
                              'command unavailable in disposable log mode', err)

    def test_pinned_log_supervisor_refuses_a_legacy_config_before_serve(self):
        for lane_log in (None, 'legacy'):
            with self.subTest(lane_log=lane_log):
                if lane_log is None:
                    self.c.pop('lane_log')
                else:
                    self.c['lane_log'] = lane_log
                with patch.object(supervisor, 'serve') as serve:
                    code, _, err = self.run_cli('serve', '--no-deliver', '--require-log-mode')
                self.assertEqual(code, 2)
                self.assertIn('requires lane_log: log', err)
                serve.assert_not_called()

    def test_installer_refuses_delivery_before_installing_in_either_mode(self):
        from fleet import service
        for mode in ('log', 'legacy'):
            with self.subTest(mode=mode), patch.object(service, '_install') as install:
                self.c['lane_log'] = mode
                code, _, err = self.run_cli('install-service', '--deliver')
                self.assertEqual(code, 2)
                self.assertIn('does not allow --deliver', err)
                install.assert_not_called()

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

    def test_log_next_applies_live_auto_merge_protection(self):
        self.c['publication'] = {'mode': 'auto_merge'}
        self.collect_quota = lambda *_, **__: {'may_start': True, 'fetched_at': time.time()}
        tasks = [self.queued('TASK-1')]
        with patch.object(snapshot.publication, 'guard') as guard:
            guard.return_value = {'verified': False, 'reason': 'protection unavailable'}
            code, out, err = self.proposal_cli(tasks)
            self.assertEqual(code, 1, err)
            refused = json.loads(out)
            self.assertIsNone(refused['proposal'])
            self.assertEqual(refused['admission']['reasons'], ['protection unavailable'])
            guard.return_value = {'verified': True}
            code, out, err = self.proposal_cli(tasks)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)['proposal'], {'ref': 'TASK-1', 'slot': self.a})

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

        def github(*_, **__):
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

    def test_deployment_snapshot_keeps_startup_checkout_across_cycles_and_status(self):
        checkout = Path(self.c['root']) / 'source'
        package = checkout / 'fleet'
        package.mkdir(parents=True)
        module = package / '__init__.py'
        module.write_text('# deployed\n')

        def git(*args):
            return subprocess.check_output(
                ['git', '-C', checkout, '-c', 'user.name=Fleet',
                 '-c', 'user.email=fleet@example.invalid', *args], text=True).strip()

        git('init', '-q')
        git('add', 'fleet/__init__.py')
        git('commit', '-qm', 'deployed')
        startup_commit = git('rev-parse', 'HEAD')
        self.c['interval_seconds'] = 0  # Run both cycles without waiting.
        handlers = {}
        snapshots = []

        def github(*args, **kwargs):
            if signal.SIGTERM in handlers:
                snapshots.append(state.read(self.c, 'snapshot'))
                if len(snapshots) == 1:
                    module.write_text('# updated\n')
                    git('commit', '-qam', 'updated after startup')
                    module.write_text('# edited after update\n')
                else:
                    handlers.pop(signal.SIGTERM)()
            return self.github

        self.collect_github = github
        with (patch.object(deployment, '__file__', str(package / 'deployment.py')),
              patch.object(supervisor.signal, 'signal', side_effect=handlers.__setitem__)):
            code, out, err = self.run_cli('serve', '--no-deliver')
        self.assertEqual(code, 0, err)
        self.assertEqual(len(out.splitlines()), 2)
        record = state.read(self.c, 'snapshot')['deployment']
        self.assertEqual(snapshots[1]['deployment'], record)
        self.assertEqual(record['commit'], startup_commit)
        self.assertIs(record['dirty'], False)
        self.assertEqual((record['pid'], record['interpreter'], record['package']),
                         (os.getpid(), sys.executable, str(package)))
        if sys.platform.startswith('linux'):
            self.assertGreater(record['start_ticks'], 0)
        code, out, err = self.run_cli('status', '--json')
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)['deployment'], record)
        code, out, err = self.run_cli('status')
        self.assertEqual(code, 0, err)
        self.assertIn(f'commit={startup_commit} dirty=false', out)

    def test_package_only_install_reports_no_source_revision(self):
        package = Path(self.c['root']) / 'fleet'
        package.mkdir()
        with patch.object(deployment, '__file__', str(package / 'deployment.py')):
            code, _, err = self.run_cli('serve', '--once', '--no-deliver')
        self.assertEqual(code, 0, err)
        record = state.read(self.c, 'snapshot')['deployment']
        self.assertEqual(record['package'], str(package))
        self.assertIsNone(record['commit'])
        self.assertIsNone(record['dirty'])
        self.assertIn('not in a Git source checkout', record['source_reason'])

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

    def test_plain_auto_merge_admission_requires_protection_not_just_file_capacity(self):
        self.c['publication'] = {'mode': 'auto_merge'}
        with patch.object(snapshot.publication, 'guard') as guard:
            guard.return_value = {'verified': False, 'reason': 'protection unavailable'}
            self.assertAdmission('protection unavailable')
            guard.return_value = {'verified': True}
            self.assertAdmission()
        code, out, err = self.run_cli('may-start', '--lane-log', '--json')
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)['lane_capacity_available'])

    def test_admission_reads_only_repository_identity(self):
        self.collect_github = snapshot._github
        self.collect_quota = lambda *_, **__: {'may_start': True, 'fetched_at': time.time()}
        repo = {'id': 123, 'url': 'https://api.github.com/repos/owner/scratch',
                'full_name': 'owner/scratch'}
        with (patch.dict(os.environ, {'GH_TOKEN': 'test-token', 'GH_HOST': 'github.com'}),
              patch.object(commands, '_execute', return_value=response(repo)) as execute):
            self.assertAdmission()
            code, out, err = self.proposal_cli([self.queued('TASK-1')])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)['proposal'], {'ref': 'TASK-1', 'slot': self.a})
        self.assertEqual([call.args[0] for call in execute.call_args_list],
                         [['gh', 'api', '-i', '-X', 'GET', 'repos/owner/scratch']] * 2)
        for call in execute.call_args_list:
            self.assertLessEqual(call.kwargs['timeout'], 30)

    def test_admission_refuses_github_failures_despite_saved_identity(self):
        self.collect_github = snapshot._github
        now = time.time()
        state.write(self.c, 'snapshot', {'repo': self.c['repo'], 'github': self.github,
                                       'generated_at': now, 'collection': {'finished_at': now}})
        repo = {'id': 123, 'url': 'https://api.github.com/repos/owner/scratch',
                'full_name': 'owner/scratch'}
        with patch.dict(os.environ, {'GH_TOKEN': 'test-token', 'GH_HOST': 'github.com'}):
            for outcome, reason in (
                (response(repo | {'full_name': 'owner/moved'}), 'repo moved/renamed'),
                (response(repo | {'full_name': None}), 'repository ID unavailable'),
                (response(status=404, code=1), 'github collection unavailable'),
                (github_api.CollectionDeadlineExpired(), 'identity lookup timed out'),
                (response(repo, headers=budget(remaining=499, reset=int(time.time()) + 600)),
                 'github budget low'),
            ):
                reply = {'side_effect': outcome} if isinstance(outcome, Exception) else {'return_value': outcome}
                with self.subTest(reason=reason), patch.object(commands, '_execute', **reply):
                    self.assertAdmission(reason)
            with patch.object(commands, '_execute', side_effect=AssertionError('budget should block reads')):
                self.assertAdmission('github budget low')
            self.c['github'] = {'read_auth': {'configured': True}}
            with (patch('fleet.github_auth.resolve', return_value=(None, {'kind': 'stock'})),
                  patch.object(commands, '_execute', side_effect=AssertionError('stock fallback'))):
                self.assertAdmission('GitHub App read identity unavailable')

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

    def test_log_push_restores_central_builder_rows_without_mutating_lanes(self):
        self.dispatch(accepted=True)
        self.terminals = [{'handle': 'pane', 'worktreeId': 'left', 'worktreePath': self.a,
                           'incarnationId': 'exact'}]
        self.github['prs'] = [{'number': 4, 'state': 'open', 'branch': 'task-1-builder'}]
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
            self.assertNotIn('deployment', payload)
            self.assertEqual(payload['lane_log'], report['lane_log'])
            projected = central.project(payload, central.SCHEMA)
            row, = projected['inventory']['builders']
            self.assertEqual((row['task'], row['state']), ('TASK-1', 'DISPATCHED'))
            self.assertNotEqual(row.get('branch'), projected['github']['prs'][0]['branch'])
            self.assertEqual(payload['generated_at'], state.read(self.c, 'snapshot')['generated_at'])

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
        for name in ('snapshot.json', 'snapshot-push.json', 'supervisor.lock', 'unavailable-notifications.json'):
            after.pop(name)
        self.assertEqual(after, before)

    def test_scratch_serve_does_not_push_with_inherited_central_credentials(self):
        self.c['status'].update(url='https://central.example/snapshots', token_env='FLEET_TEST_TOKEN')
        with (patch.dict(os.environ, {'FLEET_TEST_TOKEN': 'test-token'}),
              patch.object(supervisor.urllib.request, 'build_opener') as opener):
            self.observe()
        opener.assert_not_called()

    def orphan_pr(self, *, number=11, age=11000):
        stamp = datetime.fromtimestamp(time.time() - age, timezone.utc).isoformat()
        return {'number': number, 'state': 'open', 'draft': False, 'head': 'a' * 40,
                'updated_at': stamp, 'branch': 'task-1-builder', 'head_in_project': False,
                'url': f'https://github.com/owner/scratch/pull/{number}'}

    def test_old_non_draft_pr_is_reported_in_status_without_delivery(self):
        old = self.orphan_pr()
        self.github['prs'] = [old, self.orphan_pr(number=12, age=10000),
                              self.orphan_pr(number=13, age=20000) | {'draft': True},
                              self.orphan_pr(number=14, age=20000) | {'state': 'closed'}]
        self.observe()
        self.collect_github = lambda *_, **__: self.fail('status must reuse the fresh GitHub snapshot')
        code, out, err = self.run_cli('status', '--json')
        self.assertEqual(code, 0, err)
        rows = json.loads(out)['orphan_prs']
        self.assertEqual(rows, [{k: old[k] for k in ('number', 'head', 'updated_at', 'url')}])
        code, out, err = self.run_cli('status')
        self.assertEqual(code, 0, err)
        self.assertIn('Idle, unowned PR #11', out)
        self.assertNotIn('Idle, unowned PR #12', out)
        self.assertNotIn('Idle, unowned PR #13', out)
        self.assertNotIn('Idle, unowned PR #14', out)
        self.c['github'] = {'orphan_pr_idle_seconds': 9000}
        code, out, err = self.run_cli('status', '--json')
        self.assertEqual(code, 0, err)
        self.assertEqual([pr['number'] for pr in json.loads(out)['orphan_prs']], [11, 12])

    def test_parked_lane_does_not_own_its_pr_but_started_lane_does(self):
        self.dispatch(accepted=True)
        self.terminals = [{'handle': 'pane', 'worktreeId': 'left', 'worktreePath': self.a,
                           'incarnationId': 'exact', 'connected': True}]
        with lanelog.locked(self.c, self.a, existing=True) as log:
            lane = log.snapshot()
            started = log.append('started', {**lanelog._launch_observation(lane),
                                             'proof': {'source': 'omp_session_header',
                                                       'session_id': lane.session_id}},
                                 expected_seq=lane.seq)
        same_branch = self.orphan_pr() | {'head_in_project': True, 'checks': []}
        fork = self.orphan_pr(number=12)
        self.github['prs'] = [same_branch, fork]
        self.observe()
        self.assertEqual([pr['number'] for pr in state.read(self.c, 'snapshot')['orphan_prs']], [12])
        with lanelog.locked(self.c, self.a, existing=True) as log:
            log.append('parked', {**lanelog._launch_observation(started), 'resume_note': 'note'},
                       expected_seq=started.seq)
        self.observe()
        self.assertEqual([pr['number'] for pr in state.read(self.c, 'snapshot')['orphan_prs']], [11, 12])

    def stall_lane(self, *, recorded=True, journal=None):
        self.dispatch(accepted=True, task=True, journal_dir=str(journal.parent) if journal else '/journal')
        with lanelog.locked(self.c, self.a, existing=True) as log:
            lane = log.snapshot()
            proof = {'source': 'omp_session_header', 'session_id': lane.session_id}
            if journal:
                proof['journal'] = journal.name
            lane = log.append('started', {**lanelog._launch_observation(lane), 'proof': proof},
                              expected_seq=lane.seq)
            name, attempt = lane_threads._read_attempt(self.c, lane)
            state.write(self.c, name, {**attempt, 'thread_id': 'fleet-test', 'recorded': recorded})
        self.terminals = [{'handle': 'pane', 'worktreeId': 'left', 'worktreePath': self.a,
                           'incarnationId': 'exact', 'connected': True, 'agentIdentity': 'omp'}]
        self.screens['pane'] = [' π > ◑ Sol >', '╰─', ' ']
        self.github['prs'] = [self.orphan_pr() | {'head_in_project': True, 'checks': []},
                              self.orphan_pr(number=12) | {'checks': []}]
        self.c['coordinator']['escalation_run'] = 'run_escalation'
        return lane

    def serve_stalls(self):
        code, out, err = self.run_cli('serve', '--once', '--no-deliver')
        self.assertEqual(code, 0, err)
        return json.loads(out)['delivery_failures']

    def test_unavailable_pane_grace_dedup_escalation_and_recovery(self):
        lane = self.stall_lane(recorded=False)
        pane = self.terminals.pop()
        now = lane.last_event_at + 100
        messages = []
        log = state.directory(self.c) / (lane.slot + '.jsonl')
        committed = log.read_bytes()

        def request(_, verb, *argv, before_submit, **_kwargs):
            self.assertEqual(verb, 'send')
            before_submit()
            messages.append(dict(zip(argv[::2], argv[1::2])))
            return {'message': {'id': f'msg_{len(messages)}'}}

        def tick(seconds=0):
            nonlocal now
            now += seconds
            self.assertEqual(self.serve_stalls(), [])

        with patch.object(mailbox, 'request', side_effect=request), \
                patch.object(stall_notices.time, 'time', side_effect=lambda: now):
            tick()
            tick(899)
            self.assertEqual(messages, [])
            tick(1)
            notice, = messages
            self.assertEqual((notice['--type'], notice['--to'], notice['--subject']),
                             ('status', 'run:run-scratch', 'Unavailable: owner/scratch left TASK-1'))
            self.assertIn('Phase: UNAVAILABLE (journal: STARTED)\n'
                          'Reason: journaled Orca pane missing from inventory\n'
                          'Launch: L\nLast event age: 1000s', notice['--body'])
            tick(1799)
            self.assertEqual(len(messages), 1)
            tick(1)
            tick()
            self.assertEqual([(m['--type'], m['--to']) for m in messages],
                             [('status', 'run:run-scratch'), ('question', 'run:run_escalation')])
            self.terminals.append(pane)
            tick()
            self.terminals.clear()
            tick()
            tick(899)
            self.assertEqual(len(messages), 2)
            tick(1)
            self.assertEqual([m['--type'] for m in messages], ['status', 'question', 'status'])
        self.assertEqual(log.read_bytes(), committed)

    def test_started_with_moving_output_resets_inventory_outage_grace(self):
        self.c['builder']['slots'] = [self.a]
        lane = self.stall_lane(recorded=False)
        now = lane.last_event_at + 100
        pane = self.terminals[0]
        pane['lastOutputAt'] = int(now * 1000)

        def tick(seconds=0):
            nonlocal now
            now += seconds
            self.assertEqual(self.serve_stalls(), [])
            return state.read(self.c, 'snapshot')['lane_log']['lanes'][0]

        def send(_, verb, *argv, before_submit, **_kwargs):
            self.assertEqual(verb, 'send')
            before_submit()
            return {'message': {'id': 'msg_ok'}}

        with patch.object(mailbox, 'request', side_effect=send) as native, \
                patch.object(stall_notices.time, 'time', side_effect=lambda: now):
            self.inventory_omitted = ['missing-host']
            row = tick()
            self.assertEqual((row['phase'], row['reason']), ('UNAVAILABLE', 'Orca inventory unavailable'))
            native.assert_not_called()

            self.inventory_omitted = []
            self.on_screen_read = lambda: pane.update(lastOutputAt=pane['lastOutputAt'] + 1)
            self.assertEqual(tick(1)['phase'], 'STARTED')

            self.inventory_omitted = ['missing-host']
            self.assertEqual(tick(7200)['phase'], 'UNAVAILABLE')
            native.assert_not_called()
            tick(899)
            native.assert_not_called()
            tick(1)
            native.assert_called_once()
            argv = native.call_args.args[2:]
            notice = dict(zip(argv[::2], argv[1::2]))
            self.assertEqual((notice['--type'], notice['--to']), ('status', 'run:run-scratch'))
            self.assertIn('Reason: Orca inventory unavailable', notice['--body'])

    def test_started_shell_loss_survives_moving_output(self):
        lane = self.stall_lane(recorded=False)
        pane = self.terminals[0]
        since = lane.last_event_at + 100
        pane['lastOutputAt'] = int(since * 1000)
        self.screens['pane'] = ['bash-5.3$']
        with patch.object(stall_notices.time, 'time', return_value=since) as clock:
            self.assertEqual(self.serve_stalls(), [])
            self.screens['pane'] = [' π > ◑ Sol >', '╰─', ' ']
            self.on_screen_read = lambda: pane.update(lastOutputAt=pane['lastOutputAt'] + 1)
            clock.return_value += 1
            self.assertEqual(self.serve_stalls(), [])

        episode = state.read(self.c, 'unavailable-notifications')[self.a]
        self.assertEqual(episode['reason'], 'journaled OMP session no longer at the pane (shell prompt)')
        self.assertEqual(episode['since'], since)

    def test_started_session_loss_and_changed_reason_get_distinct_grace_periods(self):
        journal = Path(self.a) / 'startup_S.jsonl'
        journal.touch()
        lane = self.stall_lane(recorded=False, journal=journal)
        self.c['builder']['unavailable_notify_seconds'] = 5
        now = lane.last_event_at + 10
        messages = []

        def request(_, verb, *argv, before_submit, **_kwargs):
            self.assertEqual(verb, 'send')
            before_submit()
            messages.append(dict(zip(argv[::2], argv[1::2])))
            return {'message': {'id': f'msg_{len(messages)}'}}

        def tick(seconds=0):
            nonlocal now
            now += seconds
            self.assertEqual(self.serve_stalls(), [])

        with patch.object(mailbox, 'request', side_effect=request), \
                patch.object(stall_notices.time, 'time', side_effect=lambda: now):
            tick()
            self.screens['pane'] = ['bash-5.3$']
            tick()
            tick(4)
            self.assertEqual(messages, [])
            tick(1)
            notice, = messages
            self.assertIn('Phase: STARTED\nReason: journaled OMP session no longer at the pane',
                          notice['--body'])
            journal.unlink()
            tick(1800)  # Do not escalate the old reason or backdate the new one.
            tick(4)
            self.assertEqual(len(messages), 1)
            tick(1)
            self.assertEqual([m['--type'] for m in messages], ['status', 'status'])
            self.assertIn('Phase: STARTED\nReason: journaled OMP session log missing',
                          messages[-1]['--body'])

    def test_unavailable_notice_with_no_readable_fold_has_unknown_launch_and_age(self):
        path = state.directory(self.c) / (state.slot_key(self.a) + '.jsonl')
        path.unlink()
        self.c['builder']['unavailable_notify_seconds'] = 1
        now = time.time()

        def request(_, verb, *argv, before_submit, **_kwargs):
            self.assertEqual(verb, 'send')
            before_submit()
            return {'message': {'id': 'msg_ok'}}

        with patch.object(mailbox, 'request', side_effect=request) as native, \
                patch.object(stall_notices.time, 'time', side_effect=lambda: now):
            self.assertEqual(self.serve_stalls(), [])
            native.assert_not_called()
            now += 1
            self.assertEqual(self.serve_stalls(), [])
            now += 1800
            self.assertEqual(self.serve_stalls(), [])
            native.assert_called_once()
            self.assertIn('Unavailable: owner/scratch left unknown task', native.call_args.args)
            self.assertIn('Launch: unknown\nLast event age: unknown', native.call_args.args[-1])
        self.assertFalse(path.exists())

    def test_stall_notices_on_real_cli_path_with_simulated_lane(self):
        lane = self.stall_lane()
        # A fixed whole-second wall clock gives exact milliseconds at the boundary.
        baseline = int(lane.accepted_at) + 1
        now = baseline + 600
        messages = []

        def send(_, verb, *argv, before_submit, **_kwargs):
            self.assertEqual(verb, 'send')
            before_submit()
            record = state.read(self.c, 'stall-notifications')[self.a]
            message = dict(zip(argv[::2], argv[1::2]))
            self.assertEqual(record['notice' if message['--type'] == 'status' else 'escalation'], {})
            messages.append(message)
            return {'message': {'id': f'msg_{len(messages)}'}}

        with patch.object(mailbox, 'request', side_effect=send), \
                patch.object(stall_notices.time, 'time', side_effect=lambda: now):
            self.terminals[0]['lastOutputAt'] = (baseline + 1) * 1000
            self.assertEqual(self.serve_stalls(), [])
            self.assertEqual(messages, [])
            now += 1
            self.assertEqual(self.serve_stalls(), [])
            self.assertEqual(messages[0]['--run'], 'run-scratch')
            now += 1799
            self.assertEqual(self.serve_stalls(), [])
            self.assertEqual(len(messages), 1)
            now += 1
            # A stale/replaced pane must not borrow this launch's elapsed timer.
            self.terminals[0]['incarnationId'] = 'replacement'
            self.assertEqual(self.serve_stalls(), [])
            self.assertEqual(len(messages), 1)
            self.terminals[0]['incarnationId'] = 'exact'
            self.assertEqual(self.serve_stalls(), [])
            self.assertEqual(self.serve_stalls(), [])
            self.assertEqual([m['--type'] for m in messages], ['status', 'question'])
            self.assertEqual([m['--to'] for m in messages], ['run:run-scratch', 'run:run_escalation'])
            self.assertEqual(messages[-1]['--run'], 'run_escalation')
            self.assertEqual(messages[0]['--subject'], 'Stalled: owner/scratch left TASK-1')
            self.assertIn('PR: #11\nIdle minutes: 10.0', messages[0]['--body'])

            # A new stall after observed progress gets its own fresh timer.
            self.screens['pane'][0] = ' ⠙ 1s > ◑ Sol >'
            self.assertEqual(self.serve_stalls(), [])
            self.screens['pane'][:1] = ['Codex error event: token=fixture-secret', ' π > ◑ Sol >']
            self.terminals[0]['lastOutputAt'] = now * 1000
            self.assertEqual(self.serve_stalls(), [])
            self.assertEqual([m['--type'] for m in messages], ['status', 'question', 'status'])
            self.assertTrue(messages[-1]['--body'].endswith('Idle minutes: 0.0\nError: Codex error event'))
            self.assertNotIn('fixture-secret', messages[-1]['--body'])

    def test_current_codex_policy_refusal_is_redacted_and_requests_triage_only(self):
        lane = self.stall_lane()
        now = int(lane.accepted_at) + 1
        messages = []

        def send(_, verb, *argv, before_submit, **_kwargs):
            self.assertEqual(verb, 'send')
            before_submit()
            messages.append(dict(zip(argv[::2], argv[1::2])))
            return {'message': {'id': f'msg_{len(messages)}'}}

        def observe(*diagnostic, wrapped=(), spaces_after=()):
            self.screens['pane'] = [*diagnostic, ' π > ◑ Sol >', '╰─']
            self.screen_rows['pane'] = [{'wrapped': i in wrapped, 'trailingSpaces': int(i in spaces_after)}
                                        for i in range(len(self.screens['pane']))]
            self.terminals[0]['lastOutputAt'] = now * 1000
            self.assertEqual(self.serve_stalls(), [])

        with patch.object(mailbox, 'request', side_effect=send), \
                patch.object(stall_notices.time, 'time', side_effect=lambda: now):
            observe('Codex error event: private text mentions cyber_policy (code=server_error)')
            self.assertTrue(messages[-1]['--body'].endswith('Error: Codex error event'))

            now += 1
            # Stock OMP banner is application-wrapped, not an xterm soft-wrap.
            rule = '─' * 52
            banner = (rule, ' ✘ Codex error event: private refusal',
                      '   (code=cyber_policy)', ' Dismissed when you send your next message.', rule)
            observe(*banner)
            self.assertEqual(len(messages), 2)
            notice = messages[-1]
            self.assertEqual(notice['--to'], 'run:run-scratch')
            self.assertTrue(notice['--body'].endswith(
                'Error: Provider content-policy refusal\n'
                'Main triage only. Do not retry or resume the refused work.'))

            now += 1800
            # xterm trims the space before the suffix and can also split within a code.
            observe('✗ Codex response failed: private refusal', '(code=content_pol',
                    'icy_violation, status=failed)', wrapped=(1, 2), spaces_after=(0,))
            self.assertEqual([m['--type'] for m in messages], ['status', 'status', 'question'])
            self.assertEqual(messages[-1]['--to'], 'run:run_escalation')
            self.assertIn('Error: Provider content-policy refusal\n'
                          'Main triage only. Do not retry or resume the refused work.', messages[-1]['--body'])
            for message in messages:
                body = message['--body'].replace(f'Lane: {self.a}', 'Lane: [temp lane]')
                self.assertNotRegex(body, 'private|cyber_policy|content_policy_violation|code=')

            now += 1
            observe(*banner, 'New ordinary output')
            now += 1
            observe(*banner[1:])  # No opening rule: the current banner is not proven.
            now += 1
            observe('Codex error event: private refusal (code=cyber_policy)', wrapped=(0,))
            self.assertEqual(len(messages), 3)

    def test_stall_signature_changes_without_observed_progress(self):
        lane = self.stall_lane()
        baseline = int(lane.accepted_at) + 1
        now = baseline + 600
        messages = []

        def send(_, verb, *argv, before_submit, **_kwargs):
            before_submit()
            messages.append(dict(zip(argv[::2], argv[1::2])))
            return {'message': {'id': f'msg_{len(messages)}'}}

        with patch.object(mailbox, 'request', side_effect=send), \
                patch.object(stall_notices.time, 'time', side_effect=lambda: now):
            self.terminals[0]['lastOutputAt'] = baseline * 1000
            self.assertEqual(self.serve_stalls(), [])
            self.assertIn('Error: none observed', messages[-1]['--body'])

            # The error appears between the screen read and timestamp recheck.
            # Do not associate the old idle screen with the new output boundary.
            now += 1800

            def new_output():
                self.screens['pane'].insert(0, 'Codex error event: private details')
                self.terminals[0]['lastOutputAt'] = now * 1000

            self.on_screen_read = new_output
            self.assertEqual(self.serve_stalls(), [])
            self.assertEqual(len(messages), 1)
            self.assertEqual(self.serve_stalls(), [])
            self.assertIn('Error: Codex error event', messages[-1]['--body'])

            now += 1799
            self.screens['pane'][0] = 'CODEX ERROR EVENT: different private details'
            self.terminals[0]['lastOutputAt'] = now * 1000
            self.assertEqual(self.serve_stalls(), [])
            self.terminals[0]['connected'] = False
            now += 1
            self.assertEqual(self.serve_stalls(), [])
            self.assertEqual(len(messages), 2)
            self.terminals[0]['connected'] = True
            self.assertEqual(self.serve_stalls(), [])
            self.assertEqual([m['--type'] for m in messages], ['status', 'status', 'question'])

            self.screens['pane'][0] = 'Provider error'
            self.terminals[0]['lastOutputAt'] = now * 1000
            self.assertEqual(self.serve_stalls(), [])
            self.assertEqual(self.serve_stalls(), [])
            self.assertEqual([m['--type'] for m in messages], ['status', 'status', 'question', 'status'])
            self.assertIn('Error: Provider error', messages[-1]['--body'])

            # A different screen at the same timestamp can't prove a fresh
            # episode, but the still-stalled lane must not lose escalation.
            now += 1800
            self.screens['pane'][0] = 'Rate limit exceeded'
            self.assertEqual(self.serve_stalls(), [])
            self.assertEqual([m['--type'] for m in messages],
                             ['status', 'status', 'question', 'status', 'question'])
            self.assertIn('Error: Rate limit exceeded', messages[-1]['--body'])

    def test_stall_notice_requires_recorded_canonical_thread(self):
        self.stall_lane(recorded=False)
        self.screens['pane'].insert(0, 'Codex error event')
        with patch.object(mailbox, 'request') as native:
            self.assertEqual(self.serve_stalls(), [])
        native.assert_not_called()
        self.assertIsNone(state.read(self.c, 'stall-notifications'))

    def test_stall_notices_exclude_covered_settled_and_parked_lanes(self):
        lane = self.stall_lane()
        self.terminals[0]['lastOutputAt'] = (lane.accepted_at + 1) * 1000
        with patch.object(mailbox, 'request') as send, \
                patch.object(stall_notices.time, 'time', return_value=lane.accepted_at + 2401):
            self.screens['pane'][0] += ' ⚙ 1'
            self.assertEqual(self.serve_stalls(), [])
            self.screens['pane'][0] = ' π > ◑ Sol >'
            lease = Path(watcher._watch_state(self.c, 11, 123)['_state'])
            with state.lock({'_state': lease}, 'active'):
                self.assertEqual(self.serve_stalls(), [])
            name, attempt = lane_threads._read_attempt(self.c, lane)
            state.write(self.c, name, {**attempt, 'result': {'settled_at': lane.accepted_at + 60}})
            self.assertEqual(self.serve_stalls(), [])
            with lanelog.locked(self.c, self.a, existing=True) as log:
                log.append('parked', {**lanelog._launch_observation(lane), 'resume_note': 'note'},
                           expected_seq=lane.seq)
            self.assertEqual(self.serve_stalls(), [])
        send.assert_not_called()

    def test_recovered_provider_error_above_new_output_is_not_current(self):
        lane = self.stall_lane()
        now = int(lane.accepted_at) + 1
        self.screens['pane'].insert(0, 'Codex error event')
        self.terminals[0]['lastOutputAt'] = now * 1000

        def send(*_, before_submit, **_kwargs):
            before_submit()
            return {'message': {'id': 'msg_ok'}}

        with patch.object(mailbox, 'request', side_effect=send) as native, \
                patch.object(stall_notices.time, 'time', side_effect=lambda: now):
            for footer in (' ⠙ 1s > ◑ Sol >', ' π > ◑ Sol > ⚙ 1'):
                self.screens['pane'][1] = footer
                self.assertEqual(self.serve_stalls(), [])
            native.assert_not_called()
            self.screens['pane'][1] = ' π > ◑ Sol >'
            self.assertEqual(self.serve_stalls(), [])
            native.assert_called_once()
            # Progress arrives while the old error remains in the last screen rows.
            now += 1800
            self.screens['pane'].insert(1, 'Recovered; the patch is ready.')
            self.terminals[0]['lastOutputAt'] = now * 1000
            self.assertEqual(self.serve_stalls(), [])
            native.assert_called_once()
            self.assertEqual(state.read(self.c, 'stall-notifications'), {})

    def test_stall_notice_reconciles_pending_receipt_without_resending(self):
        lane = self.stall_lane()
        self.screens['pane'].insert(0, 'Codex error event')
        now = int(lane.accepted_at) + 1
        completed = False
        types = []

        def request(_, verb, *argv, before_submit=None, **_kwargs):
            if verb == 'request-show':
                self.assertEqual(argv, ('--request', 'native-id'))
                return {'requestId': 'native-id', 'method': 'orchestration.send',
                        'state': 'completed' if completed else 'pending',
                        'receipt': {'message': {'id': 'msg_status'}}}
            before_submit()
            kind = dict(zip(argv[::2], argv[1::2]))['--type']
            types.append(kind)
            if kind == 'status':
                raise CommandError('lost reply', ambiguous_request_id='native-id')
            return {'message': {'id': 'msg_question'}}

        with patch.object(mailbox, 'request', side_effect=request), \
                patch.object(stall_notices.time, 'time', side_effect=lambda: now):
            self.assertEqual(self.serve_stalls(), ['TASK-1 lane observation or notice unavailable'])
            self.assertEqual(self.serve_stalls(), [])
            completed = True
            now += 30
            self.assertEqual(self.serve_stalls(), [])
            now += 1799
            self.assertEqual(self.serve_stalls(), [])
            self.assertEqual(types, ['status'])
            now += 1
            self.assertEqual(self.serve_stalls(), [])
            self.assertEqual(types, ['status', 'question'])

    def test_wrapped_provider_diagnostic_is_current_at_end_of_transcript(self):
        lane = self.stall_lane()
        now = int(lane.accepted_at) + 1
        self.terminals[0]['lastOutputAt'] = now * 1000
        self.screens['pane'][:0] = ['✖ Rate limit exceeded: detail', 'wrapped detail']
        self.screen_rows['pane'] = [{'wrapped': flag} for flag in (False, True, False, False, False)]

        def send(*_, before_submit, **_kwargs):
            before_submit()
            return {'message': {'id': 'msg_ok'}}

        with patch.object(mailbox, 'request', side_effect=send) as native, \
                patch.object(stall_notices.time, 'time', return_value=now):
            self.assertEqual(self.serve_stalls(), [])
            native.assert_called_once()
            self.assertIn('Error: Rate limit exceeded', native.call_args.args[-1])
            self.assertNotIn('wrapped detail', native.call_args.args[-1])

    def test_stall_notice_lost_response_does_not_resend(self):
        self.stall_lane()
        self.screens['pane'] = ['[Uncaught Exception] Error: private payload',
                                '  at readNative', 'bash-5.3$']
        self.terminals[0]['agentIdentity'] = None

        def lost(*_, before_submit, **_kwargs):
            before_submit()
            raise CommandError('lost reply')

        with patch.object(mailbox, 'request', side_effect=lost) as send:
            self.assertEqual(self.serve_stalls(), ['TASK-1 lane observation or notice unavailable'])
            self.assertEqual(self.serve_stalls(), [])
        send.assert_called_once()

    def test_opt_in_notifies_once_per_revision_even_across_restarts(self):
        pr = self.orphan_pr()
        self.github['prs'] = [pr]
        args = ('serve', '--once', '--no-deliver', '--notify-orphan-prs')

        def request(_, verb, *argv, before_submit, **_kwargs):
            self.assertEqual(verb, 'send')
            self.assertEqual(argv[:6], ('--from', 'main', '--to', 'run:run-scratch', '--type', 'status'))
            self.assertIn(pr['url'], argv[-1])
            before_submit()
            if sent.call_count == 2:
                raise CommandError('lost native reply')
            return {'message': {'id': 'msg_ok'}}

        updated = self.orphan_pr(age=12000)['updated_at']
        with patch.object(mailbox, 'request', side_effect=request) as sent:
            for head, stamp, expected_calls, expected_failures in (
                ('a', pr['updated_at'], 1, []), ('a', pr['updated_at'], 1, []),
                ('b', pr['updated_at'], 2, ['PR #11 orphan notice not confirmed']),
                ('b', pr['updated_at'], 2, []), ('b', updated, 3, []), ('b', updated, 3, []),
            ):
                pr.update(head=head * 40, updated_at=stamp)
                code, out, err = self.run_cli(*args)
                self.assertEqual(code, 0, err)
                self.assertEqual(sent.call_count, expected_calls)
                self.assertEqual(json.loads(out)['delivery_failures'], expected_failures)

    def test_unavailable_evidence_does_not_classify_as_unowned(self):
        self.github['prs'] = [self.orphan_pr()]
        with lanelog.locked(self.c, self.a, existing=True):
            self.observe()
        self.assertNotIn('orphan_prs', state.read(self.c, 'snapshot'))
        self.github['repo_move_error'] = 'repository moved'
        self.observe()
        self.assertEqual(state.read(self.c, 'snapshot')['orphan_prs'], [])

    def test_delivery_and_event_hook_are_refused_before_any_supervisor_state(self):
        from fleet import service
        for args, hooks, diagnostic in (
            (('serve', '--once'), {}, 'requires --no-deliver'),
            (('serve', '--once', '--push-status'), {}, 'requires --no-deliver'),
            (('serve', '--once', '--no-deliver'), {'event': ['hook']}, 'hooks.event is retired'),
            (('install-service',), {'event': ['hook']}, 'hooks.event is retired'),
        ):
            with self.subTest(args=args), patch.object(service, '_install') as install:
                self.c['hooks'] = hooks
                code, _, err = self.run_cli(*args)
                self.assertEqual(code, 2)
                self.assertIn(diagnostic, err)
                self.assertFalse((self.directory / 'snapshot.json').exists())
                self.assertFalse((self.directory / 'supervisor.lock').exists())
                install.assert_not_called()
