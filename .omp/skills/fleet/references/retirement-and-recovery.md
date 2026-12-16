# Completion, deployment and retirement

After merge, update the project roadmap and durable Pad result:
`fleet ... thread result TASK-N --body 'PR, exact review/CI receipts, runtime proof, outcome'`.
Unresolved decisions prevent settlement. Keep reusable slots. Pick the next piece
by plan priority, usually the same feature; the same ref is allowed. Never switch
to an unrelated task just to get a different ref. FRESH-READY requires this
session's NEXT piece merged after its launch and a concrete next-piece handoff
written after that merge, never an inherited boundary.

Before writing a Pad handoff or PARK resume note, reconcile `git status`, live
jobs and actual exit codes. Put the handoff declaration on line one and the
reconciled facts in the body. Add short **Choices**, **Spec corrections**, and
**Release follow-through** bullets as applicable: decisions, corrected
assumptions, and pending gates or rollout with owner. On pickup, check live
state before acting on the note.

Investigation-only exception: Pad done plus an exact-launch settled result with
a standalone `No-PR: reason` line qualifies without a PR, with the concrete
handoff strictly after settlement instead of merge (including same-ref).
After the primary thread result settles, make this the last lane action, then stop:

```sh
fleet --config /private/project/fleet.yml thread ready NEXT --body 'Next-piece handoff'
```

When complete but no concrete next ref exists, settle `thread result`, then make
`fleet --config CONFIG thread needs-next REF` the last lane action and end the
turn. It proves a newer merged PR, explicit park completion or validated no-PR
completion and sends one `NEEDS-NEXT-REF` native question per launch. Never
substitute a status report. The supervisor also requests the next task once per
launch for a canonically settled, positively idle OMP/shell with any of those
three completion proofs and no ready/needs-next report. Neither request needs
a next-ref handoff. Blocked, stalled or unknown idle never qualifies.

After a successful ready report, end your turn with a final message and do nothing
else: no further tool calls, no background jobs, and never a job that waits on your
own terminal/idle state or sends input to your own terminal. Main (or the owner)
retires the idle session via the documented retirement path below.

