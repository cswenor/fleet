from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

import yaml

from fleet import config


class PublicationConfigTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'fleet.yml'
        self.raw = {
            'version': 1, 'repo': 'owner/project', 'root': directory.name, 'lane_log': 'log',
            'orca': '/orca', 'orca_repo_id': 'repo', 'pad_workspace': 'workspace',
            'builder': {'model': 'provider/model', 'resolved_model': 'provider/model',
                        'rules_file': 'RULES.md', 'slots': [str(self.path.parent.resolve())]},
            'coordinator': {'run': 'run', 'terminal': 'main'},
        }

    def load(self, publication=None, *, omitted=False):
        raw = deepcopy(self.raw)
        if not omitted:
            raw['publication'] = publication
        self.path.write_text(yaml.safe_dump(raw))
        return config.load(self.path)['publication']

    def test_omitted_and_empty_policy_default_to_manual(self):
        expected = {'mode': 'manual', 'release': 'main', 'review_app': '',
                    'hold_label': 'hold', 'merge_method': 'squash', 'strict_required_checks': True}
        self.assertEqual(self.load(omitted=True), expected)
        self.assertEqual(self.load({}), expected)
        self.assertEqual(self.load({'mode': 'manual'}), expected)

    def test_app_gh_requires_absolute_executable_path(self):
        for executable in ('gh', './bin/gh', '', None, 1, '/bin/gh\0'):
            with self.subTest(executable=executable), self.assertRaisesRegex(ValueError, 'github.gh'):
                self.path.write_text(yaml.safe_dump(dict(self.raw, github={'gh': executable})))
                config.load(self.path)
        self.path.write_text(yaml.safe_dump(dict(self.raw, github={'gh': '/opt/stock gh'})))
        self.assertEqual(config.load(self.path)['github']['gh'], '/opt/stock gh')

    def test_review_verdict_configuration(self):
        for review, expected in ((None, None), ({}, None),
                                 ({'accepted_verdicts': ['PASS']}, ['PASS']),
                                 ({'accepted_verdicts': ['PASS', 'BASELINE-ONLY']},
                                  ['PASS', 'BASELINE-ONLY']),
                                 ({'accepted_verdicts': ['BASELINE-ONLY']}, ['BASELINE-ONLY'])):
            with self.subTest(review=review):
                raw = self.raw if review is None else dict(self.raw, review=review)
                self.path.write_text(yaml.safe_dump(raw))
                self.assertEqual(config.load(self.path)['review'].get('accepted_verdicts'), expected)

    def test_review_verdict_configuration_rejects_malformed_input(self):
        for review in (None, [], {'accepted_verdict': ['PASS']},
                       *({'accepted_verdicts': value} for value in (
                           None, 'PASS', [], ['WITHHOLD'], ['PASS', 'TYPO'],
                           ['PASS', 'PASS'], [True], [{}]))):
            with self.subTest(review=review), self.assertRaisesRegex(ValueError, 'review'):
                self.path.write_text(yaml.safe_dump(dict(self.raw, review=review)))
                config.load(self.path)

    def test_auto_merge_requires_app_and_preserves_project_settings(self):
        for method in ('merge', 'squash', 'rebase'):
            publication = {'mode': 'auto_merge', 'release': 'main',
                           'review_app': 'review-bot-2',
                           'hold_label': 'human hold', 'merge_method': method,
                           'strict_required_checks': False}
            with self.subTest(method=method):
                self.assertEqual(self.load(publication), publication)
        self.assertEqual(self.load({'mode': 'auto_merge', 'review_app': 'a'}),
                         {'mode': 'auto_merge', 'release': 'main', 'review_app': 'a',
                          'hold_label': 'hold', 'merge_method': 'squash', 'strict_required_checks': True})

    def test_release_values_are_preserved_in_both_modes(self):
        for mode in ('manual', 'auto_merge'):
            for release in ('main', 'none'):
                with self.subTest(mode=mode, release=release):
                    policy = self.load({'mode': mode, 'release': release,
                                        'review_app': 'review-app'})
                    self.assertEqual(policy['mode'], mode)
                    self.assertEqual(policy['release'], release)

    def test_invalid_release_values_are_rejected_in_both_modes(self):
        for mode in ('manual', 'auto_merge'):
            for release in (None, False, True, 0, 1, [], {}, '', 'manual', 'MAIN', 'None'):
                with self.subTest(mode=mode, release=release), self.assertRaisesRegex(ValueError, 'publication.release'):
                    self.load({'mode': mode, 'release': release, 'review_app': 'review-app'})

    def test_malformed_publication_mapping_is_rejected(self):
        for publication in (None, False, [], 'auto_merge', {'unknown': True}):
            with self.subTest(publication=publication), self.assertRaisesRegex(ValueError, 'publication'):
                self.load(publication)

    def test_invalid_publication_field_values_are_rejected(self):
        for field, values in (
                ('mode', [None, False, [], {}, '', 'auto', 'AUTO_MERGE']),
                ('hold_label', [None, False, [], {}, '', '  ', '\n']),
                ('merge_method', [None, False, [], {}, '', 'auto', '--admin', 'Squash']),
                ('strict_required_checks', [None, [], {}, 0, 1, 'false', 'true'])):
            for value in values:
                with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, 'publication.' + field):
                    self.load({field: value})

    def test_review_app_must_be_a_slug_and_is_required_in_auto_mode(self):
        for mode in ('manual', 'auto_merge'):
            for app in (None, False, 1, [], {}, ' ', 'Review-App', 'owner/app',
                        'app[bot]', '-app', 'app-', 'app_name', 'app\n'):
                with self.subTest(mode=mode, app=app), self.assertRaisesRegex(ValueError, 'publication.review_app'):
                    self.load({'mode': mode, 'review_app': app})
        for publication in ({'mode': 'auto_merge'}, {'mode': 'auto_merge', 'review_app': ''}):
            with self.subTest(publication=publication), self.assertRaisesRegex(ValueError, 'publication.review_app'):
                self.load(publication)
        self.assertEqual(self.load({'review_app': 'review-app'})['review_app'], 'review-app')


if __name__ == '__main__':
    unittest.main()
