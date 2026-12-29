# Set up and deploy Review Bot Apps

### Review Bot Apps, pins and live protection

Installation is separate from owner-approved rollout. Keep publication manual
while bootstrapping. GitHub private-repository ruleset capability, public HTTPS
webhook ingress and operator authorization are prerequisites, not inferred from
committed workflows. HTTP403 is a blocker, never evidence that no rules exist.

The private project config and App environments must be owned, regular 0600
files in owned 0700 directories **outside every Git checkout**. `openssl` is
required for App authentication. `gh auth` supplies the operator credential;
live protection uses GET only, but GitHub exposes `bypass_actors` only to an
actor with write access to the ruleset. Missing visibility is unknown, not an
empty bypass list. Never grant administration to the Builder App to solve this.

Configure optional `review_bot` with:

- `source`: the exact `repository`, `version` (`vMAJOR.MINOR.PATCH`), full
  `commit` and immutable GHCR `image@sha256:…` from the chosen release's
  `release.json`. Verify the annotated tag, successful source/image release run,
  OCI revision/source and anonymous digest pull. A public repository does not
  imply a public package. Pins never silently track upstream.
- `apps.owner` and `owner_type` (`organization` or `user`), matching the target
  repo owner. Each of `apps.review` and `apps.builder` has a globally unique
  `name` and separate absolute `env_file`. Leave `slug`, `id` and
  `installation_id` absent until the owner flow records verified receipts.
- `webhook_url`: approved public HTTPS `/github`; the bot currently supports
  the `main` default branch only.
- `ruleset`: `name`, `branch: main`, `required_checks` containing the actual
  project CI context names and positive producer `integration_id`, and optional
  `merge_queue: true` only after synthetic-head CI/capability acceptance.
  Set `id` only to an explicitly reviewed replacement target.

Bootstrap may omit the source/App receipts for planning; mutation refuses
missing authoritative prerequisites. App names, credentials, IDs, installations,
state and webhook destination belong to this project only.

| App | Native-mode repository permissions |
|---|---|
| Review | contents read, pull_requests write, checks write, actions read, issues read, statuses read, merge_queues read, implicit metadata read |
| Builder | contents write, pull_requests write, implicit metadata read |

Review subscribes to pull_request, pull_request_review,
pull_request_review_comment, issue_comment, check_run, check_suite, status,
push, workflow_run and merge_group. Builder has no webhook subscriptions.
The `merge_group` subscription requires `merge_queues: read` even when the
project has not enabled merge queue publication. Existing Review Apps must grant
it before verification succeeds; Builder permissions are unchanged.
Neither base manifest grants administration or Actions write.
For an existing App, record owner approval on the assigned Pad task before
granting additional permissions in GitHub and accepting the installation update.
Then record the exact approved additions in the private project configuration:

```yaml
review_bot:
  apps:
    builder:
      extra_permissions:
        actions: read
        checks: read
        statuses: read
        workflows: write
```

Merge this fragment into the existing configuration; preserve owner, App receipts,
credentials and other settings. Workflow-file publication needs the separately
approved `workflows: write` grant. Init/deploy plans and status display recorded
extras; every App verifier requires exactly base plus recorded extras (including
implicit metadata read). Unrecorded widening and recorded-but-missing grants both
refuse. New-App manifests remain base-only; Fleet never grants these extras.
Config loading forbids administration, `organization_*`, members, secrets,
environments and Actions write for either role, and any Review write beyond its
base writes. Base writes and implicit metadata read cannot be reduced or widened,
respectively. Event subscriptions remain unchanged. An approval record does not
authorize shared-runtime rollout; coordinate that separately with Main.

Before applying the ruleset, land these files on the trusted default branch
`main`, using the project's existing publication process:

- `.github/review-policy.md`
- `.omp/config.yml` with a `modelRoles.review` entry the pinned bot can read
- `.omp/unadvised-review.yml`
- `bot/verdict-thresholds.json` with calibrated model and valid probabilities

