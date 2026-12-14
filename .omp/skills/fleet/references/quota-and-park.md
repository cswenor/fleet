# Quota, PARK and saved resets

Unknown/stale usage withholds new starts and **never** authorizes PARK/kill/retry.
Known reserve may cooperatively request PARK of one lowest-priority lane; Fleet
never injects exit/interrupt/kill. On durable PARK, finish the current step,
commit/push WIP, write a concrete Pad resume comment, then make
`fleet --config CONFIG thread parked REF --resume-note COMMENT_ID` the last lane
action. In legacy mode, PARK verifies clean tracked files and HEAD against the
actual origin branch and lists up to 50 preserved untracked paths plus the total.
Without an override, PARK checks the canonical attempt branch in legacy mode
or the journaled launch branch in log mode. If work moved, use a branch named
`task-n-<suffix>` for the same task (e.g. `task-123-moved`). Push it, ensure
`refs/remotes/origin/NAME` matches `HEAD`, and name both in the
Pad resume note. Add `--resume-branch NAME` to `thread parked`. Fleet checks
both the tracking ref and the live pushed head and records the branch and
exact SHA. A retry must use the same flag value. Main can pass the pair
explicitly to [`launch`](https://github.com/cswenor/fleet/blob/main/docs/main/launch-builders.md#brief-and-launch-builders)
once the task and lane are eligible; a note alone does not select a checkout.
PARK records completion and settles the attempt without a merged PR. PARKED
attempts cannot send FRESH-READY.
Then end the turn with a final message and do nothing else: no further tool calls,
no background jobs, and never a job that waits on your own terminal/idle state or
sends input to your own terminal. Main (or the owner) retires the idle session via
the documented retirement path (`fleet restart` for eligible finished work, or
manual idle-proof `/exit` + `fleet reconcile`; both legacy-only for PARK).
No next task or FRESH-READY. After positive exit, Main confirms a **fresh**
session for resume on the parked branch or reassignment.

## Disposable log-mode PARK

Use the same `thread parked` command with the exact Pad comment ID. The first
line must be `TASK-123 resume: Next-Action: rerun the focused checks`, using the
current ref and a concrete action. Write it at least 60 seconds after accepted
dispatch. Do not edit the note, change the checkout, or let another writer push
the branch during PARK. Log mode verifies HEAD against the exact pushed branch
in the recorded GitHub.com repository, even with `--resume-branch`. Untracked
files stay in place. The receipt gives the total and lists up to 50 paths,
with fewer when long or escaped names exceed the report budget. Submodules,
sparse checkouts and index flags that hide tracked edits are refused.

A known native message ID can complete the same Pad receipt without a resend.
If delivery is unknown, reconcile native history with Main; never send again.
Main checks the fold; the native status alone is not proof of completion.
A completed `PARKED` fold remains occupied until Main retires the idle lane:
`fleet --config CONFIG retire --slot SLOT --launch EXACT_ID` (no `--pr`).
After `FREE`, Main can separately launch a different eligible ref into that
slot. Once it is accepted, the former ref returns to ordinary admission. An
explicit branch and SHA select a checkout, not a vacant lane or an eligible task.
Do not use legacy restart or reconcile, log-mode ready,
or log-mode needs-next to release it.

## Reserve and reset approvals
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
