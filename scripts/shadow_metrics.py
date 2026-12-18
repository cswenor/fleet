"""Collect measurements for an explicit GitHub PR/head cohort, without writes."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime
import json
from pathlib import Path
import re
import subprocess
import sys


MARKER = re.compile(r"shadow-measurement-v([12]):")
CHECK_NAME = "codex-review-shadow"
VERDICTS = ("approve", "block", "ambiguous", "unavailable")
SHA = re.compile(r"[0-9a-fA-F]{40}")


def pair(row):
    if not isinstance(row, dict):
        raise ValueError("a pair must be an object with pr and head_sha")
    pr, head = row.get("pr"), row.get("head_sha")
    if type(pr) is not int or pr < 1 or not isinstance(head, str) or not SHA.fullmatch(head):
        raise ValueError("a pair requires a positive integer pr and a full 40-digit hex head_sha")
    return pr, head.lower()


def load_cohort(path):
    rows = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(rows, list):
        raise ValueError("cohort must be a JSON array of pairs")
    return {pair(row) for row in rows}


def check_runs(repo, head):
    response = subprocess.run(
        ["gh", "api", "--hostname", "github.com", "--method", "GET", "--paginate", "--slurp",
         f"repos/{repo}/commits/{head}/check-runs?check_name={CHECK_NAME}&filter=all&per_page=100"],
        check=True, stdout=subprocess.PIPE,
    )
    for page in json.loads(response.stdout):
        yield from page["check_runs"]


def record(summary, head, enrolled):
    # JSON strings can contain literal Unicode line separators, but not LF.
    matches = [(match[1], line[match.end():]) for line in (summary or "").split("\n")
               if (match := MARKER.match(line))]
    if not matches:
        return None  # The App also publishes neutral checks without a measurement.
    if len(matches) != 1:
        raise ValueError("multiple measurement records")
    version, payload = matches[0]
    data = json.loads(payload)
    pr, record_head = pair(data)
    if record_head != head:
        raise ValueError("record head differs from check head")
    if pr not in enrolled:
        return None
    nonce = data.get("attempt_nonce")
    count, index = data.get("blocking_finding_count"), data.get("round_index")
    if (data.get("verdict") not in VERDICTS or not isinstance(nonce, str) or not nonce
            or type(count) is not int or count < 0 or type(index) is not int or index < 1):
        raise ValueError("invalid verdict, attempt nonce, blocking count, or round index")
    findings = data.get("blocking_findings") if version == "2" else None
    truncated = data.get("blocking_findings_truncated", False) if version == "2" else False
    if type(truncated) is not bool:
        raise ValueError("blocking_findings_truncated must be a boolean")
    if findings is not None:
        if not isinstance(findings, list):
            raise ValueError("blocking_findings must be a list")
        ids = set()
        for finding in findings:
            if (not isinstance(finding, dict)
                    or not isinstance(finding.get("id"), str) or not finding["id"]
                    or not isinstance(finding.get("severity"), str) or not finding["severity"]
                    or finding["id"] in ids):
                raise ValueError("findings require unique IDs and a severity")
            ids.add(finding["id"])
        if len(findings) > count or (len(findings) < count and not truncated):
            raise ValueError("finding list disagrees with blocking_finding_count")
    return {
        "pr": pr, "head_sha": head, "attempt_nonce": nonce, "record_version": int(version),
        "verdict": data["verdict"], "reason": data.get("reason"), "round_index": index,
        "blocking_finding_count": count, "blocking_findings": findings,
        "blocking_findings_truncated": truncated,
    }


def collect(repo, app, cohort):
    by_head = defaultdict(set)
    for pr, head in cohort:
        by_head[head].add(pr)
    latest = {}
    malformed = set()
    for head, enrolled in sorted(by_head.items()):
        for check in check_runs(repo, head):
            if (check["name"] != CHECK_NAME or (check.get("app") or {}).get("slug") != app
                    or check["head_sha"] != head or check["status"] != "completed"):
                continue
            check_id = check["id"]
            completed = check.get("completed_at")
            try:
                data = record(check["output"].get("summary"), head, enrolled)
                if data is None:
                    continue
                at = datetime.fromisoformat(completed or "")
                if at.tzinfo is None:
                    raise ValueError("completion has no time zone")
            except ValueError:
                malformed.add(check_id)
                continue
            key = data["pr"], head
            order = at, check_id
            if key not in latest or order > latest[key][0]:
                data.update(check_run_id=check_id, completed_at=completed)
                latest[key] = order, data

    records = [row for _, row in (latest[key] for key in sorted(latest))]
    verdicts = Counter(row["verdict"] for row in records)
    scored = verdicts["block"] + verdicts["approve"]
    rounds = dict.fromkeys(sorted({pr for pr, _ in cohort}))
    labelable = blocked_findings = 0
    for row in records:
        pr = row["pr"]
        rounds[pr] = max(rounds[pr] or 0, row["round_index"])
        if row["verdict"] == "block":
            labelable += len(row["blocking_findings"] or ())
            blocked_findings += row["blocking_finding_count"]
    return {
        "repo": repo, "app": app,
        "enrolled_pair_count": len(cohort),
        "verdict_counts": {verdict: verdicts[verdict] for verdict in VERDICTS},
        "block_rate": {"blocked_pairs": verdicts["block"], "scored_pairs": scored,
                       "rate": verdicts["block"] / scored if scored else None},
        "rounds_per_pr": rounds,
        "blocking_precision_coverage": {
            "reported_findings_in_blocks": blocked_findings, "labelable_findings": labelable,
            "findings_without_labels_available": blocked_findings - labelable,
        },
        "missing_pairs": [{"pr": pr, "head_sha": head} for pr, head in sorted(cohort - latest.keys())],
        "malformed_check_run_ids": sorted(malformed),
        "records": records,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="GitHub.com OWNER/REPO")
    parser.add_argument("--app", required=True, help="expected shadow GitHub App slug")
    parser.add_argument("cohort", type=Path, help="JSON array of {pr, head_sha} objects")
    args = parser.parse_args()
    if (not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", args.repo)
            or args.repo.endswith(("/.", "/.."))):
        parser.error("--repo must be a GitHub.com OWNER/REPO")
    try:
        report = collect(args.repo, args.app, load_cohort(args.cohort))
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"shadow_metrics: {exc}", file=sys.stderr)
        return 1
    json.dump(report, sys.stdout, indent=2)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
