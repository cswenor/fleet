"""Budget deferral must not disable local health or repeatedly notify Main."""
from contextlib import redirect_stdout
from datetime import datetime, timezone
import io
import json
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from fleet import cli, commands, github, github_api, snapshot, supervisor, watcher
from test_github_api import budget, response
from test_supervisor import sample, pr


class BudgetFlowTests(unittest.TestCase):
    def test_supervisor_budget_window_relays_once_and_keeps_health(self):
        with tempfile.TemporaryDirectory() as directory:
            c = {'_state': directory, 'coordinator': {'run': 'r'}, 'hooks': {},
                 'status': {'url': '', 'token_env': ''}}
            current = sample(pr())
            del current['github']
            current['github_budget'] = {'blocked': True, 'reset': 1000}
            current['disk'] = {'low': True, 'free_gb': 1}
            delivered = []
            with patch.object(supervisor.snapshot, 'collect', return_value=current), patch.object(
                    supervisor, 'enqueue', side_effect=lambda c, e, r: delivered.append(e) or {}):
                supervisor.cycle(c)
                supervisor.cycle(c)
                current['github_budget']['reset'] = 2000
                supervisor.cycle(c)
            budget = [e for e in delivered if e['subject'] == 'github budget low']
            self.assertEqual(len(budget), 2)
            self.assertTrue(all(not e.get('urgent') for e in budget))
            self.assertTrue(any('disk' in e['key'] for e in delivered))
            self.assertFalse(any('collection error' in e['subject'] for e in delivered))

    def test_budget_deferred_snapshot_withholds_launch_without_collection_error(self):
        with tempfile.TemporaryDirectory() as directory:
            c = {'_state': directory, 'repo': 'o/r', 'root': directory,
                 'disk': {'path': directory, 'min_free_gb': 0}, 'builder': {'max': 2}}
            context = MagicMock()
            session = context.__enter__.return_value
            session.stats = {'requests': 0, 'not_modified': 0}
            session.budget = {'reset': 1000}
            session.blocked_until = 1000
            with patch.object(github_api, 'Session', return_value=context), patch.object(
                    snapshot.github, 'collect', side_effect=github_api.BudgetLow(1000)), patch.object(
                    snapshot.health, 'collect', return_value={'builders': [], 'errors': []}), patch.object(
                    snapshot.health, 'coordinator', return_value={'terminal': 'main', 'state': 'up'}), patch.object(
                    snapshot.quota, 'collect', return_value={'may_start': True}), patch.object(
                    snapshot.time, 'time', return_value=100):
                result = snapshot.collect(c)
            self.assertEqual(result['errors'], [])
            self.assertIn('inventory', result)
            self.assertFalse(snapshot.may_start(c, result)['may_start'])

    def test_watcher_returns_budget_deferral_without_sleeping(self):
        context = MagicMock()
        session = context.__enter__.return_value
        session.stats = {'requests': 0, 'not_modified': 0}
        session.blocked_until = 1000
        session.auth = {'kind': 'app_installation'}
        with tempfile.TemporaryDirectory() as directory, patch.object(github_api, 'Session', return_value=context), patch.object(
                watcher, 'gh', return_value={'id': 1234}), patch.object(
                watcher.github, 'collect', side_effect=github_api.BudgetLow(1000)) as collect, patch.object(
                watcher.time, 'time', return_value=100), patch.object(watcher.time, 'sleep') as sleep:
            result = watcher.watch({'repo': 'o/r', '_state': directory}, 1, timeout=20, interval=1)
        self.assertEqual(result, {'pr': 1, 'event': 'github_budget_deferred', 'until': 1000})
        collect.assert_called_once()
        sleep.assert_not_called()

    def test_watch_pr_cli_when_actions_history_leaves_no_budget_for_membership(self):
        now = datetime.now(timezone.utc)
        reset = int(now.timestamp()) + 600
        base = 'a' * 40
        pull = {'number': 7, 'title': 'Non-lead', 'html_url': 'https://example/pr/7',
                'head': {'sha': 'head-7', 'ref': 'feature-7'}, 'base': {'repo': {'id': 1234}},
                'state': 'open', 'mergeable_state': 'clean', 'closed_at': None,
                'created_at': now.isoformat(), 'updated_at': now.isoformat()}
        run = {'id': 5, 'head_sha': 'group', 'conclusion': 'failure', 'status': 'completed',
               'head_branch': f'gh-readonly-queue/main/pr-8-{base}', 'created_at': now.isoformat(),
               'html_url': 'https://example/run/5', 'pull_requests': [{'number': 8}]}
        commits = [
            {'sha': 'group', 'parents': [{'sha': 'first'}, {'sha': 'head-8'}],
             'commit': {'message': 'Lead (#8)'}},
            {'sha': 'first', 'parents': [{'sha': base}, {'sha': 'head-7'}],
             'commit': {'message': 'Non-lead (#7)'}}]
        for scenario in ('budget', 'complete', 'incomplete', 'closed', 'dirty'):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as directory:
                def transport(argv, cwd, **options):
                    if argv[2] == 'graphql':
                        data = {'data': {'repository': {'pullRequest': {'mergeQueueEntry': None}}}}
                        return subprocess.CompletedProcess(argv, 0, json.dumps(data), '')
                    endpoint = argv[5]
                    if endpoint == 'https://api.github.com/repos/owner/repo':
                        return response({'id': 1234})
                    if endpoint == 'repos/owner/repo/pulls/7':
                        fields = {'closed': {'state': 'closed', 'closed_at': now.isoformat()},
                                  'dirty': {'mergeable_state': 'dirty'}}
                        return response(pull | fields.get(scenario, {}))
                    if '/check-runs?' in endpoint:
                        return response({'check_runs': []})
                    if '/actions/runs?' in endpoint:
                        return response({'workflow_runs': [run]}, headers=budget(
                            remaining=500 if scenario in ('complete', 'incomplete') else 499, reset=reset))
                    if '/compare/' in endpoint:
                        return (response({'commits': commits}) if scenario == 'complete' else
                                response(status=404, code=1))
                    if any(part in endpoint for part in ('/statuses?', '/comments?', '/reviews?')):
                        return response([])
                    raise AssertionError(endpoint)

                c = {'repo': 'owner/repo', 'root': directory, '_state': directory}
                with patch('fleet.config.load', return_value=c), \
                        patch('fleet.github_auth.resolve', return_value=(None, {'kind': 'app_installation'})), \
                        patch('sys.argv', ['fleet', 'watch-pr', '7', '--timeout', '1']), \
                        patch.dict(github._pr_group_cache, clear=True), \
                        patch.object(commands, '_execute', side_effect=transport) as execute, \
                        redirect_stdout(io.StringIO()) as stdout:
                    code = cli.main()
                result = json.loads(stdout.getvalue())
                compare_calls = sum('/compare/' in call.args[0][5] for call in execute.call_args_list
                                    if call.args[0][2] == '-i')
                self.assertEqual(compare_calls, int(scenario in ('complete', 'incomplete')))
                if scenario == 'budget':
                    self.assertEqual((code, result), (5, {
                        'pr': 7, 'event': 'github_budget_deferred', 'until': reset}))
                elif scenario == 'complete':
                    self.assertEqual(code, 0)
                    self.assertEqual([(e['pr'], e['subject']) for e in result['events']],
                                     [(7, 'Merge group 5 failure')])
                elif scenario == 'dirty':
                    self.assertEqual(code, 0)
                    self.assertEqual(len(result['events']), 1)
                    self.assertIn('DIRTY', result['events'][0]['subject'])
                else:
                    self.assertEqual((code, result['event']),
                                     (0, 'closed' if scenario == 'closed' else 'timeout'))

    def test_supervisor_retains_group_failures_across_optional_history_outage(self):
        import copy
        from fleet import state
        with tempfile.TemporaryDirectory() as directory:
            c = {'_state': directory, 'coordinator': {'run': 'r'}, 'hooks': {},
                 'status': {'url': '', 'token_env': ''}}
            known = sample(pr())
            run = {'id': 5, 'conclusion': 'failure', 'prs': [1],
                   'membership_complete': True, 'url': 'https://example/run/5'}
            known['github'].update(repo_id=1234, merge_group_runs=[run])
            unavailable = copy.deepcopy(known)
            unavailable['github']['merge_group_runs'] = []
            unavailable['github']['merge_group_unknown'] = True
            unavailable['github']['unavailable'] = ['Actions history HTTP 403']
            delivered = []
            with patch.object(supervisor, 'enqueue',
                              side_effect=lambda c, e, r: delivered.append(e) or {}):
                for current in (known, unavailable, copy.deepcopy(unavailable), known):
                    with patch.object(supervisor.snapshot, 'collect', return_value=current):
                        supervisor.cycle(c)
                    self.assertEqual(state.read(c, 'supervisor')['github']['merge_group_runs'], [run])
            group_reports = [e for e in delivered if e['key'].startswith('group:')]
            self.assertEqual(len(group_reports), 1)
            replacement = copy.deepcopy(unavailable)
            replacement['github'].update(repo_id=4321, merge_group_runs=[])
            with patch.object(supervisor.snapshot, 'collect', return_value=replacement):
                supervisor.cycle(c, deliver=False)
            self.assertEqual(state.read(c, 'snapshot')['github']['merge_group_runs'], [])
