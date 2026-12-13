from dataclasses import replace
from datetime import datetime, timezone
import unittest
from unittest.mock import patch

from fleet import lane_completion, lanelog
from fleet.commands import CommandError


class LaneCompletionTests(unittest.TestCase):
    def setUp(self):
        self.config = {'repo': 'owner/project', 'pad_workspace': 'test', 'root': '.'}
        self.lane = lanelog.Snapshot(seq=5, slot='slot', phase='STARTED', launch_id='launch',
                                    session_id='session', terminal='terminal', incarnation='incarnation',
                                    ref='TASK-12', request={'branch': 'task-12-piece', 'pad_workspace': 'test',
                                                            'branch_start_oid': '1' * 40},
                                    origin='import_free', accepted_at=1_800_000_000)
        self.settlement = lane_completion.Settlement(
            self.lane.launch_id, self.lane.slot, self.lane.seq, self.lane.session_id,
            self.lane.terminal, self.lane.incarnation, 'Finished\r\nNo-PR: inspected the lane\r\n',
            self.lane.accepted_at + 60, self.lane.accepted_at + 65)
        self.clock = self.enterContext(patch.object(lane_completion, 'run', return_value='yes\n'))
        self.merges = self.enterContext(patch.object(lane_completion, '_merged_prs', return_value=[]))
        self.pad_status = 'done'
        self.comments = []
        self.pad_reads = self.enterContext(patch.object(lane_completion, 'json_run', side_effect=self.pad_read))

    def pad_read(self, argv, cwd):
        return {'fields': {'status': self.pad_status}} if argv[4] == 'show' else self.comments

    def select(self, **kwargs):
        return lane_completion.select(self.config, self.lane, **kwargs)

    @staticmethod
    def timestamp(at):
        return datetime.fromtimestamp(at, timezone.utc).isoformat()

    def merge(self, **kwargs):
        return {'title': 'Ship TASK-12', 'body': '', 'headRefName': 'task-12-piece',
                'headRefOid': '2' * 40,
                'headRepository': {'nameWithOwner': self.config['repo']},
                'mergedAt': self.timestamp(self.lane.accepted_at + 60),
                'url': 'https://example.test/pr', **kwargs}

    def handoff(self, body, offset=60):
        return {'id': 'comment', 'body': body,
                'created_at': self.timestamp(self.settlement.handoff_boundary + offset)}

    def test_requires_ref_exact_source_branch_and_qualifying_merge_time(self):
        for pr in (self.merge(title='Ship TASK-123'), self.merge(headRefName='another-task'),
                   self.merge(headRepository={'nameWithOwner': 'fork/project'}),
                   self.merge(headRepository=None),
                   self.merge(mergedAt=self.timestamp(self.lane.accepted_at + 59))):
            with self.subTest(pr=pr), self.assertRaisesRegex(ValueError, 'no qualifying'):
                self.merges.return_value = [pr]
                self.select()
        self.merges.return_value = [self.merge(title='Ship this', body='Pad-Ref: TASK-12',
                                              headRepository={'nameWithOwner': 'Owner/Project'})]
        self.assertEqual(self.select()['pr'], 'https://example.test/pr')
        self.pad_reads.assert_not_called()

    def test_inherited_unchanged_merge_does_not_count_as_work_from_this_launch(self):
        same_pr = self.merge(headRefOid=self.lane.request['branch_start_oid'])
        self.merges.return_value = [same_pr]
        with self.assertRaisesRegex(ValueError, 'no qualifying'):
            self.select()
        self.merges.return_value = [{**same_pr, 'headRefOid': '3' * 40}]
        self.assertEqual(self.select()['pr'], same_pr['url'])
        request = dict(self.lane.request)
        del request['branch_start_oid']
        self.lane = replace(self.lane, request=request)
        self.merges.reset_mock()
        with self.assertRaisesRegex(ValueError, 'no qualifying'):
            self.select()
        self.merges.assert_not_called()

    def test_pad_done_receipt_requires_exact_fold_scope_and_separate_ordered_boundary(self):
        for field in ('launch_id', 'slot', 'session_id', 'terminal', 'incarnation', 'seq',
                      'handoff_boundary', 'settled_at', 'result'):
            bad = {'seq': 4, 'handoff_boundary': self.settlement.settled_at - 1,
                   'settled_at': self.lane.accepted_at + 59, 'result': 'prefix No-PR: ignored'}
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'no qualifying'):
                self.select(settlement=replace(self.settlement, **{field: bad.get(field, 'wrong')}))
        with self.assertRaisesRegex(ValueError, 'no qualifying'):
            self.select(settlement=replace(self.settlement, handoff_boundary=None))
        self.pad_reads.assert_not_called()
        self.merges.reset_mock()
        self.assertEqual(self.select(settlement=self.settlement)['evidence'], 'inspected the lane')
        self.merges.assert_not_called()

    def test_invalid_pad_state_does_not_veto_independent_merge(self):
        self.pad_status = 'in-progress'
        with self.assertRaisesRegex(ValueError, 'no qualifying'):
            self.select(settlement=self.settlement)
        self.merges.return_value = [self.merge()]
        self.assertEqual(self.select(settlement=self.settlement)['pr'], 'https://example.test/pr')
        self.comments = [self.handoff('TASK-12 handoff: Next-Action: verify the disposable boundary')]
        self.assertEqual(self.select(settlement=self.settlement, next_ref='TASK-13')['handoff'], 'comment')

    def test_ready_requires_a_timely_first_line_declaration_not_a_status_note(self):
        action = 'TASK-12 handoff: Next-Action: verify the disposable boundary'
        for comment in (self.handoff(action, 59), self.handoff('intro\n' + action),
                        self.handoff('TASK-123 handoff: Next-Action: verify the disposable boundary'),
                        self.handoff('TASK-12 handoff: no next piece selected yet')):
            with self.subTest(comment=comment), self.assertRaisesRegex(ValueError, 'no structured handoff'):
                self.comments = [comment]
                self.select(settlement=self.settlement, next_ref='TASK-13')
        self.comments = [self.handoff(action)]
        proof = self.select(settlement=self.settlement, next_ref='TASK-13')
        self.assertEqual(proof['handoff'], 'comment')
        self.assertEqual(proof['kind'], 'investigation')

    def test_ready_returns_comment_evidence_without_judging_the_declared_action(self):
        for action in ('', 'TBD\u2028Context: awaiting Main', '<next piece>'):
            with self.subTest(action=action):
                self.comments = [self.handoff('TASK-12 handoff: Next-Action: ' + action)]
                proof = self.select(settlement=self.settlement, next_ref='TASK-13')
                self.assertEqual(proof['handoff'], 'comment')

    def test_ready_can_use_merge_when_handoff_precedes_investigation_boundary(self):
        self.comments = [self.handoff('TASK-12 handoff: Next-Action: verify the disposable boundary', 55)]
        self.merges.return_value = [self.merge()]
        self.assertEqual(self.select(settlement=self.settlement, next_ref='TASK-13')['pr'],
                         'https://example.test/pr')

    def test_unknown_clock_or_unaccepted_fold_refuses_before_reading_sources(self):
        self.clock.return_value = 'no'
        with self.assertRaisesRegex(ValueError, 'NTP-synchronized'):
            self.select(settlement=self.settlement)
        self.lane = replace(self.lane, phase='PARKED')
        with self.assertRaisesRegex(ValueError, 'STARTED'):
            self.select(settlement=self.settlement)
        self.pad_reads.assert_not_called()
        self.merges.assert_not_called()

    def test_wrong_or_missing_workspace_refuses_before_reading_sources(self):
        for request in ({'branch': 'task-12-piece', 'pad_workspace': 'other'},
                        {'branch': 'task-12-piece'}):
            with self.subTest(request=request), self.assertRaisesRegex(ValueError, 'recorded at launch'):
                self.lane = replace(self.lane, request=request)
                self.select(settlement=self.settlement, next_ref='TASK-13')
        self.clock.assert_not_called()
        self.pad_reads.assert_not_called()
        self.merges.assert_not_called()

    def test_failed_investigation_lookup_still_allows_independent_merge(self):
        def pad_read(argv, cwd):
            if argv[4] == 'show':
                raise CommandError('Pad item lookup unavailable')
            return self.comments

        self.pad_reads.side_effect = pad_read
        with self.assertRaisesRegex(CommandError, 'Pad item lookup unavailable'):
            self.select(settlement=self.settlement)
        self.merges.return_value = [self.merge()]
        self.assertEqual(self.select(settlement=self.settlement)['pr'], 'https://example.test/pr')
        with self.assertRaisesRegex(CommandError, 'Pad item lookup unavailable'):
            self.select(settlement=self.settlement, next_ref='TASK-13')
        self.comments = [self.handoff('TASK-12 handoff: Next-Action: verify the disposable boundary')]
        self.assertEqual(self.select(settlement=self.settlement, next_ref='TASK-13')['handoff'], 'comment')

    def test_preserves_item_failure_if_the_independent_source_also_fails(self):
        item_error = CommandError('Pad item lookup unavailable')
        merge_error = ValueError('incomplete PR search')
        self.pad_reads.side_effect = item_error
        self.merges.side_effect = merge_error
        with self.assertRaises(CommandError) as raised:
            self.select(settlement=self.settlement)
        self.assertIs(raised.exception, item_error)
        self.assertIs(raised.exception.__cause__, merge_error)

        handoff_error = CommandError('Pad comments unavailable')
        self.pad_reads.side_effect = [item_error, handoff_error]
        self.merges.side_effect = None
        self.merges.return_value = [self.merge()]
        with self.assertRaises(CommandError) as raised:
            self.select(settlement=self.settlement, next_ref='TASK-13')
        self.assertIs(raised.exception, item_error)
        self.assertIs(raised.exception.__cause__, handoff_error)

    def test_unavailable_merge_source_cannot_establish_proof(self):
        self.merges.side_effect = ValueError('incomplete PR search')
        with self.assertRaisesRegex(ValueError, 'incomplete PR search'):
            self.select()
