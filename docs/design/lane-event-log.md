# Lane event log (TASK-256)

Fleet will use one log per configured slot. Piece 1 adds the format, reducer and
writer; it does not change any running command, install, or existing state file.

## Authority and invariants

- **L1:** On cutover, the log alone determines durable lane ownership and capacity.
  Orca inventory/screens, OMP process and journal evidence are observations. They
  can prevent a command from acting, but can change the fold only through an event.
- **L2:** A writer takes the existing exact-slot lease, reads and folds the log,
  validates the next event against the current sequence and attempt, and appends it
  before releasing the lease. Independent slots do not share a publication lock.
- **L3:** Record intent before dispatch or exit input and the outcome afterward.
  After an interrupted operation, the fold identifies the exact pending step. An
  unresolved intent is not permission to resend, even at an apparently ready shell.
- **L4:** Each configured slot not `FREE` charges one unit of capacity. Do not
  join or deduplicate launch IDs or inventory rows. If a slot cannot be classified,
  admission withholds. Keep project-wide admission serialized through reservation
  so concurrent reservations in different slots cannot both take the last place.
- **L5:** The fold is necessary, not sufficient, for a native action. Validate the
  exact attempt and required live proof under slot authority. For example, a reused
  handle/incarnation does not make an old builder eligible for delivery.
- **L6: Observations are ordered after the event they justify.** A state-changing
  observation carries the committed sequence against which it was obtained.
  That sequence must match the fold at append and replay. A stale observation
  cannot be restamped after reading a newer fold.

The dispatcher holds the slot lease from intent through native input and its
outcome. This excludes reconcile while the command owns the lease; acquiring it
after a crash does not prove that a subprocess or an enqueued native request
cannot still take effect. Do not hold a project admission or shared ledger lock
over native I/O. Readers take the same slot lease for a consistent prefix. A busy read is
unavailable, not `FREE`. If spanning several observations to make an actionable
claim, revalidate the relevant sequence and attempt before acting. Reconciliation
must acquire the lease, establish exact evidence, and append the resolution; it
must not infer a result from absence, timeout, or handle identity alone.

## Format and recovery

The file is `slot-<sha256(os.fsencode(slot))>.jsonl` in the private project state
directory, next to the corresponding `.lock`. Each record is one UTF-8 JSON object
with `slot` (the hashed lock-file stem), `seq` (integer, starts at 1, contiguous),
`timestamp` (UTC ISO 8601), `type` (event name below) and `payload` (object).
The slot key must be constant, and a locked read checks it against the lease
using that file. Sequence, not wall time, orders events. The writer emits ASCII
JSON escapes, preserving legacy filenames represented by surrogate escapes.
The line feed commits the record. An unterminated final line is ignored, even if its
JSON is complete. A subsequent valid append under the lease truncates only that
uncommitted suffix before appending. A malformed complete record, unknown event,
sequence gap or illegal transition fails closed; none is silently skipped.

`fold` consumes a binary file or iterable framed strictly on LF and returns a
snapshot. An unterminated item before the end or an item containing multiple
records is an error. `locked` scopes the reader/writer to the process and thread
that acquired the slot lease; a forked child cannot use the inherited writer.
Callers must not fork without exec while a slot lease is held. A non-exec child
can inherit the existing `flock` and delay recovery after the owner dies; a busy
lease withholds action until it is released.
Duplicate JSON object members are rejected, including in payloads. Append
requires the sequence the caller observed. A stale sequence or wrong `launch_id` cannot
change the log. A missing or empty log folds
to `FREE` at sequence zero: before cutover that is **not** evidence of successful
import. Import explicitly marks every configured slot, including known-free slots.

