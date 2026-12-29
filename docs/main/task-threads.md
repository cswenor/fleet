# Open, carry and settle task threads

### Builder task threads

`fleet --config CONFIG thread open REF --slot PATH` records the canonical
Pad task thread, branch, slot and launch attempt. Only the current attempt
opens; Main handles unsettled predecessors. In legacy mode, an unresolved
dispatch blocks opening even with an unchanged terminal handle.

Use only `fleet thread question REF --body 'proposal/risk/decision'`. Success
JSON includes `sent: true`, `message_id`, `thread_id` and a notice. In log
mode, Fleet checks pending replies with one non-consuming history read. If it
records a reply, the new question sends with the ruling in `previous_answer`.
`not sent` means the new question did not reach Main. Run `fleet thread wait
REF` to record a reply before retrying. If Main answered separately, send an
ordinary status asking for a reply to the original question ID. A wait that
times out without finding a reply includes this guidance in JSON `notice`
(exit 3).
Do not pipe `fleet thread` commands; check their exit status. If Orca reports a
request ID for an uncertain question (including a typed report), ready, needs-next, or
PARK send, Fleet saves it and looks up the receipt once with `request-show`.
Only a matching, completed send receipt recovers the message ID. Without that
proof, reconcile with Main/native history. Never use `send --retry-request`:
Orca can create a new message when it has no receipt.
Previously sent supervisor lane-free notices still fence duplicate requests.
The supervisor no longer sends or retries those notices.

`Fleet: not found in the lane's repository or on GitHub (OWNER/REPO): VALUE`
is advisory, not a send failure. Fleet checks the first ten locally missing IDs
against the project's GitHub repository within a shared ten-second budget.
Unavailable lookups do not warn; a 404 also requires proof of contents access.

Use reply/status for follow-ups in the pending native subthread, not a new
direct question. **Main:** For every native `question`, run `orca orchestration
reply --id MSG_ID --body '...'` with its exact ID. A one-line reply linking an
earlier answer is enough. Ordinary messages leave questions pending; in legacy
mode they also leave the wait deadline unchanged. Each question has a unique
subthread, so late replies cannot authorize another decision.
Keep a bounded async `thread wait REF` armed until Fleet records Main's reply;
Fleet sends no reminders. Wait reads terminal history every two seconds without
consuming mail and returns the observation intact. The ledger keeps the newest
64 related metadata rows per attempt and compacts old indexes on write. Canonical
replies retain bodies for Pad retries. Check other inbox types separately.
Only questions, Main decisions and outcomes go to Pad.
In log mode, compare `question` and `question_subject` to the intended request;
`reply_already_recorded` is true if the answer was already recorded when the
wait first examined the receipt.
Per-task locks wait at most 15s, then exit 4 with `thread busy` and holder
PID/operation/UTC start. The wait returns after the decision is copied
to Pad; restart/Pad-write retry reuses that private copy. Native terminal history
is capped and expires on close: do not close before an unseen reply is copied.
`thread result REF --body 'publication receipts/outcome'` records the durable
outcome and settles only that launch attempt, without fake Dispatch completion.
If Main authorizes same-session continuation after settlement, the builder runs
`fleet --config CONFIG thread reopen REF --authorized-by MSG_ID [--reason TEXT]`
before any new question; never fall back to direct Run questions. Record the
actual Main ruling on Pad first; the supplied ID is audit evidence, not sender
authentication. Reopen requires the settled latest attempt and the same launch,
unbound terminal, live incarnation and worktree. It archives the prior attempt,
opens a linked native primary subthread and reports the authorization/reason to
Main and Pad. Repeating the current authorization returns that continuation.
Unsettled attempts refuse a different authorization; ambiguous sends require
reconciliation, while known-ID Pad retries never resend. Question/wait/result
operate on the new attempt; ready's original launch/publication guards remain.

