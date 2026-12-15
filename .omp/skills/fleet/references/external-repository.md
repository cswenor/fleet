# Publish a task in another repository

Use this route only from a log-mode lane configured for **manual publication**
when a task's GitHub.com PR targets a repository other than `config.repo` and
Main names the exception in the Pad brief **before launch**. An auto-merge
launch's generated policy overrides conflicting briefs; do not use this route
from that launch. Main records the external `OWNER/REPO`, authorized
target branch, the external repo's authorized publication procedure, and
completion evidence. Main verifies `gh` access to the external repo and its
checks. Link this route in the brief: it replaces the generated prompt's
configured-repo watch, PR reporting, completion and PARK steps for that PR
only. Publish only under the external repo's own procedure. Launch admission,
task ownership and the lane repo's publication policy are unchanged.

Fleet's [Review Bot runbook](https://github.com/cswenor/fleet/blob/main/docs/main/cross-repo-bot.md)
is a project-specific example, not publication authority for other repos.

## Open and watch

Open the normal task thread from the prepared Fleet lane. Keep the lane
checkout and remotes intact; use the same Fleet config and unbound terminal
for thread commands. Clone the verified external repository into a task-owned
private directory outside the lane and shared checkouts. Use a task branch
from the authorized target, or fetch and verify the recorded branch/head for
resumed work. No linked worktree, extra Orca slot or stash. Push and open the
PR from the external clone with the Pad ref and explicit target repo and branch.

`fleet watch-pr` resolves PR numbers in `config.repo`. Neither a matching
number nor that repo's App, snapshot or relays cover the external PR. Do not
repoint Fleet or borrow another project's credentials. Set `EXTERNAL_REPO` to
the brief's `OWNER/REPO` and `PR_NUMBER` to the external PR number:

```sh
GH_HOST=github.com gh pr checks "$PR_NUMBER" --repo "github.com/$EXTERNAL_REPO" --watch --fail-fast
GH_HOST=github.com gh pr view "$PR_NUMBER" --repo "github.com/$EXTERNAL_REPO" \
  --json url,state,headRefOid,baseRefName,baseRefOid,mergeStateStatus,reviewDecision,mergeCommit,mergedAt
```

Run the checks watch asynchronously with an outer timeout of at most 600
seconds. It watches CI, not PR state. Run `view` at each completion, including
timeout or error; match the URL, act on checks and changes to head, target,
conflicts or review state, and check Fleet steering and native inbox before
re-arming. `baseRefOid` is diagnostic, not proof of the live target tip or the
integration base. Wait 60 seconds inside the next bounded async segment before
re-arming to avoid repeated wakes on unchanged checks. Stop on observed
`MERGED` or `CLOSED`; closure is not publication. Keep coverage until Main
explicitly takes over if work must pause. A green watch alone proves neither
exact-head CI nor merge.

## Review under the target's policy

Use the [portable independent review recipe](review-and-publication.md) from
the pinned external target with `REVIEW_REPO` set to the external repo and
`REVIEW_TARGET_BRANCH` to the authorized branch, not the PR's reported base.
The target supplies the recipe, overlay, policy and threat model; do not use
the lane repo's policy or a recipe from the candidate. Verify a fresh
independent eligible verdict and green required CI on the exact final head,
plus any stricter target rules. If the target does not have an applicable
pinned recipe and policy, resolve that with Main before relying on review.

Publication belongs to the external repo's authorized procedure. This skill
does not supply a merge or arming command for it. A head-only merge guard
does not pin the target branch or commit. Withhold and ask the project's Main
if the external procedure cannot protect against intervening target changes
(for example, with strict up-to-date rules for target advances) and the target
policy does not expressly permit the residual risk. Strict checks do not pin
a target branch or commit. On an observed head or target change, withhold and
re-establish the applicable review, CI and approval for the live pair.

Default to exact-head Main GO through `fleet --config CONFIG thread question
REF`. Include the external PR URL, head, authorized target branch and commit,
review receipt, and CI evidence. Use the [canonical task thread](builder-threads.md),
not a typed Fleet PR report with the external number. Main replies to the
original question; read the decision via `thread wait`. If the external repo's
authorized procedure specifies a different approval, record that instead.

## Settle and retire

Before closing the task, verify the external PR's `MERGED` state, URL, target,
head, merge SHA and timestamp. Confirm that the merge follows the launch and
the recorded GO or other approval required by the external repo's procedure.
Inspect the actual integration base and tree in the external Git objects.
For squash, the sole parent must be the reviewed target commit; for a merge
commit, the first parent must be that target and the second the reviewed head.
For another method, use the evidence defined by the target procedure. The
resulting tree must match the reviewed head tree. These are post-merge
detection checks, not authorization or protection against a merge-time race.
Record the PR URL, merge SHA, base and tree findings, approval receipt, exact
head/target, independent review and CI evidence on Pad. On a mismatch or
missing proof, report to the project's Main; do not mark Pad done or settle
as clean.

If the brief also requires a PR in `config.repo`, keep the thread open until
that PR finishes under the normal Fleet publication and completion path. For
external-only publication, mark Pad done and settle the exact launch with
`fleet --config CONFIG thread result REF --body TEXT`, including this standalone
line (replace the example placeholders):

```text
No-PR: published in OWNER/REPO#N merge MERGE_SHA GO MSG_ID
```

For a repo with another approval mechanism, replace `GO MSG_ID` with its
approval receipt. `No-PR` means no PR in `config.repo`, not no publication. Use the
[no-PR handoff boundary](retirement-and-recovery.md) for `thread ready` or
`thread needs-next`, without `--pr`. Main independently verifies the external
merge and the launch's approval evidence on Pad before accepting completion.
From the configured Run-bound Main terminal, use ordinary log-mode
`fleet --config CONFIG retire --slot SLOT --launch ID` without a PR flag.
If the exact result already settled without the marker, Main can use the
[existing `--attest-no-pr` retirement path](https://github.com/cswenor/fleet/blob/main/docs/design/lane-event-log.md#disposable-log-mode-retire-and-launch)
only if its checks pass: the launch-bound task is done, publication is
quiescent, and the recorded lane branch has no qualifying configured-repo
merge. Record independent external evidence on Pad and in `--evidence`.
Attestation is retirement-only, not a way to make `ready` or `needs-next`
accept a missing marker. Fleet does not verify the external publication on
either path. All existing idle, exit and vacancy proofs still apply.

For a pause, including a durable PARK request, do not use `thread parked` to
prove external WIP: it checks only the lane checkout. Record external branch,
head and PR state on Pad. Ask Main in the existing pending subthread, or use
`thread question` if none is pending. Main coordinates preservation, watch
coverage and retirement; pause or PARK is not a completed publication.
