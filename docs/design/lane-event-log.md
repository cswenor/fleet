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
- **L3:** Record intent before dispatch, exit or pane close and the outcome afterward.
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
over native I/O. Readers take the same slot lease for a consistent prefix except
for steering target discovery, which only reads committed records to find a
candidate. A busy leased read is unavailable, not `FREE`. If spanning several
observations to make an actionable claim, revalidate the relevant sequence and
attempt before acting. Reconciliation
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
| `STARTED` | `parked` | `PARKED` | `resume_note` confirmed durable, with pushed WIP or absent-ref proof at the recorded base |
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

The internal `fleet.lane_import.import_legacy` API takes an isolated copy
of quiesced legacy state. Under the slot lease it appends exactly one import
event: `import_free` for no legacy claims or a matching Main cutover
attestation, `import_pending_input` for recorded pending native input, or
`import_unresolved` for all other claims. Both claim states occupy the slot.
Configured-only import does not consult Orca. For former slots, import
requires matching canonical and copied claims and Main disposition under
the existing supervisor and launcher leases, plus a fresh complete Orca
roster with no matching pane. It never writes canonical state or imports a
former slot as a lane. An ambiguous native input, including a builder PARK
send without a recorded message ID, withholds rather than inferring settlement.
Log-mode reconcile cannot resolve legacy claims. Main attests the exact
project, slots and claim digest under legacy authority, after complete native
vacancy checks. A missing, invalid or mismatched attestation cannot lift a
hold. The fold records the matching digest and workspace-qualified Pad task without
copying operator prose.
See the [Main-only cutover runbook](../main/lane-cutover.md).

| Legacy source | Import / replacement |
|---|---|
| `launches.json`, `last-launch.json` | Preserve both claims independently, even if they agree. Neither establishes current ownership. |
| `launch-preparations.json` | Preserve original worktree and session identities. `launch-attempted` gets a pending-input label, not a launch ID or retry permission. |
| `retirements.json`, `reconciliations.json` | Preserve recorded identities and stage. Pending exit, replacement, or Ctrl-U gets a pending-input label; a claimed release stays occupied until reconcile. |
| `parks.json`, `park-reconciliations.json` | Preserve claims and resume notes without verifying settlement. A receipt with no slot stays a claim on all slots it cannot be excluded from. |
| `stops.json` | Preserve each non-empty launch-wide guard as unclassified input for every slot. No slot attribution or settlement is inferred from task journals or other files. |
| `ready-*.json`, `needs-next.json`, task-thread and carry ledgers | Keep delivery/approval receipts keyed to the exact attempt. They do not free capacity or grant lane ownership. Revalidate terminal delivery against the fold; defer an individual lane's I/O failure without dropping unrelated notices. |
| `*-holder.json` | Diagnostics only. The lock file still coordinates writers; a sidecar does not authorize or block a durable transition. |
| `supervisor.json` governor `active` | Retain a durable PARK request for its exact slot as unresolved. Cached inventory is not imported. |
| Orca inventory, PTY, process, OMP journal | Live observations for reconcile and command guards; not imported as a second state store. |

