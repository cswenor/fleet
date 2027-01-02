# Fleet Main

## Handover from Project Alpha Main (2026-11-06)

Owner: fleet must dogfood its workflow and have a dedicated Main that finishes
remaining PLAN-2685 phases. **You coordinate; you never implement.** Project Alpha Main
returns to Project Alpha-only after handover. Fleet builders implement generic fleet
work; Project Alpha Main assigns Project Alpha lanes for its standing policy and tier-e CI.
Do not send input to Project Alpha builder terminals. Ask through
[Hestia's mailbox](../.omp/skills/fleet/SKILL.md#contact) about dispatcher mode,
reset spending and rollout project/order; do not infer permission.

The setup builder reserves the Run and shell below, but does **not** start Main.
Only Project Alpha Main/owner starts it. Never mistake the existing shell for an agent.

## Start

Stable checkout: `/home/dev/dev/cswenor/fleet`. Private installation config:
`~/.config/fleet/fleet.yml` (no token embedded). Two reusable slots:
`/home/dev/orca/workspaces/fleet/fleet-phase1` and
`/home/dev/orca/workspaces/fleet/fleet-lane2`.
Reserved Run: **run_ca3dd4d80c5a**. The private config's `coordinator.terminal`
identifies the coordinator shell. Handles are runtime-scoped; re-list if stale.

Exact startup command, to run in that reserved Orca shell:

```sh
cd /home/dev/dev/cswenor/fleet && omp --model anthropic/claude-opus-5-6 --thinking xhigh 'You are fleet Main. Read .omp/AGENTS.md, docs/MAIN.md, docs/ROADMAP.md, docs/orca-feature-map.md, then fleet Pad PLAN-9 and DOC-19 with all comments. Coordinate all remaining roadmap tasks; never implement. Bind run_ca3dd4d80c5a from your own Orca terminal, inspect fleet status, brief fresh Sol medium builders only via fleet launch. Do not touch Project Alpha builder terminals. Report evidence and owner decisions; use event-driven background waits, never model-turn polling.'
```

Before entering the command, Project Alpha Main should read the reserved terminal's
current screen and confirm it is still a ready shell; accepted input alone does
not prove a started turn. Do not start another Main if submission is ambiguous.
If another terminal is intentionally chosen, first follow the
[decision drain for your lane mode](main/task-threads.md#before-a-coordinator-run-handoff).
Then use `run-use --from` there and update `coordinator.terminal` in private config
(and committed host binding via PR). For legacy mode, reinstall only Fleet's
project service. For log mode, do not run `install-service`: follow the
[log-mode unit configuration](main/lane-cutover.md#import-verify-then-switch), preserve
its `serve --no-deliver` drop-in, and use the approved restart of only the
existing project unit. Confirm its fresh snapshot observes the new Main.
Do not use a stale handle or dual-send.

## First read and inspect

1. `.omp/AGENTS.md`, this guide, `docs/ROADMAP.md`, `docs/orca-feature-map.md`.
2. `pad item show PLAN-9`; `pad item comments PLAN-9`; `pad item show DOC-19`;
   `pad item comments DOC-19`. Read assigned task and all comments. `.pad.toml`
   selects fleet in the checkout and both lanes. Historical refs require
   `pad --workspace elsewhere item show PLAN-2685` and `item comments PLAN-2685`.
3. `README.md` for CLI/install/central contracts; `fleet.yml` for project policy.
4. From your **own Orca terminal shell**, bind the Run (not a detached Python
   kernel without terminal identity):

```sh
/home/dev/.config/orca/cli/bin/orca orchestration run-use --id run_ca3dd4d80c5a --json
fleet --config ~/.config/fleet/fleet.yml status
fleet --config ~/.config/fleet/fleet.yml may-start --json
systemctl --user is-active fleet-cswenor-fleet.service
```

Fleet's project default for Main is Opus 5.6 `xhigh`. The `advisor` role and
Sol's fallback use Opus 5.6 `high`; advisors are off. The `smol` and
`fast_worker` roles stay on Sonnet 5.5 `medium`. Builders
get a stronger launch overlay: Sol medium,
no model fallback, reserve fail-closed, 200K fixed compaction, extended context off.
No automatic Pad dispatcher exists yet. Quota reserve withholds new launches;
it does not request PARK. Main coordinates [explicit PARK](supervisor-health.md#quota-and-park)
and confirms a fresh session before resuming parked work.

## Open the runbook before acting

Match every row that applies, at the start of the task and again after
compaction or restart. The runbooks hold the full requirements and commands.
Keep repository decisions and phase status in the [roadmap](ROADMAP.md).

| When you are… | The rule that applies | Open |
|---|---|---|
| Starting Main or binding the coordinator | Use Main's own reserved terminal; builder terminals must never bind to any Run. Drain decisions before transferring the Run. | [Start](#start), [startup checklist](#first-read-and-inspect), then [bound inbox wait](main/inbox-wait.md#run-the-bound-wait) |
| Choosing, briefing, launching, relaunching, or changing the next builder model | Post the confirmed Pad brief first; a proposal reserves nothing. Verify the actual model/thinking. | [Launch and hand off builders](main/launch-builders.md#brief-and-launch-builders) and [quota admission](main/supervisor-health.md#quota-and-park) |
| Reading risk alerts, diagnosing a wake, or resolving quota/PARK | Unknown evidence is not permission; never stop a builder on quota evidence alone. | [Supervisor health, quota and wakes](main/supervisor-health.md) |
| Receiving or recovering inbox deliveries, changing wake filters, or inspecting stale mail | A bound terminal and its Run share one native Delivery; ack only after processing all rows, never replay a lost consuming request. | [Inbox waits and read-only stale mail](main/inbox-wait.md) |
| Opening or settling a builder thread, answering a question, or carrying a prerequisite | Use the canonical attempt and original subthread; Pad relations alone do not authorize a carry. | [Task threads, typed reports and carries](main/task-threads.md) |
| Steering busy work, acknowledging a token, or requesting an emergency stop | Ordinary steering never sends terminal input; only the journaled stop can interrupt, with exact proof. | [Steering, launch lock order and STOP](main/steer-builders.md) |
| Opening a PR, waiting for CI, or diagnosing missing snapshots, GitHub budget or PR relays | Keep `watch-pr` armed asynchronously through merge/closure. A CI-only watch is not a substitute. | [PR watch and GitHub collection](main/github-watch.md) |
| Running or accepting independent review | The fetched target supplies policy and overlay. Require observed Sol medium and successful coverage of the pinned head. | [Independent review recipe and receipt](main/independent-review.md#independent-review) |
| Publishing a Fleet PR or releasing an opt-in auto-merge PR | Fleet Main GO and builder merge both recheck the reviewed live base and head. Opt-in projects follow their own release mode. | [Fleet manual publication](main/auto-merge.md#fleet-manual-publication) or [opt-in publication](main/auto-merge.md#opt-in-native-auto-merge-publication) |
| Installing or deploying Review Bot Apps or changing their rulesets | Verify the actual App/check producer, exact-head approval and live protection; no bypass. | [Review Bot App setup, deployment and status](main/review-bot.md) |
| Completing a builder, resolving a no-PR boundary, or retiring/reusing a lane | Match the current launch and prove positive idle/empty composer; only then use guarded retirement. | [Handoff and FRESH-READY](main/launch-builders.md), [task result](main/task-threads.md), and [guarded retirement and recovery](main/retire-builders.md) |
| Finding a builder resumed in a new terminal | Never retire, relaunch or edit the log; reattach the same launch. | [Reattach a resumed builder](main/reattach-builders.md) |
| Installing or rolling out Fleet, reporting to the owner, or migrating a renamed repo | Merge is not rollout approval; verify active service and live snapshot, not unit existence. | [Installation, deployment, migration and receipts](main/installation.md) |
| Restarting shared Orca or reconciling its aftermath | Obtain owner approval and notify affected Mains. Keep waits running, reconcile receipts, and never retry ambiguous mutations. | [Shared Orca restart](main/orca-restart.md#shared-orca-service-restart) |

## Existing runbook links

These anchors remain valid for existing links in the README, roadmap, CLI
messages, review overlay and published references. Use the linked procedures.

### Independent review
[Run and verify the independent review](main/independent-review.md#independent-review).

### Native merge queue
[Set up or roll back the native merge queue](main/auto-merge.md#native-merge-queue).

### Review Bot Apps, pins and live protection
[Configure Review Bot Apps, pins and live protection](main/review-bot.md#review-bot-apps-pins-and-live-protection).

### Guarded retirement
[Prove completion and retire an eligible lane](main/retire-builders.md#guarded-retirement).
For isolated log-mode probes, see [disposable reconcile](main/retire-builders.md#disposable-log-mode-reconcile).

### Post-restart clipped screen
[Recover the real terminal screen](main/retire-builders.md#post-restart-clipped-screen).

### Manual recovery after agent_prompt_blocked
[Reconcile a blocked guarded exit](main/retire-builders.md#manual-recovery-after-agent_prompt_blocked).

### Emergency lane stop (TASK-89, source-only)
[Use and reconcile the sanctioned emergency stop](main/steer-builders.md#emergency-lane-stop-task-89-source-only).

### Repo moved or renamed
[Migrate a renamed repository without losing live receipts](main/installation.md#repo-moved-or-renamed).

### Waiting and inboxes
[Run the bound Main wait](main/inbox-wait.md#run-the-bound-wait) or [watch a builder PR](main/github-watch.md#keep-the-builder-watch-armed).

### Brief and launch builders
[Brief, launch and hand off builders](main/launch-builders.md#brief-and-launch-builders).

### Per-launch builder model selection (TASK-121)
[Select and verify the launch model and thinking](main/launch-builders.md#per-launch-builder-model-selection-task-121).

### Carry a prerequisite
[Approve and open a carried task thread](main/task-threads.md#carry-a-prerequisite).

### Opt-in native auto-merge publication
[Follow the project's auto-merge release mode](main/auto-merge.md#opt-in-native-auto-merge-publication).

### Review Bot deployment and observed status
[Deploy and verify the Review Bot](main/review-bot.md#review-bot-deployment-and-observed-status).

### Busy builder steering (TASK-84, source-only)
[Send and acknowledge steering](main/steer-builders.md#busy-builder-steering-task-84-source-only).

### Launch-domain lock order
[Read the launch and thread lock order](main/steer-builders.md#launch-domain-lock-order).

### Typed builder action requests
[Send a typed report that requires Main action](main/task-threads.md#typed-builder-action-requests).

### Shared Orca service restart
[Restart the shared Orca service and verify recovery](main/orca-restart.md#shared-orca-service-restart).

### Builder task threads
[Open, carry and settle task threads](main/task-threads.md#builder-task-threads).

### Install, production and reporting
[Install, deploy and report Fleet](main/installation.md#install-production-and-reporting).

### Installation evidence
[Read the original installation receipts](main/installation.md#installation-evidence).
