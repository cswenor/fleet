# Preserve PR holds during policy maintenance

Main owns this procedure for changes to private publication policy, App or
repository settings, Review Bot deployments, rulesets and the native queue,
including rollback. Dry-runs and status reads are not mutations. Rollout and
protection approvals are separate from the evidence below.

## Verify first install or use maintenance

Before the first mutation, prove there is no prior Review Bot deployment or
native publication, no active or resumable publishing attempts (including
manual publishers without an open PR), and no publishing, armed or queued PR.
Main verifies the publisher inventory and fences new attempts, retries and
out-of-band publication through the initial apply. An empty PR list, idle
builders or missing records do not prove this. Otherwise use maintenance;
unknown evidence blocks.
A first advisory install does not authorize later activation: once advisory has
been deployed, apply the maintenance and authority-change gates before approve.

## Fence changes to publication authority

Routine maintenance leaves publication authority unchanged. For example,
changing `publication.mode`, `publication.release`, review eligibility or
moving between advisory and approve changes who can publish or on what evidence.
Before such a change, including rollback, Main must inventory every publisher,
block admission and automatic retry/restart under the old policy, and prove
that all old-policy publication attempts, including manual ones, have finished
under their normal gates and their exact processes/sessions have exited or were
guard-retired. Prove that other automation cannot resume or retry old work.
No forced exit or clearing intentional holds to finish an attempt. A pause
acknowledgment, Pad done, idle composer or empty queue is not retirement proof:
launch-time instructions do not refresh, and draining an old arm does not stop
an old builder from starting a fresh one. If proof is incomplete, do not change
authority. Keep admission and old retries fenced through the steps below. Do not
start publishers under an intermediate policy. After apply or rollback, admit
only fresh attempts with the verified final policy; do not restore old attempts.
If publishers already ran under the policy being rolled back, fence and prove
their exit before the rollback too.

## Bootstrap a verified new hold label

For a previously active repository adopting Fleet's hold gate, create the
label before the maintenance inventory if there has never been a publication
hold label to preserve. Main must verify the live repository identity,
positive absence of `hold` with label-read access, and no existing hold policy
or prior label identity or assignments that would be replaced. Unknown, archived,
renamed or previously deleted labels do not qualify.

Fence and retire old publishers as above; keep all new publication paused.
Drain and reconcile in-flight operations, then disarm/dequeue and verify both
absent on every affected PR. Only then create `hold` with GitHub's no-overwrite
label creation (no `--force`). Do not change protection or activate publication
under this exception. Re-read GitHub and record the active label ID; reconcile
an ambiguous create before any retry. Now complete the full steps below with
that ID, while publishers remain paused.

## Pause, record and verify

1. **Pause every publisher.** Stop new launches that can publish, releases,
   arm/enqueue and merges. Get positive acknowledgments from Main, each
   affected builder (including `release: none`) and other publishers or
   automation. Keep them paused through edits, rollback, cleanup and final
   verification. A config edit, silence or queued notice is not a pause.
2. **Record hold intent.** Main serializes hold edits from before inventory
   through resume. Record the repository and active GitHub `hold` label IDs and
   the exact open PRs with existing holds in a durable ledger. Keep that label
   and `publication.hold_label: hold` unchanged; no rename, archive, deletion,
   same-name recreation or alternate App gate label. Record temporary adds
   separately before applying them. Record intentional adds even when the PR
   already has a temporary hold. Inventory new PRs before adding temporary
   holds; defer intentional removals until after maintenance.
3. **Prove quiescence before each apply or rollback.** Add holds to affected
   open PRs under the current or intended policy or protection. Drain started
   operations and reconcile ambiguous outcomes against live GitHub. Then disable
   auto-merge/dequeue and verify live `hold` with the original label ID and
   explicit absence of auto-merge and queue entries on each affected open PR.
   Include newly opened, reopened and retargeted PRs; reconcile unexpected merges
   or other drift. A pre-drain snapshot, command exit or missing queue data is
   not proof. Repeat after any drift before editing again.
4. **Prove preservation before resume.** Verify final or restored effective
   config, live protection and recognition of `hold` by the applicable gate.
   Remove only confirmed maintenance additions not backed by intentional hold
   intent. Re-read GitHub while paused: require the same active label ID, exact
   original and newly intentional assignments on their recorded PRs (including
   closed ones), no remaining temporary-only holds, and known disarmed/unqueued
   state on all affected open PRs. Compare assignments, not counts. Resume only
   after Main records explicit clearance and publishers acknowledge the final
   policy. Do not replay pending arms or reuse pre-pause releases.

Missing pause acknowledgments, unresolved publisher authority, uncertain hold
intent or incomplete live evidence blocks the edit or resume. Keep publication
paused until reconciled. A hold-label migration requires separate approval.
