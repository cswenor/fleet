#!/usr/bin/env bash
set -euo pipefail

review_git() { command git --no-replace-objects "$@"; }
refuse() { printf 'Review withheld: %s\n' "$*" >&2; exit 1; }

origin=$(review_git remote get-url origin)
origin_pattern='^(https://github\.com/|ssh://git@github\.com/|git@github\.com:|ssh://git@ssh\.github\.com:443/)([a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+)$'
[[ $origin =~ $origin_pattern ]] || refuse 'expected a GitHub.com HTTPS or Git SSH origin'
slug=${BASH_REMATCH[2]%.git}
repo="github.com/$slug"
(
  shopt -s nocasematch
  [[ -z ${GH_REPO:-} || $GH_REPO == "$slug" || $GH_REPO == "$repo" ]]
) || refuse 'GH_REPO disagrees with origin'

pr_snapshot() {
  gh pr view "$number" --repo "$repo" --json url,id,baseRefName,headRefOid |
    jq -ce --arg url "https://$repo/pull/$number" '
      select((.url | ascii_downcase) == ($url | ascii_downcase))
      | [.baseRefName, .headRefOid, .id] | select(all(type == "string" and length > 0))
    ' || refuse 'cannot verify PR and repository identity against origin'
}

check_origin() {
  [[ $(review_git remote get-url origin) == "$origin" ]] || refuse 'origin changed'
}

fetch_target() {
  local target=$1 ref=$2 sha
  check_origin
  review_git fetch --no-tags --no-write-fetch-head --refmap= origin "refs/heads/$target:$ref" >&2 &&
    sha=$(review_git rev-parse --verify "$ref^{commit}") &&
    review_git update-ref -d "$ref" "$sha" && printf '%s\n' "$sha"
}

check_target() {
  local observed
  observed=$(fetch_target "$target" "$ref") || refuse 'cannot verify reviewed target'
  [[ $observed == "$commit" ]] || refuse 'reviewed target commit moved'
}

case $1 in
  pin)
    number=$2
    [[ $number =~ ^[1-9][0-9]*$ ]] || refuse 'expected a numeric PR number'
    snapshot=$(pr_snapshot)
    target=$(jq -er '.[0]' <<< "$snapshot")
    head=$(jq -er '.[1]' <<< "$snapshot")
    id=$(jq -er '.[2]' <<< "$snapshot")
    [[ $(review_git rev-parse HEAD) == "$head" ]] || refuse 'local HEAD differs from PR head'
    commit=$(fetch_target "$target" "refs/fleet-review/${3##*/}")
    base=$(review_git merge-base "$commit" "$head")
    jq -n --arg repo "$repo" --arg number "$number" --arg id "$id" --arg target "$target" \
      --arg head "$head" --arg commit "$commit" --arg base "$base" \
      '{$repo, $number, $id, $target, $head, $commit, $base}'
    ;;
  recheck)
    dir=$2
    pin="$dir/binding.json"
    [[ $(jq -er .repo "$pin") == "$repo" ]] || refuse 'origin repository changed'
    number=$(jq -er .number "$pin")
    [[ $number =~ ^[1-9][0-9]*$ ]] || refuse 'expected a numeric PR number'
    target=$(jq -er .target "$pin")
    head=$(jq -er .head "$pin")
    commit=$(jq -er .commit "$pin")
    # Each invocation owns its ref, even when rechecks share a receipt and Git directory.
    scratch=$(mktemp -d "$dir/recheck.XXXXXXXXXX")
    trap 'rmdir -- "$scratch"' EXIT
    ref="refs/fleet-review/${scratch##*/}"
    check_target
    snapshot=$(pr_snapshot)
    [[ $snapshot == "$(jq -ce '[.target, .head, .id]' "$pin")" ]] || refuse 'PR identity, base branch or head changed'
    check_target
    base=$(review_git merge-base "$commit" "$head")
    [[ $base == "$(jq -er .base "$pin")" ]] || refuse 'review merge base changed'
    ;;
  *) refuse 'expected pin or recheck' ;;
esac
