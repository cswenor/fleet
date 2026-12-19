# Publication and merge queue

### Fleet manual publication

Fleet PRs target `main`. Use the same `review-receipt.json` for Main GO and
the builder's merge check. Set `PR_NUMBER` to the PR number and
`REVIEW_RECEIPT` to the local receipt path. Main sets `GATED_HEAD`, `GATED_BASE`
and `GATED_SESSION` from the accepted receipt's `head_sha`, `target_sha` and
`session_id`. The guard reads the PR's target branch, its live tip
(`baseRef.target.oid`) and the PR head in one GitHub query. The PR's
`baseRefOid` can still reflect the base at its last push.
The guard does not substitute for review or CI.

```bash
check_manual_pr() {
  local live
  live=$(GH_HOST=github.com gh api graphql --hostname github.com -F pr="${PR_NUMBER:?}" -f query='
    query($pr: Int!) {
      repository(owner: "cswenor", name: "fleet") {
        pullRequest(number: $pr) { baseRef { name target { oid } } headRefOid }
      }
    }' --jq '.data.repository.pullRequest') &&
  jq -e --arg pr "$PR_NUMBER" --arg head "${GATED_HEAD:?}" \
    --arg base "${GATED_BASE:?}" --arg session "${GATED_SESSION:?}" \
    --slurpfile receipt "${REVIEW_RECEIPT:?}" '
      $receipt[0] as $r |
      ($r.target_repo | strings | ascii_downcase) == "cswenor/fleet" and
      ($r.pr_number | tostring) == $pr and $r.session_id == $session and
      $r.target_branch == "main" and .baseRef.name == $r.target_branch and
      $r.target_sha == $base and $r.base_sha == $base and .baseRef.target.oid == $base and
      .headRefOid == $head and $r.head_sha == $head
    ' <<< "$live" >/dev/null &&
  command git --no-replace-objects merge-base --is-ancestor "$GATED_BASE" "$GATED_HEAD" || {
      printf '%s\n' 'Withhold publication: live PR base/head, target ancestry or review receipt did not match.' >&2
      return 1
    }
}
```

