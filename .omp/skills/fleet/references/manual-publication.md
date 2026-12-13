# Guarded manual merge

Use this only for `publication.mode: manual`, after [accepting the review and
exact-head CI](review-and-publication.md) and obtaining any project-required Main
GO. Use the guard from the pinned target, not the candidate. A GO must cover
this repository, PR, head, target commit and reviewer session. Fleet itself
uses its [project-specific GO and merge procedure](https://github.com/cswenor/fleet/blob/main/docs/main/auto-merge.md#fleet-manual-publication).

In Bash, set `REVIEW_DIR` to the accepted review's private artifact directory,
`REVIEW_REPO` and `PR_NUMBER` to the intended repository and PR, and
`GATED_HEAD`, `GATED_TARGET` and `GATED_BASE` to the authorized head, target
branch and target commit. Where Main GO is required, use the authorized values,
not values taken from a replacement review. Reconfirm the applicable policy
paths against the accepted review. The live target must still be the exact
commit whose policy and overlay were accepted, even if an advance would have
left the merge base and those files unchanged.

Run the guard and merge together, with no intervening work. Use the project's
configured merge method in place of `--squash` if different.

```bash
check_manual_pr() {
  local live url tip base
  local input="${REVIEW_DIR:?}/review-input.json"
  local ref="refs/heads/${GATED_TARGET:?}"
  live=$(GH_HOST=github.com gh pr view "${PR_NUMBER:?}" --repo "github.com/${REVIEW_REPO:?}" \
    --json url,baseRefName,headRefOid) &&
  jq -e --arg repo "$REVIEW_REPO" --arg pr "$PR_NUMBER" --arg target "$GATED_TARGET" \
    --arg tip "${GATED_BASE:?}" --arg head "${GATED_HEAD:?}" --slurpfile input "$input" '
      $input[0] as $r |
      ($r.target_repo | ascii_downcase) == ($repo | ascii_downcase) and
      ($r.pr_number | tostring) == $pr and
      (.url | ascii_downcase) == ("https://github.com/\($repo)/pull/\($pr)" | ascii_downcase) and
      .baseRefName == $target and $r.target_branch == $target and
      .headRefOid == $head and $r.head_sha == $head and $r.target_sha == $tip
    ' <<< "$live" >/dev/null &&
  base=$(command git --no-replace-objects merge-base "$GATED_BASE" "$GATED_HEAD") &&
  jq -e --arg base "$base" '.base_sha == $base' "$input" >/dev/null &&
  url=$(cat "$REVIEW_DIR/origin-url") &&
  test "$(command git --no-replace-objects ls-remote --get-url "$url")" = "$url" &&
  tip=$(command git --no-replace-objects ls-remote --exit-code "$url" "$ref") &&
  test "$tip" = "$GATED_BASE"$'\t'"$ref" || {
    printf '%s\n' 'Withhold publication: live PR, reviewed target or merge base did not match.' >&2
    return 1
  }
}

check_manual_pr &&
  GH_HOST=github.com gh pr merge "$PR_NUMBER" --repo "github.com/$REVIEW_REPO" \
    --squash --match-head-commit "$GATED_HEAD"
```

If a lookup fails, do not merge. On a retarget, restore the authorized branch
and recheck. For a changed target commit or head, obtain a fresh review and
any required GO, with CI green for the exact head. GitHub enforces the head
match at merge time; the target check is a preflight, not an atomic lock.
