import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


WRITER = Path(__file__).resolve().parents[1] / 'scripts/write_review_receipt.py'
MODEL = {'type': 'model_change', 'model': 'openai-codex/gpt-6.2-sol',
         'resolvedModelIsFallback': False, 'timestamp': '2026-12-13T00:00:00Z'}
THINKING = {'type': 'thinking_level_change', 'thinkingLevel': 'medium'}


def answer(text, stop='stop'):
    return {'type': 'message', 'message': {'role': 'assistant', 'stopReason': stop,
                                          'content': [{'type': 'text', 'text': text}]}}


class ReviewReceiptTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()
        self.log = self.directory / 'session' / 'native.jsonl'
        self.log.parent.mkdir()
        self.policy = self.directory / 'target-policy.md'
        self.overlay = self.directory / 'review.yml'
        self.policy.write_bytes(b'actual target policy\n')
        self.overlay.write_bytes(b'actual target overlay\n')
        self.pr = self.directory / 'pr.json'
        self.pr.write_text(json.dumps(self.live_pr()))
        gh = self.directory / 'gh'
        gh.write_text('#!/bin/sh\n[ "$1 $2 $3 $4 $5" = "pr view 42 --repo github.com/owner/project" ] || exit 1\ncat "$REVIEW_TEST_PR"\n')
        gh.chmod(0o700)

    def live_pr(self, **changes):
        return dict(url='https://github.com/Owner/Project/pull/42',
                    baseRefName='main', headRefOid='c' * 40) | changes

    def policy_read(self, start, end, *, raw=True, error=False, partial=False):
        # Shape from stock omp 19.5.1 read results, including the actual reported range.
        tool_id = f'read-{start}-{end}-{raw}-{error}-{partial}'
        lines = self.policy.read_bytes().count(b'\n')
        meta = {'source': {'type': 'path', 'value': str(self.policy)}}
        if partial:
            meta['truncation'] = {'direction': 'head', 'truncatedBy': 'bytes',
                                  'shownRange': {'start': end, 'end': end}, 'partialLine': True}
        yield {'type': 'message', 'message': {'role': 'assistant', 'content': [
            {'type': 'toolCall', 'id': tool_id, 'name': 'read',
             'arguments': {'path': f'{self.policy}:{start}-{end}:raw', 'rev': None}}]}}
        yield {'type': 'message', 'message': {
            'role': 'toolResult', 'toolName': 'read', 'toolCallId': tool_id, 'isError': error,
            'details': {'raw': raw, 'totalLines': lines,
                        'displayContent': {'lineNumbers': list(range(start, end + 1))},
                        'meta': meta}}}

    def journal(self, *messages, reads=None):
        # Stock omp on scratch PR #96 emitted title, session, model, role model, thinking.
        if reads is None:
            reads = self.policy_read(1, self.policy.read_bytes().count(b'\n'))
        records = [{'type': 'title', 'v': 1, 'title': 'Independent review'},
                   {'type': 'session', 'id': 'native-id'}, MODEL,
                   dict(MODEL, role='review'), THINKING, *reads, *messages]
        self.log.write_text(''.join(json.dumps(row) + '\n' for row in records))

    def run_review(self, *command, interpreter=sys.executable):
        return subprocess.run(
            [str(interpreter), '-I', str(WRITER), 'owner/project', '42', 'main', 'a' * 40,
             'b' * 40, 'c' * 40, ' 3', 'AGENTS.md', 'policy/path with spaces.md',
             '--', *command],
            cwd=self.directory, capture_output=True, text=True,
            env={**os.environ, 'PATH': f'{self.directory}{os.pathsep}{os.environ["PATH"]}',
                 'REVIEW_TEST_PR': str(self.pr)},
        )

    def read_receipt(self, proc):
        path = self.directory / 'review-receipt.json'
        self.assertIn(str(path), proc.stdout)
        return json.loads(path.read_text())

    def receipt(self, exit_code=0):
        proc = self.run_review('/bin/sh', '-c', 'exit "$1"', 'omp', str(exit_code))
        self.assertEqual(proc.returncode, exit_code, proc.stderr)
        return self.read_receipt(proc)

    def test_receipt_survives_removal_of_the_shell_interpreter(self):
        interpreter = self.directory / 'python3'
        interpreter.symlink_to(sys.executable)
        self.journal(answer('PASS'))
        proc = self.run_review('/bin/sh', '-ec', 'rm "$1"; echo reviewer-out; echo reviewer-err >&2',
                               'omp', str(interpreter), interpreter=interpreter)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(interpreter.is_symlink())
        self.assertIn('reviewer-out', proc.stdout)
        self.assertEqual(proc.stderr, 'reviewer-err\n')
        self.assertEqual(self.read_receipt(proc)['verdict'], 'PASS')

    def test_launch_failure_and_signal_do_not_accept_a_verdict(self):
        self.journal(answer('PASS'))
        not_executable = self.directory / 'not-executable'
        not_executable.touch()
        for argv, status in (
            ((str(self.directory / 'missing-omp'),), 127),
            ((str(not_executable),), 126),
            (('/bin/sh', '-c', 'kill -TERM "$$"'), 143),
        ):
            with self.subTest(argv=argv):
                proc = self.run_review(*argv)
                self.assertEqual(proc.returncode, status, proc.stderr)
                receipt = self.read_receipt(proc)
                self.assertEqual(receipt['reviewer_exit_code'], status)
                self.assertIsNone(receipt['verdict'])

    def test_pins_artifacts_and_observed_session_without_copying_private_metadata(self):
        self.policy.write_bytes(b'actual target policy\n' * 4096)
        self.journal(dict(MODEL, model='provider/fallback', resolvedModelIsFallback=True,
                          credentialId='private-model-metadata'),
                     dict(THINKING, thinkingLevel='high'),
                     answer('Published findings\nBASELINE-ONLY\n'))
        receipt = self.receipt()
        self.assertEqual((receipt['target_repo'], receipt['target_branch'], receipt['target_sha'],
                          receipt['base_sha'], receipt['head_sha'], receipt['diff_file_count']),
                         ('owner/project', 'main', 'a' * 40, 'b' * 40, 'c' * 40, 3))
        self.assertEqual(receipt['policy']['source_paths'], ['AGENTS.md', 'policy/path with spaces.md'])
        self.assertEqual(receipt['overlay']['source_path'], '.omp/unadvised-review.yml')
        for field, file in [('policy', self.policy), ('overlay', self.overlay)]:
            self.assertEqual(receipt[field]['path'], str(file))
            self.assertEqual(receipt[field]['sha256'], hashlib.sha256(file.read_bytes()).hexdigest())
        self.assertEqual((receipt['session_id'], receipt['session_jsonl']), ('native-id', str(self.log)))
        self.assertEqual(receipt['observed_events'], [MODEL, dict(MODEL, role='review'), THINKING,
                         dict(MODEL, model='provider/fallback', resolvedModelIsFallback=True),
                         dict(THINKING, thinkingLevel='high')])
        self.assertEqual(receipt['verdict'], 'BASELINE-ONLY')
        self.assertNotIn('Published findings', json.dumps(receipt))

    def test_only_completed_final_standalone_verdict_is_recorded(self):
        for exit_code, message, expected in (
            (0, answer('Earlier PASS\nWITHHOLD'), 'WITHHOLD'),
            (0, answer('PASS\n\n'), 'PASS'),
            (0, answer('PASS\nMore prose'), None),
            (0, answer('WITHHOLD\nPASS'), None),
            (0, answer('PASS\nPASS'), None),
            (0, answer('PASS', 'toolUse'), None),
            (1, answer('PASS'), None),
        ):
            with self.subTest(exit_code=exit_code, message=message):
                self.journal(answer('PASS'), message)
                receipt = self.receipt(exit_code)
                self.assertEqual((receipt['reviewer_exit_code'], receipt['verdict']), (exit_code, expected))

    def test_stock_print_session_exit_preserves_the_final_verdict(self):
        # omp 19.5.1 --print appends this top-level event after the final answer.
        self.journal(answer('PASS'), {'type': 'custom', 'customType': 'session_exit'})
        self.assertEqual(self.receipt()['verdict'], 'PASS')

    def test_policy_requires_every_line_from_successful_raw_reads(self):
        self.policy.write_bytes(b'first override\nolder policy\nstricter override\n')
        earlier = list(self.policy_read(1, 2))
        for tail in ([], list(self.policy_read(3, 3, error=True)),
                     list(self.policy_read(3, 3, raw=False)),
                     list(self.policy_read(3, 3, partial=True))):
            with self.subTest(tail=tail):
                self.journal(answer('PASS'), reads=[*earlier, *tail])
                receipt = self.receipt()
                self.assertIsNone(receipt['verdict'])
                self.assertFalse(receipt['policy']['coverage_complete'])
        self.journal(answer('BASELINE-ONLY'), reads=[*self.policy_read(3, 3), *earlier])
        receipt = self.receipt()
        self.assertEqual(receipt['verdict'], 'BASELINE-ONLY')
        self.assertTrue(receipt['policy']['coverage_complete'])

    def test_retarget_during_review_invalidates_both_eligible_verdicts(self):
        for verdict in ('PASS', 'BASELINE-ONLY'):
            with self.subTest(verdict=verdict):
                self.pr.write_text(json.dumps(self.live_pr()))
                self.journal(answer(verdict))
                # Same repository, number and head, but omp's run overlaps a base change.
                changed = json.dumps(self.live_pr(baseRefName='release'))
                proc = self.run_review('/bin/sh', '-c', 'printf "%s" "$1" > "$REVIEW_TEST_PR"',
                                       'omp', changed)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                receipt = self.read_receipt(proc)
                self.assertIsNone(receipt['verdict'])
                self.assertFalse(receipt['live_pr_matches'])

    def test_unavailable_or_mismatched_live_pr_cannot_pass(self):
        for live in ('', json.dumps(self.live_pr(url='https://github.com/other/project/pull/42')),
                     json.dumps(self.live_pr(headRefOid='d' * 40))):
            with self.subTest(live=live):
                self.pr.write_text(live)
                self.journal(answer('PASS'))
                receipt = self.receipt()
                self.assertEqual(receipt['pr_number'], 42)
                self.assertIsNone(receipt['verdict'])
                self.assertFalse(receipt['live_pr_matches'])

    def test_missing_truncated_or_ambiguous_journal_has_no_verdict(self):
        self.assertIsNone(self.receipt(1)['session_jsonl'])
        self.journal(answer('PASS'))
        with self.log.open('a') as stream:
            stream.write('{"type":')
        self.assertIsNone(self.receipt()['verdict'])
        self.journal(answer('PASS'))
        self.log.with_name('another.jsonl').write_bytes(self.log.read_bytes())
        receipt = self.receipt()
        self.assertIsNone(receipt['session_id'])
        self.assertIsNone(receipt['verdict'])
