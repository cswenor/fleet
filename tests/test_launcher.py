from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from pathlib import Path
import io
import json
import os
import shlex
import stat
import sys
import tempfile
from threading import Event
from types import SimpleNamespace
import time
import unittest
import subprocess
from unittest.mock import patch
from uuid import UUID
import yaml
from fleet import cli, config, dispatcher, health, lane_reconcile, lane_retirement, lane_threads, lanelog, launcher, snapshot, state
from fleet import service_env
from fleet.commands import CommandError


def link_scratch_git_directory(slot, root):
    marker = slot / '.git'
    common = root / 'common.git'
    marker.rename(common)
    admin = common / 'worktrees/scratch'
    admin.mkdir(parents=True)
    for name in ('HEAD', 'index'):
        (admin / name).write_bytes((common / name).read_bytes())
    (admin / 'commondir').write_text('../..\n')
    (admin / 'gitdir').write_text(str(marker) + '\n')
    marker.write_text(f'gitdir: {admin}\n')
    return admin


class RestartTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name).resolve()
        self.omp = root / 'omp'
        self.omp.write_text('#!/bin/sh\nprintf "omp/19.4.2\\n"\n')
        self.omp.chmod(0o755)
        self.enterContext(patch.dict(os.environ, {'PATH': f'{root}{os.pathsep}{os.environ["PATH"]}'}))
        self.slot = str(root / 'slot')
        Path(self.slot).mkdir()
        (Path(self.slot) / 'RULES.md').write_text('rules')
        subprocess.run(['git', 'init', self.slot], check=True, capture_output=True)
        self.c = {'root': self.directory.name, '_state': str(root / 'state'), 'repo': 'owner/project',
                  'orca': '/orca', 'orca_repo_id': 'repo', 'pad_workspace': 'workspace',
                  'coordinator': {'terminal': 'main', 'run': 'run'}, 'hooks': {},
                  'quota': {'reserve_percent': 10, 'max_age_seconds': 900},
                  'builder': {'slots': [self.slot], 'max': 8, 'model': 'provider/model',
                              'resolved_model': 'provider/model', 'thinking': 'medium',
                              'rules_file': 'RULES.md', 'footer': '', 'idle_seconds': 2700}}
        self.s = {'errors': [], 'quota': {'may_start': True, 'provider': 'provider', 'fetched_at': time.time()},
                  'disk': {'low': False},
                  'inventory': {'errors': [], 'worktrees': [{'id': 'tree', 'path': self.slot, 'branch': 'work'}],
                                'builders': [dict(terminal='old-shell', incarnation_id='inc', path=self.slot, worktree='tree', connected=True, shell_ready=True,
                                                  binding={'state': 'none', 'run_id': None})] +
                                            [dict(terminal=f'live-{i}', path=f'/other-{i}', worktree=f'other-{i}', connected=True) for i in range(7)]}}
        self.created = 0
        self.sent = []
        self.prompt = 'user@host:~/slot$ '
        self.binding = {'run': None}
        self.main_binding = {'run': {'id': 'run', 'coordinator_handle': 'main'}}
        self.main_liveness = {'state': 'up', 'incarnation_id': 'main-inc'}
        self.calls = []
        self.incarnation = 'inc'
        self.collect_native = lambda _c: self.s['inventory']
        self.reset_settings = {
            'codexResets.autoRedeem5h': {'value': 'no'},
            'codexResets.autoRedeemWeekly': {'value': 'no'},
            'codexResets.expirySalvage': {'value': False},
            'claudeResets.autoRedeem5h': {'value': 'no'},
            'claudeResets.autoRedeemWeekly': {'value': 'no'},
            'claudeResets.autoRedeemFable': {'value': 'no'},
        }
        ancestry = patch.object(dispatcher, 'pad', side_effect=lambda c, *args: {
            'ref': args[2], 'parent_ref': 'PLAN-1'} if args[2] != 'PLAN-1' else {'ref': 'PLAN-1'})
        ancestry.start()
        self.addCleanup(ancestry.stop)

    def orca(self, config, *args):
        self.calls.append(args)
        if args[:2] == ('orchestration', 'run-current'):
            if args[2:] == ('--from', 'main'):
                return self.main_binding
            if isinstance(self.binding, Exception):
                raise self.binding
            return self.binding
        if args[:2] == ('terminal', 'show'):
            return {'terminal': {'connected': True, 'writable': True, 'worktreeId': 'tree', 'incarnationId': self.incarnation}}
        if args[:2] == ('terminal', 'read'):
            return {'terminal': {'tail': ['old omp footer', self.prompt]}}
        if args[:2] == ('terminal', 'create'):
            self.created += 1
            return {'terminal': {'handle': 'new-terminal'}}
        if args[:2] == ('terminal', 'send'):
            handle = args[args.index('--terminal') + 1]
            self.sent.append(handle)
            self.prompt = '◑ model >'
            return {'send': {'handle': handle, 'accepted': True}}
        return {}

    def command(self, argv, cwd, **kwargs):
        if argv[:2] == ['git', 'ls-files']:
            return subprocess.run(argv, cwd=cwd, check=True, capture_output=True).stdout
        return ''

    def pad_item(self, c, *args):
        if args[1] != 'show':
            return []
        return {'ref': args[2], 'title': 'Test', 'fields': {'status': 'active' if args[2] == 'PLAN-1' else 'open'},
                'parent_ref': 'PLAN-1', 'workspace_id': 'workspace-id', 'id': args[2] + '-id'}

    def reset_probe(self, *args, **kwargs):
        if args[0][1:] == ['--version']:
            return subprocess.CompletedProcess(args[0], 0, b'omp/19.4.2\n')
        if isinstance(self.reset_settings, bytes):
            return subprocess.CompletedProcess(args[0], 0, self.reset_settings)
        return subprocess.CompletedProcess(args[0], 0, json.dumps(self.reset_settings))

    def launch(self, snapshots=None, automatic=False, preparation=None, **selection):
        with patch.object(service_env, 'run', side_effect=self.reset_probe):
            return self.launch_with_probe(snapshots, automatic, preparation, **selection)

    def launch_with_probe(self, snapshots, automatic, preparation, *, current_branch='task-123', **selection):
        def prepare(c, ref, item, slot, **kwargs):
            if isinstance(preparation, Exception):
                raise preparation
            inventory = launcher._untracked(slot)
            branch = preparation(c, ref, item, slot) if preparation else 'task-123-test'
            return branch, inventory, None, None

        with (patch.object(launcher, '_prepare_branch', side_effect=prepare),
              patch.object(launcher, '_check_prepared_ordinary_checkout'),
              patch.object(launcher.snapshot, 'collect', side_effect=snapshots or [self.s, self.s]),
              patch.object(launcher, 'orca', side_effect=self.orca),
              patch.object(health, 'orca', side_effect=self.orca),
              patch.object(health, 'collect', side_effect=lambda c, *_: self.collect_native(c)),
              patch.object(health, 'coordinator', side_effect=lambda _, **kw: self.main_liveness),
              patch.object(launcher, 'run', side_effect=self.command),
              patch.object(dispatcher, 'status_policy', return_value=dispatcher.config.STATUS_DEFAULTS),
              patch.object(dispatcher, 'pad', side_effect=self.pad_item),
              patch.object(dispatcher, 'run', return_value=current_branch)):
            return launcher.launch(self.c, 'TASK-123', None if automatic else self.slot, **selection)

    def test_prompt_requires_honest_build_specific_evidence_before_thread_rules(self):
        old_fixed = "'Fixed' needs the changed lines or a test that failed before the change and passes now."
        fixed = (
            "'Fixed' requires reporting both results of a test or command run against the code that had the fault "
            "(not just a new helper), showing the fault before the change and passing afterward; "
            "if that's impossible, report 'fixed, not proved' with the reason and the changed lines."
        )
        evidence_after_compaction = (
            'After context compaction, earlier tool results are gone even if a summary or files marked Read remain. '
            'Reopen the Pad brief, files, and numeric evidence before using or reporting them. '
            'Whenever text must match exactly, copy it by command, not from memory, and compare it with the source. '
            'In tests, keep the expected value literal, not computed from the copy.'
        )
        evidence = (
            'Evidence: report only what you ran and saw in this session. '
            "Go through every acceptance point of the brief by name: done, with its proof, or 'not done' "
            'with the reason; if something was not possible, give the command you tried and its error. '
            "Saying 'not done' is always fine; filling the gap is not. "
            'A proof the brief asks for and that is missing means not ready, not ready with a caveat; '
            'passing CI or review does not replace it. '
            f'{fixed} '
            'Never present copied, renamed or older files, pictures or results as new evidence. '
            'For each proof name the exact commit or build it was made with, and check that it is the one under test. '
            'Copy full commit and digest values, and session, Run and message numbers, '
            'only from the command output that reads them. '
            'Claim a check by Main or anyone else only when the message stating it is present. '
            f'{evidence_after_compaction}'
        )
        base = self.c
        for lane in ('legacy', 'log'):
            for mode, release in (('manual', 'main'), ('auto_merge', 'main'), ('auto_merge', 'none')):
                with self.subTest(lane=lane, mode=mode, release=release):
                    self.c = dict(base, _state=f"{base['_state']}-{lane}-{mode}-{release}",
                                  publication={'mode': mode, 'release': release, 'review_app': 'example-review'})
                    self.s['publication'] = {'verified': True}
                    self.prompt = 'user@host:~/slot$ '
                    native = self.orca
                    if lane == 'log':
                        self._log_mode()
                        native = self._native_logged_start
                    with (patch.object(launcher.publication_guard, 'guard', return_value=self.s['publication']),
                          patch.object(self, 'orca', side_effect=native)):
                        self.launch()
                    prompt, = Path(self.c['_state']).glob('prompt-*.txt')
                    text = prompt.read_text()
                    self.assertNotIn(old_fixed, text)
                    self.assertEqual(text.count(fixed), 1)
                    self.assertEqual(text.count(evidence_after_compaction), 1)
                    self.assertEqual(text.count(evidence), 1)
                    self.assertLess(text.index(evidence), text.index('Open the durable task thread'))
                    guidance = (
                        'Every report/result text must use one line per acceptance point: number or name, done with proof, '
                        'or not done with reason, command tried and error; add one line for anything replaced, removed or '
                        'repeated (tests/review runs).'
                    )
                    self.assertEqual(text.count(guidance), 1)
                    self.assertIn('thread report TASK-123 --kind release_ready|review_request|ci_failed|result '
                                  '--pr N --head FULL_SHA "ONE LINE PER ACCEPTANCE POINT"', text)
                    self.assertIn('thread result TASK-123 --body "ONE LINE PER ACCEPTANCE POINT"', text)
                    self.assertIn('Use --body with the same one line per acceptance point.', text)
                    self.assertNotIn('thread result REF --body', text)

    def test_publication_prompt_uses_configured_review_verdicts(self):
        path = Path(self.directory.name) / 'fleet.yml'
        self.s['publication'] = {'verified': True}
        base = dict(self.c, version=1, lane_log='log')
        for mode, release in (('manual', 'main'), ('auto_merge', 'main'), ('auto_merge', 'none')):
            with self.subTest(mode=mode, release=release):
                raw = dict(base, publication={'mode': mode, 'release': release, 'review_app': 'example-review'})
                prompts = []
                for i, verdicts in enumerate((None, ['PASS'], ['PASS', 'BASELINE-ONLY'])):
                    if verdicts is not None:
                        raw['review'] = {'accepted_verdicts': verdicts}
                    path.write_text(yaml.safe_dump(raw))
                    self.c = config.load(path) | {'_state': f"{base['_state']}-{mode}-{release}-{i}"}
                    self.c.pop('lane_log')  # Exercise the historical launcher directly.
                    self.prompt = 'user@host:~/slot$ '
                    with patch.object(launcher.publication_guard, 'guard', return_value=self.s['publication']):
                        prompts.append(Path(self.launch()['prompt']).read_bytes())
                legacy, explicit_pass, baseline_allowed = (prompt.decode() for prompt in prompts)
                self.assertNotIn('INDEPENDENT REVIEW GATE', legacy)
                self.assertIn('accepted exact-head verdicts: PASS.', explicit_pass)
                self.assertNotIn('BASELINE-ONLY', explicit_pass)
                for prompt in (explicit_pass, baseline_allowed):
                    self.assertIn('This list is set at launch. Honor any narrower verdict policy communicated by Main.', prompt)
                    self.assertIn('require a verdict allowed both by this list and by the pinned target review policy for that action', prompt)
                    self.assertIn('If either disallows it, do not proceed.', prompt)
                for clause in ('accepted exact-head verdicts: PASS, BASELINE-ONLY',
                               'no INTRODUCED findings', 'PRE-EXISTING on the pinned base',
                               'filed on Pad and listed with its Pad ref in the PR body',
                               "green CI and, where used, the configured Review App's approval"):
                    self.assertIn(clause, baseline_allowed)
                if mode == 'manual':
                    self.assertNotIn('review-bot arm', baseline_allowed)
                else:
                    self.assertIn('post its PASS with the full head SHA on the PR, then', explicit_pass)
                    for prompt in (explicit_pass, baseline_allowed):
                        self.assertIn('does not override the pinned target review policy on verdict eligibility', prompt)
                    self.assertIn('post its accepted verdict with the full head SHA on the PR, then',
                                  baseline_allowed)
                    if release == 'main':
                        self.assertIn('After independent review and green CI', explicit_pass)
                        self.assertIn('Any push invalidates the release; obtain fresh independent review, green CI and Main RELEASE',
                                      explicit_pass)
                        self.assertIn('After independent review with an accepted exact-head verdict and green CI',
                                      baseline_allowed)
                        self.assertIn('Only after that exact-head Main RELEASE', baseline_allowed)
                    else:
                        self.assertIn('post its PASS with the full exact head SHA on the PR.', explicit_pass)
                        self.assertIn('post its accepted verdict with the full exact head SHA on the PR.',
                                      baseline_allowed)
                        self.assertIn('--kind release_ready --pr N --head FULL_SHA '
                                      '"ONE LINE PER ACCEPTANCE POINT" to ask Main to arm',
                                      baseline_allowed)

    def test_launch_records_distinct_session_uuid_in_exact_pane_argv(self):
        with patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': 'operator'}):
            first = self.launch()
        self.assertEqual(first['argv'], [
            str(self.omp), '--model', 'provider/model', '--thinking', 'medium',
            '--config', first['overlay'], '--session-dir', first['session_dir'],
            '--session-id', first['session_id'], '@' + first['prompt']])
        sent = next(args for args in self.calls if args[:2] == ('terminal', 'send'))
        self.assertIn(first['session_id'], shlex.split(sent[sent.index('--text') + 1]))
        self.c['_state'] = str(Path(self.directory.name) / 'other-launch')
        self.prompt = 'user@host:~/slot$ '
        second = self.launch()
        self.assertEqual(UUID(first['session_id']).version, 4)
        self.assertEqual(UUID(second['session_id']).version, 4)
        self.assertNotEqual(first['session_id'], second['session_id'])
        self.assertEqual(state.read(self.c, 'launches')[self.slot]['session_id'], second['session_id'])
        self.assertEqual(
            [second[key] for key in ('pad_workspace', 'pad_workspace_id', 'pad_item_id')],
            ['workspace', 'workspace-id', 'TASK-123-id'])

    def test_legacy_launch_withholds_changed_or_missing_pad_identity(self):
        for changed in ('different-item', None):
            with self.subTest(item_id=changed):
                item_id = 'original-item'

                def pad_item(c, *args):
                    row = type(self).pad_item(self, c, *args)
                    if args[1:] == ('show', 'TASK-123'):
                        row['id'] = item_id
                    return row

                def replace(*_):
                    nonlocal item_id
                    item_id = changed
                    return 'task-123-test'

                with patch.object(self, 'pad_item', side_effect=pad_item):
                    with self.assertRaisesRegex(ValueError, 'Pad workspace or item (changed|identity unavailable)'):
                        self.launch(preparation=replace)
                self.assertEqual((self.sent, self.created), ([], 0))
                self.assertFalse(state.read(self.c, 'launches', {}))

    def assert_dispatch_retry_withheld(self):
        self.prompt = 'user@host:~/slot$ '
        preparation = state.read(self.c, 'launch-preparations')[self.slot]
        before = (list(self.calls), list(self.sent), self.created)
        for automatic in (False, True):
            with self.assertRaisesRegex(ValueError, 'unresolved dispatch; reconcile'):
                self.launch(automatic=automatic)
        self.assertEqual((self.calls, self.sent, self.created), before)
        self.assertEqual(state.read(self.c, 'launch-preparations')[self.slot], preparation)
        return preparation['session_id']

    def test_interruption_after_intent_before_native_input_holds_slot_until_reconciled(self):
        original = self.orca

        def interrupted(c, *args):
            if args[:2] == ('terminal', 'send'):
                raise KeyboardInterrupt
            return original(c, *args)

        with patch.object(self, 'orca', side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):
                self.launch()
        self.assertEqual(state.read(self.c, 'launches', {}), {})
        self.assertEqual(self.sent, [])
        session_id = self.assert_dispatch_retry_withheld()
        with patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': 'main'}), patch.object(
                health, 'collect', return_value=self.s['inventory']):
            with self.assertRaisesRegex(ValueError, 'exact recorded'):
                dispatcher.reconcile(self.c, self.slot, 'old-session', 'no dispatch observed')
            dispatcher.reconcile(self.c, self.slot, session_id, 'verified dispatch never took effect')
        fresh = self.launch(automatic=True)
        self.assertNotEqual(fresh['session_id'], session_id)
        self.assertEqual(self.sent, ['old-shell'])

    def test_automatic_launch_does_not_recreate_missing_slot_with_unresolved_dispatch(self):
        missing = str(Path(self.directory.name) / 'removed-slot')
        self.c['builder']['slots'].append(missing)
        self.c['builder']['max'] = 10
        self.s['inventory']['builders'][0]['shell_ready'] = False
        preparation = {'slot': missing, 'ref': 'TASK-124', 'stage': 'launch-attempted',
                       'session_id': 'unresolved-session'}
        state.write(self.c, 'launch-preparations', {missing: preparation})
        with self.assertRaisesRegex(ValueError, 'unresolved dispatch; reconcile'):
            self.launch(automatic=True, current_branch='task-125')
        self.assertNotIn(('worktree', 'create'), [call[:2] for call in self.calls])
        self.assertEqual((self.sent, self.created), ([], 0))
        self.assertEqual(state.read(self.c, 'launch-preparations'), {missing: preparation})

    def test_only_exact_per_slot_acceptance_clears_preparation_hold(self):
        self.c['builder']['max'] = 1
        self.s['inventory']['builders'] = self.s['inventory']['builders'][:1]
        accepted = self.launch()
        preparation = {'slot': self.slot, 'ref': 'TASK-123', 'stage': 'launch-attempted',
                       'session_id': accepted['session_id']}
        # Crash with a stale preparation marker after acceptance. An older
        # receipt for this same ref and slot must not be mistaken for acceptance.
        state.write(self.c, 'launch-preparations', {self.slot: preparation})
        stale = dict(accepted, session_id='older-session')
        state.write(self.c, 'launches', {self.slot: stale})
        self.assert_dispatch_retry_withheld()
        state.write(self.c, 'launches', {self.slot: accepted})
        self.assertTrue(snapshot.may_start(self.c, self.s)['may_start'])
        self.assertEqual(dispatcher.receipt_reasons(self.c, self.s['inventory'], self.slot), [])
        self.launch()
        self.assertEqual(self.sent, ['old-shell', 'old-shell'])

    def test_completed_terminal_request_recovers_the_original_launch(self):
        original = self.orca

        def lost_reply(c, *args):
            if args[:2] == ('orchestration', 'request-show'):
                self.assertEqual(args[2:], ('--request', 'native-id'))
                pending = state.read(c, 'launch-preparations')[self.slot]
                self.assertEqual((pending['stage'], pending['request_id']), ('launch-attempted', 'native-id'))
                self.assertEqual(state.read(c, 'launches', {}), {})
                return {'requestId': 'native-id', 'state': 'completed', 'method': 'terminal.send',
                        'receipt': {'send': {'handle': 'old-shell', 'accepted': True, 'prompt': {
                            'requestId': 'native-id', 'processIncarnation': self.incarnation}}}}
            result = original(c, *args)
            if args[:2] == ('terminal', 'send'):
                raise CommandError('lost reply', ambiguous_request_id='native-id')
            return result

        with patch.object(self, 'orca', side_effect=lost_reply):
            receipt = self.launch()
        self.assertEqual(self.sent, ['old-shell'])
        self.assertEqual(receipt['receipt']['send']['prompt']['requestId'], 'native-id')
        self.assertEqual(state.read(self.c, 'launches')[self.slot]['id'], receipt['id'])
        self.assertEqual(state.read(self.c, 'launch-preparations')[self.slot]['stage'], 'launched')

    def test_lost_launch_reply_retains_uuid_sent_without_canonical_acceptance(self):
        original = self.orca

        def lost_reply(c, *args):
            result = original(c, *args)
            if args[:2] == ('terminal', 'send'):
                raise CommandError('lost reply after delivery')
            return result

        with patch.object(self, 'orca', side_effect=lost_reply):
            with self.assertRaisesRegex(CommandError, 'do not retry blindly'):
                self.launch()
        send = next(args for args in self.calls if args[:2] == ('terminal', 'send'))
        argv = shlex.split(send[send.index('--text') + 1])
        preparation = state.read(self.c, 'launch-preparations')[self.slot]
        self.assertEqual(preparation['session_id'], argv[argv.index('--session-id') + 1])
        self.assertEqual(self.sent, ['old-shell'])
        self.assertEqual(state.read(self.c, 'launches', {}), {})
        self.assert_dispatch_retry_withheld()

    def test_missing_create_receipt_counts_in_addition_to_original_bound_pane(self):
        second = Path(self.directory.name) / 'second'
        second.mkdir()
        self.c['builder']['slots'].append(str(second))
        self.c['builder']['max'] = 2
        self.s['inventory']['worktrees'].append({'path': str(second), 'id': 'second-tree'})
        self.s['inventory']['builders'] = [self.s['inventory']['builders'][0]]
        original_pane = self.s['inventory']['builders'][0]
        original_pane['binding'] = {'state': 'bound', 'run_id': 'other-run'}
        original = self.orca

        def lost_create_reply(c, *args):
            result = original(c, *args)
            if args[:2] == ('terminal', 'create'):
                raise CommandError('lost create reply')
            return result

        with patch.object(self, 'orca', side_effect=lost_create_reply):
            with self.assertRaisesRegex(CommandError, 'lost create reply'):
                self.launch(current_branch='main')
        self.assertEqual((self.sent, self.created), ([], 1))
        self.assertTrue(snapshot.may_start(self.c, self.s)['may_start'])
        # The original shell runs a command; the separately created pane has
        # not appeared in the inventory yet.
        original_pane['shell_ready'] = False
        admission = snapshot.may_start(self.c, self.s)
        self.assertFalse(admission['may_start'])
        self.assertIn('builder cap reached', admission['reasons'])

    def _log_mode(self, slot=None):
        if sys.platform != 'linux':
            self.skipTest('descriptor-pinned OMP is Linux-only')
        self.c['lane_log'] = 'log'
        self.enterContext(patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': self.c['coordinator']['terminal']}))
        self.s['github'] = {'repo_id': 1234}
        self.s['coordinator'] = self.main_liveness
        self.s['inventory'].setdefault('panes', [])
        slot = slot or self.slot
        key = state.slot_key(slot)
        with lanelog.locked(self.c, slot) as log:
            log.append('import_free', {
                'evidence': {'disposition': 'NO-LEGACY-OCCUPANCY', 'proof': {'source': 'scratch'}},
                'observed_slot': key, 'observed_seq': 0,
            }, expected_seq=0)
        return Path(self.c['_state']) / f'{key}.jsonl'

    def _native_logged_start(self, c, *args, slot=None, tree='tree', ref='TASK-123'):
        slot = slot or self.slot
        stock = type(self).orca(self, c, *args)
        self.assertNotEqual(args[:2], ('terminal', 'send'))
        if args[:2] != ('terminal', 'create'):
            return stock
        with self.assertRaises(state.LauncherBusy), state.slot_lock(c, slot):
            self.fail('native dispatch did not hold the exact slot lease')
        with state.lock(c, 'lane-admission', track_holder=False):
            pass  # The project lock must not be held across the native call.
        path = Path(c['_state']) / (state.slot_key(slot) + '.jsonl')
        with path.open('rb') as records:
            pending = lanelog.fold(records)
        self.assertEqual(pending.phase, 'DISPATCHING')
        self.assertEqual(pending.intent['worktree'], tree)
        self.assertEqual(pending.intent['mode'], 'create')
        self.assertEqual(pending.request['pad_workspace'], c['pad_workspace'])
        self.assertEqual(pending.request['run'], c['coordinator']['run'])
        self.assertEqual(pending.request['repo'], c['repo'])
        self.assertEqual(pending.request['repo_id'], 1234)
        self.assertEqual(pending.request['pad_workspace_id'], 'workspace-id')
        self.assertEqual(pending.request['pad_item_id'], ref + '-id')
        command = shlex.split(args[args.index('--command') + 1])
        session = command[command.index('--session-id') + 1]
        self.assertEqual(session, pending.session_id)
        journal = Path(pending.request['journal_dir']) / f'log_{session}.jsonl'
        journal.write_text(json.dumps({'type': 'session', 'id': session, 'cwd': slot}) + '\n')
        return {'terminal': {'handle': 'new-terminal' if tree == 'tree' else 'other-terminal',
                             'incarnationId': 'created', 'worktreeId': tree}}

    def test_log_launch_creates_in_empty_slot_without_touching_legacy_receipts(self):
        path = self._log_mode()
        # A conflicting legacy file must not even be opened.
        legacy = Path(self.c['_state']) / 'launches.json'
        legacy.write_bytes(b'not valid JSON')
        with patch.object(self, 'orca', side_effect=self._native_logged_start) as native:
            receipt = self.launch(automatic=True)
        create = next(call.args for call in native.call_args_list if call.args[1:3] == ('terminal', 'create'))
        argv = shlex.split(create[create.index('--command') + 1])
        prompt = Path(argv[-1].removeprefix('@')).read_text()
        self.assertIn('For a PR in the configured repository, if github.read_auth is configured', prompt)
        self.assertIn('successful stock repository-ID lookup and continuously refreshed matching supervisor snapshots', prompt)
        self.assertIn('without supervisor snapshots by successfully looking up that repository ID', prompt)
        self.assertIn('using the configured App if present, otherwise stock gh', prompt)
        self.assertIn('fleet watch-pr N --repo OWNER/REPO armed with the same --repo on every re-arm', prompt)
        self.assertIn('If the applicable prerequisite is not met, do investigation only; do not open a PR.', prompt)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.created, 1)
        self.assertEqual(receipt['terminal'], 'new-terminal')
        self.assertEqual(receipt['phase'], 'STARTED')
        records = [json.loads(line) for line in path.read_bytes().splitlines()]
        self.assertEqual([r['type'] for r in records], [
            'import_free', 'reserve', 'dispatch_intent', 'dispatch_accepted', 'started'])
        self.assertEqual(records[3]['payload']['evidence']['intent_seq'], records[2]['seq'])
        self.assertEqual(legacy.read_bytes(), b'not valid JSON')
        self.assertFalse((legacy.parent / 'launch-preparations.json').exists())
        self.assertFalse((legacy.parent / 'last-launch.json').exists())

    def test_legacy_launch_withholds_reparenting_before_dispatch(self):
        self.c['builder'].update(
            plan_models={'PLAN-2': {'model': 'other/planned', 'thinking': 'high'}},
            allowed_models={'other/planned': ['high']})
        parent_plan = 'PLAN-1'

        def pad_item(c, *args):
            row = type(self).pad_item(self, c, *args)
            if args[1:] == ('show', 'TASK-123'):
                row['parent_ref'] = parent_plan
            elif args[1:] == ('show', 'PLAN-2'):
                row['fields']['status'] = 'active'
            return row

        def reparent(*_):
            nonlocal parent_plan
            parent_plan = 'PLAN-2'
            return 'task-123-test'

        with patch.object(self, 'pad_item', side_effect=pad_item):
            with self.assertRaisesRegex(ValueError, 'task reparented during launch; retry'):
                self.launch(preparation=reparent)
            self.assertEqual((self.sent, self.created), ([], 0))
            receipt = self.launch()

        self.assertEqual(self.sent, ['old-shell'])
        self.assertEqual(receipt['argv'][1:5], ['--model', 'other/planned', '--thinking', 'high'])

    def test_log_launch_withholds_when_nearest_plan_changes_during_preparation(self):
        path = self._log_mode()
        seed = path.read_bytes()
        self.c['builder'].update(
            plan_models={'PLAN-2': {'model': 'other/planned', 'thinking': 'high'}},
            allowed_models={'other/planned': ['high']})
        parent_plan = 'PLAN-1'

        def pad_item(c, *args):
            row = type(self).pad_item(self, c, *args)
            if args[1] == 'show':
                if args[2] == 'TASK-123':
                    row['parent_ref'] = 'TASK-456'
                elif args[2] == 'TASK-456':
                    row['parent_ref'] = parent_plan
                elif args[2] == 'PLAN-2':
                    row['fields']['status'] = 'active'
            return row

        def reparent(*_):
            nonlocal parent_plan
            parent_plan = 'PLAN-2'
            return 'task-123-test'

        with (patch.object(self, 'pad_item', side_effect=pad_item),
              patch.object(self, 'orca', side_effect=self._native_logged_start)):
            with self.assertRaisesRegex(ValueError, 'task reparented during launch; retry'):
                self.launch(preparation=reparent)
            self.assertEqual(path.read_bytes(), seed)
            self.assertEqual(self.created, 0)
            parent_plan = 'PLAN-1'
            receipt = self.launch()

        self.assertEqual(receipt['phase'], 'STARTED')
        with path.open('rb') as records:
            self.assertEqual(lanelog.fold(records).request['argv'][1:5],
                             ['--model', 'provider/model', '--thinking', 'medium'])
        self.assertEqual(self.created, 1)

    def test_legacy_launch_rechecks_final_report_age_after_ready_shell_checks(self):
        clock = 1000
        expires = clock + self.c['quota']['max_age_seconds']
        initial = self.s | {'quota': self.s['quota'] | {'fetched_at': clock - 10}}
        final = self.s | {'quota': self.s['quota'] | {'fetched_at': clock}}
        original = self.orca

        def launch_at(dispatch_at):
            def collect_snapshot(_c, *, quota_timestamps=False, admission_only=False):
                self.assertEqual(clock, 1000)
                return final if quota_timestamps else initial

            def native(c, *args):
                nonlocal clock
                if args[:2] == ('orchestration', 'run-current'):
                    clock = dispatch_at
                return original(c, *args)

            with (patch.object(launcher.time, 'time', side_effect=lambda: clock),
                  patch.object(self, 'orca', side_effect=native)):
                return self.launch(snapshots=collect_snapshot)

        with self.assertRaisesRegex(ValueError, 'launch withheld: provider usage unavailable or stale'):
            launch_at(expires + 1)
        self.assertEqual((self.sent, self.created), ([], 0))
        self.assertEqual(state.read(self.c, 'launch-preparations')[self.slot]['safe_state'],
                         'no-builder-input-sent')
        self.assertEqual(snapshot.pending_dispatches(self.c), {})
        clock = 1000
        self.assertEqual(launch_at(expires)['terminal'], 'old-shell')
        self.assertEqual(self.sent, ['old-shell'])

    def test_log_launch_rechecks_final_report_age_after_native_reads(self):
        path = self._log_mode()
        seed = path.read_bytes()
        clock = 1000
        expires = clock + self.c['quota']['max_age_seconds']
        initial = self.s | {'quota': self.s['quota'] | {'fetched_at': clock - 10}}
        final = self.s | {'quota': self.s['quota'] | {'fetched_at': clock}}

        def launch_at(dispatch_at):
            def collect_snapshot(_c, *, quota_timestamps=False, admission_only=False):
                self.assertEqual(clock, 1000)
                return final if quota_timestamps else initial

            def check_inventory(_c):
                nonlocal clock
                if gathers.call_count == 2:
                    clock = dispatch_at
                return self.s['inventory']

            with (patch.object(launcher.time, 'time', side_effect=lambda: clock),
                  patch.object(self, 'collect_native', side_effect=check_inventory) as gathers,
                  patch.object(self, 'orca', side_effect=self._native_logged_start)):
                return self.launch(snapshots=collect_snapshot)

        with self.assertRaisesRegex(ValueError, 'launch withheld: provider usage unavailable or stale'):
            launch_at(expires + 1)
        self.assertEqual(path.read_bytes(), seed)
        self.assertEqual(self.created, 0)
        clock = 1000
        self.assertEqual(launch_at(expires)['phase'], 'STARTED')
        self.assertEqual(self.created, 1)

    def test_log_launch_fences_same_ref_before_preparation_through_startup(self):
        self._log_mode()
        other = Path(self.directory.name).resolve() / 'other'
        other.mkdir()
        (other / 'RULES.md').write_text('rules')
        subprocess.run(['git', 'init', str(other)], check=True, capture_output=True)
        self.c['builder']['slots'].append(str(other))
        self.s['inventory']['worktrees'].append({'path': str(other), 'id': 'other-tree'})
        self._log_mode(str(other))
        self.c['hooks']['before_launch'] = ['before-launch']
        preflight, resume = Event(), Event()
        hooks = []
        resolve_model = launcher.resolve_model
        observe_startup = launcher._observe_startup

        def resolve(c, ref, **kwargs):
            if ref == 'TASK-123' and not preflight.is_set():
                preflight.set()
                self.assertTrue(resume.wait(10), 'concurrent launch did not finish')
            return resolve_model(c, ref, **kwargs)

        def command(argv, cwd, **kwargs):
            if argv == ['before-launch']:
                hooks.append(cwd)
            return type(self).command(self, argv, cwd, **kwargs)

        def native(c, *args):
            if args[:4] == ('terminal', 'create', '--worktree', 'id:other-tree'):
                return self._native_logged_start(c, *args, slot=str(other), tree='other-tree', ref='TASK-456')
            return self._native_logged_start(c, *args)

        def assert_duplicate_refused():
            with self.assertRaisesRegex(state.LauncherBusy, 'log-mode launch for TASK-123 is already in progress'):
                launcher.launch(self.c, 'TASK-123', str(other))

        def observe(fold, slot, session_dir):
            if slot == self.slot:
                assert_duplicate_refused()
            return observe_startup(fold, slot, session_dir)

        with (patch.object(launcher, 'resolve_model', side_effect=resolve),
              patch.object(launcher, '_observe_startup', side_effect=observe),
              patch.object(self, 'command', side_effect=command),
              patch.object(self, 'orca', side_effect=native),
              ThreadPoolExecutor(max_workers=1) as pool):
            first = pool.submit(self.launch, lambda _c, **_: self.s,
                                preparation=lambda c, ref, item, slot: ref.lower())
            try:
                self.assertTrue(preflight.wait(10), 'first launch did not reach preflight')
                assert_duplicate_refused()
                self.assertEqual(hooks, [])
                second = launcher.launch(self.c, 'TASK-456', str(other))
                self.assertEqual(second['phase'], 'STARTED')
                self.assertEqual(hooks, [str(other)])
            finally:
                resume.set()
            self.assertEqual(first.result(timeout=10)['phase'], 'STARTED')
        self.assertEqual(hooks, [str(other), self.slot])
        self.assertEqual(self.created, 2)
        with self.assertRaisesRegex(ValueError, 'TASK-123 already assigned'):
            launcher.launch(self.c, 'TASK-123')

    def test_log_launch_refuses_wrong_or_missing_caller_before_mutation(self):
        path = self._log_mode()
        seed = path.read_bytes()

        def prepare(*args):
            self.fail('non-Main launch reached branch preparation')

        for caller, automatic in (('builder', False), ('builder', True), (None, False)):
            with self.subTest(caller=caller, automatic=automatic), patch.dict(os.environ):
                if caller is None:
                    os.environ.pop('ORCA_TERMINAL_HANDLE', None)
                else:
                    os.environ['ORCA_TERMINAL_HANDLE'] = caller
                with self.assertRaisesRegex(ValueError, 'log-mode launch requires the configured Main terminal'):
                    self.launch(automatic=automatic, preparation=prepare)
                self.assertEqual(self.calls, [])
                self.assertEqual(path.read_bytes(), seed)

    def test_log_launch_does_not_reserve_if_repository_identity_disappears_or_changes(self):
        path = self._log_mode()
        seed = path.read_bytes()
        self.c['disk'] = {'path': self.slot, 'min_free_gb': 0}
        repo = {'id': 1234, 'url': 'https://api.github.com/repos/owner/project',
                'full_name': 'owner/project'}
        collect = snapshot.collect
        with (patch.dict(os.environ, {'GH_TOKEN': 'test-token', 'GH_HOST': 'github.com'}),
              patch.object(snapshot.quota, 'collect', return_value=self.s['quota']),
              patch.object(snapshot.github, 'collect', side_effect=AssertionError('full GitHub inventory'))):
            for before, after, reason in (
                ({}, repo, 'repository ID unavailable'),
                (repo, {}, 'repository identity changed'),
                (repo, repo | {'id': 5678}, 'repository identity changed'),
            ):
                with (self.subTest(before=before, after=after),
                      patch.object(snapshot, 'gh', side_effect=[before, after]) as lookup):
                    with self.assertRaisesRegex(ValueError, reason):
                        self.launch(snapshots=collect)
                    self.assertEqual(lookup.call_count, 2 if before else 1)
                    self.assertEqual(path.read_bytes(), seed)
                    self.assertEqual(self.created, 0)
                    self.assertEqual(self.sent, [])

    def test_log_launch_correlates_create_to_the_worktree(self):
        self._log_mode()
        self.s['inventory']['builders'] = []
        with patch.object(self, 'orca', side_effect=self._native_logged_start):
            receipt = self.launch()
        self.assertEqual(self.created, 1)
        self.assertEqual(receipt['terminal'], 'new-terminal')
        self.assertEqual(receipt['terminal_incarnation_id'], 'created')

    def _launch_log_cli(self, ref='TASK-123', slot=None, *, github=None, check_origin=False):
        stdout, stderr = io.StringIO(), io.StringIO()
        self.s['quota']['fetched_at'] = time.time()
        argv = ['fleet', 'launch', ref, '--slot', slot or self.slot]
        with (redirect_stdout(stdout), redirect_stderr(stderr),
              patch.object(sys, 'argv', argv), patch.object(config, 'load', return_value=self.c),
              patch.object(snapshot, 'collect', return_value=self.s),
              patch.object(launcher, 'orca', side_effect=self._native_logged_start),
              patch.object(health, 'orca', side_effect=self._native_logged_start),
              patch.object(health, 'collect', side_effect=self.collect_native),
              patch.object(health, 'coordinator', return_value=self.main_liveness),
              patch.object(dispatcher, 'status_policy', return_value=dispatcher.config.STATUS_DEFAULTS),
              patch.object(dispatcher, 'pad', side_effect=self.pad_item),
              patch.object(launcher, 'gh', side_effect=github, return_value=[]),
              patch.object(launcher, '_check_launch_origin',
                           wraps=launcher._check_launch_origin if check_origin else None),
              patch.object(service_env, 'run', side_effect=self.reset_probe)):
            code = cli.main()
        return code, stdout.getvalue(), stderr.getvalue()

    def test_log_back_to_back_launches_wait_for_previous_builder_thread_open(self):
        self._back_to_back_launches(late=False)

    def test_log_reservation_withholds_on_late_thread_open_contention(self):
        self._back_to_back_launches(late=True)

    def test_log_admission_withholds_when_successful_retry_finishes_at_deadline(self):
        self._back_to_back_launches(late=False, expired_retry=True)

    def _back_to_back_launches(self, *, late, expired_retry=False):
        self._log_mode()
        other = Path(self.directory.name).resolve() / 'other'
        other.mkdir()
        (other / 'RULES.md').write_text('rules')
        self.c['builder']['slots'].append(str(other))
        self.s['inventory']['worktrees'].append({'path': str(other), 'id': 'other-tree'})
        self.s['inventory']['builders'] = []
        other_journal = self._log_mode(str(other))
        initial = other_journal.read_bytes()

        def native(c, *args):
            if args[:4] == ('terminal', 'create', '--worktree', 'id:other-tree'):
                return type(self)._native_logged_start(
                    self, c, *args, slot=str(other), tree='other-tree', ref='TASK-456')
            return type(self)._native_logged_start(self, c, *args)

        holding, release = Event(), Event()

        def pad_write(*_):
            holding.set()
            self.assertTrue(release.wait(5), 'thread open never released')

        def open_thread():
            args = Namespace(thread_command='open', ref='TASK-123')
            with lane_threads._attempt(self.c, args, self.slot, 'new-terminal') as (_, lane, attempt, save):
                lane_threads._open(self.c, lane, self.slot, attempt, save)

        with (patch.object(self, '_native_logged_start', side_effect=native),
              patch.object(launcher, '_prepare_branch', return_value=('task-123-test', ([], 0), None, None)),
              patch.object(launcher, '_check_prepared_ordinary_checkout'),
              patch.object(lane_threads, 'run', return_value='task-123-test'),
              patch.object(lane_threads.threads, 'pad', side_effect=pad_write),
              ThreadPoolExecutor(max_workers=1) as pool):
            code, out, err = self._launch_log_cli()
            self.assertEqual(code, 0, err)
            first = json.loads(out)
            self.s['inventory']['panes'].append({
                'path': self.slot, 'terminal': first['terminal'],
                'incarnation_id': first['terminal_incarnation_id'],
            })
            opened = None

            def start_open():
                nonlocal opened
                opened = pool.submit(open_thread)
                self.assertTrue(holding.wait(5), 'thread open did not reach Pad under the lease')

            def collect(_):
                if late and collect_mock.call_count == 2:
                    start_open()
                return self.s['inventory']

            try:
                if not late:
                    start_open()

                def release_during_retry(_):
                    with self.assertRaisesRegex(state.LauncherBusy, rf'pid {os.getpid()} \(thread open\)'):
                        with state.read_slot_lock(self.c, self.slot):
                            self.fail('shared read bypassed the thread-open lease')
                    with state.lock(self.c, 'lane-admission', track_holder=False):
                        release.set()
                        opened.result(timeout=5)

                stock_admission = launcher._lane_admission
                elapsed = 0.0

                def scan(*args, **kwargs):
                    nonlocal elapsed
                    if expired_retry and release.is_set() and elapsed < launcher._LANE_ADMISSION_WAIT:
                        folds = stock_admission(*args, **kwargs)
                        elapsed = launcher._LANE_ADMISSION_WAIT
                        return folds
                    return stock_admission(*args, **kwargs)

                def sleep(delay):
                    nonlocal elapsed
                    release_during_retry(delay)
                    elapsed += delay

                with (patch.object(launcher, 'time', wraps=launcher.time) as clock,
                      patch.object(launcher, '_lane_admission', side_effect=scan),
                      patch.object(self, 'collect_native', side_effect=collect) as collect_mock):
                    clock.sleep.side_effect = sleep
                    if expired_retry:
                        clock.monotonic.side_effect = lambda: elapsed
                    code, out, err = self._launch_log_cli('TASK-456', str(other))
                if late or expired_retry:
                    self.assertEqual(code, 4, err)
                    self.assertIn(f'slot {self.slot} busy: recorded holder: pid {os.getpid()} (thread open)', err)
                    self.assertEqual(other_journal.read_bytes(), initial)
                    if expired_retry:
                        collect_mock.assert_not_called()
                else:
                    self.assertEqual(code, 0, err)
                    self.assertEqual(json.loads(out)['phase'], 'STARTED')
            finally:
                release.set()
        self.assertEqual(self.created, 1 if late or expired_retry else 2)

    def test_log_launch_withholds_when_an_untracked_slot_lease_stays_busy(self):
        journal = self._log_mode()
        initial = journal.read_bytes()
        with (state.read_slot_lock(self.c, self.slot),
              patch.object(launcher, '_LANE_ADMISSION_WAIT', 0.02)):
            code, _, err = self._launch_log_cli()
        self.assertEqual(code, 4)
        self.assertIn(f'slot {self.slot} busy: terminal or lane journal lease in use', err)
        self.assertEqual(journal.read_bytes(), initial)
        self.assertEqual(self.created, 0)

    def test_log_no_switch_launch_refuses_hidden_tracked_submodule_changes(self):
        journal = self._log_mode()
        seed = journal.read_bytes()
        self.s['inventory']['builders'] = []
        slot = Path(self.slot)
        vendor = slot / 'vendor'
        source = slot.parent / 'source'
        branch = 'task-123-test'

        def git(*args):
            return launcher.run(['git', *args], self.slot).strip()

        def commit(*args):
            git('-c', 'user.name=Fleet tests', '-c', 'user.email=test@example.invalid',
                *args, 'commit', '-m', 'fixture')

        git('switch', '-c', branch)
        git('add', 'RULES.md')
        commit()
        git('clone', '--local', self.slot, str(source))
        git('-c', 'protocol.file.allow=always', 'submodule', 'add', str(source), 'vendor')
        git('config', '-f', '.gitmodules', 'submodule.vendor.ignore', 'dirty')
        git('add', '.gitmodules')
        commit()
        recorded = git('rev-parse', 'HEAD:vendor')
        git('-C', 'vendor', 'checkout', '--detach', recorded)
        (vendor / 'RULES.md').write_text('different commit')
        git('-C', 'vendor', 'add', 'RULES.md')
        commit('-C', 'vendor')
        moved = git('-C', 'vendor', 'rev-parse', 'HEAD')
        git('config', 'submodule.vendor.ignore', 'all')

        def assert_refused(reason='slot has uncommitted tracked work'):
            code, _, error = self._launch_log_cli()
            self.assertEqual(code, 2, error)
            self.assertIn(reason, error)
            self.assertEqual(git('branch', '--show-current'), branch)
            self.assertEqual(git('rev-parse', ':vendor'), recorded)
            self.assertEqual(journal.read_bytes(), seed)
            self.assertEqual((self.sent, self.created), ([], 0))

        assert_refused()
        self.assertEqual(git('-C', 'vendor', 'rev-parse', 'HEAD'), moved)

        git('-C', 'vendor', 'checkout', '--detach', recorded)
        git('config', '--unset', 'submodule.vendor.ignore')
        sub_file = vendor / 'RULES.md'
        sub_file.write_text('unstaged')
        assert_refused()
        self.assertEqual(sub_file.read_text(), 'unstaged')
        git('-C', 'vendor', 'add', 'RULES.md')
        assert_refused()
        self.assertEqual(git('-C', 'vendor', 'show', ':RULES.md'), 'unstaged')

        git('-C', 'vendor', 'restore', '--staged', '--worktree', 'RULES.md')
        for flag in ('assume-unchanged', 'skip-worktree'):
            with self.subTest(flag=flag):
                git('-C', 'vendor', 'update-index', '--' + flag, 'RULES.md')
                sub_file.write_text('hidden tracked edit')
                assert_refused('cannot prove tracked cleanliness')
                self.assertEqual(sub_file.read_text(), 'hidden tracked edit')
            git('-C', 'vendor', 'update-index', '--no-' + flag, 'RULES.md')
            git('-C', 'vendor', 'restore', '--worktree', 'RULES.md')

        nested = 'nested vendor'
        git('-C', 'vendor', '-c', 'protocol.file.allow=always', 'submodule', 'add',
            '--name', 'nested', str(source), nested)
        git('-C', 'vendor', 'config', '-f', '.gitmodules', 'submodule.nested.ignore', 'all')
        git('-C', 'vendor', 'add', '.gitmodules')
        commit('-C', 'vendor')
        git('add', 'vendor')
        commit()
        recorded = git('rev-parse', 'HEAD:vendor')
        nested_path = vendor / nested
        nested_head = git('-C', str(nested_path), 'rev-parse', 'HEAD')
        (nested_path / 'RULES.md').write_text('nested commit')
        git('-C', str(nested_path), 'add', 'RULES.md')
        commit('-C', str(nested_path))
        nested_moved = git('-C', str(nested_path), 'rev-parse', 'HEAD')
        with self.subTest(nested_commit=nested_moved):
            assert_refused()
            self.assertEqual(git('-C', str(nested_path), 'rev-parse', 'HEAD'), nested_moved)
        git('-C', str(nested_path), 'checkout', '--detach', nested_head)

        user_file = nested_path / 'local notes'
        user_file.write_text('keep me')
        git('branch', 'main')
        git('clone', '--bare', '--single-branch', '--branch', 'main', self.slot, str(slot.parent / 'origin.git'))
        git('remote', 'add', 'origin', str(slot.parent / 'origin.git'))
        code, output, error = self._launch_log_cli()
        self.assertEqual(code, 0, error)
        self.assertEqual(json.loads(output)['branch'], branch)
        self.assertEqual(git('-C', 'vendor', 'rev-parse', 'HEAD'), recorded)
        self.assertEqual(user_file.read_text(), 'keep me')
        self.assertEqual(lanelog.read_snapshot(self.c, self.slot).phase, 'STARTED')

    def _log_branch_origin(self):
        journal = self._log_mode()
        self.s['inventory']['builders'] = []
        remote = str(Path(self.slot).parent / 'origin.git')

        def git(*args):
            return launcher.run(['git', '-c', 'user.name=Fleet tests',
                                 '-c', 'user.email=test@example.invalid', *args], self.slot).strip()

        git('switch', '-c', 'main')
        git('add', 'RULES.md')
        git('commit', '-m', 'main')
        git('clone', '--bare', self.slot, remote)
        git('remote', 'add', 'origin', remote)
        return git, journal, remote

    def _launch_with_delayed_journal(self, delay):
        _, lane_log, _ = self._log_branch_origin()
        self.c['_path'] = str(Path(self.slot).parent / 'scratch fleet.yml')
        self.slot_header = None
        clock = 0.0

        def create(c, *args):
            reply = type(self)._native_logged_start(self, c, *args)
            if args[:2] == ('terminal', 'create'):
                with lane_log.open('rb') as records:
                    lane = lanelog.fold(records)
                journal, = Path(lane.request['journal_dir']).glob('*.jsonl')
                self.slot_header = journal, journal.read_bytes()
                if delay != 0:
                    journal.unlink()
            return reply

        def sleep(seconds):
            nonlocal clock
            clock += seconds
            if delay is not None and clock >= delay:
                journal, contents = self.slot_header
                if not journal.exists():
                    journal.write_bytes(contents)

        fake_time = SimpleNamespace(monotonic=lambda: clock, sleep=sleep, time=time.time, time_ns=time.time_ns)
        with (patch.object(launcher, 'time', fake_time),
              patch.object(self, '_native_logged_start', side_effect=create)):
            code, out, err = self._launch_log_cli()

        return code, out, err, clock

    def test_log_launch_observes_ready_header_without_sleeping(self):
        code, out, err, clock = self._launch_with_delayed_journal(0)
        self.assertEqual((code, clock), (0, 0), err)
        self.assertEqual(json.loads(out)['phase'], 'STARTED')

    def test_log_launch_observes_header_after_twenty_seconds(self):
        code, out, err, clock = self._launch_with_delayed_journal(26)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)['phase'], 'STARTED')
        self.assertGreaterEqual(clock, 26)
        self.assertLess(clock, 27)

    def test_log_launch_without_header_expires_at_sixty_seconds(self):
        code, _, err, clock = self._launch_with_delayed_journal(None)
        self.assertEqual(code, 2, err)
        self.assertIn('accepted but startup unconfirmed: no complete startup journal header', err)
        self.assertIn('do not retry', err)
        self.assertEqual(lanelog.read_snapshot(self.c, self.slot).phase, 'UNCONFIRMED')
        self.assertEqual(clock, 60)

    def test_log_launch_prints_a_reconcile_command_that_starts_the_accepted_lane(self):
        code, _, err, _ = self._launch_with_delayed_journal(None)
        lane = lanelog.read_snapshot(self.c, self.slot)
        self.assertEqual(code, 2, err)
        journal, contents = self.slot_header
        journal.write_bytes(contents)
        pane = {'terminal': lane.terminal, 'incarnation_id': lane.incarnation, 'path': self.slot}
        inventory = {**self.s['inventory'], 'panes': [pane]}
        terminal = {'handle': lane.terminal, 'incarnationId': lane.incarnation, 'worktreeId': 'tree',
                    'worktreePath': self.slot, 'tabId': 'tab', 'leafId': 'leaf',
                    'connected': True, 'writable': True}
        commands = [line for line in err.splitlines() if line.startswith('fleet --config ')]
        self.assertEqual(len(commands), 1, err)
        command, = commands
        argv = shlex.split(command)
        self.assertEqual(argv, ['fleet', '--config', self.c['_path'], 'reconcile',
                                '--slot', self.slot, '--launch', lane.launch_id, '--seq', '5'])
        out = io.StringIO()
        with (redirect_stdout(out), patch.object(sys, 'argv', argv),
              patch.object(config, 'load', return_value=self.c) as load,
              patch.object(health, 'collect', return_value=inventory),
              patch.object(lane_retirement, 'orca', return_value={'terminal': terminal}),
              patch.object(lane_reconcile, '_foreground', return_value={
                  'pid': 24, 'start': '12', 'boot_id': 'boot', 'tty': '7', 'pgrp': '24'})):
            self.assertEqual(cli.main(), 0)
        load.assert_called_once_with(self.c['_path'])
        self.assertEqual(json.loads(out.getvalue())['phase'], 'STARTED')
        self.assertEqual(lanelog.read_snapshot(self.c, self.slot).phase, 'STARTED')
        self.assertEqual(self.created, 1)

    def test_log_launch_refuses_unowned_published_branch_before_checkout_or_dispatch(self):
        git, journal, _ = self._log_branch_origin()
        seed = journal.read_bytes()
        branch = 'task-123-test'
        suffix = branch + '-2'
        main = git('rev-parse', 'HEAD')
        git('config', 'remote.origin.fetch', '+refs/heads/main:refs/remotes/origin/main')
        user_file = Path(self.slot) / 'local notes'
        user_file.write_bytes(b'preserve\x00me')

        def assert_refused(reason, *, github=None, check_origin=False):
            head = git('symbolic-ref', 'HEAD')
            local = git('for-each-ref', '--format=%(refname) %(objectname)', 'refs/heads/')
            published = git('ls-remote', '--heads', 'origin')
            code, _, error = self._launch_log_cli(github=github, check_origin=check_origin)
            self.assertEqual(code, 2, error)
            self.assertIn(reason, error)
            self.assertEqual(git('symbolic-ref', 'HEAD'), head)
            self.assertEqual(git('for-each-ref', '--format=%(refname) %(objectname)', 'refs/heads/'), local)
            self.assertEqual(git('ls-remote', '--heads', 'origin'), published)
            self.assertEqual(user_file.read_bytes(), b'preserve\x00me')
            self.assertEqual(journal.read_bytes(), seed)
            self.assertEqual((self.sent, self.created), ([], 0))

        assert_refused('requires a canonical GitHub fetch URL', check_origin=True)
        git('push', 'origin', f'main:refs/heads/{branch}', f'main:refs/heads/{suffix}')
        self.assertEqual(git('for-each-ref', 'refs/remotes/origin/' + branch), '')
        with self.subTest(case='remote-only, omitted by fetch'):
            assert_refused(f'{branch} already exists on origin')
        def historical_merge(c, *args):
            return [{'number': 1, 'headRefOid': main}] if args[args.index('--head') + 1] == branch else []

        with self.subTest(case='published suffix after exact merged head'):
            assert_refused(f'{suffix} already exists on origin', github=historical_merge)
        git('switch', '-c', branch)
        with self.subTest(case='current published branch at main'):
            assert_refused(f'{branch} already exists on origin')
        git('switch', 'main')
        with self.subTest(case='published branch with matching local and remote tips'):
            assert_refused(f'{branch} already exists on origin')
        git('switch', '-c', 'fixture-source')
        git('commit', '--allow-empty', '-m', 'published task commit')
        published = git('rev-parse', 'HEAD')
        git('push', 'origin', f'HEAD:refs/heads/{branch}')
        git('switch', 'main')
        with self.subTest(case='remote has newer work than the historical merge'):
            assert_refused(f'{branch} already exists on origin', github=historical_merge)
        git('switch', branch)
        git('commit', '--allow-empty', '-m', 'different local task commit')
        git('switch', 'main')
        with self.subTest(case='local branch diverges'):
            assert_refused(f'{branch} already exists on origin')
        git('switch', branch)
        with self.subTest(case='current published branch with local work'):
            assert_refused(f'{branch} already exists on origin')
        def recorded_merges(c, *args):
            tip = {branch: published, suffix: main}.get(args[args.index('--head') + 1])
            return [{'number': 1, 'headRefOid': tip}] if tip else []

        with self.subTest(case='current historical merged branch'):
            assert_refused(f'{branch} was already merged', github=recorded_merges)
        git('switch', 'main')
        code, output, error = self._launch_log_cli(github=recorded_merges)
        self.assertEqual(code, 0, error)
        self.assertEqual(json.loads(output)['branch'], branch + '-3')
        self.assertEqual(git('rev-parse', 'HEAD'), git('rev-parse', 'main'))
        self.assertEqual(lanelog.read_snapshot(self.c, self.slot).request['base_head'], main)

    def test_log_launch_reuses_only_an_unpublished_main_tip(self):
        git, journal, remote = self._log_branch_origin()
        seed = journal.read_bytes()
        branch = 'task-123-test'
        main = git('rev-parse', 'HEAD')
        git('switch', '-c', branch)
        git('commit', '--allow-empty', '-m', 'unpublished task commit')
        wip = git('rev-parse', 'HEAD')

        def assert_refused(reason):
            before = (git('symbolic-ref', 'HEAD'), git('rev-parse', branch))
            code, _, error = self._launch_log_cli()
            self.assertEqual(code, 2, error)
            self.assertIn(reason, error)
            self.assertEqual((git('symbolic-ref', 'HEAD'), git('rev-parse', branch)), before)
            self.assertEqual(journal.read_bytes(), seed)
            self.assertEqual((self.sent, self.created), ([], 0))

        assert_refused('current branch has unpushed work; push a backup, then launch again:\n'
                       f'git -C {self.slot} push origin {wip}:refs/heads/backup/{branch}-{wip[:10]}')
        git('switch', 'main')
        assert_refused('is not at live origin main')
        self.assertEqual(git('rev-parse', branch), wip)
        git('switch', '-c', branch + '-prepared', main)
        git('remote', 'set-url', 'origin', remote + '.missing')
        assert_refused('cannot verify exact origin heads')
        git('remote', 'set-url', 'origin', remote)
        run = launcher.run

        def malformed(argv, *args, **kwargs):
            if argv[:2] == ['git', 'ls-remote']:
                return f'{main}\trefs/heads/main\ninvalid row\n'
            return run(argv, *args, **kwargs)

        with patch.object(launcher, 'run', side_effect=malformed):
            assert_refused('cannot verify exact origin heads')
        code, output, error = self._launch_log_cli()
        self.assertEqual(code, 0, error)
        self.assertEqual(json.loads(output)['branch'], branch + '-prepared')
        self.assertEqual(git('rev-parse', 'HEAD'), main)
        self.assertEqual(git('rev-parse', branch), wip)

    def test_log_launch_does_not_take_an_unpublished_branch_checked_out_elsewhere(self):
        git, journal, _ = self._log_branch_origin()
        seed = journal.read_bytes()
        branch = 'task-123-test'
        git('branch', branch)
        main = git('rev-parse', 'HEAD')
        slot = Path(self.slot)
        link_scratch_git_directory(slot, slot.parent)
        # Simulate the primary checkout owning the candidate, without adding a worktree.
        (slot.parent / 'common.git/HEAD').write_text(f'ref: refs/heads/{branch}\n')

        code, _, error = self._launch_log_cli()
        self.assertEqual(code, 2, error)
        self.assertIn('task branch is checked out in another worktree', error)
        self.assertEqual(git('symbolic-ref', 'HEAD'), 'refs/heads/main')
        self.assertEqual(git('rev-parse', branch), main)
        self.assertEqual(journal.read_bytes(), seed)
        self.assertEqual((self.sent, self.created), ([], 0))

        (slot.parent / 'common.git/HEAD').write_text(main + '\n')
        code, output, error = self._launch_log_cli()
        self.assertEqual(code, 0, error)
        self.assertEqual(json.loads(output)['branch'], branch)
        self.assertEqual(git('rev-parse', 'HEAD'), main)

    def test_log_launch_checks_reused_tip_after_a_successful_checkout_hook(self):
        git, journal, _ = self._log_branch_origin()
        seed = journal.read_bytes()
        branch = 'task-123-test'
        main = git('rev-parse', 'HEAD')
        git('branch', branch)
        hook = Path(self.slot) / '.git/hooks/post-checkout'
        hook.write_text('#!/bin/sh\nexec git -c user.name=Fixture -c user.email=fixture@example.invalid '
                        'commit --quiet --allow-empty -m "hook changes the branch tip"\n')
        hook.chmod(0o755)
        code, _, error = self._launch_log_cli()
        self.assertEqual(code, 2, error)
        self.assertIn(f'task branch {branch} changed during checkout', error)
        self.assertEqual(git('branch', '--show-current'), branch)
        self.assertEqual(git('rev-parse', 'HEAD^'), main)
        self.assertEqual(git('status', '--porcelain'), '')
        self.assertEqual(journal.read_bytes(), seed)
        self.assertEqual((self.sent, self.created), ([], 0))

    def test_log_launch_checks_fresh_tip_after_a_successful_checkout_hook(self):
        git, journal, _ = self._log_branch_origin()
        seed = journal.read_bytes()
        branch = 'task-123-test'
        main = git('rev-parse', 'HEAD')
        published = git('ls-remote', '--heads', 'origin')
        slot = Path(self.slot)
        user_file = slot / 'local notes'
        user_file.write_bytes(b'preserve\x00me')
        hook = slot / '.git/hooks/post-checkout'
        hook.write_text('#!/bin/sh\nexec git -c user.name=Fixture -c user.email=fixture@example.invalid '
                        'commit --quiet --allow-empty -m "hook changes the new branch tip"\n')
        hook.chmod(0o755)

        code, _, error = self._launch_log_cli()
        self.assertEqual(code, 2, error)
        self.assertIn(f'task branch {branch} changed during checkout', error)
        self.assertEqual(git('branch', '--show-current'), branch)
        self.assertEqual(git('rev-parse', 'HEAD^'), main)
        self.assertEqual(git('log', '-1', '--format=%s'), 'hook changes the new branch tip')
        self.assertEqual(git('status', '--porcelain', '--untracked-files=no'), '')
        self.assertEqual(user_file.read_bytes(), b'preserve\x00me')
        self.assertEqual(git('ls-remote', '--heads', 'origin'), published)
        self.assertEqual(journal.read_bytes(), seed)
        self.assertEqual((self.sent, self.created), ([], 0))

    def test_log_launch_cli_revalidates_ordinary_checkout_before_dispatch(self):
        journal = self._log_mode()
        seed = journal.read_bytes()
        self.s['inventory']['builders'] = []
        slot = Path(self.slot)
        remote = slot.parent / 'origin.git'
        rules = slot / 'RULES.md'

        def git(*args):
            return launcher.run(['git', *args], self.slot).strip()

        git('switch', '-c', 'main')
        git('add', 'RULES.md')
        git('-c', 'user.name=Fleet tests', '-c', 'user.email=test@example.invalid',
            'commit', '-m', 'base')
        git('clone', '--bare', self.slot, str(remote))
        git('remote', 'add', 'origin', str(remote))
        user_file = slot / 'local notes'
        user_file.write_bytes(b'preserve\x00me')
        branch = 'task-123-test'
        hook = slot / '.git/hooks/post-checkout'
        hook.write_text('#!/bin/sh\nprintf staged > RULES.md\ngit add RULES.md\nprintf unstaged > RULES.md\n')
        hook.chmod(0o755)
        code, _, error = self._launch_log_cli()
        self.assertEqual(code, 2, error)
        self.assertIn('slot has uncommitted tracked work', error)
        self.assertEqual(git('branch', '--show-current'), branch)
        self.assertEqual(git('show', ':RULES.md'), 'staged')
        self.assertEqual(rules.read_text(), 'unstaged')
        self.assertEqual(journal.read_bytes(), seed)
        self.assertEqual((self.sent, self.created), ([], 0))

        hook.unlink()
        git('restore', '--staged', '--worktree', 'RULES.md')
        git('switch', 'main')
        hook.write_text('#!/bin/sh\nset -e\ngit update-index --assume-unchanged RULES.md\nprintf hidden > RULES.md\n')
        hook.chmod(0o755)
        code, _, error = self._launch_log_cli()
        self.assertEqual(code, 2, error)
        self.assertIn('cannot prove tracked cleanliness', error)
        self.assertEqual(git('branch', '--show-current'), branch)
        self.assertEqual(rules.read_text(), 'hidden')
        self.assertEqual(git('status', '--porcelain', '--untracked-files=no'), '')
        self.assertEqual(journal.read_bytes(), seed)
        self.assertEqual((self.sent, self.created), ([], 0))
        hook.unlink()
        git('update-index', '--no-assume-unchanged', 'RULES.md')
        git('restore', '--worktree', 'RULES.md')
        for flag in ('assume-unchanged', 'skip-worktree'):
            with self.subTest(flag=flag):
                git('update-index', '--' + flag, 'RULES.md')
                rules.write_text('hidden')
                self.assertEqual(git('status', '--porcelain', '--untracked-files=no'), '')
                code, _, error = self._launch_log_cli()
                self.assertEqual(code, 2, error)
                self.assertIn('cannot prove tracked cleanliness', error)
                self.assertEqual(git('branch', '--show-current'), branch)
                self.assertEqual(rules.read_text(), 'hidden')
                self.assertEqual(git('status', '--porcelain', '--untracked-files=no'), '')
                self.assertEqual(journal.read_bytes(), seed)
                self.assertEqual((self.sent, self.created), ([], 0))
                git('update-index', '--no-' + flag, 'RULES.md')
                git('restore', '--worktree', 'RULES.md')
        admin = link_scratch_git_directory(slot, slot.parent)
        backlink = admin / 'gitdir'
        backlink.write_text(str(slot.parent / 'sibling' / '.git') + '\n')
        index = (admin / 'index').read_bytes()

        code, _, error = self._launch_log_cli()
        self.assertEqual(code, 2, error)
        self.assertIn('backlink does not name this lane', error)
        self.assertEqual((admin / 'index').read_bytes(), index)
        self.assertEqual(git('branch', '--show-current'), branch)
        self.assertEqual(journal.read_bytes(), seed)
        self.assertEqual((self.sent, self.created), ([], 0))

        backlink.write_text(str(slot / '.git') + '\n')
        # The synthetic common directory has no primary checkout.
        (slot.parent / 'common.git/HEAD').write_text(git('rev-parse', 'HEAD') + '\n')
        git('switch', 'main')
        code, output, error = self._launch_log_cli()
        self.assertEqual(code, 0, error)
        self.assertEqual(json.loads(output)['branch'], branch)
        self.assertEqual(git('branch', '--show-current'), branch)
        self.assertEqual(lanelog.read_snapshot(self.c, self.slot).phase, 'STARTED')
        self.assertEqual((self.sent, self.created), ([], 1))
        self.assertEqual(user_file.read_bytes(), b'preserve\x00me')

    def test_log_launch_never_recreates_on_lost_malformed_or_wrong_worktree_reply(self):
        path = self._log_mode()
        seed = path.read_bytes()
        original = self.orca
        replies = (CommandError('lost reply'),
                   {'terminal': {'handle': 'new-terminal', 'worktreeId': 'tree'}},
                   {'terminal': {'handle': 'new-terminal', 'incarnationId': 'new', 'worktreeId': 'wrong-tree'}})
        for bad in replies:
            with self.subTest(reply=bad):
                path.write_bytes(seed)
                self.created = 0

                def dispatch(c, *args):
                    result = original(c, *args)
                    if args[:2] == ('terminal', 'create'):
                        if isinstance(bad, Exception):
                            raise bad
                        return bad
                    return result

                with patch.object(self, 'orca', side_effect=dispatch):
                    with self.assertRaisesRegex(ValueError, 'do not retry'):
                        self.launch()
                    with self.assertRaisesRegex(ValueError, 'DISPATCHING'):
                        self.launch()
                self.assertEqual(self.sent, [])
                self.assertEqual(self.created, 1)
                self.assertEqual(lanelog.read_snapshot(self.c, self.slot).phase, 'DISPATCHING')

    def test_log_launch_stops_on_each_interrupted_commit(self):
        path = self._log_mode()
        seed = path.read_bytes()
        append = lanelog._LockedLog.append
        for interrupted, phase, dispatched in (
                ('reserve', 'FREE', False), ('dispatch_intent', 'RESERVED', False),
                ('dispatch_accepted', 'DISPATCHING', True), ('started', 'DISPATCHED', True)):
            with self.subTest(event=interrupted):
                path.write_bytes(seed)
                self.created = 0
                self.calls.clear()

                def crash(log, kind, payload, *, expected_seq):
                    if kind == interrupted:
                        raise OSError('interrupted append')
                    return append(log, kind, payload, expected_seq=expected_seq)

                with (patch.object(self, 'orca', side_effect=self._native_logged_start),
                      patch.object(lanelog._LockedLog, 'append', crash)):
                    with self.assertRaisesRegex(OSError, 'interrupted append'):
                        self.launch()
                self.assertEqual(lanelog.read_snapshot(self.c, self.slot).phase, phase)
                self.assertEqual(self.sent, [])
                self.assertEqual(self.created, int(dispatched))
                self.assertNotIn(('worktree', 'set'), [call[:2] for call in self.calls])

    def test_log_launch_refuses_linked_wrong_slot_and_torn_imports(self):
        path = self._log_mode()
        original = path.read_bytes()
        # No record committed; a complete-looking tail is not a valid import.
        path.write_bytes(original[:-1])
        with self.assertRaisesRegex(ValueError, 'no committed lane import'):
            self.launch()
        path.write_bytes(original.replace(state.slot_key(self.slot).encode(), b'slot-other', 1))
        with self.assertRaisesRegex(ValueError, 'does not belong'):
            self.launch()
        path.write_bytes(original)
        link = path.with_suffix('.copy')
        os.link(path, link)
        with self.assertRaisesRegex(ValueError, 'no other links'):
            self.launch()
        path.unlink()
        path.symlink_to(link)
        with self.assertRaises(OSError):
            self.launch()
        self.assertEqual(self.sent, [])
        self.assertEqual(self.created, 0)

    def test_log_launch_refuses_free_sequence_change_before_any_checkout(self):
        self._log_mode()

        def collect_snapshot(c, **_):
            with lanelog.locked(c, self.slot, existing=True) as log:
                lane = log.snapshot()
                reserved = log.append('reserve', {
                    'launch_id': 'other', 'ref': 'TASK-789', 'session_id': 'other-id',
                    'request': {'argv': ['/bin/omp', '--session-id', 'other-id'],
                                'journal_dir': self.slot, 'authority': {'executable': '/bin/omp'}},
                }, expected_seq=lane.seq)
                log.append('cancel_reservation', {'launch_id': 'other', 'reason': 'before input'},
                           expected_seq=reserved.seq)
            return self.s

        with patch.object(launcher.snapshot, 'collect', side_effect=collect_snapshot), \
                patch.object(launcher, 'orca', side_effect=self.orca), \
                patch.object(health, 'coordinator', return_value=self.main_liveness), \
                patch.object(dispatcher, 'check_launch', return_value=self.pad_item(self.c, 'item', 'show', 'TASK-123')):
            with self.assertRaisesRegex(ValueError, 'slot sequence changed'):
                launcher.launch(self.c, 'TASK-123', self.slot)
        self.assertEqual(self.created, 0)
        self.assertEqual(lanelog.read_snapshot(self.c, self.slot).phase, 'FREE')

    def test_log_launch_requires_live_main_before_preparation_and_dispatch(self):
        path = self._log_mode()
        seed = path.read_bytes()
        down = dict(self.s, coordinator={'state': 'down'})
        for before, after in ((down, self.s), (self.s, down)):
            with self.subTest(initial=before['coordinator']['state']):
                prepared = []
                with self.assertRaisesRegex(ValueError, 'Main not proven up'):
                    self.launch([before, after], preparation=lambda *args: prepared.append(args))
                self.assertEqual(len(prepared), int(before is self.s))
                self.assertEqual(path.read_bytes(), seed)
                self.assertEqual(self.created, 0)

    def test_log_launch_rechecks_main_binding_after_branch_preparation(self):
        path = self._log_mode()
        seed = path.read_bytes()

        def rebind(*args):
            self.main_binding = {'run': {'id': 'run', 'coordinator_handle': 'other-main'}}
            return 'task-123-test'

        with patch.object(self, 'orca', side_effect=self._native_logged_start):
            with self.assertRaisesRegex(ValueError, 'configured Main Run binding unproven'):
                self.launch(preparation=rebind)
        self.assertEqual(path.read_bytes(), seed)
        self.assertEqual(self.created, 0)
        self.assertEqual(self.sent, [])

    def test_log_launch_rechecks_main_process_after_executable_probe(self):
        path = self._log_mode()
        seed = path.read_bytes()
        reset_probe = self.reset_probe

        def probe(*args, **kwargs):
            result = reset_probe(*args, **kwargs)
            if args[0][1:] != ['--version']:
                self.main_liveness = {'state': 'suspect'}
            return result

        with (patch.object(self, 'orca', side_effect=self._native_logged_start),
              patch.object(self, 'reset_probe', side_effect=probe)):
            with self.assertRaisesRegex(ValueError, 'Main not proven up \\(suspect\\)'):
                self.launch()
        self.assertEqual(path.read_bytes(), seed)
        self.assertEqual(self.created, 0)
        self.assertEqual(self.sent, [])

    def test_log_launch_refreshes_inventory_after_late_main_proof(self):
        path = self._log_mode()
        seed = path.read_bytes()
        inventory = self.s['inventory']
        changed = {**inventory, 'panes': [
            {'path': self.slot, 'terminal': 'shell', 'incarnation_id': 'shell-inc'}]}
        native = self._native_logged_start
        proofs = 0

        def open_shell_during_late_binding(c, *args):
            nonlocal proofs
            if args[:2] == ('orchestration', 'run-current'):
                proofs += 1
            return native(c, *args)

        self.collect_native = lambda _: changed if proofs >= 2 else inventory
        with patch.object(self, 'orca', side_effect=open_shell_during_late_binding):
            with self.assertRaisesRegex(ValueError, 'unjournaled or ambiguous pane'):
                self.launch()
        self.assertEqual(path.read_bytes(), seed)
        self.assertEqual(self.created, 0)
        self.assertEqual(self.sent, [])

    def test_log_launch_refuses_worktree_replacement_between_inventory_reads(self):
        self._log_mode()
        changed = deepcopy(self.s)
        changed['inventory']['worktrees'][0]['id'] = 'replacement'
        with self.assertRaisesRegex(ValueError, 'worktree identity changed'):
            self.launch([self.s, changed])
        self.assertEqual(self.sent, [])
        self.assertEqual(lanelog.read_snapshot(self.c, self.slot).phase, 'FREE')

    def test_log_launch_unconfirmed_journal_stays_occupied_without_card_update(self):
        self._log_mode()
        observe = launcher._observe_startup

        def wrong_cwd(fold, slot, directory):
            journal, = directory.glob('*.jsonl')
            header = json.loads(journal.read_text())
            journal.write_text(json.dumps({**header, 'cwd': '/wrong-cwd'}) + '\n')
            return observe(fold, slot, directory, wait_seconds=0)

        with (patch.object(self, 'orca', side_effect=self._native_logged_start),
              patch.object(launcher, '_observe_startup', side_effect=wrong_cwd)):
            with self.assertRaisesRegex(ValueError, 'startup unconfirmed'):
                self.launch()
        self.assertEqual(self.created, 1)
        self.assertNotIn(('worktree', 'set'), [call[:2] for call in self.calls])
        self.assertEqual(lanelog.read_snapshot(self.c, self.slot).phase, 'UNCONFIRMED')

    def test_launch_refuses_legacy_slot_symlink_substitution_after_leasing(self):
        target = Path(self.directory.name) / 'other'
        target.mkdir()
        subprocess.run(['git', 'init', str(target)], check=True, capture_output=True)
        (target / 'RULES.md').write_text('rules')

        def collect(_c, **_):
            slot = Path(self.slot)
            if not slot.is_symlink():
                slot.rename(slot.with_suffix('.original'))
                slot.symlink_to(target, target_is_directory=True)
            return self.s

        with self.assertRaisesRegex(ValueError, 'requested slot is not in builder.slots'):
            self.launch(snapshots=collect)
        self.assertEqual(self.sent, [])

    def test_log_launch_refuses_automatic_slot_substitution_before_preparation(self):
        self._log_mode()
        target = Path(self.directory.name) / 'other'
        target.mkdir()

        def substitute():
            slot = Path(self.slot)
            slot.rename(slot.with_suffix('.original'))
            slot.symlink_to(target, target_is_directory=True)

        def initial(_c, **_):
            substitute()
            return self.s

        def under_lease(_c):
            substitute()
            return self.s['inventory']

        for snapshots, native in ((initial, self.collect_native), (None, under_lease)):
            with self.subTest(during_native_read=snapshots is None):
                self.collect_native = native
                prepared = []
                with self.assertRaisesRegex(ValueError, 'slot path changed before preparation'):
                    self.launch(snapshots=snapshots, automatic=True,
                                preparation=lambda *args: prepared.append(args))
                self.assertEqual(prepared, [])
                self.assertEqual(self.created, 0)
                slot = Path(self.slot)
                slot.unlink()
                slot.with_suffix('.original').rename(slot)

    def test_log_launch_refuses_unjournaled_pane_even_in_other_free_slot(self):
        self._log_mode()
        other = str(Path(self.slot).with_name('other-slot'))
        self.c['builder']['slots'].append(other)
        self._log_mode(other)
        changed = deepcopy(self.s)
        changed['inventory']['panes'].append({
            'terminal': 'manual-omp', 'incarnation_id': 'manual-incarnation', 'path': other,
        })
        for initial, under_lease in ((changed, changed), (self.s, changed), (self.s, self.s)):
            with self.subTest(initial_pane=initial is changed, leased_pane=under_lease is changed):
                observed = iter((under_lease['inventory'], changed['inventory']))
                self.collect_native = lambda _c: next(observed)
                with self.assertRaisesRegex(ValueError, 'unjournaled or ambiguous pane'):
                    self.launch([initial, under_lease])
                self.assertEqual(self.created, 0)
                self.assertEqual(self.sent, [])
                self.assertEqual(lanelog.read_snapshot(self.c, self.slot).phase, 'FREE')

    def test_log_launch_matches_both_terminal_and_incarnation_in_occupied_slot(self):
        self._log_mode()
        other = str(Path(self.slot).with_name('other-slot'))
        self.c['builder']['slots'].append(other)
        self._log_mode(other)
        with lanelog.locked(self.c, other) as log:
            reserved = log.append('reserve', {
                'launch_id': 'other', 'ref': 'TASK-456', 'session_id': 'other-session',
                'request': {'argv': ['omp', '--session-id', 'other-session'],
                            'journal_dir': '/tmp/session', 'authority': {'executable': '/bin/omp'}},
            }, expected_seq=1)
            pending = log.append('dispatch_intent', {'launch_id': 'other', 'intent': {
                'mode': 'create', 'slot': state.slot_key(other), 'session_id': 'other-session',
                'worktree': 'other-tree',
            }}, expected_seq=reserved.seq)
            accepted = lanelog._native_launch_acceptance(pending, {'terminal': {
                'handle': 'owned', 'incarnationId': 'owned-inc', 'worktreeId': 'other-tree',
            }})
            log.append('dispatch_accepted', accepted, expected_seq=pending.seq)
        panes = self.s['inventory']['panes']
        for handle, incarnation in (('owned', 'different-inc'), ('different-handle', 'owned-inc')):
            with self.subTest(handle=handle, incarnation=incarnation):
                panes[:] = [{'path': other, 'terminal': handle, 'incarnation_id': incarnation}]
                with self.assertRaisesRegex(ValueError, 'unjournaled or ambiguous pane'):
                    self.launch()
                self.assertEqual(self.created, 0)
        panes.clear()
        with patch.object(self, 'orca', side_effect=self._native_logged_start):
            self.assertEqual(self.launch()['phase'], 'STARTED')

    def test_log_launch_refuses_existing_coordinator_by_membership_without_screen_reads(self):
        self._log_mode()
        collect = health.collect
        original_orca = self.orca

        def native(c, *args):
            if args[:2] == ('worktree', 'list'):
                return {'worktrees': [{'id': 'tree', 'path': self.slot, 'repoId': 'repo',
                                       'branch': 'task-456-stale'}]}
            if args[:2] == ('terminal', 'list'):
                return {'terminals': [{'handle': 'main', 'incarnationId': 'main-inc',
                                       'worktreeId': 'tree', 'worktreePath': self.slot,
                                       'connected': True, 'writable': True}]}
            if args[:2] == ('terminal', 'read'):
                self.fail('log mode must not read screens for the membership veto')
            return original_orca(c, *args)

        prepared = []
        with patch.object(self, 'orca', side_effect=native):
            self.collect_native = collect
            with self.assertRaisesRegex(ValueError, 'unjournaled or ambiguous pane'):
                self.launch(preparation=lambda *args: prepared.append(args))
        self.assertEqual(prepared, [])
        self.assertEqual(self.created, 0)
        self.assertEqual(lanelog.read_snapshot(self.c, self.slot).phase, 'FREE')

    def test_log_launch_resolves_both_native_membership_fields_before_preparation(self):
        self._log_mode()
        self.collect_native = health.collect
        original_orca = self.orca
        pane = {'handle': 'existing', 'incarnationId': 'existing-inc'}

        def native(c, *args):
            if args[:2] == ('worktree', 'list'):
                return {'worktrees': [{'id': 'tree', 'path': self.slot, 'repoId': 'repo'}]}
            if args[:2] == ('terminal', 'list'):
                return {'terminals': [pane]}
            return original_orca(c, *args)

        for fields, reason in (
                ({'worktreePath': self.slot}, 'inconsistent configured worktree'),
                ({'worktreeId': 'tree'}, 'inconsistent configured worktree'),
                ({'worktreeId': 'another', 'worktreePath': self.slot}, 'inconsistent configured worktree'),
                ({'worktreeId': 'tree', 'worktreePath': self.slot}, 'unjournaled or ambiguous pane'),
                ({}, 'membership is unknown')):
            with self.subTest(fields=fields):
                pane = {'handle': 'existing', 'incarnationId': 'existing-inc', **fields}
                prepared = []
                with patch.object(self, 'orca', side_effect=native):
                    with self.assertRaisesRegex(ValueError, reason):
                        self.launch(preparation=lambda *args: prepared.append(args))
                self.assertEqual(prepared, [])
                self.assertEqual(self.created, 0)
                self.assertEqual(lanelog.read_snapshot(self.c, self.slot).phase, 'FREE')
        pane.update(worktreeId=None, worktreePath=None)

        def start(c, *args):
            if args[:2] in (('worktree', 'list'), ('terminal', 'list')):
                return native(c, *args)
            return self._native_logged_start(c, *args)

        with patch.object(self, 'orca', side_effect=start):
            self.assertEqual(self.launch()['phase'], 'STARTED')

    def test_log_launch_refuses_host_partial_native_inventory_before_preparation(self):
        self._log_mode()
        collect = health.collect
        original_orca = self.orca
        self.collect_native = collect
        for omitted in ('terminal', 'worktree'):
            with self.subTest(omitted=omitted):
                def native(c, *args):
                    if args[:2] == ('worktree', 'list'):
                        reply = {'worktrees': [{'id': 'tree', 'path': self.slot, 'repoId': 'repo'}]}
                    elif args[:2] == ('terminal', 'list'):
                        reply = {'terminals': []}
                    else:
                        return original_orca(c, *args)
                    if args[0] == omitted:
                        reply['hostScope'] = {'omittedHostIds': ['remote']}
                    return reply

                prepared = []
                with patch.object(self, 'orca', side_effect=native):
                    with self.assertRaisesRegex(ValueError, 'inventory omits hosts'):
                        self.launch(preparation=lambda *args: prepared.append(args))
                self.assertEqual(prepared, [])
                self.assertEqual(self.created, 0)
                self.assertEqual(lanelog.read_snapshot(self.c, self.slot).phase, 'FREE')

    def test_log_auto_merge_launch_checks_protection_before_preparation_and_dispatch(self):
        journal = self._log_mode()
        initial = journal.read_bytes()
        self.c['publication'] = {'mode': 'auto_merge', 'release': 'main', 'review_app': 'example-review'}
        self.c['builder']['footer'] = 'Run a local independent review and include its session ID in the PR body.'
        self.s['publication'] = {'verified': True}
        prepared = []

        def observe_launch(c, *args):
            if args[:2] == ('terminal', 'create'):
                prompt, = Path(c['_state']).glob('prompt-*.txt')
                footer, policy = prompt.read_text().split('PUBLICATION POLICY — auto_merge', 1)
                self.assertIn('include its session ID in the PR body', footer)
                self.assertNotIn('INDEPENDENT REVIEW GATE', footer)
                self.assertIn('overrides ALL conflicting project rules, the rules file, appended footer', policy)
                self.assertIn('explicitly adopts the configured Review App as sole reviewer', policy)
                self.assertIn('do not run a local independent review or post a local verdict', policy)
                self.assertIn('Do not include a local reviewer session ID in the PR body', policy)
                self.assertIn('If the binding is missing or unclear, do not request RELEASE', policy)
                self.assertIn(
                    'After required CI is green on the exact head and the configured Review App has approved '
                    'that head, send the typed fleet --config CONFIG thread report TASK-123 '
                    '--kind release_ready --pr N --head FULL_SHA '
                    '"ONE LINE PER ACCEPTANCE POINT; pinned target policy citation, exact-head CI and '
                    'source-bound Review App review and approval evidence"', policy)
                self.assertIn("wait for Main's decision in that native thread", policy)
                self.assertIn("Match the configured Review App's source-bound review evidence to the live "
                              "target tip and applicable policy; withhold RELEASE if the match is missing "
                              "or stale.", policy)
                self.assertIn('Only after that exact-head Main RELEASE', policy)
                self.assertIn('review-bot arm N --head FULL_SHA', policy)
                self.assertIn('Any push invalidates the release; obtain fresh exact-head Review App approval, '
                              'green required CI and Main RELEASE for the new head', policy)
                self.assertNotIn('earlier arming', policy)
                for local_requirement in ('After independent review', 'obtain fresh independent review',
                                          'obtain independent review'):
                    self.assertNotIn(local_requirement, policy)
            return self._native_logged_start(c, *args)

        def prepare(*args):
            prepared.append(args)
            return 'task-123-test'

        with (patch.object(launcher.publication_guard, 'verify_live_ruleset') as guard,
              patch.object(self, 'orca', side_effect=observe_launch)):
            guard.side_effect = ValueError('protection unavailable')
            with self.assertRaisesRegex(ValueError, 'live ruleset is unverified'):
                self.launch(preparation=prepare)
            self.assertEqual(prepared, [])
            self.assertEqual((self.calls, journal.read_bytes()), ([], initial))

            guard.side_effect = None
            guard.return_value = {'verified': True}
            drifted = {**self.s, 'publication': {'verified': False, 'reason': 'protection changed'}}
            with self.assertRaisesRegex(ValueError, 'launch withheld after preparation: protection changed'):
                self.launch(snapshots=[self.s, drifted], preparation=prepare)
            self.assertEqual((self.created, journal.read_bytes()), (0, initial))

            result = self.launch(preparation=prepare)
        self.assertEqual((result['phase'], self.created), ('STARTED', 1))
        self.assertIs(lanelog.read_snapshot(self.c, self.slot).request['auto_merge'], True)

    def test_release_none_without_verdicts_uses_only_the_review_app(self):
        self._log_mode()
        self.c['publication'] = {'mode': 'auto_merge', 'release': 'none', 'review_app': 'example-review'}
        self.s['publication'] = {'verified': True}

        def dispatch(c, *args):
            if args[:2] == ('terminal', 'create'):
                prompt, = Path(c['_state']).glob('prompt-*.txt')
                text = prompt.read_text()
                self.assertNotIn('INDEPENDENT REVIEW GATE', text)
                policy = text.split('PUBLICATION POLICY — auto_merge', 1)[1]
                self.assertIn('does not override the pinned target review policy on reviewer choice or arming order', policy)
                self.assertIn('explicitly adopts the configured Review App as sole reviewer.', policy)
                self.assertIn('If that binding is missing or unclear, do not request arming', policy)
                self.assertIn('do not run a local independent review or post a local verdict', policy)
                self.assertIn(
                    'When ready to publish, push the current head. After required CI is green on the exact '
                    'head and the configured Review App has approved that head, send fleet --config CONFIG '
                    'thread report TASK-123 --kind release_ready --pr N --head FULL_SHA '
                    '"ONE LINE PER ACCEPTANCE POINT; pinned target policy citation for App-only review" '
                    'to ask Main to arm', policy)
                self.assertIn(
                    'If the pinned target review policy explicitly permits earlier arming, send the '
                    'report after pushing without waiting for CI/App completion and cite that permission.', policy)
                self.assertNotIn('Do not wait for CI or the configured Review App to finish before sending.', policy)
                self.assertNotIn('Pending CI/App gates are expected when arming', policy)
                self.assertRegex(policy, r'Main verifies the live PR/head and pinned policy binding for App-only review and no hold or veto, then runs .*review-bot arm N --head FULL_SHA')
                self.assertIn("configured Review App's exact-head APPROVE", policy)
                self.assertIn('producer-bound required CI before actual merge', policy)
                self.assertIn('both the auto-merge request and any queue entry are absent BEFORE pushing', policy)
                self.assertIn('To re-arm after pushing a new publication candidate, repeat the exact-head release_ready report', policy)
                self.assertIn('Never send release_ready for a PARK/WIP push.', policy)
                for local_requirement in ('After independent review', 'obtain independent review',
                                          'posted exact-head verdict', 'verdict evidence'):
                    self.assertNotIn(local_requirement, policy)
            return self._native_logged_start(c, *args)

        with (patch.object(launcher.publication_guard, 'verify_live_ruleset', return_value={'verified': True}),
              patch.object(self, 'orca', side_effect=dispatch)):
            self.assertEqual(self.launch()['phase'], 'STARTED')

    def test_log_launch_assigns_the_task_without_promising_unavailable_lifecycle_commands(self):
        self._log_mode()
        self.c['review'] = {'accepted_verdicts': ['PASS', 'BASELINE-ONLY']}

        def dispatch(c, *args):
            if args[:2] == ('terminal', 'create'):
                prompt, = Path(c['_state']).glob('prompt-*.txt')
                text = prompt.read_text()
                self.assertTrue(text.startswith('Pad-Ref: TASK-123\n'))
                self.assertIn('thread open TASK-123 --slot', text)
                self.assertIn('thread report TASK-123', text)
                self.assertIn('thread ready NEXT [--pr N]', text)
                self.assertIn('thread needs-next TASK-123 [--pr N]', text)
                self.assertIn('INDEPENDENT REVIEW GATE', text)
                self.assertIn('Supervisor wake is unavailable', text)
                self.assertEqual(text.count('A line starting with "not sent" means Main has not seen the new question.'), 1)
                self.assertIn('Do not pipe fleet thread commands into other commands; that hides the exit code.', text)
                self.assertIn('Give sending fleet thread commands at least 180 seconds of tool time.', text)
                self.assertNotIn('thread reopen TASK-123', text)
                self.assertNotIn('thread stop TASK-123', text)
            return self._native_logged_start(c, *args)

        with patch.object(self, 'orca', side_effect=dispatch):
            self.launch()

    @unittest.skipUnless(sys.platform == 'linux', 'descriptor-pinned OMP is Linux-only')
    def test_log_launch_bootstrap_refuses_same_version_executable_replacement(self):
        self._log_mode()
        marker = self.omp.with_suffix('.executed')
        replacement = self.omp.with_suffix('.new')
        replacement.write_text(
            '#!/bin/sh\n'
            'if [ "$1" = --version ]; then printf "omp/19.4.2\\n"; exit 0; fi\n'
            f'if [ "$3" = config ]; then printf "%s\\n" \'{json.dumps(self.reset_settings)}\'; exit 0; fi\n'
            f'touch {shlex.quote(str(marker))}\n')
        replacement.chmod(0o755)
        original = self.orca

        def dispatch(c, *args):
            if args[:2] == ('terminal', 'create'):
                replacement.replace(self.omp)
                command = args[args.index('--command') + 1]
                native = subprocess.run(['/bin/sh', '-c', command], capture_output=True)
                self.assertEqual(native.returncode, 2)
                self.assertIn(b'executable changed', native.stderr)
                raise CommandError('replacement could not execute')
            return original(c, *args)

        with patch.object(self, 'orca', side_effect=dispatch):
            with self.assertRaisesRegex(ValueError, 'acceptance unknown'):
                self.launch()
        self.assertFalse(marker.exists())

    def test_log_launch_executes_pinned_file_after_update_during_bootstrap_probe(self):
        self._log_mode()
        marker = self.omp.with_suffix('.approved')
        replacement = self.omp.with_suffix('.new')
        replacement.write_text('#!/bin/sh\nexit 99\n')
        replacement.chmod(0o755)
        self.omp.write_text(
            '#!/bin/sh\n'
            'if [ "$3" = config ]; then\n'
            f'  mv {shlex.quote(str(replacement))} {shlex.quote(str(self.omp))}\n'
            f'  printf "%s\\n" \'{json.dumps(self.reset_settings)}\'\n'
            '  exit 0\n'
            'fi\n'
            f'touch {shlex.quote(str(marker))}\n')

        def dispatch(c, *args):
            if args[:2] == ('terminal', 'create'):
                command = args[args.index('--command') + 1]
                native = subprocess.run(['/bin/sh', '-c', command], capture_output=True)
                self.assertEqual(native.returncode, 0, native.stderr)
                self.assertTrue(marker.exists())
            return self._native_logged_start(c, *args)

        with patch.object(self, 'orca', side_effect=dispatch):
            self.launch()

    def test_log_admission_counts_reserved_slots_even_without_native_terminals(self):
        self._log_mode()
        other = str(Path(self.slot).with_name('other-slot'))
        self.c['builder'].update(max=1, slots=[self.slot, other])
        self._log_mode(other)
        with lanelog.locked(self.c, other) as log:
            log.append('reserve', {
                'launch_id': 'other', 'ref': 'TASK-456', 'session_id': 'other-session',
                'request': {'argv': ['omp', '--session-id', 'other-session'],
                            'journal_dir': '/tmp/session', 'authority': {'executable': '/bin/omp'}},
            }, expected_seq=1)
        self.s['inventory']['builders'] = []
        with self.assertRaisesRegex(ValueError, 'builder cap reached in the lane log'):
            self.launch()
        self.assertEqual(self.created, 0)

    def test_active_pane_during_stock_preflight_withholds_create(self):
        self.s['inventory']['builders'] = []
        original = self.reset_probe

        def probe(*args, **kwargs):
            if args[0][1:] == ['--version']:
                self.s['inventory']['builders'].append({
                    'path': self.slot, 'terminal': 'native-omp', 'worktree': 'tree',
                    'connected': True, 'shell_ready': False})
            return original(*args, **kwargs)

        with patch.object(self, 'reset_probe', side_effect=probe):
            with self.assertRaisesRegex(ValueError, 'slot has a live or unconfirmed omp session'):
                self.launch()
        self.assertEqual(self.created, 0)
        self.assertEqual(self.sent, [])

    def test_older_omp_version_withholds_dispatch(self):
        older = subprocess.CompletedProcess(['omp', '--version'], 0, b'omp/19.4.1\n')
        with patch.object(self, 'reset_probe', return_value=older):
            with self.assertRaisesRegex(ValueError, 'requires omp 19.4.2 or newer'):
                self.launch()
        self.assertEqual(self.created, 0)
        self.assertEqual(self.sent, [])

    def test_guarded_replacement_exec_uses_checked_path_not_lane_path(self):
        root = Path(self.directory.name).resolve()
        checked = root / 'main tools' / 'omp'
        checked.parent.mkdir()
        checked.write_text(
            '#!/bin/sh\n'
            f'if [ "$3" = config ]; then printf "%s\\n" \'{json.dumps(self.reset_settings)}\'; '
            'else printf "%s\\n" "$0"; fi\n')
        checked.chmod(0o755)
        stale = root / 'stale' / 'omp'
        stale.parent.mkdir()
        stale.write_text('#!/bin/sh\nexit 99\n')
        stale.chmod(0o755)
        receipt = self.launch(_locked=True, _replacement_omp=str(checked))
        send = next(args for args in self.calls if args[:2] == ('terminal', 'send'))
        command = send[send.index('--text') + 1]
        result = subprocess.run(['/bin/sh', '-c', command],
                                env={'PATH': f'{stale.parent}:/usr/bin:/bin'},
                                text=True, capture_output=True, check=True)
        self.assertEqual(receipt['argv'][0], str(checked))
        self.assertEqual(result.stdout.strip(), str(checked))

    def test_injected_command_uses_filtered_lane_path(self):
        with tempfile.TemporaryDirectory(prefix='.mount_fleet-test-', dir='/tmp') as mount:
            root = Path(self.directory.name)
            stable = root / 'lane tools'
            stable.mkdir()
            omp = stable / 'omp'
            omp.write_text(
                '#!/bin/sh\n'
                'if [ "$1" = --version ]; then printf "omp/19.4.2\\n"; exit 0; fi\n'
                'if [ "$3" = config ]; then\n'
                '  printf "%s\\n" "$PWD" "$LD_LIBRARY_PATH" > "$0.probe"\n'
                '  if [ -f "$0.next" ]; then mv "$0.next" "$0"; fi\n'
                '  if [ -f "$(dirname "$0")/unsafe" ]; then\n'
                '    echo \'{"codexResets.autoRedeemWeekly":{"value":"yes"},'
                '"claudeResets.autoRedeemWeekly":{"value":"no"}}\'\n'
                '  else\n'
                f"    echo '{json.dumps(self.reset_settings)}'\n"
                '  fi\n'
                'else\n'
                '  printf "%s\\n" "$PATH" "$1" "$LD_LIBRARY_PATH"\n'
                'fi\n')
            omp.chmod(0o755)
            first = str(root / "loader's path")
            second = str(root / 'other loader path')
            separator = ';' if sys.platform == 'linux' else ':'
            # The runner's Python may require its inherited shared-library directories.
            inherited = os.environ.get('LD_LIBRARY_PATH', '')
            library_path = f':relative:{first}{separator}relative2{separator}{second}::{inherited}'
            inherited_absolute = [entry for entry in inherited.replace(separator, ':').split(':')
                                  if entry.startswith('/')]
            expected_library_path = ':'.join([first, second, *inherited_absolute])
            dyld_path = str(root / 'dyld;path')
            with patch.dict(os.environ, {'LD_LIBRARY_PATH': library_path,
                                         'DYLD_LIBRARY_PATH': f'.:{dyld_path}::relative',
                                         'PATH': f'{stable}:/usr/bin:/bin'}):
                self.launch_with_probe(None, False, None)
            self.assertEqual(omp.with_suffix('.probe').read_text().splitlines(),
                             [self.slot, expected_library_path])
            send = next(args for args in self.calls if args[:2] == ('terminal', 'send'))
            command = send[send.index('--text') + 1]
            self.assertIn(f'DYLD_LIBRARY_PATH={dyld_path}', shlex.split(command))
            stale = root / 'old lane tools'
            stale.mkdir()
            (stale / 'omp').write_text('#!/bin/sh\nexit 99\n')
            (stale / 'omp').chmod(0o755)
            paths = f'{mount}:{root / "missing"}:.:{stale}:/usr/bin:/bin'
            result = subprocess.run(['/bin/sh', '-c', command], env={'PATH': paths},
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.splitlines(),
                             [f'{stale}:/usr/bin:/bin', '--model', expected_library_path])
            (omp.parent / 'unsafe').touch()
            result = subprocess.run(['/bin/sh', '-c', command], env={'PATH': paths},
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 2)
            self.assertIn('codexResets.autoRedeemWeekly', result.stderr)
            self.assertEqual(result.stdout, '')
            (omp.parent / 'unsafe').unlink()
            replacement = omp.with_suffix('.next')
            replacement.write_text('#!/bin/sh\nprintf "unchecked executable started\\n"\n')
            replacement.chmod(0o755)
            result = subprocess.run(['/bin/sh', '-c', command], env={'PATH': paths},
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 2)
            self.assertIn('omp executable changed during saved-reset check', result.stderr)
            self.assertEqual(result.stdout, '')

    def test_injected_command_unsets_lane_loader_exports_without_absolute_entries(self):
        probe = Path(self.directory.name) / 'python probe'
        probe.write_text('#!/bin/sh\nprintf "%s\\n" "${LD_LIBRARY_PATH-unset}" "${DYLD_LIBRARY_PATH-unset}"\n')
        probe.chmod(0o755)
        with patch.dict(os.environ, {'LD_LIBRARY_PATH': ':.:relative::', 'DYLD_LIBRARY_PATH': ''}), \
                patch.object(sys, 'executable', str(probe)):
            self.launch()
        send = next(args for args in self.calls if args[:2] == ('terminal', 'send'))
        command = send[send.index('--text') + 1]
        result = subprocess.run(['/bin/sh', '-ec',
            'export LD_LIBRARY_PATH=lane-relative DYLD_LIBRARY_PATH=lane-relative\n'
            f'{command}\n'
            'printf "%s\\n" "$LD_LIBRARY_PATH" "$DYLD_LIBRARY_PATH"\n'],
            capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.splitlines(), ['unset', 'unset', 'lane-relative', 'lane-relative'])

    def test_manual_launch_does_not_require_review_bot_credentials(self):
        self.c['publication'] = {'mode': 'manual', 'release': 'none'}
        with patch.object(launcher.publication_guard, 'verify_live_ruleset',
                          side_effect=AssertionError('manual must not consult App protection')):
            receipt = self.launch()
        self.assertEqual(receipt['terminal'], 'old-shell')

    def test_auto_merge_unknown_protection_withholds_before_launch_side_effects(self):
        self.c['publication'] = {'mode': 'auto_merge'}
        with patch.object(launcher.publication_guard, 'verify_live_ruleset',
                          side_effect=ValueError('private credential failure')):
            with self.assertRaises(ValueError):
                self.launch()
        self.assertEqual(self.calls, [])
        self.assertFalse(Path(self.c['_state']).exists())

    def test_auto_merge_missing_snapshot_protection_withholds(self):
        self.c['publication'] = {'mode': 'auto_merge'}
        with patch.object(launcher.publication_guard, 'verify_live_ruleset',
                          return_value={'verified': True}):
            with self.assertRaises(ValueError):
                self.launch()
        self.assertEqual(self.calls, [])


    def test_auto_merge_protection_drift_withholds_after_preparation(self):
        self.c['publication'] = {'mode': 'auto_merge'}
        before = deepcopy(self.s)
        before['publication'] = {'verified': True}
        after = deepcopy(before)
        after['publication'] = {'verified': False, 'reason': 'live protection changed'}
        with patch.object(launcher.publication_guard, 'verify_live_ruleset',
                          return_value={'verified': True}):
            with self.assertRaises(ValueError):
                self.launch(snapshots=[before, after])
        self.assertEqual((self.sent, self.created), ([], 0))

    def test_builder_disables_auxiliary_widgets_and_title_refresh(self):
        overlay = Path(self.launch()['overlay'])
        settings = yaml.safe_load(overlay.read_text())
        self.assertIs(settings['async']['widgets'], False)
        self.assertIs(settings['title']['refreshOnReplan'], False)

    def test_builder_omp_settings_extend_only_this_projects_overlay(self):
        path = Path(self.directory.name) / 'fleet.yml'
        base = dict(self.c, version=1, lane_log='log')
        overlays = []
        lsp = {'enabled': False, 'diagnosticsOnWrite': False, 'diagnosticsOnEdit': True}
        for i, overrides in enumerate(({}, {'omp_settings': {}}, {'omp_settings': {'lsp': lsp}})):
            path.write_text(yaml.safe_dump(base | {'builder': base['builder'] | overrides}))
            self.c = config.load(path) | {'_state': f"{base['_state']}-{i}"}
            self.c.pop('lane_log')  # Exercise the historical launcher directly.
            self.prompt = 'user@host:~/slot$ '
            overlays.append(Path(self.launch()['overlay']).read_bytes())
        self.assertEqual(overlays[0], overlays[1])
        self.assertEqual(yaml.safe_load(overlays[2]), yaml.safe_load(overlays[0]) | {'lsp': lsp})

    def test_builder_omp_settings_refuse_unsupported_keys_and_types_at_config_load(self):
        path = Path(self.directory.name) / 'fleet.yml'
        raw = dict(self.c, version=1, lane_log='log')
        allowed = r'lsp\.enabled, lsp\.diagnosticsOnWrite, lsp\.diagnosticsOnEdit'
        for value, error in (
                (None, 'must be a mapping'),
                ([], 'must be a mapping'),
                ({'retry': {'usageReservePolicy': 'fail-open'}}, allowed),
                ({'modelRoles': {'default': 'other/model'}}, allowed),
                ({'stt': {'modelName': 'turbo'}}, allowed),
                ({'advisor': {'subagents': True}}, allowed),
                ({'lsp.enabled': False}, allowed),
                ({'lsp': False}, allowed),
                ({'lsp': {'enabled': 'false'}}, allowed),
                ({'lsp': {'diagnosticsOnWrite': 0}}, allowed),
                ({'lsp': {'diagnosticsOnEdit': None}}, allowed),
                ({'lsp': {'projectConfig': False}}, allowed)):
            with self.subTest(value=value):
                raw['builder']['omp_settings'] = value
                path.write_text(yaml.safe_dump(raw))
                with self.assertRaisesRegex(ValueError, error):
                    config.load(path)

    def test_builder_omp_settings_reject_duplicate_yaml_keys_without_global_strict_mode(self):
        path = Path(self.directory.name) / 'fleet.yml'
        base = yaml.safe_dump(dict(self.c, version=1, lane_log='log'))
        for fragment, duplicate in (
                ('  omp_settings:\n    lsp: {enabled: false}\n'
                 '    lsp: {diagnosticsOnWrite: false}\n', 'omp_settings.lsp'),
                ('  omp_settings:\n    lsp: {enabled: false, enabled: true}\n',
                 'omp_settings.lsp.enabled'),
                ('  omp_settings: {lsp: {enabled: false}}\n  omp_settings: {}\n', 'omp_settings')):
            with self.subTest(duplicate=duplicate, fragment=fragment):
                path.write_text(base.replace('builder:\n', 'builder:\n' + fragment, 1))
                with self.assertRaisesRegex(ValueError, 'duplicate YAML key: builder\\.'
                                            + duplicate.replace('.', r'\.')):
                    config.load(path)

        path.write_text(base + 'interval_seconds: 30\ninterval_seconds: 60\n')
        self.assertEqual(config.load(path)['interval_seconds'], 60)

    def test_builder_omp_settings_refuse_yaml_indirection(self):
        path = Path(self.directory.name) / 'fleet.yml'
        base = yaml.safe_dump(dict(self.c, version=1, lane_log='log'))
        quota = yaml.safe_dump({'quota': self.c['quota']})
        base = base.replace(quota, '', 1)
        for entry in ('omp_settings: *defaults', 'omp_settings: &settings {}',
                      'omp_settings: !!map {}', 'omp_settings: {<<: {lsp: {enabled: false}}}',
                      'omp_settings: {lsp: {enabled: !!bool false}}', '!!str omp_settings: {}'):
            with self.subTest(entry=entry):
                path.write_text('quota: &defaults {}\n' + base.replace(
                    'builder:\n', f'builder:\n  {entry}\n', 1))
                with self.assertRaisesRegex(ValueError, 'does not allow YAML anchors, aliases, merge keys or tags'):
                    config.load(path)

    def test_plan_and_override_launches_keep_next_launch_default(self):
        self.c['builder'].update(
            plan_models={'PLAN-1': {'model': 'other/planned', 'thinking': 'high'}},
            allowed_models={'other/planned': ['high'], 'third/override': ['low']})
        planned = self.launch()
        self.assertEqual(planned['resolved_model'], 'other/planned')
        self.assertEqual(planned['model_source'], 'plan:PLAN-1')
        self.assertIn('model other/planned high (plan:PLAN-1)', Path(planned['prompt']).read_text())
        settings = yaml.safe_load(Path(planned['overlay']).read_text())
        self.assertEqual(settings['compaction']['modelThresholds'], {'other/planned': 'f200000'})
        self.c['_state'] = str(Path(self.directory.name) / 'override-state')
        self.prompt = 'user@host:~/slot$ '
        overridden = self.launch(model='third/override', thinking='low')
        self.assertEqual(overridden['model_source'], 'override')
        self.assertEqual(overridden['argv'][1:5], ['--model', 'third/override', '--thinking', 'low'])
        self.assertEqual(self.c['builder']['resolved_model'], 'provider/model')
        self.c['builder']['model'] = '@builder'
        self.c['builder']['plan_models'] = {}
        self.c['_state'] = str(Path(self.directory.name) / 'default-state')
        self.prompt = 'user@host:~/slot$ '
        default = self.launch()
        self.assertEqual((default['resolved_model'], default['thinking'], default['model_source']),
                         ('provider/model', 'medium', 'default'))
        for receipt, role_model in (
            (planned, 'other/planned:high'),
            (overridden, 'third/override:low'),
            (default, 'provider/model:medium'),
        ):
            with self.subTest(role_model=role_model):
                settings = yaml.safe_load(Path(receipt['overlay']).read_text())
                self.assertEqual(settings['modelRoles'], dict.fromkeys((
                    'default', 'smol', 'fast_worker', 'good_worker', 'task',
                    'review', 'designer', 'plan', 'advisor', 'widget',
                ), role_model))

    def test_disallowed_override_sends_no_terminal_input(self):
        with self.assertRaises(ValueError):
            self.launch(model='other/model', thinking='high')
        self.assertEqual((self.sent, self.created), ([], 0))

    def test_launch_preserves_and_reports_user_files(self):
        user = Path(self.slot) / 'user\nnotes'
        user.write_bytes(b'user\x00content')
        receipt = self.launch()
        self.assertIn(user.name, receipt['untracked_files'])
        self.assertEqual(receipt['untracked_count'], 2)
        prompt = Path(receipt['prompt']).read_text()
        self.assertIn('never stage, commit, move or delete them: ', prompt)
        self.assertIn(json.dumps(user.name), prompt)
        self.assertEqual(user.read_bytes(), b'user\x00content')

    def test_launch_recovers_after_retirement_then_withheld_launch(self):
        old = {'id': 'old', 'ref': 'TASK-122', 'terminal': 'old-shell',
               'terminal_incarnation_id': 'inc', 'worktree': {'path': self.slot}}
        state.write(self.c, 'launches', {self.slot: old})
        state.write(self.c, 'retirements', {self.slot: {
            'launch_id': 'old', 'terminal': 'old-shell', 'terminal_incarnation_id': 'inc',
            'next_ref': 'TASK-123', 'stage': 'launch-attempted', 'failure': 'ValueError'}})
        self.assertEqual(self.launch()['terminal'], 'old-shell')
        self.assertEqual(self.sent, ['old-shell'])

    def test_builder_cannot_automatically_spend_saved_resets(self):
        self.launch()
        overlay, = Path(self.c['_state']).glob('omp-*.yml')
        for path in (overlay, Path('.omp/unadvised-review.yml')):
            settings = yaml.safe_load(path.read_text())
            self.assertEqual(settings['codexResets'], {
                'autoRedeem': 'no', 'autoRedeem5h': 'no', 'autoRedeemWeekly': 'no', 'expirySalvage': False})
            self.assertIs(settings['codexResets']['expirySalvage'], False)
            self.assertEqual(settings['claudeResets'], {
                'autoRedeem': 'no', 'autoRedeem5h': 'no', 'autoRedeemWeekly': 'no', 'autoRedeemFable': 'no'})

    def test_builder_and_reviewer_disable_composer_predictions(self):
        overlay = Path(self.launch()['overlay'])
        for path in (overlay, Path('.omp/unadvised-review.yml')):
            with self.subTest(overlay=path.name):
                settings = yaml.safe_load(path.read_text())
                self.assertIs(settings['composer']['predictions'], False)

    def test_reviewer_isolates_auxiliary_model_routing(self):
        settings = yaml.safe_load(Path('.omp/unadvised-review.yml').read_text())
        self.assertIs(settings['async']['widgets'], False)
        self.assertIs(settings['title']['refreshOnReplan'], False)
        self.assertEqual(settings['modelRoles'], dict.fromkeys((
            'default', 'smol', 'fast_worker', 'good_worker', 'task',
            'review', 'designer', 'plan', 'advisor', 'widget',
        ), 'openai-codex/gpt-6.2-sol:medium'))
        self.assertIs(settings['advisor']['enabled'], False)
        self.assertIs(settings['retry']['modelFallback'], False)
        self.assertIs(settings['retry']['usageAwareFallback'], False)
        self.assertEqual(settings['retry']['fallbackChains']['openai-codex/gpt-6.2-sol'], [])

    def test_legacy_reset_schema_is_accepted_when_both_providers_are_disabled(self):
        self.reset_settings = {
            'codexResets.autoRedeem': {'value': 'no'},
            'claudeResets.autoRedeem': {'value': 'no'},
        }
        self.assertEqual(self.launch()['terminal'], 'old-shell')

    def test_unsafe_or_unverified_reset_settings_withhold_before_terminal_input(self):
        safe = self.reset_settings
        for settings, reason in (
            ({**safe, 'codexResets.autoRedeemWeekly': {'value': 'yes'}}, 'codexResets.autoRedeemWeekly'),
            ({**safe, 'claudeResets.autoRedeemFable': {'value': 'unset'}}, 'claudeResets.autoRedeemFable'),
            ({**safe, 'claudeResets.autoRedeemNew': {}}, 'claudeResets.autoRedeemNew'),
            ({**safe, 'codexResets.expirySalvage': {'value': True}}, 'codexResets.expirySalvage'),
            ({key: entry for key, entry in safe.items() if key.startswith('codex')}, 'no recognized claudeResets'),
            ({}, 'no recognized codexResets'),
            ([], 'expected a JSON object'),
            (b'<invalid JSON>', 'invalid omp config JSON'),
        ):
            with self.subTest(reason=reason):
                self.reset_settings = settings
                with self.assertRaisesRegex(ValueError, 'saved-reset guard: .*' + reason):
                    self.launch()
                self.assertEqual((self.sent, self.created), ([], 0))

    def test_eight_connected_terminals_with_one_exited_session_reuse_its_shell(self):
        self.assertTrue(snapshot.may_start(self.c, self.s)['may_start'])
        with patch.object(launcher, 'gh', side_effect=AssertionError('unexpected GitHub lookup')):
            receipt = self.launch()
        self.assertEqual(receipt['receipt']['send']['handle'], 'old-shell')
        self.assertEqual(self.sent, ['old-shell'])
        self.assertEqual(self.created, 0)
        self.assertEqual(health.owner(self.s['inventory'], 'work'), None)
        self.assertEqual(receipt['terminal_selection']['reason'], 'ready_unbound_shell')
        self.assertEqual(self.calls[-2][:2], ('terminal', 'send'))
        send_index = next(i for i, args in enumerate(self.calls) if args[:2] == ('terminal', 'send'))
        self.assertEqual(self.calls[send_index - 1], ('orchestration', 'run-current', '--from', 'old-shell'))

    def test_bound_ready_shell_creates_in_same_worktree_without_sending_or_binding(self):
        self.s['inventory']['builders'][0]['binding'] = {'state': 'bound', 'run_id': 'run_old'}
        receipt = self.launch()
        self.assertEqual((self.sent, self.created), ([], 1))
        self.assertEqual(receipt['terminal'], 'new-terminal')
        self.assertEqual(receipt['worktree']['path'], self.slot)
        self.assertEqual(receipt['terminal_selection'], {
            'action': 'create', 'reason': 'run_bound',
            'skipped_terminals': [{'terminal': 'old-shell', 'binding': {'state': 'bound', 'run_id': 'run_old'}}]})
        create = next(args for args in self.calls if args[:2] == ('terminal', 'create'))
        self.assertEqual(create[create.index('--worktree') + 1], 'id:tree')
        self.assertFalse(any(args[:2] == ('worktree', 'create') for args in self.calls))
        self.assertTrue(all(args[1] in ('run-show', 'run-current') for args in self.calls if args[0] == 'orchestration'))

    def test_unknown_or_missing_binding_is_never_permission_to_reuse(self):
        for value in ({'state': 'unknown', 'run_id': None}, None):
            with self.subTest(binding=value):
                self.c['_state'] = str(Path(self.directory.name) / f'state-case-{self.created}')
                shell = self.s['inventory']['builders'][0]
                if value is None:
                    shell.pop('binding', None)
                else:
                    shell['binding'] = value
                receipt = self.launch()
                self.assertEqual(receipt['terminal_selection']['reason'], 'binding_unknown')
                self.assertEqual(receipt['terminal'], 'new-terminal')
        self.assertEqual((self.sent, self.created), ([], 2))

    def test_binding_race_and_failed_recheck_create_fresh_instead_of_send(self):
        for value, reason in (({'run': {'id': 'run_new'}}, 'run_bound'),
                              (RuntimeError('unavailable'), 'binding_unknown'),
                              ({}, 'binding_unknown')):
            with self.subTest(binding=value):
                self.c['_state'] = str(Path(self.directory.name) / f'state-case-{self.created}')
                self.binding = value
                receipt = self.launch()
                self.assertEqual(receipt['terminal_selection']['reason'], reason)
                self.assertEqual(receipt['terminal'], 'new-terminal')
        self.assertEqual((self.sent, self.created), ([], 3))

    def test_retired_bound_shell_does_not_prevent_reusing_one_unbound_shell(self):
        self.s['inventory']['builders'].append(dict(self.s['inventory']['builders'][0],
            terminal='retired-bound', binding={'state': 'bound', 'run_id': 'run_old'}))
        receipt = self.launch()
        self.assertEqual(receipt['terminal'], 'old-shell')
        self.assertEqual((self.sent, self.created), (['old-shell'], 0))

    def test_bound_live_session_is_still_occupied(self):
        self.s['inventory']['builders'].pop()
        self.s['inventory']['builders'][0].update(shell_ready=False, binding={'state': 'bound', 'run_id': 'run_old'})
        with self.assertRaisesRegex(ValueError, 'live or unconfirmed'):
            self.launch()
        self.assertEqual((self.sent, self.created), ([], 0))

    def test_automatic_slot_selection_accepts_its_prepared_task_branch(self):
        receipt = self.launch(automatic=True)
        self.assertEqual(receipt['worktree']['path'], self.slot)
        self.assertEqual(self.sent, ['old-shell'])

    def test_full_live_cap_and_live_target_are_still_withheld(self):
        self.s['inventory']['builders'][0]['shell_ready'] = False
        with self.assertRaisesRegex(ValueError, 'builder cap reached'):
            self.launch()
        self.s['inventory']['builders'].pop()
        with self.assertRaisesRegex(ValueError, 'live or unconfirmed'):
            self.launch()
        self.assertEqual((self.sent, self.created), ([], 0))

    def test_disconnected_session_never_frees_a_slot(self):
        self.s['inventory']['builders'].pop()
        self.s['inventory']['builders'][0].update(connected=False, shell_ready=False)
        with self.assertRaisesRegex(ValueError, 'live or unconfirmed'):
            self.launch()
        self.assertEqual((self.sent, self.created), ([], 0))
        self.assertIsNone(health.owner(self.s['inventory'], 'work'))

    def test_raced_or_ambiguous_shell_never_receives_input(self):
        self.prompt = '◑ model >'
        with self.assertRaisesRegex(ValueError, 'no longer a ready shell'):
            self.launch()
        self.s['inventory']['builders'].append(dict(self.s['inventory']['builders'][0], terminal='second-shell'))
        with self.assertRaisesRegex(ValueError, 'multiple ready shells'):
            self.launch()
        self.assertEqual((self.sent, self.created), ([], 0))

    def test_reserve_gate_cannot_be_bypassed_by_replacing_a_session(self):
        self.s['quota'] = {'may_start': False, 'reason': 'quota reserve reached'}
        with self.assertRaisesRegex(ValueError, 'quota reserve reached'):
            self.launch()
        self.assertEqual((self.sent, self.created), ([], 0))
    def test_preparation_rechecks_quota_and_terminal_identity(self):
        self.c['hooks']['before_launch'] = 'prepare-slot'
        fresh = deepcopy(self.s)
        fresh['quota'] = {'may_start': False, 'reason': 'reserve reached'}
        with self.assertRaisesRegex(ValueError, 'reserve reached'):
            self.launch([self.s, fresh])
        receipt = state.read(self.c, 'launch-preparations')[self.slot]
        self.assertEqual(receipt['safe_state'], 'no-builder-input-sent')
        self.assertEqual(receipt['admission']['reasons'], ['reserve reached'])
        self.assertIn('retry fleet launch', receipt['retry_guidance'])
        self.assertIsNone(state.read(self.c, 'launches'))
        fresh = deepcopy(self.s)
        fresh['inventory']['builders'][0]['terminal'] = 'replacement'
        with self.assertRaisesRegex(ValueError, 'identity changed'):
            self.launch([self.s, fresh])
        self.assertEqual((self.sent, self.created), ([], 0))

    def test_unknown_initial_admission_does_not_run_preparation_hook(self):
        self.c['hooks']['before_launch'] = 'prepare-slot'
        self.s['quota'] = {'may_start': False, 'reason': 'quota unknown'}
        with patch.object(launcher.snapshot, 'collect', return_value=self.s), patch.object(launcher, 'run') as hook, patch.object(launcher, 'orca') as orca, patch.object(dispatcher, 'run', return_value='task-123'):
            with self.assertRaisesRegex(ValueError, 'quota unknown'):
                launcher.launch(self.c, 'TASK-123', self.slot)
        hook.assert_not_called()
        orca.assert_not_called()
        self.assertIsNone(state.read(self.c, 'launch-preparations'))

    def test_hook_failure_records_prepared_slot_without_authorizing_launch(self):
        self.c['hooks']['before_launch'] = 'prepare-slot'
        with patch.object(launcher.snapshot, 'collect', return_value=self.s), patch.object(launcher, 'orca', side_effect=self.orca), patch.object(dispatcher, 'check_launch', return_value=self.pad_item(self.c, 'item', 'show', 'TASK-123')), patch.object(dispatcher, 'run', return_value='task-123'), patch.object(launcher, 'run', side_effect=CommandError('hook failed')):
            with self.assertRaisesRegex(CommandError, 'hook failed; no builder input sent.*retry fleet launch'):
                launcher.launch(self.c, 'TASK-123', self.slot)
        receipt = state.read(self.c, 'launch-preparations')[self.slot]
        self.assertEqual(receipt['stage'], 'preparation-attempted')
        self.assertEqual(receipt['action'], 'before-launch-hook')
        self.assertEqual(receipt['failure'], 'CommandError')
        self.assertIn('inspect prepared slot and hooks', receipt['retry_guidance'])
        self.assertEqual((self.sent, self.created), ([], 0))
        self.assertIsNone(state.read(self.c, 'launches'))

    def test_git_preparation_failure_retains_safe_diagnostics_without_builder_input(self):
        error = CommandError('git exited 128')
        error.command = 'git switch --no-track -c task-123-test refs/remotes/origin/main'
        error.stderr = 'fatal: invalid reference: refs/remotes/origin/main'
        with self.assertRaises(CommandError) as raised:
            self.launch(preparation=error)
        receipt = state.read(self.c, 'launch-preparations')[self.slot]
        self.assertEqual(receipt['failure_reason'], 'CommandError: git exited 128')
        self.assertEqual(receipt['command'], error.command)
        self.assertEqual(receipt['stderr'], error.stderr)
        self.assertEqual(raised.exception.command, error.command)
        self.assertEqual(raised.exception.stderr, error.stderr)
        self.assertIn(error.command, str(raised.exception))
        self.assertIn(error.stderr, str(raised.exception))
        self.assertEqual(receipt['safe_state'], 'no-builder-input-sent')
        self.assertEqual((self.sent, self.created), ([], 0))
        self.assertIsNone(state.read(self.c, 'launches'))

    def test_created_worktree_is_retained_on_post_preparation_refusal(self):
        missing = str(Path(self.directory.name).resolve() / 'new-slot')
        self.c['builder']['slots'] = [missing]
        initial = deepcopy(self.s)
        initial['inventory']['builders'] = []
        initial['inventory']['worktrees'] = []
        fresh = deepcopy(initial)
        fresh['quota'] = {'may_start': False, 'reason': 'quota unknown'}
        with patch.object(launcher, '_prepare_branch', return_value=('task-123-test', ([], 0), None, None)), patch.object(launcher.snapshot, 'collect', side_effect=[initial, fresh]), patch.object(launcher, 'orca', return_value={'worktree': {'id': 'new-tree', 'path': missing}}) as orca, patch.object(dispatcher, 'check_launch', return_value=self.pad_item(self.c, 'item', 'show', 'TASK-123')), patch.object(launcher, 'run'), patch.object(service_env, 'run', side_effect=self.reset_probe):
            with self.assertRaisesRegex(ValueError, 'no builder input sent.*retry fleet launch'):
                launcher.launch(self.c, 'TASK-123', missing)
        receipt = state.read(self.c, 'launch-preparations')[missing]
        self.assertEqual(receipt['safe_state'], 'no-builder-input-sent')
        self.assertEqual(receipt['admission']['reasons'], ['quota unknown'])
        self.assertEqual([call.args[1:3] for call in orca.call_args_list],
                         [('terminal', 'show'), ('orchestration', 'run-show'), ('worktree', 'create')])
        self.assertIsNone(state.read(self.c, 'launches'))

    def test_missing_or_replaced_final_incarnation_never_receives_input(self):
        self.s['inventory']['builders'][0]['incarnation_id'] = None
        with self.assertRaisesRegex(ValueError, 'incarnation is unknown'):
            self.launch()
        self.s['inventory']['builders'][0]['incarnation_id'] = 'inc'
        self.incarnation = 'replacement'
        with self.assertRaisesRegex(ValueError, 'no longer a ready shell'):
            self.launch()
        self.assertEqual((self.sent, self.created), ([], 0))


    def test_shell_prompt_requires_current_positive_evidence(self):
        for prompt in ('user@host:~/slot$ ', '\x1b[32muser@host:~/slot$\x1b[0m ', 'bash-5.2$ '):
            self.assertTrue(health.shell_ready('old session\n' + prompt))
        for prompt in ('user@host:~/slot$\n◑ GPT >', 'user@host:~/slot$ sleep 600 #', 'user@host:~/slot$ echo %', 'approval required', 'waiting for input', '', '$', 'price is $'):
            self.assertFalse(health.shell_ready(prompt))

    def test_wrapped_shell_prompt_requires_bounded_complete_prompt(self):
        for prompt in (
                'dev@devhost:~/orca/workspaces/project-beta/task-17-fle\net-lane-2$',
                'dev@devhost:~/orca/\nworkspaces/project-beta/\ntask-17-fleet-lane-2$',
                'dev@devhost:~/orca/\nworkspaces/\nproject-beta/\ntask-17-fleet-lane-2$',
                'ba\nsh-5.2$'):
            with self.subTest(prompt=prompt):
                self.assertTrue(health.shell_ready(prompt))
        for prompt in (
                'output ending\nin $',
                'dev@host:~/slot$\necho hello\n$',
                'dev@host:~/slot\n\ncontinuation$',
                'dev@host:~/\none/\ntwo/\nthree/\nfour$',
                'dev@host:~/slot\ncontinuation',
                ' π > ◑ GPT-6.1 Sol >\n╰─',
                'dev@host:~/slot\ncontinuation$ echo command'):
            with self.subTest(prompt=prompt):
                self.assertFalse(health.shell_ready(prompt))

    def test_captured_screen_wrap_metadata(self):
        # Orca --screen captures, 2026-11-08: scratch terminal at 120 columns
        # and the live Email lane-2 omp UI. wrapped marks the continuation row.
        captures = json.loads((Path(__file__).parent / 'fixtures' /
                               'orca-wrapped-screens.json').read_text())
        for name, ready in (
                ('wrapped_prompt', True),
                ('clean_prompt_after_wrapped_command', True),
                ('wrapped_output', False),
                ('omp_ui', False)):
            with self.subTest(capture=name):
                self.assertEqual(health.shell_ready(captures[name]), ready)

    def test_clipped_wrapped_prompt_is_not_complete_shell_evidence(self):
        for tail in (['dev@host:~$'], ['dev@host:~/path/', 'continuation$']):
            with self.subTest(tail=tail):
                self.assertFalse(health.shell_ready({
                    'tail': tail, 'tailRows': [{'wrapped': True} for _ in tail]}))

    def test_screen_wrap_metadata_is_authoritative(self):
        # Email's original 51-column prompt and the command reported on TASK-78.
        tail = ['dev@devhost:~/orca/workspaces/project-beta/task-17-fle', 'et-lane-2$']
        rows = [{'wrapped': False}, {'wrapped': True}]
        self.assertTrue(health.shell_ready({'tail': tail, 'tailRows': rows}))
        self.assertTrue(health.shell_ready({
            'tail': [tail[0], tail[1] + ' cd ~', 'dev@devhost:~$'],
            'tailRows': rows + [{'wrapped': False}]}))
        self.assertFalse(health.shell_ready({
            'tail': tail, 'tailRows': [{'wrapped': False}, {'wrapped': False}]}))
        self.assertTrue(health.shell_ready({'tail': tail}))
        self.assertTrue(health.shell_ready({
            'tail': tail + [''], 'tailRows': rows + [{'wrapped': False}]}))
        self.assertFalse(health.shell_ready({
            'tail': ['dev@host:~$', '16;8t'],
            'tailRows': [{'wrapped': False}, {'wrapped': True}]}))
        for rows in ([], [{'wrapped': True}], [{'wrapped': 'false'}, {'wrapped': False}]):
            with self.subTest(rows=rows):
                self.assertFalse(health.shell_ready({'tail': tail, 'tailRows': rows}))


class BranchPreparationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.remote = self.root / 'origin.git'
        self.slot = self.root / 'lane'
        subprocess.run(['git', 'init', '--bare', str(self.remote)], check=True, capture_output=True)
        subprocess.run(['git', 'clone', str(self.remote), str(self.slot)], check=True, capture_output=True)
        self.git('config', 'user.email', 'test@example.invalid')
        self.git('config', 'user.name', 'Test')
        self.git('switch', '-c', 'main')
        (self.slot / 'file').write_text('base')
        self.git('add', '.')
        self.git('commit', '-m', 'base')
        self.git('push', '-u', 'origin', 'main')
        self.base = self.git('rev-parse', 'HEAD').strip()
        self.c = {'repo': 'owner/repo', '_state': str(self.root / 'state'), 'pad_workspace': 'workspace'}
        self.pad_item = {'title': 'Fix branch!', 'workspace_id': 'workspace-id', 'id': 'item-id'}
        self.github = patch.object(launcher, 'gh', side_effect=self.github_response)
        self.github.start()
        self.addCleanup(self.github.stop)

    def github_response(self, c, *args):
        if args[:2] == ('api', 'graphql'):
            oid = self.git('--git-dir=' + str(self.remote), 'rev-parse', 'refs/heads/main').strip()
            return {'data': {'repository': {
                'databaseId': 123, 'ref': {'prefix': 'refs/heads/', 'name': 'main', 'target': {'oid': oid}}}}}
        return []

    def git(self, *args):
        return subprocess.run(['git', *args], cwd=self.slot, check=True,
                              capture_output=True, text=True).stdout

    def prepare(self, **kwargs):
        branch, _, _, _ = launcher._prepare_branch(self.c, 'TASK-123', self.pad_item, str(self.slot), **kwargs)
        return branch

    def commit(self):
        (self.slot / 'file').write_text('changed')
        self.git('add', '.')
        self.git('commit', '-m', 'change')

    def recover_local_task_commit(self):
        self.c['lane_log'] = 'log'
        self.enterContext(patch.object(launcher, '_check_launch_origin'))  # Local bare origin.
        self.git('switch', '-c', 'task-123-fix-branch')
        self.commit()
        head = self.git('rev-parse', 'HEAD').strip()
        with self.assertRaises(ValueError) as refusal:
            launcher._prepare_branch(self.c, 'TASK-456', {'title': 'Next'}, str(self.slot))
        self.assertEqual(str(refusal.exception),
                         'launch withheld: current branch has unpushed work; push a backup, then launch again:\n'
                         f'git -C {self.slot} push origin {head}:refs/heads/backup/task-123-fix-branch-{head[:10]}')
        command = str(refusal.exception).splitlines()[1]
        subprocess.run(shlex.split(command), check=True, capture_output=True)
        return head

    def test_backup_push_unblocks_another_task_and_later_a_fresh_same_task(self):
        head = self.recover_local_task_commit()
        branch, _, _, _ = launcher._prepare_branch(self.c, 'TASK-456', {'title': 'Next'}, str(self.slot))
        self.assertEqual(branch, 'task-456-next')
        self.assertEqual(self.prepare(), 'task-123-fix-branch-2')
        self.assertEqual(self.git('rev-parse', 'HEAD').strip(), self.base)
        self.assertEqual(self.git('rev-parse', 'task-123-fix-branch').strip(), head)
        self.assertEqual(self.git('ls-remote', '--heads', 'origin', 'refs/heads/task-123-fix-branch'), '')

    def test_backup_push_allows_fresh_same_task_from_the_old_checkout(self):
        head = self.recover_local_task_commit()
        self.assertEqual(self.prepare(), 'task-123-fix-branch-2')
        self.assertEqual(self.git('rev-parse', 'HEAD').strip(), self.base)
        self.assertEqual(self.git('rev-parse', 'task-123-fix-branch').strip(), head)

    def test_untracked_file_survives_preflight_and_switch(self):
        user = self.slot / 'user notes'
        user.write_bytes(b'private\x00bytes')
        before = self.git('rev-parse', 'HEAD')
        branch = self.prepare(dry_run=True)
        self.assertEqual(self.git('branch', '--show-current').strip(), 'main')
        self.assertEqual(self.git('rev-parse', 'HEAD'), before)
        self.assertEqual(self.prepare(), branch)
        self.assertEqual(user.read_bytes(), b'private\x00bytes')

    def test_ordinary_branch_preparation_inventories_files_newly_ignored_by_target(self):
        self.git('switch', '-c', 'task-123-fix-branch')
        (self.slot / '.gitignore').write_text('user-file\n')
        self.git('add', '.gitignore')
        self.git('commit', '-m', 'ignore local file')
        self.git('push', 'origin', 'HEAD')
        self.git('switch', 'main')
        user = self.slot / 'user-file'
        user.write_text('user content')
        branch, (names, count), _, _ = launcher._prepare_branch(
            self.c, 'TASK-123', {'title': 'Fix branch!'}, str(self.slot))
        self.assertEqual(branch, 'task-123-fix-branch')
        self.assertEqual((names, count), ([user.name], 1))
        self.assertEqual(user.read_text(), 'user content')

    def test_conflicting_untracked_file_refuses_without_switching(self):
        self.git('switch', '-c', 'task-123-fix-branch')
        (self.slot / 'conflict').write_text('target content')
        self.git('add', 'conflict')
        self.git('commit', '-m', 'target')
        self.git('push', 'origin', 'HEAD')
        self.git('switch', 'main')
        (self.slot / 'conflict').write_text('user content')
        before = self.git('write-tree')
        with self.assertRaisesRegex(ValueError, "would overwrite.*'conflict'"):
            self.prepare(dry_run=True)
        self.assertEqual(self.git('branch', '--show-current').strip(), 'main')
        self.assertEqual(self.git('write-tree'), before)
        self.assertEqual((self.slot / 'conflict').read_text(), 'user content')

    def test_log_task_checkout_preserves_special_files_in_replaced_directory(self):
        self.c['lane_log'] = 'log'
        self.enterContext(patch.object(launcher, '_check_launch_origin'))  # Local bare origin.
        self.git('branch', 'lane')
        cache = self.slot / 'cache'
        cache.write_text('target content')
        self.git('add', 'cache')
        self.git('commit', '-m', 'track cache as a file')
        target = self.git('rev-parse', 'HEAD')
        self.git('push', 'origin', 'main')
        self.git('switch', 'lane')
        (self.slot / '.git/info/exclude').write_text('cache/\n')
        cache.mkdir()
        pipe = cache / 'user-pipe'
        os.mkfifo(pipe)
        empty = cache / 'empty'
        empty.mkdir()

        for path in (pipe, empty):
            for dry_run in (True, False):
                with self.subTest(path=path.name, dry_run=dry_run):
                    with self.assertRaisesRegex(ValueError, f"would overwrite.*'cache/{path.name}'"):
                        self.prepare(dry_run=dry_run)
                    self.assertEqual(self.git('branch', '--show-current').strip(), 'lane')
                    self.assertEqual(self.git('rev-parse', 'HEAD').strip(), self.base)
                    self.assertTrue(path.is_fifo() if path == pipe else path.is_dir())
            path.rename(self.root / path.name)
        cache.rmdir()
        self.assertEqual(self.prepare(), 'task-123-fix-branch')
        self.assertEqual(self.git('rev-parse', 'HEAD'), target)
        self.assertTrue((self.root / pipe.name).is_fifo())
        self.assertTrue((self.root / empty.name).is_dir())

    def test_ordinary_checkout_refuses_occupied_gitlinks_in_either_branch(self):
        vendor = self.slot / 'vendor'
        branch = 'task-123-fix-branch'
        self.git('update-index', '--add', '--cacheinfo', f'160000,{self.base},vendor')
        self.git('commit', '-m', 'track an uninitialized gitlink')
        gitlink_head = self.git('rev-parse', 'HEAD')
        self.git('push', 'origin', 'main')
        self.git('switch', '-c', branch)
        self.git('rm', '--cached', 'vendor')
        if vendor.is_dir():
            vendor.rmdir()
        vendor.write_text('replacement file')
        self.git('add', 'vendor')
        self.git('commit', '-m', 'replace gitlink with file')
        replacement_head = self.git('rev-parse', 'HEAD')
        self.git('push', 'origin', 'HEAD')
        self.git('switch', 'main')

        vendor.mkdir(exist_ok=True)
        (vendor / 'local').write_text('kept')
        os.mkfifo(vendor / 'pipe')
        (vendor / 'empty').mkdir()
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                with self.assertRaisesRegex(ValueError, "occupied submodule path 'vendor'; move"):
                    self.prepare(dry_run=dry_run)
                self.assertEqual(self.git('rev-parse', 'HEAD'), gitlink_head)
                self.assertEqual((vendor / 'local').read_text(), 'kept')
                self.assertTrue((vendor / 'pipe').is_fifo())
                self.assertTrue((vendor / 'empty').is_dir())

        vendor.rename(self.root / 'saved-vendor')
        vendor.write_text('user file at HEAD gitlink path')
        for dry_run in (True, False):
            with self.subTest(head_gitlink_file=True, dry_run=dry_run):
                with self.assertRaisesRegex(ValueError, "occupied submodule path 'vendor'; move"):
                    self.prepare(dry_run=dry_run)
                self.assertEqual(self.git('rev-parse', 'HEAD'), gitlink_head)
                self.assertEqual(vendor.read_text(), 'user file at HEAD gitlink path')
        vendor.rename(self.root / 'saved-file')

        vendor.mkdir()
        self.assertEqual(self.prepare(), branch)
        self.assertEqual(self.git('rev-parse', 'HEAD'), replacement_head)
        self.assertEqual(vendor.read_text(), 'replacement file')
        self.git('branch', 'task-124-fix-branch', 'main')
        for dry_run in (True, False):
            with self.subTest(destination_gitlink=True, dry_run=dry_run):
                with self.assertRaisesRegex(ValueError, "occupied submodule path 'vendor'; move"):
                    launcher._prepare_branch(self.c, 'TASK-124', self.pad_item, str(self.slot), dry_run=dry_run)
                self.assertEqual(self.git('rev-parse', 'HEAD'), replacement_head)
                self.assertEqual(vendor.read_text(), 'replacement file')

    def test_ordinary_checkout_refuses_git_context_redirection_before_dirty_status(self):
        other = self.root / 'other'
        self.git('clone', '--branch', 'main', str(self.remote), str(other))
        (other / 'file').write_text('uncommitted elsewhere')
        for dry_run in (True, False):
            for key, value in (('GIT_WORK_TREE', other), ('GIT_DIR', other / '.git')):
                with self.subTest(key=key, dry_run=dry_run), patch.dict(os.environ, {key: str(value)}):
                    with self.assertRaisesRegex(ValueError, 'Git environment overrides.*' + key):
                        self.prepare(dry_run=dry_run)
        self.git('config', 'core.worktree', str(other))
        for dry_run in (True, False):
            with self.subTest(core_worktree=True, dry_run=dry_run):
                with self.assertRaisesRegex(ValueError, 'refuses configured core.worktree'):
                    self.prepare(dry_run=dry_run)
        self.git('config', '--unset', 'core.worktree')
        self.assertEqual(self.git('rev-parse', 'HEAD').strip(), self.base)
        self.assertEqual(self.git('branch', '--list', 'task-123-fix-branch'), '')
        self.assertEqual((other / 'file').read_text(), 'uncommitted elsewhere')
        self.assertEqual((self.slot / 'file').read_text(), 'base')

    def test_ordinary_fetch_keeps_ssh_command_but_refuses_repository_override(self):
        default_ssh = self.root / 'ssh'
        default_ssh.write_text('#!/bin/sh\nexit 97\n')
        default_ssh.chmod(0o755)
        custom_ssh = self.root / 'custom-ssh'
        custom_ssh.write_text('#!/bin/sh\nexec git-upload-pack ' + shlex.quote(str(self.remote)) + '\n')
        custom_ssh.chmod(0o755)
        tracking = 'refs/remotes/origin/main'
        self.git('remote', 'set-url', 'origin', 'ssh://fixture.invalid/repo')
        self.git('update-ref', '-d', tracking)

        with patch.dict(os.environ, PATH=f'{self.root}{os.pathsep}{os.environ["PATH"]}',
                        GIT_SSH_COMMAND=shlex.quote(str(custom_ssh)), GIT_SSH_VARIANT='simple'):
            with patch.dict(os.environ, GIT_DIR=str(self.remote)):
                with self.assertRaisesRegex(ValueError, 'Git environment overrides.*GIT_DIR'):
                    self.prepare(dry_run=True)
            self.assertEqual(self.git('for-each-ref', '--format=%(refname)', tracking), '')
            self.assertEqual(self.prepare(), 'task-123-fix-branch')
        self.assertEqual(self.git('rev-parse', tracking).strip(), self.base)
        self.assertEqual(self.git('rev-parse', 'HEAD').strip(), self.base)

    def link_scratch_git_directory(self):
        return link_scratch_git_directory(self.slot, self.root)

    def test_ordinary_checkout_refuses_stale_linked_gitdir_and_accepts_matching_backlink(self):
        admin = self.link_scratch_git_directory()
        backlink = admin / 'gitdir'
        backlink.write_text(str(self.root / 'sibling' / '.git') + '\n')
        # Git discovers the slot root despite the other checkout's admin directory.
        self.assertEqual(self.git('rev-parse', '--show-toplevel').strip(), str(self.slot))
        original_index = (admin / 'index').read_bytes()
        with self.assertRaisesRegex(ValueError, 'backlink does not name this lane'):
            self.prepare()
        self.assertEqual((admin / 'HEAD').read_text(), 'ref: refs/heads/main\n')
        self.assertEqual((admin / 'index').read_bytes(), original_index)

        backlink.write_text(str(self.slot / '.git') + '\n')
        self.assertEqual(self.prepare(), 'task-123-fix-branch')
        self.assertEqual(self.git('rev-parse', 'HEAD').strip(), self.base)

    def test_ordinary_checkout_pins_commit_when_a_shared_tracking_ref_advances(self):
        self.git('switch', '-c', 'later')
        (self.slot / 'cache').write_text('published')
        self.git('add', 'cache')
        self.git('commit', '-m', 'track cache as a file')
        later = self.git('rev-parse', 'HEAD').strip()
        self.git('switch', 'main')
        (self.slot / 'cache').mkdir()
        run = launcher.run

        def advance_after_scan(args, *rest, **kwargs):
            if args[:2] == ['git', 'read-tree']:
                self.git('update-ref', 'refs/remotes/origin/main', later)
            return run(args, *rest, **kwargs)

        with patch.object(launcher, 'run', side_effect=advance_after_scan):
            self.assertEqual(self.prepare(), 'task-123-fix-branch')
        self.assertEqual(self.git('rev-parse', 'refs/remotes/origin/main').strip(), later)
        self.assertEqual(self.git('rev-parse', 'HEAD').strip(), self.base)
        self.assertTrue((self.slot / 'cache').is_dir())

    def test_ordinary_checkout_withholds_remote_only_task_without_creating_branch_or_config(self):
        branch = 'task-123-fix-branch'
        self.git('switch', '-c', 'pushed-task')
        (self.slot / 'extra').write_text('published')
        self.git('add', 'extra')
        self.git('commit', '-m', 'publish task change')
        target = self.git('rev-parse', 'HEAD')
        self.git('push', 'origin', f'HEAD:refs/heads/{branch}')
        self.git('switch', 'main')
        self.git('tag', f'origin/{branch}', self.base)
        before = self.git('config', '--local', '--list')
        recovery = f'git switch --no-overwrite-ignore -c {branch} --track refs/remotes/origin/{branch}'

        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                with self.assertRaisesRegex(ValueError, f'exists only on origin.*{recovery}'):
                    self.prepare(dry_run=dry_run)
                self.assertEqual(self.git('branch', '--show-current').strip(), 'main')
                self.assertEqual(self.git('branch', '--list', branch), '')
                self.assertEqual(self.git('config', '--local', '--list'), before)
                self.assertFalse((self.slot / 'extra').exists())

        self.git(*recovery.split()[1:])
        self.git('switch', 'main')
        self.assertEqual(self.prepare(), branch)
        self.assertEqual(self.git('rev-parse', 'HEAD'), target)
        self.assertEqual(self.git('rev-parse', '--symbolic-full-name', '@{upstream}').strip(),
                         f'refs/remotes/origin/{branch}')

    def test_ordinary_checkout_accepts_tracked_case_rename(self):
        path = self.slot / 'Guide.md'
        path.write_text('guide')
        if not (self.slot / 'guide.md').exists():
            self.skipTest('scratch worktree filesystem is case-sensitive')
        self.git('add', 'Guide.md')
        self.git('commit', '-m', 'track mixed-case guide')
        self.git('push', 'origin', 'main')
        self.git('switch', '-c', 'task-123-fix-branch')
        self.git('mv', 'Guide.md', 'rename-hop')
        self.git('mv', 'rename-hop', 'guide.md')
        self.git('commit', '-m', 'change filename case')
        target = self.git('rev-parse', 'HEAD')
        self.git('push', 'origin', 'HEAD')
        self.git('switch', 'main')
        self.assertEqual(self.prepare(dry_run=True), 'task-123-fix-branch')
        self.assertEqual(self.prepare(), 'task-123-fix-branch')
        self.assertEqual(self.git('rev-parse', 'HEAD'), target)
        self.assertEqual((self.slot / 'guide.md').read_text(), 'guide')

    def test_ordinary_checkout_does_not_exempt_untracked_hardlink_to_a_tracked_file(self):
        self.git('switch', '-c', 'task-123-fix-branch')
        alias = self.slot / 'alias'
        alias.write_text('published')
        self.git('add', 'alias')
        self.git('commit', '-m', 'track target alias')
        self.git('push', 'origin', 'HEAD')
        self.git('switch', 'main')
        (self.slot / '.git/info/exclude').write_text('alias\n')
        os.link(self.slot / 'file', alias)

        with self.assertRaisesRegex(ValueError, "would overwrite.*'alias'"):
            self.prepare()
        self.assertEqual(self.git('branch', '--show-current').strip(), 'main')
        self.assertTrue(alias.samefile(self.slot / 'file'))
        self.assertEqual(alias.read_text(), 'base')

    def test_ordinary_checkout_does_not_read_unrelated_ignored_directory(self):
        cache = self.slot / 'cache'
        cache.mkdir()
        (cache / 'tracked').write_text('published')
        self.git('add', 'cache')
        self.git('commit', '-m', 'track cache directory')
        self.git('push', 'origin', 'main')
        branch = 'task-123-fix-branch'
        self.git('switch', '-c', branch)
        self.git('rm', 'cache/tracked')
        cache.write_text('replacement file')
        self.git('add', 'cache')
        self.git('commit', '-m', 'replace cache directory')
        self.git('push', 'origin', 'HEAD')
        self.git('switch', 'main')
        ignored = self.slot / 'private-cache'
        (self.slot / '.git/info/exclude').write_text('private-cache/\n')
        ignored.mkdir()
        (ignored / 'local').write_text('untouched')
        ignored.chmod(0)
        self.addCleanup(ignored.chmod, 0o700)

        self.assertEqual(self.prepare(), branch)
        self.assertEqual(cache.read_text(), 'replacement file')
        ignored.chmod(0o700)
        self.assertEqual((ignored / 'local').read_text(), 'untouched')

    def test_ordinary_checkout_preserves_disjoint_entries_in_shared_directory(self):
        self.git('switch', '-c', 'task-123-fix-branch')
        cache = self.slot / 'cache'
        cache.mkdir()
        (cache / 'published').write_text('target')
        self.git('add', 'cache')
        self.git('commit', '-m', 'add target path within cache')
        self.git('push', 'origin', 'HEAD')
        self.git('switch', 'main')
        cache.mkdir()
        pipe = cache / 'pipe'
        os.mkfifo(pipe)
        (cache / 'empty').mkdir()

        self.assertEqual(self.prepare(), 'task-123-fix-branch')
        self.assertEqual((cache / 'published').read_text(), 'target')
        self.assertTrue(pipe.is_fifo())
        self.assertTrue((cache / 'empty').is_dir())

    def test_ordinary_checkout_preserves_ignored_file_saved_after_preflight(self):
        branch = 'task-123-fix-branch'
        self.git('switch', '-c', branch)
        local = self.slot / 'user.env'
        local.write_text('published')
        self.git('add', 'user.env')
        self.git('commit', '-m', 'track environment example')
        self.git('push', 'origin', 'HEAD')
        self.git('switch', 'main')
        (self.slot / '.git/info/exclude').write_text('user.env\n')
        run = launcher.run

        def save_before_switch(args, *rest, **kwargs):
            if args[:2] == ['git', 'switch']:
                local.write_text('local bytes')
            return run(args, *rest, **kwargs)

        with patch.object(launcher, 'run', side_effect=save_before_switch), self.assertRaises(CommandError):
            self.prepare()
        self.assertEqual(self.git('branch', '--show-current').strip(), 'main')
        self.assertEqual(local.read_text(), 'local bytes')

    def test_rules_preflight_preserves_untracked_ignored_and_absolute_files(self):
        (self.slot / '.git/info/exclude').write_text('ignored-rules\n')
        paths = [self.slot / 'user-rules', self.slot / 'ignored-rules', self.root / 'private-rules']
        for path in paths:
            path.write_text('user instructions')
            self.c['builder'] = {'rules_file': str(path) if path.parent == self.root else path.name}
            branch = self.prepare(dry_run=True)
            self.assertEqual(branch, 'task-123-fix-branch')
            self.assertEqual(path.read_text(), 'user instructions')
            self.assertEqual(self.git('branch', '--show-current').strip(), 'main')

    def test_rules_added_on_target_are_available_but_removed_rules_refuse(self):
        self.git('switch', '-c', 'task-123-fix-branch')
        self.git('rm', 'file')
        (self.slot / 'new-rules').write_text('new instructions')
        self.git('add', 'new-rules')
        self.git('commit', '-m', 'replace rules')
        self.git('push', 'origin', 'HEAD')
        self.git('switch', 'main')
        self.c['builder'] = {'rules_file': 'new-rules'}
        self.assertEqual(self.prepare(dry_run=True), 'task-123-fix-branch')
        self.assertFalse((self.slot / 'new-rules').exists())
        self.c['builder']['rules_file'] = 'file'
        with self.assertRaisesRegex(ValueError, 'rules_file would be absent'):
            launcher._prepare_branch(self.c, 'TASK-123', {'title': 'Fix branch!'},
                                     str(self.slot), dry_run=True)
        self.assertEqual((self.slot / 'file').read_text(), 'base')
        self.assertEqual(self.git('branch', '--show-current').strip(), 'main')

    def test_rules_symlinks_resolve_against_target_not_current_files(self):
        self.git('switch', '-c', 'task-123-fix-branch')
        (self.slot / 'rules-link').symlink_to('file')
        (self.slot / 'bad-link').symlink_to('missing')
        (self.slot / 'loop-link').symlink_to('loop-link')
        self.git('add', 'rules-link', 'bad-link', 'loop-link')
        self.git('commit', '-m', 'rules links')
        self.git('push', 'origin', 'HEAD')
        self.git('switch', 'main')
        self.c['builder'] = {'rules_file': 'rules-link'}
        self.assertEqual(self.prepare(dry_run=True), 'task-123-fix-branch')
        for name in ('bad-link', 'loop-link'):
            self.c['builder']['rules_file'] = name
            with self.assertRaisesRegex(ValueError, 'rules_file would be absent'):
                launcher._prepare_branch(self.c, 'TASK-123', {'title': 'Fix branch!'},
                                         str(self.slot), dry_run=True)
        self.assertEqual(self.git('branch', '--show-current').strip(), 'main')

    def test_preserved_rules_symlinks_cannot_hide_deleted_target_files(self):
        self.git('switch', '-c', 'task-123-fix-branch')
        self.git('rm', 'file')
        self.git('commit', '-m', 'remove instructions')
        self.git('push', 'origin', 'HEAD')
        self.git('switch', 'main')
        links = [self.slot / 'user-rules', self.root / 'external-rules']
        for path in links:
            path.symlink_to(self.slot / 'file')
            self.c['builder'] = {'rules_file': str(path)}
            self.assertTrue(path.is_file())
            with self.assertRaisesRegex(ValueError, 'rules_file would be absent'):
                launcher._prepare_branch(self.c, 'TASK-123', {'title': 'Fix branch!'},
                                         str(self.slot), dry_run=True)
            self.assertTrue(path.is_symlink())
        self.assertEqual((self.slot / 'file').read_text(), 'base')
        self.assertEqual(self.git('branch', '--show-current').strip(), 'main')

    def test_rules_parent_components_require_real_target_directories(self):
        self.git('switch', '-c', 'task-123-fix-branch')
        (self.slot / 'bad-rules').symlink_to('missing/../file')
        (self.slot / 'good-rules').symlink_to('present/../file')
        (self.slot / 'present').mkdir()
        (self.slot / 'present/kept').write_text('kept')
        self.git('add', 'bad-rules', 'good-rules', 'present')
        self.git('commit', '-m', 'rules paths with parent components')
        self.git('push', 'origin', 'HEAD')
        self.git('switch', 'main')
        self.c['builder'] = {'rules_file': 'bad-rules'}
        with self.assertRaisesRegex(ValueError, 'rules_file would be absent'):
            launcher._prepare_branch(self.c, 'TASK-123', {'title': 'Fix branch!'},
                                     str(self.slot), dry_run=True)
        self.c['builder']['rules_file'] = 'good-rules'
        self.assertEqual(self.prepare(dry_run=True), 'task-123-fix-branch')
        self.assertEqual(self.git('branch', '--show-current').strip(), 'main')

    def test_same_ref_dirty_unpushed_recovery_preserves_everything(self):
        for branch, previous_ref in (('task-123-original-title', 'TASK-122'),
                                     ('custom-existing-branch', 'TASK-123')):
            with self.subTest(branch=branch):
                self.git('switch', '-c', branch)
                self.git('commit', '--allow-empty', '-m', 'private WIP')
                state.write(self.c, 'launches', {str(self.slot): {'ref': previous_ref}})
                (self.slot / 'file').write_text('staged WIP')
                self.git('add', 'file')
                (self.slot / 'file').write_text('unstaged WIP')
                (self.slot / 'untracked').write_bytes(b'private\\x00bytes')
                before = {name: self.git(*args) for name, args in (
                    ('head', ('rev-parse', 'HEAD')),
                    ('index', ('diff', '--cached')),
                    ('worktree', ('diff',)),
                    ('status', ('status', '--porcelain')))}
                # Fetch would fail; same-ref recovery must not need the network.
                self.git('remote', 'set-url', 'origin', str(self.root / 'absent-origin'))
                with self.assertRaisesRegex(ValueError, 'uncommitted tracked'):
                    self.prepare()
                for name, args in (('head', ('rev-parse', 'HEAD')),
                                   ('index', ('diff', '--cached')),
                                   ('worktree', ('diff',)),
                                   ('status', ('status', '--porcelain'))):
                    self.assertEqual(self.git(*args), before[name])
                self.assertEqual((self.slot / 'untracked').read_bytes(), b'private\\x00bytes')
                self.assertEqual(self.git('branch', '--show-current').strip(), branch)
                self.git('add', '.')
                self.git('commit', '--allow-empty', '-m', 'retain fixture WIP')

    def test_merged_previous_branch_starts_at_fetched_main(self):
        self.git('switch', '-c', 'task-122-old')
        self.commit()
        self.git('push', 'origin', 'HEAD')
        self.git('switch', 'main')
        self.git('merge', '--ff-only', 'task-122-old')
        self.git('push', 'origin', 'main')
        self.git('switch', 'task-122-old')
        expected = self.git('rev-parse', 'origin/main').strip()
        self.assertEqual(self.prepare(), 'task-123-fix-branch')
        self.assertEqual(self.git('rev-parse', 'HEAD').strip(), expected)
        self.assertEqual(self.git('branch', '--show-current').strip(), 'task-123-fix-branch')

    def test_new_branch_uses_tracking_main_despite_short_tags(self):
        self.enterContext(patch.object(launcher, '_check_launch_origin'))  # Local bare origin.
        # Push by URL so the lane tracking ref stays stale until preparation fetches.
        (self.slot / 'rules').write_text('instructions')
        self.git('add', 'rules')
        self.git('commit', '-m', 'add rules on main')
        self.git('push', str(self.remote), 'HEAD:refs/heads/main')
        expected = self.git('rev-parse', 'HEAD')
        self.git('branch', 'lane', self.base)
        self.git('tag', 'main', self.base)
        self.git('tag', 'origin/main', self.base)
        self.git('config', 'core.warnAmbiguousRefs', 'false')
        self.c['builder'] = {'rules_file': 'rules'}
        for mode, ref in (('legacy', 'TASK-123'), ('log', 'TASK-124')):
            with self.subTest(mode=mode):
                self.c['lane_log'] = mode
                self.git('switch', 'lane')
                item = {'title': 'Fix branch!'}
                branch, _, _, _ = launcher._prepare_branch(self.c, ref, item, str(self.slot), dry_run=True)
                self.assertEqual(self.git('symbolic-ref', 'HEAD').strip(), 'refs/heads/lane')
                self.assertEqual(self.git('rev-parse', 'HEAD').strip(), self.base)
                self.assertEqual(self.git('status', '--porcelain'), '')
                launcher._prepare_branch(self.c, ref, item, str(self.slot))
                self.assertEqual(self.git('symbolic-ref', 'HEAD').strip(), f'refs/heads/{branch}')
                self.assertEqual(self.git('rev-parse', 'HEAD'), expected)
                self.assertEqual((self.slot / 'rules').read_text(), 'instructions')

    def test_missing_main_tracking_ref_refuses_without_checkout(self):
        self.git('push', 'origin', 'HEAD:refs/heads/old-main')
        self.git('--git-dir=' + str(self.remote), 'symbolic-ref', 'HEAD', 'refs/heads/old-main')
        self.git('push', 'origin', '--delete', 'main')
        self.git('tag', 'refs/remotes/origin/main')
        before = self.git('write-tree')
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                with self.assertRaisesRegex(ValueError, 'main tracking ref is missing or ambiguous'):
                    self.prepare(dry_run=dry_run)
                self.assertEqual(self.git('symbolic-ref', 'HEAD').strip(), 'refs/heads/main')
                self.assertEqual(self.git('write-tree'), before)
                self.assertEqual(self.git('branch', '--list', 'task-123-fix-branch'), '')
                self.assertEqual((self.slot / 'file').read_text(), 'base')

    def test_squash_merged_previous_branch_with_deleted_remote_is_safe(self):
        self.git('switch', '-c', 'task-122-old')
        self.commit()
        self.git('push', 'origin', 'HEAD')
        published = self.git('rev-parse', 'HEAD').strip()
        self.git('switch', 'main')
        self.git('merge', '--squash', 'task-122-old')
        self.git('commit', '-m', 'squash publication')
        self.git('push', 'origin', 'main')
        self.git('push', 'origin', '--delete', 'task-122-old')
        self.git('switch', 'task-122-old')
        def history(c, *args):
            return [{'headRefOid': published}] if args[args.index('--head') + 1] == 'task-122-old' else []
        with patch.object(launcher, 'gh', side_effect=history):
            self.assertEqual(self.prepare(), 'task-123-fix-branch')
        self.assertEqual(self.git('rev-parse', 'HEAD'), self.git('rev-parse', 'origin/main'))
        self.git('switch', 'task-122-old')
        self.git('commit', '--allow-empty', '-m', 'private after publication')
        with patch.object(launcher, 'gh', side_effect=history):
            with self.assertRaisesRegex(ValueError, 'unpushed'):
                self.prepare()
        self.assertEqual(self.git('branch', '--show-current').strip(), 'task-122-old')

    def piece_proof(self):
        return {'main_merge': self.base, 'main_repo_id': 123, 'pad_workspace': 'workspace',
                'pad_workspace_id': 'workspace-id', 'pad_item_id': 'item-id'}

    def plan_piece(self, *, retired=False):
        # These branch/pin tests use a local transport; restart tests exercise URL validation.
        self.enterContext(patch.object(launcher, '_check_launch_origin'))
        self.git('switch', '-c', 'task-123-previous')
        state.write(self.c, 'launches', {str(self.slot): {'id': '100', 'ref': 'TASK-123'}})
        piece = 'task-123-piece-100'
        state.write(self.c, 'retirements', {str(self.slot): {
            'launch_id': '100', 'next_ref': 'TASK-123', 'next_piece_branch': piece,
            'completion': self.piece_proof(),
            'stage': 'shell-verified' if retired else 'exit-attempted', 'retired': retired}})
        return piece

    def test_recovered_piece_plan_requires_its_workspace_and_exact_current_item(self):
        piece = self.plan_piece(retired=True)
        for config_change, item_change, error in (
                ({'pad_workspace': 'other'}, {'workspace_id': 'other-id', 'id': 'other-item'},
                 'configured Pad workspace does not match'),
                ({}, {'id': 'replaced-item'}, 'current Pad item does not match')):
            with self.subTest(error=error), patch.dict(self.c, config_change), patch.dict(self.pad_item, item_change):
                with self.assertRaisesRegex(ValueError, error):
                    self.prepare()
                self.assertEqual(self.git('branch', '--show-current').strip(), 'task-123-previous')
                self.assertEqual(self.git('branch', '--list', piece), '')
        self.assertEqual(self.prepare(), piece)

    def test_pre_upgrade_piece_plan_needs_main_reconciliation_not_replay(self):
        from fleet import dispatcher

        piece = self.plan_piece(retired=True)
        slot = str(self.slot)
        launches = state.read(self.c, 'launches')
        launches[slot]['worktree'] = {'path': slot}
        state.write(self.c, 'launches', launches)
        retirements = state.read(self.c, 'retirements')
        retirements[slot]['completion'] = {'main_merge': self.base, 'main_repo_id': 123}
        state.write(self.c, 'retirements', retirements)
        self.c.update(builder={'slots': [slot]}, coordinator={'terminal': 'main'})
        with self.assertRaisesRegex(ValueError, 'fresh-piece plan has no Pad identity'):
            self.prepare()
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE='main'), \
                patch.object(dispatcher.health, 'collect', return_value={'builders': []}):
            receipt = dispatcher.reconcile(self.c, slot, '100', 'Verified exit, keeping the previous branch',
                                           clear_fresh_plan=True)
        self.assertEqual(receipt['abandoned_fresh_plan']['branch'], piece)
        self.assertEqual(self.prepare(), 'task-123-previous')
        self.assertEqual(self.git('branch', '--list', piece), '')

    def test_recovered_piece_plan_refuses_complete_and_incomplete_parks(self):
        from fleet import cli, dispatcher, parking

        piece = self.plan_piece()
        slot, ref, launch_id = str(self.slot), 'TASK-123', '100'
        branch = 'task-123-previous'
        launch = {'id': launch_id, 'ref': ref, 'at': 1, 'terminal': 'builder',
                  'pad_workspace': 'workspace', 'pad_workspace_id': 'workspace-id', 'pad_item_id': 'item-id',
                  'terminal_incarnation_id': 'incarnation', 'worktree': {'path': slot}}
        self.c['pad_workspace'] = 'workspace'
        self.c['builder'] = {'slots': [slot]}
        self.c['coordinator'] = {'terminal': 'main'}
        state.write(self.c, 'launches', {slot: launch})
        state.write(self.c, 'reconciliations', {launch_id: {'launch_id': launch_id, 'slot': slot}})
        receipt = {'launch_id': launch_id, 'ref': ref, 'slot': slot, 'at': 2, 'terminal': 'builder',
                   'terminal_incarnation_id': 'incarnation', 'attempt': launch_id, 'branch': branch,
                   'head': self.base, 'resume_note': 'resume', 'message_id': 'park-message',
                   'recorded': True, 'body': 'Parked published WIP'}
        state.write(self.c, f'threads-{ref}', {ref: {'attempts': {launch_id: {
            'attempt_id': launch_id, 'branch': branch, 'terminal': 'builder', 'slot': slot,
            'settled': True, 'settled_at': 2, 'result': receipt['body']}}}})

        for record in (receipt, {'status': 'sending'}, {}):
            with self.subTest(record=record):
                state.write(self.c, 'parks', {launch_id: record})
                if record is receipt:
                    self.assertEqual(parking.completion(self.c, ref, launch)['park'], receipt)
                with self.assertRaisesRegex(ValueError, 'stale fresh-piece plan plus PARK record'):
                    self.prepare()
                self.assertEqual(self.git('branch', '--show-current').strip(), branch)
                self.assertEqual(self.git('branch', '--list', piece), '')
        retirements = state.read(self.c, 'retirements')
        args = ['fleet', 'reconcile', '--slot', slot, '--launch', launch_id,
                '--clear-fresh-plan', '--evidence', 'verified old process exit and clean shell']
        with patch('fleet.config.load', return_value=self.c), patch.object(sys, 'argv', args), \
                patch.dict(os.environ, ORCA_TERMINAL_HANDLE='main'), \
                patch.object(dispatcher.health, 'collect', return_value={'builders': []}):
            state.write(self.c, 'parks', {})
            with redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(cli.main(), 2)
            self.assertIn('requires a PARK record', errors.getvalue())

            state.write(self.c, 'parks', {launch_id: receipt})
            state.write(self.c, 'retirements', {})
            with redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(cli.main(), 2)
            self.assertIn('requires the exact current fresh-piece plan', errors.getvalue())
            self.assertEqual(self.prepare(), branch)

            state.write(self.c, 'retirements', retirements)
            with patch.dict(os.environ, ORCA_TERMINAL_HANDLE='builder'), redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(cli.main(), 2)
            self.assertIn('requires the configured Main terminal', errors.getvalue())
            fsync = os.fsync

            def fail_sync(fd):
                if stat.S_ISDIR(os.fstat(fd).st_mode):
                    self.assertEqual(state.read(self.c, 'reconciliations')[launch_id]
                                     ['abandoned_fresh_plan']['branch'], piece)
                    raise OSError('injected reconciliation directory sync failure')
                fsync(fd)

            with patch.object(os, 'fsync', side_effect=fail_sync), \
                    redirect_stderr(io.StringIO()) as errors, redirect_stdout(io.StringIO()) as result:
                self.assertEqual(cli.main(), 2)
            self.assertIn('injected reconciliation directory sync failure', errors.getvalue())
            self.assertEqual(result.getvalue(), '')
            with redirect_stdout(io.StringIO()) as result:
                self.assertEqual(cli.main(), 0)
            self.assertEqual(json.loads(result.getvalue())['abandoned_fresh_plan']['branch'], piece)
            dispatcher.reconcile(self.c, slot, launch_id, 'verified shell again')
            self.assertEqual(self.prepare(), branch)
        self.assertEqual(state.read(self.c, 'retirements'), retirements)
        self.assertEqual(state.read(self.c, 'parks'), {launch_id: receipt})
        self.assertEqual(self.git('branch', '--list', piece), '')

    def test_reconciled_same_ref_retirement_recovers_post_checkout_failure(self):
        piece = self.plan_piece()
        state.write(self.c, 'reconciliations', {'100': {'launch_id': '100', 'slot': str(self.slot)}})
        hook = self.slot / '.git/hooks/post-checkout'
        hook.write_text('#!/bin/sh\nexit 1\n')
        hook.chmod(0o755)
        with self.assertRaises(CommandError):
            self.prepare()
        self.assertEqual(self.git('branch', '--show-current').strip(), piece)
        self.assertEqual(self.git('rev-parse', 'HEAD'), self.git('rev-parse', 'origin/main'))
        hook.unlink()
        self.git('remote', 'set-url', 'origin', str(self.root / 'absent-origin'))
        self.assertEqual(self.prepare(), piece)

    def test_next_piece_refuses_git_worktree_override_in_recovery(self):
        piece = self.plan_piece(retired=True)
        other = self.root / 'other'
        self.git('clone', '--branch', 'main', str(self.remote), str(other))
        with patch.dict(os.environ, GIT_WORK_TREE=str(other)):
            with self.assertRaisesRegex(ValueError, 'Git environment overrides.*GIT_WORK_TREE'):
                self.prepare()
        self.assertEqual(self.git('branch', '--show-current').strip(), 'task-123-previous')
        self.assertEqual(self.git('branch', '--list', piece), '')

    def test_next_piece_refuses_configured_worktree_outside_lane(self):
        piece = self.plan_piece(retired=True)
        other = self.root / 'other'
        self.git('clone', '--branch', 'main', str(self.remote), str(other))
        self.git('config', 'core.worktree', str(other))
        self.assert_piece_refuses(piece, 'next-piece Git worktree is not the configured lane')

    def test_no_switch_refuses_ambient_redirection_even_if_sibling_is_clean(self):
        branch = 'task-123-fix-branch'
        self.git('switch', '-c', branch)
        (self.slot / 'file').write_text('staged user work')
        self.git('add', 'file')
        other = self.root / 'other'
        self.git('clone', '--branch', 'main', str(self.remote), str(other))
        self.git('-C', str(other), 'switch', '--detach')

        for overrides in ({'GIT_DIR': str(other / '.git'), 'GIT_WORK_TREE': str(other)},
                          {'GIT_INDEX_FILE': str(other / '.git/index')}):
            for dry_run in (True, False):
                with self.subTest(overrides=overrides, dry_run=dry_run), patch.dict(os.environ, overrides):
                    with self.assertRaisesRegex(ValueError, 'Git environment overrides'):
                        self.prepare(dry_run=dry_run)
        with self.assertRaisesRegex(ValueError, 'uncommitted tracked work'):
            self.prepare()
        self.assertEqual(self.git('branch', '--show-current').strip(), branch)
        self.assertEqual(self.git('show', ':file').strip(), 'staged user work')

    def test_no_switch_allows_worktree_local_core_worktree_only_for_lane(self):
        branch = 'task-123-fix-branch'
        self.git('switch', '-c', branch)
        self.link_scratch_git_directory()
        self.git('config', 'extensions.worktreeConfig', 'true')
        self.git('config', '--worktree', 'core.worktree', str(self.slot))
        (self.slot / 'saved-notes').write_text('local only')

        prepared, (paths, _count), _, _ = launcher._prepare_branch(self.c, 'TASK-123', self.pad_item, str(self.slot))
        self.assertEqual(prepared, branch)
        self.assertIn('saved-notes', paths)

        other = self.root / 'other'
        other.mkdir()
        self.git('config', '--worktree', 'core.worktree', str(other))
        with self.assertRaisesRegex(ValueError, 'Git worktree is not the configured lane'):
            self.prepare()

    def test_next_piece_accepts_worktree_local_core_worktree_pointing_to_lane(self):
        piece = self.plan_piece(retired=True)
        self.link_scratch_git_directory()
        self.git('config', 'extensions.worktreeConfig', 'true')
        self.git('config', '--worktree', 'core.worktree', str(self.slot))
        self.assertEqual(self.prepare(dry_run=True, next_piece_branch=piece,
                                      next_piece_candidates=(self.piece_proof(),)), piece)
        self.assertEqual(self.git('branch', '--show-current').strip(), 'task-123-previous')
        self.assertEqual(self.prepare(), piece)
        self.assertEqual(self.git('rev-parse', 'HEAD'), self.git('rev-parse', 'origin/main'))

    def test_next_piece_rechecks_collisions_if_main_advances_after_preflight(self):
        piece = self.plan_piece(retired=True)
        self.git('switch', 'main')
        (self.slot / 'cache').write_text('published')
        self.git('add', 'cache')
        self.git('commit', '-m', 'replace cache directory')
        latest = self.git('rev-parse', 'HEAD').strip()
        self.git('switch', 'task-123-previous')
        cache = self.slot / 'cache'
        cache.mkdir()
        fifo = cache / 'local-pipe'
        os.mkfifo(fifo)
        pinned = (self.piece_proof(),)
        self.assertEqual(self.prepare(
            dry_run=True, next_piece_branch=piece, next_piece_candidates=pinned), piece)

        self.git('push', 'origin', 'main')
        with self.assertRaisesRegex(ValueError, "would overwrite.*'cache/local-pipe'"):
            self.prepare()
        self.assertTrue(fifo.is_fifo())
        self.assertEqual(self.git('branch', '--list', piece), '')
        self.assertEqual(self.git('branch', '--show-current').strip(), 'task-123-previous')

        fifo.rename(self.root / 'preserved-pipe')
        empty = cache / 'local/nested'
        empty.mkdir(parents=True)
        self.assert_piece_refuses(piece, "would overwrite.*'cache/local/nested'")
        self.assertTrue(empty.is_dir())

        cache.rename(self.root / 'preserved-cache')
        self.assertEqual(self.prepare(), piece)
        self.assertEqual(self.git('rev-parse', 'HEAD').strip(), latest)
        self.assertTrue((self.root / 'preserved-pipe').is_fifo())
        self.assertTrue((self.root / 'preserved-cache/local/nested').is_dir())

    def test_next_piece_checks_alias_on_case_insensitive_worktree(self):
        alias = self.slot / 'Build.env'
        alias.write_text('local bytes')
        if not (self.slot / 'build.env').exists():
            self.skipTest('scratch worktree filesystem is case-sensitive')
        alias.rename(self.root / 'saved-env')
        piece = self.plan_piece(retired=True)
        self.git('switch', 'main')
        (self.slot / 'build.env').write_text('published')
        self.git('add', 'build.env')
        self.git('commit', '-m', 'track build environment')
        self.git('push', 'origin', 'main')
        self.git('switch', 'task-123-previous')
        (self.slot / '.git/info/exclude').write_text('*.env\n')
        (self.root / 'saved-env').rename(alias)
        self.assert_piece_refuses(piece, "would overwrite.*'Build.env'")
        self.assertEqual(alias.read_text(), 'local bytes')

    def test_next_piece_refuses_changes_made_by_successful_checkout_hook(self):
        piece = self.plan_piece(retired=True)
        hook = self.slot / '.git/hooks/post-checkout'
        hook.write_text('#!/bin/sh\nprintf staged > file\ngit add file\nprintf unstaged > file\n')
        hook.chmod(0o755)
        with self.assertRaisesRegex(ValueError, 'checkout left uncommitted tracked work'):
            self.prepare()
        self.assertEqual(self.git('branch', '--show-current').strip(), piece)
        self.assertEqual(self.git('show', ':file'), 'staged')
        self.assertEqual((self.slot / 'file').read_text(), 'unstaged')

    def test_next_piece_does_not_create_branch_if_pin_directory_sync_fails(self):
        piece = self.plan_piece(retired=True)
        fsync = os.fsync

        def sync(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError('pin directory sync failed')
            return fsync(fd)

        with patch.object(os, 'fsync', side_effect=sync), \
                self.assertRaisesRegex(OSError, 'pin directory sync failed'):
            self.prepare()
        self.assertEqual(self.git('branch', '--show-current').strip(), 'task-123-previous')
        self.assertEqual(self.git('branch', '--list', piece), '')
        self.assertEqual(self.prepare(), piece)

    def test_retry_refuses_piece_with_additional_commits_without_moving_it(self):
        piece = self.plan_piece(retired=True)
        self.assertEqual(self.prepare(), piece)
        self.git('commit', '--allow-empty', '-m', 'local work on prepared branch')
        head = self.git('rev-parse', 'HEAD')
        with self.assertRaisesRegex(ValueError, 'outside its pinned base'):
            self.prepare()
        self.assertEqual(self.git('branch', '--show-current').strip(), piece)
        self.assertEqual(self.git('rev-parse', 'HEAD'), head)

    def test_checked_out_piece_name_without_a_pin_refuses(self):
        piece = self.plan_piece(retired=True)
        self.git('switch', '-c', piece)
        with self.assertRaisesRegex(ValueError, 'next-piece branch already exists'):
            self.prepare()

    def test_external_continuation_does_not_import_external_head_or_discard_lane_work(self):
        slug = 'task-123-previous'
        self.git('switch', '-c', slug)
        self.git('commit', '--allow-empty', '-m', 'unpublished lane commit')
        unpublished = self.git('rev-parse', 'HEAD')
        merge = {'launch_id': '100', 'repo_id': 123, 'pr_repo_id': 456, 'head_sha': 'f' * 40}

        # The fixture has a local origin; retain real fetch, ancestry and checkout.
        with patch.object(launcher, '_check_launch_origin'):
            with self.assertRaisesRegex(ValueError, 'unpublished|unpushed work'):
                self.prepare(merged_piece=merge)
            self.assertEqual(self.git('branch', '--show-current').strip(), slug)
            self.assertEqual(self.git('rev-parse', 'HEAD'), unpublished)

            self.git('push', 'origin', 'HEAD:main')
            piece = self.prepare(merged_piece=merge)
        self.assertEqual(piece, 'task-123-piece-100')
        self.assertEqual(self.git('rev-parse', 'HEAD'), unpublished)

    def test_next_piece_fetch_does_not_apply_configured_local_branch_mapping(self):
        piece = self.plan_piece(retired=True)
        self.git('switch', 'main')
        self.git('commit', '--allow-empty', '-m', 'local work on main')
        local_main = self.git('rev-parse', 'main')
        self.git('switch', 'task-123-previous')
        self.git('config', 'remote.origin.fetch', '+refs/heads/main:refs/heads/main')
        self.assertEqual(self.prepare(), piece)
        self.assertEqual(self.git('rev-parse', 'HEAD').strip(), self.base)
        self.assertEqual(self.git('rev-parse', 'main'), local_main)

    def test_next_piece_fetch_does_not_prune_local_tags(self):
        piece = self.plan_piece(retired=True)
        self.git('tag', 'local-keep')
        tagged = self.git('rev-parse', 'refs/tags/local-keep')
        self.git('config', 'fetch.prune', 'true')
        self.git('config', 'fetch.pruneTags', 'true')
        self.assertEqual(self.prepare(), piece)
        self.assertEqual(self.git('rev-parse', 'refs/tags/local-keep'), tagged)

    def add_piece_submodule(self):
        source = self.root / 'submodule-source'
        self.git('init', '-b', 'main', str(source))
        self.git('-C', str(source), 'config', 'user.email', 'test@example.invalid')
        self.git('-C', str(source), 'config', 'user.name', 'Test')
        (source / '.gitignore').write_text('notes\n')
        self.git('-C', str(source), 'add', '.gitignore')
        self.git('-C', str(source), 'commit', '-m', 'ignore local notes')
        self.git('-c', 'protocol.file.allow=always', 'submodule', 'add', str(source), 'sub')
        self.git('commit', '-m', 'add submodule')
        self.git('push', 'origin', 'main')

    def assert_piece_refuses(self, piece, reason):
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                with self.assertRaisesRegex(ValueError, reason):
                    if dry_run:
                        self.prepare(dry_run=True, next_piece_branch=piece,
                                     next_piece_candidates=(self.piece_proof(),))
                    else:
                        self.prepare()
        self.assertEqual(self.git('branch', '--show-current').strip(), 'task-123-previous')
        self.assertEqual(self.git('branch', '--list', piece), '')

    def test_next_piece_refuses_submodule_in_head_before_replacing_directory(self):
        self.add_piece_submodule()
        piece = self.plan_piece(retired=True)
        self.git('switch', 'main')
        self.git('rm', '-f', 'sub')
        (self.slot / 'sub').write_text('published')
        self.git('add', 'sub')
        self.git('commit', '-m', 'replace submodule')
        self.git('push', 'origin', 'main')
        self.git('switch', '--no-recurse-submodules', 'task-123-previous')
        self.git('-c', 'protocol.file.allow=always', 'submodule', 'update', '--init')
        notes = self.slot / 'sub' / 'notes'
        notes.write_text('private')
        self.assert_piece_refuses(piece, "doesn't support submodules; reconcile manually")
        self.assertEqual(notes.read_text(), 'private')

    def test_next_piece_refuses_submodule_in_main_even_when_not_populated(self):
        self.add_piece_submodule()
        self.git('switch', '--recurse-submodules', '--detach', self.base)
        piece = self.plan_piece(retired=True)
        self.assert_piece_refuses(piece, "doesn't support submodules; reconcile manually")

    def test_next_piece_refuses_populated_submodule_left_behind_by_checkout(self):
        self.add_piece_submodule()
        self.git('update-index', '--force-remove', 'sub')
        self.git('rm', '.gitmodules')
        self.git('commit', '-m', 'remove gitlink, leave local checkout')
        self.git('push', 'origin', 'main')
        self.assertTrue((self.slot / 'sub' / '.git').is_file())
        piece = self.plan_piece(retired=True)
        self.assert_piece_refuses(piece, "doesn't support submodules; reconcile manually")

    def test_next_piece_refuses_published_commit_with_replacement_tree(self):
        piece = self.plan_piece(retired=True)
        self.git('switch', 'main')
        self.commit()
        self.git('push', 'origin', 'main')
        published = self.git('rev-parse', 'HEAD').strip()
        replacement = self.git('commit-tree', f'{self.base}^{{tree}}', '-p', self.base, '-m', 'alternate tree').strip()
        self.git('switch', 'task-123-previous')
        self.git('replace', published, replacement)
        self.assert_piece_refuses(piece, 'does not support Git replace refs or grafts')
        self.assertEqual(self.git('rev-parse', f'refs/replace/{published}').strip(), replacement)

    def test_next_piece_refuses_grafts_without_rewriting_them(self):
        piece = self.plan_piece(retired=True)
        grafts = self.slot / '.git' / 'info' / 'grafts'
        contents = self.base + '\n'
        grafts.write_text(contents)
        self.assert_piece_refuses(piece, 'does not support Git replace refs or grafts')
        self.assertEqual(grafts.read_text(), contents)

    def test_next_piece_fetches_main_even_with_narrow_remote_refspec(self):
        piece = self.plan_piece(retired=True)
        self.git('push', 'origin', 'HEAD')
        self.git('config', 'remote.origin.fetch',
                 '+refs/heads/task-123-previous:refs/remotes/origin/task-123-previous')
        self.git('switch', 'main')
        self.git('commit', '--allow-empty', '-m', 'new remote main')
        self.git('push', 'origin', 'main')
        expected = self.git('rev-parse', 'HEAD')
        stale = self.git('rev-parse', 'origin/main')
        self.assertNotEqual(stale, expected)
        self.git('switch', 'task-123-previous')
        run = launcher.run

        def concurrent_fetch(argv, *args, **kwargs):
            result = run(argv, *args, **kwargs)
            if argv[:3] == ['git', 'fetch', '--no-tags']:
                self.git('fetch', 'origin', 'refs/heads/task-123-previous')
            return result

        with patch.object(launcher, 'run', side_effect=concurrent_fetch):
            self.assertEqual(self.prepare(), piece)
        self.assertNotEqual(self.git('rev-parse', 'FETCH_HEAD'), expected)
        self.assertEqual(self.git('rev-parse', 'HEAD'), expected)

    def test_same_ref_after_abandonment_starts_at_live_main_without_resetting_old_branch(self):
        self.c['lane_log'] = 'log'
        self.enterContext(patch.object(launcher, '_check_launch_origin'))  # Local bare origin.
        self.git('branch', 'task-123-fix-branch')
        self.commit()
        self.git('push', 'origin', 'main')
        main = self.git('rev-parse', 'HEAD').strip()
        self.git('switch', 'task-123-fix-branch')
        untracked = self.slot / 'user-work'
        untracked.write_text('keep')
        abandoned = {'launch_id': '100', 'branch': 'task-123-fix-branch'}
        for _ in range(2):
            branch, (paths, count), _, base = launcher._prepare_branch(
                self.c, 'TASK-123', {'title': 'Fix branch'}, str(self.slot), abandoned=abandoned,
            )
            self.assertEqual((branch, base, paths, count), ('task-123-after-100', main, ['user-work'], 1))
            self.assertEqual(self.git('rev-parse', branch).strip(), main)
            self.assertEqual(self.git('rev-parse', abandoned['branch']).strip(), self.base)
            self.assertEqual(untracked.read_text(), 'keep')

        self.git('switch', 'main')
        self.commit()
        self.git('push', 'origin', 'main')
        advanced = self.git('rev-parse', 'HEAD').strip()
        self.git('switch', branch)
        successor, _, _, base = launcher._prepare_branch(
            self.c, 'TASK-123', {'title': 'Fix branch'}, str(self.slot), abandoned=abandoned,
        )
        self.assertNotEqual(successor, branch)
        self.assertEqual((self.git('rev-parse', 'HEAD').strip(), base), (advanced, advanced))
        self.assertEqual(self.git('rev-parse', branch).strip(), main)
        self.assertEqual(self.git('rev-parse', abandoned['branch']).strip(), self.base)
        self.assertEqual(untracked.read_text(), 'keep')

    def test_retry_reuses_unused_prepared_branch(self):
        self.git('branch', 'task-123-fix-branch')
        self.assertEqual(self.prepare(), 'task-123-fix-branch')
        self.assertEqual(self.prepare(), 'task-123-fix-branch')
        self.assertEqual(self.git('rev-parse', 'HEAD').strip(), self.base)


    def test_dirty_and_unpushed_work_refuse_without_switching(self):
        (self.slot / 'file').write_text('user work')
        with self.assertRaisesRegex(ValueError, 'uncommitted'):
            self.prepare()
        self.assertEqual(self.git('branch', '--show-current').strip(), 'main')
        self.git('add', '.')
        self.git('commit', '-m', 'private')
        with self.assertRaisesRegex(ValueError, 'unpushed'):
            self.prepare()
        self.assertEqual((self.slot / 'file').read_text(), 'user work')
        self.assertEqual(self.git('branch', '--show-current').strip(), 'main')

    def test_dirty_preview_preserves_tracking_refs(self):
        branch = 'obsolete'
        self.git('push', 'origin', f'main:refs/heads/{branch}')
        self.git('fetch', 'origin')
        refs = ('for-each-ref', '--format=%(refname) %(objectname)', 'refs/remotes/')
        before = self.git(*refs)
        self.assertIn(f'refs/remotes/origin/{branch} ', before)
        self.git('--git-dir=' + str(self.remote), 'update-ref', '-d', f'refs/heads/{branch}')
        (self.slot / 'file').write_text('user work')

        with self.assertRaisesRegex(ValueError, 'uncommitted'):
            self.prepare(dry_run=True)
        self.assertEqual(self.git(*refs), before)

    def test_reuses_pushed_unmerged_task_branch_without_repointing(self):
        self.git('switch', '-c', 'task-123-fix-branch')
        self.commit()
        expected = self.git('rev-parse', 'HEAD').strip()
        self.git('push', 'origin', 'HEAD')
        self.git('switch', 'main')
        self.assertEqual(self.prepare(), 'task-123-fix-branch')
        self.assertEqual(self.git('rev-parse', 'HEAD').strip(), expected)

    def test_merged_exact_name_is_preserved_and_new_suffix_starts_at_main(self):
        self.git('branch', 'task-123-fix-branch')
        with patch.object(launcher, 'gh', side_effect=lambda c, *args:
                          [{'number': 1}] if args[args.index('--head') + 1] == 'task-123-fix-branch' else []):
            self.assertEqual(self.prepare(), 'task-123-fix-branch-2')
        self.assertEqual(self.git('rev-parse', 'HEAD').strip(), self.base)
        self.assertEqual(self.git('rev-parse', 'task-123-fix-branch').strip(), self.base)

    def test_deleted_merged_name_is_not_recreated(self):
        def history(c, *args):
            return [{'number': 1}] if args[args.index('--head') + 1] == 'task-123-fix-branch' else []
        with patch.object(launcher, 'gh', side_effect=history):
            self.assertEqual(self.prepare(), 'task-123-fix-branch-2')
            self.assertEqual(self.prepare(), 'task-123-fix-branch-2')
        self.assertEqual(self.git('rev-parse', 'HEAD').strip(), self.base)

    def test_unpushed_existing_task_branch_refuses(self):
        self.git('switch', '-c', 'task-123-fix-branch')
        self.commit()
        self.git('switch', 'main')
        with self.assertRaisesRegex(ValueError, 'existing task branch has unpushed'):
            self.prepare()
        self.assertEqual(self.git('branch', '--show-current').strip(), 'main')


if __name__ == '__main__':
    unittest.main()
