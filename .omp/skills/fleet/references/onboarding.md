# Onboard / update a project

Owner chooses the project and rollout. No public registry publication without
owner approval. Use the Fleet source checkout and a clean target project; inspect
existing target files and preserve local customization before copying updates:

```sh
mkdir -p /path/to/project/.omp/skills/fleet
cp -R /path/to/fleet/.omp/skills/fleet/. /path/to/project/.omp/skills/fleet/
cp /path/to/fleet/.omp/unadvised-review.yml /path/to/project/.omp/unadvised-review.yml
# Initial adoption only; never overwrite configured fleet.yml on update:
cp -n /path/to/fleet/fleet.example.yml /path/to/project/fleet.yml
```

This is the install/update mechanism; no plugin or registry needed. Registry
publication is planned pending owner access; version metadata is not proof of a
published package. No registry scope or install spec is assigned yet.
Commit the entire skill folder (including `references/`) and the unchanged
review overlay with project policy. A copied skill is version-pinned until
explicitly updated; no symlink to a moving shared checkout.
Stock omp loads `<repo>/.omp/skills/<name>/SKILL.md`. Prove discovery in a fresh
session started inside the project: ask a workflow question without naming the
skill and retain its `SKILL.md` read, the routed reference read, and the answer.
File existence alone is not proof.

1. For a recovery-capable supervisor, keep a clean Fleet source checkout and
   install it with `pipx install --editable /absolute/path/to/fleet` (or run
   `pip install --editable /absolute/path/to/fleet` in the supervisor's venv).
   Configure the supervisor to use that installation. Non-editable installs
   can run Fleet but cannot use the source-checkout recovery procedure directly.
   Adopt the [Fleet decision-rights template](https://github.com/cswenor/fleet/blob/main/templates/AGENTS.decision-rights.md),
   filling project/Main/review/CI/approval bindings; point `builder.rules_file`
   at those project instructions. Have the target's `.github/review-policy.md`
   reference the bundled [shared review policy](review-policy.md) via
   `../.omp/skills/fleet/references/review-policy.md`. Keep only project-specific
   rules there: the threat model, required checks and publication constraints.
   Land the policy and matching recipe on the target before using them;
   in-flight reviews use the policy pinned by the target recipe.
2. Fill `fleet.yml`: repository, root, Orca repo ID, Pad workspace/status mapping,
   resolved model/thinking, configured reusable slots, disk/quota, coordinator and
   optional central URL/token *environment variable name*. Link the project to Pad.
   Use only configured lanes; never create extra worktrees or stash user changes.
3. Main creates/selects one project Run from its own dedicated Orca terminal and
   records Run + current terminal in private config. Builder lane terminals must
   remain unbound; bindings survive fresh sessions. Probes use separate owned
   scratch terminals, Run, config and state, closed afterward.
4. In legacy mode, use one active private config per repository for Main,
   builders and supervisor. Sharing its live launch, task-thread or supervisor
   state with a second config is unsupported. Keep private config and token
   EnvironmentFiles mode 0600, outside Git. Never embed token values in
   config/argv/images/Pad. Configure the service's private EnvironmentFile
   using the [Fleet README's host-specific instructions](https://github.com/cswenor/fleet/blob/main/README.md#connect-project-supervisors)
   if central is used.
5. From the project, inspect effective settings without printing unrelated config:
   `omp config list --json | jq 'with_entries(select(.key == "composer.predictions" or (.key | test("^(codex|claude)Resets\\.")))) | map_values(.value)'`.
   Require `composer.predictions` to be `false`: ghost text can look like a draft
   and block idle wakes. Require at least one `autoRedeem*` key per provider, all
   such values to be `no`, and `codexResets.expirySalvage` to be `false` where
   recognized. Also run
   `grep -n autoRedeem ~/.omp/agent/config.yml .omp/config.yml` and inspect the
   raw settings, including legacy keys absent from the current schema. Require
   every configured `autoRedeem*` to be `no`. Arrange authorized corrections
   before starting sessions; see [saved reset policy](quota-and-park.md)
   for processes still running a replaced binary.
6. Run `fleet status`, `fleet may-start --json`, then approved
   `fleet install-service` (delivery off). On Linux verify
   `systemctl --user is-active fleet-owner-project.service`; on macOS use the
   [LaunchAgent running-state and PID check](macos-onboarding.md). On both,
   verify a fresh snapshot and real CLI state, not just unit creation. Enable
   delivery with `install-service --deliver` only after Main's receiving wait
   is proven. This restarts that supervisor, not Orca/builders; obtain required
   project approval. Optional central ingestion/browser proof is separate;
   central outage must not stop local supervision.

On macOS also apply the [platform-specific steps](macos-onboarding.md).

## Find the installed Fleet checkout

Use the absolute Fleet source checkout the project supervisor actually runs.
Trace the running supervisor's `ExecStart` through its launcher and Python
environment; the interpreter must resolve `fleet` inside that clean Git
checkout. `WorkingDirectory` is the consumer project root, not Fleet source
evidence. The running process must have started **after** the checkout's last
HEAD change. On systemd compare `systemctl --user show -p ExecMainStartTimestamp UNIT`
with `git -C CHECKOUT reflog -1 --date=iso HEAD`, accounting for time zones.
An equal, newer or unknown HEAD-change timestamp, or an unverified checkout
or runbook, means **stop and ask Fleet Main**. Read the runbook in the verified
checkout and run Fleet steps with that checkout's code by absolute path.
Keep the checkout unchanged throughout the procedure.
Repointing an editable install without restarting its supervisor is an
out-of-band deployment change and is outside this procedure's contract.
For a non-editable install, Fleet Main must confirm a source checkout matching
the deployed Fleet revision and use its runbook and code for any owner-approved
recovery. Do not substitute a consumer checkout, a downloaded runbook, or a
different Fleet revision.
