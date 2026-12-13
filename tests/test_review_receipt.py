import hashlib
import json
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

    def journal(self, *messages):
        # Stock omp on scratch PR #96 emitted title, session, model, role model, thinking.
        records = [{'type': 'title', 'v': 1, 'title': 'Independent review'},
                   {'type': 'session', 'id': 'native-id'}, MODEL,
                   dict(MODEL, role='review'), THINKING, *messages]
        self.log.write_text(''.join(json.dumps(row) + '\n' for row in records))

    def run_review(self, *command, interpreter=sys.executable):
        return subprocess.run(
            [str(interpreter), '-I', str(WRITER), 'owner/project', 'main', 'a' * 40,
             'b' * 40, 'c' * 40, ' 3', 'AGENTS.md', 'policy/path with spaces.md',
             '--', *command],
            cwd=self.directory, capture_output=True, text=True,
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
