# Publication and merge queue

### Fleet manual publication

Fleet PRs target `main`. Use the same verified `REVIEW_DIR` for Main GO and
the builder's merge check. Set `PR_NUMBER` to the PR number. Main takes
`GATED_HEAD` and `GATED_BASE` from the checked `review-input.json` and
`GATED_SESSION` from the session JSONL. The guard reads the PR's target branch,
its live tip (`baseRef.target.oid`) and the PR head in one GitHub query. The PR's
`baseRefOid` can still reflect the base at its last push.
The guard does not substitute for review or CI.

```bash
check_manual_pr() {
  local live
  local logs=("${REVIEW_DIR:?}"/session/*.jsonl)
  { test "${#logs[@]}" -eq 1 &&
  jq -ne --arg session "${GATED_SESSION:?}" \
    '[inputs | select(.type == "session") | .id] == [$session]' "${logs[0]}" >/dev/null &&
  live=$(GH_HOST=github.com gh api graphql --hostname github.com -F pr="${PR_NUMBER:?}" -f query='
    query($pr: Int!) {
      repository(owner: "cswenor", name: "fleet") {
        pullRequest(number: $pr) { baseRef { name target { oid } } headRefOid }
      }
    }' --jq '.data.repository.pullRequest') &&
  jq -e --arg pr "$PR_NUMBER" --arg head "${GATED_HEAD:?}" \
    --arg base "${GATED_BASE:?}" --slurpfile input "$REVIEW_DIR/review-input.json" '
      $input[0] as $r |
      ($r.target_repo | strings | ascii_downcase) == "cswenor/fleet" and
      ($r.pr_number | tostring) == $pr and
      $r.target_branch == "main" and .baseRef.name == $r.target_branch and
      $r.target_sha == $base and $r.base_sha == $base and .baseRef.target.oid == $base and
      .headRefOid == $head and $r.head_sha == $head
    ' <<< "$live" >/dev/null &&
  command git --no-replace-objects merge-base --is-ancestor "$GATED_BASE" "$GATED_HEAD"; } || {
      printf '%s\n' 'Withhold publication: live PR base/head, target ancestry or verified review did not match.' >&2
      return 1
    }
}
```

