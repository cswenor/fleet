import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class InstructionDocsTests(unittest.TestCase):
    def run_checker(self, script, *args, expected_exit=0):
        result = subprocess.run(
            [sys.executable, f"scripts/{script}", *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, expected_exit, result.stdout + result.stderr)

    def test_instruction_word_budgets(self):
        self.run_checker("check_budgets.py", "--root", ".")

    def test_instruction_docs_are_reachable(self):
        self.run_checker(
            "check_reachable.py", ".", "--entry", ".omp/AGENTS.md",
            "--scope", "docs", "--scope", "templates", "--scope", ".omp",
        )

    def test_markdown_links_resolve_from_the_document(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            entry = repo / ".omp" / "AGENTS.md"
            entry.parent.mkdir()
            doc = repo / "docs" / "runbook.md"
            doc.parent.mkdir()
            doc.write_text("# Runbook\n", encoding="utf-8")
            for link, expected_exit in (
                ("../docs/runbook.md", 0),
                ("/docs/runbook.md", 0),
                ("docs/runbook.md", 1),
            ):
                with self.subTest(link=link):
                    entry.write_text(f"[Runbook]({link})\n", encoding="utf-8")
                    self.run_checker(
                        "check_reachable.py", tmp, "--entry", ".omp/AGENTS.md",
                        "--scope", "docs", expected_exit=expected_exit,
                    )