A process crash before the complete intent line authorizes no input. A complete
intent without a complete outcome is unresolved, including a crash before native
input, after input with a lost reply, or during outcome append. A complete outcome
is authoritative even if the caller died before returning it. For example, an
accepted dispatch with no startup verdict folds to `DISPATCHED`, not ready or free.
No authoritative transition depends on a convenience pointer, card update,
shared publication lock or holder sidecar creation/cleanup. I/O failure writing the
log itself is not advisory. If an append fails, re-read before taking any action;
report the primary native error and keep other errors distinct. Hooks that require
startup success must not run before `started` is durable. Card repair is separate
from lifecycle state. Durability covers honest single-host **process** crashes only;
no fsync, power-loss guarantee, hostile writers, or distributed leases.

## Transition table

Only the transitions below are allowed. Except for import and legacy resolution,
all payloads include `launch_id`, matching the current attempt except on `reserve`.
`ref`, `session_id`, `terminal`, `incarnation`, `reason`, and `resume_note` are
non-empty strings. `request`, `intent`, `proof`, and `evidence` are non-empty JSON
objects; the caller owns the semantic proof (e.g. exact UUID and foreground for
startup). `request` must include non-empty `argv` (array of strings), `journal_dir`
(string) and `authority` (object identifying the approved executable). The exact
invocation includes one `--session-id SESSION` option after the executable and
before any `--`, with `SESSION` matching the reserved or adopted `session_id`.
Live callers validate
the executable and proof. Dispatch `intent.mode` is `create` or `reuse`.
Both dispatch and retirement intents carry the exact `slot` key and `session_id`.
`reuse` requires exact `terminal` and `incarnation` in both intent and acceptance.
Retirement `intent.mode` is `exit` and includes the folded `terminal` and
`incarnation`. Use sanitized receipts; never store prompts, secrets, or raw
environments.

| From | Event | To | Additional payload / precondition |
|---|---|---|---|
| `FREE` at seq 0 | `import_free` | `FREE` | `evidence`: `NO-LEGACY-OCCUPANCY` or `LEGACY-RELEASED` and non-empty `proof`; optional `park` |
| `FREE` at seq 0 | `import_unresolved` | `LEGACY_UNRESOLVED` | `evidence`: conflicting or incomplete legacy claims with no potentially pending input |
| `FREE` at seq 0 | `import_pending_input` | `LEGACY_INPUT_PENDING` | `evidence`: legacy claims including any pending or unclassified native input, with original identities |
| `LEGACY_INPUT_PENDING` | `resolve_legacy_input` | `LEGACY_UNRESOLVED` | `evidence`: disposition and proof that all imported pending input is settled |
| `FREE` | `reserve` | `RESERVED` | new `launch_id`, `ref`, `session_id`, `request` (exact argv, journal location and approved launch authority) |
| `RESERVED` | `cancel_reservation` | `FREE` | `reason`; no input intent yet |
| `RESERVED` | `dispatch_intent` | `DISPATCHING` | `intent`: create vs. reuse, exact target identity if known |
| `DISPATCHING` | `dispatch_accepted` | `DISPATCHED` | `terminal`, `incarnation`, `evidence` from native acceptance |
| `DISPATCHING` | `reconcile_dispatch_accepted` | `DISPATCHED` | `terminal`, `incarnation`, `evidence` from independently reconciled acceptance |
| `DISPATCHING` | `reconcile_no_dispatch` | `FREE` | `evidence`: `DISPATCH-NOT-APPLIED` and non-empty `proof` that input did not take effect and cannot still occur |
| `DISPATCHED` | `started` | `STARTED` | `proof` of exact startup, not continuing liveness |
| `DISPATCHED` | `startup_unconfirmed` | `UNCONFIRMED` | `reason`; retains accepted identity |
| `DISPATCHED`, `UNCONFIRMED` | `reconcile_started` | `STARTED` | `proof` established by reconciliation |
| `STARTED` | `parked` | `PARKED` | `resume_note` confirmed durable, with pushed WIP |
| `STARTED`, `PARKED` | `retire_intent` | `RETIRING` | `intent`: guarded exit on the exact active attempt |
| `DISPATCHED`, `UNCONFIRMED`, `STARTED`, `PARKED`, `RETIRING` | `settled_outcome` | `SETTLED` | `evidence`: `EXITED`; `NEVER-STARTED` only from `DISPATCHED` or `UNCONFIRMED` |
| `RETIRING` | `reconcile_retirement_aborted` | previous `STARTED` or `PARKED` | `evidence`: `EXIT-NOT-APPLIED` |
| `SETTLED` | `record_residue` | `RESIDUE` | `shell`: `RESIDUE`, observed after `SETTLED` |
| `SETTLED`, `RESIDUE` | `release` | `FREE` | `shell`: `CLEAN` or `WITNESSED-CLOSED`, observed after the current event; no native input |
| `LEGACY_UNRESOLVED` | `reconcile_legacy_accepted` | `DISPATCHED` | `launch_id`, `ref`, `session_id`, `request`, `terminal`, `incarnation`, `evidence`: exact verified ownership, no competing claim |
| `LEGACY_UNRESOLVED` | `reconcile_legacy_parked` | `PARKED` | accepted fields as above, plus exact startup `proof` and `resume_note` |
| `LEGACY_UNRESOLVED` | `reconcile_legacy_free` | `FREE` | `evidence`: `NO-LEGACY-OCCUPANCY` and non-empty `proof` that the imported claims were not an occupied attempt |

