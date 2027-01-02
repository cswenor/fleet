# Reattach a resumed builder

Use this when a builder's terminal died but its omp session was resumed with
`--resume` in a new terminal of the same slot. `fleet status` then shows the lane
as UNAVAILABLE ("Orca pane membership conflicts with the lane log"), and
`fleet thread` refuses for the builder. Never retire, relaunch or edit the lane
log for this.

1. Put your own new terminal into `coordinator.terminal` and bind your Run to it.
2. Check that the slot has one builder terminal and that it was resumed from this
   launch's own session log, with the same model, thinking, config and session
   folder. Close nothing that is running.
3. From the Main terminal:
   `fleet --config CONFIG reattach --slot SLOT --launch LAUNCH_ID`.
   It changes only the recorded terminal, command line and omp program file.
   Launch ID, session ID and history stay.
4. If it prints `set_aside_question`, the builder's open question was addressed
   to the old terminal and can no longer be closed. Have the builder ask it again.
5. Record the output on the builder's Pad task.

A refusal changes nothing; read its reason. If the command stopped halfway, run
the same line again. Afterwards the lane works as before, including retirement.