Main runs `check_manual_pr` after the [policy recheck](independent-review.md#independent-review)
and exact-head CI verification, just before recording
**MERGE GO PR N HEAD FULL_SHA BASE TARGET_SHA REVIEW SESSION_ID**.
The builder takes `PR_NUMBER`, `GATED_HEAD`, `GATED_BASE` and `GATED_SESSION`
from that reply, not from a replacement receipt. Reconfirm the applicable
policy paths against that receipt. The exact live target commit also pins
the policy blobs and overlay Main verified there. Run the guard and merge
together, with no intervening work:

```bash
check_manual_pr &&
  GH_HOST=github.com gh pr merge "$PR_NUMBER" --repo github.com/cswenor/fleet \
    --squash --match-head-commit "$GATED_HEAD"
```

Refuse on a failed lookup or any mismatch. If the branch was retargeted, restore
`main` and recheck. If the target tip moved, merge or rebase onto it. A changed
target or head requires fresh review, green exact-head CI and new Main GO.
GitHub enforces the head match at merge time. On `cswenor/fleet` and
`cswenor/fleet-review-bot`, TASK-353's strict required checks also refuse a merge
into `main` if the head is not up to date with it. Keep the preflight: it checks
for a retarget, and neither the head match nor strict checks atomically pins
the target branch and SHA. For repositories without strict required checks,
Main keeps at most one outstanding manual GO per repository.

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

Both `auto_merge` release modes require an independent final-head verdict
accepted by the pinned target's policy and the launch's `review.accepted_verdicts`
([default `PASS`](../../README.md#publication-policy)). Main notifies in-flight
builders if the list narrows. A config edit does not revoke arming; use hold
and verified disarm/dequeue to suspend publication. Follow the
[maintenance pause](#preserve-pr-holds-during-policy-maintenance) before changing
publication protection or mode. Fleet's manual review policy is not permission
to arm elsewhere.

With `release: main`, for each exact-head `release_ready` request, Main checks:

1. Independent unadvised reviewer/session evidence and a final-head verdict
   accepted by the project's current `review.accepted_verdicts` and pinned policy.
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
directly/admin or touch the hold label. A new push invalidates RELEASE and
requires fresh review/CI/App approval and a new ruling.

With `release: none`, immediately after the accepted independent final-head verdict
is posted on the PR, the builder arms that same native auto-merge command, before
CI/App completion, without requesting or waiting for Main RELEASE. Record the
actual arming actor and PR/head on Pad. GitHub itself must enforce configured
Review App exact-head APPROVE, required checks and App-owned `app-approval`; this policy
changes arming timing, never merge eligibility or bypass authority.

In either variant, **before any push after arming**, the builder must disable
auto-merge/dequeue and verify removal. Unknown removal evidence blocks pushing.
Only then push, obtain a fresh accepted independent verdict, and post it with
the new head SHA on the PR before rearming. `main` additionally requires fresh
CI/App gates and a new RELEASE.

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

### Preserve PR holds during policy maintenance

Main owns live changes and rollback for [publication](../../README.md#publication-policy),
[Review Bot](review-bot.md#review-bot-apps-pins-and-live-protection) and
[queue settings](#native-merge-queue). Read-only planning needs no pause.
First install requires proof of no prior Review Bot deployment or Fleet native
publication and no current publishing, armed or queued PRs. Treat previously
active or unknown as live. Keep `publication.hold_label: hold` and its GitHub
label ID: no rename, archive, delete, same-name recreation or App gate switch.

**Release-authority migration is separate.** Routine maintenance leaves
`publication.mode`, `publication.release` and publisher authority unchanged.
Before a migration (including rollback), Main fences old-policy admission,
restarts and automatic retries across all publishers, inventories them, and
proves every old-policy attempt completed and exited under normal guards.
Pause acknowledgment, idle or Pad done does not prove exit. Never force
completion, remove holds or reuse stale checkouts to get that proof. Unknown
inventory, retry or exit means stop before any policy edit and seek a separate
authority design. Keep the fence through the common procedure below: neither
resume nor rollback may restore a runnable stale publisher.

1. **Pause every publisher.** Stop publishing launches, releases, arms,
   enqueues and merges. Get positive acknowledgments from Main, builders
   (including `release: none`) and other authorities or automation. A config
   edit, silence or a queued notice is not acknowledgment. Keep the pause
   through edits, rollback, cleanup and verification.
2. **Record hold intent.** Main serializes hold edits from before inventory
   through resume. From complete live evidence, record repository and active
   label IDs and exact held open PRs in a durable ledger. Inventory existing
   holds on newly discovered PRs before adding temporary ones. Record temporary
   additions separately before applying them, and intentional additions through
   Main even if already held. Defer intentional removals until after maintenance.
3. **Prove quiescence before each apply or rollback.** Hold open PRs covered
   by the current or intended publication policy or affected protection.
   Wait for all started publication operations to finish and reconcile any
   uncertain request and its outcome on GitHub. Then disable auto-merge/dequeue
   and verify live `hold`, the same active label ID and explicit absence of
   auto-merge and queue entries for each affected open PR. A snapshot taken
   before the drain, a command exit or missing queue data is not proof. Include
   newly opened, reopened or retargeted PRs that enter scope. Reconcile
   unexpected merges or other drift. Repeat this proof before editing again
   if cleanup has already started.
4. **Prove preservation before resume.** Verify the final (or restored)
   effective config, live protection and that all publication paths honor `hold`.
   Remove only confirmed maintenance additions without original or later
   intentional hold intent. Re-read GitHub while still paused: require the
   same active label ID, the exact original and newly intentional assignments
   on their recorded PRs (including any that closed), no remaining
   maintenance-only holds, and known disarmed/unqueued state for affected
   open PRs. Compare by PR number, not counts, and reconcile inventory changes.
   Resume only with explicit Main clearance and verified effective instructions
   for each publisher. After an authority migration, start fresh attempts under
   the verified final policy. Do not replay arms or reuse pre-pause releases.

At any step, missing coordination, uncertain intent or incomplete live evidence
blocks the edit or resume. Keep publication paused until reconciled.

### Native merge queue

Dry-run is read-only. Before enabling or tuning the queue outside a verified
first install, follow [policy maintenance](#preserve-pr-holds-during-policy-maintenance).

Use `review_bot.ruleset.merge_queue: true` when concurrent merges cause strict
up-to-date-head (`BEHIND`) churn. GitHub tests a synthetic head against the latest
base instead of repeatedly merging main into every PR and triggering full review.
This is native GitHub queue mode, not the bot's legacy merge lane/batch or a
branch updater. Repository plan/capability and rollout approval remain prerequisites.

Required checks are producer-bound project CI plus Review App-bound `app-approval`.
Do **not** require `codex-review` on queue heads: the bot does not publish it there.
`app-approval` subsumes it because each member must retain a non-dismissed,
exact-head Review App APPROVE, and the App issues APPROVE only after passing review.
The App gate also checks hold/draft/Gate boxes. Human approval count stays 0,
strict checks stay enabled and bypass actors stay empty.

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

Rollback: follow [policy maintenance](#preserve-pr-holds-during-policy-maintenance)
before setting `merge_queue: false`, reviewing `ruleset --dry-run` and
reapplying. Only the explicitly selected Fleet-named ruleset may have its queue
removed; planning restores App-bound `codex-review` alongside `app-approval`.
Other rulesets remain project-owned and can still stall queue or rollback.