**Observation ordering:** Import, acceptance, startup (including unconfirmed),
PARK, settled outcome, abort and reconciliation observations require `observed_slot`
(the hashed slot key) and integer `observed_seq` in the payload. An observation
of a reserved or accepted session also requires `observed_session_id`. Shell
observations carry the slot and sequence inside `shell` with their `session_id`.
Record this scope when obtaining proof, not when submitting it to the writer.
Zero means observing an empty log. Equal sequences across different slots are
not interchangeable; `expected_seq` only fences a write. Neither tail bytes
nor wall-clock timestamps qualify as observation boundaries.

Positive and negative dispatch evidence independently name the pending intent
with `slot`, `launch_id`, `session_id`, `intent_seq`, and non-empty `proof`.
Acceptance requires `DISPATCH-ACCEPTED` and names the accepted `terminal` and
`incarnation`; refusal requires `DISPATCH-NOT-APPLIED`. The receipt's identity
is distinct from the lookup scope.

**Exact evidence contract:** `settled_outcome` and `reconcile_retirement_aborted`
require `evidence` with the folded `session_id`, `terminal` and `incarnation`,
a non-empty `proof` object, and the specified `disposition`:

| Disposition | Positive proof required |
|---|---|
| `EXITED` | The exact session exited; no exit input remains pending |
| `EXIT-NOT-APPLIED` | The exact exit action did not apply and cannot still apply; `evidence.intent_seq` names its `retire_intent` event |
| `NEVER-STARTED` | The exact accepted invocation did not execute OMP and no dispatch input remains pending |

Shell events carry a **separate** `shell` receipt with the folded `session_id`,
`terminal` and `incarnation`, a non-empty `proof` object, the observation scope, and
one of these `state` values:
- `RESIDUE`: the exact shell has input or reply residue; do not record raw lines.
- `CLEAN`: the exact shell is positively clean.
- `WITNESSED-CLOSED`: positive proof that the exact terminal closed, not merely
  absent from inventory.

`SETTLED` remains occupied whether the invocation exited or never started.
Commit it before obtaining shell proof, even if a recent shell observation
exists. After a later `RESIDUE`, a release requires another observation. The
reducer checks shape, identity and ordering; callers validate the native proof.

