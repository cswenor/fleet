# Opt-in auto-merge and merge queue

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

Both releases default to clean independent final-head PASS. Either may use
`BASELINE-ONLY` only where target policy permits and the current launch and
live config both opt in (`publication.baseline_only: true`, default false).
The builder must post the distinct verdict, full head and one project Pad
follow-up per confirmed PRE-EXISTING finding, then arm from the launch slot
with both `--baseline-launch` and `--baseline-comment` flags every time. See the
[comment format and exact command](../../.omp/skills/fleet/references/review-and-publication.md#opt-in-botnative-auto-merge-mode).
The diagnostic `baseline-preflight` does not authorize arming. The flagged arm
revalidates evidence just before sending; it cannot prevent changes after the
last verification and before GitHub accepts arming. Fleet cannot verify whether
the finding list is complete or the follow-ups address the findings. The
unflagged CLI cannot distinguish a mislabeled BASELINE-ONLY from a clean PASS.

With `release: main`, for each exact-head `release_ready` request, Main checks:

1. Independent unadvised reviewer/session evidence and eligible exact-head verdict.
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
not MERGE GO, and record the ruling on Pad. The builder then runs the flagged
arm command for BASELINE-ONLY. For clean PASS, the builder or Main can run
`fleet --config CONFIG review-bot arm N --head FULL_SHA`, recording
the observed actor and exact release/head. Builders never merge
directly/admin or touch the hold label. A new push invalidates RELEASE and
requires fresh review/CI/App approval and a new ruling.

With `release: none`, immediately after eligible exact-head evidence is
posted on the PR, the builder uses the command for its verdict, before
CI/App completion, without requesting or waiting for Main RELEASE. Record the
actual arming actor and PR/head on Pad. GitHub itself must enforce configured
Review App exact-head APPROVE, required checks and App-owned `app-approval`; this policy
changes arming timing, never merge eligibility or bypass authority.

In either variant, **before any push after arming**, the builder must disable
auto-merge/dequeue and verify removal. Unknown removal evidence blocks pushing.
Only then push, obtain and post fresh exact-head review evidence, and rearm for
that verdict; `main` additionally requires fresh CI/App gates and a new RELEASE.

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

In auto mode hold joins `github.parked_labels` for stuck timers only. Removal
starts a fresh full interval; real CI/group failures remain visible while held.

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

Use the [guarded arm command for the verdict](#opt-in-native-auto-merge-publication).
Its native `gh pr merge --auto` request enters the queue once GitHub's required
gates allow it; pending gates may first leave auto-merge armed. Output distinguishes
`armed`, `queued`, terminal outcomes and unknown queue visibility, retaining the
observed `merge_queue_entry`. Null actor is unknown, never identity proof.
Keep the watcher armed through actual merge and disarm/dequeue before any push.

Rollback: Main pauses publication with hold, disables auto-merge/dequeues and
verifies removal, then sets `merge_queue: false`, reviews `ruleset --dry-run`
and reapplies. Only the explicitly selected Fleet-named ruleset may have its
queue removed; planning restores App-bound `codex-review` alongside `app-approval`.
Other rulesets remain project-owned and can still stall queue or rollback.
