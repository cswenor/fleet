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

    def test_only_visible_routes_reach_docs(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            entry = repo / ".omp" / "AGENTS.md"
            entry.parent.mkdir()
            doc = repo / "docs" / "runbook.md"
            doc.parent.mkdir()
            doc.write_text("# Runbook\n", encoding="utf-8")
            for source, expected_exit in (
                ("[Runbook](../docs/runbook.md)\n", 0),
                ("[Runbook](/docs/runbook.md)\n", 0),
                ("[Runbook](docs/runbook.md)\n", 1),
                ("<!--\n[Runbook](../docs/runbook.md)\n-->\n", 1),
                ("Example: `[Runbook](../docs/runbook.md)`\n", 1),
                ("Example: `` `[Runbook](../docs/runbook.md)` ``\n", 1),
                ("```markdown\n[Runbook](../docs/runbook.md)\n````\n", 1),
                ("~~~markdown\n[Runbook](../docs/runbook.md)\n~~~\n", 1),
                ("> ~~~markdown\n> [Runbook](../docs/runbook.md)\n> ~~~\n", 1),
                ("  > > ```markdown\n  > > [Runbook](../docs/runbook.md)\n  > > ````\n", 1),
                ("> [Runbook](../docs/runbook.md)\n", 1),
                ("    [Runbook](../docs/runbook.md)\n", 1),
                (" \t[Runbook](../docs/runbook.md)\n", 1),
                ("> Example: `\n\n[Runbook](../docs/runbook.md)\n", 0),
                ("    <!-- example\n\n[Runbook](../docs/runbook.md)\n", 0),
                # Only unindented prose and router rows are route sources.
                ("   [Runbook](../docs/runbook.md)\n", 1),
                ("- [Runbook](../docs/runbook.md)\n", 1),
                ("1) [Runbook](../docs/runbook.md)\n", 1),
                ("- ~~~markdown\n  [Runbook](../docs/runbook.md)\n  ~~~\n", 1),
                ("1. ```markdown\n   [Runbook](../docs/runbook.md)\n   ````\n", 1),
                ("- ~~~markdown\n  [Example](../bad.md)\n  ~~~\n\n[Runbook](../docs/runbook.md)\n", 0),
                ("1. ```markdown\n   [Example](../bad.md)\n   ````\n\n| [Runbook](../docs/runbook.md) |\n", 0),
                ("`docs/runbook.md`\n@docs/runbook.md\n", 1),
                ("<!-- `docs/runbook.md` -->\n[Runbook](../docs/runbook.md)\n", 0),
                ("```sh\n# <!-- literal example\n```\n[Read `Runbook`](../docs/runbook.md)\n", 0),
                ("~~~~markdown\n~~~\n[Example](../bad.md)\n~~~~\n[Runbook](../docs/runbook.md)\n", 0),
            ):
                with self.subTest(source=source):
                    entry.write_text(source, encoding="utf-8")
                    self.run_checker(
                        "check_reachable.py", tmp, "--entry", ".omp/AGENTS.md",
                        "--scope", "docs", expected_exit=expected_exit,
                    )
