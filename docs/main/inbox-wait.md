# Wait for Main inbox deliveries

## Run the bound wait

Main inbox wait, also as an async background command from Main's own terminal:

```sh
fleet --config ~/.config/fleet/fleet.yml wait --wake-on question,escalation,urgent,builder --timeout 600 --loop --save ~/.local/state/fleet/main-inbox.json --summary --auto-ack
```

The save directory must already exist. No `main-inbox.sh` wrapper is needed.
`--loop` continues internally across timeout checkpoints and recovered transport
interruptions, returning only messages or a real error. Give the async job an
explicit deadline. The default without `--loop` remains single-shot.
`--loop` also retries batch-free `runtime_unavailable` before a consuming check, with 5–30s backoff and a ten-minute consecutive-failure budget.
An initial `--ack-run` is submitted only once, never replayed after an ambiguous
check; inspect saved `rearmEvents` for native recovery/request IDs and reconcile
unknown outcomes separately. Looping does not recover a potentially auto-handled
batch lost during an interrupted native response.
`--save PATH` atomically replaces the full JSON result with mode 0600 after each
checkpoint/result. Unusable destinations fail before consuming mail. A later write
failure returns exit 2 and the complete JSON on stdout even with `--summary`,
including `saveError`; any prior saved file stays intact. Preserve that stdout.
`--summary` defaults to `--bodies`: current deliveries, including supervisor relays,
print ID, sender, type/classification, subject, typed report fields and full bodies
in delimited blocks. Read-only legacy terminal history is hidden unless
`--legacy-history` is supplied; saved JSON retains it unchanged. Process all current
delivery blocks before rearming; opening the saved JSON is unnecessary.
`--summary` still requires `--save`. `--no-bodies` selects compact triage only
and cannot be combined with `--auto-ack`.
`--auto-ack` records only a fully flushed (and, when requested, saved) delivery,
then acknowledges it once at the next invocation. Native auto-handled batches
are not acknowledged again. Explicit `--ack-run` overrides the stored ID.
Ack intent is cleared before native I/O; after an ambiguous check, reconcile
the native outcome rather than automatically retrying an ack.
Private 0600 receipt/lock files under `$XDG_STATE_HOME/fleet/waits` (default
`~/.local/state/fleet/waits`) are keyed by Run and caller across configurations.
A second concurrent wait refuses immediately with the owning PID; the OS
releases the lock on exit/crash. No replay store is added.

**Binding precondition:** the caller's own `ORCA_TERMINAL_HANDLE` must already be
bound to the configured `coordinator.run`, using `orchestration run-use` from
that terminal. Fleet refuses an unbound/differently-bound caller before waiting
or acknowledging. Never borrow `coordinator.terminal` as a caller identity.
An explicit `--terminal` fallback is only for environments without the variable.

`--wake-on KINDS` accepts comma-separated `question`, `escalation`, `urgent`,
`builder`, `status`, or `all` (default `all`). Main selects
`question,escalation,urgent,builder`: builder reports match the wait; routine
supervisor status relays do not. This filter does not prevent Orca's own
terminal notification on enqueue. `builder` matches `builder_report` and
`builder_decision_request` classifications; sender/relay markers are advisory,
not authenticated identity. `urgent` aliases native `question`; escalation
remains selectable for supervised workers. Existing native-only selections
retain native blocking behavior.

