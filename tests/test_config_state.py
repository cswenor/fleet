from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import yaml

from fleet import cli, config, lane_import, lanelog, state


class ConfigStateTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.state = self.root / 'state' / 'fleet'
        self.path = self.root / 'fleet.yml'
        self.enterContext(patch.dict(os.environ, {'XDG_STATE_HOME': str(self.state.parent)}))

    def load(self, repo, mode='log', *, with_slot=True, **settings):
        raw = {
            'version': 1, 'repo': repo, 'root': str(self.root),
            'orca_repo_id': 'repo', 'pad_workspace': 'workspace',
            'builder': {'model': 'provider/model', 'resolved_model': 'provider/model',
                        'rules_file': 'RULES.md', 'slots': [str(self.root)] if with_slot else []},
            'coordinator': {'run': 'run', 'terminal': 'main'},
            **settings,
        }
        if mode is not None:
            raw['lane_log'] = mode
        self.path.write_text(yaml.safe_dump(raw))
        return config.load(self.path, require_orca=False)

    def test_read_app_external_repositories_are_explicit_and_unambiguous(self):
        auth = {'app_env_file': '/private/builder.env', 'installation_id': 42,
                'external_repos': ['Owner/Consumer']}
        c = self.load('Owner/Project', github={'read_auth': auth})
        self.assertEqual(c['github']['read_auth']['external_repos'], ['owner/consumer'])
        for repos in ('owner/consumer', [42], ['https://github.com/owner/consumer'],
                      ['owner/CONSUMER', 'Owner/consumer'], ['owner/PROJECT'],
                      [f'owner/repo-{i}' for i in range(100)]):
            with self.subTest(repos=repos), self.assertRaisesRegex(ValueError, 'external_repos|OWNER/REPO'):
                self.load('Owner/Project', github={'read_auth': {**auth, 'external_repos': repos}})

    def test_cli_malformed_project_yaml_reports_only_path_and_available_location(self):
        for case, document, location in (
            ('scanner', b'version: 1\nprivate: FAKE_SECRET: extra\n', ' at line 2, column 21'),
            ('reader', b'version: 1\r\nprivate: FAKE_SECRET\x00\n', ' at line 2, column 21'),
            ('encoding', b'version: 1\r\nprivate: FAKE_SECRET\xc3\xa9\xff\n', ': invalid text encoding'),
            ('scalar', b'version: 1\nprivate: !!bool FAKE_SECRET\n', ''),
            ('mapping', b'version: 1\nprivate: !!bool {=: FAKE_SECRET}\n', ''),
            ('timestamp', b'version: 1\nprivate: !!timestamp {=: FAKE_SECRET}\n', ''),
            ('escape', b'version: 1\nprivate: "FAKE_SECRET\\U00110000"\n', ''),
        ):
            with self.subTest(case=case):
                self.path.write_bytes(document)
                result = subprocess.run(
                    [sys.executable, '-X', 'utf8', '-m', 'fleet.cli', '--config', str(self.path),
                     'status', '--lane-log', '--json'],
                    capture_output=True, text=True, timeout=5,
                )
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, '')
                self.assertEqual(result.stderr, f'fleet: invalid YAML in {str(self.path)!r}{location}\n')

    def test_cli_undecodable_cp1252_does_not_report_coordinates(self):
        self.path.write_bytes(b'version: 1\nprivate: FAKE_SECRET\x85x\x81\n')
        argv = ['fleet', '--config', str(self.path), 'status', '--lane-log', '--json']
        with (patch('sys.argv', argv),
              patch.object(config, 'flags', SimpleNamespace(utf8_mode=False)),
              patch.object(config.locale, 'getencoding', return_value='cp1252'),
              redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err):
            self.assertEqual(cli.main(), 2)
        self.assertEqual(out.getvalue(), '')
        self.assertEqual(err.getvalue(), f'fleet: invalid YAML in {str(self.path)!r}: invalid text encoding\n')

    def test_project_configs_require_explicit_log_mode(self):
        for mode in ('legacy', None):
            with self.subTest(mode=mode), self.assertRaises(ValueError) as error:
                self.load('owner/project', mode)
            self.assertEqual(str(error.exception),
                             'lane_log: legacy is not supported by this Fleet revision; '
                             'run cutover on a pinned prior revision (docs/main/lane-cutover.md)')
        self.assertEqual(self.load('owner/project')['lane_log'], 'log')

    def test_empty_slots_do_not_admit_a_legacy_config(self):
        for mode in ('legacy', None):
            with self.subTest(mode=mode), self.assertRaisesRegex(ValueError, 'missing builder.slots'):
                self.load('owner/project', mode, with_slot=False)

    def test_log_config_imports_legacy_launch_receipt(self):
        loaded = self.load('owner/project')
        slot = loaded['builder']['slots'][0]
        scratch = self.root / 'legacy-copy'
        copy = {**loaded, '_state': str(scratch)}
        state.write(copy, 'launches', {slot: {'id': 'old', 'ref': 'TASK-1',
                                             'worktree': {'path': slot}}})
        self.assertEqual(lane_import.import_legacy(loaded, scratch)[slot],
                         {'phase': 'LEGACY_UNRESOLVED', 'seq': 1})
        self.assertEqual(lanelog.read_snapshot(copy, slot).evidence['claims']['launches']['id'], 'old')

    def test_refuses_case_only_change_without_touching_state(self):
        original = self.state / 'Mixed-Owner--Mixed--Repo'
        original.mkdir(parents=True)
        if (self.state / 'mixed-owner--mixed--repo').exists():
            self.skipTest('requires case-sensitive state storage')
        receipt = original / 'watch-receipt.json'
        receipt.write_text('existing watch receipt')

        loaded = self.load('mixed-owner/mixed--repo')
        with self.assertRaisesRegex(ValueError, 'if this is the same repository, restore the original '
                                    'spelling Mixed-Owner/Mixed--Repo; if this is a different '
                                    'repository reusing the name, use an isolated XDG_STATE_HOME'):
            state.directory(loaded)

        self.assertEqual([path for path in self.state.iterdir() if path.is_dir()], [original])
        self.assertEqual(receipt.read_text(), 'existing watch receipt')

    def test_overlapping_first_creations_refuse_case_sibling(self):
        probe = self.root / 'Case-Probe'
        probe.mkdir()
        if (self.root / 'case-probe').exists():
            self.skipTest('requires case-sensitive state storage')

        first = self.load('Mixed-Owner/Mixed-Repo')
        second = self.load('mixed-owner/mixed-repo')
        winner = Path(first['_state'])
        before_mkdir, competitor_arrived = Event(), Event()
        mkdir, flock = Path.mkdir, state.fcntl.flock

        def pause_first_creation(path, *args, **kwargs):
            if path == winner:
                before_mkdir.set()
                if not competitor_arrived.wait(5):
                    raise TimeoutError('second creator did not arrive')
            return mkdir(path, *args, **kwargs)

        def observe_lock(file, operation):
            if before_mkdir.is_set():
                competitor_arrived.set()
            return flock(file, operation)

        def create_second():
            try:
                return state.directory(second)
            finally:
                # Without a lock, let the first creator continue after this one
                # has created its root rather than waiting for the lock probe.
                competitor_arrived.set()

        with (patch.object(Path, 'mkdir', pause_first_creation),
              patch.object(state.fcntl, 'flock', observe_lock),
              ThreadPoolExecutor(max_workers=2) as executor):
            first_result = executor.submit(state.directory, first)
            self.assertTrue(before_mkdir.wait(5), 'first creator did not reach mkdir')
            second_result = executor.submit(create_second)
            self.assertEqual(first_result.result(timeout=5), winner)
            with self.assertRaisesRegex(ValueError, 'restore the original spelling Mixed-Owner/Mixed-Repo'):
                second_result.result(timeout=5)

        self.assertEqual([path for path in self.state.iterdir() if path.is_dir()], [winner])

    def test_matching_mixed_case_preserves_the_state_root(self):
        original = self.state / 'Mixed-Owner--Mixed-Repo'
        original.mkdir(parents=True)
        loaded = self.load('Mixed-Owner/Mixed-Repo')
        self.assertEqual(loaded['_state'], str(original))
        self.assertEqual(loaded['repo'], 'Mixed-Owner/Mixed-Repo')
        self.assertEqual(state.directory(loaded), original)
        self.assertEqual(list(self.state.iterdir()), [original])

    def test_case_insensitive_alias_retains_configured_spelling(self):
        original = self.state / 'Mixed-Owner--Mixed-Repo'
        original.mkdir(parents=True)
        alias = self.state / 'mixed-owner--mixed-repo'
        if not alias.exists():
            self.skipTest('requires case-insensitive state storage')

        loaded = self.load('mixed-owner/mixed-repo')
        self.assertEqual(loaded['_state'], str(alias))
        self.assertEqual(loaded['repo'], 'mixed-owner/mixed-repo')
        self.assertTrue(state.directory(loaded).samefile(original))

    def test_ignores_migration_symlink(self):
        migrated = self.state / 'Owner--New-Repo'
        migrated.mkdir(parents=True)
        symlink = self.state / 'Owner--Old-Repo'
        symlink.symlink_to(migrated, target_is_directory=True)
        expected = self.state / 'owner--old-repo'
        if expected.is_symlink():
            self.skipTest('requires case-sensitive state storage')
        self.assertEqual(state.directory(self.load('owner/old-repo')), expected)
        self.assertEqual(symlink.readlink(), migrated)

    def test_unlistable_parent_preserves_configured_state_path(self):
        self.state.mkdir(parents=True)
        self.addCleanup(self.state.chmod, 0o700)
        self.state.chmod(0o300)
        if os.access(self.state, os.R_OK):
            self.skipTest('requires a user without permission to list the state parent')

        expected = self.state / 'New-Owner--New-Repo'
        self.assertEqual(state.directory(self.load('New-Owner/New-Repo')), expected)

    def test_read_only_config_load_with_readable_but_unsearchable_parent(self):
        (self.state / 'Mixed-Owner--Repo').mkdir(parents=True)
        if (self.state / 'mixed-owner--repo').exists():
            self.skipTest('requires case-sensitive state storage')
        self.addCleanup(self.state.chmod, 0o700)
        self.state.chmod(0o400)
        if os.access(self.state, os.X_OK):
            self.skipTest('requires a user without permission to search the state parent')

        loaded = self.load('mixed-owner/repo')
        self.assertEqual(loaded['_state'], str(self.state / 'mixed-owner--repo'))

    def test_non_directory_state_parent_does_not_block_config_load(self):
        self.state.parent.mkdir()
        self.state.write_text('misplaced backup')
        self.assertEqual(self.load('Owner/Repo')['_state'], str(self.state / 'Owner--Repo'))
        self.assertEqual(self.state.read_text(), 'misplaced backup')

    def test_new_repo_preserves_spelling_without_creating_state(self):
        expected = self.state / 'New-Owner--New-Repo'
        self.assertEqual(self.load('New-Owner/New-Repo')['_state'], str(expected))
        self.assertFalse(self.state.exists())

        unrelated = self.state / 'New-Owner--Other-Repo'
        unrelated.mkdir(parents=True)
        self.assertEqual(state.directory(self.load('New-Owner/New-Repo')), expected)
        self.assertCountEqual([path for path in self.state.iterdir() if path.is_dir()], [unrelated, expected])
