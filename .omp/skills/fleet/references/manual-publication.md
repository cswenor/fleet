# Guarded manual merge

Use this only for `publication.mode: manual`, after [verifying the independent
review and exact-head CI](review-and-publication.md). Normally this needs an
accepted verdict and any project-required Main GO. A [Main-only waiver](#main-only-waiver)
is a separate authorization, not a GO for the builder. Both records identify the
repository, PR, head, target branch, target commit and reviewer session.
Use the guard from the pinned target, not the candidate.
GitHub uses the repository and PR to identify the request and enforces the
expected head at merge time. The target branch and commit are checked before
the merge, not atomically with it. Fleet itself uses its
[project-specific GO and merge procedure](https://github.com/cswenor/fleet/blob/main/docs/main/auto-merge.md#fleet-manual-publication).

In Bash, set `REVIEW_DIR` to the verified review's private artifact directory.
Take **all** other inputs from the GO or Main waiver record, not from the
selected directory: `REVIEW_REPO` (OWNER/REPO), `PR_NUMBER`,
`GATED_HEAD`, `GATED_TARGET` (branch), `GATED_BASE` (target commit), and
`GATED_SESSION` (reviewer session ID). For an ordinary merge without a required
GO, take them from the accepted review. Reconfirm the applicable policy paths.
The guard checks the recorded branch and commit against the live target and
requires the target commit to be an ancestor of the recorded PR head. Those
checks are preflight only; the merge request sends only the expected head.

Load these functions from the pinned target. Use the project's configured
`merge_method` in place of `squash` if different.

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

merge_manual_pr() {
  local merged
  merged=$(GH_HOST=github.com gh api --hostname github.com --method PUT \
    "repos/$REVIEW_REPO/pulls/$PR_NUMBER/merge" -f sha="$GATED_HEAD" -f merge_method=squash) &&
  jq -e 'if .merged == true then . else error(.message // "GitHub did not confirm a merge") end' <<< "$merged"
}
```

For an ordinary merge, run the guard and synchronous merge together with no
intervening work. For a Main waiver, use the separate invocation below.

```bash
check_manual_pr && merge_manual_pr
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
requires fresh review and CI. Obtain any required new GO or Main waiver
for the exact head and target.

The window between preflight and merge is a known limitation (Fleet TASK-353).
Strict (up-to-date) required checks, where configured, refuse a merge if the
head is not up to date with the PR's target branch at merge time. They do not
pin the recorded branch or commit. Without strict required checks, Main keeps
at most one outstanding manual GO per repository to reduce overlap between
approved merges. Neither mitigation replaces the preflight.

## Main-only waiver

Default: no delegation. This path is only for a non-bot manual repository with
independent Sol review and an explicit, owner-authorized Main waiver binding
on the pinned target. It does not apply to bot-reviewed repos (including
manual ones), auto-merge or merge queues. Fleet itself has a
[separate project-specific waiver](https://github.com/cswenor/fleet/blob/main/docs/main/auto-merge.md#fleet-main-waiver).
[Hestia Override instructions](../SKILL.md#review-overrides) remain separate.

After a `WITHHOLD` in round two or later, the builder stops corrective pushes and
reports the completed exact-head review to Main through the task thread.
Main verifies the full independent review evidence, round history and all
required CI green on that head. Main must also verify live, strict up-to-date
required CI protection on the authorized target before recording a waiver and
again immediately before the guarded merge. Inspect the active branch rules
(`gh api --hostname github.com repos/OWNER/REPO/rules/branches/BRANCH`)
and the ruleset that enforces the required CI; require its bypass list to be
visible and empty. For classic branch protection, inspect the full branch
protection (`gh api --hostname github.com repos/OWNER/REPO/branches/BRANCH/protection`)
and require both `required_status_checks.strict` and `enforce_admins.enabled`
to be true. In either case verify that strict required CI will be enforced
against the credential actually used to merge; fail closed if protection is
missing, non-strict or bypass visibility is missing, or an exemption applies.
A local setting, green rollup, or omitting `--admin` does not prove enforcement.
Use a waiver only when every remaining finding
is demonstrably non-critical under the pinned policy. Missing review evidence,
unresolved severity, secret or credential leakage, cross-user exposure, data loss
or corruption, broken core acceptance, broken build or CI, and any separate
project veto or protection block are not waivable here.

Before merging, Main records the same decision on the PR and assigned Pad task:

```text
MAIN WAIVER REPO owner/repo PR N HEAD FULL_SHA TARGET BRANCH BASE TARGET_SHA REVIEW SESSION_ID
Round: N (2 or later); verdict: WITHHOLD
Required CI: exact-head check and run links
Strict target protection: branch, enforced checks, evidence of no bypass for the merge credential, lookup source and time
Waived findings: finding, rationale for accepting it, and Pad backlog ref for each
```

Keep the actual verdict and review evidence unchanged. Main alone takes the
guard inputs from this record. After verifying the waiver and rechecking strict
protection, run this sequence with no intervening work. It reads the live base
branch again after preflight, so a retarget already visible to GitHub stops the
waiver even when both branches have the same tip.

```bash
check_manual_pr &&
  { waiver_target=$(GH_HOST=github.com gh api --hostname github.com \
      "repos/$REVIEW_REPO/pulls/$PR_NUMBER" --jq '.base.ref') &&
    test "$waiver_target" = "$GATED_TARGET" || {
      printf '%s\n' 'Withhold waiver: could not confirm the authorized PR target immediately before merge.' >&2
      false
    }; } &&
  merge_manual_pr
```

Verify the resulting merge. The final read is not atomic with the merge: the
merge endpoint can match the head SHA but not the base branch, so a retarget
after that read is still possible. A changed head or target invalidates the
record. The builder keeps watching for the observed merge, never self-merges on
the waiver, and never reuses the record for an ordinary GO, RELEASE or arming.
