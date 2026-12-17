# Guarded manual merge

Use this only for `publication.mode: manual`, after [accepting the review and
exact-head CI](review-and-publication.md) and obtaining any project-required Main
GO. Use the guard from the pinned target, not the candidate. A GO records the
intended repository, PR, head, target branch, target commit and reviewer session.
GitHub uses the repository and PR to identify the request and enforces the
expected head at merge time. The target branch and commit are checked only by
the preflight immediately before the merge; a retarget or target advance can
still occur between those steps. For Fleet's own publication, read “Fleet manual
publication” in `docs/main/auto-merge.md` from the
[installed Fleet checkout](onboarding.md#find-the-installed-fleet-checkout).
The pinned target still governs review and publication.

In Bash, set `REVIEW_DIR` to the accepted review's private artifact directory.
Where Main GO is required, take **all** other inputs from that ruling, not
from the selected directory: `REVIEW_REPO` (OWNER/REPO), `PR_NUMBER`,
`GATED_HEAD`, `GATED_TARGET` (branch), `GATED_BASE` (target commit), and
`GATED_SESSION` (reviewer session ID). Otherwise take them from the accepted
review. Reconfirm its applicable policy paths. The guard checks the recorded
branch and commit against the live target and requires the target commit to be
an ancestor of the recorded PR head. Those target checks are preflight only;
the merge request sends the expected head, not an expected target branch or SHA.

Run the guard and synchronous merge together, with no intervening work. Use the
project's configured `merge_method` in place of `squash` if different.

```bash
check_manual_pr() {
  local live
  set -- "${REVIEW_DIR:?}"/session/*.jsonl
  test "$#" -eq 1 &&
  jq -ne --arg session "${GATED_SESSION:?}" \
    'first(inputs | select(.type == "session")).id == $session' "$1" >/dev/null &&
  command git --no-replace-objects merge-base --is-ancestor "${GATED_BASE:?}" "${GATED_HEAD:?}" &&
  jq -e --arg repo "${REVIEW_REPO:?}" --arg pr "${PR_NUMBER:?}" --arg target "${GATED_TARGET:?}" \
    --arg tip "$GATED_BASE" --arg head "$GATED_HEAD" '
      (.target_repo | ascii_downcase) == ($repo | ascii_downcase) and
      (.pr_number | tostring) == $pr and .target_branch == $target and
      .head_sha == $head and .target_sha == $tip and .base_sha == $tip
    ' "$REVIEW_DIR/review-input.json" >/dev/null &&
  live=$(GH_HOST=github.com gh api graphql --hostname github.com \
    -f owner="${REVIEW_REPO%/*}" -f name="${REVIEW_REPO#*/}" -F pr="$PR_NUMBER" -f query='
    query($owner: String!, $name: String!, $pr: Int!) {
      repository(owner: $owner, name: $name) {
        pullRequest(number: $pr) { url baseRef { name target { oid } } headRefOid }
      }
    }' --jq '.data.repository.pullRequest') &&
  jq -e --arg url "https://github.com/$REVIEW_REPO/pull/$PR_NUMBER" \
    --arg target "$GATED_TARGET" --arg tip "$GATED_BASE" --arg head "$GATED_HEAD" '
      (.url | ascii_downcase) == ($url | ascii_downcase) and
      .baseRef.name == $target and .baseRef.target.oid == $tip and .headRefOid == $head
    ' <<< "$live" >/dev/null || {
    printf '%s\n' 'Withhold publication: live PR or review evidence does not match the authorized inputs.' >&2
    return 1
  }
}

check_manual_pr &&
  merged=$(GH_HOST=github.com gh api --hostname github.com --method PUT \
    "repos/$REVIEW_REPO/pulls/$PR_NUMBER/merge" -f sha="$GATED_HEAD" -f merge_method=squash) &&
  jq -e 'if .merged == true then . else error(.message // "GitHub did not confirm a merge") end' <<< "$merged"
```

`gh api` uses `--hostname` and an explicit repository in the query or API path,
not `--repo`. One query observes the PR target branch, its current tip (not
`baseRefOid`), and the head together. The
[synchronous API](https://docs.github.com/en/rest/pulls/pulls#merge-a-pull-request)
cannot enqueue a merge. Require `merged: true`; on refusal or unknown outcome,
reconcile the PR state. Do not fall back to `gh pr merge`, arm the queue or use
`--auto` or `--admin`.

If a lookup fails, do not merge. On a retarget, restore the recorded target
branch and recheck. If the target tip moved, merge or rebase onto it, rerun CI
and review the resulting head against the new tip. Any changed head also
requires fresh review and CI. Obtain any required new GO for the exact head.

The window between preflight and merge is a known limitation (Fleet TASK-353).
Strict (up-to-date) required checks, where configured, refuse a merge if the
head is not up to date with the PR's target branch at merge time. They do not
pin the recorded branch or commit. Without strict required checks, Main keeps
at most one outstanding manual GO per repository to reduce overlap between
approved merges. Neither mitigation replaces the preflight.
