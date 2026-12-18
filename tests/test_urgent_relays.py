import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import yaml

from fleet import config, critical_path, health, state, supervisor
from fleet.commands import CommandError


def snapshot():
    return {'errors': [], 'lane_log': {'lanes': []}, 'github': {'prs': [
        {'number': 1, 'url': 'https://example/pr/1', 'branch': 'feature', 'head': 'sha',
         'state': 'open', 'checks': [], 'comments': [], 'reviews': []}],
        'merge_group_runs': [], 'repo_id': 123},
        'inventory': {'errors': [], 'stray_worktrees': [],
                      'worktrees': [{'id': 'w', 'branch': 'feature'}],
                      'builders': [{'terminal': 'builder', 'worktree': 'w', 'path': '/slot',
                                    'task': 'TASK-37', 'title': 'Builder', 'model': 'provider/model',
                                    'connected': True, 'flags': []}]},
        'quota': {'known': True, 'may_start': True}, 'disk': {'low': False}}


class SupervisorObservationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.c = {'_state': directory.name, 'coordinator': {'run': 'r', 'terminal': 'main'},
                  'repo': 'owner/project', 'hooks': {}, 'status': {'url': '', 'token_env': ''}}
        self.s = snapshot()
        self.now = 0
        collect = patch.object(supervisor.snapshot, 'collect', side_effect=lambda c, **_: {
            **copy.deepcopy(self.s), 'repo': c['repo'], 'generated_at': self.now})
        collect.start()
        self.addCleanup(collect.stop)
        metadata = patch.object(critical_path, 'gh', side_effect=lambda *args: {
            'id': self.s['github']['repo_id'], 'url': 'https://api.github.com/repos/owner/project'})
        metadata.start()
        self.addCleanup(metadata.stop)

    def cycle(self, now):
        self.now = now
        with patch.object(supervisor.time, 'time', return_value=now):
            return supervisor.cycle(self.c)

    def manage_critical(self, action, pr):
        with patch.object(supervisor.time, 'time', return_value=self.now):
            return critical_path.manage(self.c, action, pr)

    def test_large_local_churn_marker_does_not_enter_central_snapshot(self):
        pr = self.s['github']['prs'][0]
        pr['churn'] = {'divergence': {'files': ['file-' + str(n) for n in range(500)]}}
        self.c['status'] = {'url': 'https://example.test', 'token_env': 'TEST_CHURN_TOKEN',
                            'push_seconds': 60}
        with patch.dict(os.environ, {'TEST_CHURN_TOKEN': 'fixture'}), patch.object(
                supervisor.urllib.request, 'build_opener') as opener:
            opener.return_value.open.return_value.__enter__.return_value.status = 200
            supervisor.push(self.c, self.s, {})
        pushed = json.loads(opener.return_value.open.call_args.args[0].data)
        self.assertEqual(pushed['github']['prs'], [{k: v for k, v in pr.items() if k != 'churn'}])
        self.assertEqual(len(pr['churn']['divergence']['files']), 500)

    def test_critical_path_list_remains_local(self):
        state.write(self.c, 'critical-path', [1, 2])
        self.cycle(100)
        with patch.dict('os.environ', {'ORCA_TERMINAL_HANDLE': 'main'}):
            self.assertEqual(self.manage_critical('list', None), [])
            self.assertEqual(self.manage_critical('add', 1), [1])
            self.assertEqual(self.manage_critical('add', 2), [1, 2])
        self.cycle(3700)
        with patch.dict('os.environ', {'ORCA_TERMINAL_HANDLE': 'main'}):
            self.assertEqual(self.manage_critical('remove', 1), [2])
            self.assertEqual(self.manage_critical('list', None), [2])

    def test_replacement_repo_does_not_inherit_critical_path_list(self):
        with patch.dict('os.environ', {'ORCA_TERMINAL_HANDLE': 'main'}):
            self.cycle(0)
            self.assertEqual(self.manage_critical('add', 1), [1])
            self.s['github']['repo_id'] = 456
            self.cycle(301)
            self.assertEqual(self.manage_critical('list', None), [])

    def test_failed_identity_lookup_leaves_designations_unchanged(self):
        self.cycle(0)
        with patch.dict('os.environ', {'ORCA_TERMINAL_HANDLE': 'main'}):
            self.assertEqual(self.manage_critical('add', 1), [1])
            with patch.object(critical_path, 'gh', side_effect=CommandError('offline')):
                with self.assertRaisesRegex(CommandError, 'offline'):
                    self.manage_critical('remove', 1)
            self.assertEqual(self.manage_critical('list', None), [1])

    def test_designations_require_fresh_matching_supervisor_authority(self):
        self.cycle(60)
        saved = {'repo_id': 123, 'prs': [2]}
        state.write(self.c, 'critical-path', saved)
        observation = state.read(self.c, 'snapshot', {})
        with patch.dict('os.environ', {'ORCA_TERMINAL_HANDLE': 'main'}):
            for github_data, now in (({'repo_id': None}, 60), ({'repo_id': 456}, 60),
                                     (None, 60), ({'repo_id': 123}, 10000)):
                self.now = now
                state.write(self.c, 'snapshot', {**observation, 'github': github_data})
                for action, pr in (('add', 1), ('remove', 2), ('list', None)):
                    with self.subTest(github_data=github_data, now=now, action=action):
                        with self.assertRaisesRegex(CommandError, 'restart or repair the project supervisor'):
                            self.manage_critical(action, pr)
                        self.assertEqual(state.read(self.c, 'critical-path', None), saved)

    def test_enterprise_project_cannot_designate_a_github_com_namesake(self):
        def metadata(c, command, endpoint):
            host = 'api.github.com' if endpoint.startswith('https://api.github.com/') else 'git.example'
            return {'id': 123, 'url': f'https://{host}/repos/{c["repo"]}'}

        saved = {'repo_id': 123, 'prs': [2]}
        state.write(self.c, 'critical-path', saved)
        with (patch.dict('os.environ', {'ORCA_TERMINAL_HANDLE': 'main', 'GH_HOST': 'git.example'}),
              patch.object(critical_path, 'gh', side_effect=metadata)):
            for action, pr in (('add', 1), ('remove', 2), ('list', None)):
                with self.subTest(action=action):
                    with self.assertRaisesRegex(CommandError, 'GitHub.com repository ID unavailable'):
                        self.manage_critical(action, pr)
                    self.assertEqual(state.read(self.c, 'critical-path', None), saved)

    def test_invalid_critical_path_state_does_not_stop_supervision(self):
        state.write(self.c, 'critical-path', None)
        self.s['inventory']['stray_worktrees'] = ['/stray']
        observed, _ = self.cycle(2700)
        self.assertEqual(observed['errors'], [])
        self.assertEqual(observed['inventory']['stray_worktrees'], ['/stray'])
        with patch.dict('os.environ', {'ORCA_TERMINAL_HANDLE': 'main'}):
            with self.assertRaisesRegex(ValueError, r'critical-path\.json'):
                self.manage_critical('list', None)
            self.assertEqual(self.manage_critical('add', 1), [1])


