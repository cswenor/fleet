# Review Bot tasks from a Fleet lane

Only for Main-briefed manual log-mode tasks in `github.com/cswenor/fleet-review-bot`
(TASK-382). Main verifies `gh` repo/check access and links this exception in the
Pad brief. For that task, this procedure overrides generic launch-prompt
instructions for branch publication, watching, PR reports, completion and PARK.

Open the normal Fleet task thread from the prepared Fleet lane. Leave its
branch, files and remotes intact; keep its private Fleet config for task-thread
commands. Use a task-owned private directory **outside** the lane and any
shared checkout. Use ordinary full clones without sparse checkout, submodules
or index flags. Git config that redirects pushes or publishes extra refs
(`pushInsteadOf`, `insteadOf`, `push.followTags`, remote groups) is out of contract
in both checkouts. For new work:

```sh
clone_dir=$(mktemp -d /tmp/fleet-bot.XXXXXXXX) &&
  git clone https://github.com/cswenor/fleet-review-bot.git "$clone_dir" &&
  git -C "$clone_dir" switch -c task-N-short-title origin/main
```

For resumed work, fetch the recorded bot branch into a private clone and verify
its recorded head. Do not create a linked Git worktree or an Orca slot.
Publish from the bot clone, targeting the bot repo's `main`. Use the
[bot PR watch](github-watch.md#review-bot-prs-from-a-fleet-lane).

Set `REVIEW_REPO=cswenor/fleet-review-bot`, `REVIEW_TARGET_BRANCH=main`, and
use the [portable review procedure](https://github.com/cswenor/fleet-review-bot/blob/main/.omp/skills/fleet/references/review-and-publication.md)
from the **pinned bot target**, not the Fleet checkout or the moving link.
Once that target adopts the fixed tools, run its `run-review.sh` with the
current brief context, and have Main run its `check-review.sh` on the same
directory. Hand-run reviews no longer qualify after adoption.
Until then, follow the older procedure on the pinned bot target, including
the verified fetch URL and live acceptance recheck. Keep the optional brief
context inside the stock prompt; capture the recipe's status immediately after
the block, in Bash without `errexit`, before any other command:

```bash
review_status=$?
if [[ -n ${REVIEW_DIR:-} ]]; then
  printf '%s\n' "$review_status" > "$REVIEW_DIR/reviewer-exit" || exit 1
fi
exit "$review_status"
```

For the older procedure, require the exact `0` line in `reviewer-exit` and
the private `review-input.json` and session JSONL from that same directory.
Main verifies the current brief, full patch/policy coverage, relevant tree
and applicable skill reads, Sol medium without fallback, the live PR/target
and final-head green CI. No Fleet-specific `review-receipt.json` is required.
If Main changes the brief, obtain a fresh review even if the head is unchanged.
Use the bot target's manual verdict allowlist, not the Fleet checkout's config.
For `BASELINE-ONLY`, record every baseline Pad ref in the PR body before
requesting GO. The [bot PR watch](github-watch.md#review-bot-prs-from-a-fleet-lane)
still applies in place of `fleet watch-pr`.

Use `thread question` with the full bot PR URL, head and evidence, not a Fleet
typed PR report. Require exact-head Main GO replying to **this launch's**
question, identifying the bot PR, `main`, target SHA, head and review session.
Use the bot target's
[guarded manual merge](https://github.com/cswenor/fleet-review-bot/blob/main/.omp/skills/fleet/references/manual-publication.md)
with the inputs from GO. Run its live URL/base/head guard and synchronous
head-conditioned squash merge together. The base preflight is not atomic
(TASK-353).

Before marking Pad done or settling, the builder verifies `MERGED`, URL, `main`,
head, merge SHA, and `launch < GO < mergedAt` against this launch's recorded
question and GO. Read the merge commit from the bot repository: it must have
exactly one parent, equal to the GO base SHA. On mismatch, reconcile with Main,
never settle.
Record the evidence, review and CI on Pad. If the brief includes a dependent
Fleet PR, keep the thread open until that PR finishes under Fleet's normal
publication and completion rules. For bot-only work, settle `thread result`
with this standalone line:

```text
No-PR: published in cswenor/fleet-review-bot#N merge MERGE_SHA GO MSG_ID
```

`No-PR` means no Fleet PR. Use the no-PR handoff boundary for `thread ready`
or `thread needs-next`, without `--pr`, and stop. Main repeats the same checks
using `gh pr view` and the current attempt's recorded question and GO before
accepting completion or running `fleet --config CONFIG retire --slot SLOT --launch ID`
without `--pr`. All usual retirement proofs still apply.

For a Main-approved pause or durable PARK request, finish the current step,
commit and push bot WIP, and hand off PR watch coverage to Main before stopping.
Resolve any pending decision first. Write a new Pad comment on the active task
at least 60 seconds after launch. Use these two lines plus the PR URL, review
and CI state, pending gates, and concrete resume instructions:

```text
TASK-N resume: Next-Action: Verify the preserved bot branch and resume review
GitHub WIP: cswenor/fleet-review-bot task-N-short-title FULL_SHA
```

Use the actual task ref, branch and full pushed SHA. In manual log mode, run
this as the last builder action, then end the turn:

```sh
fleet --config CONFIG thread parked TASK-N --resume-note COMMENT_ID --repo-checkout "$clone_dir"
```

Fleet checks the exact task branch and clean tracked files in the lane, and
checks the private clone's branch, origin, clean tracked files, and HEAD against
the Pad note and GitHub.com ref. Only bot WIP needs to be pushed for this form.
Neither checkout is changed; the receipt lists their untracked files separately.
Both log-mode and legacy ordinary PARK refuse any note containing the reserved
text `GitHub WIP`, regardless of case or position. Only manual log mode supports
the flag. Use the marker only on the one exact tuple line above; a missing,
malformed or repeated declaration refuses cross-repo PARK.
Do not settle a new result first. For an already settled pause without a `No-PR:`
marker, the same command preserves the recorded result; a pending decision
or next report blocks PARK. Retry a known delivery only with the same note
and checkout; reconcile an ambiguous send instead of sending again.

After the fold is `PARKED`, Main uses guarded `fleet retire --slot SLOT
--launch EXACT_ID` without `--pr`. Once the slot is `FREE`, Main can run
`fleet launch TASK-N --slot SLOT --resume-parked` to resume on the same Fleet
branch. This does not touch the bot checkout. Verify the bot branch and head in
the resume note and re-arm the same PR watch; no publication gate carries over.


