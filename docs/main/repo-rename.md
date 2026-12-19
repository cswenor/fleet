# Rename or transfer a log-mode repository

This Linux systemd procedure moves one **quiescent log-mode** project on the
same host. Keep checkout and slot paths, Orca and Pad bindings, and journals.
For legacy projects, [disposition claims on the pinned prior build](lane-cutover.md#quiesce-and-retire-under-legacy-authority)
and [complete the cutover under the old name](lane-cutover.md#import-verify-then-switch)
first. If GitHub already moved the repository and a legacy disposition cannot
be proven, hold and escalate; do not switch authority to clear old claims.
Do not use the historical `install-service --deliver` path.

1. **Drain under the old name.** Main coordinates with the affected project's
   Main, obtains owner approval for the move and affected service changes, and
   pauses new launches. Finish current work and use
   [log-mode retirement](../design/lane-event-log.md#disposable-log-mode-retire-and-launch);
   do not interrupt builders. Resolve queued merges, pending decisions and
   ambiguous native actions. Require valid `FREE` folds and fresh complete Orca
   inventory showing the same worktrees with no builder panes. Disposition
   any parked resumes or same-ref continuations tied to the old slug and
   outstanding handoff requests; `FREE` alone does not do that. Keep branches
   and Pad evidence. Freeze publication and remaining Fleet writers, and let
   all in-flight commands, including PR watches, finish before changing GitHub.
2. **Capture the source and stop only its supervisor.** Record the GitHub.com
   numeric ID and canonical name of the old repository:

   ```sh
   gh api --hostname github.com "repos/$OLD_REPO" --jq '{id, full_name}'
   ```

   If GitHub has already moved it, require a trusted pre-move record of that
   ID. Determine the old unit's effective state home: `serve --state-home`
   wins; otherwise use its effective `XDG_STATE_HOME` (default `$HOME/.local/state`).
   Match that absolute root to the existing journals and old snapshot, not
   an interactive shell default. Do not dump the service environment. Before
   changing GitHub, require systemd 255+ on both the client and user manager
   and verify the installing shell and user manager agree on both XDG homes.
   The agreed `XDG_STATE_HOME` must be the one containing the journals. Do not
   change the shared user manager environment to force an install. Identify the
   old and new unit names; Fleet replaces `/` with `-` for ordinary slugs.
   If the names coincide or the new name is already provisioned, stop for a
   separate reviewed unit plan. Disable and stop only the old unit; confirm
   it is inactive with no pending job. Privately back up the config, unit and
   drop-ins, and the complete now-quiescent project state. Record lane journal
   hashes and folded sequences before moving.
3. **Verify the move and update bindings.** After the approved GitHub change,
   query `repos/$NEW_REPO` directly on `github.com` with the command above:
   require the recorded ID and the intended canonical `full_name`. Do not
   proceed after a mismatch or failed lookup. In the same state home, move
   `fleet/OLDOWNER--NAME` to `fleet/NEWOWNER--NAME` as a directory; refuse any
   existing destination, including a symlink. Do not leave a live alias or
   rewrite events or their historical absolute paths. Keep the private config
   path and `lane_log: log`, update `repo:` to the canonical slug, and update
   `origin` in the root and every lane, preserving transport and unrelated
   remotes. Verify effective fetch and push URLs; shared Git config may
   already have updated the lanes.
4. **Preserve App auth and provision an observation-only unit.** If
   `github.read_auth` was configured, keep it required. For a transfer to
   another owner, configure that owner's approved `installation_id` and the
   matching private `app_env_file`. The
   [read App](github-watch.md#github-read-identity-and-budgets) must be active,
   select only the moved repository, and retain every required read grant.
   Separately verify any configured Review Bot Apps and live protection before
   resuming publication.

   Use the pinned log-mode Fleet executable on `PATH`. Set `STATE_HOME` to
   the verified absolute state home from step 2 and `CONFIG` to the canonical
   private config. Recheck the agreed XDG homes before installing:

   ```sh
   XDG_STATE_HOME="$STATE_HOME" fleet --config "$CONFIG" install-service
   ```

   Retain the approved private `--environment-file PATH` if used. This starts
   a **new** unit, not an in-place reinstall. Verify its effective `ExecStart`
   has the intended config and `serve --no-deliver --require-log-mode --state-home`
   with the exact state home containing the moved journals. Use that same
   `XDG_STATE_HOME` for Main and future builders, including their Orca terminal
   shells. An `EnvironmentFile` setting alone cannot override `--state-home`.
   If Central pushes were enabled, coordinate the new slug and token binding and
   restore [opt-in pushes](../../README.md#connect-project-supervisors) with
   an approved project-only drop-in/restart. Retain all the arguments above.
5. **Verify before unfreezing.** Require the old unit still inactive and the new
   unit active. At the moved state path, require `snapshot.json` from a
   successful GitHub collection started after new-unit activation, with the
   canonical `repo` and `.github.repo_id` equal to the original ID. Verify
   `status --json` has no errors, reports `.github_snapshot.source: fresh`,
   and projects every lane `FREE` at its original sequence. Verify journal
   hashes and compare with fresh Orca inventory. Verify a fresh Central receipt
   under the new slug if enabled.

   With a configured read App, the snapshot's `.github_auth` reports only the
   last identity, not the identity used throughout collection. Require the
   intended `app_installation` there **and** verify a full collection
   (`.github.full_collection: true`) from the new unit. Use the private
   `github-usage.json` in the moved directory, not the top-ten summary:
   match `kind: supervisor`, the new unit's `MainPID`, the new slug and the
   minute buckets spanning the collection. Require attributable requests
   (`rest`, `graphql` or `not_modified` counts) under the intended
   `app_installation:<installation_id>` and no requests under stock, unknown
   or another installation. Check the unit's journal for request attribution
   errors without sharing raw logs. Hold if the unit restarted, attribution
   is truncated, or the collection cannot be accounted for. A successful
   stock fallback does not qualify.

   From Main with the pinned state home, require `may_start: true` from plain
   `fleet --config "$CONFIG" may-start --json`. Its live lookup requires the
   configured App, or stock credentials if no App is configured. This is
   separate from supervisor collection and does not report the live ID.
   **Immediately before unfreezing**, repeat the direct GitHub.com lookup of
   `repos/$NEW_REPO`. Compare both `full_name` and numeric ID to the intended
   slug and original ID, not only to a snapshot by slug. Keep GitHub name and
   ownership changes frozen through resumption. A missing or mismatched
   observation blocks resumption. Then re-arm watches for the new slug;
   initial events can recur. Keep the old unit disabled and archive its
   definition after verification.

On failure or unknown outcome, keep the old unit disabled and lifecycle writers
frozen. If the replacement used the wrong state home, stop it and retain both
trees for reconciliation. Before retrying, account for the actual GitHub name
and ID, loaded unit, App installation, paths and journal sequences. Never merge
state trees, start both units, or restore old state over later writes. Reverting
the local config is not rollback while GitHub still serves the new name; agree
on recovery with Main and the owner.