After settlement, `fleet --config CONFIG thread ready NEXT [--body TEXT]` verifies
the current primary launch from its unbound caller terminal, completion proof
(a newer merge or [validated no-PR completion](retire-builders.md#guarded-retirement)),
and a concrete next-piece handoff after that boundary. Its idempotent receipt
stores the native question message ID before recording it in a Pad comment.
Retry the same known-ID receipt to finish a failed Pad comment without resending.
An unresolved send refuses duplicates as above, never a raw-send workaround.
Enqueue proves neither wake nor approval.

[Disposable log mode](../design/lane-event-log.md#task-thread-delivery) enables
the primary builder thread, including decisions, typed reports and steering,
but not continuation, emergency STOP or supervisor wake. A bound Main uses
the same native Run `fleet wait`; builders keep a bounded decision wait
because a native reply may enqueue without waking the pane. For merged work pass
`--pr N` to `ready` or `needs-next`; omit it for a settled Pad-done
investigation. `needs-next` also accepts `--pr N` for a PR from the exact task
branch that closed without merging after launch, if the exact settled result
has a standalone `No-PR: reason` line and Pad is done. A closed PR alone does
not qualify; an explicit open PR is still refused. In legacy mode, omit `--pr`;
the same no-PR result and Pad status qualify without a merge. For log-mode
`ready`, post the comment on NEXT with
`TASK-123 handoff: Next-Action: verify PARK refuses submodules` on line one.
Use the finished launch's ref in the prefix, not NEXT if it differs. Write
the comment at least 60 seconds after the merge or investigation handoff boundary.
`ready` requires an ASCII letter on the declaration line and refuses any
occurrence of a listed marker: `TBD`, `TODO`, `TBA`, `TBC`, `placeholder`,
`next step`, or `to be` followed by `determined`, `announced`, `decided`, or
`confirmed`. Case does not matter. Anything other than an ASCII letter or
digit separates words, including the letters of an acronym such as `T.B.D.`.
Markdown, inline code and angle brackets do not exempt a marker. Rephrase
actions containing markers, including `Fix the TODO` or `TODO_handler`.
Error-ended retirement makes the same check in addition to its existing
angle-field guard. Main still checks the action before restart.
Unresolved sends stay fenced; retry a known message ID only to finish recording.
Question/report, ready/needs-next and PARK keep the same request receipt lookup
and duplicate-send fences. The result recovery below does not change those paths.

### Reconcile a cut-off result

Give sending `fleet thread` commands at least 180 seconds of tool time. For a
cut-off `result`, the configured Run-bound Main terminal can settle only the
**current** log-mode launch with its saved result text:

```sh
fleet --config CONFIG thread reconcile-result REF --slot SLOT --launch EXACT_ID
```

Under the slot lease it refuses a live sender and checks the ordinary result
evidence. It reads native Run history without sending or consuming mail. One
exact match in a full response confirms the message ID; no match or an incomplete
response settles on Pad without confirming native delivery. Conflicting, multiple,
malformed or unreadable results refuse. The receipt records the Main identity
and history observation. Retry this command after a failed Pad write.

The builder's original `thread result` returns the settled receipt without
sending again. Ordinary readiness and retirement still check their own evidence.
Attested retirement requires a confirmed result message and refuses a Main
settlement without one. Never clear a receipt or resend an ambiguous result.

Never bind a lane terminal to a Run, even during a scratch proof. Health marks
known bound slot terminals `owner_delivery_broken` and preserves unknown binding
as unknown. Launch bypasses bound/unknown ready shells for a fresh terminal in
the same slot and records the selection reason; live/unconfirmed sessions still
block. Scratch proofs use separate owned terminals, private config/state and a
scratch coordinator identity, then close only those terminals. Do not borrow the
live coordinator sender or inject relay probes into the live Run.

### Before a coordinator Run handoff

Before transferring a Run in legacy mode, have affected builders pause new
decision requests (including typed reports) and confirm their in-flight sends
have finished. Drain pending decisions with the old coordinator: wait for
builders to confirm the replies are recorded on Pad before transferring.
An empty pending list alone does not prove a send has finished. Legacy reply
matching uses the current coordinator configuration; changing it before the
drain can strand the old coordinator's reply.

#### Log-mode decision drain before rebind

1. Pause launches and lane changes. Reconcile the live builder roster against the
   configured slots, current launch receipts and Orca inventory. Use the same
   live state location the builders use, not a backup or drill copy. Keep old
   Main's Run binding and config in place. Have each current builder confirm
   they paused new `thread question` and `thread report` calls and any in-flight
   call has returned. Keep builder waits running.
2. For each launch, get the builder's confirmation that it has no unresolved
   decision, or the exact pending question and subthread. If old Main already
   replied, do not reply again. Otherwise answer the original question as old
   Main. Have the builder finish `thread wait` and confirm the exact reply ID
   and ruling on Pad. If the Pad write failed, retry the wait, not the send.
   Reconcile ambiguous sends without resending; do not treat them as clear.
3. Match these confirmations to every live attempt on the roster. A missing
   builder confirmation, unknown lane, or missing Pad record for a drained
   decision blocks the transfer. Empty native inboxes are not drain evidence.
   Keep the pause until the same Run is bound to the new Main and the configured
   terminal is updated.

This is a planned handoff procedure, not unplanned-loss recovery. If old Main
is lost before the drain, hold affected work and escalate the original
question and any known reply IDs to new Main for reconciliation. Do not send
a replacement question or ruling as a workaround: a wait may replay an
earlier cached reply.

### Pending legacy decisions across a Fleet upgrade

Before upgrading Fleet, drain pending legacy decisions and confirm the replies
are recorded on Pad. Legacy compaction keeps at most one cached reply per
question. A cached status, competing reply, or stale coordinator config can
leave the actual reply unrecoverable after Orca history expires. Upgrading
does not recover discarded reply bodies.

After upgrading, re-ask for any decision still pending from before the upgrade.
Use the original subthread to ask the configured coordinator for a fresh native
reply to the original question ID. Note the fresh reply ID, then run
`thread wait REF`. A Pad retry can record an older cached reply even after the
fresh one arrives. Before acting or settling, confirm that Pad records the
fresh reply ID and ruling. If it records a different reply, or if the original
question or fresh reply is unavailable, reconcile with Main. Do not start a
second Fleet question to bypass the pending decision.

### Typed builder action requests

```sh
fleet --config CONFIG thread report TASK-N --kind release_ready --pr N --head FULL_SHA "Please release this head"
fleet --config CONFIG thread wait TASK-N --timeout 600
```

Kinds: `release_ready`, `review_request`, `ci_failed`, `result`. Use typed
reports for Main actions, not ordinary FYI status. Before sending `release_ready`,
`review_request`, or `result`, Fleet looks once at the task slot and refuses when
tracked files are uncommitted, naming them; untracked files are only noted.
This catches a forgotten commit. It is not a publication gate: later edits, and
files hidden from git status, are not seen. `ci_failed` does not inspect status
and remains allowed during a fix. Each sends one native question
with `payload.fleet_report` containing `ref`, `kind`, `pr`, `head`; the head is
a full commit SHA. Summary rows append kind/PR/head. They share question
ownership, pending/ambiguous-send guards, unique native subthreads and durable
Pad reply recording. Do not duplicate with a direct question. Typed `result`
asks do not settle the task; `thread result` remains final settlement.

For a PR hosted outside the launch repository, add `--repo OWNER/REPO`
to `thread report` in log mode. Instead of the lane HEAD, Fleet verifies the
exact GitHub PR number and head, with the verified repository ID on both
base and source and a source branch starting with the lowercase primary Pad
ref plus `-`. It uses the [same read policy as external `watch-pr`](github-watch.md#watch-a-pr-in-another-repository).
The payload and summary include the external `repo`; Main still checks the
live head and publication gates before approving any action.

### Carry a prerequisite

TASK-41 permits an explicit Main-approved prerequisite within a live session,
not arbitrary task switching or authority inferred from Pad ancestry. Record
approval on the carried Pad item, then from Main's configured terminal:

```sh
fleet --config ~/.config/fleet/fleet.yml carry --slot /path/to/lane --launch EXACT_ID --ref TASK-N --evidence 'Main approval and prerequisite reason'
```

The exact current launch must be live with matching terminal/incarnation and an
unsettled primary thread. Unknown/settled launch, primary ref, competing ownership,
non-Main caller or empty evidence refuse. The builder opens the carried ref as a
separate thread on the same attempt; questions and result are ref-local.
Previously approved carried threads remain independent after primary settlement:
the builder may still open, ask on and settle them on that same launch. New carry
approvals still require an unsettled primary. Claims block ordinary next/launch
until resolution; restart exempts only the exact launch being retired, including
its carried NEXT claim. Competing launches still block. Restart retires the primary
ref, never the carried ref. Replacement sessions require new approval.
