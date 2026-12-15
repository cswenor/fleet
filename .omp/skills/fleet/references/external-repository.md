# Publish a task in another repository

Use this log-mode route only when a task's GitHub.com PR targets a repository
other than the lane's `config.repo` and Main names the exception in the Pad
brief **before launch**. Main records the external `OWNER/REPO`, authorized
target branch, publication policy and completion evidence, including how the
allowed merge method will prove the actual integration base and reviewed tree.
Main verifies that the builder can read the external PR and its checks with
authorized `gh` credentials. The brief links this route to replace the generated prompt's
configured-repo publication, watch, PR report, completion and PARK steps for
that external PR only. It does not change launch admission, task ownership, or
publication policy for the lane repo. Without a verified route, withhold
external publication and ask Main in the canonical task thread.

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

## Review and publish

Use the [portable independent review recipe](review-and-publication.md) from
the pinned external target with `REVIEW_REPO` set to the external repo and
`REVIEW_TARGET_BRANCH` to the authorized branch, not the PR's reported base.
The target supplies the recipe, overlay, policy and threat model; do not use
the lane repo's policy or a recipe from the candidate. Verify a fresh
independent eligible verdict and green required CI on the exact final head,
plus any stricter target rules. If the target does not have an applicable
pinned recipe and policy, resolve that with Main before relying on review.

Manual publication with exact-head Main GO is the default, only if the target
allows it. Ask via `fleet --config CONFIG thread question REF` with the full
external PR URL, head, target branch and commit, review session/receipt and
CI evidence. Do not use a typed Fleet PR report with the external number. Main
rechecks those inputs and replies to that launch's question with the exact
GO. Use the target's [guarded manual merge](manual-publication.md) or its
stricter equivalent, with inputs from GO. If the head or target changes,
withhold and re-establish review, CI and GO against the live pair. A target
requiring a queue or another publication mode needs its own authorized
procedure in the brief, including how Main binds release and verified completion
to the launch instead of manual GO. This route does not authorize direct merge
or arming against that policy. Withhold publication if the brief does not
specify how to prove the actual integration base and reviewed tree.

## Settle and retire

Before closing the task, verify the external PR's `MERGED` state, URL, target,
head, merge SHA and timestamp against this launch and its recorded GO. Require
`launch < GO < mergedAt` for manual publication (otherwise use the launch-bound
release evidence specified in the brief). Inspect the actual Git objects in
the external repo. Prove that the integration used the authorized target
commit as its base and that the resulting tree matches the reviewed head
tree. For squash, require the merge commit's sole parent to be the authorized
target SHA; for a merge commit, require its first parent to be that SHA and
its second parent to be the approved head. For other methods, use the
method-specific evidence in the brief. The PR's branch name, unchanged head,
or pre-merge target check cannot prove the actual integration base.
Record the PR URL, merge SHA and tree, GO message ID, exact head/target,
independent review and CI evidence on Pad. If any check fails or the base
or tree cannot be proven, reconcile with Main before marking Pad done or settling.
 For a brief-approved nonmanual route, record its release receipt in place
 of the GO message ID in the evidence and result.

If the brief also requires a PR in `config.repo`, keep the thread open until
that PR finishes under the normal Fleet publication and completion path. For
external-only publication, mark Pad done and settle the exact launch with
`fleet --config CONFIG thread result REF --body TEXT`, including this standalone
line (replace the example placeholders):

```text
No-PR: published in OWNER/REPO#N merge MERGE_SHA GO MSG_ID
```

`No-PR` means no PR in `config.repo`, not no publication. Use the
[no-PR handoff boundary](retirement-and-recovery.md) for `thread ready` or
`thread needs-next`, without `--pr`. Main independently verifies the external
merge and this launch's GO against the Pad evidence before accepting completion.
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
