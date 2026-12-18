import copy
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from fleet import github
from fleet.commands import CommandError


class QueueProgressTests(unittest.TestCase):
    def setUp(self):
        self.entry = {'state': 'QUEUED', 'headCommit': {'oid': 'group'},
                      'pullRequest': {'number': 1}, 'runs': []}
        self.c = {'repo': 'owner/project'}

    def test_real_queue_preserves_order_and_known_waiting_entries(self):
        fixture = json.loads((Path(__file__).parent / 'fixtures' / 'queue_waiting_2503.json').read_text())
        nodes = fixture['queue']['data']['repository']['mergeQueue']['entries']['nodes']
        runs = {entry['headCommit']['oid']: [
            {**run, 'head_sha': entry['headCommit']['oid']}
            for run in fixture['runs'][str(entry['pullRequest']['number'])]]
            for entry in nodes if entry['headCommit']}
        nodes.reverse()  # Position, not response order, defines "ahead".

        def api(c, *args):
            endpoint = args[-1]
            if 'query=' in ' '.join(args):
                return fixture['queue']
            if endpoint == 'repos/owner/project':
                return {'default_branch': 'main'}
            if 'head_sha=' in endpoint:
                head = endpoint.split('head_sha=')[1].split('&')[0]
                return [{'workflow_runs': runs[head]}]
            if '/jobs?' in endpoint:
                return [{'jobs': []}]
            if '/actions/runs?' in endpoint:
                return [{'workflow_runs': []}]
            return []

        with patch.object(github, 'gh', side_effect=api), \
                patch.object(github.groups, 'resolve', return_value=[]):
            observed = github.collect(self.c)
        entries = observed['merge_queue']
        self.assertFalse(observed['merge_queue_unknown'])
        self.assertEqual([e['pullRequest']['number'] for e in entries], [2497, 2514, 2515, 2503, 2513])
        self.assertIn('in_progress', [r['status'] for r in entries[0]['runs']])
        self.assertEqual(entries[3]['state'], 'UNMERGEABLE')
        self.assertIsNone(entries[3]['headCommit'])
        self.assertNotIn('progress_unknown', entries[3])

    def test_null_synthetic_head_is_known_waiting_not_unknown(self):
        self.entry['headCommit'] = None
        self.entry.pop('runs')
        with patch.object(github, 'gh') as api:
            github._queue_progress(self.c, [self.entry], [])
        api.assert_not_called()
        self.assertNotIn('progress_unknown', self.entry)

    def test_enrichment_matches_exact_head_and_reuses_shared_group(self):
        entries = [copy.deepcopy(self.entry), {**copy.deepcopy(self.entry), 'pullRequest': {'number': 2}}]
        calls = []

        def api(c, *args):
            calls.append(args[-1])
            if '/jobs?' in args[-1]:
                return [{'jobs': [{'id': 20, 'status': 'in_progress', 'conclusion': None,
                                   'steps': [{'number': 1, 'status': 'completed'}]}]}]
            return [{'workflow_runs': [
                {'id': 10, 'head_sha': 'group', 'status': 'in_progress', 'conclusion': None},
                {'id': 11, 'head_sha': 'obsolete-group', 'status': 'completed', 'conclusion': 'failure'}]}]

        with patch.object(github, 'gh', side_effect=api):
            github._queue_progress(self.c, entries, [])
        self.assertEqual(len(calls), 2)
        self.assertEqual([run['id'] for run in entries[0]['runs']], [10])
        self.assertEqual(entries[0]['runs'], entries[1]['runs'])
        self.assertEqual(entries[0]['runs'][0]['jobs'][0]['steps'][0]['status'], 'completed')
        with patch.object(github, 'gh') as api:
            github._queue_progress(self.c, [], [])
        api.assert_not_called()

    def test_jobs_or_run_failure_is_unknown_not_empty(self):
        for jobs_fail in (False, True):
            with self.subTest(jobs_fail=jobs_fail):
                entry = copy.deepcopy(self.entry)
                entry.pop('runs')

                def api(c, *args):
                    if jobs_fail and '/jobs?' not in args[-1]:
                        return [{'workflow_runs': [{'id': 10, 'head_sha': 'group',
                                                   'status': 'in_progress', 'conclusion': None}]}]
                    raise CommandError('unavailable')

                unavailable = []
                with patch.object(github, 'gh', side_effect=api):
                    github._queue_progress(self.c, [entry], unavailable)
                self.assertTrue(entry['progress_unknown'])
                self.assertNotIn('runs', entry)
                self.assertTrue(unavailable)
