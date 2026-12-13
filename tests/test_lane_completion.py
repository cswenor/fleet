from dataclasses import replace
from datetime import datetime, timezone
import unittest
from unittest.mock import patch

from fleet import lane_completion, lanelog
from fleet.commands import CommandError


class LaneCompletionTests(unittest.TestCase):
    def setUp(self):
        self.config = {'pad_workspace': 'test', 'root': '.'}
        self.lane = lanelog.Snapshot(seq=5, slot='slot', phase='STARTED', launch_id='launch',
                                    session_id='session', terminal='terminal', incarnation='incarnation',
                                    ref='TASK-12', request={'pad_workspace': 'test',
                                                            'pad_workspace_id': 'workspace-a', 'pad_item_id': 'item-a'},
                                    origin='import_free', accepted_at=1_800_000_000)
        self.settlement = lane_completion.Settlement(
            self.lane.launch_id, self.lane.slot, self.lane.seq, self.lane.session_id,
            self.lane.terminal, self.lane.incarnation, 'Finished\r\nNo-PR: inspected the lane\r\n',
            self.lane.accepted_at + 60, self.lane.accepted_at + 65)
        self.clock = self.enterContext(patch.object(lane_completion, 'run', return_value='yes\n'))
        self.pad_item = {'workspace_id': 'workspace-a', 'id': 'item-a', 'fields': {'status': 'done'}}
        self.comments = []
        self.pad_reads = self.enterContext(patch.object(lane_completion, 'json_run', side_effect=self.pad_read))

    def pad_read(self, argv, cwd):
        ref = 'TASK-12' if argv[4] == 'show' else 'TASK-13'
        self.assertEqual(argv[5], ref)
        self.assertEqual(argv[2], self.config['pad_workspace'])
        return self.pad_item if argv[4] == 'show' else self.comments

    def select(self, *, settlement=None, next_ref=None):
        return lane_completion.select(self.config, self.lane, settlement=settlement or self.settlement,
                                      next_ref=next_ref)

    def handoff(self, body, offset=60):
        at = self.settlement.handoff_boundary + offset
        return {'id': 'comment', 'body': body, 'workspace_id': 'workspace-a',
                'created_at': datetime.fromtimestamp(at, timezone.utc).isoformat()}

    def test_receipt_identity_must_match_exact_fold_before_reading_pad(self):
        for field in ('launch_id', 'slot', 'session_id', 'terminal', 'incarnation', 'seq'):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'exact launch settlement'):
                self.select(settlement=replace(self.settlement, **{field: 4 if field == 'seq' else 'wrong'}))
        self.pad_reads.assert_not_called()

    def test_requires_standalone_marker_and_post_launch_settlement(self):
        for changed in ({'settled_at': self.lane.accepted_at + 59},
                        {'handoff_boundary': self.settlement.settled_at - 1},
                        {'handoff_boundary': None}, {'result': 'prefix No-PR: ignored'},
                        {'result': 'No-PR:\nUnresolved: awaiting confirmation'},
                        {'result': 'No-PR:\r\nUnresolved: awaiting confirmation'}):
            with self.subTest(changed=changed), self.assertRaisesRegex(ValueError, 'ordered settlement boundaries'):
                self.select(settlement=replace(self.settlement, **changed))
        self.pad_reads.assert_not_called()

    def test_read_only_investigation_without_next_requires_pad_done_not_comments(self):
        self.pad_item['fields']['status'] = 'in-progress'
        with self.assertRaisesRegex(ValueError, 'finished Pad task to be done'):
            self.select()
        self.pad_item['fields']['status'] = 'done'
        self.assertEqual(self.select()['evidence'], 'inspected the lane')

    def test_ready_requires_a_timely_first_line_declaration_not_a_status_note(self):
        action = 'TASK-12 handoff: Next-Action: verify the disposable boundary'
        for comment in (self.handoff(action, 59), self.handoff('intro\n' + action),
                        self.handoff('TASK-123 handoff: Next-Action: verify the disposable boundary'),
                        self.handoff('TASK-12 handoff: no next piece selected yet')):
            with self.subTest(comment=comment), self.assertRaisesRegex(ValueError, 'no structured handoff'):
                self.comments = [comment]
                self.select(next_ref='TASK-13')
        self.comments = [self.handoff(action)]
        proof = self.select(next_ref='TASK-13')
        self.assertEqual(proof['handoff'], 'comment')
        self.assertEqual(proof['kind'], 'investigation')

    def test_ready_returns_comment_evidence_without_judging_the_declared_action(self):
        for action in ('', 'TBD\u2028Context: awaiting Main', '<next piece>'):
            with self.subTest(action=action):
                self.comments = [self.handoff('TASK-12 handoff: Next-Action: ' + action)]
                self.assertEqual(self.select(next_ref='TASK-13')['handoff'], 'comment')

    def test_unknown_clock_or_unaccepted_fold_refuses_before_reading_pad(self):
        self.clock.return_value = 'no'
        with self.assertRaisesRegex(ValueError, 'NTP-synchronized'):
            self.select()
        self.lane = replace(self.lane, phase='PARKED')
        with self.assertRaisesRegex(ValueError, 'STARTED'):
            self.select()
        self.pad_reads.assert_not_called()

    def test_wrong_or_missing_workspace_refuses_before_reading_pad(self):
        for request in ({'pad_workspace': 'other'}, {}):
            with self.subTest(request=request), self.assertRaisesRegex(ValueError, 'recorded at launch'):
                self.lane = replace(self.lane, request=request)
                self.select(next_ref='TASK-13')
        self.clock.assert_not_called()
        self.pad_reads.assert_not_called()

    def test_rejects_live_pad_id_mismatch_despite_same_workspace_slug_and_task_ref(self):
        self.comments = [self.handoff('TASK-12 handoff: Next-Action: confirm identifiers')]
        for key in ('workspace_id', 'id'):
            original = self.pad_item[key]
            self.pad_item[key] = 'unrelated'
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, 'recorded launch identity'):
                self.select(next_ref='TASK-13')
            self.pad_item[key] = original
        self.comments = [dict(self.handoff('TASK-12 handoff: Next-Action: confirm identifiers'),
                              workspace_id='workspace-b')]
        with self.assertRaisesRegex(ValueError, 'no structured handoff'):
            self.select(next_ref='TASK-13')

    def test_old_reservation_without_ids_cannot_supply_proof(self):
        self.lane = replace(self.lane, request={'pad_workspace': 'test'})
        with self.assertRaisesRegex(ValueError, 'workspace and item IDs recorded at launch'):
            self.select()
        self.pad_reads.assert_not_called()

    def test_reopened_after_observing_handoff_cannot_supply_proof(self):
        self.comments = [self.handoff('TASK-12 handoff: Next-Action: verify the disposable boundary')]

        def pad_read(argv, cwd):
            result = self.pad_read(argv, cwd)
            if argv[4] == 'comments':
                self.pad_item['fields']['status'] = 'in-progress'
            return result

        self.pad_reads.side_effect = pad_read
        with self.assertRaisesRegex(ValueError, 'finished Pad task to be done'):
            self.select(next_ref='TASK-13')

    def test_unavailable_item_or_comment_source_cannot_establish_proof(self):
        for unavailable in ('comments', 'show'):
            def pad_read(argv, cwd):
                if argv[4] == unavailable:
                    raise CommandError(f'{unavailable} unavailable')
                return self.pad_read(argv, cwd)

            self.comments = [self.handoff('TASK-12 handoff: Next-Action: verify the disposable boundary')]
            self.pad_reads.side_effect = pad_read
            with self.subTest(unavailable=unavailable), self.assertRaisesRegex(CommandError, f'{unavailable} unavailable'):
                self.select(next_ref='TASK-13')
