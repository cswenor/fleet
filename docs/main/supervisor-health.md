# Supervisor health, quota and wakes

## Quota and PARK

Settled canonical attempts are not PARK candidates. A verified retirement plus
newer guarded slot launch supersedes an obsolete park; unknown incarnation alone
still blocks. Each new blocked quota episode relays once as ordinary status.
To resolve an active park explicitly, from Main's configured terminal:
`fleet --config CONFIG park-reconcile --launch EXACT_ID --evidence 'non-secret proof'`.
The private append-only receipt takes effect on the next supervisor cycle.
Inspect `supervisor.json` → `governor.reconciliations[receipt_id]` for
`consumed`/`ignored`; stale receipts never clear later parks. This is not launch
admission reconciliation and never authorizes stopping a builder.

Supervisors and admission commands on the same host and state root share aggregate
provider observations in `${XDG_STATE_HOME:-$HOME/.local/state}/fleet/_shared/`
(`quota-<provider>.json`, mode `0600`). Projects with distinct OMP account pools
must use distinct, non-secret `quota.cache_scope` slugs. This changes only the
quota directory (`fleet/_shared/pool-<lowercase-slug>/`), not project state. Each
project applies its own reserve and source age limit; a failed refresh replaces
passing evidence with a bounded retry delay, never a PARK signal. An invalid cache stays fail-closed;
after verifying the diagnosis, remove only that provider's bad JSON file, not its
lock file. The next collector will refresh usage. See the [README](../../README.md).

## Health signals and wake delivery

