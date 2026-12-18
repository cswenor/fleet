from pathlib import Path
import tempfile
import unittest

import yaml

from fleet import config


class RetiredTurnCeilingConfigTests(unittest.TestCase):
    def test_turn_ceiling_default_override_and_disabled_values(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'fleet.yml'
            c = {'version': 1, 'repo': 'owner/project', 'root': directory, 'lane_log': 'log',
                 'orca_repo_id': 'repo', 'pad_workspace': 'workspace', 'orca': '/orca',
                 'builder': {'model': 'model', 'resolved_model': 'provider/model',
                             'rules_file': 'rules', 'slots': [str(Path(directory).resolve())]},
                 'coordinator': {'run': 'r', 'terminal': 'main'}}
            path.write_text(yaml.safe_dump(c))
            self.assertEqual(config.load(path)['builder']['max_turns'], 300)
            for value in (250, 1, 0, None, -1, True, False, 1.5, '2', []):
                with self.subTest(value=value):
                    c['builder']['max_turns'] = value
                    path.write_text(yaml.safe_dump(c))
                    if value is None or (type(value) is int and value >= 0):
                        self.assertEqual(config.load(path)['builder']['max_turns'], value)
                    else:
                        with self.assertRaisesRegex(ValueError, 'builder.max_turns'):
                            config.load(path)
