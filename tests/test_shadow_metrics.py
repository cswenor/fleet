import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts import shadow_metrics


HEAD = "a" * 40
SECOND_HEAD = "b" * 40
REPO = "EvermoreVTT/evermore"
APP = "evermore-fleet-review-shadow"


def run(check_id, pr, verdict, *, second=0, head=HEAD, round_index=1, **fields):
    version = fields.pop("version", 1)
    record = {"pr": pr, "head_sha": head, "attempt_nonce": f"review:{pr}:{check_id}",
              "verdict": verdict, "blocking_finding_count": int(verdict == "block"),
              "round_index": round_index, **fields}
    return {"id": check_id, "name": "codex-review-shadow", "app": {"slug": APP},
            "head_sha": head, "status": "completed", "completed_at": f"2026-12-18T19:18:{second:02}Z",
            "output": {"summary": f"Advisory measurement only.\n\nshadow-measurement-v{version}: "
                                  + json.dumps(record, ensure_ascii=False)}}


def response(*pages):
    return subprocess.CompletedProcess([], 0, json.dumps([{"check_runs": page} for page in pages]))


class ShadowMetricsTests(unittest.TestCase):
    @patch("scripts.shadow_metrics.subprocess.run")
    def test_same_head_enrollment_and_latest_completed_per_pair(self, gh):
        missing = run(111, 4, "block", second=11)
        missing["app"] = {"slug": "another-app"}
        incomplete = run(112, 1, "approve", second=12)
        incomplete["status"] = "in_progress"
        gh.return_value = response(
            [run(110, 3, "block", second=10), missing, incomplete,
             run(109, 1, "approve", second=2), run(103, 2, "approve", second=3)],
            [run(101, 1, "block", second=3, round_index=2)],
        )
        report = shadow_metrics.collect(REPO, APP, {(1, HEAD), (2, HEAD), (4, HEAD)})
        self.assertEqual([(row["pr"], row["check_run_id"]) for row in report["records"]], [(1, 101), (2, 103)])
        self.assertEqual(report["block_rate"], {"blocked_pairs": 1, "scored_pairs": 2, "rate": 0.5})
        self.assertEqual(report["rounds_per_pr"], {1: 2, 2: 1, 4: None})
        self.assertEqual(report["missing_pairs"], [{"pr": 4, "head_sha": HEAD}])
        self.assertIsNone(report["records"][0]["blocking_findings"])
        self.assertEqual(report["blocking_precision_coverage"]["findings_without_labels_available"], 1)

    @patch("scripts.shadow_metrics.subprocess.run")
    def test_unscored_latest_results_do_not_become_approvals_or_blocks(self, gh):
        malformed = run(103, 1, "approve", second=3)
        malformed["output"]["summary"] = "shadow-measurement-v1: {"
        gh.return_value = response([
            malformed, run(102, 1, "unavailable", second=2, reason="verdict_unavailable"),
            run(101, 1, "approve", second=1), run(104, 2, "ambiguous"),
            run(105, 3, "unknown"),
        ])
        report = shadow_metrics.collect(REPO, APP, {(1, HEAD), (2, HEAD), (3, HEAD)})
        self.assertEqual(report["malformed_check_run_ids"], [103, 105])
        self.assertEqual(report["verdict_counts"], {"approve": 0, "block": 0, "ambiguous": 1, "unavailable": 1})
        self.assertIsNone(report["block_rate"]["rate"])
        self.assertEqual(report["missing_pairs"], [{"pr": 3, "head_sha": HEAD}])

    @patch("scripts.shadow_metrics.subprocess.run")
    def test_v2_truncated_findings_and_multiple_enrolled_heads(self, gh):
        findings = [{"id": "F1", "severity": "blocking", "category": "correctness", "title": "Lost\u2028update"}]
        gh.side_effect = [response([run(100, 1, "block", version=2)]), response([
            run(101, 1, "block", head=SECOND_HEAD, round_index=4, version=2,
                blocking_finding_count=3, blocking_findings=findings, blocking_findings_truncated=True),
        ])]
        report = shadow_metrics.collect(REPO, APP, {(1, HEAD), (1, SECOND_HEAD)})
        self.assertEqual(report["rounds_per_pr"], {1: 4})
        first, second = report["records"]
        self.assertIsNone(first["blocking_findings"])
        self.assertEqual(second["blocking_findings"], findings)
        self.assertTrue(second["blocking_findings_truncated"])
        self.assertEqual(report["blocking_precision_coverage"], {
            "reported_findings_in_blocks": 4, "labelable_findings": 1,
            "findings_without_labels_available": 3,
        })

    def test_bad_cohort_cannot_be_reported_as_missing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cohort.json"
            path.write_text(json.dumps([{"pr": True, "head_sha": HEAD}]), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "positive integer pr"):
                shadow_metrics.load_cohort(path)
