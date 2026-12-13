import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import yaml

from fleet import config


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
        receipt = original / 'watch-receipt.json'
        receipt.write_text('existing watch receipt')

        with self.assertRaisesRegex(ValueError, 'repo spelling changed only in case; '
                                    'restore the original spelling Mixed-Owner/Mixed--Repo'):
            self.load('mixed-owner/mixed--repo')

        self.assertEqual(list(self.state.iterdir()), [original])
        self.assertEqual(receipt.read_text(), 'existing watch receipt')

    def test_matching_mixed_case_preserves_the_state_root(self):
        original = self.state / 'Mixed-Owner--Mixed-Repo'
        original.mkdir(parents=True)
        loaded = self.load('Mixed-Owner/Mixed-Repo')
        self.assertEqual(loaded['_state'], str(original))
        self.assertEqual(loaded['repo'], 'Mixed-Owner/Mixed-Repo')

    def test_new_repo_preserves_spelling_without_creating_state(self):
        expected = self.state / 'New-Owner--New-Repo'
        self.assertEqual(self.load('New-Owner/New-Repo')['_state'], str(expected))
        self.assertFalse(self.state.exists())

        unrelated = self.state / 'New-Owner--Other-Repo'
        unrelated.mkdir(parents=True)
        self.assertEqual(self.load('New-Owner/New-Repo')['_state'], str(expected))
        self.assertEqual(list(self.state.iterdir()), [unrelated])
