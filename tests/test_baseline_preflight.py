from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from itertools import product
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch
import yaml

from fleet import cli, config, dispatcher, publication, state, threads


HEAD = 'a' * 40
BODY = f'BASELINE-ONLY\nHead: {HEAD}\nPRE-EXISTING TASK-2: old bug\nPRE-EXISTING BUG-3: another'


class BaselinePreflightTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.slot = Path(temp.name).resolve()
        self.path = self.slot / 'fleet.yml'
        self.raw = {'version': 1, 'repo': 'owner/project', 'root': str(self.slot),
                    'orca': '/orca', 'orca_repo_id': 'orca-repo', 'pad_workspace': 'project-pad',
                    'builder': {'model': 'provider/model', 'resolved_model': 'provider/model',
                                'rules_file': 'RULES.md', 'slots': [str(self.slot)]},
                    'coordinator': {'run': 'run', 'terminal': 'main'},
                    'publication': {'mode': 'auto_merge', 'review_app': 'review-app',
                                    'release': 'none', 'baseline_only': True}}
        self.path.write_text(yaml.safe_dump(self.raw))
        env = patch.dict('os.environ', XDG_STATE_HOME=temp.name, ORCA_TERMINAL_HANDLE='builder')
        env.start()
        self.addCleanup(env.stop)
        self.c = config.load(self.path)
        self.launch = {'id': '123', 'terminal': 'builder', 'terminal_incarnation_id': 'inc',
                       'ref': 'TASK-1', 'branch': 'task-1', 'publication_baseline_only': True,
                       'publication_release': 'none', 'publication_config': str(self.path),
                       'publication_repo': 'owner/project',
                       'pad_workspace': 'project-pad', 'worktree': {'id': 'tree', 'path': str(self.slot)}}
        self.comment = {'id': 42, 'issue_url': 'https://api.github.com/repos/owner/project/issues/7',
                        'user': {'id': 8, 'type': 'User'}, 'body': BODY}
        repo = {'full_name': 'owner/project'}
        self.pull = {'number': 7, 'state': 'open', 'merged': False, 'draft': False,
                     'labels': [], 'body': None, 'auto_merge': None,
                     'base': {'repo': repo, 'ref': 'main'},
                     'head': {'repo': repo, 'ref': 'task-1', 'sha': HEAD}}
        self.terminal = {'handle': 'builder', 'incarnationId': 'inc', 'worktreeId': 'tree',
                         'connected': True, 'writable': True}
        self.pad_items = {'TASK-2': {'ref': 'TASK-2'}, 'BUG-3': {'ref': 'BUG-3'}}

    def request(self, method, path):
        self.assertEqual(method, 'GET')
        if '/reviews?' in path:
            return []
        return {'/user': {'id': 8}, '/repos/owner/project/issues/comments/42': self.comment,
                '/repos/owner/project/pulls/7': self.pull}[path]

    def pad(self, c, *args):
        self.assertEqual(c['pad_workspace'], 'project-pad')
        self.assertEqual(args[:2], ('item', 'show'))
        return self.pad_items.get(args[2])

    def invoke(self, *, head=HEAD, launch='123', rewrite=None):
        state.write(self.c, 'launches', {str(self.slot): self.launch})
        self.path.write_text(yaml.safe_dump(self.raw))
        argv = ['fleet', '--config', str(self.path), 'review-bot', 'baseline-preflight', '7',
                '--head', head, '--launch', launch, '--comment', '42']
        stdout, stderr = StringIO(), StringIO()
        with patch('sys.argv', argv), patch('pathlib.Path.cwd', return_value=self.slot), \
                patch.object(threads, 'request', return_value={'run': None}), \
                patch.object(threads, 'orca', return_value={'terminal': self.terminal}), \
                patch.object(publication.GitHub, 'owner', return_value=self), \
                patch.object(publication, 'arm', side_effect=AssertionError('preflight must not arm')), \
                patch.object(dispatcher, 'pad', side_effect=rewrite or self.pad), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli.main()
        if code:
            self.assertEqual(stdout.getvalue(), '')
            self.assertIn('fleet: ', stderr.getvalue())
        return code, json.loads(stdout.getvalue()) if not code else stderr.getvalue()

    def test_both_policies_and_every_followup_are_required_in_either_release_mode(self):
        for release, launch, live, refs in product(
                ('none', 'main'), (None, False, True), (False, True), (False, True)):
            with self.subTest(release=release, launch=launch, live=live, refs=refs):
                self.raw['publication'].update(release=release, baseline_only=live)
                self.launch['publication_release'] = release
                self.launch.pop('publication_baseline_only', None)
                if launch is not None:
                    self.launch['publication_baseline_only'] = launch
                self.pad_items['BUG-3'] = {'ref': 'BUG-3'} if refs else None
                code, result = self.invoke()
                if launch and live and refs:
                    self.assertEqual(code, 0)
                    self.assertEqual((result['verdict'], result['head'], result['pad_followups']),
                                     ('BASELINE-ONLY', HEAD, ['BUG-3', 'TASK-2']))
                else:
                    self.assertEqual(code, 2)

    def test_stale_mislabeled_or_incomplete_comments_do_not_authorize_rearm(self):
        for body in (BODY.replace('BASELINE-ONLY', 'PASS'), BODY.replace(HEAD, 'b' * 40),
                     BODY.split('\nPRE-EXISTING')[0], BODY + '\nPRE-EXISTING: no ticket',
                     BODY + '\nINTRODUCED TASK-4: new bug', BODY.replace('TASK-2', 'TASK-1')):
            with self.subTest(body=body):
                self.comment['body'] = body
                self.assertEqual(self.invoke()[0], 2)
        self.comment['body'] = BODY
        self.pull['head']['sha'] = 'b' * 40
        self.assertEqual(self.invoke()[0], 2)
        self.assertEqual(self.invoke(head='b' * 40)[0], 2)

    def test_other_pr_author_branch_and_launch_are_refused(self):
        for record, key, wrong in ((self.comment, 'issue_url', self.comment['issue_url'] + '1'),
                                   (self.comment, 'user', {'id': 9, 'type': 'User'}),
                                   (self.pull['head'], 'ref', 'task-2'),
                                   (self.launch, 'id', '124'),
                                   (self.launch, 'publication_release', 'main'),
                                   (self.launch, 'publication_config', 'other.yml'),
                                   (self.launch, 'publication_repo', 'other/project'),
                                   (self.terminal, 'incarnationId', 'replacement')):
            with self.subTest(key=key), patch.dict(record, {key: wrong}):
                code, error = self.invoke()
                self.assertEqual(code, 2, error)

    def test_live_opt_out_during_pad_lookup_refuses(self):
        def revoke(c, *args):
            self.raw['publication']['baseline_only'] = False
            self.path.write_text(yaml.safe_dump(self.raw))
            return self.pad(c, *args)

        self.assertEqual(self.invoke(rewrite=revoke)[0], 2)

    def test_withdrawn_comment_during_pad_lookup_refuses(self):
        def withdraw(c, *args):
            self.comment['body'] = 'withdrawn during Pad lookup'
            return self.pad(c, *args)

        self.assertEqual(self.invoke(rewrite=withdraw)[0], 2)

    def test_flagged_arm_revalidates_after_native_guards(self):
        self.assertEqual(self.invoke()[0], 0)
        self.raw['review_bot'] = {
            'apps': {'owner': 'owner', 'owner_type': 'organization',
                     'review': {'name': 'project-review', 'env_file': '/private/review.env'},
                     'builder': {'name': 'project-builder', 'env_file': '/private/builder.env'}},
            'webhook_url': 'https://review.example/github',
            'ruleset': {'required_checks': [{'context': 'CI', 'integration_id': 15368}]},
        }
        self.path.write_text(yaml.safe_dump(self.raw))
        self.path.chmod(0o600)
        argv = ['fleet', '--config', str(self.path), 'review-bot', 'arm', '7',
                '--head', HEAD, '--baseline-launch', '123', '--baseline-comment', '42']
        builder, scoped = Mock(), Mock()
        builder.request.return_value = {'token': 'fixture-token'}

        def execute(args, **kwargs):
            self.pull['auto_merge'] = {'enabled_by': {'login': 'builder[bot]'}}
            return subprocess.CompletedProcess(args, 0)

        with patch('sys.argv', argv), patch('pathlib.Path.cwd', return_value=self.slot), \
                patch.object(threads, 'request', return_value={'run': None}), \
                patch.object(threads, 'orca', return_value={'terminal': self.terminal}), \
                patch.object(dispatcher, 'pad', side_effect=self.pad), \
                patch.object(publication, 'GitHub', return_value=scoped) as transport, \
                patch.object(publication, 'app_client', return_value=builder), \
                patch.object(publication, 'verify_app'), \
                patch.object(publication, 'verify_installation', return_value=1), \
                patch.object(publication, 'verify_live_ruleset', return_value={'verified': True}) as guard, \
                patch.object(publication, '_queued', return_value=None), \
                patch.object(publication.subprocess, 'run', side_effect=execute) as native:
            transport.owner.return_value = self
            stdout = StringIO()
            with redirect_stdout(stdout):
                self.assertEqual(cli.main(), 0)
            self.assertEqual(json.loads(stdout.getvalue())['state'], 'armed')
            self.assertIn('--match-head-commit', native.call_args.args[0])

            native.reset_mock()
            scoped.request.reset_mock()
            guard.reset_mock()

            def guard_then_revoke(*args, **kwargs):
                if guard.call_count == 2:
                    self.raw['publication']['baseline_only'] = False
                    self.path.write_text(yaml.safe_dump(self.raw))
                return {'verified': True}

            guard.side_effect = guard_then_revoke
            err = StringIO()
            with redirect_stderr(err):
                self.assertEqual(cli.main(), 2)
            self.assertIn('publication context changed during verification', err.getvalue())
            native.assert_not_called()
            scoped.request.assert_called_once_with('DELETE', '/installation/token')