Main runs `check_manual_pr` after the [review checker](independent-review.md#run-the-pinned-recipe)
and exact-head CI verification, just before recording
**MERGE GO PR N HEAD FULL_SHA BASE TARGET_SHA REVIEW SESSION_ID**.
The builder takes `PR_NUMBER`, `GATED_HEAD`, `GATED_BASE` and `GATED_SESSION`
from that reply, not from a replacement packet. The exact live target commit pins
the policy blobs and overlay Main verified there. Run the guard and merge
together, with no intervening work:

```bash
check_manual_pr &&
  GH_HOST=github.com gh pr merge "$PR_NUMBER" --repo github.com/cswenor/fleet \
    --squash --match-head-commit "$GATED_HEAD"
```

Refuse on a failed lookup or any mismatch. If the branch was retargeted, restore
`main` and recheck. If the target tip moved, merge or rebase onto it. A changed
target or head requires green exact-head CI, new Main GO and fresh review
unless [Fleet review carry](#fleet-review-carry) applies.
GitHub enforces the head match at merge time. On `cswenor/fleet` and
`cswenor/fleet-review-bot`, TASK-353's strict required checks also refuse a merge
into `main` if the head is not up to date with it. Keep the preflight: it checks
for a retarget, and neither the head match nor strict checks atomically pins
the target branch and SHA. For repositories without strict required checks,
Main keeps at most one outstanding manual GO per repository.

#### Fleet review carry

Fleet adopts the [manual docs-only sync procedure](../../.omp/skills/fleet/references/manual-publication.md#carry-a-review-across-a-docs-only-target-sync).
Use the original verified `REVIEW_DIR`. Load that guard from T2; substitute
`check_carried_manual_pr --policy-path docs/main` for `check_manual_pr` for GO
and merge, adding any other applicable policy paths. Keep Fleet's merge command
and waiver rules below, including live `CLEAN` for a waiver.

#### Fleet Main waiver

Owner authorization (2026-12-20, via Hestia `msg_a6c0323ad5ec`, Pad `PLAN-9`):
for manual `cswenor/fleet` PRs only, Fleet Main may waive non-critical findings
from a completed independent `WITHHOLD` in round two or later and issue the
ordinary exact-head MERGE GO above. Check the [full review evidence and pinned
inputs](independent-review.md#independent-review): a verified `WITHHOLD` exits
3, not 0; a checker refusal is not waiver evidence. Check round history, all
required CI green on that head, and live `CLEAN` merge state. Do not waive
missing evidence, uncertain severity, a project veto, or red-line impact: real secret leakage,
cross-user exposure, data loss or corruption, broken core acceptance (including
false approval), or broken build/CI.

Record the PR, head, target tip, session, actual verdict and round, exact-head
CI link, the live PR identity recheck and each waived finding with its rationale
and Pad backlog ref on the PR and Pad before GO. Keep the packet unchanged.
Both Main and builder run the live guard above. Head or target changes require new evidence and GO.
This waiver neither authorizes arming nor bypasses branch protection.
`cswenor/fleet-review-bot` stays on the
[Hestia Override route](../../.omp/skills/fleet/SKILL.md#review-overrides).

### Opt-in native auto-merge publication

Fleet itself remains `publication.mode: manual` unless separately approved.
Its exact-head Main GO requirement, including for the current PR, is unchanged.
Projects opting into `auto_merge` bind `publication.review_app` to the installed
GitHub App slug. Guarded ruleset verification requires `publication.hold_label`
to be exactly `hold` (the default), even though config parsing accepts other
spellings. `merge_method` defaults to `squash` and also accepts `merge` or
`rebase`. `publication.release` accepts `main` (default) or `none` and is
ignored in manual mode. This does not install a bot, deploy anything or enable
dispatch.

Before editing [`publication.strict_required_checks`](../../.omp/skills/fleet/references/review-and-publication.md#opt-in-botnative-auto-merge-mode),
pause new arming and approve deployments and let in-flight operations finish:
they use the configuration loaded at startup. Editing config does not undo
existing arming. Use hold and verify disarm/dequeue to suspend publication.

With either release mode, omitting `review.accepted_verdicts` selects the
configured Review App as sole reviewer. Use this only when the pinned target
policy explicitly adopts that App as sole reviewer; withhold the report if the
binding is missing or unclear. Before upgrading a project that still requires
local review, configure an explicit verdict list. A local verdict must be
allowed by both that list and the pinned target.
Main notifies in-flight builders if the list narrows. A config edit does not
revoke arming; use hold
and verified disarm/dequeue to suspend publication. Fleet's manual review policy
is not permission to arm elsewhere.

With `release: main`, an App-only builder reports `release_ready` after green
required CI and configured Review App approval on the exact head. Cite the
pinned policy and exact-head evidence, not a local verdict or session ID. With
an explicit list, the builder obtains the accepted local verdict and green CI
before reporting. For each request, Main checks:

1. The cited App-only binding and the configured App's source-bound review
   evidence for that head. Match the review's policy revision to the live
   target tip and its applicable policy; Fleet Review Bot publishes this as
   `policy.revision` in `codex-review` evidence. A green check or APPROVE alone
   cannot prove this match. If it is missing or stale, withhold RELEASE until
   the App reviews under the current target policy. With an explicit list,
   verify local unadvised reviewer/session evidence and a final-head verdict
   allowed by the current list and pinned policy.
2. All required CI on the **current** PR head, not aggregate success alone.
3. The configured Review App's successful check **and APPROVE review with that
   head's commit ID**. A same-named check from another App, stale-head approval,
   dismissed approval, or unknown App provenance is insufficient.
4. No configured hold label, draft state, unticked Gate box or other project veto.
   Live branch rules require Review App-bound `app-approval` and producer-bound
   project CI. Non-queue mode additionally requires Review App-bound `codex-review`;
   native queue mode uses the subsuming approval gate on synthetic heads.
   No builder/admin bypass; human count 0 does not require last-push approval.

Reply **RELEASE PR N HEAD FULL_SHA** in the original native question thread,
not MERGE GO, and record the ruling on Pad. The authorized builder or Main may
then run `fleet --config CONFIG review-bot arm N --head FULL_SHA`, recording
the observed actor and exact release/head. Builders never merge
directly/admin or touch the hold label. A new push invalidates RELEASE: require
fresh exact-head CI and App approval, a fresh local verdict only when configured,
and a new ruling.

With `release: none`, after pushing the builder sends
`thread report --kind release_ready` with the PR and full head SHA. If
`review.accepted_verdicts` is set, first post the accepted exact-head verdict
and include its evidence. Otherwise cite the pinned policy binding for
App-only review instead of running or posting a local review. Withhold the
request if the binding is missing or unclear. With a local verdict, do not wait
for CI/App completion; with App-only review, wait for both on the exact head
unless the pinned policy explicitly permits earlier arming. This is an arming
request, not a RELEASE decision. Main matches
the live PR/head, verifies the required verdict or App-only binding and
arming order, checks for holds or vetoes, and runs
`fleet --config CONFIG review-bot arm N --head FULL_SHA` using operator
protection-read access. Do not give builders operator credentials. Main
replies in the original thread with observed native state and actor; record
both with PR/head on Pad. GitHub still enforces the same merge gates.

In either variant, **before any push after arming**, the builder must disable
auto-merge/dequeue and verify removal. Unknown removal evidence blocks pushing.
Only then push. Repeat the configured review and arming sequence for a new
publication candidate, never for a PARK/WIP push.

Keep `watch-pr` armed until actual merge or closure. Arming, queue entry and
generic `checks_conclusion: success` do not prove merge eligibility or completion.
Inspect semantic hold/draft, armed/disarmed and queue entry/exit events; unavailable
queue data is unknown, not an exit. Review snapshots retain commit ID, reviewer
identity and App provenance for exact-head checks. A review matching the current
head remains current regardless of App identity; that does not establish the
configured App's authority. An older APPROVED head X carried as the first parent
of a two-parent current head, whose other parent is proven an ancestor of the
base, is displayed only as **unverified carrier of reviewed head X**. It is never
exact-head approval or release eligibility. Do not claim a clean merge without
remerge-diff proof.
`needs-next`/restart accept an actual task-linked merged PR regardless of whether
a bot or native queue merged it; arming is never publication.

The generic [Fleet Review Bot](https://github.com/cswenor/fleet-review-bot)
publishes `codex-review` and **App-owned `app-approval`**, both bound to the Review
App. The approval gate reads live reviews, holds and every queue member on signed
events and periodic reconciliation; PR-controlled workflows cannot grant its
authority. The generic Actions `merge-gate` remains hold-only, not App-approval
authority. A held PR may still receive APPROVE, so review success cannot replace
the gate. Owner/Main stop publication with hold plus disarm/dequeue and verified
removal. Builders never change hold. Asynchronous delivery and the stock CLI head
precondition are not atomic merge locks and cannot undo a completed merge.

CI and merge-group failures remain visible while held.

### Native merge queue

Use `review_bot.ruleset.merge_queue: true` when concurrent merges cause strict
up-to-date-head (`BEHIND`) churn. GitHub tests a synthetic head against the latest
base instead of repeatedly merging main into every PR and triggering full review.
This is native GitHub queue mode, not the bot's legacy merge lane/batch or a
branch updater. Repository plan/capability and rollout approval remain prerequisites.

Required checks are producer-bound project CI plus Review App-bound `app-approval`.
Do **not** require `codex-review` on queue heads: the bot does not publish it there.
`app-approval` subsumes it because each member must retain a non-dismissed,
exact-head Review App APPROVE, and the App issues APPROVE only after passing review.
The App gate also checks hold/draft/Gate boxes. Human approval count stays 0
and bypass actors stay empty. Required checks are strict unless the project
opts out via `publication.strict_required_checks`; queue CI still runs on
synthetic merge-group heads.

Every required CI workflow must trigger on `merge_group` (normally alongside
`pull_request`). Read-only `ruleset --dry-run` warns when a readable workflow's
job name/ID matches a configured CI context but lacks that trigger. Unreadable,
dynamic/matrix or externally produced checks cannot be fully verified this way:
no warning is not proof. Project Main must prove every required context on an
actual synthetic queue head before claiming acceptance.

`merge_queue` accepts `false` (disabled), `true` or a mapping of queue parameters;
an empty mapping enables defaults. Defaults, from the adopted native queue setup:
`grouping_strategy: ALLGREEN`, `max_entries_to_build: 5`, `max_entries_to_merge: 5`,
`min_entries_to_merge: 1`, `min_entries_to_merge_wait_minutes: 0`,
`check_response_timeout_minutes: 120`. A project can start with:

```yaml
review_bot:
  ruleset:
    merge_queue:
      max_entries_to_build: 1
```

Merge this into existing private config, retaining all receipts and checks.
The queue merge method always follows `publication.merge_method` (default `squash`),
not a field in the mapping. Grouping allows `ALLGREEN` or `HEADGREEN`.
[GitHub API ranges](https://docs.github.com/en/rest/repos/rules):
build/merge/minimum entries 0–100, minimum wait 0–360 minutes, check timeout
1–360 minutes. Values must be integers, not booleans; unknown fields refuse.
Dry-run displays all effective parameters; live verification requires their
exact configured values. Existing queue settings change only in the reviewed diff.
Review the dry-run diff before apply. Migrating an existing `codex-review`
requirement is allowed only for the explicitly selected Fleet-named ruleset
with the configured Review App producer; unrelated checks/protections remain.

Arm only with `fleet --config CONFIG review-bot arm N --head FULL_SHA`.
Its native `gh pr merge --auto` request enters the queue once GitHub's required
gates allow it; pending gates may first leave auto-merge armed. Output distinguishes
`armed`, `queued`, terminal outcomes and unknown queue visibility, retaining the
observed `merge_queue_entry` only when the queue query's PR head matches the
REST observation. If the head changes between reads, the receipt is unknown:
inspect GitHub before retrying or pushing. Null actor is unknown, never identity proof.
Keep the watcher armed through actual merge and disarm/dequeue before any push.

Rollback: Main pauses publication with hold, disables auto-merge/dequeues and
verifies removal, then sets `merge_queue: false`, reviews `ruleset --dry-run`
and reapplies. Only the explicitly selected Fleet-named ruleset may have its
queue removed; planning restores App-bound `codex-review` alongside `app-approval`.
Other rulesets remain project-owned and can still stall queue or rollback.