Legacy health signals assume the [single private config](installation.md#install-production-and-reporting)
used by the running supervisor. Diagnose with that file and the same state root,
not a second config pointing at live legacy state.

A settled builder's idle alert can be suppressed by Pad done on the exact
workspace and item recorded at launch, or by a verified post-publication
handoff on a different next item. The settled-completion check keeps the alert
if it cannot match the launch's Pad identity. Positive completion is cached
only in supervisor memory for the launch, attempt and Pad binding.
Raw health flags and other urgent kinds remain unchanged.
For a legacy No-PR lane-free notice, a fresh Pad read must match that launch
identity and confirm the item is done. If it cannot, Fleet keeps the idle
alert and withholds the lane-free notice. Merge and PARK proofs need no Pad
status refresh.
Outside TASK-83's verified idle lane-free case, a settled attempt with
a verified next-ref handoff but no ready message retains nonurgent
`settled, no ready report` once per
launch after `builder.ready_report_minutes` (positive finite, default 15) from
settlement. For legacy attempts without a settlement timestamp, the timer starts
at the first verified handoff observation and persists in supervisor state.
This fallback does not write Pad or authorize/schedule a launch.

Main may declare intentional scratch paths with
`coordinator.expected_worktree_globs: ['/var/tmp/project-scratch/TASK-*/wt*']`.
The optional list defaults to empty; every pattern must be a nonempty absolute
path glob. Matching uses case-sensitive Python `fnmatch` semantics (`*` also
matches path separators), without filesystem expansion or symlink resolution.
Configured lanes and the project root are excluded before matching.
Matches stay in `status --json` inventory `stray_worktrees`, additionally listed
in `expected_worktrees`; text status marks them `Expected scratch worktree`.
The supervisor emits one plain `expected scratch worktree: <path>` status per
continuous observation, never urgent; undelivered old urgent retries for a newly
declared path are discarded. Nonmatching strays retain normal urgency.
This does not permit builders to create extra worktrees or remove any worktree.


`stalled` is urgent by default: working UI without a new canonical session JSONL
event for `builder.stall_minutes` (60), or an owned open PR's terminal failed/
cancelled CI older than `builder.stall_after_ci_minutes` (20) with no later event
in working/idle/draft UI. CI counts only when the PR head is from the project
repository; a matching fork branch or unknown head repository does not count.
Both thresholds are per-project config. Background UI
(live async-job ⚙ indicator) counts as progress and never raises stalled under
either rule. Spinner output alone is not progress. Unknown launch/log evidence
reports nonurgent `progress_unknown`; inspect task, PR/check names, event age and
UI before deciding. No lane input, Esc or automatic restart is authorized.

A retried legacy CI stall notice can describe an old observation. Before acting:
- Use `fleet --config CONFIG status --json` to confirm the same live launch still
  owns the PR branch.
- Check GitHub for the open PR's current head and the failing check on that head.
- Check the current launch's canonical session JSONL for an event after the
  failure. Later progress invalidates the CI stall; assess any independent
  no-progress stall separately.

If the owner, branch, CI or JSONL evidence cannot be confirmed, wait for a fresh
observation. The queued notice alone does not establish a current stall.

`builder.max_turns` is an advisory ceiling (default 300; `0` or `null` disables
new notices). The current launch's JSONL supplies `progress.assistant_turns`;
missing, unreadable, ambiguous or incomplete evidence waits for a later read.
At the ceiling, the supervisor queues one notice to Main per launch, even
across restarts or gaps in observations. `urgent.events` includes
`builder_turn_limit` by default (native question); omitting it keeps the notice
ordinary status when sent. Fleet skips notices it knows are obsolete and uses
standard alert retries. A lost send response can cause a retry, and ownership
can change between the pre-send check and delivery. The notice adds no provider
or GitHub reads and does not PARK, interrupt, hold a PR, or restart a builder.

On receipt, confirm the same launch still owns the task. Coordinate a clean
commit or review boundary using the [builder handoff procedure](../../.omp/skills/fleet/references/builder-threads.md#rotate-at-a-clean-boundary).
For unfinished work, confirm watch and decision coverage through the transition
and check fresh admission before asking for a cooperative PARK. Keep the current
owner working if a handoff would strand the PR. For finished work, use the normal
FRESH-READY path; neither route waives idle, admission, or publication gates.

Main liveness is monitored read-only each cycle (TASK-68).
`coordinator.liveness_minutes` defaults to 5 for observed bare shell/crash UI
or a retained omp UI with no omp process on its pane in complete Orca inventory.
Missing/disconnected/orphaned terminals alert immediately as urgent `main_down`.
An omp UI counts as up only with a matching omp process and terminal identity.
Unknown observations emit ordinary `main_unknown` after
`coordinator.unknown_alert_cycles` consecutive cycles (positive integer, default 3).
Configure `coordinator.escalation_run` with another attended Run's bare ID so a dead Main's
own inbox is not the only destination. Recovery clears liveness dedupe; no automatic
restart is authorized. Scratch CLI proof and deployment boundaries are recorded
in the roadmap; shared deployment remains Main-owned.

TASK-82 adds a narrow Main-only input exception. `coordinator.wake` (boolean,
default true) peeks only this project's Run. Actionable unread mail older than
`wake_after_seconds` (positive finite seconds, default 120) permits one fixed
inbox reminder only after proving the bound Run, connected writable OMP identity,
exact idle pane and current empty composer via the shared recognizer. Draft,
working/background, dialog, unavailable screen or unknown identity never permits
input; `main_unread_unwakeable` relays nonurgently to `escalation_run` only after
the oldest actionable message reaches `unwakeable_after_seconds` (positive finite,
default 900), once per actionable set. Native question/escalation messages are
actionable (the decision/urgent classes in `fleet wait`); status-only backlogs
never wake or relay. `wake_cooldown_seconds` (positive finite, default 600) limits
each actionable set, including ambiguous input attempts. New statuses do not
change age or dedupe. `--no-deliver` never inputs.
At the native 100-row cap, observed actionable prefix IDs drive cooldown/dedupe;
capture completeness remains unknown.
Restored panes with null `programStatus` need idle/done agent state, no interrupt
and every other identity/real-screen proof; null never establishes idle alone.
The private `supervisor.json` → `main_wakes.attempts` journal records time, Run,
oldest unread ID, set digest, metadata/screen-hash proof and send outcome before
any input. Peeking never delivers or acknowledges mail. No builder input,
screenless idle inference, automatic restart or deployment permission is added.
Both attempt history and unwakeable-set signatures retain their latest 200 entries.

For Main and builder wakes, Fleet saves any reported uncertain request ID and
looks it up once without sending input again. Only completed acceptance for the
same terminal incarnation counts as sent, not as a started turn. An inconclusive
lookup leaves the existing cooldown and builder deduplication in place.

TASK-101 adds `coordinator.builder_wake` (boolean, default true), independent of
Main wake. Each cycle reads only current open primary/carried attempts and
matches native status mail to the pending question's unique subthread,
configured Main terminal/Run, builder recipient and exact `Re:` subject.
 Before one fixed reminder + Enter, prove the launch worktree/incarnation,
 unbound builder identity and the same exact-pane idle/empty composer as Main.
 A legacy replacement dispatch without exact per-slot acceptance blocks wake,
 even when the new omp reuses the same pane. A matching reply to the older
 attempt follows the delayed Main-only notice below; it never prompts the
 replacement. No draft, working/background, dialog, unavailable screen or
 unknown proof inputs.
The private `supervisor.json` → `builder_wakes` journal precedes input; one
attempt per question/reply pair survives ambiguous sends without retry for that
launch. Different decisions also honor `wake_cooldown_seconds`. After
`unwakeable_after_seconds` from the reply, unsafe proof emits one ordinary
`builder_reply_unwakeable` status to the coordinator Run. Delivery off never
inputs. Main wake, restart and settlement rules are unchanged.
The fixed reminder requires `thread check` followed by `thread wait --timeout
600`, both with the supervisor's shell-quoted loaded config path; a missing,
relative or nonprintable config path refuses input rather than guessing.
Builder-wake cycles snapshot launches under the launcher lock using only file
reads, then release it before all native inbox/terminal proof and wake input.
Wake takes a nonblocking per-slot lease before its task lock; a busy lease skips
the slot until the next cycle. It holds that lease across native proof, final
launch/question revalidation, journaling and send. Launch/restart hold the same
lease across terminal mutation, so retirement/reuse cannot race wake input.
Main-invoked `launch`, `restart` and `relaunch` wait up to 15 seconds for this
slot lease. A still-held lease exits **4** (retryable) with the readable slot
path and holder PID, operation and UTC start; retry later, never loop tightly.
Supervisor wake/PARK remain nonblocking. Reconcile and `thread stop` do not
take a slot lease; their existing lock behavior is unchanged.
Wake lock order is slot → `thread-wait-TERMINAL` → task. The shared
terminal decision lease is nonblocking for wake: an active wait skips that cycle.
It spans proof/journaling/send and is released immediately after native send,
before receipt lookup or persisting the result. `thread wait` acquires it with a 15-second bound
and retryable thread-busy diagnostics. Thus a decision cannot return and resume
builder work between the final authority check and wake input. Read-only steering
checks do not need the decision lease.
Supervisor PARK holds its slot lease across native proof, file revalidation and
delivery, without the launcher lock. Lane-free proof/transport also stays outside
launcher.
Lane-free reservations precede transport; known native IDs are merged under the
short `needs-next` lock, never by reacquiring the launcher lock. After at most 5s
of receipt-lock contention, the supervisor journals the known ID as a
`pending_receipts` entry in its own ledger and reconciles next cycle, never
resending. Unknown/ambiguous native sends still forbid duplicates.

Builders may end their turn after recording a pending decision and finishing
unaffected work. On the wake reminder, use the original config for `thread check
REF`, then `thread wait REF --timeout 600` to read and durably record Main's
reply before continuing. `thread check` only covers steering, not decisions.

## Urgent relays

Urgent supervisor relays use native type `question` and subject prefix
`[urgent] `; native `urgent` is unsupported. `urgent.events` defaults to stalled,
idle, wrong-model, stray-worktree, merge-group failure and PR-stuck conditions;
`[]` disables upgrades. `urgent.pr_stuck_minutes` defaults to 45; the persisted
timer starts at first observation and resets on state/head/merge-state/check/
review progress, not comments or `updated_at`. On GitHub.com a different
repository ID or a legacy timer without an ID starts a fresh interval. On
upgrade, an ID-less legacy timer can start one new inactivity episode for the
same stalled PR. It cannot notify before the full interval; normal urgency
upgrades apply afterward. Retry behavior for notices already queued is
unchanged. Routine relays remain `status`.
Urgency is advisory and unauthenticated, never authority or permission to
stop/restart, merge or deploy. Keep builders unbound to **every** Run.

### PR churn advisories

`pr_churn` is urgent by default, even with routine PR status mail off. Its
counts and divergence marker are advisory GitHub observations, not authority
to freeze, close, or merge. Check the live PR and discuss narrowing,
redesigning, or closing-and-rewriting instead of repeating review rounds.
Retries use current thresholds and PR evidence; closed, merged, draft, parked,
or temporarily unobserved PRs do not get stale notices.
See the [thresholds and opt-out](../../README.md#supervisor-and-launch).
