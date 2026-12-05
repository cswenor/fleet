import subprocess
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class InstructionDocsTests(unittest.TestCase):
    def run_checker(self, script, *args):
        result = subprocess.run(
            [sys.executable, f"scripts/{script}", *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_instruction_word_budgets(self):
        self.run_checker("check_budgets.py", "--root", ".")

    def test_instruction_docs_are_reachable(self):
        self.run_checker(
            "check_reachable.py", ".", "--entry", ".omp/AGENTS.md",
            "--scope", "docs", "--scope", "templates", "--scope", ".omp",
        )
