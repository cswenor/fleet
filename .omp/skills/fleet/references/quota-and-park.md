# Quota, PARK and saved resets

Unknown/stale usage withholds new starts and **never** authorizes PARK/kill/retry.
Known reserve may cooperatively request PARK of one lowest-priority lane; Fleet
never injects exit/interrupt/kill. On durable PARK, finish the current step,
commit/push WIP, write a concrete Pad resume comment, then make
`fleet --config CONFIG thread parked REF --resume-note COMMENT_ID` the last lane
action. It verifies clean tracked files and HEAD equal to the actual origin branch
head. Non-ignored untracked files are preserved regardless of age and listed
(up to 50 relative paths plus total count); launch still refuses tracked dirt.
It records park completion and settles the attempt without a merged PR. In
disposable `lane_log: log` projects, post `REF resume: <concrete next step>` on
the current Pad task at least 60 seconds after launch. Use that comment's ID.
The lane builder is the task branch's sole writer through PARK. Do not edit
the checkout or run Git during PARK. A parked probe stays occupied pending
log-mode reconciliation; do not use the legacy recovery commands.

Then end the turn with a final message and do nothing else: no further tool calls,
no background jobs, and never a job that waits on your own terminal/idle state or
sends input to your own terminal. No next task or FRESH-READY.
In **legacy** mode, Main (or the owner) can use guarded `fleet restart` for a
fresh same-ref resume or different-ref reassignment, or manual idle-proof
`/exit` + `fleet reconcile`. Main verifies exit and confirms a **fresh** resume.
Timeout is escalation, not stop permission. Saved resets are never auto-spent;
owner approval must be durably recorded **before** a separate manual spend.
Main's cost authority is not budget or reset permission. Do not invoke a reset
command merely to refresh usage.

Builder/reviewer overlays disable the current reset switches and retain both
legacy `autoRedeem: 'no'` pins. A current CLI omitting a legacy key does not prove a
running session is safe: older binaries can still honor it. On Linux, run
`readlink /proc/<pid>/exe` for each long-running omp session. A `(deleted)` suffix
means it is still running a replaced binary; coordinate a safe restart after
checking both effective and raw settings as in [onboarding](onboarding.md), step 5. Neither
upgrading the binary nor editing config proves a running session reloaded it.
