# Replace an abandoned log-mode slot

Use this only with owner approval, from the configured Run-bound Main on the local Linux Orca host. It is for an **unfinished `STARTED`** or **`UNCONFIRMED`** disposable launch whose exact pane was positively witnessed closing outside Fleet. Missing inventory, transport loss, an unconfirmed startup, an ambiguous dispatch, or a stale screen cannot establish exit. Unknown means HOLD. For completed work use [completed outside-exit recovery](outside-exit.md); do not use abandonment for PARK, a pending retirement or a canonical result. Never type `/exit` into the builder.

## Freeze and record custody first

1. Keep the affected lane quiescent: no launch, pane/worktree change, WIP edit or thread mutation. Coordinate a freeze of the Pad item and its approval/custody comments. For host proof, check the exact process/session and detached helpers locally with sufficient visibility; a positive close witness plus corroborating inventory is required. No force or override. Old OMP files are retained for forensics, not sampled for abandonment or used for successor admission. A new or replaced inode in the old OMP directory cannot make the old log reusable or affect the new key. This does not make the old OMP directory immutable.
2. In Main's repository publication serialization, freeze GO, RELEASE, native arming (including `release: none`) and direct merge for the exact recorded repository and branch. Account for each existing authorization, authorized actor and initiated command, even from a prior Main. An issued but unconsumed GO/RELEASE must be surrendered or otherwise affirmatively inert; a lost reply or unconfirmed revocation is **not** drained. Confirm each actor has stopped and no arming/merge request can still take effect before checking GitHub. An unarmed snapshot is not a freeze. Do not have recovery write to GitHub. Hold the freeze through the commit; if interrupted, hold it through inspection of the committed fold. Do not restore an old authorization after `ABANDONED`; a successor needs new publication gates. Fleet checks Main's attestation and fresh native state; it cannot revoke an already issued permission or lock a direct `gh` call.
3. Preserve tracked WIP in a local commit with the owner's agreement. On the exact checkout, create `refs/heads/fleet-backup/TASK-N-LAUNCH_ID` at clean tracked HEAD without overwriting an existing ref. Do not push this ref or change the remote task branch. Leave all untracked files, the old checkout, OMP records and thread records in place. Resolve ambiguous sends/registration and account for every outstanding message; do not mark the Pad task done. If there are related tasks or external decisions, Main records what passes to the successor; a new launch doesn't inherit the old attempt or its approvals.

On the exact Pad item recorded at launch, use two distinct posted comments, first owner approval then Main custody. The configured Main verifies the actual owner approval and the evidence; the command reads fresh canonical Pad item and comment IDs and validates the following fields. A draft or a general approval is insufficient. Copy the following exact identity lines into **both** comments, with real values (no angle brackets):

```text
Slot: <absolute canonical path>
Worktree: <Orca worktree ID>
Launch: <launch ID>
Phase: <STARTED or UNCONFIRMED>
Seq: <current committed sequence>
Session: <OMP session ID>
Terminal: <Orca terminal handle>
Incarnation: <Orca incarnation ID>
Repo-ID: <GitHub repository ID recorded at launch>
Branch: <exact recorded task branch>
```

Start the owner approval comment with `TASK-N outside-exit owner approval`. The typed `Close: WITNESSED` field is the owner's positive attestation. Main verifies that the owner actually witnessed the exit and that the explanatory text agrees; Fleet does not interpret the meaning of that prose. After the identity lines include:

```text
Decision: APPROVED ABANDONMENT
Close: WITNESSED
Close-Evidence: <who positively witnessed the exact pane close, what they saw and when>
Attestation: FINAL
```

Start the Main custody comment with `TASK-N outside-exit Main custody`. After the identity lines include:

```text
Publication: FROZEN
GO: <NONE or DRAINED>
RELEASE: <NONE or DRAINED>
Armers: <NONE or DRAINED>
In-Flight: <NONE or DRAINED>
Publication-Evidence: <which permissions, actors and requests were checked and how they were drained>
Host: VERIFIED EXITED
Host-Evidence: <fresh non-secret host proof, including detached session owners>
Next-Action: <concrete next step for the unfinished task>
refs/heads/fleet-backup/TASK-N-LAUNCH_ID FULL_SHA
MESSAGE_ID: <concrete disposition for this exact outstanding message>
Attestation: FINAL
```

`Attestation: FINAL` must be the last line in both comments; use only the specified fields. `NONE` means positively none, not unknown. Give a disposition for every outstanding message recorded by Fleet. If other native messages still require a disposition, or Main cannot attest an entry, leave the lane held for owner-approved manual handling. Do not copy argv or raw logs into Pad.

[Publication grants](auto-merge.md) must be recorded before issuance on the launch-bound Pad item, including grants that were never used. If that record is incomplete or Main cannot establish a continuous freeze, leave the lane held. Fleet refuses a `MERGE GO PR` or `RELEASE PR` record on that item at or after owner approval, even with no live arming or queue entry. After any lapse in the freeze, do not reuse the previous approval or custody: obtain fresh attestations after restoring the freeze and draining permissions.

## Commit the fence, then enroll a different path

```sh
fleet --config CONFIG abandon-slot --slot OLD --launch LAUNCH_ID --seq N \
  --approval APPROVAL_COMMENT_ID --custody CUSTODY_COMMENT_ID
fleet --config CONFIG enroll-slot --slot NEW --replaces OLD
```

`abandon-slot` reads the exact current lease-held log, Pad approval/custody, GitHub arming/queue state, complete local Orca rosters and OMP lease/process inventory. It excludes concurrent `review-bot arm` commands in this project's log mode; a refused armer must not retry during the freeze. It appends **only** `ABANDONED`. It never reports completion, FRESH-READY, PARK or `FREE`, even if a partial PR merged. The old path is permanently unavailable to log-mode Fleet. Leave it configured until enrollment finishes; do not remove a slot merely to hide unresolved ownership. With a lost reply, inspect the exact log and record the committed sequence; do not append again. If no append committed, keep the slot held and refresh all evidence before any retry.

`enroll-slot` requires the `ABANDONED` predecessor still configured and the new path already registered in Orca for this repository. Use a genuinely new canonical path with no prior Fleet log or legacy lane use, no pane, no path aliases and no concurrent workspace changes. The command creates only a new log with its own `FREE` import; it does not create a checkout or pane, edit config, or launch a builder. Never delete or overwrite a preexisting log, including a partial enrollment after interruption. A path with an incomplete import is not available; inspect it read-only and use a different approved vacant path. After verifying the committed import, replace `OLD` with `NEW` in `builder.slots` under Main control. Never add `OLD` back. Normal explicit launch admission applies and generates a new launch ID, OMP session and journal directory. Before resuming the old task, Main hands off the preserved work from the backup ref and explicitly reconciles branch custody; do not move or discard the old checkout as an enrollment side effect.

Record the old and new paths, event sequences, approval/custody IDs and WIP ref on Pad. This procedure never grants shared rollout approval.
