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

Use the [independent review evidence rules](independent-review.md#independent-review).
Pin bot `main` policy (including `.omp/AGENTS.md`), merge base and exact head.
Set `REVIEW_REPO=cswenor/fleet-review-bot`. Once the bot target adopts the
shared policy and recipe, use that target's pinned copies. Until then, adapt
the [pre-adoption Fleet manual recipe](https://github.com/cswenor/fleet/blob/870673e70c9b0dd757605dfec7b153da2aaac47b/docs/main/independent-review.md#run-the-pinned-recipe),
overlay and receipt writer from that same immutable Fleet SHA. Verify the
recipe against that tooling pin, not a missing bot runbook. The legacy recipe
carries the reviewer contract inline; build the project policy bundle only from
the bot target's committed policy. Record the tooling SHA separately from the
bot target SHA. Main verifies both pins, review coverage, observed Sol medium
and final-head CI.

Use `thread question` with the full bot PR URL, head and evidence, not a Fleet
typed PR report. Require exact-head Main GO replying to **this launch's**
question, identifying the bot PR, target SHA and review session. Immediately
before merging, check URL, `baseRef.name == main`, `baseRef.target.oid` and
`headRefOid` together against GO. Merge with explicit bot `--repo` and
`--squash --match-head-commit`. The base preflight is not atomic (TASK-353).

Before marking Pad done or settling, the builder verifies `MERGED`, URL, `main`,
head, merge SHA, and `launch < GO < mergedAt` against this launch's recorded
question and GO. Read the merge commit from the bot repository: it must have
exactly one parent, equal to the GO base SHA. On mismatch, reconcile with Main,
never settle.
Record the evidence, review and CI on Pad and settle
`thread result` with this standalone line:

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


