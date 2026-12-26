from dataclasses import replace
from datetime import datetime, timezone
import unittest
from unittest.mock import patch

from fleet import lane_completion, lanelog
from fleet.commands import CommandError


class LaneMergeProofTests(unittest.TestCase):
    def setUp(self):
        self.config = {'repo': 'Owner/Project', 'root': '.'}
        self.lane = lanelog.Snapshot(
            5, phase='STARTED', ref='TASK-12', origin='import_free', accepted_at=1_800_000_000,
            request={'repo': 'owner/PROJECT', 'repo_id': 100, 'branch': 'task-12-Exact'})
        self.sha = '1' * 40
        self.pull = {
            'number': 42, 'merged_at': self.date(120), 'merge_commit_sha': '2' * 40,
            'head': {'sha': self.sha, 'ref': 'task-12-Exact',
                     'repo': {'id': 100, 'full_name': 'OWNER/project'}},
            'base': {'repo': {'id': 100}},
        }
        self.commit = {
            'sha': self.sha, 'committer': {'date': self.date(60)}, 'author': {'date': self.date(-3600)},
        }
        self.clock = self.enterContext(patch.object(lane_completion, 'run', return_value='yes'))
        self.github = self.enterContext(patch.object(lane_completion, 'gh', side_effect=self.api))

    def date(self, offset):
        return datetime.fromtimestamp(self.lane.accepted_at + offset, timezone.utc).isoformat()

    def api(self, config, command, endpoint):
        return {
            'https://api.github.com/repos/Owner/Project/pulls/42': self.pull,
            f'https://api.github.com/repos/Owner/Project/git/commits/{self.sha}': self.commit,
        }[endpoint]

    def select(self):
        return lane_completion.select_merge(self.config, self.lane, pr=42)

    def test_inherited_head_merged_during_restart_is_not_attributed(self):
        self.commit['committer']['date'] = self.date(-1)
        self.commit['author']['date'] = self.date(61)
        with self.assertRaisesRegex(ValueError, 'Main can use retire --attest-pr'):
            self.select()

    def test_resume_only_exempts_the_recorded_head_commit_time(self):
        resumed = {'launch_id': 'parked-launch', 'head': 'a' * 40}
        self.lane = replace(self.lane, request={**self.lane.request, 'resumed_park': resumed})
        self.commit['committer']['date'] = self.date(-3600)
        with self.assertRaisesRegex(ValueError, 'final head committed less than'):
            self.select()

        self.commit['committer']['date'] = self.date(60)
        self.assertEqual(self.select()['head_sha'], self.sha)

        resumed['head'] = self.sha
        self.commit['committer']['date'] = self.date(-3600)
        self.pull['merged_at'] = self.date(59.999)
        with self.assertRaisesRegex(ValueError, 'PR merged less than'):
            self.select()

    def test_new_and_rebased_final_heads_qualify_at_inclusive_boundary(self):
        self.pull['merged_at'] = self.date(60)
        for authored in (-3600, 60):
            with self.subTest(authored=authored):
                self.commit['author']['date'] = self.date(authored)
                proof = self.select()
                self.assertEqual(proof['head_sha'], self.sha)
                self.assertEqual(proof['pr'], 42)
                self.assertEqual(proof['merged_at'], self.lane.accepted_at + 60)
                self.assertEqual(proof['committed_at'], self.lane.accepted_at + 60)

    def test_submargin_merge_refuses_without_fetching_commit(self):
        self.pull['merged_at'] = self.date(59.999)
        with self.assertRaisesRegex(ValueError, 'PR merged less than'):
            self.select()
        self.github.assert_called_once()

    def test_submargin_final_head_refuses_despite_later_merge(self):
        self.commit['committer']['date'] = self.date(59.999)
        with self.assertRaisesRegex(ValueError, 'final head committed less than'):
            self.select()

    def test_wrong_pr_source_identity_or_missing_head_cannot_prove_attribution(self):
        exact, head = self.pull, self.pull['head']
        for fields, reason in (
            ({'number': 43}, 'exact PR'),
            ({'merged_at': None}, 'PR evidence unavailable'),
            ({'head': {**head, 'repo': {'id': 100, 'full_name': 'fork/project'}}}, 'exact PR'),
            ({'head': {**head, 'ref': 'task-12-exact'}}, 'exact PR'),
            ({'head': {**head, 'repo': None}}, 'PR evidence unavailable'),
            ({'head': {**head, 'sha': None}}, 'no valid final head SHA'),
        ):
            with self.subTest(fields=fields):
                self.pull = {**exact, **fields}
                self.github.reset_mock()
                with self.assertRaisesRegex(ValueError, reason):
                    self.select()
                self.github.assert_called_once()

    def test_external_merge_uses_declared_branch_head_and_verified_repo_id(self):
        root = 'https://api.github.com/repos/owner/consumer'
        metadata = {'id': 200, 'url': root, 'full_name': 'Owner/Consumer'}
        head = {'sha': self.sha, 'ref': 'task-12-consumer-work',
                'repo': {'id': 200, 'full_name': 'Owner/Consumer'}}
        base = {'repo': {'id': 200}}
        pull = {**self.pull, 'base': base, 'head': head}

        def select():
            return lane_completion.select_external_merge(
                self.config, self.lane, repo='Owner/Consumer', pr=42, branch=head['ref'], head=self.sha)

        self.github.side_effect = [metadata, pull, self.commit]
        proof = select()
        self.assertEqual((proof['repo'], proof['pr_repo_id'], proof['pr'], proof['source_branch'], proof['head_sha']),
                         ('owner/consumer', 200, 42, 'task-12-consumer-work', self.sha))
        self.assertEqual([call.args[2] for call in self.github.call_args_list],
                         [root, root + '/pulls/42', root + '/git/commits/' + self.sha])
        self.github.reset_mock()
        self.lane = replace(self.lane, request={**self.lane.request,
                            'resumed_park': {'launch_id': 'parked-launch', 'head': self.sha}})
        with self.assertRaisesRegex(ValueError, 'must start with task-12-'):
            lane_completion.select_external_merge(
                self.config, self.lane, repo='Owner/Consumer', pr=42,
                branch='task-123-consumer-work', head=self.sha)
        self.github.assert_not_called()

        for repo, pr, commit, reason in (
            ({**metadata, 'id': 100}, pull, self.commit, 'different repository ID'),
            (metadata, {**pull, 'base': {'repo': {'id': 300}}}, self.commit, 'exact PR base'),
            (metadata, {**pull, 'head': {**head, 'repo': {'id': 300, 'full_name': 'Owner/Consumer'}}},
             self.commit, 'exact PR base'),
            (metadata, {**pull, 'head': {**head, 'ref': 'wrong'}}, self.commit, 'source branch'),
            (metadata, {**pull, 'head': {**head, 'sha': '3' * 40}}, self.commit, 'final head SHA'),
            (metadata, {**pull, 'merged_at': self.date(59)}, self.commit, 'PR merged less than'),
            (metadata, {**pull, 'merged_at': None}, self.commit, 'PR evidence unavailable'),
            (metadata, pull, {**self.commit, 'committer': {'date': self.date(59)}}, 'head committed less than'),
        ):
            with self.subTest(reason=reason):
                self.github.side_effect = [repo, pr, commit]
                with self.assertRaisesRegex(ValueError, reason):
                    select()

    def test_attestation_requires_post_launch_merge_in_same_repository(self):
        self.pull['head']['ref'] = 'replacement'
        for offset in (-1, 0):
            with self.subTest(offset=offset):
                self.pull['merged_at'] = self.date(offset)
                with self.assertRaisesRegex(ValueError, 'merged after launch'):
                    lane_completion.select_attested_merge(self.config, self.lane, pr=42)
        self.pull['merged_at'] = self.date(1)
        self.assertEqual(lane_completion.select_attested_merge(self.config, self.lane, pr=42)['source_branch'],
                         'replacement')
        self.pull['base']['repo']['id'] = 999
        with self.assertRaisesRegex(ValueError, 'exact PR base and source repository IDs'):
            lane_completion.select_attested_merge(self.config, self.lane, pr=42)

    def test_same_repository_name_reused_by_another_repo_cannot_prove_attribution(self):
        exact, head = self.pull, self.pull['head']
        for base_id, source_id in ((200, 200), (200, 100), (100, 200)):
            with self.subTest(base_id=base_id, source_id=source_id):
                self.pull = {**exact, 'base': {'repo': {'id': base_id}},
                             'head': {**head, 'repo': {**head['repo'], 'id': source_id}}}
                self.github.reset_mock()
                with self.assertRaisesRegex(ValueError, 'exact PR base and source repository IDs'):
                    self.select()
                self.github.assert_called_once()

    def test_renamed_repository_accepts_merge_and_attestation_but_keeps_exact_branch_proof(self):
        self.use_renamed_repo()
        self.assertEqual(self.select()['head_sha'], self.sha)
        self.pull['head']['ref'] = 'replacement'
        with self.assertRaisesRegex(ValueError, 'exact PR base and source repository IDs and source branch'):
            self.select()
        proof = lane_completion.select_attested_merge(self.config, self.lane, pr=42)
        self.assertEqual((proof['source_branch'], proof['head_sha']), ('replacement', self.sha))

    def test_renamed_repository_requires_both_live_ids_to_match_launch(self):
        metadata = self.use_renamed_repo()
        for endpoint in metadata:
            for unusable in ({**metadata[endpoint], 'id': 200}, {}, CommandError('not found')):
                with self.subTest(endpoint=endpoint, unusable=unusable):
                    original = metadata[endpoint]
                    metadata[endpoint] = unusable
                    try:
                        with self.assertRaisesRegex(ValueError, 'repository ID'):
                            self.select()
                    finally:
                        metadata[endpoint] = original

    def use_renamed_repo(self):
        self.lane = replace(self.lane, request={**self.lane.request, 'repo': 'old/project'})
        current = 'https://api.github.com/repos/Owner/Project'
        repo = {'id': 100, 'url': current, 'full_name': 'Owner/Project'}
        metadata = {'https://api.github.com/repos/old/project': repo, current: repo}

        def api(config, command, endpoint):
            if endpoint not in metadata:
                return self.api(config, command, endpoint)
            result = metadata[endpoint]
            if isinstance(result, CommandError):
                raise result
            return result

        self.github.side_effect = api
        return metadata

    def test_missing_git_object_date_or_sha_cannot_be_substituted(self):
        exact = self.commit
        for commit, reason in (
            (None, 'commit evidence unavailable'),
            ({**exact, 'committer': {}}, 'commit evidence unavailable'),
            ({**exact, 'committer': {'date': '2027-01-15T08:01:00'}}, 'commit evidence unavailable'),
            ({**exact, 'sha': self.pull['merge_commit_sha']}, 'does not match'),
        ):
            with self.subTest(commit=commit):
                self.commit = commit
                with self.assertRaisesRegex(ValueError, reason):
                    self.select()
        self.github.side_effect = [self.pull, CommandError('not found')]
        with self.assertRaisesRegex(ValueError, 'commit evidence unavailable'):
            self.select()

    def test_unaccepted_or_unbound_launch_cannot_query_github(self):
        exact = self.lane
        for fields, reason in (
            ({'phase': 'DISPATCHED'}, 'accepted STARTED'),
            ({'accepted_at': None}, 'accepted STARTED'),
            ({'request': {'branch': 'task-12-Exact'}}, 'repository ID and exact branch'),
            ({'request': {'repo': 'Owner/Project', 'branch': 'task-12-Exact'}}, 'repository ID and exact branch'),
            ({'request': {**exact.request, 'repo': ''}}, 'repository ID and exact branch'),
            ({'request': {'repo': 'Owner/Project', 'repo_id': 100}}, 'repository ID and exact branch'),
        ):
            with self.subTest(fields=fields):
                self.lane = replace(exact, **fields)
                with self.assertRaisesRegex(ValueError, reason):
                    self.select()
        self.lane = exact
        self.clock.return_value = 'no'
        with self.assertRaisesRegex(ValueError, 'NTP-synchronized'):
            self.select()
        self.github.assert_not_called()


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

    def test_ready_refuses_actions_containing_markers_or_no_letters(self):
        prefix = 'TASK-12 handoff: Next-Action: '
        actions = (
            '', 'TBD\u2028Context: awaiting Main', 'tOdO: <test>', 'TBA / To Be Determined.',
            '<next step>\nRun tests on the following line', '1) 23',
            'T.B.D.', 'T. B. A.', 'T.O.D.O.: <test>', '1. <next step>',
            'To be  determined', 'TBC', 'T.B.C. / to be\tconfirmed',
            '_TBC_', '*TBD*', '`TODO`', '~~TBA~~', "'_To be  determined_'",
            '**T.** **B.** **D.**', '`T.B.D.`', '`T. B. D .`', '`T B D`',
            '**TBD**_TODO_', '`<` > TBD', '`<` > TBD / `TODO`', r'<name with \` suffix> / `TODO`',
            'Fix the TODO in the parser', 'TODO_handler', 'TODO_TBD', '`_todo`', '``_todo``',
            'Run the suite <placeholder>', 'Compare T.B D to the baseline', 'Check the next-step notes',
            'TODO½ day: verify the parser', 'Review TBDé before retry', 'Review ＡTBC before retry', '検証',
        )
        for action in actions:
            with self.subTest(action=action):
                self.comments = [self.handoff(prefix + action)]
                with self.assertRaisesRegex(ValueError, 'no structured handoff with a concrete Next-Action'):
                    self.select(next_ref='TASK-13')

    def test_ready_accepts_action_without_listed_markers(self):
        prefix = 'TASK-12 handoff: Next-Action: '
        for action in ('Verify <branch> after <CI>',
                       '`<` should be escaped in rendered Pad comments',
                       'Check that < renders literally after <label>',
                       'Inspect TODOish and tbd2 in the parser'):
            with self.subTest(action=action):
                self.comments = [
                    self.handoff(prefix + '_TBC_'),
                    dict(self.handoff(prefix + action), id='real'),
                ]
                self.assertEqual(self.select(next_ref='TASK-13')['handoff'], 'real')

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
