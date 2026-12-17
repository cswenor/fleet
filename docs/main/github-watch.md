# Watch PRs and troubleshoot GitHub collection

## Keep the builder watch armed

If GitHub errors while creating a PR, use the
[ambiguous-create procedure](../../.omp/skills/fleet/references/pr-create-recovery.md)
before any retry.

Finite long work runs via omp async shell; completion wakes the owning session.
Its job timeout may exceed 600 seconds. Every foreground/background inbox or CI
wait segment, including wait-tool calls and watcher timeouts, is at most
**600 seconds (10 minutes)**, not an overall job-runtime limit. Between waits,
builders run `thread check REF`, process each message before `--ack TOKEN`, and
inspect all native inbox types at natural checkpoints. Never re-wait before
acting. Bounded event waits plus checkpoints are not model-turn status polling.
For PR state (including initial failure/DIRTY, reviews, queue failures and merge):

```sh
fleet --config ~/.config/fleet/fleet.yml watch-pr PR_NUMBER --timeout 600
```

While owning an open PR in the configured repo, builders **MUST** keep this armed as an **async background
command** with `--timeout 600` (or less). Process each event and the steering
checkpoint before re-arming after every completion (including timeout/error)
until merged or closed; work on actionable items or use a wait of at most 600
seconds only when blocked. Unchanged initial events are deduped per caller terminal/repo/PR
in private state; `--include-seen` re-emits them. Native `ORCA_TERMINAL_HANDLE` wins
over the `--terminal` fallback; anonymous calls retain repeated initial delivery.
Terminal `event: merged`/`closed` always returns immediately, even with a prior
receipt: stop looping. `github_budget_deferred` exits 5 with Unix `until`; wait
until reset in bounded async segments with steering checkpoints before re-arming.
`watch-pr` snapshot reuse supports GitHub.com only, not GitHub Enterprise Server.
Watches look up the GitHub.com repository ID once per invocation. Reuse requires
the same ID and a fresh supervisor snapshot (one observed cycle plus 15 seconds,
including collection duration). Legacy snapshots without an ID are not evidence.
`--debug` gives age, period, expected next completion, source and poll counters.
Stock credentials are used for the ID lookup only when no App is configured.
If configured App credentials cannot verify the ID, the watch fails closed.
Until a project's supervisor restarts onto this version and publishes a new
snapshot, watches ignore its old snapshots. App-backed watches collect PR data
directly during that gap, increasing GitHub reads. Main coordinates supervisor
restarts with the owner. Stock-only watches wait for publication, then return
`snapshot_unavailable` (exit 6) after three missed cycles plus slack or the
bounded watch timeout. If the result has `reason: repo_id_missing`, coordinate
a restart of the project supervisor before re-arming. With owner approval, use
`systemctl --user restart fleet-cswenor-fleet.service` for Fleet on Linux.
`repo_id_mismatch` instead means the published ID is wrong for the watched
repository; check the project binding. Only a resolved App permits direct PR
reads, and the PR's base repository must have the verified ID. Do not rename or
transfer the repository or reassign its slug while Fleet is watching it.
Quiesce Fleet before changing the slug or its owner, then re-arm
for the intended repository. `status` reuses fresh shared GitHub data while
still refreshing local health/quota; admission remains independent.
Unchanged armed PRs double their interval to a 300-second cap, resetting on change.
`fleet status` / JSON `github_usage` shows top hourly process consumers (60-second
buckets, bounded history), including command kind, PR/ref, PID and REST/GraphQL.
Fix reported failures even if re-arm now waits; inbox silence is not success.
Cancelled/non-success head workflow checks are omitted only with a proven newer
same-workflow/head run; bounded or unknown linkage retains failures. Healthy or
pending-only heads need no extra workflow reads; process-local memoization avoids
repeat reads for unchanged head/check-suite/conclusion evidence.
CI Actions-only watches may additionally use `gh run watch` or run_watch, but never
replace the full PR watcher with those or retired `pr-wait.sh` scripts. No model-turn polling.
See the [stock omp/gh audit](../stock-omp-gh-audit.md) for what stock watches
cover and why Fleet keeps the whole-PR watcher.

### Review Bot PRs from a Fleet lane

