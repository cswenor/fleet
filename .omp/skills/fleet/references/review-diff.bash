# Sourced by the review recipes from the pinned target, never from the checkout.
REVIEW_DIFF=(--no-literal-pathspecs --attr-source="$TARGET_COMMIT" diff --no-ext-diff --no-textconv --ignore-submodules=none --no-relative --submodule=short)
REVIEW_OTHER=':(top,glob,exclude)**/.gitattributes'
REVIEW_RANGE="$REVIEW_BASE..$REVIEW_HEAD"
REVIEW_TEXT_DELETIONS=() REVIEW_OTHER_DELETIONS=()

review_classify_deletions() {
  local row path nul_count
  while IFS= LC_ALL=C read -r -d '' row; do
    path=${row#*$'\t'}
    path=${path#*$'\t'}
    if [[ $row == $'-\t-\t'* ]]; then
      # The pinned head cannot supply a deleted blob. Inspect the entire target
      # blob, not Git's initial binary-sniff window, before forcing a text hunk.
      nul_count=$(set -o pipefail; review_git cat-file blob "$REVIEW_BASE:$path" | LC_ALL=C tr -cd '\000' | wc -c) || return 1
      if (( nul_count == 0 )); then
        REVIEW_TEXT_DELETIONS+=(":(top,literal)$path")
        continue
      fi
    fi
    REVIEW_OTHER_DELETIONS+=(":(top,literal)$path")
  done
}

review_prepare_diff() {
  review_git "${REVIEW_DIFF[@]}" --diff-filter=D --numstat -z "$REVIEW_RANGE" -- "$REVIEW_OTHER" > "$REVIEW_DIR/deletions" &&
    review_classify_deletions < "$REVIEW_DIR/deletions"
}

review_diff() {
  if (( ${#REVIEW_TEXT_DELETIONS[@]} )); then
    # Keep rename detection in the full ordinary-path comparison. Only paths
    # already classified as deletions by that comparison are diffed in isolation.
    review_git "${REVIEW_DIFF[@]}" --diff-filter=d "$@" "$REVIEW_RANGE" -- "$REVIEW_OTHER" &&
    { (( ! ${#REVIEW_OTHER_DELETIONS[@]} )) ||
      review_git "${REVIEW_DIFF[@]}" --no-renames --diff-filter=D "$@" "$REVIEW_RANGE" -- "${REVIEW_OTHER_DELETIONS[@]}"; } &&
    review_git "${REVIEW_DIFF[@]}" --no-renames --diff-filter=D --text "$@" "$REVIEW_RANGE" -- "${REVIEW_TEXT_DELETIONS[@]}" || return 1
  else
    review_git "${REVIEW_DIFF[@]}" "$@" "$REVIEW_RANGE" -- "$REVIEW_OTHER" || return 1
  fi
  review_git "${REVIEW_DIFF[@]}" --text "$@" "$REVIEW_RANGE" -- "$REVIEW_ATTRS"
}