The scratch importer requires an explicit absolute path to an existing copy,
outside both configured and default live state trees and not an alias of either root.
Use a fixed, quiescent copy: fresh scratch per input, no concurrent writers
during import or preview, and no mount aliases.
Input precondition: the scratch dir is a COMPLETE copy of the named legacy receipt files. FREE describes the supplied files only, never the live source; the preview never authorizes a launch.
The import is one-shot: if a lane log exists, use a fresh scratch copy, even
after a partial failure. Linked scratch output locks or logs are out of scope.
The importer rejects receipt symlinks, nonregular entries, ambiguous JSON,
noncanonical slot paths, conflicting assignments, and unconfigured slots
without a matching former-slot disposition.
It writes sanitized identities and digests, not commands or screen contents.
Only a fold with an import as its first event counts as a completed import.
The previews do not require Orca installed or accept nonregular lock or log files.
A missing, busy, malformed or unreadable import is unavailable, not proof of capacity.
`fleet status --lane-log` and `fleet may-start --lane-log` read only the folds:
per-slot phase, last committed event and sequence, and the known non-free count
(add `--json` for structured output). Unresolved imports, pending native intents
(`DISPATCHING`, `RETIRING`), and busy, missing or corrupt logs withhold the
partial capacity result. The preview does not contact Orca,
check quota or protection, update caches, or repair logs. Plain status uses
legacy state in legacy mode and the [inventory-checked
projection](#disposable-supervisor-projection) in disposable log mode.

### Launch journal evidence

Piece 3 exercises the existing lease-held log using synthetic replies. It adds
pure evidence classification, not a launch command, opt-in, or native writer.
The default launcher, restart and supervised dispatch are unchanged. The live
cutover must bind journal and native worktree to the identical slot lease.

| Boundary | Event | Fold before the event commits |
|---|---|---|
| Prepare exact launch, session and argv | `reserve` | `FREE` |
| Record the intended target before input | `dispatch_intent` | `RESERVED` |
| Correlate a native acknowledgement to that intent | `dispatch_accepted` | `DISPATCHING` |
| Verify the OMP journal | `started` or `startup_unconfirmed` | `DISPATCHED` |

A lost, malformed or mismatched reply leaves `DISPATCHING`; it is not refusal
and does not permit a second reservation. The journal sample must have the
expected UUID in its filename and a complete UTF-8 session header containing
that UUID and cwd. OMP title metadata may precede the header. Missing,
incomplete or mismatched samples yield `UNCONFIRMED`. This is not a claim of
process custody, prompt consumption or continuing liveness. Journal discovery,
executable checks, and native dispatch are cutover responsibilities.

**Stock Orca receipt probe (1.4.305).** Independent disposable-terminal probes
observed create returning `result.terminal.{handle,incarnationId,worktreeId}`;
`worktreeId` matched the selected worktree. A shell send of `:` returned
`result.send.{accepted,handle,prompt.processIncarnation}`; the handle matched
the target, and `processIncarnation` matched `terminal show`'s `incarnationId`.
The shell receipt had no top-level `send.incarnationId`. The tests retain only
the consumed fields with synthetic identities. Read-only `terminal create
--help` and `terminal send --help` identify the stock operations; neither
command is invoked by the journal tests. The probes did not test incarnation
replacement during send.

### Cutover switch

`lane_log: legacy` is the default and leaves existing behavior unchanged.
`lane_log: log` selects the journal as the only lane authority, with no writes to
legacy lifecycle files. Use `log` **only** on a disposable project with a verified
import and registered Orca worktrees at the configured, canonical slot paths.
Launch requires Linux descriptor-based execution and the configured Main
terminal, even for an initially free slot. With `publication.mode: auto_merge`,
it requires the same verified live protection and uses the same builder
release and arming policy as legacy mode. Fleet checks
`ORCA_TERMINAL_HANDLE` before branch preparation or dispatch. Run log-mode
launch scripts from that terminal; detached scripts without its identity are
refused. Legacy launch is unchanged.
It assigns the actual Pad task using the shared builder prompt with log-mode
instructions for waits, handoff and PARK. `retire` checks real-task completion
in disposable lanes only. The disposable
[task-thread commands](#task-thread-delivery) do not fall back to legacy.
Explicit `status --lane-log` and
`may-start --lane-log` remain read-only previews.
An absent, unimported, linked or malformed lane log cannot admit a launch.
If a lease is busy (for example, the previous builder is opening its task
thread), `launch` retries the initial fold for up to 15 seconds before taking
native inventory. Contention during final reservation still withholds immediately;
it does not wait with an older inventory sample. Slot-busy errors report recorded
holder details when available; those details are advisory, not proof of ownership.

Admission counts non-free folds and refuses a competing ref or unresolved native
input. A `FREE` slot must have no Orca panes, even ready shells. In a non-free
slot, each observed pane must match the journaled terminal and incarnation.
Fleet uses native membership, not screens, branch or title. In the disposable
project, keep Main outside the configured builder slots.
Fleet checks membership after taking the slot lease, before preparing the
checkout or running hooks, and rechecks before reservation. Incomplete native
inventory, including omitted hosts or inconsistent pane worktree ID and path,
withholds admission.
A launch holds a per-ref lock from before admission through startup. An
overlapping launch of that ref exits 4 before hooks or checkout, even in a
different slot. Different refs do not share this lock; normal admission still
applies. The project admission lock ends at reservation. Under the same exact
slot lease, Fleet commits a create intent and creates a new pane.
Log-mode launch never sends input to existing panes. Reuse requires a native
conditional-delivery primitive that verifies the recipient at delivery.
Quiescent operator precondition: during lease-held log-mode lifecycle commands,
do not manually mutate the configured Orca slots or their panes, or replace,
relocate or relink slot directories. No editor or Git activity in the lane
worktree during a ready command. Keep both the Pad server and the Fleet host
NTP-synchronized throughout the attempt; relative skew must stay well below
the fixed 60-second margin. On the Fleet host,
`timedatectl show -p NTPSynchronized --value` must report `yes` before launch;
the completion selector also checks it. The Pad server and endpoint
configuration (`.pad.toml`, CLI server binding) for a
project does not change between a lane's launch and its completion; cloned Pad
instances preserving IDs are a non-goal. Violations of this contract are
FOLLOW-UP. Log-mode launch requires stock OMP updated by atomic
replacement only (the updater renames a new file into place), never in-place
writes. The bootstrap reopens the same approved inode; it does not share the
launcher's descriptor. Each process pins its own descriptor for its probes or
exec. No copying of OMP or updater changes.
Only a reply tied to the create intent permits `dispatch_accepted`. The matching
OMP journal must establish startup before updating the card or invoking `after_launch`.
Stock Orca submits the create command to the initial shell; log-mode launch
uses `exec` without a subshell, replacing that shell with the pinned bootstrap
and then OMP. The launch request records this process model. Retirement also
verifies via Linux `/proc` that OMP leads the foreground controlling PTY
session, not a foreground job under a returning shell.

### Disposable builder with a cut-off session log

When omp refuses offline lease re-enrollment, `/exit` can refuse to close the
session even after the builder finishes. If the final assistant stop is missing,
ordinary `retire` can instead close the exact pane once. It requires the
foreground process's matching persistence error, an unchanged session log at
or before that first error, and a later recorded PARK or canonical settlement
with a verified merge or no-PR completion. The idle, lease and publication
checks still apply. The retire intent records the error time, last event time
and log digest. Normal final stops still use `/exit`.

If the close outcome is uncertain, use `reconcile` at the recorded sequence.
It requires the recorded process to be gone and the pane absent from a complete
local roster. It never repeats the close; do not close the pane by hand.

### Disposable log-mode retire and launch

Run from the configured Main terminal after the builder settles and stops:

```sh
fleet --config CONFIG retire --slot SLOT --launch ID --pr N
fleet --config CONFIG launch NEXT --slot SLOT
```

With `--pr`, the known merge must be attributable to this launch and its task
thread must be settled without a `No-PR:` marker. Omit completion flags for a
[recorded external merge](#external-merge-settlement) or an
investigation with an exact settled `No-PR:` result and matching live Pad item
marked done, a `PARKED` lane with its exact recorded `thread parked` receipt,
or a historical startup probe. Pending PARK does not qualify. An unfinished
builder with a proven terminal error uses [error-ended retirement](../main/retire-builders.md#disposable-builder-stopped-with-an-error)
instead. Under the slot
lease, `retire` reads completion evidence before checking the recorded worktree, pane,
incarnation, final OMP turn, empty idle composer, live session lease and exact
foreground process. No remote completion read intervenes between that proof
and the single `/exit` submission. Keep the pane quiescent during retirement.
Fleet briefly retries an unanswered omp lease, then rechecks the pane and session
before input. If the lease remains unanswered, no `/exit` was sent; rerun `retire`.
Main coordinates with task editors: do not change the Pad status while `retire` runs.
If the launch recorded `auto_merge` or the current config selects it, Fleet also
checks every open PR from the recorded task branch into the recorded repository
before idle proof and intent, regardless of target branch. Switching to manual
does not clear the launch's requirement. Older launch records without the
setting use current config. The same live GitHub observation must show both
native auto-merge and queue membership absent for each PR head. Armed, queued
or unavailable evidence withholds retirement without input on every path.
Disarm/dequeue or restore GitHub visibility before
retrying. Main waits for any in-flight publication action to settle and
serializes retirement with arming or queueing. Concurrent publication mutations
during `retire` are out of contract: the GitHub reads do not lock publication.
The intent carries completion through reconcile, release, and any canceled reservation. It no longer
constrains the slot after an accepted successor dispatch.

#### Abandon an unpublished launch under an owner hold

From the configured Run-bound Main terminal, cite the recorded owner hold:

```sh
fleet --config CONFIG retire --slot SLOT --launch ID --abandon-unpublished \
  --evidence 'Owner hold (approval reference); leave the Pad task open'
```

Fleet checks the exact launch, Pad item and GitHub repository IDs, a clean
tracked checkout on the launch branch, and no matching GitHub branch or PR
(including closed and merged PRs) in the repository. HEAD must match the
recorded launch base. For older receipts with no base, HEAD must be reachable
from live GitHub `main`; fetch `origin main` if the commit is missing locally.
Do not push or change the task branch to satisfy the command. Do not publish
from it or edit the lane while retiring it.

Fleet records Main's evidence on Pad without changing task status. The comment
authorizes abandonment; `ABANDONED-UNPUBLISHED` in the lane log proves exit, and
`FREE` proves release. Exact idle, empty composer, session, process and clean-exit
guards still apply. If the Pad write is unconfirmed, reconcile the journaled
comment before retrying. If exit is unconfirmed, use exact-launch `reconcile`;
never resend `/exit`.

No branch or untracked file is removed. Abandonment is neither PARK nor task
completion. After the hold lifts, Main can use ordinary `launch REF --slot SLOT`
to start the same ref from current `main` on a fresh branch in the released slot,
without resetting the old branch.

#### Attested retirement

For a merged PR from a replacement branch that ordinary `--pr` cannot
attribute, the configured Main terminal must be bound to the configured Run.
Main verifies that the exact settled launch did the work in the specified PR,
records the supporting facts on Pad, and supplies non-secret evidence:

```sh
fleet --config CONFIG retire --slot SLOT --launch ID --attest-pr N --evidence 'Verified exact settled result and replacement PR'
```

Fleet checks the exact canonical settlement and that GitHub reports the PR
merged after launch acceptance with both repository IDs matching the launch.
The command records Main's evidence, terminal, Run and canonical result ID in
the retirement intent before input. It does not infer attribution from the
PR title, branch name or result prose. Idle, exit and vacancy proofs are
unchanged. This option is retirement-only; ready and needs-next still use
ordinary merge attribution.

If the exact primary result already settled without a `No-PR:` marker, the
Run-bound Main can attest a closed-unmerged completion without editing the
result. Verify the disposition and record non-secret evidence:

```sh
fleet --config CONFIG retire --slot SLOT --launch ID --attest-no-pr --evidence 'Verified exact settled result; PR #N closed without merge'
```

Do not combine this option with either PR flag. Fleet requires the live,
launch-bound Pad item to be done and checks all closed PRs from the task
branch into the recorded repository for a merge at or after launch acceptance
minus 60 seconds. The lookback accounts for clock skew and conservatively
refuses recent pre-launch merges.
Before running the command, Main must resolve any outstanding merge GO and
confirm there is no queued or in-flight merge from the branch. Keep publication
quiescent until retirement finishes. Concurrent GitHub-side changes during
Main-run retirement are out of contract; the history read does not lock GitHub.
Missing evidence or a merge prevents retirement. The intent records Main's evidence, terminal,
Run and the canonical result ID before input. This does not change `thread ready`,
`thread needs-next`, or the idle, exit and vacancy proofs.

`launch` is a separate Main decision with full launch admission.
Do not launch until retirement or reconcile reports `FREE`. Ordinary launch
and `next` still require a different eligible task while the released completion
blocks the old ref. For a merged piece, check the project config **before**
`retire --pr N`: if `hooks.before_launch` or `hooks.after_launch` is configured,
choose an eligible different ref or escalate to Fleet Main before retiring.
Fleet refuses `--continue-merged` with either hook; it does not skip hooks.
Otherwise Main takes `N` from the exact launch's recorded same-ref FRESH-READY
and uses ordinary `retire --pr N`, then
`launch REF --slot SLOT --continue-merged` in the same slot. A different PR is refused before
retirement intent or pane input, even if it also qualifies as a launch merge.
Fleet requires the retired launch's recorded same-ref FRESH-READY for that exact
PR and its concrete post-merge Pad handoff. The
action line needs an ASCII letter outside angle fields; `1. <action>` does
not count. Fleet verifies that fetched GitHub `main` contains the PR's merge
commit and pins the base of a separate `task-N-piece-<retired-launch-id>`
branch. The outgoing HEAD must match the retired PR head or be an ancestor
of the pinned base; stale remote-tracking refs do not count. A retry accepts
the prepared branch only at its pinned base. Finish or abort any in-progress
Git operation before launching, even when no checkout switch is needed.
Investigation, attestation and PARK do not qualify. For a completed PARK,
Main can instead use
`launch REF --slot SLOT --resume-parked` on the exact retired Pad item and slot.
Only acceptance of the same ref consumes that slot's PARK proof. Resume
requires the parked launch to be the newest acceptance of the ref across
all retained journals, including removed lanes. A current assignment or an
unreadable journal blocks resume. Fleet refuses configured launch hooks and
in-progress Git operations. It also refuses a nested Git repository in the
lane when switching. It can switch to the existing local branch at
the recorded PARK head if tracked files are clean, the branch is not checked
out elsewhere and Fleet's Git operations would not overwrite ignored or
untracked paths. The project's Git `post-checkout` hook runs as on other
Fleet checkouts; the project owns its effects. Fleet rechecks tracked
cleanliness and the exact head before dispatch. Fleet never resets a branch.
Without a recorded head (older or cross-repo PARK), the branch must already
be checked out and no successor may have been accepted in that slot.
If launch refuses
before input, correct the refusal and use `launch` again; after a dispatch
intent use reconcile, not replay. No `restart` wrapper or live flip.
A refusal after preparation can still leave the checkout changed. If the lane
is `FREE`, inspect the checkout before reuse; `fleet reconcile` applies only
to a recorded attempt.

| Boundary | Committed state | After interruption |
|---|---|---|
| Completion evidence refused or unavailable | Unchanged; no retirement intent or input | Fix the evidence before trying again |
| Before one `/exit` | `RETIRING` with exact exit intent | Do not resend; reconcile must settle it |
| `/exit`: correlated input receipt, clean native terminal exit and exact OMP gone | `SETTLED` | No repeat input; closure observation still required |
| `/exit`: same pane witnessed disconnected and worktree empty | `FREE` | Main may separately invoke ordinary create-only `launch`; no automatic launch |
| [Lease-cutoff pane close](#disposable-builder-with-a-cut-off-session-log): exact OMP gone on the same boot and the exact pane absent from a complete local roster with no other pane in the lane | `SETTLED`; `FREE` after a second vacancy check | Reconcile without repeating the close; another shell at settlement keeps the lane `RETIRING` |
| Successor launch admission overlaps a slot sequence change | Current fold, unchanged by the stale launch | Recheck the slot and invoke a new launch only if authorized |

For `/exit`, the stock send reply names the pane handle and process incarnation, not an
OMP PID. If OMP crashes between the idle proof and delivery, the PTY exits
instead of returning to a shell. `retire` requires the send receipt plus a
stock `terminal wait --for exit` witness for the same handle with a normal
zero exit status, and verifies the recorded OMP process no longer exists on
the same boot. A crash, lost receipt, or missing witness cannot settle the
retire. After committing `EXITED`, Fleet verifies the same pane incarnation
is disconnected and confirms the worktree is empty. Absence alone does not
release a lane. The `/exit` path does not close the terminal or send Ctrl-U.
The reducer retains shell residue and release transitions for manual recovery
of legacy-style panes; `retire` does not send input to those panes. For a held
disposable lane, retain the log and use [disposable reconcile](#disposable-reconcile),
not another retire.

#### External merge settlement

In manual log mode, a builder can attribute an external GitHub.com merge to
the current launch. This does not change the lane checkout or any publication
gate. After the merge, pass the exact **source** branch and final PR head,
not the merge commit:

```sh
fleet --config CONFIG thread result TASK-N --body 'Outcome, review and CI receipts' \
  --repo OWNER/REPO --pr N --branch SOURCE_BRANCH --head FULL_SHA
```

The source branch must start with the lowercased primary Pad ref followed by
`-` (for example `task-675-consumer-fix`); it need not match the lane branch.
Fleet checks both PR repository IDs, number, exact branch and head against
GitHub, with a 60-second post-launch margin for the merge and final head
commit. Fork PRs and `No-PR:` results
do not qualify. On a result retry, use the same body and flags. The result
records the external URL, repository ID, branch and head on the task thread
and Pad. The GitHub read uses the [explicit watch's auth policy](../main/github-watch.md#watch-a-pr-in-another-repository).

Omit `--pr` on the subsequent `thread ready NEXT` or `thread needs-next TASK-N`,
and on Main's `retire --slot SLOT --launch ID`. These commands use the external
merge already verified by that launch's result. A conflicting `--pr` refuses;
a bare PR number without an external result still means the configured repo.
Readiness still needs a concrete Pad handoff written at least 60 seconds after
the merge. For same-ref `--continue-merged`, the new lane branch starts from
the configured repo's verified `main`; the old lane HEAD must already be in
that history. Fleet does not fetch or import the external branch into the lane.

### Disposable reconcile

Main can reconcile one event at a time with `fleet reconcile --slot SLOT
--launch ID --seq N`. Use the committed launch ID and sequence; a stale value
refuses before inspecting Orca. Reconcile never sends input or reruns launch
hooks. It uses only imported, create-only exec-OMP launches:

| Fold | Positive evidence and next event |
|---|---|
| `RESERVED` | No committed dispatch intent: cancel. |
| `DISPATCHING` | Sole exact worktree pane, approved foreground OMP and exact session journal: reconcile acceptance. |
| `DISPATCHED`, `UNCONFIRMED` | Same evidence for the recorded pane/incarnation: reconcile startup. |
| `RETIRING` | Exact intent-bound process gone on the same boot. For `/exit`, also require normal-zero exit and the same disconnected pane; for a lease-cutoff close, require the pane absent from the complete local roster. Settle exit, not delivery. |
| `SETTLED` | Recheck worktree vacancy and the mode-specific pane witness before release. [Outside-exit settlements](../main/outside-exit.md#reference-append-sequence) must instead resume through the owner-approved checklist and reference script. |

For lost creates, the exact OMP session header's UTC time must fall between
committed dispatch intent and recovery append. It is the conservative historical
acceptance boundary for PARK and completion; recovery records its own event
time separately. Normal receipt timing and the 60-second margin are unchanged.

A timeout, missing journal, empty inventory or a live screen alone never
proves that native input did not apply. Without the required witnesses the
command appends nothing. There is no operator override. A pending PARK receipt
cannot be bypassed; known native IDs are recovered with
the same `thread parked` invocation, not this command. `PARKED` and legacy
import claims are not resolved here.

### Readiness proof selection

The read-only `fleet.lane_completion.select` API consumes the current accepted
`STARTED` fold and the exact settled investigation receipt. It
does not open a task thread, read or write legacy lifecycle state, or send
messages. The delivery command owns validating the live caller, creating the
settlement receipt and holding the slot lease across proof and submission.

The selector checks host NTP synchronization and requires the current Pad
workspace slug to match the one recorded at reservation before reading evidence.
The live item must match both the Pad workspace ID and item ID recorded then,
and a NEXT comment must carry that workspace ID. A historical startup probe
(recorded without a Run) may still be retired by Main without `--pr` under
the same native guards, but it does not supply task completion proof. The exact settled investigation
receipt must name the folded launch, sequence, slot, session, terminal and
incarnation, contain a standalone `No-PR:` line, and show settlement at least
60 seconds after accepted dispatch. A separate handoff boundary cannot predate
settlement and Pad must report the task done. Unavailable Pad reads cannot
supply proof.

For a known PR number, `fleet.lane_completion.select_merge` reads the PR in the
configured GitHub repository. Its base and source repository IDs must match the
accepted `STARTED` launch's repository ID; the source name and branch must also
match. Repository names are case-insensitive; branch names are not. Older
reservations without the repository ID cannot supply merge proof. The PR must
merge at least 60 seconds after launch acceptance. The committer time from the
GitHub Git commit object for its exact final head must meet the same margin,
except for the exact ordinary PARK head recorded by this `--resume-parked`
launch. The exception does not apply to external merges. The squash/merge
commit and author date are not evidence.
Otherwise an inherited head does not qualify just because it merges during the
launch; a new or rebased head can qualify. This attributes work by time under
the documented honest-clock contract: the committing host must also stay
synchronized, and operators must not override committer timestamps or let
another operator write the task branch during the attempt. The host NTP check
does not verify those prerequisites. Launch takes the repository ID from existing
admission metadata and refuses if it changes during branch preparation. The
PARK exception compares local HEAD with the journaled PARK head without an
extra GitHub request. Use a project hosted
on public GitHub.com for both launch and completion. Both selector reads target
`https://api.github.com` explicitly; GitHub Enterprise Server and restored or
cloned same-name instances are non-goals. The selector does not discover PRs,
select a handoff, or authorize delivery.

With NEXT specified, the selector returns the ID of a Pad comment on NEXT
that begins with the structured prefix, for example
`TASK-123 handoff: Next-Action: verify PARK refuses submodules`. The first
line must pass the [lexical placeholder check](../main/task-threads.md#builder-task-threads),
and the timestamp must be at least 60 seconds after the investigation handoff
boundary. The selector checks the finished item's live `done` status after
observing the qualifying comment. The operator must not edit or delete the
handoff during proof selection. Main still checks the action's scope before
restart. Without NEXT, no handoff is needed.

### Task-thread delivery

`thread open REF [--slot SLOT]` records a canonical Pad thread. `thread result
REF --body TEXT` sends one status and settles after the native ID and Pad
record are durable. Then use `thread ready NEXT [--pr N] [--body TEXT]` or
`thread needs-next REF [--pr N]` to send one shared next-ref question. Supply
`--pr` for merged work; merge proof takes precedence even when the result
mentions `No-PR:`. Only `needs-next` also accepts an explicit PR from the exact
task branch that closed without merging after launch, alongside the exact
settled Pad-done investigation proof. Without `--pr`, that investigation proof
is sufficient. Ready requires a same-workspace NEXT handoff at least 60 seconds
after merge or the investigation handoff boundary. Needs-next needs no handoff.
After capability preflight, refresh any explicit closure evidence, then check
the exact Pad item again before committing new investigation send intent.
GitHub and Pad observations are not a transaction.
These commands prove enqueue, not wake, launch approval or retirement.
`thread question` and typed `thread report` send one native question on a unique
subthread. An unresolved decision blocks `result` and PARK. Before a new
question or report can replace it, one non-consuming history read under the
slot lease must allow the earlier answer to be matched and recorded. If no
answer is available or reading or recording fails, the new question is not
sent. An ambiguous send never enters this recovery path.
Run `thread wait` from the builder terminal. Its timeout budgets native reads,
slot lease acquisition, live checks and Pad recording. It reads native history
without consuming it or holding the lease, then rechecks the exact attempt and
question before recording a matching native Main reply (including the Run
and `Re:` subject of the original question). An in-thread status is not a
decision. An unresolved retry checks Pad for the exact cached decision first.
An existing comment recovers the committed ruling without another write.
If it is absent, the wait prefers the newest authorized reply and uses the
cached reply if native history no longer has it. A failed Pad read leaves the
decision pending. Successful recording fixes the ruling; later replies do not
replace it. Run only one `thread wait` per attempt at a time, including across
upgrades. As a safeguard, the wait checks Pad again under the write lease before
superseding a cached ruling, but overlapping waits are not supported. Pad read
and write are not atomic: a prior write that lands after the absence check is
outside this guarantee. Retrying the same ruling in that window can duplicate
its comment. Native replies may wake the builder, but enqueue does not prove
wake. Keep a bounded asynchronous decision wait armed.
Main can use `thread send` for normal steering even when an unrelated lane holds
its lease. The unique matching launch is rechecked under its own exclusive
lease before proof or delivery. `thread check` lists exact-attempt steering
receipts in send order as JSON lines; acknowledge only after processing.
Neither command types into the pane. `thread reopen`, `stop` and `pending`
remain unavailable. Before planned Main rebinds, use the
[per-builder decision drain](../main/task-threads.md#log-mode-decision-drain-before-rebind).
Legacy does not accept `--pr`.

The exact slot lease spans proof and delivery. A current accepted `STARTED`
launch must identify the caller's unbound pane, incarnation, worktree and live
foreground OMP session. The reservation freezes the destination Run and Pad
workspace. Older probes without that Run cannot open threads. Each launch has
a separate atomic thread receipt with the exact folded sequence and identity.
The thread receipt does not change lane ownership or release capacity.

| Durable delivery state | Retry after interruption |
|---|---|
| No send receipt | Re-prove current completion and handoff. Cold capability/preflight failure writes no send receipt. |
| `SENDING` | Never resend an ambiguous send. Only a proven local process-creation refusal removes this exact receipt; a crash before removal, post-start error, missing reply or timeout leaves it fenced. |
| Cut-off `result` fenced at `SENDING` | Run-bound Main may [settle the saved result without resending](../main/task-threads.md#reconcile-a-cut-off-result), even without a confirmed native message ID. Attested retirement still requires a confirmed ID. |
| `SENT` with native ID | Record the same ID on Pad if needed, never resend or re-prove the historical send. A Pad write with a lost reply may leave a duplicate copy of the same ID. |
| Pad recorded | Return the existing receipt. For result, finish durable settlement before sampling the separate investigation handoff boundary. |

### Disposable PARK

`thread parked REF --resume-note COMMENT_ID` uses the canonical opened attempt
and the same native status receipt. The exact Pad workspace and item IDs must
match the launch. The comment's first line must declare
`REF resume: Next-Action: <concrete next step>`, at least 60 seconds after dispatch
acceptance under the same clock contract. Do not edit or delete the note during
proof. The builder is the only branch writer through PARK and keeps the checkout
quiescent. After Pad lookup, one GitHub.com GraphQL query reads the configured
repository's stable ID and exact task branch head, without following renames.
The ID must match the launch. The returned head must match local HEAD, or GitHub
must explicitly report the ref absent and local HEAD must equal the recorded
launch base. A missing or failed lookup is not absence. The ordinary task
thread receipt records the absent ref, repository ID and matching base.
PARK resume preserves the prior verified base rather than treating previously
pushed WIP as a new base. Ordinary PARK never consults local Git remotes. It
then verifies the local branch, head, index and tracked status. Git inspection
diagnostics on stderr withhold PARK even when Git exits successfully.
Sparse checkouts and gitlinks are refused without entering any submodule.
So are assume-unchanged or skip-worktree entries and
Git environment overrides that can redirect the checkout or index. Fleet also
compares tracked files with HEAD using a private fresh index, so cached file
metadata cannot hide content changes. Both checks compare executable bits and
symlink types even if the checkout opts out. This proof assumes a POSIX
filesystem and Git's normal content semantics; filter or attribute drivers
that misreport content and non-POSIX filesystems are out of scope. Fleet does
not clean or stage files; the report gives the non-ignored untracked total and
lists up to 50 paths, stopping at an 8 KiB budget for JSON-quoted path lines.

For a Main-briefed [manual cross-repository task](../main/cross-repo-bot.md),
`--repo-checkout PATH` additionally verifies the external Git checkout named
by the caller. A separate `GitHub WIP: OWNER/REPO BRANCH FULL_SHA` line in the
same Pad note binds its origin, task branch and HEAD to the pushed GitHub.com
ref. Ordinary PARK in either lane mode refuses any case-insensitive occurrence
of `GitHub WIP`; the cross-repo form requires exactly one occurrence on the
exact tuple line and remains log-mode only.
Both checkouts must have clean tracked files; the Fleet branch need not be
pushed. Each untracked inventory has its own bounds. The same receipt and
retirement path apply, including when a recorded, settled cross-repo pause
without a `No-PR:` marker already exists; neither a pending decision nor a next
report may be superseded. Admission after retirement is unchanged.

A refused proof leaves `STARTED` without a send receipt. An ambiguous send
leaves `STARTED` with the exact attempt fenced against further task-thread
actions except resolving the same receipt. After a known native ID and Pad
record are durable, append `parked` under the same slot lease. Interruption
before the append allows completing the same receipt without another send.
Disposable `retire` refuses while a PARK receipt is pending on the exact
launch, even if the fold still says `STARTED`. After the append the same
PARK command returns the recorded receipt. `PARKED` remains occupied until
[guarded retirement](#disposable-log-mode-retire-and-launch). It does not
qualify for log-mode ready or needs-next.
The native message alone is not proof of completion; Main checks the fold.
Legacy restart and reconcile instructions do not apply.

### Disposable supervisor projection

Run `fleet --config SCRATCH serve --once --no-deliver` for one observation,
or omit `--once` for repeated observations. The command reports `lane_log`
and publishes it in the local snapshot. Before briefing disposable PR work, Main
verifies the configured repository's `watch-pr` prerequisites:
- If `github.read_auth` is configured, its App must resolve and successfully
  look up the repository ID. Even a fresh snapshot cannot substitute for this.
- If no App is configured, stock credentials must successfully look up the
  repository ID and the supervisor must continuously refresh matching snapshots.
  A one-shot observation is not enough.
For an [explicit external repository](../main/github-watch.md#watch-a-pr-in-another-repository),
verify that repository's ID with the configured App if present, otherwise stock
`gh`, and keep `fleet watch-pr N --repo OWNER/REPO` armed with the same `--repo`
on each re-arm. External watches read directly and do not require supervisor
snapshots. If the applicable prerequisite is not met, brief investigation only;
do not open a PR.
Fleet's [explicit Review Bot exception](../main/launch-builders.md#review-bot-tasks-from-a-fleet-lane)
does not use this repository's watch or snapshots for the external PR.
Each configured slot is folded under its existing lease; logs are not created,
repaired or appended by the reader.
The snapshot counts known non-free folds even if a pane vanished. Busy, missing
or invalid folds and conflicts with Orca inventory withhold the partial capacity
result; `UNAVAILABLE` is never vacant. A conflict attributable to specific
slots does not hide unrelated healthy lanes. Unscoped inventory failures,
including omitted hosts, withhold every lane. Compare the reported sequences
for diagnosis only: the slots and Orca inventory are not one atomic observation.
`lane_capacity_available` does not authorize launch or replace its checks.

Plain `status` and the supervisor use the same inventory-checked projection.
Plain `may-start` uses the same read-only preflight as disposable log launch:
live protection for auto-merge projects, descriptor-based execution support,
positive Main liveness and exact Main Run binding, fresh GitHub repository
identity, quota, disk,
committed lane imports, capacity, and complete native inventory with a vacant
selected slot. Observed unjournaled or ambiguous panes and unresolved native
input withhold admission. A missing pane in another occupied lane still counts
toward the cap and is visible in `status`, but does not veto a separately proven
vacant lane. The final fold read holds the admission lock, so it sees an
overlapping launch that reserved capacity but has not created a pane.
It checks the default builder's quota and the worktree chosen by default slot
selection. A positive result does not reserve a lane or prove a particular task, model
override, branch or OMP executable is ready. The observation point brackets
the exact Run-owner read with live evidence for the same Main incarnation,
then reads fresh lane inventory and the locked folds. Exact `launch` repeats
the Main proof and inventory after preparation, before reserving. These reads
are not an Orca transaction or lease: under the single-coordinator contract,
Main does not exit or rebind during `may-start` or `launch`. An authority can
change after it is sampled. The probe may refresh observation caches but does
not write lane events or dispatch. The explicit `may-start --lane-log` preview
is unchanged: it checks history, not launch eligibility.

The configured Main can run `next` to propose a not-started Pad task and a
vacant lane. After Pad collection it checks the shared project preflight,
samples each eligible task's effective provider at most once, then folds the
lanes. A provider whose oldest usage report has expired cannot support a
proposal. Occupied refs and refs barred by a retirement receipt are excluded.
`next` is advisory: a concurrent launch can consume a slot after the locked
fold read. Explicit `launch` rechecks admission; `next` reserves nothing.

The configured Main uses the ordinary native Run `wait` after
Orca confirms its binding. After rebinding Main, update the configured
terminal before resuming the wait; stale log-mode config cannot check or
acknowledge Run deliveries. Lane state never filters or acknowledges its mail.

Disposable `serve` still requires `--no-deliver`. Fleet sends no unattended
PTY input in log mode: stock Orca cannot condition input on the exact pane
still having an idle empty composer. Native Run mail and replies are unchanged.
Only `serve --no-deliver --push-status` enables configured Central pushes in
log mode. Leave `--push-status` off for disposable observations, even if they
inherit the live Central URL and token. The builder table shows lane tasks and
states, including unreadable lanes. It does not link log-mode builder rows to
PRs because the lane projection omits branch details.
A push failure does not stop local snapshots. No legacy automation, hooks or PR
relays run. Builders keep
[`watch-pr`](../main/github-watch.md#keep-the-builder-watch-armed) armed; Main
uses the [manual PR checks](#manual-pr-notice-fallback) and can opt in to
[native idle, unowned PR notices](../main/github-watch.md#idle-unowned-prs).

`relays clear-stale --dry-run` uses the current journal pane and dispatch intent
time, not legacy launch receipts. `orca-restart` still checks native terminal
and Run preservation; it does not use either lane authority. `critical-path`
can manage the local list against a fresh GitHub snapshot, but designations do
not trigger alerts in log mode.

Legacy `restart`/`relaunch` are refused: use exact log
retirement or reconciliation as applicable, and a separate eligible `launch`.
`carry` has no log-mode equivalent; do not attach a second task to the lease.
[Review Bot commands](../main/review-bot.md) are available without changing their
verification or rollout requirements. Auto-merge projects use the
[existing release and guarded arming policy](../main/auto-merge.md#opt-in-native-auto-merge-publication).
This does not change `review-bot init`: in log mode it bootstraps Apps and
labels without switching the project's publication policy.

On Linux, [`install-service`](../../README.md#supervisor-and-launch) provisions
a new observation-only log-mode unit. For an existing service, Main coordinates
an owner-approved project flip using the [live cutover runbook](../main/lane-cutover.md)
after the [disposable rehearsal](../main/installation.md#rehearse-lane-log-migration-and-rollback).
Never run old writers alongside log authority. Task-thread and delivery
receipts are separate protocols, not lane authority.

### Manual PR notice fallback

Log-mode `serve --no-deliver` does not run the legacy PR notice journal or
deliver stuck or churn notices. Main checks the latest supervisor snapshot
and GitHub directly for inactivity, churn, critical-path stalls and queue-ahead
progress. Draft, parked and configured auto-merge hold labels pause that manual
inactivity triage, not failure triage. Treat unknown queue evidence as unknown,
not an exit. The configured Review App and GitHub still enforce publication
gates. `watch-pr` reports hold/draft, auto-merge, queue and CI transitions to
builders; it does not track inactivity.

If a test build keeps its stuck timers only in a local notice journal,
rebuilding that journal resets the timers and can change notice IDs. Main
deduplicates manually: compare the repository, PR, head and underlying
condition against the notice already handled. A different ID alone is not
evidence of a new occurrence. Stable journal recovery is tracked in TASK-440;
Main wait integration is tracked separately in TASK-437.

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
