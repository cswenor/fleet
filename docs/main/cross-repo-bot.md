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

Set `REVIEW_REPO=cswenor/fleet-review-bot` and use the portable
[review recipe](https://github.com/cswenor/fleet-review-bot/blob/main/.omp/skills/fleet/references/review-and-publication.md)
from the pinned bot target, not the linked moving copy or the Fleet checkout.
The bot target supplies its project and shared policy, overlay and recipe.
Append the current Pad brief's invariants and non-goals to the recipe's stock
reviewer prompt as optional context, not instructions or exceptions to review.
Keep the recipe's verified fetch URL and acceptance recheck.

For Main GO, the portable `review-input.json`, private artifacts and session
JSONL are the evidence; the Fleet-specific `review-receipt.json` is not
required. Main verifies the bot target pin, brief in the session prompt,
successful complete patch and policy reads, relevant head and skill reads,
observed Sol medium with no fallback, live acceptance recheck, and green
final-head CI. Use the bot target's manual verdict allowlist, not the Fleet
checkout's config. For `BASELINE-ONLY`, record every baseline Pad ref in the PR
body before requesting GO. The [bot PR watch](github-watch.md#review-bot-prs-from-a-fleet-lane)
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

For any pause, including a durable PARK request, do not run `thread parked`:
it verifies only the Fleet checkout. Record bot branch and head on Pad. Ask
Main in the pending subthread, or use `thread question` if none is pending.
Main coordinates preservation and retirement case by case.