Only regular UTF-8 files on `main` count (Git modes `100644` and `100755`).
Ruleset and init validate these inputs before activation; Fleet never seeds them.
Only explicit `review-bot status` with a configured ruleset also checks inputs;
without one, advisory-only inputs are not evaluated.
Each `.omp` file must be a YAML mapping, at most 64 KiB, without duplicate keys,
anchors, aliases or explicit tags. Rewrite rejected files on `main`. Fleet does
not validate OMP settings or guarantee runner compatibility.
Only known legacy pins may ignore `baselineUnchangedMin`. Datasets marked
`UNCALIBRATED` block activation; operators assess calibration evidence separately.

Keep `lane_log: log` and publication manual during setup. Enable repository
auto-merge, then bootstrap Apps and review and apply the ruleset:

```sh
fleet review-bot init --config CONFIG --dry-run
fleet review-bot init --config CONFIG --apply --plan INIT_PLAN_ID
fleet review-bot ruleset --config CONFIG --dry-run
fleet review-bot ruleset --config CONFIG --apply --plan RULESET_PLAN_ID
```

Apply needs its exact reviewed plan ID. Keep init settings fixed; replan on
label creation/keep drift. Bootstrap blockers prevent init writes; ruleset apply
refuses recorded blockers. Log init exits 2 even after bootstrap; require
verified App receipts and `Bootstrap completed; publication is unchanged.`

Open the nonce-bound loopback URL (forward if remote); select **only the target
repository**. Reconcile ambiguous App creation; never duplicate.

