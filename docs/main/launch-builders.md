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

Only for Main-briefed manual log-mode tasks in `github.com/cswenor/fleet-review-bot`
(TASK-382). Main verifies `gh` repo/check access and links this exception in the
Pad brief. For that task, this procedure overrides generic launch-prompt
instructions for branch publication, watching, PR reports and completion.

Open the normal Fleet task thread from the prepared Fleet lane. Leave its
branch, files and remotes intact; keep its private Fleet config for task-thread
commands. Use a task-owned private directory **outside** the lane and any
shared checkout. Git config that redirects pushes or publishes extra refs
(`pushInsteadOf`, `insteadOf`, `push.followTags`, remote groups) is out of contract
in both checkouts. For new work, use a full standalone clone and task branch:

```sh
clone_dir=$(mktemp -d /tmp/fleet-bot.XXXXXXXX) &&
  git clone https://github.com/cswenor/fleet-review-bot.git "$clone_dir" &&
  git -C "$clone_dir" switch -c task-N-short-title origin/main
```

For resumed work, fetch the recorded bot branch into a private clone and verify
its recorded head. Do not create a linked Git worktree or an Orca slot.
Publish from the bot clone, targeting the bot repo's `main`. Use the
[bot PR watch](github-watch.md#review-bot-prs-from-a-fleet-lane).

Use the [independent review evidence rules](independent-review.md#independent-review).
Pin and read the bot repo's `main` for target policy (including `.omp/AGENTS.md`);
review its merge-base-to-exact-PR-head patch and source, not Fleet's. When bot
`main` does not ship the tooling, adapt the linked recipe in the bot clone:
set `REVIEW_REPO=cswenor/fleet-review-bot`; resolve and verify the live bot
PR and pins as usual. Source the recipe, overlay and receipt writer from one
fetched Fleet `main` SHA in the Fleet checkout. Record that SHA separately
instead of comparing the recipe blob to a nonexistent bot file. Build the
policy bundle only from the bot target's committed policy files; keep the
bot target, diff and source pins in the receipt. Main verifies both pins,
full review coverage, actual model/thinking and final-head CI.

Use `thread question` with the full bot PR URL, head and evidence, not a Fleet
typed PR report. Require exact-head Main GO replying to **this launch's**
question, identifying the bot PR, target SHA and review session. Immediately
before merging, check URL, `baseRef.name == main`, `baseRef.target.oid` and
`headRefOid` together against GO. Merge with explicit bot `--repo` and
`--match-head-commit`. No Fleet auto-merge or rollout.

Before marking Pad done or settling, the builder verifies `MERGED`, URL, `main`,
head, merge SHA, and `launch < GO < mergedAt` against this launch's recorded
question and GO. Record those facts, review and CI on Pad and settle
`thread result` with this standalone line:

```text
No-PR: published in cswenor/fleet-review-bot#N merge MERGE_SHA GO MSG_ID
```

`No-PR` means no Fleet PR. Use the no-PR handoff boundary for `thread ready`
or `thread needs-next`, without `--pr`, and stop. Main repeats the same checks
using `gh pr view` and the current attempt's recorded question and GO before
accepting completion or running `fleet --config CONFIG retire --slot SLOT --launch ID`
without `--pr`. All usual retirement proofs still apply.

For PARK, in each checkout verify `origin` fetch and sole push URLs
(`git remote get-url --push --all origin`) name its canonical GitHub.com repo.
Push only its current branch, without force:
`git push --no-follow-tags origin HEAD:refs/heads/"$(git branch --show-current)"`.
Verify the bot branch with
`git ls-remote https://github.com/cswenor/fleet-review-bot "refs/heads/$BOT_BRANCH"`;
require its SHA to equal the pushed bot head. Put that ref/SHA, any PR and next
action in the Pad resume note. `thread parked` checks only Fleet's unchanged
branch. No Fleet PR or no-PR settlement for unfinished work.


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
The supervisor's once-per-launch `Lane free: … needs next task` question covers
settled, positively idle OMP/shell lanes with the same merge, park or validated
no-PR proof and no report. Neither path requires a next-ref handoff; the
supervisor question replaces generic idle/missing-ready relays for proven lanes.
Blocked/stalled/unknown observations retain their existing health treatment.
Neither path dispatches or authorizes a fresh launch.

For a disposable `lane_log: log` probe, see the
[log-mode thread commands](task-threads.md#builder-task-threads). Pass `--pr N`
to `ready` or `needs-next` for merged work; these commands do not launch a
successor.

Fresh independent read-only unadvised Sol medium reviewer is gate one for every
PR; record reviewer/session/final-head findings. Fleet has no review bot: final
head GitHub CI is gate two. Builder fixes task-caused failures and self-merges
only green+reviewed small PRs. Keep reusable lanes after merge; retire session,
not slot. Update Pad result and roadmap evidence when acceptance is actually met.
