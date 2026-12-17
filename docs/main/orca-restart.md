# Restart the shared Orca service

### Shared Orca service restart

TASK-13's 2026-11-10 live restart preserved all 15 terminals and omp processes.
[Verify the installed Fleet checkout and interpreter](../../.omp/skills/fleet/references/onboarding.md#find-the-installed-fleet-checkout)
before dry run. Use the same verified absolute interpreter and checkout for
both phases of the command in the operator runbook below.
Version 2 needs only ID, private journal directory,
stock service name and project config paths, with optional timeout/stop-policy
approval. The [operator runbook](../orca-feature-map.md#task-80-restart-runbook-restart-verify-report)
defines the schema and service identity/privilege checks.
Both lane modes use the same native terminal, supervisor and Run-mail
preservation checks. The conductor does not read or update lane journals.
If the plan also moves Main to another terminal, complete the
[decision drain](task-threads.md#before-a-coordinator-run-handoff) before
the transfer. Native Run-mail preservation alone does not prove it.

After owner approval and notice to each project Main, execute directly from the
configured Main terminal bound to its Run; it survives the service restart.
Run the conductor in a PTY or plain terminal, not an omp shell with `NoNewPrivs=1`.
No timer, fresh Main command, idle confirmation, handoff mtime gate, session lease
or builder idle proof belongs in this shared-service operation. Do not restart
supervisors, rewrite configs or launch replacement agents.
Keep Main inbox waits running across the restart; do not go quiet or stop
`fleet wait`/main-inbox jobs. Run the conductor asynchronously with a bounded
deadline including its default 120-second consumption window. Fleet wait's
30-second transport recovery returns `rearm` (exit 4) once available again after
an ambiguous consuming request, or `runtime_unavailable` (exit 2) if still down.
Inspect all preserved Delivery/request IDs, never blindly repeat an ack, and
re-arm explicitly after the recovery event.

Inspect private BEFORE/AFTER receipts: new active service PID/runtime, every prior
handle still connected, each coordinator still bound and supervisors active.
Automatic per-Run pending-ID comparison reports lost/new IDs; loss or incomplete
capture prevents success. Capture never consumes or acknowledges mail. Active
waits may legitimately remove pending IDs during capture; a reported loss needs
native Delivery-receipt reconciliation, not stopping Main waits.

The initiating Main sends native questions with durable message IDs. A blocked
preflight notifies only that Main's Run. Completion notifies the project Runs,
which must be unique. Exceptions are reported locally, without notices.
Enqueue is not proof of wake/read. Missing/ambiguous receipts or an unresolved
restart intent require manual reconciliation; never reset the journal or
blindly repeat the mutation. If preflight remains blocked on a journal created
by the older conductor, reconcile from the original checkout; no notice is resent.
The report then observes Run pending counts for up to
`consumption_timeout_seconds` (default 120, plan range 1..600), confirms complete
zero-pending sets, and names each undrained/unknown project's Main terminal in
`attention_required`. Nudge the named Main through an attended channel; do not
assume native enqueue woke an idle pre-existing pane.

An empty post-restart screen needs a redraw, not automatic terminal input.
TASK-81's Main health fallback does not establish shell readiness. Legacy
lanes keep their launch receipts until Main records positive exit proof with
`fleet reconcile --slot PATH --launch EXACT_ID --evidence TEXT`.
For log-mode lanes, use [witness-based reconcile](retire-builders.md#disposable-log-mode-reconcile)
only for supported outcomes; a manual exit does not by itself release a lane.
Report unreconciled receipts rather than resetting them or guessing a lane is free.
