import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import yaml

from fleet import config, state


class ConfigStateTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.state = self.root / 'state' / 'fleet'
        self.path = self.root / 'fleet.yml'
        self.enterContext(patch.dict(os.environ, {'XDG_STATE_HOME': str(self.state.parent)}))

    def load(self, repo):
        self.path.write_text(yaml.safe_dump({
            'version': 1, 'repo': repo, 'root': str(self.root),
            'orca_repo_id': 'repo', 'pad_workspace': 'workspace',
            'builder': {'model': 'provider/model', 'resolved_model': 'provider/model',
                        'rules_file': 'RULES.md', 'slots': [str(self.root)]},
            'coordinator': {'run': 'run', 'terminal': 'main'},
        }))
        return config.load(self.path, require_orca=False)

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

        self.assertEqual(list(self.state.iterdir()), [original])
        self.assertEqual(receipt.read_text(), 'existing watch receipt')

    def test_matching_mixed_case_preserves_the_state_root(self):
        original = self.state / 'Mixed-Owner--Mixed-Repo'
        original.mkdir(parents=True)
        loaded = self.load('Mixed-Owner/Mixed-Repo')
        self.assertEqual(loaded['_state'], str(original))
        self.assertEqual(loaded['repo'], 'Mixed-Owner/Mixed-Repo')
        self.assertEqual(state.directory(loaded), original)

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
        self.assertCountEqual(self.state.iterdir(), [unrelated, expected])