`--body TEXT` is optional. Use the same explicit config as `thread open` and
replace NEXT with the proposed next ref. The caller must be the unbound terminal
of the current authoritative primary launch, with a settled canonical attempt.
For either ref choice, post a Pad comment on NEXT such as
`TASK-123 handoff: document the findings`, using the finished ref and a
non-empty next-piece description. It must follow the new merge or, for a
validated no-PR result, settlement. Those are legacy examples. For disposable
log-mode proof, attest on line one with
`TASK-123 handoff: Next-Action: verify PARK refuses submodules`, at least
60 seconds after the merge or investigation handoff boundary. In disposable
log mode, pass `--pr N` to `thread ready` or `thread needs-next` for merged work;
omit it for a settled Pad-done investigation. The handoff proof checks
prefix and time; Main still judges the action. For disposable PARK use the
[log-mode resume note and receipt procedure](quota-and-park.md#disposable-log-mode-park).
Pad done alone is insufficient. Never raw `orca send` for FRESH-READY or decisions; use
`thread question` for decisions. Ordinary progress/PARK reports may still
raw-send native `status`, never keystrokes.

Ready sends native `question` exactly once to wake Main's decision-filtered wait,
where it is a `builder_decision_request`. Main replies in that native thread with
the launch ruling; the builder stops after sending without waiting for the reply.
Existing sent `status` receipts remain valid: never resend them on upgrade.
Ready stores an idempotent receipt with
the native message ID before writing a Pad comment containing that ID. Retry
the same known-ID receipt to finish a failed Pad comment without resending.
Ambiguous sends without a message ID refuse duplicates: reconcile with
Main/native history, never raw-send a replacement. A message ID proves durable
enqueue, not wake/read or approval. Ready does not schedule or launch anything;
Main approves the fresh launch.

Merge is not deployment permission. A shared Fleet checkout may back every
project's launcher/supervisor: fast-forwarding it deploys behavior immediately.
Before updating shared code or changing launch/supervisor/admission behavior,
Main announces exact change/head/risk to **every affected project's Main**, offers
per-project pinning, and coordinates rollout/rollback and owner-only approvals.
Do not change other projects, restart shared services or imply installation from
merge alone. Verify actual deployed CLI/service/browser and report receipts.

For a completed investigation, the no-PR proof is Pad OLD done plus OLD's
exact launch/slot/terminal canonical result settled after launch, with a
standalone `No-PR: reason` line. `thread ready`, `thread needs-next` and the
supervisor's lane-free request also recognize a matching exact-launch Main
no-PR retirement receipt. Ordinary restart refuses an already recorded
retirement attempt for the current launch before checking completion.
No PR is reported; publication gates are unchanged.

The configured Run-bound Main can also supply evidence directly with
`fleet --config CONFIG restart NEXT --slot SLOT --finished-ref OLD --no-pr-evidence TEXT`.
This requires Pad OLD done and OLD's exact launch/slot/terminal canonical settled
result, but bypasses the result-marker and handoff requirements. Main's evidence
must be a nonempty printable line of at most 2000 characters; Fleet records it
on Pad before input and in the retirement receipt. OLD is the primary ref,
even for carried NEXT.


For finished work, Main can use
`fleet ... restart NEXT --slot /path/to/lane --finished-ref OLD`.
For publication-based completion, different-ref restart requires a merged PR
carrying OLD plus Pad OLD done or a post-publication handoff on NEXT. Same-ref
restart requires a PR carrying OLD merged strictly after the retiring launch
and a concrete handoff on that ref strictly after the merge. A valid park
receipt for the current launch also qualifies without a merge; same-ref restart
confirms a fresh resume on the parked branch.

For validated no-PR completion, ordinary restart requires the configured
Run-bound Main and the standalone result marker. Its completion check requires
a concrete Pad handoff on the same ref strictly after settlement for same-ref
restart, but no handoff for different-ref restart. The default launch policy
still rejects a `done` NEXT, so same-ref no-PR completion cannot lead to a
same-ref restart under that policy: reopening it would invalidate the no-PR
proof. Use an eligible different NEXT for restart.

All paths retain exact launch/session/foreground ownership, positive idle/empty
composer, next-task admission, and one journaled exit followed
by same-incarnation verified shell. No force, Esc, interrupt or blind retry.
Only strict bounded terminal-reply residue permits one journaled Ctrl-U (no Enter):
same-boot exact OMP PID/starttime exit, unchanged terminal incarnation, and sole
foreground bash/zsh/sh on the recorded pts with matching routing are required.
Restart revalidates proof before input and requires the exact clean prompt after.
Failure leaves `shell-verified-with-residue` and withholds launch; manually verify
and clear the line, never retry cleanup or restart. Normal launch stays prompt-only.
Inspect retirement receipts after partial failure. Only after verified retirement
does normal launch prepare NEXT's branch. If preparation refuses, preserve the
slot and inspect `launch-preparations`; after confirming no new builder input,
reconcile the Git/admission issue and retry `launch`, never repeat retirement.

For positively observed manual exit only, Main's configured terminal may run:
`fleet ... reconcile --slot /path/to/lane --launch EXACT_ID --evidence 'observed non-secret exit proof'`.
It records evidence, never stops anything; unknown/live/incomplete health refuses.
Missing terminal, transport loss or a stale shell screen is not exit proof.

### Disposable builder exited outside Fleet

**Never type `/exit` into a log-mode pane.** Use `fleet retire` for normal
retirement. If the builder already exited outside Fleet, configured Main
bound to the Run recorded at launch may run the command below. Fleet checks
the configured terminal's live Run binding, not whether an agent runs in it:

```sh
fleet --config CONFIG reconcile --slot SLOT --launch LAUNCH_ID --seq N \
  --evidence 'Verified the builder exited outside Fleet' --pr PR_NUMBER
```

Use `--pr` for the same merge proof as `retire`; omit it for the canonical Pad-done
`No-PR:` result or recorded PARK. For unfinished work, use `--resume-note
COMMENT_ID` instead of `--pr`, with the local backup and Pad resume note described
below. This records `EXITED-OUTSIDE`, not completion or PARK. An accepted but
unconfirmed startup requires the unfinished-work path.

A complete local Orca roster must show the exact pane gone from the slot and
the slot empty. Unknown pane identity or membership, a held or unknown session
lease, or a local process witness blocks recovery. If interrupted after
`SETTLED`, repeat without `--evidence`, `--pr` or
`--resume-note` using the current sequence. Release rechecks Main's binding to
the recorded Run and, for unfinished work, the exact Pad comment and local
backup. It then rechecks session and journal ownership and slot vacancy.
Missing or invalid evidence leaves the slot occupied.

Main keeps the slot, Run binding, Pad custody and recorded session and journal
unchanged for the command. Do not open panes in the slot while reconciling it
or resume the session elsewhere. Native changes after the corresponding final
check are outside this procedure. Reconcile never opens or closes a pane,
submits input, or launches a builder.

### Disposable builder stopped with an error

Use durable steering and cooperative PARK if the builder can still act.
A queued steer is not proof of wake. If the builder remains error-ended,
Main accounts for outstanding steering in the Pad note before proceeding.
Pending decisions, ambiguous steering or thread registration, and in-progress
PARK block retirement.

In `lane_log: log`, have the configured Run-bound Main identify the exact
launch and its checked-out task branch. Preserve any tracked WIP locally in a
commit before proceeding; coordinate with the owner before changing someone
else's tracked work. Leave untracked files alone. On that exact slot, create
the local backup branch `fleet-backup/TASK-N-LAUNCH_ID` at `HEAD` without
switching branches or overwriting an existing backup. Do not push this backup
or write to the remote task or PR branch.

On the exact launch-bound Pad item, add a comment at least 60 seconds after
launch acceptance. Start it with `TASK-N resume: Next-Action: <concrete action>`.
Include `refs/heads/fleet-backup/TASK-N-LAUNCH_ID FULL_SHA` on a line by itself.
For each sent but unacknowledged steer, add a separate `MESSAGE_ID: disposition`
line using the exact native ID from the send receipt. Keep the disposition on
that line, for example `msg_a1b2c3: Carry the approved scope into the fresh brief`.
Fleet requires non-placeholder text in `Next-Action` (text inside angle
brackets does not count) and lists outstanding IDs without a non-empty
disposition. Fleet checks structure; Main is responsible for what the note
means and making its instructions actionable. Keep the Pad task open or in
progress.

```sh
fleet --config CONFIG retire --slot SLOT --launch LAUNCH_ID --error-ended \
  --resume-note COMMENT_ID --evidence 'Verified terminal error and accounted for steering'
```

Do not combine with `--pr`, `--attest-pr` or `--attest-no-pr`. Fleet checks the
backup against clean tracked `HEAD`, exact Pad handoff, launch/pane/incarnation,
live OMP session and foreground process, final assistant `stopReason=error`,
native `programStatus=error`, and an empty idle composer without running tools
or background jobs. Existing native auto-merge and queue guards still apply.
The exact target pane must be positively Run-unbound. Bound, unknown or changed
targets are refused before intent or input. Main keeps the lane quiescent and
does not steer the attempt or change either Run binding during retirement.
Fleet rechecks Main's binding before the final target checks. Preflight reads
finish before intent; the single send follows without another read.

Fleet journals intent before one `/exit`. If the result is uncertain, use
`reconcile --slot SLOT --launch LAUNCH_ID --seq N` from Main with the current
journal sequence; do not retry input or close the pane. Zero exit and confirmed
vacancy are separate proofs. `ERROR-ENDED` is not completion, PARK or
FRESH-READY. Once `FREE`, Main may use normal `fleet launch TASK-N --slot SLOT`
for a fresh session on the clean same-task branch, subject to all launch gates.

### Legacy builder stopped with an error

Fleet Main's interim guidance below refers to the
[Fleet runbook](https://github.com/cswenor/fleet/blob/main/docs/main/retire-builders.md#manual-recovery-after-agent_prompt_blocked),
not a file required in a consumer checkout. This records incident guidance,
not a retirement authorization. An error is not completion. Leave the lane
occupied and escalate to Main if any input, work, or steering is in flight,
unaccounted for, or could change before exit. Do not retry ambiguous input.

1. Keep unpublished commits on a durable local ref, or push them only to a
   separate backup ref such as `refs/heads/fleet-backup/<TASK>-<launch-id>`.
   Do not update the remote task branch or any PR head as part of recovery,
   whether or not a PR is open, armed or queued. Record the backup ref (and
   where to find it), full commit SHA, outstanding steering and next step in
   the Pad resume note. A successor uses the normal
   [review and publication procedure](review-and-publication.md) to update the
   PR branch: verify disarm/dequeue first if armed or queued, then require
   fresh exact-head review, CI and any required Main GO before merge.
2. For a finished builder, Main follows steps 1–3 of the linked runbook.
   `/exit` is a local command, not a model turn. Do not use `thread stop`
   or `restart` for this recovery. After verified exit and clean shell,
   include the Pad resume note reference with that proof when reconciling.

For a shared service restart, use [Orca restart and recovery](orca-restart.md).
