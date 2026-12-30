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
Include the [owner-contact rule](../../.omp/skills/fleet/SKILL.md#contact) in every
builder brief. The proposal reserves nothing. `launch` rechecks eligibility, duplicates and
admission under its lock. If the nearest Pad PLAN changed after model selection,
launch withholds builder input; retry to select the new plan's model and quota
provider. This also applies to the launch after a guarded `restart`; if the old
session has already exited, recover with `fleet launch`, not another restart.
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

On reuse of a ready shell, Fleet can recover lost input acceptance from one
read-only Orca receipt lookup. The receipt must name the same terminal and
process incarnation; it does not prove a builder turn started. Missing or
inconclusive receipts still require reconciliation. Fleet never reissues the
send. Terminal creation is unchanged.

Use the [Fleet brief template](../../.omp/skills/fleet/SKILL.md#brief-propose-launch).
For Fleet, name the exact files and invariants, keep Project Alpha out of
scope, and require a real CLI/service/browser scenario, independent unadvised
Sol review and final-head green CI. Decide any
[cross-subsystem split or material growth](../../.omp/skills/fleet/references/builder-threads.md#keep-the-brief-bounded)
in the task thread before the builder expands the change.

A task ref in the checkout's name does not authorize log-mode recovery. Use
[recorded PARK resume or merged continuation](../design/lane-event-log.md#disposable-log-mode-retire-and-launch).
Historical same-ref recovery preserves the branch and committed WIP without
fetching or switching; [legacy PARK recovery](retire-builders.md#guarded-retirement)
requires the receipt branch. Tracked/staged changes withhold launch. Fleet
preserves untracked files, lists the first 50 and total count in the receipt,
and protects them in the builder prompt. Branch switches refuse conflicting
local entries and occupied submodule paths in either branch. Move the reported
path aside without discarding it and retry.
Fleet fails closed: use the configured linked worktree, not a clone with
`--separate-git-dir`. If tracked hardlinks obstruct a case-only rename, replace
the extra link with a separate file of identical contents and retry.
Ordinary checkout and no-switch recovery refuse inherited Git repository/index
overrides. No-switch recovery allows `core.worktree` only when it resolves to
the configured lane; ordinary checkout requires it unset. See
[checkout refusal and recovery](../ROADMAP.md#task-503-checkout-guard).
Git transport environment allowlist: `GIT_SSH_COMMAND`, `GIT_SSH`, `GIT_SSH_VARIANT`, `GIT_ASKPASS`, `SSH_ASKPASS`, `GIT_TERMINAL_PROMPT`.
Use a full, nonsparse clone. Ordinary log-mode launch requires one effective
`origin` push URL and a fetch URL naming the configured GitHub.com repository
(`https://github.com/` or `git@github.com:`). Do not set `remotes.origin`:
Git can fetch that group instead of the remote.
Before a different-ref launch, check `git config --get-all remote.origin.fetch`.
Map `refs/heads/main` to `refs/remotes/origin/main` without excluding `main`;
the default `+refs/heads/*:refs/remotes/origin/*` works. Otherwise a successful
fetch can leave `origin/main` stale. Correct the mapping before launch, with
no Fleet command running. Fleet does not enforce the refspec requirements.
Different-ref launch fetches origin, refuses detached or unpushed work and
prepares `task-<n>-<title-slug>` from `refs/remotes/origin/main`. Log-mode
launch checks origin directly, refusing published names even when not tracked
locally, checked out, or suffixed. It reuses unpublished branches only at
live `main`. Skip a merged name with a numeric suffix only if origin has
no head for it or still advertises the exact merged PR head. Launch from
a checked-out merged task branch refuses. Main reconciles the branch and
any PR; creating a local tracking branch is not recovery.

If launch refuses unpushed work or retirement notes local commits, check for
workflows that run on every push. Run the printed
`git -C SLOT push origin SHA:refs/heads/backup/BRANCH-SHA10`, then launch again.
Keep the backup off the task branch name. If no command is shown, verify the
lane's origin before backing up.

Ownership refusal precedes Fleet's checkout, branch creation and reservation.
`before_launch` still runs before branch preparation; fetch may refresh tracking
refs. No stash/reset/clean. The prompt and receipt name the prepared branch.
Do not run Git commands or edit files in a lane worktree while `fleet launch`,
`fleet restart`, or `fleet retire` runs. Violations are out of contract and
classified as FOLLOW-UP in review.

During those commands, keep the lane's remotes and other shared Git
configuration unchanged from every checkout. The origin check is a point-in-time
observation, not a reservation on GitHub. If a branch appears after selection,
reconcile before pushing; never force-push to take over the name.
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

If a task moved branches before PARK, use the
[log-mode launch branch](../../.omp/skills/fleet/references/quota-and-park.md#disposable-log-mode-park)
or, on a pinned legacy build, the
[canonical attempt branch](../../.omp/skills/fleet/references/quota-and-park.md#historical-legacy-park).
Name the intended resume branch and its verified pushed commit in the Pad
handoff. This does not override `fleet launch`. The next builder opens the task
thread on the prepared branch before any manual checkout, then verifies the
branch and commit named in the handoff. Carry the WIP onto the prepared branch
for ordinary PR completion. In log mode, the merge must be at least 60 seconds
after launch acceptance. The final head's committer timestamp must meet that
margin too, except for the exact head recorded by `--resume-parked`. Do not
amend that tested head to satisfy the timestamp check.
If a disposable log-mode PR [must merge from a different branch](../../.omp/skills/fleet/references/quota-and-park.md#after-the-lane-was-reused), plan
[Main-attested retirement](../design/lane-event-log.md#disposable-log-mode-retire-and-launch)
before switching; ordinary `ready --pr` and `needs-next --pr` cannot report
that merge. If attestation is unavailable, stop and resolve the checkout with
Main before switching. Admission rules are unchanged.

### Check live builder health before starting another lane

Immediately before `launch`, `restart` or `relaunch`, run
`fleet --config ~/.config/fleet/fleet.yml status` and check the existing live
builders for `wrong_model`. If present, withhold the start and verify the
flagged builder's current launch and observed provider. Resume only after fresh
health evidence resolves the mismatch. A passing proposal or quota check does not
clear the flag. Legacy `launch`, `restart` and `relaunch` also check it in their
admission snapshots. Neither check is atomic with dispatch or authorizes PARK or STOP.

Legacy launch (including the launch after a guarded restart) rechecks quota
report age after the final external observation, before recording dispatch
intent and sending builder input. An expired report withholds input. Passing
does not guarantee freshness at write time.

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

### Per-launch builder model selection (TASK-121)

`builder.model`, `resolved_model` and `thinking` remain project defaults.
Optional `builder.plan_models` maps a PLAN ref to `{model: provider/model,
thinking: level}`. Only the nearest PLAN ancestor applies; an unmapped nearer
PLAN uses defaults, never an outer mapping. Missing, unreadable or cyclic
ancestry refuses before terminal mutation.

`builder.allowed_models` maps fully resolved model IDs to lists of allowed
thinking levels. The default resolved-model/thinking pair is implicitly allowed.
Every plan/override pair must be allowed; aliases are supported only by the
existing default `builder.model`/`resolved_model` contract.

`launch`, `restart` and `relaunch` accept paired `--model provider/model --thinking level`.
Both are required for a one-shot override; precedence is override > nearest
PLAN mapping > default. Choices never rewrite config or carry into later
launches. Main approves the pair; this is not permission to change budgets.
Admission checks the selected provider, including restart preflight before exit.
Old-session identity remains pinned to its original receipt.
Ongoing supervision also collects each active receipt-bound provider's quota.
Mixed-provider snapshots add `quota_by_provider`; the existing `quota` field
still describes the default (or launch-selected) pool. Unknown alternate quota
does not block starts on a healthy selected pool. PARK ranks only builders bound
to known-exhausted pools; one unresolved PARK remains the global limit.

Receipts, launch prompt headers and launch output retain `model_description`,
`model_source` (`default`, `plan:PLAN-N`, `override`) and `plan_ref`.
FRESH-READY includes the next task's model/thinking and source as a proposal;
Main's later launch resolves again, without inheriting the finished launch's
override. Reviewer selection and publication gates are unchanged.


On withheld/error: inspect reasons, state and `~/.local/state/fleet/cswenor--fleet/last-launch.json`.
A saved receipt after partial failure forbids blind relaunch. Verify actual new
session model/thinking and first turn (screen/session events), not just argv or
input acceptance. Pick the next piece by plan priority, usually the same feature;
the same ref is allowed. Never switch to an unrelated task just to get a different
ref. FRESH-READY requires this session's NEXT piece merged after its launch and a
concrete next-piece handoff written after that merge; never an inherited boundary.
Investigation-only completion may instead use Pad done plus an exact-launch
settled result with a standalone `No-PR: reason` line (see [guarded retirement](retire-builders.md#guarded-retirement)).
After the primary `thread result` settles, the builder's last lane action is
`fleet --config CONFIG thread ready NEXT [--body TEXT]`, then end its turn with a
final message: no further tool calls or background jobs, never wait on its own
terminal/idle state or send input to its own terminal. Main (or the owner) retires
the idle session via the [documented retirement path](retire-builders.md#guarded-retirement). Never raw
`orca send` for FRESH-READY or decisions; use `thread question` for decisions.
Ordinary progress/PARK reports may still raw-send native `status`. Same-ref
readiness requires a concrete handoff strictly after the new merge or validated
no-PR settlement; Pad done alone is insufficient. Ready reports do not schedule
launches; Main confirms them.
FRESH-READY uses native `question`, waking the decision-filtered Main wait and
classifying as `builder_decision_request`. Reply in its native thread with the
launch ruling; the builder stops after sending and does not wait for the reply.

TASK-83 completion without a next ref uses `fleet --config CONFIG thread
needs-next REF` after primary settlement, then ends the turn. It sends one
`NEEDS-NEXT-REF` decision request per launch after proving a newer merged PR,
explicit pushed-WIP park completion, or [validated no-PR completion](retire-builders.md#guarded-retirement).
No next-ref handoff is needed. The supervisor no longer sends its lane-free
fallback. The request does not dispatch or authorize a fresh launch.

In log mode, pass `--pr N` to [`ready` or `needs-next`](task-threads.md#builder-task-threads)
for merged work. Main approves and launches [same-ref successors
explicitly](../design/lane-event-log.md#disposable-log-mode-retire-and-launch).

Fresh independent read-only unadvised Sol medium reviewer is gate one for every
PR; record reviewer/session/final-head findings. Fleet has no review bot: final
head GitHub CI is gate two. Builder fixes task-caused failures and self-merges
only green+reviewed small PRs. Keep reusable lanes after merge; retire session,
not slot. Update Pad result and roadmap evidence when acceptance is actually met.