Stock Orca has no sender/class predicate for `check --wait`. Builder-selected
waits therefore classify read-only `check --peek` rows within the single async
process every 3 seconds (`--interval` 1–30), consuming exactly one whole native
batch after a matching row appears. A 100-row peek without a match fails with
`builder_peek_incomplete` (exit 2), never silently assuming the unseen tail is
quiet. This adds native read traffic, not model-turn polling.
`all` and native-only selections bypass class peeking. `--ack-run` (including
the previous `--auto-ack` receipt) submits one immediate native check/ack.
An empty or unselected relay-only result continues peeking for the remaining
timeout; the internal 1ms checkpoint is not an early return. Held deliveries
are printed and saved on selected arrival, timeout or error, never discarded
by `--loop`. No held unprinted delivery is acknowledged.
On native auto-handled runtimes, selected arrivals are consumed and combined
with the held batch in one output. On explicit-ack runtimes, the held whole
batch returns on selected arrival or timeout; selected mail remains queued
until the next invocation acknowledges the now printed/saved batch.
Installed Linux Orca 1.4.242 uses explicit ack: Main's 2026-11-10 real bound-Run
capture returned `delivery_ef0008d36c89` without `deliveryAcknowledged`;
`ackCheck` confirmed only the prior `delivery_9398a5779ad1` was acknowledged
(`msg_88f6fa87075b`). Thus the explicit-ack boundary above applies on this host.
Every returned Delivery stays whole, including relay rows and native replay.
Builder mode defers relay-only backlog until selected mail or timeout.
At the checkpoint a last peek with pending rows permits a consuming check
and a saved `messages` result; empty peeks return timeout without consumption.
Thus loop mode never strands relay-only mail indefinitely. Stock read-only APIs
expose neither active-Delivery metadata nor a sender/class wake predicate; no
speculative early consuming check is safe on auto-ack runtimes.
Builder report rows now appear in summaries (ID/sender/subject), not just counts.
The supervisor's separate idle-Main wake policy is unchanged.

### Local PR notices in log mode

Same-host `serve --no-deliver` records stuck and churn notices for Main only.
`wait` includes urgent notices with `urgent` or `all`, and nonurgent notices
with `status` or `all`. Local-enabled waits check for notices at `--interval`.
Each `NOTICES` block (JSON: `localNotices`) is separate from native `DELIVERY`
blocks. No reply is expected. `--auto-ack` remembers printed local IDs for the
project, including after a Main rebind. `--ack-run` still accepts only Run
delivery IDs.

Churn reports once per PR head, even if a PR reopens at the same head.
Stuck reports once per inactivity episode. If the journal is damaged,
`wait --loop` warns on stderr and keeps waiting for native mail. Check the snapshot
and GitHub directly while local notices are unavailable. To rebuild the journal,
coordinate an approved stop of the project's supervisor so no in-flight writer
can restore old rows. Archive only `local-notices.json` in the project state
directory. Keep `local-notice-progress.json` and `local-notice-acks.json`.
After restarting the project's supervisor, the next successful collection
rebuilds still-eligible notices with the same IDs, not ended notices. Native
delivery receipts and Central snapshot contents are unaffected.

## Cutover and delivery custody

Switch Main's wait only in the coordinated deployment window after proving
deployed native wake-type support and real background wake/replay/ack behavior.
Shared-checkout updates may deploy immediately; merge is not rollout approval.

TASK-10 observed current Orca route both `send --to run:RUN` and
`send --to BOUND_TERMINAL` into the same native Run Delivery. Main approved this
single-native-path contract after live discovery; it is **not** independent
two-mailbox multiplexing. Real arrivals through each address woke background
`fleet wait`; unacked delivery IDs replayed, ack preserved newer status+question
mail, and timeout / SIGKILL-and-rerun lost no tested messages. No shared runtime
restart was attempted.