Legacy input resolution requires `evidence.disposition` of `not_applied` or
`applied_and_settled`, plus a non-empty `proof` object covering all pending input.
Legacy input resolution, adoption and no-occupancy reconciliation receipts
independently carry the exact `slot`, `import_seq`, and complete `claims` (the
original import's evidence object). Proof for a subset cannot resolve the hold,
even when those claims share a slot and sequence.
It keeps the imported claims in the fold for subsequent classification. Live
ownership or a visible shell alone is not proof: queued input can still arrive.
No adoption or release is allowed before this separate event.

Legacy adoption evidence must independently name the proposed `launch_id`,
`ref`, `session_id`, `terminal` and `incarnation`, with non-empty ownership
`proof`. Parked adoption also requires the same identities in its startup
`proof` and the matching `resume_note` in its ownership evidence. Proof for
one legacy claim cannot settle another claim on the same slot and sequence.
`NO-LEGACY-OCCUPANCY` only resolves an imported claim that did not represent an
occupied attempt (for example, a stale alias). For an occupied or exited
attempt, adopt the exact identity, commit `settled_outcome`, then obtain a
fresh shell observation for `release`. Without positive proof either way, the
slot stays occupied.
`LEGACY-RELEASED` applies only at import and requires an already completed
legacy release, not just legacy exit proof plus a current clean shell.

Every import event accepts an optional verified, still-outstanding historical
`park` receipt with `launch_id` and `resume_note`. Pending-input resolution and
ordinary legacy adoption preserve it: adoption is not a new successor dispatch.
The reservation caller mints a fresh launch ID; the state machine checks
identity on continuation, not historical ID uniqueness.

`DISPATCHING` retains the reservation and dispatch intent. `DISPATCHED` names the
accepted attempt awaiting startup proof; `UNCONFIRMED` names one with a failed
startup check. Neither is permission to target a builder or send a guarded exit.
`RETIRING` keeps the exit intent and the prior phase for an exact abort. A new
exit intent drops prior outcome evidence from the snapshot; the log retains it.
An abort receipt must name the pending intent's sequence, not merely the same
builder or the sequence of the caller's latest read.
`RESIDUE` records a proved exit with an occupied pane. Main ruling
`msg_10131e4e9c16` intentionally removes automatic post-exit Ctrl-U: no edge
authorizes Fleet to type into the pane after exit. Once migrated, restart and
retire must refuse in `RESIDUE`, telling the operator to clear the pane and run
reconcile. A later positive `CLEAN` or `WITNESSED-CLOSED` observation can complete
retirement by committing `release`.
An exact ready shell can suppress stale notices without releasing capacity.
A successor reservation starts a fresh attempt projection: preceding outcome
and shell receipts stay in the log, not in the successor snapshot. An outstanding
PARK receipt remains in the fold until a later launch is durably accepted, even
if its startup or hook fails. The supervisor need not see that successor first.

## Legacy import and cutover

Under the existing authority, collect each configured slot's records together;
do not promote rows one by one in timestamp order. Persist one `import_free` for
a proven free slot, `import_pending_input` if native input is unsettled or its
disposition is unknown, or `import_unresolved` for other unresolved claims. Exact accepted
ownership can then be recorded with `reconcile_legacy_accepted`, and exact startup
as a separate event; an interruption between them stays conservative. Never mint
missing launch IDs or UUIDs, invent successful startup, or pick one conflicting
record because current inventory carries its handle. If exact evidence cannot be
established, leave the claim unresolved for Main. Existing builders with no exact
identity should reach a known release boundary before cutover.

| Legacy source | Import / replacement |
|---|---|
| `launches.json` | Evidence of canonical acceptance; validate exact attempt before recording `reconcile_legacy_accepted`. Keep startup proof separate. |
| `last-launch.json` | Alias only when it is demonstrably the same or a released/superseded claim. A conflicting or unclassifiable pointer goes into `import_unresolved`; no pointer in the new design. |
| `launch-preparations.json` and pre-send reservation records (including unmerged #81 receipts) | No-input preparations are not accepted launches. Pending input intent, including legacy `launch-attempted` with UUID but no launch ID, goes into `import_pending_input`. New writers use `reserve` and `dispatch_intent`; incomplete identity is not retry permission. |
| `retirements.json`, `reconciliations.json` | Carry exact intent/exit/release evidence into import. A pending exit or Ctrl-U goes into `import_pending_input`; an uncorrelated retirement remains unresolved. New events distinguish each input and outcome; successor IDs are not release evidence. |
| `parks.json`, `park-reconciliations.json` | Import a verified PARK only with its original matching thread settlement. If the settlement is missing or overwritten, retain the receipt and resume note as an unresolved claim that occupies the slot unless an exact later accepted successor clears it. Reconcile unresolved PARK claims at cutover. |
| `ready-*.json`, `needs-next.json`, task-thread and carry ledgers | Keep delivery/approval receipts keyed to the exact attempt. They do not free capacity or grant lane ownership. Revalidate terminal delivery against the fold; defer an individual lane's I/O failure without dropping unrelated notices. |
| `*-holder.json` | Diagnostics only. The lock file still coordinates writers; a sidecar does not authorize or block a durable transition. |
| Orca inventory, PTY, process, OMP journal | Live observations for reconcile and command guards; not imported as a second state store. |

Piece 2 imports only an isolated copy of quiesced legacy state via the internal
`fleet.lane_import.import_legacy` API. It classifies each slot under its existing
lease, records sanitized claim identities and digests, and collects a new
observation after the import before adopting an exact canonical acceptance.
An imported acceptance does not assert startup. A clean shell is not release
evidence for an existing claim. A completed restart is historical, not release
proof for its successor. Without a newer canonical launch, its successor claim
remains occupied and unresolved. A legacy replacement intent without its own
recorded outcome stays pending for reconcile; later acceptance at the same slot
and ref is not proof.
Pending claims retain original worktree and session identities and the recorded
cleanup stage.
`fleet status --lane-log` and `fleet may-start --lane-log` read only the folds:
per-slot phase, last committed event and sequence, and the known non-free count
(add `--json` for structured output). An unresolved, busy, missing or corrupt
log withholds the partial capacity result. The preview does not contact Orca,
check quota or protection, update caches, or repair logs. Live comparison belongs
to reconcile. Default status/admission and all lifecycle writers use legacy state.

The rollout must not run old writers alongside log-authoritative readers. Verify
read-only import/status/admission in a scratch consumer first, then migrate launch,
retirement/PARK/ready and supervisor, then reconcile and remove legacy lifecycle
records. Cut over with writers quiesced and the import verified; do not deploy an
intermediate build as the authority for a live project. Task-thread and delivery
receipts may remain as separate protocols, not as sources of lane state. No GitHub,
Pad, review bot, CLI surface, stock executable binding, or prompt submission changes
in piece 1.

## Regression acceptance by piece

- **Core (this piece):** exercise every table edge and refusal, exact identity and
  stale-sequence checks, per-slot contention, malformed complete UTF-8 records and
  every byte cut in each record of a lifecycle. Include lost dispatch reply with
  neither an outcome nor a new identity, verified exit without release, and PARK
  crossing reconciled failed and accepted successors (TASK-250 r1–r2, r5, r18, r20).
- **Import / status / admission:** preserve absent legacy canonical, ambiguous
  Ctrl-U even at an exact ready shell, unknown UUID-only receipt, conflicting
  pointers, failed/malformed pointer reads, and hold continuously across reservation
  promotion. Verify both JSON and text, including incomplete inventory and ambiguity
  diagnostics (#79, r2–r4, r9–r10, r13–r16, r19, TASK-253).
- **Launch / restart:** pin substituted same-version executable and concurrent
  updater readers, lost/undecodable replies, journal enumeration/open/UTF-8 failures,
  startup append/card/hook independence, and accepted identity independent of sidecar
  create/unlink or diagnostic re-reads. Verify no native I/O under shared locks and
  no exit before authoritative replacement preconditions (#79, r1–r5, r6–r10,
  r14, r16, r19–r21). The executable and journal checks belong to callers, not the
  reducer.
- **Thread / supervisor / reconcile:** refuse stale send, carry, reopen, thread
  open and wake across reuse. Revalidate lane-free notices, contain per-lane late
  I/O, suppress extinct turn-ceiling targets without freeing capacity, and retain
  exact retirement history across multiple successors without requiring intervening
  supervisor samples (r2–r3, r6, r11–r12, r16–r18, r20–r21, TASK-249/255).
