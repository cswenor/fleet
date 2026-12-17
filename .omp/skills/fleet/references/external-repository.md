# Publish a task in another repository

Use this route only from a log-mode lane configured for **manual publication**,
for one GitHub.com PR outside `config.repo`. A Pad task using this route has
no configured-repo PR; split work requiring both repositories into separate
tasks and briefs. Before launch, Main records the external `OWNER/REPO`,
authorized target branch, task-owned head branch, publication requirements and
compatible merge method (squash or merge commit) in the Pad brief. Name the PR URL if it
exists; for new work, identify the intended PR by repo and branches and record
its URL on Pad when opened. The head branch must be distinct from the authorized
target and any other integration branch. Verify
access to that repo and its checks; link this route in the brief. If target
policy requires a queue, forbids synchronous merge or requires protection the
guard cannot supply, withhold and ask Main. This route does not override an
auto-merge launch prompt. Before briefing, Main must also establish that
[the external target cannot auto-publish the assigned PR](#verify-manual-only-target).

For **that external PR only**, the briefed external head branch overrides the
generated prompt's instruction to publish from the prepared Fleet lane branch.
Use this route instead of the generated configured-repo watch, PR reporting,
completion and PARK steps for that PR. The prepared lane branch still owns the
launch and task thread. Do not repoint Fleet or change the lane's remotes.

## Open and watch

Open the normal task thread from the prepared Fleet lane. Use the same config
and unbound terminal for Fleet thread commands. Clone the verified external
repo into a private, task-owned directory outside the lane and shared checkouts.
Use a clean clone: Git configuration that redirects pushes or publishes extra
refs is out of contract. Use the briefed branch from the authorized target,
or fetch and verify the recorded branch and head when resuming. No extra Fleet
slot, linked worktree or stash. **Before pushing**, check the ref against the brief and the
external repo's publication branches. If it is the authorized target, another
integration branch, or not demonstrably task-owned, do not push; ask Main to
correct the brief. Do not rely on GitHub refusing a same-branch PR: that happens
after the push. Before pushing, verify the [standalone repo and open PR
set](#verify-open-pr-set) and, if the PR exists, its
[manual state](#verify-manual-state). For a new PR, verify manual state
immediately after opening it. In the verified external clone, set
`EXTERNAL_HEAD_BRANCH` to the briefed branch and `EXTERNAL_PUSH_HEAD` to the
full SHA of the intended task commits. A detached HEAD, another checkout
branch, or a different commit means stop; do not push until resolved. This
also applies to a PARK WIP push.

```sh
(
  set -e
  ref="refs/heads/$EXTERNAL_HEAD_BRANCH"
  test "$(git symbolic-ref --quiet HEAD)" = "$ref"
  test "$(git rev-parse --verify "${ref}^{commit}")" = "$EXTERNAL_PUSH_HEAD"
  git push origin "$ref:$ref"
)
```

Immediately before creating a PR, repeat the [open PR set check](#verify-open-pr-set)
and require zero matches. Open the PR in the external repo with the Pad ref
and authorized target branch. Record its URL on Pad and immediately confirm
that the new PR is the only match and its [manual state](#verify-manual-state)
is clear on the expected head. If either check fails, stop and ask Main before
watching or making further writes. Do not use a same-named branch in a fork.

`fleet watch-pr` resolves numbers in `config.repo`; neither its App, snapshots
nor relays cover the external PR. Do not borrow another project's credentials.
Set `EXTERNAL_REPO` to the briefed `OWNER/REPO` and `PR_NUMBER` to the external
PR number for these observations:

```sh
GH_HOST=github.com gh pr checks "$PR_NUMBER" --repo "github.com/$EXTERNAL_REPO" --watch --fail-fast
GH_HOST=github.com gh pr view "$PR_NUMBER" --repo "github.com/$EXTERNAL_REPO" \
  --json url,state,headRepository,headRefName,headRefOid,baseRefName,baseRefOid,mergeStateStatus,reviewDecision,mergeCommit,mergedAt
```

When adopting an existing PR, the builder must repeat the
[standalone and open PR set checks](#verify-open-pr-set) and
[manual-state checks](#verify-manual-state) on the expected existing head
before the first watch. Main's pre-brief observation is not current evidence.

Run the checks watch asynchronously with an outer timeout of at most 600
seconds. It watches CI, not PR state. Run `view` at each completion, including
on timeout or error. Match the URL, head repo and branch to the brief; act on
changes to checks, head, target, conflicts or reviews. `baseRefOid` is diagnostic,
not proof of the live target tip or the integration base. For an open PR, verify
[manual state](#verify-manual-state) at each watch checkpoint. Check Fleet steering
and all native inbox types before re-arming; wait 60 seconds inside the next bounded
async segment to avoid repeat wakes on unchanged checks. Stop on observed
`MERGED` or `CLOSED`; closure is not publication. Keep the watch armed until
Main explicitly takes coverage if work must pause. A green watch alone proves
neither exact-head CI nor merge.

## Verify manual-only target

Main records the target owner's manual-only commitment for the assigned PR and
the supporting evidence in the brief, before any adoption or publication:

- The GitHub repository explicitly reports `allow_auto_merge: false`.
- Inspect `.github/workflows` at the external repository's default branch.
  No workflow with effective `contents: write` or `pull-requests: write` may
  merge, arm or enable auto-merge for the assigned PR. Consider inherited
  permissions, called workflows, and credentials with write access even if
  the default token is read-only.
- No installed App or other bot may be configured to merge or arm the assigned
  PR. Confirm with the target owner; a workflow scan alone cannot prove this.

If any evidence is unavailable or the assignment can't stay manual-only,
withhold and ask Main. Do not change settings or disable automation. If the
evidence changes during the assignment, stop and ask Main before proceeding.

## Verify open PR set

Before briefing new work, before adopting an existing PR, and before each
push, verify the external target is **standalone** and list **all** open PRs
from the exact repository and task head ref across all target branches. The
REST PR list covers only PRs targeting this repo; a PR into another member
of a fork network could also receive the push. First use the briefed
`EXTERNAL_REPO` to verify repository identity (`full_name`) and require all
three fields as shown: `fork: false`, `forks_count: 0`, `network_count: 0`.
Missing or uncertain metadata or any fork-network membership means stop and
ask Main. Only then list PRs using the briefed `EXTERNAL_HEAD_BRANCH`, with
no base filter:

```sh
GH_HOST=github.com gh api --hostname github.com "repos/$EXTERNAL_REPO" \
  --jq '{full_name, fork, forks_count, network_count}'
GH_HOST=github.com gh api --hostname github.com --method GET --paginate --slurp \
  "repos/$EXTERNAL_REPO/pulls" -f state=open \
  -f head="${EXTERNAL_REPO%/*}:$EXTERNAL_HEAD_BRANCH" -F per_page=100
```

Require a successful complete listing. Across all pages, match
`head.repo.full_name` and `head.ref` to the briefed repo and branch. Accept
zero matches before creating a PR, or exactly the one named PR (check URL,
target branch and head SHA) for existing work. Stop and ask Main on incomplete
evidence or any other result: a push would update every PR that uses that
head branch. Do not use the branch for PRs targeting a different repository.

## Verify manual state

Main verifies this after the open PR set check and before briefing adoption
of an existing PR. The builder repeats it at adoption, before watching.
Keep the PR unarmed and unqueued throughout the manual assignment. Use both
read-only GitHub.com lookups in this order:

```sh
GH_HOST=github.com gh api --hostname github.com "repos/$EXTERNAL_REPO/pulls/$PR_NUMBER" \
  --jq 'if has("auto_merge") then {url:.html_url,head:.head.sha,auto_merge} else error("missing auto_merge") end'
GH_HOST=github.com gh api graphql --hostname github.com \
  -f owner="${EXTERNAL_REPO%/*}" -f name="${EXTERNAL_REPO#*/}" -F pr="$PR_NUMBER" -f query='
  query($owner: String!, $name: String!, $pr: Int!) {
    repository(owner: $owner, name: $name) {
      pullRequest(number: $pr) {
        url headRefOid autoMergeRequest { enabledAt } mergeQueueEntry { id }
      }
    }
  }'
```

Require both responses to identify the briefed PR and the same expected head.
REST `auto_merge` must be explicitly `null` as a precheck; the final GraphQL
observation must show both `autoMergeRequest` and `mergeQueueEntry` explicitly
`null` together. Missing fields, errors, mismatched heads, or armed/queued
state mean stop and ask Main before any further push or publication. Never
auto-disarm. Use the same checks before pushing to an existing PR, just after
opening a new PR, at watch checkpoints and just before the guarded merge.
These observations do not lock GitHub. Concurrent PR/head/publication
mutations during a builder's check-and-push, check-and-create, or
check-and-merge step are out of contract; do not make or allow other such
writes in that step.

## Review, approve and merge

Use the [portable independent review recipe](review-and-publication.md) from
the pinned external target. Use that repo as `REVIEW_REPO` and the brief's
authorized branch as `REVIEW_TARGET_BRANCH`, not the PR's reported base. Verify
the briefed head repo and branch before review. The pinned external target
supplies the recipe, overlay, policy and threat model, not the lane repo or
candidate. Require a fresh eligible independent verdict and green required CI
on the exact final head, plus all stricter target requirements. If the external
target lacks the applicable pinned recipe, policy or manual guard, ask Main
before proceeding; do not substitute the lane repo's copy.

Request **MERGE GO** through the [canonical task thread](builder-threads.md):
`fleet --config CONFIG thread question REF`. Send the external repo and PR URL,
head branch and full head SHA, authorized target branch and live target SHA,
review session/receipt and exact-head CI evidence. Do not use a typed Fleet PR
report with the external PR number. Main verifies all fields against the live
external PR and review/CI evidence, then replies in that subthread with the
approved repo, PR, head branch/SHA, target branch/SHA and reviewer session ID.
Record the reply via `thread wait` before merging. Main keeps at most one
outstanding manual GO per external repo.

From the external clone, take the gate inputs from that GO, including
`REVIEW_REPO` and `PR_NUMBER`. Reconfirm that the live PR is open and its URL,
head repo and head branch match it and the brief. Verify manual state on the
approved head and immediately run the pinned
[guarded manual merge](manual-publication.md) unchanged: `check_manual_pr` and
the synchronous REST `PUT` with `sha=GATED_HEAD` and the approved merge method.
Require `merged: true`; GitHub enforces that SHA at merge time. Do not substitute
an unguarded merge, auto-merge, queue or admin bypass. On a refusal or unknown
result, reconcile the external PR's state before taking further action.

The target branch and tip are checked just before merge, not pinned in the
REST request (TASK-353). Strict up-to-date required checks, where configured,
reject a head that is not up to date at merge time; they do not pin the target
branch or SHA. One outstanding GO limits overlapping approvals; it does not
lock the target. On a known head or target change, withhold. Restore an
unauthorized retarget; if the head or authorized target tip changed, update the
head as needed and obtain fresh review, exact-head CI and a new GO.

## Settle and retire

Confirm `MERGED`, the external PR URL, target, head, merge SHA and timestamp;
the merge must follow launch and the recorded GO. Fetch the actual merge
commit in the external clone. For squash, its sole parent must be the reviewed
target SHA; for merge, its first parent must be that SHA and its second parent
the approved head. In either case its tree must match the reviewed head tree.
These are **post-merge detection**, not protection or authorization. If proof
is missing or does not match, report it to Main and do not mark Pad done or
settle as clean. Record the PR URL, merge SHA/time, actual parent(s) and tree,
GO receipt, exact review and CI evidence on Pad.

After verifying the external merge, mark Pad done and settle the exact launch with
`fleet --config CONFIG thread result REF --body TEXT`, including a standalone
line in this format:

```text
No-PR: published in OWNER/REPO#N merge MERGE_SHA GO MSG_ID
```

`No-PR` means no PR in `config.repo`. Use the
[no-PR completion boundary](retirement-and-recovery.md) for `thread ready` or
`thread needs-next`, without `--pr`. Main independently verifies the external
merge and GO on Pad, then uses ordinary log-mode `fleet --config CONFIG retire
--slot SLOT --launch ID` without a PR flag. If the exact result already settled
without the marker, Main can use the existing
[`--attest-no-pr` retirement path](https://github.com/cswenor/fleet/blob/main/docs/design/lane-event-log.md#disposable-log-mode-retire-and-launch)
only if its checks pass: the launch-bound task is done, publication is quiescent,
and no qualifying configured-repo merge is found for the recorded lane branch.
Record the independently verified external evidence on Pad and in `--evidence`.
Attestation does not make `ready` or `needs-next` accept a missing marker.
Fleet does not verify the external merge; idle, exit and vacancy proofs remain.

For a pause, including a durable PARK request, preserve WIP in the external
clone: finish the current step, commit and push to the briefed external branch
using the checks above. Record the repo, branch, full pushed SHA, PR state and next
action in a Pad resume note. If you cannot safely push, record where the work
is and ask Main how to preserve it. Do not use `thread parked` to certify
external WIP; it checks only the lane checkout. Ask Main in the pending
subthread, or use `thread question` if none is pending. Keep watch coverage
until Main takes it. This route does not create a PARK completion or authorize
retirement.