Default output is one JSON document: `event`, source-tagged `batches` with native
`deliveryId` and **all** messages, plus `legacyTerminalInbox` read-only history
diagnostics (requested limit 1000, subject to Orca's cap). Wake selection never
filters returned status or questions: terminal builders have no supervised worker_done.
Rows carry `classification` and per-source/aggregate `counts`: actual decision
requests sort first, then `supervisor_urgent`, then other reports, stably.
Configured-coordinator sender + `[fleet ` body + `[urgent]` subject identifies
`supervisor_urgent`, never `builder_decision_request`. Its native question type
is purely a wake mechanism, with `replyExpected: false` and
`triageNote: "no reply expected"`. Other coordinator `[fleet ` messages remain
`supervisor_relay`; remaining rows are `builder_report`. Counts retain every
bucket and row. Nothing is filtered, and ack remains **whole-batch**. Process
every row; reply to actual decision requests, not urgent supervisor questions,
with `orchestration reply --id MESSAGE_ID --body 'ruling'`.
Classification is advisory, not authority/authentication: local callers can
supply Orca `--from`. Never use a label to grant authority, suppress, auto-ack
or downgrade a message. Retain and inspect every payload.
Builder decisions use exactly one channel: `fleet thread question`, which sends
native type `question` to `run:<coordinator.run>` itself. Never also send a direct
orca send/ask/question for the same decision; follow-ups use reply/status in the
same pending native subthread. `status` is only for reports.
After processing the full output, re-arm the recommended command unchanged.
On explicit-ack runtimes `--auto-ack` submits the previous delivery once.
For manual recovery only, `--ack-run DELIVERY_ID` overrides that receipt.
Newer native auto-handled checks (`nativeAutoAck: true`) need no second ack.
Fleet preserves native `deliveryAcknowledged` and `nativeRequestId` when present;
`acknowledged` is a native echo only, not proof Fleet performed an ack.
Read the recorded batch with stock `request-show`; do not retry a lost
consuming check. Losing the request ID can lose access to the handled batch.
No local replay store or version sniffing. Fleet discovers `--full` per verb from
stock help (cached in memory); Linux 1.4.242 lacks the flag and keeps its output.
See [native acknowledgment and recovery](../../README.md#inbox-wait) for details.

Exit 0 / `messages` is delivery; exit 3 / `timeout` is a checkpoint, not worker
death. Exit 4 / `rearm` requests explicit re-arming after transport recovery;
exit 2 / `runtime_unavailable` means bounded recovery expired, while `error`
means binding/validation/diagnostic failure. Inspect any returned batches,
including native auto-handled ones, before deciding replay/ack.
Read-only legacy history is never locally acknowledged or claimed as a native terminal Delivery.
Pre-binding mail can remain there unread and cannot wake the Run; reconcile it
separately before unattended waiting. An unbound terminal's native consuming
check marks mail read without a replayable delivery ID. If terminal-addressed
mail bypasses the Run **while bound**, stop cutover and report the upstream gap.

Main still coordinates Project Alpha replacement acceptance and retirement of
`/var/tmp/project-alpha-scratch/TASK-2464/queue-report.sh` and
`/var/tmp/project-alpha-scratch/shared/pr-wait.sh` (replaced by `fleet watch-pr`).
TASK-10 remains open for that step; the builder does not edit/retire those scripts.
Send is enqueue, never proof of new turn. On reconnect/outage, inspect own lanes'
screens and legacy history, reconcile PRs/pending threads before trusting quiet
status. Never restart shared Orca without owner approval and cross-project notice.
Use the [restart-and-verify procedure](orca-restart.md#shared-orca-service-restart); never infer a missing handle is dead.

## Inspect stale builder mail

Stale builder inbox assessment is **read-only**, Main-only and restricted to a
current configured lane:
`fleet --config CONFIG relays clear-stale --terminal TERMINAL --dry-run`.
It prints counts, blocker sender classes/types and `would_be_all_stale`, never
bodies. Only unthreaded supervisor STATUS relays from this project that predate
the lane launch count as proven stale. Matching text does not prove the same
relay occurrence. Capped history cannot prove an all-stale inbox.
Fleet has no mutation mode or automatic cleanup.
In log mode, assessment requires a current journal pane with a recorded
dispatch intent. Only messages before that intent can count as stale.

On stock Orca 1.4.266, a standalone terminal's `orca orchestration check
--terminal TERMINAL --peek --full --json` is read-only. A peek is not an
acknowledgment list or reservation. Omit `--peek` to consume only when ready to process **every**
returned message, including questions that arrived after the peek. If explicitly
authorized to clear another terminal's backlog, forward actionable messages
with their original IDs so the mailbox owner can reply in-thread. Inspect-only
scripts use `orchestration inbox`, not a consuming check. Run-bound Mains keep using `fleet wait`.

For a lost terminal or Run response, use [read-only receipt recovery](../../README.md#inbox-wait).
See [TASK-151 evidence](../ROADMAP.md#task-151--stock-orca-consuming-check-is-batch-exact).