Only the [Main-approved log-mode bot procedure](launch-builders.md#review-bot-tasks-from-a-fleet-lane)
uses stock `gh` in place of `fleet watch-pr`. A Fleet snapshot, App or matching PR
number does not identify a bot PR. Use explicit GitHub.com and repository:

```sh
GH_HOST=github.com gh pr checks "$PR_NUMBER" --repo github.com/cswenor/fleet-review-bot --watch --fail-fast
GH_HOST=github.com gh pr view "$PR_NUMBER" --repo github.com/cswenor/fleet-review-bot \
  --json url,state,headRefOid,baseRefName,mergeStateStatus,reviewDecision,mergeCommit,mergedAt
```

Run the checks watch asynchronously with an outer timeout of at most 600
seconds. It watches CI, not PR state. Inspect the PR with `view` at each
watch completion (including timeout/error), act on failures or changed
head/review/conflict state, and check Fleet steering and native inbox before
re-arming. Stop on observed `MERGED` or `CLOSED`; `CLOSED` is not publication.
Keep the watch armed until Main takes coverage if the work must pause.
Before every re-arm, wait 60 seconds inside the next bounded async segment
to avoid repeated wakes on unchanged failed, pending or settled checks.
Never infer a merge or
exact-head CI from a green watcher exit alone. No Fleet PR relay or shared
snapshot coverage is implied.

## Watch events and baselines

TASK-118 routes PR/head/check/comment/review/merge-group relays only to the
coordinator Run; builders receive those transitions through `watch-pr`, not
duplicate terminal mail. The supervisor-only `pr_stuck` inactivity timer retains
a builder copy because `watch-pr` has no equivalent timer. PARK and other
explicitly addressed task messages keep their existing destinations.
Supervisor check relays compare only `(head SHA, overall conclusion)`; pending,
success and failure changes relay, individual job transitions do not. Same-name/
head attempts supersede old check runs only with matching App/check-suite proof;
workflow-history supersession retains its existing same-workflow/head proof.
Independent or unknown producers keep their failures, including legacy snapshots.

`watch-pr` claims ownership by slug, PR and resolved terminal
(`ORCA_TERMINAL_HANDLE`, otherwise `--terminal`, otherwise anonymous) before its
ID lookup. Receipts and baselines are isolated by verified repository ID.
Registering a replacement changes the private generation; older watches return
`{"pr": N, "event": "superseded"}` at their next interval or after an in-flight
collection. No process is signalled or killed. Do not re-arm a superseded job:
its newer watch owns the wait.

Ownership and event commits for one repo/PR do not block another. After updating,
let any running old watch finish, then re-arm. Old state is not migrated; the
first new watch can re-report initial events.

On case-insensitive state storage, a case-only config change can still resolve
to the existing state root, but `watch-pr` keys use the configured `repo`
spelling, not the filesystem's directory spelling. Preserve the exact `repo`
spelling used by your existing watches to retain their ownership, receipts
and baselines, even if the directory name uses different casing.

TASK-148 retains head-specific check baselines across watch invocations for named
callers. Completion between timeout and re-arm emits one aggregate checks event;
first-ever green stays quiet. Individual job progress is silent while the overall
rollup is unchanged. Private baselines expire after 24 hours, cap at 128 callers
per repo/PR, and are cleared on observed merge/closure or replaced on head change.
`--include-seen` remains an initial-attention override, not a success replay flag.

TASK-133 limits initial-state attention to merged/closed, DIRTY, failing checks,
hold active and draft. An already armed or queued PR keeps waiting, including
when only its update timestamp changes. Actual armed/disarmed and queue
entry/exit transitions still wake the watch. Initial-event keys label their
dedup evidence `failing=[]`: an empty list means no failing-check evidence,
not that the PR has no checks. Human-readable subject/body omit that list.

TASK-141 treats a cleared auto-merge request with a queue entry as consumed,
not disarmed. Enqueue reports `merge_queue entered (auto-merge consumed)`;
merge reports its terminal state without disarm/queue-exit noise. Known-absent
queue evidence still permits a real disarm; unavailable queue evidence reports
`auto_merge cleared; queue state unknown`.

## GitHub read identity and budgets

Direct `watch-pr` PR data requests, including REST pages and GraphQL, use the
remaining `--timeout`. If time expires before the watch accepts the direct
result, it returns `timeout` (exit 0) without updating the baseline or receipt.
Once accepted, local writes and the response can finish after the deadline.
App installation lookup, token mint and repository-scope verification use the
same remaining budget, including during renewal between REST pages. Auth
that runs out of time returns `timeout` without starting another GitHub read.
Late-token revocation is best effort and bounded per transport operation,
not by a wall-clock deadline. Total runtime can exceed `--timeout` (for
example, during DNS resolution). Fleet cannot revoke a token if no response
supplied it.

Use `watch-pr N --debug` or `serve --once --no-deliver --debug` for conditional
REST request/304 evidence. Compare budgets only within the same token pool.
Below 10% REST remaining, collection backs off; local health continues and one
nonurgent budget report marks the reset window. Direct App-backed watches show
stale approvals on their original heads; snapshots retain carrier display.
Display-only differences do not wake a watch.
If budget blocks merge-group membership lookup, direct watches return
`github_budget_deferred` when there are no observed events to report.
No unproven failure is attributed to the PR.
Optional Actions/queue permission failures retain check/group failures and report
unknown data instead of terminating a watch. Required errors include sanitized
endpoint paths and bounded diagnostics. Never transfer another project's token
for a probe; its owning Main runs post-deployment installation-token acceptance.

TASK-144: configure `github.read_auth.app_env_file` and `installation_id` to
isolate supervisor/status/watch reads from the shared personal GitHub pool.
Use the project's owned 0600 Builder App EnvironmentFile outside Git; an existing
review-bot Builder receipt can be named explicitly. The installation must select
only that project's repository. Fleet injects short-lived read-only tokens through
the child environment, never cwd credential helpers, argv or persisted state.
`status` shows App-installation versus stock identity and the last REST budget.
App credential/mint/scope failures report sanitized stock fallback.
Missing installation grants report `read_auth App lacks NAME:read` and fall back
before collection. Required grants: metadata, contents, pull_requests, issues,
checks, statuses, actions and merge_queues, each read (write grants satisfy read;
tokens request only read). Subsequent permission errors/low budget do not switch
pools or silently discard statuses/checks. Compare only like identities.
Request-attribution consumer rows include the selected identity pool; legacy
rows remain `unknown`. App JWT maintenance requests are separate from
installation-token reads. Stock labels describe the existing gh credential
source, not proof of a personal account.
The owning project's Main configures/proves its own installation; never borrow
another project's private file. Writes, publication gates and rollout approvals
are unchanged. Merge does not authorize shared installation or service restart.

## Churn on reused branches

Commit and diff-line counts cover the full PR against its target. A replacement
PR can inherit changes reviewed in a closed PR. Before escalating a size-only
advisory, compare against the earlier closed PR's head and ignore size signals
caused solely by inherited changes. Still act on new churn or independent
review signals.

## Supervisor PR relays and critical paths

The [log-mode supervisor](../design/lane-event-log.md#disposable-supervisor-projection)
does not send these relays. Main uses the [manual PR checks](../design/lane-event-log.md#manual-pr-notice-fallback).

Supervisors do not enqueue routine PR status mail by default. Set
`github.relay_status_events: true` to opt in to PR status changes.
On Orca versions that notify the terminal on enqueue, routine status mail
can interrupt a filtered wait.
Disabling the setting drops pending routine retries; snapshots, `watch-pr`,
merge-group relays, stuck-PR detection, and health/decision alerts continue.
Suppressed relays don't invoke [event hooks](../../README.md#local-hooks).
Enable routine relays if your hook needs those events. A failing hook can stall
later deliveries; see the linked recovery guidance.

On GitHub.com, churn advisory suppression and auto-merge transition relays
use the collected repository ID and PR number. A replacement repository does
not inherit either state. After an upgrade, a legacy churn receipt without an
ID may cause one new advisory for an already-notified open PR; an ID-less
auto-merge baseline cannot prove a transition. Restart the project's supervisor
with owner approval to pick up the change. Pending relay retries are unchanged.
An identical disarm can relay again after the PR leaves tracking or is observed
armed again, even if that armed observation did not generate a relay.

Queued PR inactivity notices carry the GitHub.com repository ID. A notice is
discarded when a later collection observes a different repository ID.
Legacy notices without an ID, and retries when no current ID is available,
follow the existing delivery rules.

A builder's copy of a `pr_stuck` notice can be lost if delivery to Main succeeds,
the builder enqueue fails, and Fleet then reports the builder disconnected.
Main still receives the notice and forwards it to the builder if needed.

Use `fleet --config C critical-path add PR`, `remove PR`, or `list` from Main's
terminal. Critical-path designations are GitHub.com-only. GitHub Enterprise
Server pagination is tested separately and does not provide designation support.
The supervisor and Main must both use `github.com` without `GH_HOST` overrides.
Each command verifies the live GitHub.com ID using the supervisor's auth policy,
including stock `gh` fallback, and requires a fresh supervisor snapshot with the
same ID. If the snapshot is stale, unavailable, or mismatched, restart or repair
the project supervisor; the command does not change designations. There are no
added periodic reads. Another repository's list and legacy lists without an ID
are ignored; re-add still-relevant legacy PRs. Local changes take effect on the
next cycle without changing GitHub labels or CI. Listed open PRs replace
the ordinary stuck alert with `Critical path stalled` after `urgent.critical_path_stall_minutes`
(default 60), with the same `pr_stuck` urgency and draft/parked exclusions.

When upgrading to repository-bound designations, back up `critical-path.json`.
Restart the project's supervisor with owner approval before using the upgraded
`critical-path add` or `remove`; using those commands with an older running
supervisor is unsupported. On downgrade, restore the designation backup before
starting the older supervisor.
