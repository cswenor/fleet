# Local commits in a lane

A lane's branch can hold commits that are on no origin branch, for example after
an investigation without a PR. `fleet retire` notes them; the next launch refuses.
Keep the commits, then launch. Run no Fleet command for the lane meanwhile.

1. In the shell you will push from, check the destination:
   `git -C SLOT remote get-url --push --all origin` must print exactly one URL,
   the project's own repository.
2. Check that no workflow runs on pushes to every branch.
3. Push under a backup name:
   `git -C SLOT push origin HEAD:refs/heads/backup/BRANCH-SHA10`.
   Never use the task's own branch name: a published task name blocks a later
   launch of that task.
4. `git -C SLOT rev-list HEAD --not --remotes=origin` must print nothing.
   Launch the next task.
5. Only before launching the same task again, rename the old local branch:
   `git -C SLOT branch -m BRANCH backup/BRANCH`.
6. Write the name of the backup branch into the Pad item. Delete it when nobody
   needs the commits.
