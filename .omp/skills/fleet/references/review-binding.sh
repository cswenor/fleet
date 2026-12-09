#!/usr/bin/env bash
set -euo pipefail

review_git() { command git --no-replace-objects "$@"; }
refuse() { printf 'Review withheld: %s\n' "$*" >&2; exit 1; }

REVIEW_REPO=$2
number=$3
[[ $REVIEW_REPO =~ ^[a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+$ ]] || refuse 'expected GitHub.com REVIEW_REPO=OWNER/REPO'
[[ $number =~ ^[1-9][0-9]*$ ]] || refuse 'expected a numeric PR number'
url="https://github.com/$REVIEW_REPO.git"

pr_snapshot() {
  GH_HOST=github.com gh pr view "$number" --repo "$REVIEW_REPO" --json url,id,baseRefName,headRefOid |
    jq -ce --arg url "https://github.com/$REVIEW_REPO/pull/$number" '
      select((.url | ascii_downcase) == ($url | ascii_downcase))
      | [.baseRefName, .headRefOid, .id] | select(all(type == "string" and length > 0))
    ' || refuse 'cannot verify PR and repository identity against REVIEW_REPO'
}

review_remote() {
  [[ $(review_git ls-remote --get-url "$url") == "$url" ]] || refuse 'Git rewrites the explicit review URL'
  review_git -c http.followRedirects=false "$@"
}

target_oid() {
  local ref="refs/heads/$target" rows
  rows=$(review_remote ls-remote --exit-code --heads "$url" "$ref") || refuse 'cannot verify reviewed target'
  # Git treats ls-remote patterns as suffix matches; accept only the literal full ref.
  printf '%s\n' "$rows" | awk -F '\t' -v ref="$ref" '$2 == ref { oid = $1; n++ }
    END { if (n != 1) exit 1; print oid }' || refuse 'cannot verify exact target ref'
}

check_target() {
  local observed
  observed=$(target_oid)
  [[ $observed == "$commit" ]] || refuse 'reviewed target commit moved'
}

case $1 in
  pin)
    snapshot=$(pr_snapshot)
    target=$(jq -er '.[0]' <<< "$snapshot")
    head=$(jq -er '.[1]' <<< "$snapshot")
    id=$(jq -er '.[2]' <<< "$snapshot")
    [[ $(review_git rev-parse HEAD) == "$head" ]] || refuse 'local HEAD differs from PR head'
    commit=$(target_oid)
    ref="refs/fleet-review/${4##*/}"
    review_remote fetch --no-tags --no-write-fetch-head --refmap= "$url" "$commit:$ref" >&2
    review_git update-ref -d "$ref" "$commit"
    base=$(review_git merge-base "$commit" "$head")
    jq -n --arg repo "$REVIEW_REPO" --arg number "$number" --arg id "$id" --arg target "$target" \
      --arg head "$head" --arg commit "$commit" --arg base "$base" \
      '{$repo, $number, $id, $target, $head, $commit, $base}'
    ;;
  recheck)
    pin="$4/binding.json"
    [[ $(jq -ce '[.repo, .number]' "$pin") == "$(jq -cn --arg repo "$REVIEW_REPO" --arg number "$number" '[$repo, $number]')" ]] ||
      refuse 'publication repository or PR number differs from review'
    target=$(jq -er .target "$pin")
    head=$(jq -er .head "$pin")
    commit=$(jq -er .commit "$pin")
    check_target
    snapshot=$(pr_snapshot)
    [[ $snapshot == "$(jq -ce '[.target, .head, .id]' "$pin")" ]] || refuse 'PR identity, base branch or head changed'
    check_target
    base=$(review_git merge-base "$commit" "$head")
    [[ $base == "$(jq -er .base "$pin")" ]] || refuse 'review merge base changed'
    ;;
  *) refuse 'expected pin or recheck' ;;
esac
