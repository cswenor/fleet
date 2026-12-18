# Onboard / update a project

For a brand-new Linux project, use [ship-first setup](#setting-up-a-new-project).
Builder hosts are Linux-only. **On macOS, stop here**: use the
[pinned host procedure](macos-onboarding.md), not the copy or package commands
below. Existing installs stay on their prior pin.

For an existing Linux project with `lane_log: legacy` (including an omitted
setting), **stop before upgrading, reinstalling or renaming**. Quiesce, drain
and disposition legacy state with the
[pinned prior Fleet revision](https://github.com/cswenor/fleet/blob/main/docs/main/lane-cutover.md#quiesce-and-retire-under-legacy-authority),
then finish the cutover before using current Fleet.

**Rename only:** keep the active Fleet pin and skip the copy and package
commands below. [Log-mode renames are held](https://github.com/cswenor/fleet/blob/main/docs/main/installation.md#repo-moved-or-renamed)
pending a reviewed procedure.

Preserve the project's decision rights, local customization and lane history.
Owner chooses the project and rollout. No public registry publication without
owner approval. Use the Fleet source checkout and a clean target project:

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

1. Install Fleet with `pipx install /path/to/fleet` (or a venv + `pip install`).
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
6. For an existing Linux log-mode project, keep the observation-only unit
   (`serve --no-deliver`). Do not reinstall it. Use the [unit configuration
   and verification steps](https://github.com/cswenor/fleet/blob/main/docs/main/lane-cutover.md#import-verify-then-switch)
   for an approved project-only restart.

## Setting up a new project

One operator (Fleet Main) sets up a project; never run two setups for the same repository at once.

Ask through [Hestia's mailbox](../SKILL.md#contact) only for the GitHub
organization, visibility and product (including any non-negotiables). Derive the repo slug and
record those answers as scope. Default everything within that scope: Main
chooses stack, integrations, deployment and scope within the plan. No
owner questionnaire or launch hold for Main-owned decisions. If later work
actually requires spending, accounts/credentials or a change to a product
non-negotiable, get that approval for the affected work only. This is not
permission for paid resources, a shared-runtime restart or a cross-project rollout.

1. **Seed Pad and instructions before any project agent session.** Bootstrap
   the project's Pad workspace with a plan, process lessons and an actionable
   first task; set `workspace` in the repo's `.pad.toml`. Install Fleet from the
   pinned source checkout as above. Copy the
   contents of [`templates/new-project`](../templates/new-project/) to the
   new repository root, including dot directories, and install the skill and
   unchanged unadvised overlay as above. Render the `{{…}}` bindings: project
   slug, Pad workspace, private Fleet config path, plan/lessons refs and CI
   check names. Main writes `docs/design-brief.md` from the product answer,
   naming its non-negotiables and choosing the stack, toolchain and verification.
   From the same product description, Main fills the **Threat model** in
   [`.github/review-policy.md`](../templates/new-project/.github/review-policy.md)
   before seeding `main`: name the actors, protected assets and trust boundaries,
   trusted infrastructure, and out-of-scope compromises. Do not copy another
   project's assumptions or leave any of the three bindings unfilled. Main owns
   the declaration; a review-policy edit needs an owner `Gate:` only if it
   changes a non-negotiable. Keep the root instructions, OMP router and separate
   decision-rights doc. Before **any** agent session (even a discovery probe),
   verify the checked-in `.omp/config.yml` pins `autoRedeem`, `autoRedeem5h`,
   `autoRedeemWeekly` and `autoRedeemFable` to quoted `'no'` for both
   `codexResets` and `claudeResets`, and `codexResets.expirySalvage: false`.
   Check the effective settings and raw legacy keys as above; do not start if
   an override can spend. Keep `composer.predictions: false`.
2. **Seed GitHub.** Create the repo in the confirmed organization and
   visibility, with `main` and the rendered policy as the target.
   Bring up CI with the real stack build/test
   commands; no speculative keyword greps. For a docs-only seed with no
   stack yet, check committed changes for whitespace, not a pretend build.
   On PRs check out the PR head (`github.event.pull_request.head.sha` in
   GitHub Actions) with full history and set `CI_BASE` to the PR's base SHA
   (`github.event.pull_request.base.sha`). Run
   `git diff --check "${CI_BASE:?missing PR base SHA}"...HEAD`; a missing
   or unfetched base fails CI. On `main` pushes check the committed tree with
   `git diff --check "$(git hash-object -t tree /dev/null)" HEAD`.
   Protect `main` with squash-only PRs, strict required CI
   using the actual check producer, and no force push, deletion or bypass.
   Verify the live rules and check names. Default to manual publication:
   independent review, required CI and exact-head Main GO; no Review Bot
   or automatic arming. Only P0/P1 findings block; log smaller issues as
   Pad follow-ups. An independent WITHHOLD still blocks until Main resolves
   it; severity labels don't waive it. Required gates and product invariants still apply.
3. **Register only the project's two lanes.** Use the stock Orca CLI guide.
   Register the checkout with `orca repo add --path "$ROOT" --json`. From a
   dedicated Main shell at that root, create and bind one project Run with
   `orca orchestration run-create --objective "$PRODUCT" --json`. Use the
   observed repo ID, Main terminal and Run, not IDs copied from another project.
   Run `orca worktree create --repo "id:$REPO_ID" --no-parent --name "$LANE1" --json`
   once for the first lane and once with `"$LANE2"` for the second, without an
   agent. Record the exact paths. Close the shells Orca auto-creates in those
   lanes with `orca terminal close --terminal HANDLE --json` only after verifying
   the exact pane is a clean unused Run-unbound shell with no child or jobs.
   Re-list with `orca worktree list --repo "id:$REPO_ID" --json` and
   `orca terminal list --limit 1000 --json`; require a complete roster with
   one exact worktree and no panes in each lane. Keep the Main shell.
4. **Create the new project's private config and empty lane history.** Fill
   the sample's project/Pad/Orca bindings, set `lane_log: log`,
   `publication.mode: manual`, `builder.max: 2`,
   `builder.rules_file: .omp/AGENTS.md`, and the two exact slot paths.
   Keep the default Sol medium builder and no Review Bot or Central by
   default. Use the log-mode builder prompt rather than copying a legacy
   footer with wake, reopen or restart instructions; remove the example
   `builder.footer` and keep Fleet's generated log-mode directions. Keep the
   live config outside Git at mode 0600 and credentials out of config files.
   For a genuinely new project, with no legacy state or running supervisor,
   seed from an **empty** private scratch directory on the same host. For a
   project with prior state use the approved migration path; never seed empty
   logs over existing state. Run from the pinned Fleet source checkout in the
   setup shell, not a subprocess. If `python3` on `PATH` is not the interpreter
   for that Fleet install, set `FLEET_PYTHON` to the absolute interpreter path:

   ```bash
   umask 077
   [ -n "${XDG_STATE_HOME:-}" ] || unset XDG_STATE_HOME
   FLEET_PYTHON=${FLEET_PYTHON:-python3}
    STATE=$("$FLEET_PYTHON" -c 'import sys
   from fleet.config import load
   print(load(sys.argv[1], require_orca=False)["_state"])' "$CONFIG") &&
    mkdir -m 0700 -p "$(dirname "$STATE")" &&
    "$FLEET_PYTHON" -c 'from pathlib import Path
   import sys
   dest = Path(sys.argv[1])
   if any(p.name.casefold() == dest.name.casefold() for p in dest.parent.iterdir()):
       sys.exit("Fleet state name already exists; stop and follow Repository name reuse")' "$STATE" &&
    mkdir -m 0700 "$STATE" &&
    SCRATCH=$(mktemp -d) &&
    "$FLEET_PYTHON" -c 'import json, sys
   from fleet.config import load
   from fleet.lane_import import import_legacy
   c = load(sys.argv[1], require_orca=False)
   rows = import_legacy(c, sys.argv[2])
   print(json.dumps(rows, indent=2))
   sys.exit(not rows or any(r != {"phase": "FREE", "seq": 1} for r in rows.values()))' \
     "$CONFIG" "$SCRATCH" &&
   install -m 0600 "$SCRATCH"/slot-*.jsonl "$SCRATCH"/slot-*.lock "$STATE/"
   ```

   `CONFIG` is absolute. Fleet resolves the destination from that config;
   the bootstrap unsets an exported-empty `XDG_STATE_HOME` to use `~/.local/state`.
   Keep that setting (unset, or the same absolute override) for later Fleet
   commands and the supervisor. Do not normalize the environment of an existing
   project as part of this bootstrap.
   Reject any existing exact or case-only state name, even a dangling symlink;
   follow [Repository name reuse](https://github.com/cswenor/fleet/blob/main/docs/main/installation.md#repository-name-reuse)
   instead of seeding. The final `mkdir` also refuses an exact path that
   appeared after the check. Verify both log/lock pairs; stop on partial setup
   and reconcile before starting a writer.
5. **Verify vacancy and activate the new supervisor.** Run
   `fleet --config "$CONFIG" status --json`. Require both `.lane_log.lanes[]`
   to be `FREE` at sequence 1, no lane errors, and
   `.lane_log.lane_capacity_available == true`. File-only FREE is not enough.
   The invoking shell and systemd user manager must resolve the same
   `XDG_CONFIG_HOME` and `XDG_STATE_HOME`; the service pins the verified state root.
   For a brand-new Linux unit on systemd 255 or later, run
   `fleet --config "$CONFIG" install-service`
   without `--deliver`. Require a fresh matching supervisor snapshot before
   starting Main. If the service already exists, use the
   [cutover runbook](https://github.com/cswenor/fleet/blob/main/docs/main/lane-cutover.md#import-verify-then-switch)
   instead; do not overwrite or restart it during new-project onboarding.
6. **Start Main in its bound terminal.** Run omp at the project root with
   `--model anthropic/claude-opus-5-5 --thinking high`; do not use agy as
   orchestrator. Retain the actual startup model/effort and prove the installed
   skill is discovered as above. Log mode is observation-only: Main uses
   native inbox waits and builders arm `watch-pr`; no supervisor wake or
   PR relays. Main confirms each `fleet launch` only after normal admission
   and watch-readiness checks pass; no further owner setup decision is needed
   for eligible work within the plan.
