# PARK a cross-repo Review Bot task

Only for [Review Bot work from Fleet log-mode lanes](launch-builders.md#review-bot-tasks-from-a-fleet-lane).
Do not open a Fleet PR or claim no-PR completion for unfinished bot work.

1. Commit bot WIP. In the bot clone, require empty tracked status:
   `git -c core.fileMode=true status --porcelain --untracked-files=no`.
2. In each checkout verify `origin` fetch and sole push URLs
   (`git remote get-url origin`, `git remote get-url --push --all origin`) name
   its canonical GitHub.com repo. Otherwise reconcile with Main before pushing.
   Push only the checked-out branch, without force, including the unchanged
   prepared Fleet branch:
   `git push --no-follow-tags origin HEAD:refs/heads/"$(git branch --show-current)"`.
3. Run `git ls-remote https://github.com/cswenor/fleet-review-bot "refs/heads/$BOT_BRANCH"`.
   Require one row with the exact bot ref and pushed head SHA. Record the ref,
   SHA, PR if any, and next action in the Pad resume note.
4. [Hand off watch coverage and drain the current watch](github-watch.md#review-bot-prs-from-a-fleet-lane),
   then use the ordinary log-mode `thread parked` receipt as the last action.
   It verifies the Fleet lane only, not the bot clone.