class ObservationConfigTests(unittest.TestCase):
    def test_existing_idle_threshold_is_strictly_exceeded(self):
        terminal = {'connected': True, 'lastOutputAt': 1000,
                    'projection': {'provider': {'model': 'provider/model'}}}
        for now, idle in [(2701, False), (2702, True)]:
            _, flags, _ = health.classify(terminal, '', None, 2700, now)
            self.assertEqual('idle' in flags, idle)

    def test_config_defaults_overrides_and_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'fleet.yml'
            c = {'version': 1, 'repo': 'owner/project', 'root': directory, 'lane_log': 'log',
                 'orca_repo_id': 'repo', 'pad_workspace': 'workspace', 'orca': '/orca',
                 'builder': {'model': 'model', 'resolved_model': 'provider/model',
                             'rules_file': 'rules', 'slots': [str(Path(directory).resolve())]},
                 'coordinator': {'run': 'r', 'terminal': 'main'}}
            path.write_text(yaml.safe_dump(c))
            for github in (None, []):
                c['github'] = github
                path.write_text(yaml.safe_dump(c))
                with self.subTest(github=github), self.assertRaisesRegex(ValueError, 'github'):
                    config.load(path)
            c['github'] = {'parked_labels': ['parked'], 'pr_churn': {'enabled': True, 'commits': 10}}
            for urgent in [{'events': []}, {'events': ['merge_group_failure', 'pr_churn', 'wrong_model']},
                           {'events': ['pr_stuck', 'wrong_model'], 'pr_stuck_minutes': 0.5,
                                            'critical_path_stall_minutes': 1.5}]:
                c['urgent'] = urgent
                path.write_text(yaml.safe_dump(c))
                loaded = config.load(path)['urgent']
                self.assertEqual(loaded['events'], urgent['events'])
            for urgent in [None, [], {'events': 'all'}, {'events': ['unknown']},
                           {'events': ['idle', 'idle']}, {'events': [None]}]:
                with self.subTest(urgent=urgent):
                    c['urgent'] = urgent
                    path.write_text(yaml.safe_dump(c))
                    with self.assertRaisesRegex(ValueError, 'urgent'):
                        config.load(path)
            c.pop('urgent')
            for patterns in (None, '', '/scratch/*', [''], [' '], ['relative/*'], [None], [1]):
                c['coordinator']['expected_worktree_globs'] = patterns
                path.write_text(yaml.safe_dump(c))
                with self.subTest(patterns=patterns), self.assertRaisesRegex(
                        ValueError, 'coordinator.expected_worktree_globs'):
                    config.load(path)
            for patterns in ([], ['/scratch/TASK-*/wt*']):
                c['coordinator']['expected_worktree_globs'] = patterns
                path.write_text(yaml.safe_dump(c))
                self.assertEqual(config.load(path)['coordinator']['expected_worktree_globs'], patterns)
            for key in ('stall_minutes', 'stall_after_ci_minutes'):
                for minutes in (0.5, 15):
                    c['builder'][key] = minutes
                    path.write_text(yaml.safe_dump(c))
                    self.assertEqual(config.load(path)['builder'][key], minutes)
                for minutes in (0, -1, True, '15', None, float('inf'), float('nan')):
                    with self.subTest(key=key, minutes=minutes):
                        c['builder'][key] = minutes
                        path.write_text(yaml.safe_dump(c))
                        with self.assertRaisesRegex(ValueError, 'builder.' + key):
                            config.load(path)
                c['builder'].pop(key)


if __name__ == '__main__':
    unittest.main()
