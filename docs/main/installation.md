# Install, deploy and report Fleet

## Install, production and reporting

If `lane_log: legacy` is set or omitted, do not upgrade, reinstall or rename
with current Fleet. On Linux first [quiesce, drain and disposition under the
pinned prior revision](lane-cutover.md#quiesce-and-retire-under-legacy-authority),
then complete the log cutover. Builder hosts are Linux-only; existing macOS
installations stay on their prior pinned release.

For an existing log-mode unit, preserve `serve --no-deliver` and its private
environment-file drop-in. Follow the [unit configuration and verification
steps](lane-cutover.md#import-verify-then-switch) for an approved project-only
restart; do not run `install-service` over an existing unit. Check active
status and a fresh snapshot, not unit existence. Do not print the private
environment file or systemd's full environment.

In legacy mode, maintain one active private config per repository and use its
path for the supervisor, Main and builders. Keep backups offline. A different
`--config` path does not isolate a repository's launch, thread or supervisor
state; do not point another config at that state.

the central host page: https://central.example.ts.net:8443/ ; fleet drill-down:
https://central.example.ts.net:8443/project/cswenor%2Ffleet . the PaaS app
`yktqfo8prpciui09gm2i4763` owns central; supervisors remain systemd on their hosts.
Register distinct runtime-only token/environment name per project, update central
allowlist and compose environment, preserve SQLite volume. Auto-deploy is off on
the affected the PaaS release; sanitize scoped sensitive hidden deployment command
fields after rollout and rotate any exposed key before sharing logs. README has
network/security/install contract. Never print credentials or raw env/deploy logs.

Report through [Hestia's mailbox](../../.omp/skills/fleet/SKILL.md#contact):
conclusion, merged PR + exact CI/reviewer receipts, real exercised surface,
blocker/decision needed, next task. No speculative savings claims. Keep Pad task
evidence compact, roadmap phase links current, lessons dated in DOC-19.
Use the same mailbox to ask which projects to roll out to and in what order.
Get approval BEFORE spending saved resets. Coordinate Project Alpha-only
requests through Project Alpha Main, not its lanes.

## Installation evidence

- Setup [PR12](https://github.com/cswenor/fleet/pull/12) and knowledge
  [PR13](https://github.com/cswenor/fleet/pull/13) merged after fresh independent
  unadvised read-only Sol reviews and green CI runs 42240339663 / 42240526182.
- 29 tests passed. Disconnected/unknown slot safety regressions failed before and
  passed after correction; actual CLI refused launch into the live setup lane.
  Installed `fleet --config ~/.config/fleet/fleet.yml status` returned real PRs,
  commits, queue, Sol builder, ready second-slot shell, quota and disk, no errors.
- `fleet-cswenor-fleet.service` installed through `fleet install-service --deliver`,
  active/running, NRestarts=0; Project Alpha supervisor also remained active. Private
  fleet.yml and fleet.env mode 0600; private config equals committed host binding.
- the central host the PaaS deployment **7cvqslleuekhbaxt1fpoobg6**, commit
  **6c6cb97b0ff12b49fedcecd284e0a397144bcf4c**, finished healthy. Browser verified
  **example-org/project-alpha and cswenor/fleet both LIVE**, plus fleet drill-down and
  snapshot history. Distinct runtime-only token registered, no token logged.
  Two sensitive deploy-key fields were sanitized; retained key rotated and
  previous GitHub deploy key revoked; new read-only key authenticated main.
  Automatic/preview deployments remain off. SQLite volume preserved.
- Pad resolves fleet from the stable checkout and both slots; PLAN-9 links
  historical elsewhere PLAN-2685 both ways, with TASK-10..18 and DOC-19.
  Supervisor PR events were observed queued in the reserved Main Run.
- Reserved coordinator remained a verified idle shell after installation:
  **Main was not started**. No Orca restart verification was attempted. Runtime
  receipts and the startup handover are also on elsewhere TASK-2694/fleet PLAN-9.

### Rehearse lane-log migration and rollback

**Disposable rehearsal only.** Log mode lacks `restart` and `serve` requires
`--no-deliver`. Plain `may-start`
checks [launch preflight](../design/lane-event-log.md#disposable-supervisor-projection),
not the history-only preview used in this rehearsal. Do not change a live
config or install/restart a service from this procedure. Main owns any later
cutover and obtains owner approval for
rollout and rollback. See [the lane-log contract](../design/lane-event-log.md#legacy-import-and-cutover)
and the [Main-only live cutover runbook](lane-cutover.md).

1. **Quiesce before copying.** Main freezes launches, retirement, reconciliation,
   thread/steering mutations, hooks and supervisor writes for the source project.
   Drain outstanding decisions and native deliveries by the
   [legacy procedure](task-threads.md#pending-legacy-decisions-across-a-fleet-upgrade).
   Do not interrupt a builder to meet the window. Wait for in-flight commands
   to finish, including background jobs; stop if any writer or native outcome
   is unknown. Use a disposable source for the rehearsal. Save its original
   config and state privately. Keep the same repo, canonical slot paths and
   builder cap in the disposable config used for previews.
2. **Copy once, then import.** Use a fresh private directory and private
   `XDG_STATE_HOME`. Copy every existing receipt named below from the
   quiescent source; preserve intentional absences. Never copy a live tree
   under an alias, copy existing slot logs, or omit a claim to get `FREE`.
   Run from the checkout of the exact Fleet revision being rehearsed, with
   `CONFIG` the absolute disposable legacy config and `SOURCE` its existing,
   canonical quiescent state directory. Use the source's original
   `XDG_STATE_HOME` (leave it unset if that source used the default).

   ```bash
   umask 077
   DRILL=$(mktemp -d) &&
   COPY="$DRILL/xdg/fleet/${SOURCE##*/}" &&
   python3 -c 'from pathlib import Path
   import shutil, stat, sys
   from fleet.config import load
   c = load(sys.argv[1], require_orca=False)
   source, dest = map(Path, sys.argv[2:])
   if (c.get("lane_log", "legacy") != "legacy" or
       source != Path(c["_state"]) or source != source.resolve(strict=True) or not source.is_dir()):
       sys.exit("SOURCE must be the configured existing canonical legacy state root")
   dest.mkdir(parents=True)
   for name in ("launches", "last-launch", "launch-preparations", "retirements",
                "supervisor", "reconciliations", "parks", "park-reconciliations", "stops",
                "lane-cutover"):
       receipt = source / (name + ".json")
       try:
           mode = receipt.lstat().st_mode
       except FileNotFoundError:
           continue
       if not stat.S_ISREG(mode):
           sys.exit(f"Nonregular legacy receipt: {receipt.name}")
       shutil.copy2(receipt, dest)' "$CONFIG" "$SOURCE" "$COPY"
   ```

   Stop on any copy error or incomplete source. Still using the original
   `XDG_STATE_HOME`, run the importer below. It writes to `COPY`, not `SOURCE`.
   Do not use `COPY` as the configured state directory for the import itself.
   Configured-only import remains file-only. With former slots, the importer
   requires both existing canonical supervisor and launcher leases, matching
   canonical claims and Main disposition, and a fresh complete Orca roster.
   A held or missing lease, incomplete roster or matching pane refuses before
   any scratch lane log is written. Keep the supervisor inactive and other
   writers and native actions frozen through the authority switch.

   ```bash
   python3 -c 'import json, sys
   from fleet.config import load
   from fleet.lane_import import import_legacy
   rows = import_legacy(load(sys.argv[1], require_orca=False), sys.argv[2])
   print(json.dumps(rows, indent=2))
   sys.exit(any(row["phase"] == "UNAVAILABLE" for row in rows.values()))' "$CONFIG" "$COPY"
   ```

   On any failed or partial import, keep the artifacts and use a fresh copy.
   Do not resume a partial import or edit a receipt or fold to clear it.
3. **Compare file and native evidence before changing authority.**

   ```bash
   XDG_STATE_HOME="$DRILL/xdg" python3 -m fleet.cli --config "$CONFIG" status --lane-log --json
   XDG_STATE_HOME="$DRILL/xdg" python3 -m fleet.cli --config "$CONFIG" may-start --lane-log --json
   ```

   Record each command's exit code and each slot's phase, last event and
   sequence. A fresh import is sequence 1. `LEGACY_UNRESOLVED` and
   `LEGACY_INPUT_PENDING` count as occupied and withhold the capacity preview.
   Missing or invalid folds also withhold it. `FREE` proves only that the
   copy has no claims or has a matching legacy attestation. Compare with
   complete stock Orca worktree and terminal inventories in the same runtime;
   require one exact registered
   worktree and no panes in each `FREE` slot, including no ready shell.
   Unknown liveness, a conflict, or a retained claim stops the rehearsal
   before switching. Reconcile native outcomes under **legacy** authority if
   possible, then capture a new quiescent copy. Historical receipts still
   hold without an exact [legacy cutover attestation](lane-cutover.md#dispose-of-legacy-claims).
   Log-mode `reconcile` cannot resolve them. If claims remain, keep legacy
   authority and escalate to Main; do not delete, rewrite or bypass them.
4. **Exercise observation, then switch back before any lifecycle write.**
   Only on the verified disposable copy, keep the legacy config as a backup
   while using a temporary config with `lane_log: log`. Against the same
   `DRILL/xdg`, compare plain `status --json` with the preview, including its
   inventory-checked lane projection. Keep launch, retire, reconcile,
   thread writes, native sends/acknowledgements and delivery disabled.
   This rehearses authority selection, not admission. Before returning to
   the original legacy config, verify again that writers are stopped,
   the copied legacy receipts and imported sequences are unchanged, and
   fresh native observations show the same worktrees and no new pane,
   pending input or delivery. Run plain `status --json` with the original
   config against the same disposable state root; it no longer projects
   lane logs. Retain both histories and record the mode, sequence, inventory
   evidence and any refusal. Neither status path authorizes launch.

For a later **owner-approved** rollback, apply the same quiescence and native
reconciliation barrier before legacy writers resume. An unchanged rehearsal
copy is not a reverse migration: after log-mode work, the old legacy receipts
are stale. Keep both authorities stopped if log/native/Pad or delivery effects
are unaccounted for. There is no reverse importer; do not restore an old
snapshot over new work, replay uncertain input, or restore legacy admission
while log-only ownership or outstanding work lacks a legacy disposition.

### Repository name reuse

A case-only state directory match is not proof of repository identity. If the
config refers to the same repository, restore the repo spelling in the error.
If a different repository reused the name, do not point it at the old state.

Use a separate private `XDG_STATE_HOME` for the new project's CLI invocations
and supervisor, set consistently before either starts. On Linux, supply it in
the new supervisor's private `EnvironmentFile` and in the shell that runs its
Fleet commands. Alternatively, once the old project's supervisor and all
state-using lanes are quiescent, archive its state directory outside the
`$XDG_STATE_HOME/fleet` parent (default `~/.local/state/fleet`) before starting
the new project. Fleet never moves or merges the retired state automatically.

### Repo moved or renamed

**Linux log mode only.** Keep the active Fleet pin for a rename; do not copy
the skill or replace the package. Verify the installer and new unit resolve
to that same build. If still in legacy mode (including an omitted setting),
hold the rename. Use the [pinned cutover](lane-cutover.md)
under the old identity to disposition legacy work before proceeding. If GitHub
already moved the repo and outstanding work cannot be retired under its recorded
identity, stop and escalate to Fleet Main; do not rewrite receipts.

`status` reports `repo moved/renamed` when GitHub's `full_name` differs from
configured `repo` (case-insensitive). A redirect or unavailable identity is
not proof that the destination is the same repository. Fleet does not
rewrite configuration or re-key state automatically.

1. With owner approval, freeze new launches. Before the GitHub rename, finish
   or durably park work, settle threads and use [guarded log-mode retirement](../design/lane-event-log.md#disposable-log-mode-retire-and-launch)
   on every active launch under the old slug. Require all configured lanes
   `FREE` with inventory-checked vacancy and no unresolved lifecycle effects.
   Finish builder PRs and their watches. Record the GitHub repository ID and
   verify a distinct, unused state path and unit name on a host meeting the
   [new log-unit prerequisites](../../README.md#supervisor-and-launch).
   Freeze remaining Fleet writers, then stop and disable only the old unit:
   `systemctl --user disable --now fleet-OLDOWNER-NAME.service`.
2. Rename or transfer on GitHub, then verify the canonical new name and the
   unchanged repository ID. Keep private backups. Move the real state directory under
   `${XDG_STATE_HOME:-$HOME/.local/state}/fleet/` from `OLDOWNER--NAME` to
   `NEWOWNER--NAME`; refuse an existing destination, including a symlink.
   Preserve the journals and locks together. Keep an old-path compatibility
   symlink if historical receipts reference absolute artifact paths there;
   the configured new path must remain a real directory.
3. Set private `repo:` to the canonical name, keeping `lane_log: log`, slot
   paths and Pad binding. Update `origin` in the project root and each lane
   with `git remote set-url origin NEW_URL`, preserving transport and other
   remotes.
4. Install the distinct new unit with `fleet --config CONFIG install-service`
   **without `--deliver`**, retaining the private `--environment-file PATH`
   if used. Never run both project supervisors. If the project already
   publishes to Central, coordinate the approved new slug's Central
   allowlist and token binding. Restore `--push-status` in an `ExecStart`
   override that keeps all installer arguments, including `serve --no-deliver`
   and the pinned state home. Reload and restart only the new unit; require
   a fresh Central snapshot for the new slug before thawing.
5. Verify effective `serve --no-deliver`, a fresh local snapshot for the new
   slug and same repository ID, and `status --json` with no errors and
   inventory-checked free lanes. Only then remove the obsolete unit and its
   own drop-ins, reload the user manager and thaw launches. If any check
   fails, keep launches frozen and reconcile before retrying.
