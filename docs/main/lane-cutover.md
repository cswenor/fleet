# Cut over a Fleet project to lane logs

Main runs this from the bound terminal in an owner-approved project window.
Do not restart shared Orca. Log mode has no `restart`, decision wake, automatic
PARK or PR relays. Builders use bounded decision waits and `watch-pr`; Main
checks [PR activity and queues](../design/lane-event-log.md#manual-pr-notice-fallback).
`serve --no-deliver` only observes; [Central pushes](../design/lane-event-log.md#disposable-supervisor-projection)
are opt-in.

## Quiesce and retire under legacy authority

Pin the legacy CLI and supervisor to
[`b4e82660f2c3b2a1da9dc1c3eff99fdf2913a796`](https://github.com/cswenor/fleet/commit/b4e82660f2c3b2a1da9dc1c3eff99fdf2913a796)
for legacy cleanup and attestation. Do not upgrade, reinstall or rename
until [import and switch](#import-verify-then-switch) completes. This procedure
and builder hosts are Linux-only; existing macOS installs keep their prior pin.

1. Freeze dispatch and new lifecycle actions. Finish or safely park work,
   preserve pushed branches and Pad handoffs, and drain [legacy decisions and
   deliveries](task-threads.md#pending-legacy-decisions-across-a-fleet-upgrade).
   Resolve any active governor PARK and verify the legacy supervisor consumed
   the reconciliation before stopping it. Only a
   [receiptless orphan PARK](#repair-an-orphaned-governor-park) uses the offline
   repair below. Keep the coordinator Run and Orca running.
   Verify the service is inactive and in-flight writers and native actions
   are settled. Save the original config, service definition/drop-ins and
   state privately. Keep `lane_log: legacy` or its default throughout cleanup
   and use only the repository's canonical private config. [Inventory historical
   mail](#disposition-historical-mail) while frozen, after writers and native
   actions settle and before closing panes.
2. Do not use `restart` for this: it launches a replacement. For each finished
   or durably parked builder, prove its exact launch/terminal/incarnation,
   positive idle empty composer and foreground OMP/session lease. Follow the
   [manual exit and reconciliation proofs](retire-builders.md#manual-recovery-after-agent_prompt_blocked):
   one `/exit` submission, exact OMP process exit, then a confirmed clean shell
   of the same incarnation. Record `fleet --config "$CONFIG" reconcile --slot
   "$SLOT" --launch "$ID" --evidence "$EXIT_PROOF"` **before** closing that
   exact shell. For a lane without a launch receipt, use the
   [unused shell check](#close-a-proven-unused-shell). Require fresh stock Orca
   inventory with one registration and no panes per configured slot.

### Close a proven unused shell

Only Main in the approved frozen window: match the slot/worktree, terminal
handle and pane incarnation. Verify a connected, Run-unbound pane at a clean
foreground shell prompt with no draft; corroborate with process and job evidence
showing no child process or background/stopped job. Check legacy receipts and
journals for launch, dispatch, preparation, retirement, PARK or other ownership.
Preserve the checkout, including local commits and all files. Recheck identity
and shell evidence immediately before `orca terminal close --terminal HANDLE --json`.
Close only that pane; never send `/exit` or fabricate a reconcile receipt.
Re-inventory the whole roster. Unknown identity, occupancy, ownership or closure
outcome blocks cutover; do not close or retry on a guess.

### Repair an orphaned governor PARK

Legacy cutover only. Main uses this exception when `supervisor.json` has an
active governor PARK without a launch receipt and the pane is gone. Work only
in the approved quiescent window with the legacy supervisor already inactive
and other Fleet writers and lane actions still frozen. Never stop or kill a
process or send terminal input to resolve the PARK. This does not resolve any
launch, dispatch, or builder PARK receipt.

1. Identify `governor.active` in the project's private `supervisor.json`.
   Verify it has no `launch_record_id` and record its request key, `launch_id`,
   slot path, terminal handle and incarnation. If any identity is missing or
   the PARK is tied to a launch receipt, leave it unchanged.
2. Run stock `orca terminal list --limit 1000 --json` against the project's
   Orca runtime. Require a successful, complete, untruncated roster with no
   omitted hosts and known pane identities. Compare both the recorded handle
   and the incarnation across the entire roster, not just the slot. If either
   matches (even disconnected), or liveness is unknown, leave the state intact.
3. Back up `supervisor.json` privately before editing. Set only
   `governor.active` to `null`; keep the governor history, pending deliveries
   and other receipts unchanged. Verify the file parses as JSON and is
   identical to the backup except for that field. If not, restore the backup
   before resuming any writer.
4. Record the exact request identity, the roster observation and the repair
   outcome on the cutover Pad item without copying private state or logs.
   Rerun legacy claim checks before attestation; do not skip other dispositions.

## Dispose of legacy claims

- Exact current launches and any separate `last-launch` need recorded exit or
  reconciliation. Reconcile unmatched dispatch intents by their exact IDs
  after proving they cannot still execute. A `launched` preparation is history;
  it is not a reason to run launch again.
- Disposition every retirement, including an unresolved exit, replacement, or
  Ctrl-U journal, from positive evidence under legacy authority. The tool does
  not infer which replacement belongs to an interrupted retirement. Do not
  retry input or attest a claim whose outcome cannot be established.
- For historical PARK claims (builder receipts, governor reconciliations,
  and the supervisor's parked history), verify work is recoverable via Pad
  and its pushed branch, or record completion. A cutover does not carry parked
  ownership or reconstruct a resume decision. Resolve any work that still
  depends on legacy PARK admission before cutover. Include archived governor
  PARKs from former slots; do not re-register those slots.
- For every STOP guard, resolve the exact target and outcome from its legacy
  thread and positive exit/replacement evidence; age or a different current
  ref is not proof. For Fleet's historical TASK-123 guard, Pad and the roadmap
  record exact replacement of launch `1794439792117685847` by
  `1794439948980524528`. Verify that chain in the source being migrated.

### Verify former slots before attesting

In the quiescent window, make a private inventory of every unconfigured path
named in legacy launch, preparation, retirement, reconciliation, or PARK
receipts (including archived governor PARKs). Include any separate `last-launch`.
For each former path, collect its recorded launch and PARK IDs, worktree IDs,
terminal handles and pane incarnations. Keep the original receipts unchanged.

Use stock `orca worktree list --repo id:REPO_ID --json` and
`orca terminal list --limit 1000 --json` in the same Orca runtime. Require
successful, complete rosters with no truncation, omitted hosts, or unknown
pane identities or membership. Across the entire roster, check both membership
fields against the former paths and worktree IDs; also search independently for
every recorded terminal handle and incarnation, including disconnected or
unscoped panes. A match or unknown result stops cutover; do not close a pane or
send input to make the check pass.

Record the roster observation and [exit dispositions](#prove-a-former-launch-exited)
on the cutover Pad item, plus PARK launch/request IDs and their resolutions.
Unknown ownership, unresolved native input and active PARK still block.
A saved attestation does not prove that the roster check ran.

Review every row in `claims.former_slots`, including nested retirement inputs
and both launch IDs in governor PARK history. A newer receipt does not settle
an ambiguous earlier input. If attestation or import refuses, retain the
evidence and stay on legacy authority. Do not edit or omit receipts, add a
former slot to the config, or copy logs from a different source.

### Prove a former launch exited

For each exact launch, record **RECONCILED** with its matching receipt, or
**EXITED-ATTESTED** with Main-reviewed independent proof. Cite the source and
time of a recorded OMP process/PTY exit or verified close that confirms exit.
Tie the event to the exact launch, OMP session, terminal pane and incarnation
(for process evidence, bind PID and start time). A close request, empty roster,
newer branch or merge is not exit evidence. Attestation records Main's review,
not historical proof. If proof is missing or conflicting, record **HOLD**, keep
legacy authoritative, and withhold attestation, import and switch.

### Disposition historical mail

Main only: use quiescent private read-only copies of `threads-*.json`,
`needs-next.json` and launch receipts. Separate live from historical attempts;
inspect both current and archived entries, settled or not. List questions
without `reply_recorded`, sent steering without `acknowledged_at`, and unresolved
FRESH-READY and NEEDS-NEXT-REF requests. Include ambiguous sends, even if an
intent only exists in `needs-next.json`. Record ref, launch/attempt, original
message ID and native subthread (attempt thread for steering and readiness),
marking missing IDs unknown.

Match Pad comments, cached replies and non-consuming Orca inbox history to the
exact attempt/message/subthread. Verify reply ID, original question, author,
recipient and ruling. A send receipt is not a decision; delivery/read is not
steering processing. On the cutover Pad item cite proof or record Main's
explicit work disposition, with owner approval where required. If unresolved,
record **HOLD** with owner and next
action; hold affected work and cutover. No reopening, resending, invented acks,
ledger edits or broad inbox ack. The native delivery drain remains separate.

### Record the reviewed dispositions

From bound Main, with all writers frozen and all configured slots empty,
run `fleet --config "$CONFIG" lane-cutover claims --pad-ref "$PAD_TASK"`.
Review the complete summary against the private source receipts. First post the
output, reviewed digest and explicit disposition for **every** claim as a comment
on the workspace and task printed by `claims`. Retain the reviewed digest;
it binds that workspace and task, but Main still verifies the Pad comment.
Use the same config for import and attestation. In the one-line non-secret
evidence, include every ID from `claims` as a space-delimited word, without
quotes or adjacent punctuation. For every governor PARK, use
its request key and the identity the governor actually selected, with its
slot and pane incarnation. The slot's last launch receipt may be unrelated.

```sh
DISPOSITION="Dispositions verified on $PAD_TASK; EXACT-IDS: $STOP_IDS $PARK_LAUNCH_IDS $PARK_REQUEST_IDS $FORMER_DIGESTS"
fleet --config "$CONFIG" lane-cutover attest --digest "$REVIEWED_DIGEST" \
  --pad-ref "$PAD_TASK" --evidence "$DISPOSITION"
```

Attest compares the reviewed digest under lock and writes `lane-cutover.json`
only on a match. Use the space-separated `stop_ids`, `park_ids`, `park_request_ids` and
`former_receipt_digests` from `claims` (empty if none). A former-slot
attestation records the exact receipts Main dispositioned; it does not cache
vacancy for import.
If a claim changes, or a not-yet-imported attestation
predates task-bound digests, repeat review, disposition and attestation before
taking another copy. Never edit receipts to manufacture vacancy.

## Import, verify, then switch

1. Use the [fresh copy and import procedure](installation.md#rehearse-lane-log-migration-and-rollback)
   steps 2–3 with the legacy config and quiescent canonical source. Include the
   matching attestation. Require every slot `FREE` at sequence 1 (`import_free`) and
   successful previews. Keep the originals and the private copy.
2. For the disposable copy only, use a temporary config with the same project,
   slots and Pad workspace and set `lane_log: log`. Against only the copied
   state (`XDG_STATE_HOME="$DRILL/xdg"`),
   run plain `fleet --config "$LOG_CONFIG" status --json` from the exact
   candidate build. Require every `.lane_log.lanes[]` to be `FREE` at sequence
   1, no lane errors, and `lane_capacity_available: true`. Require fresh stock
   Orca inventory, not a replay, against the actual cutover slots. Resolve any
   conflicts before proceeding; require `.lane_log.lane_capacity_available`
   in plain status, not just file-only FREE. Log status and launch admission
   withhold capacity if `pad_workspace` differs from the imported attestation,
   including after later launches or retirement.
3. While still frozen, verify the live import inputs are unchanged from the
   copied receipts. For a cutover with former slots, repeat the complete
   configured and former roster check immediately before switching.
   Refusal or an unknown observation leaves legacy authoritative, even if the
   scratch lanes show `FREE`. Check that **none** of the destination `slot-*.jsonl` names
   exists, including symlinks. Keep each existing legacy `slot-*.lock` in
   place: both modes lease the same inode. It must be a private regular file,
   not a symlink or hard link. For a missing lock only, copy its matching
   scratch lock with mode 0600. Then copy the imported logs with mode 0600
   and verify each matches the rehearsal. On partial copy, keep both
   authorities stopped and reconcile before continuing. Do not replace old logs
   or locks.
   Switch the private config to `lane_log: log`. Select the exact rehearsed
   candidate for the live CLI and supervisor, not the legacy pin. In the
   project unit's `lane-log.conf`, clear `ExecStart=` and use the candidate's
   absolute pinned executable with `serve --no-deliver` (append `--push-status`
   only for approved Central publishing). Preserve other arguments and the
   environment-file drop-in; do not run `install-service`. Reload and start
   only that unit. Verify the running executable and loaded package resolve
   to the rehearsed revision, effective arguments are observation-only, the
   live snapshot is fresh and lanes are inventory-checked `FREE` before thawing.
4. From bound Main, select an eligible fresh task manually. Run plain
   `may-start` for full preflight, then `fleet --config "$CONFIG" launch "$REF"
   --slot "$SLOT"` once. Auto-merge projects must pass the same live publication
   protection guard as legacy and follow the existing release policy. Before
   [retirement](../design/lane-event-log.md#disposable-log-mode-retire-and-launch),
   resolve native auto-merge and queue entries from the task branch.
   Record the exact launch, native pane and OMP startup
   evidence; verify the other slot stays free. An uncertain launch is a log-mode
   reconcile case, not a retry or a reason to switch authorities.

## Roll back

Before any log-mode lifecycle write or native/Pad/delivery effect, keep writers
stopped, verify the imported sequences and legacy receipts are unchanged and
both slots are still natively empty. With owner approval, restore the saved
legacy config and service arguments, leaving both histories intact. Verify
plain legacy status and a fresh snapshot before allowing legacy launch. Do not
remove existing logs to reattempt a cutover without a new reconciled plan.

After a lifecycle write or uncertain effect, stop both authorities. Reconcile
under log authority, positively retire any new panes, and account for every
native, Pad and delivery effect before Main proposes a legacy disposition for
owner approval. There is no reverse importer. Do not restore an old snapshot
or resume legacy admission merely by switching the config.
