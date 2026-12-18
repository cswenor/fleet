# macOS onboarding boundary

macOS is not a Fleet builder host. Existing macOS installations stay on
their prior pinned revision: do not upgrade, reinstall or rename them with
current Fleet. The [pinned lane cutover](https://github.com/cswenor/fleet/blob/main/docs/main/lane-cutover.md)
is Linux-only. The LaunchAgent instructions below describe the prior pinned
release, not a way to activate a candidate build.

The LaunchAgent backend and macOS CI do not replace actual-host acceptance.
Obtain owner-approved host access; never borrow a Mac merely because SSH
discovery lists it. Linux still uses systemd unchanged.
On macOS, install Python >=3.11/PyYAML, omp, gh, pad and Orca's CLI, authenticate
the tools, and use actual Mac project/lane paths. Explicit `orca:` or
`ORCA_CLI_COMMAND` wins; default discovery uses macOS `orca`, Linux `orca-ide`
(never Linux bare `orca`). The installing PATH must resolve the required tools.

Use `fleet ... install-service --environment-file /absolute/private/project.env`
(delivery off until Main wait proof). Only PATH enters the plist; tokens are read
at process startup from the private file. Strict literal `KEY=value`, optional
matching outer quotes, full-line comments/blank lines; no escaping, shell
expansion/execution or multiline values. File must be owned, regular, exactly
0600 and not a final symlink; checks repeat on startup. Do not print token values.
The same literal subset works in Linux systemd files. Central also uses this
loader on macOS, plus its existing HTTP readiness.

Plist: `~/Library/LaunchAgents/fleet-owner-project.plist`; label is the Linux unit
without `.service`. Installer uses `launchctl bootstrap gui/UID`, bootouts only
that existing label on reinstall, and requires running state + positive PID.
No sudo/system daemon/domain fallback. Inspect `launchctl print gui/UID/LABEL`
privately (raw output may contain secrets). `launchctl bootout gui/UID/LABEL`
stops only the approved supervisor; no builder/Orca restart. Login is required;
state stays under XDG_STATE_HOME / ~/.local/state.

Historical macOS builder acceptance applied to the prior release only. For
outstanding legacy state, preserve receipts and ask Fleet Main for an
owner-approved disposition on the pinned revision; do not start a builder.

Apply the [common adoption steps](onboarding.md) as well.
