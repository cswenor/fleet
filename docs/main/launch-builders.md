# Brief, launch and hand off builders

## Brief and launch builders

Run `fleet --config ~/.config/fleet/fleet.yml next --json` for a read-only
Main-confirmed proposal. Owner decided **no automatic starts** on TASK-12.
The query uses workspace-schema not-started tasks under their nearest active PLAN,
incoming blockers in schema terminal states, then Pad priority and oldest
creation time. [Slot eligibility](../../README.md#main-confirmed-ready-queue)
uses verified free shells in legacy mode and vacant imported lanes in log mode.
The query lists task, dependency, lane and admission exclusions.
Pad `project ready` currently returns in-progress work instead of the open queue.
Main applies scope/budget/not-before constraints (including prose-only dates),
chooses the task, and writes its durable brief/comment before explicit launch.
The proposal reserves nothing. `launch` rechecks eligibility, duplicates and
admission under its lock; `restart` retains its separate retirement requirements.
Unresolved receipts withhold the entire slot, including different-task launches.
Use exactly one private Fleet config per repository; reconcile unresolved
launches before removing their slots from it.
Use exact shell/incarnation evidence or `restart`'s durable shell verification.
For positively observed manual retirement, Main may run
`fleet reconcile --slot PATH --launch EXACT_ID --evidence 'non-secret exit proof'`
from its configured terminal; live/unknown/incomplete health refuses. For an
[unresolved legacy dispatch](../../README.md#main-confirmed-ready-queue), use the reported
dispatch ID only after verifying the dispatch cannot take effect. Reconcile
records evidence; it never infers exit from missing terminals or stops processes.

```text
Pad-Ref: TASK-N
Goal / Why (optional): outcome, motivation, and where to exercise judgment.
Target: exact fleet files/surface; non-goals.
Change: concrete desired behavior, API and policy.
Constraints: invariants, no secrets, no extra worktrees/stash, no Project Alpha edits.
Traps (optional): known false leads or assumptions to check.
Ownership: one configured lane, task branch, no competing writers.
Observable acceptance: real CLI/service/browser scenario, failure boundaries,
independent read-only unadvised Sol review then final-head green CI, small PR.
```

Check slot state and preserve user work. Same-ref recovery (last launch ref or
current task-branch ref matches) keeps the exact branch and committed/unpushed WIP,
without fetch or switch, except for a [published next piece](retire-builders.md#guarded-retirement).
Tracked/staged changes withhold launch. Untracked user
files are preserved, listed (first 50 paths plus total count) in the launch receipt
and protected by a fixed builder-prompt instruction. Conflicting checkouts refuse.
Use a full, nonsparse Git clone for each lane. The effective `origin` fetch
URL (`git remote get-url origin`) must name the configured GitHub.com
repository. Do not define a fetch group named `origin` (`remotes.origin`):
Git can select that group instead of the remote when Fleet fetches.
Before ordinary different-ref preparation, check `git config --get-all remote.origin.fetch`.
The refspecs must map `refs/heads/main` to `refs/remotes/origin/main`, with no
negative refspec excluding `main`. The default clone mapping
`+refs/heads/*:refs/remotes/origin/*` covers it. Otherwise a successful fetch
can leave `origin/main` stale and Fleet can create a task branch from it.
Correct the lane's mapping before launch, when no Fleet command is running.
These are operator requirements, not launcher checks.
Different-ref launch fetches origin, refuses detached or unpushed work, and prepares
`task-<n>-<title-slug>` from `origin/main` (or reuses
a pushed unmerged exact task branch). Merged names are preserved with numeric
suffixes for new pieces. No stash/reset/clean. Branch, prompt and launch receipt
agree before builder input. Keep OLD's branch intact until restart verifies exit.
Do not run Git commands or edit files in a lane worktree while `fleet launch`,
`fleet restart`, or `fleet retire` runs. Violations are out of contract and
classified as FOLLOW-UP in review.

During those commands, keep the lane's remotes and other shared Git
configuration unchanged from every checkout.
For a finished idle builder, prefer [guarded `fleet restart`](retire-builders.md#guarded-retirement) over manual
`/exit`: it verifies publication, exact session binding and idle evidence before
one exit, then verifies the shell before fresh launch. Unknown/working/dialog
states refuse, including stale working screens; never inject Esc or /exit into
a live builder. No third lane or stash. At most two active builders.

Before writing a Pad handoff or PARK resume note, reconcile `git status`, live
jobs and actual exit codes. For a merge-based same-ref restart, use
`TASK-N handoff: Next-Action: Add the resume regression test` on line one, with
the actual finished ref and next action. Put the reconciled facts below it.
Add short **Choices**,
**Spec corrections**, and **Release follow-through** bullets when applicable.
The next builder verifies current state before acting on the note.

```sh
fleet --config ~/.config/fleet/fleet.yml launch TASK-N --slot /home/dev/orca/workspaces/fleet/fleet-lane2
fleet --config ~/.config/fleet/fleet.yml restart TASK-N --slot /home/dev/orca/workspaces/fleet/fleet-lane2 --finished-ref TASK-OLD
```
For an **unfinished session of the same task**, use Main-only `relaunch`, not
`restart` with an unrelated `--finished-ref`. If the turn is running, first stop
it through the sanctioned command, then wait for its positively idle, empty
composer:

```sh
fleet --config ~/.config/fleet/fleet.yml thread stop TASK-N --reason "replace unfinished session"
fleet --config ~/.config/fleet/fleet.yml relaunch TASK-N --slot /path/to/configured/lane --reason "why this session is being replaced"
```

Relaunch keeps the current task branch and committed/unpushed WIP. It requires
the slot's exact current ref and either a final assistant stop or a completed
`thread stop` journal matching the now-idle session/process. It never interrupts
or bypasses foreground/session/identity proof. No merged PR or handoff is needed:
Main's nonempty reason authorizes replacement, recorded on Pad before exit and
in the retirement receipt with old launch/session/model/thinking, new selected
model/thinking/source, branch and time. The old attempt settles after
verified retirement. This path does not mark the Pad task done.

Tracked/staged changes refuse before retirement and list their paths.
`--keep-uncommitted` explicitly preserves them and identifies that previous-session
WIP in the fresh builder prompt; untracked user files remain listed and untouched.
Preflight runs before exit; the slot lease spans retirement and launch.
After partial failure, inspect retirement and launch-preparation receipts and
the explicit recovery line; never repeat retirement or blindly launch. If
tracked WIP was preserved, normal `launch` still refuses dirt: coordinate recovery
without discarding or stashing it. Paired `--model`/`--thinking` flags use the
same one-shot allowlist and nearest-PLAN precedence as launch/restart.


### Review Bot tasks from a Fleet lane

Follow the [cross-repo bot runbook](cross-repo-bot.md) for Main-briefed
manual log-mode work in Fleet Review Bot.

