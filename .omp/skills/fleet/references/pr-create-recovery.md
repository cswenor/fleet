# Recover from an ambiguous PR create

A create that returns a 5xx or loses its reply may still have opened a PR.
Look up the exact source repository and branch in **all** PR states before
retrying. Do not filter by base: a PR may have been retargeted. Adopt a matching
open PR after verifying its target and head SHA; stop and reconcile any closed,
mismatched or unreadable result.

If the lookup succeeds and finds no PR, coordinate one retry with Main on the
same pushed branch. For a branch in the target GitHub.com repository (`repo`
is `OWNER/REPO`), this REST draft fallback worked for
[Fleet #252](https://github.com/cswenor/fleet/pull/252):

```sh
gh api --hostname github.com --method POST "repos/$repo/pulls" \
  -f "head=$branch" -f "base=$base" -f "title=$title" \
  -f "body=Pad-Ref: $ref" -F draft=true
```

Verify the returned PR's source and target repositories, branches and head
SHA and arm the PR watch. Add the full description with `gh pr edit` and use
`gh pr ready` when publication policy permits. If the retry is ambiguous,
reconcile again and report the request IDs to Main; do not loop. The fallback
changes only PR creation, not the [review, CI or release gates](review-and-publication.md).
