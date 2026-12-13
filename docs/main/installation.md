# Install, deploy and report Fleet

## Install, production and reporting

`fleet install-service --deliver` from the private config installs only
`fleet-cswenor-fleet.service`, not central or Project Alpha. The private mode-0600
`~/.config/fleet/fleet.env` supplies `FLEET_SELF_TOKEN` via a systemd drop-in.
Never print that file or systemd's full Environment. Reinstall applies changed
service arguments. Check active status and fresh snapshot push, not unit existence.

Before upgrading Fleet, [drain pending legacy decisions](task-threads.md#pending-legacy-decisions-across-a-fleet-upgrade).
Use the same procedure after upgrade if a decision remained pending.

the central host page: https://central.example.ts.net:8443/ ; fleet drill-down:
https://central.example.ts.net:8443/project/cswenor%2Ffleet . the PaaS app
`yktqfo8prpciui09gm2i4763` owns central; supervisors remain systemd on their hosts.
Register distinct runtime-only token/environment name per project, update central
allowlist and compose environment, preserve SQLite volume. Auto-deploy is off on
the affected the PaaS release; sanitize scoped sensitive hidden deployment command
fields after rollout and rotate any exposed key before sharing logs. README has
network/security/install contract. Never print credentials or raw env/deploy logs.

Report to owner: conclusion, merged PR + exact CI/reviewer receipts, real exercised
surface, blocker/decision needed, next task. No speculative savings claims. Keep
Pad task evidence compact, roadmap phase links current, lessons dated in DOC-19.
Ask owner which additional projects and order; get approval BEFORE spending saved
resets. Coordinate Project Alpha-only requests through Project Alpha Main, not its lanes.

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

REST follows GitHub repository redirects; completion searches using `repo:` do
not. `status` reports `repo moved/renamed` when GitHub's `full_name` differs
from configured `repo` (case-insensitive); restart reports the same diagnosis
when its merged-PR search misses. Unavailable identity is not proof of a move.
Fleet never rewrites configuration or re-keys state automatically.

Main coordinates this Linux migration with the project's Main and obtains any
required service-restart approval. Pause launches and commands that write Fleet
state during the move; do not interrupt builders:

1. Stop and disable only the old supervisor:
   `systemctl --user disable --now fleet-OLDOWNER-NAME.service`.
2. Move the real state directory under `${XDG_STATE_HOME:-$HOME/.local/state}/fleet/`
   from `OLDOWNER--NAME` to `NEWOWNER--NAME` with `mv`; refuse an existing
   destination rather than merging state. Immediately create a compatibility
   symlink at the old path pointing to the new real directory. Launch receipts
   retain absolute session/overlay/prompt paths, and running omp sessions still
   write to their original session directories. Keep the compat symlink until
   every launch recorded before the move is retired. Fleet refuses symlinks
   only for the configured state directory: the new path must remain real.
3. Edit only `repo:` in the private config to the canonical GitHub full name;
   retain permissions and other project settings.
4. Run `fleet --config CONFIG install-service --deliver`, retaining the existing
   `--environment-file PATH` if used. The new repo produces a new unit name.
   Confirm it is active; remove only the old unit file from
   `${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/`, then run
   `systemctl --user daemon-reload`. Never run both supervisors against the state.
5. Run `git remote set-url origin NEW_URL` in the project root and each configured
   lane, preserving the existing SSH/HTTPS transport and unrelated remotes.
6. Verify `fleet --config CONFIG status --json` has `errors: []`, the new unit
   is active and state/receipts survived. At the next eligible finished lane,
   verify a normal guarded `fleet --config CONFIG restart NEXT --slot SLOT
   --finished-ref OLD` succeeds. A move does not waive retirement or launch gates.
