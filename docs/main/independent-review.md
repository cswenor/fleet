# Run and verify the independent review

### Independent review

For manual `cswenor/fleet` reviews, apply the pinned target's
[shared independent review policy](../../.omp/skills/fleet/references/review-policy.md)
and this runbook. For Review Bot PRs use the [cross-repository procedure](cross-repo-bot.md);
for other projects use the [portable procedure](../../.omp/skills/fleet/references/review-and-publication.md).

#### Threat model

For Fleet's own repository, review guards against honest mistakes and normal
concurrency, including ordinary overlap and stale state. A benign error or
unhealthy status that fails closed is acceptable; a false pass is not. For
other repositories use their pinned declaration, not Fleet's model.

Fleet legacy mode supports one active private config per repository. A second
config against the same live launch, task-thread or supervisor state is out of
contract, even for diagnostics. Findings requiring that setup are FOLLOW-UP;
a finding with a supported trigger is still in scope.

#### Run the pinned recipe

Set `REVIEW_REPO=cswenor/fleet`, `REVIEW_TARGET_BRANCH=main` and the intended
`PR_NUMBER`. Follow the [portable run and check procedure](../../.omp/skills/fleet/references/review-and-publication.md#run-and-check-independent-review)
to fetch and run **both** pinned scripts, not the candidate copies. Pass a
file containing the current brief's invariants and non-goals to the runner.
Retain its private directory including `review-input.json` and the session
JSONL; no separate `review-receipt.json` is written. A review from the old
hand-run recipe does not qualify after the target adopts this procedure.

Main checks the packet using the pinned checker before accepting a verdict
or considering a [Fleet waiver](auto-merge.md#fleet-main-waiver), passing
`REVIEW_DIR`, `PR_NUMBER`, `REVIEW_REPO` and `REVIEW_TARGET_BRANCH` from Main's
own config and requested PR, never from the packet. Exit 0 verifies `PASS` or `BASELINE-ONLY`; exit 3 verifies a blocking `WITHHOLD`.
Main matches the printed context to the current brief, checks the findings,
and uses the head-file list and failed calls to look for evidence gaps.
The checker does not judge findings or authorize publication. Do not copy
raw artifacts or credential metadata to Pad or GitHub.

For exact-head GO, use the [live base and head guard](auto-merge.md#fleet-manual-publication)
after the checker and required exact-head CI. Record session ID, target branch
and commit, review base and head, findings/resolutions and CI run URL on Pad/PR.
A changed brief or candidate requires a fresh review; only the
[verified docs-only target sync](auto-merge.md#fleet-review-carry) may carry
an already accepted review to a different head. The ordinary verdict allowlist
in `review.accepted_verdicts`, if set, still applies. If narrowed, notify
in-flight builders. A Fleet manual verdict cannot authorize arming. No model or
stock command bypasses the two publication gates.
