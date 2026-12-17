# Replace a log-mode slot after a proven outside exit

Never `/exit` a log-mode builder by hand. Use [guarded retirement](retire-builders.md#guarded-retirement)
while the pane is live. This procedure records an outside exit and replaces
capacity at a different path. It never opens, closes or types into panes.

1. From the configured Run-bound Main terminal, pause launches and lane changes.
   Keep the old worktree, launch journal and task-thread receipts in place,
   including tracked edits, local commits and untracked files. On the exact
   launch-bound Pad item, record owner or Main approval and the work and message
   custody in one comment:

   ```text
   TASK-N abandon: Launch: ID Seq: N
   Approved-By: Main — rationale and approval reference
   Next-Action: Inspect WIP in the old checkout and recover it locally before assigning TASK-N again.
   msg_123: Carry the outstanding instruction into the next brief.
   ```

   Add a disposition for each unacknowledged steering message, pending decision
   and recorded ready/needs-next message ID. Account for work and publication on the old
   branch before assigning that ref again. The command does not move branches,
   settle the thread, update Pad status or write to GitHub.
2. Record abandonment using the exact current ID and sequence:

   ```sh
   fleet --config CONFIG lane-slot abandon --slot OLD --launch ID --seq N --pad-comment COMMENT_ID
   ```

   Add `--pr NUMBER` only for an exact launch-branch merge on a `STARTED`
   launch. Omitting it records no completion, regardless of Pad status.
   `UNCONFIRMED` is never completion. Fleet requires complete local Orca rosters
   with the recorded pane absent, no live launch session or journal writer,
   and no armed or queued PR from the launch branch. Fleet holds Linux read
   leases on existing journal files through the append. If leases are
   unavailable, evidence is unknown or a thread send is ambiguous, stop and
   reconcile; do not retry blind. Success
   is `ABANDONED`, not `FREE`, PARK or FRESH-READY. Do not re-add `OLD`.
3. Create a different local Orca worktree under the project's lane policy,
   without starting an agent. The registered worktree must have no panes and
   no prior log for its path. Enroll it before configuring it:

   ```sh
   fleet --config CONFIG lane-slot enroll --slot NEW
   ```

   This writes `FREE` at sequence 1 but does not add capacity by itself.
4. After both receipts, replace `OLD` with `NEW` in `builder.slots`, keeping
   the old checkout and log. Verify `status` and `may-start` before resuming
   launches. Update the supervisor's config on its next approved restart.
   Between abandonment and the config edit, ordinary CLI commands refuse the
   old config. `lane-slot enroll` still works. `status --lane-log --json` can
   inspect the committed phase without admitting work.

If interrupted, preserve both paths and reconcile the receipts: a committed
`ABANDONED` needs no repeat; a committed `FREE` enrollment needs only the config
edit. An incomplete enrollment log is unavailable, not vacant; retain it and
choose another new path.
