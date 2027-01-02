from dataclasses import replace
import unittest

from fleet.lanelog import LaneLogError
from test_lanelog import IDENTITY, PREFIXES, SLOT_A, fold, log_bytes, record


SETTINGS = ['omp', '--model', 'sol', '--thinking', 'medium', '--config', '/overlay.yml']
RESUMED = [*SETTINGS, '--resume', '/journals/start_uuid-A.jsonl', '@continue']


def reattached(seq, previous=('pane', 'incarnation'), new=('resumed', 'new-inc'), **override):
    terminal, incarnation = new
    return record(seq, 'reattached', {'launch_id': 'A', 'terminal': terminal, 'incarnation': incarnation,
                    'evidence': {'disposition': 'RESUMED', 'slot': SLOT_A, 'launch_id': 'A',
                                 'session_id': 'uuid-A', 'terminal': terminal, 'incarnation': incarnation,
                                 'previous': dict(zip(('terminal', 'incarnation'), previous)),
                                 'argv': RESUMED, 'file_identity': [5, 6, 7, 8],
                                 'proof': {'source': 'live session'}, **override}})


class ReattachmentEventTests(unittest.TestCase):
    def setUp(self):
        request = IDENTITY['request'] | {'argv': [*SETTINGS, '--session-id', 'uuid-A', '@launch'],
                                         'branch': 'task-1', 'authority': {
                                             'executable': '/bin/omp', 'file_identity': [1, 2, 3, 4],
                                             'recorded_by': 'launcher'}}
        tail = PREFIXES['STARTED'][1:]
        self.started = (record(1, 'reserve', IDENTITY | {'request': request})
                        + b''.join(record(seq, kind) for seq, kind in enumerate(tail, 2)))

    def test_reattached_replaces_only_the_pane_argv_and_executable_authority(self):
        old = fold(self.started)
        new = fold(self.started + reattached(5))
        self.assertEqual(new.terminal, 'resumed')
        self.assertEqual(new.incarnation, 'new-inc')
        self.assertEqual(new.request['argv'], RESUMED)
        self.assertEqual(new.request['authority'], {'executable': '/bin/omp', 'file_identity': [5, 6, 7, 8],
                                                    'recorded_by': 'launcher'})
        self.assertEqual(new.last_event, 'reattached')
        self.assertEqual(replace(new, seq=4, terminal=old.terminal, incarnation=old.incarnation,
                                 last_event='started', evidence=old.evidence,
                                 request=new.request | {key: old.request[key] for key in ('argv', 'authority')}), old)
        self.assertEqual(new.phase, 'STARTED')

    def test_reattach_refuses_all_other_phases(self):
        for phase, kinds in PREFIXES.items():
            if phase == 'STARTED':
                continue
            with self.subTest(phase=phase), self.assertRaisesRegex(LaneLogError, 'is not allowed from'):
                fold(log_bytes(kinds) + reattached(len(kinds) + 1))

    def test_reattach_refuses_bad_previous_journal_settings_or_executable_proof(self):
        for override, reason in (
            ({'previous': {'terminal': 'pane', 'incarnation': 'stale'}}, 'previous and resumed panes'),
            ({'argv': [*SETTINGS, '--resume', '/journals/start_other.jsonl']}, 'exact session journal'),
            ({'argv': [*SETTINGS, '--resume', '/other/start_uuid-A.jsonl']}, 'exact session journal'),
            ({'argv': [*SETTINGS, '--resume', '/journals/sub/start_uuid-A.jsonl']}, 'exact session journal'),
            ({'argv': [*RESUMED, '@extra']}, 'unchanged launch settings'),
            ({'argv': [*RESUMED[:-1], '--extra']}, 'unchanged launch settings'),
            ({'file_identity': [5, 6, 7, True]}, 'four-integer'),
            ({'proof': {}}, 'nonempty proof'),
        ):
            with self.subTest(override=override), self.assertRaisesRegex(LaneLogError, reason):
                fold(self.started + reattached(5, **override))
        for index, value in ((2, 'other-model'), (4, 'high'), (6, '/other.yml')):
            changed = list(RESUMED)
            changed[index] = value
            with self.subTest(argument=value), self.assertRaisesRegex(LaneLogError, 'unchanged launch settings'):
                fold(self.started + reattached(5, argv=changed))

    def test_second_reattach_checks_the_same_prefix_and_latest_pane(self):
        first = self.started + reattached(5)
        pair = ('resumed', 'new-inc')
        with self.assertRaisesRegex(LaneLogError, 'unchanged launch settings'):
            fold(first + reattached(6, pair, ('third', 'third-inc'), argv=[RESUMED[0], *RESUMED[3:]]))
        second = fold(first + reattached(6, pair, ('third', 'third-inc'), argv=RESUMED[:-1]))
        self.assertEqual((second.terminal, second.incarnation, second.seq), ('third', 'third-inc', 6))
        self.assertEqual(second.request['argv'], [*SETTINGS, '--resume', '/journals/start_uuid-A.jsonl'])
        self.assertEqual(second.evidence['previous'], {'terminal': 'resumed', 'incarnation': 'new-inc'})
