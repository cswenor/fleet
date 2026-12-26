# Retire a builder and recover a blocked lane

### Guarded retirement

After reporting PARKED or sending `thread ready`, the builder ends its turn
without further tool calls or background jobs. Main or the owner retires the
idle session; builders must not wait on or send input to their own terminal.

Run `fleet restart` from the configured Main terminal. Merged and PARK restarts
check terminal identity, not live Run binding. Wait for restart to finish before
rebinding Main's Run; rebinding does not revoke an in-flight restart.
`fleet relaunch` and investigation restarts require Run-bound Main.

Legacy `fleet --config CONFIG thread parked REF --resume-note COMMENT_ID`
requires clean tracked files, HEAD at the actual origin branch head, and a
concrete Pad resume comment newer than launch. Preserve all untracked files;
the receipt and report list up to 50 non-ignored paths and their total count.
The command records completion and settles the attempt; the builder stops.
Main confirms a fresh resume with `fleet --config CONFIG restart REF --slot PATH --finished-ref REF`.
PARKED never qualifies for FRESH-READY. If launch lacks a Pad identity, use
[legacy receipt recovery](../../README.md#finished-without-a-next-ref-explicit-park-completion).

For drills, run candidate `python3 -m fleet.cli` from its checkout or neutral
cwd with candidate `PYTHONPATH`. Checks use the slot.

Different-ref restart needs a merged OLD PR plus Pad OLD done or a later NEXT
handoff. Same-ref needs an OLD PR merged into `main` after launch and reachable
from fetched `main`, plus a concrete post-merge same-ref handoff. Latest GitHub
`mergedAt` wins, then highest PR number. Multiple candidates require a
non-partial clone; fallback also needs non-shallow history.

Before exit and after checkout, Fleet verifies the effective `origin` fetch URL
and sole push URL name the configured repo (`https://github.com/OWNER/REPO` or
`git@github.com:OWNER/REPO`, optional `.git`, case-insensitive owner/repo only).
Fetched `main` must match GitHub; fresh admission must match the PR repo ID.
During restart, don't rename/transfer the repo, reuse its slug or switch `gh`
accounts. Inspect receipts before retrying.

Submodules in either tree or populated submodule checkouts block preparation.
No Git environment overrides, concurrent Git mutations (including linked
worktrees), or object rewriting (including alternates). Fleet verifies the
worktree is the lane and rejects repository-local overrides, replace refs and
grafts. Reconcile manually before retrying.

Main judges the concrete first-line Pad action, e.g.
`TASK-269 handoff: Next-Action: Add the resume regression test`.
Fleet rejects `TBD`, angle-enclosed placeholders and text without ASCII
alphanumerics outside angle spans. No durable branch plan means no `/exit`;
inspect the retirement receipt before recovery.

After verified exit, the new launch records `task-N-piece-<retiring-launch-id>`
from fetched `origin/main` and lists non-ignored untracked files, including those
newly visible under its ignore rules. Old commits stay on the old branch. A retry
accepts an existing piece only at the pinned base; preserve extra commits and have
Main reconcile. Valid PARK qualifies for either restart without a merge.
For same-ref restart or post-exit launch recovery, switch back to the branch
in the PARK receipt before retrying; a different checkout withholds resume.

For an investigation finished without a PR, Main may instead run:

```sh
fleet --config CONFIG restart NEXT --slot SLOT --finished-ref OLD --no-pr-evidence 'Investigation closed below threshold; no code change'
```

With the flag, require Pad OLD `done` and OLD's exact launch/slot/terminal
canonical settled result. No marker or handoff is needed. Fleet records Main's
evidence (one nonempty printable line, at most 2000 characters) and the result
on Pad before input and in the retirement receipt. Use the primary launch ref
as OLD, even when NEXT was carried.
Without the flag, ordinary `restart` recognizes a standalone `No-PR: reason`
line in OLD's canonical result. Pad OLD must be done and the exact
launch/slot/terminal result must settle after launch. Same-ref restart requires
a concrete Pad handoff on NEXT strictly after settlement; different-ref restart
needs none. The default admission policy rejects a `done` NEXT, so this
completion check does not enable same-ref restart under that policy. Use an
eligible different NEXT.

`thread ready NEXT` requires the post-settlement handoff for either ref choice.
`thread needs-next` needs no handoff.
These reporting paths also recognize a matching exact-launch Main no-PR
retirement receipt. Ordinary restart refuses any existing retirement attempt for
the current launch, so the receipt does not authorize retrying restart.
No fake PR URL is stored or reported. Publication gates remain.

Its launch must have a canonical `launches.json` binding, dedicated session log
and live lease. Local Linux `/proc` must bind
the OLD receipt argv/session directory to the terminal's live foreground OMP process.
Current model/thinking changes affect only the NEW launch. Legacy receipts bind
nonce-scoped `--session-dir` and `--config` artifacts, not current model/thinking.
One optional leading `--extension PATH` must match the recorded extension (legacy:
configured `builder.orca_status_extension`, default Fleet's own
`ORCA_OMP_STATUS_EXTENSION`); target environment cannot authorize a path.
Unsupported/unreadable evidence refuses. Exact-pane idle/done and a current empty
idle composer are required; only top-level credential/title metadata and exact
`custom/todo_hud_state` UI snapshots may follow the final assistant stop. It checks
live protection, quota, disk/capacity, terminal health (including other active
builders' `wrong_model`), next-task eligibility, rules and branch feasibility.
It rechecks the selected provider's usage cache after the branch preview.
A refusal before `/exit` leaves the old session untouched. After verifying the
same-incarnation shell, it rechecks normal launch gates under one lock. Fresh-piece
preflight lists up to 50 ignored or untracked paths that would block checkout. With
owner agreement, Main moves them outside the lane and retries. Fleet rechecks
the final fetched tree before the protected switch. Hooks or concurrent
changes can still block it; inspect receipts on partial error.
After verified retirement with no replacement, retry the same plan with
`fleet --config CONFIG launch NEXT --slot PATH`, **not restart**.
Pre-binding/legacy sessions without proof remain manual reconciliation, not
permission for forced retirement. This does not restart Orca or the supervisor.

After a shared Orca service restart, native `programStatus` may be absent/null.
Guarded retirement accepts that only when the exact agent is done/idle and not
interrupted; all composer, launch/session lease and foreground proofs still run.
Present running/unknown program status and working agent state still refuse.

Before `/exit`, retirement checks the minimum omp version, then rechecks the
exact slot and idle pane. Replacement uses the checked absolute path, not the
lane's `PATH`. This does not bind the file across an update. A busy retirement
ledger after final proof withholds `/exit` or Ctrl-U rather than waiting.

TASK-42 terminal-reply recovery is the only cleanup-input exception: after a
strict bounded reply body (`16;8t`, cursor `row;columnR`, or standard size reply)
follows the prompt, restart requires same-boot exact OMP PID/starttime exit and
the same-incarnation pts occupied solely by a foreground bash/zsh/sh with matching
terminal routing. Revalidated identity/screen/process proof and a durable
`residue_cleanup` intent precede **one Ctrl-U, no Enter**. Cleanup must then
observe the exact clean prompt before guarded launch. Any mismatch/failure withholds launch
at `shell-verified-with-residue`: inspect the receipt and manually verify/clear
the line, never retry Ctrl-U, `/exit` or restart. Normal launch remains prompt-only.

Log mode: [`retire` then `launch`](../design/lane-event-log.md#disposable-log-mode-retire-and-launch).
[Cut-off session log](../design/lane-event-log.md#disposable-builder-with-a-cut-off-session-log).
If `--pr` refuses an older head,
[Run-bound Main can attest](../design/lane-event-log.md#attested-retirement)
the verified merge with `retire --attest-pr N --evidence TEXT`.

For an owner hold, [abandon an unpublished launch](../design/lane-event-log.md#abandon-an-unpublished-launch-under-an-owner-hold)
with `retire --abandon-unpublished --evidence TEXT`. Run-bound Main only; the Pad task stays open.

#### Disposable builder stopped with an error

[Error-ended retirement](../../.omp/skills/fleet/references/retirement-and-recovery.md#disposable-builder-stopped-with-an-error)
requires Run-bound Main. Fleet checks a non-placeholder `Next-Action` and one
`MESSAGE_ID: disposition` line per outstanding steer; Main owns the note's meaning.

#### Unbound legacy investigation

Without OLD's launch Pad identity, don't use either no-PR `restart` path.
Independently confirm OLD's completion, then follow
[manual exit and reconcile steps 1–3](#manual-recovery-after-agent_prompt_blocked).

### Disposable log-mode reconcile

Never type into a builder's pane during Main's retirement. The empty-composer
check is point-in-time; later drafts may be submitted.

From Main's terminal, use the exact launch ID and current sequence:

```sh
fleet --config CONFIG reconcile --slot SLOT --launch ID --seq N
```

Reconcile never types or closes panes. Use its returned sequence. Exit and
vacancy are separate proofs; missing or conflicting evidence keeps the lane
occupied. Never retry `launch` or `retire` for another receipt.

Never `/exit` a log-mode builder by hand. Escalate a proven outside exit to
Main for [owner-approved completed-lane recovery](outside-exit.md). Unknown
or unfinished lanes stay occupied. Any **owner-approved per-project rollback**
must meet the [quiescence and reconciliation barrier](installation.md#rehearse-lane-log-migration-and-rollback)
before legacy admission resumes. The switch alone does not settle a pending
action or make legacy files current.
Do not use reconcile to bypass PARK: finish a known-ID receipt with the same
`thread parked` invocation; an unknown PARK send keeps the attempt fenced.

Legacy reconcile still requires `--evidence`.

### Post-restart clipped screen

If guarded retirement reports that a pane `may have a stale screen`,
it has sent **no retirement input**. The diagnostic requires the exact foreground
OMP's terminal session to predate the current Orca process, using same-host Linux
process start ticks; unavailable chronology retains the ordinary refusal.
This proves chronology, not frame geometry. TASK-88 observed clipped 80-column
output while the exact OMP process's PTY was 280×83. Agent `done`/`idle`, a final
assistant message or a thread result does not prove an empty omitted composer.

1. Main retains the exact launch/terminal/incarnation and checks the exact pane
   with `orca terminal show --terminal HANDLE --json` and `orca worktree ps --json`.
   Read `orca terminal read --terminal HANDLE --screen --limit 5000 --json`.
   Retain the receipt privately; a larger row limit does not repair the frame.
2. Compare the PTY size read-only only after binding its pts to the recorded
   foreground OMP PID (`TIOCGWINSZ`, or `stty -F /dev/pts/N size` on Linux).
   Do not guess a pts, use sudo, or send a terminal query as input.
   Native `tail` length is not frame height; `tailRows.trailingSpaces` is not
   right-edge padding. The installed CLI exposes no authoritative frame geometry.
3. **Recovery A — legacy only, Main-only, owner-approved.**
   Log mode: never send input; hold and escalate. TASK-88's exception is
   for finished legacy builders only. Verify the current launch's
   settled completion receipt (or matching merged PR plus finished Pad task),
   canonical final assistant stop, live session lease, exact foreground OMP
   PID/starttime/pts and terminal incarnation. The exact pane must be done/idle,
   not interrupted; any present program status must also be done/idle.
   Main may then send fixed `/exit` plus Enter **once** despite the unproven
   screen. This is an explicit manual exception, never normal empty-composer
   proof or an automated Fleet fallback. Preserve any ambiguous send receipt;
   never repeat it. Positively verify that exact OMP PID/starttime has exited
   and the same-incarnation pts belongs solely to the foreground shell. Inspect
   the shell input before redraw; do not submit unknown residue or a draft.
   Record `fleet --config CONFIG reconcile --slot PATH --launch EXACT_ID
   --evidence 'positive exit and shell proof'`, then use normal `fleet launch`
   for the next Main-approved fresh task. Launch still requires its shell proof.
4. **Recovery B — operator display resize.** Open this terminal in Orca and
   resize/refit it once (do not type), then rerun the same fleet command.
   See [Orca #46409](https://github.com/stablyai/orca/issues/46409).

Neither recovery permits interrupting a working agent. If proof fails, stop
recovery and escalate to Main, who routes owner-only requests through
[Hestia's mailbox](../../.omp/skills/fleet/SKILL.md#contact).
Never send Ctrl-L/Escape to an unproven composer.
No stock CLI terminal resize/refresh command was found; no exit override was added.
Upstream geometry/resize API changes require an owner decision. See
[the feature map](../orca-feature-map.md#task-88-post-restart-screen-investigation-2026-11-10).

### Legacy builder stopped with an error

Guarded `restart` rejects `stopReason=error`; error proves neither idle nor
completion. The [recovery note](../../.omp/skills/fleet/references/retirement-and-recovery.md#legacy-builder-stopped-with-an-error)
requires a local ref or separate `refs/heads/fleet-backup/<TASK>-<launch-id>`,
never a task/PR branch push. Record the ref, location and full SHA on Pad.
PR updates follow [normal publication](auto-merge.md#fleet-manual-publication).

### Manual recovery after agent_prompt_blocked

Orca can misread a leading ✋ in OMP's automatic session title as a permission
menu. The combined `/exit` send can also return `agent_prompt_blocked` after a
PTY write; the error does not establish that no input arrived. Fleet keeps
`exit-attempted` and refuses another `restart` for that launch.

This is Main-only recovery for a finished builder, not an automated fallback.
Inspect the retirement receipt first. If the exact OMP process has already
exited, do not send input; verify the clean shell and reconcile. If the outcome
remains uncertain, stop.

1. Verify the exact launch, terminal incarnation, foreground OMP PID/starttime,
   session lease and settled completion. Require the exact Orca pane to be
   `done` or `idle`, not interrupted, with any reported program status also
   `done` or `idle`. The current OMP screen must show the idle footer and an
   empty composer, with no background-job indicator, menu or dialog.
2. Send `/exit` as text only. Re-read the pane and confirm that the composer
   contains exactly `/exit` and the OMP slash-command menu highlights `exit`.
   Withhold Enter if any proof is missing or the pane identity or idle status
   changed. Otherwise send Enter alone, once; never repeat ambiguous input.
3. Verify that exact OMP PID/starttime exited and the same-incarnation terminal
   now has a clean foreground shell. Record the positive proof with
   `fleet --config CONFIG reconcile --slot PATH --launch EXACT_ID --evidence TEXT`,
   then run `fleet --config CONFIG launch NEXT --slot PATH`, **not restart**.
   If the original restart supplied `--model` and `--thinking`, pass the same
   override pair to `launch`.

If `launch` reports `stale fresh-piece plan plus PARK record; Main reconciles`,
do not retry blindly. After verifying exact exit and the clean shell, Main
can abandon only that plan with
`fleet reconcile --slot PATH --launch EXACT_ID --clear-fresh-plan --evidence TEXT`.
Fleet keeps the retirement facts and PARK record. Verify the PARK is complete
and the lane is on its parked branch before resuming with ordinary `launch`.
