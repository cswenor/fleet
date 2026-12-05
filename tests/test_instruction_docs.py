import subprocess
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class InstructionDocsTests(unittest.TestCase):
    def test_instruction_word_budgets(self):
        result = subprocess.run(
            [sys.executable, "scripts/check_budgets.py", "--root", "."],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