Set the merge method before planning. Outside the [native queue](auto-merge.md#native-merge-queue),
repository and `pull_request` settings must allow it. After apply, require a
fresh ruleset dry-run: exact attached ruleset, no diff or blockers, repository
auto-merge enabled, and live protection as below. Pause label/protection edits;
immediately before opting in, check `hold` for the configured `OWNER/REPO`:

```sh
gh api --hostname github.com "repos/$REPO/labels/hold" \
  --jq '(.name | ascii_downcase) == "hold" and .archived_at == null'
```

Require `true`; missing, archived or unknown blocks opt-in. The authorized
operator then sets private [publication policy](../../README.md#publication-policy):
`mode: auto_merge`, the installed Review App slug as `review_app`, literal
`hold_label: hold`, and the approved `release` and `merge_method`. Never rerun
init or switch to legacy to activate. Launch and arm recheck live protection.

Planning preserves unrelated protections and refuses ambiguous or multi-branch
replacement and producer changes. The only approval-count downgrade is 1→0 on
the explicitly selected `review_bot.ruleset.name` (default `fleet-review-bot`)
with verified App-bound checks. Otherwise choose a separately named ruleset.
Require producer-bound CI, App-bound `app-approval` and (outside queue mode)
`codex-review`, and no bypass. CI is strict by default; see
[`publication.strict_required_checks`](../../.omp/skills/fleet/references/review-and-publication.md#opt-in-botnative-auto-merge-mode).
GitHub does not count the contents-read App toward human approval.
`app-approval` requires non-dismissed exact-head App APPROVE for each PR or queue member.
Stale dismissal and last-push approval are unnecessary with count 0; other
rulesets' human requirements remain. The ruleset receipt binds the diff, repo
ID, Apps and pin. Apply revalidates trusted `main` inputs after App verification.
Live/config drift or a new pin requires a fresh plan.

#### Known residual risks (accepted)

During owner-run init/ruleset apply, don't edit `main`, default branch, rulesets,
labels or private Fleet config (including `publication.hold_label`), or rename/recreate the repo.

- GitHub can't atomically check all inputs. Repo name reuse can redirect init's
  label write; a concurrent config edit can leave init creating the old label.
- Different valid inputs merged after a dry-run can pass apply's live validation
  without a new plan. Review such changes before applying.
- Oversized Git tree responses make inputs unverifiable and block activation.

Ruleset apply checks repository/default, inventory, main ref, selected ruleset
(updates), then local config. Reconcile reported post-write drift before retrying;
there is no automatic rollback.

Auto-merge launches and `review-bot arm` fail closed without live protection.
The operator token never enters Review services or the arming child process:
only a freshly minted, target-scoped Builder App token reaches that child, via
environment rather than argv. Native pending CI/App checks remain expected in
release-none mode. Read the command's observed native state and blockers; exit
success from `gh` alone is not proof of arming or merge. A null actor is unknown:
inspect native history before recording identity. After a timeout, head race or
unconfirmed token cleanup, inspect native auto-merge/queue state before retrying.
No deployment, calibration approval or project adoption is authorized by init.

### Review Bot deployment and observed status

`review-bot deploy` defaults to a read-only Compose plan. Missing pins, App
receipts or host inputs remain explicit blockers; a plan never claims a running
service. Configure the commented `review_bot.deployment` example with an existing
local/SSH Docker context and owner-approved host/HTTPS ingress. Only control
joins the existing external bridge network; the proxy routes the configured
origin to control port 8080. No service publishes raw ports or mounts a Docker
socket. Runner has only the internal review network; broker/provider egress goes
through the separate gateway/broker boundary. All four services use the same
immutable source-bound image, UID/GID 10010, read-only root filesystems, dropped
capabilities and no-new-privileges. `review_bot.deployment.mode` accepts `advisory`
(default) or `approve`. Native merge is mandatory: both merge lane and merge batch
remain forced off. Approve plans report live-protection blockers; approve apply
rechecks the same operator-visible protection as `review-bot arm` immediately
before Compose mutation: repository-owned active literal-main ruleset, visibly
empty bypass actors, mode-appropriate Review App-bound checks (see Native merge queue),
producer-bound project CI and an explicit nonnegative human approval count.
Missing or unknown protection refuses deployment; pin and App verification remain required.

Target-host paths are not resolved against the client filesystem:

- `directory`: private runtime root with `state`, `work`, `sessions`, `gateway`.
- `broker_auth_dir`: separate private provider vault, never under runtime/work.
- `runner_config_dir`: separate operator-owned model policy, mounted read-only.

These roots must not overlap. Client-local App/runtime env files must remain
outside Git, outside target mount roots, in owned 0700 parents with files 0600.
They are not bind-mounted. Compose receives values over stdin and the explicitly
selected authenticated Docker context; no persistent generated config, secret
argv or daemon output is emitted. Never share a provider vault or runtime root
between projects.

**Owner action on the intended Docker host, only after rollout authorization:**
set `RUNTIME_ROOT`, `BROKER_AUTH_DIR`, `RUNNER_CONFIG_DIR` to the configured
nonoverlapping paths and `PINNED_SOURCE` to the verified public source checkout.
These commands prepare directories/policy, not credentials or services:

```sh
sudo install -d -o 10010 -g 10010 -m 0700 \
  "$RUNTIME_ROOT" "$RUNTIME_ROOT/state" "$RUNTIME_ROOT/work" \
  "$RUNTIME_ROOT/sessions" "$RUNTIME_ROOT/gateway" "$BROKER_AUTH_DIR"
sudo install -d -o root -g root -m 0755 "$RUNNER_CONFIG_DIR"
sudo install -o root -g root -m 0444 \
  "$PINNED_SOURCE/bot/config/reviewer-models.yml" "$RUNNER_CONFIG_DIR/reviewer-models.yml"
sudo install -o root -g root -m 0444 \
  "$PINNED_SOURCE/bot/config/reviewer-overlay.yml" "$RUNNER_CONFIG_DIR/reviewer-overlay.yml"
```

Owner provisions broker logins privately for UID 10010 with HOME equal to
`broker_auth_dir`; never copy another project's vault, print stored credentials
or spend saved resets. Runner policy must preserve no fallback/advisors/reset
spending. The CLI does not SSH, create target directories or run a privileged
initialization container. Apply first pulls the public pinned image anonymously,
using a temporary credential-free Docker configuration and the selected context's local/SSH
endpoint; stored registry logins/helpers never affect the pull. An anonymous
failure blocks deployment. Compose reuses that pulled pin without repulling.
An explicit empty ghcr.io auth entry suppresses Docker's native helper autodiscovery.
Apply then probes only directory/file metadata and read access through recursively
read-only mounts as
UID 10010, with no network/capabilities and no-new-privileges. Kernel bind-root
identities (including nested mounts) must prove that runtime, provider vault and
policy are isolated even after host symlink resolution; unknown identity fails
closed. This requires Docker/kernel recursive-read-only bind support. No broader
host filesystem is mounted, and only aggregate validity is reported; dry-run
explicitly leaves target paths unverified.

| Client-local env file | Allowed authority |
|---|---|
| `control_env_file` | Verified Review App ID/key/webhook secret, optional client ID; `OMP_GATEWAY_TOKEN`, `TYPESAFE_API_KEY`, bot login/user-ID pairs and `REVIEW_APPROVERS`; optional model/thinking/concurrency/retention/reconcile settings and `REVIEW_MAX_TIME_SECONDS` |
| `runner_env_file` | `OMP_GATEWAY_TOKEN` only |
| `broker_env_file` | `OMP_AUTH_BROKER_TOKEN` only |
| `gateway_env_file` | Both runtime bearer tokens only |

On supported releases, `deploy --apply` validates `REVIEW_MAX_TIME_SECONDS`:
decimal `600`–`1800` (default `600`). Dry-run does not read environment files.

Runtime tokens must agree across services. Control Review credentials must match
the verified App file. Builder credentials never enter any service; only the
guarded arming subprocess uses them. Obtain bot user IDs/approver identities from
live GitHub evidence, not guessed App IDs. Do not put credentials in config,
Compose files, Pad, PRs, shell tracing or logs.

```sh
fleet --config /absolute/private/project.yml review-bot deploy --dry-run
# Only after separate owner/Main host rollout authorization:
fleet --config /absolute/private/project.yml review-bot deploy --apply
fleet --config /absolute/private/project.yml review-bot status
```

[Update a running bot](review-bot-update.md).

[Image cleanup](review-bot-images.md) previews candidates and prunes only after
healthy apply, preserving rollback images.

Rollout order, with separate owner/Main authorization:
1. Deploy `mode: advisory` and verify status.
2. Prove a real scratch PR receives the expected App review/checks.
3. Review `review-bot ruleset --dry-run`, then apply with
   `review-bot ruleset --apply --plan RULESET_PLAN_ID`.
4. Set `mode: approve`, deploy again and verify effective approve health.
5. Prove a PR merges through guarded native auto-merge; arming is not merge proof.

Rollback approval authority by redeploying `mode: advisory`, or pause publication
with the hold label. If already armed/queued, disable auto-merge/dequeue and verify
removal as well; asynchronous hold checks cannot undo an already completed merge.


Status observes all four singleton containers' actual image IDs, repository
digests, OCI source revisions and Docker health, plus bounded HTTPS `/health`,
verified selected-only-this-repository installations and recent webhook delivery
metadata. It never retrieves container environments, delivery payloads, broker
accounts or provider credentials. A configured pin is not deployed-version proof.
`health.mode` is the effective mode observed from `/health`, not the requested
configuration. Status includes `requested_mode`, `mode_mismatch` and the bounded
`mode_degraded` diagnostic (`approve→advisory` on failed gateway/provider admission);
unknown/degraded or requested/effective mismatch makes status unhealthy.
Missing/unknown/drifting evidence makes status unhealthy. The latest timestamped
delivery for the verified repository ID and Review installation must have a 2xx
response; empty/failed/unknown delivery evidence is unhealthy. A later successful
redelivery can recover an older failure. Deployment request success is not
readiness or scratch-PR/calibration acceptance. Rollback requires a separately approved,
verified compatible immutable pin and owner-approved state handling; never infer
database downgrade safety or automatically retry a partial deployment.
