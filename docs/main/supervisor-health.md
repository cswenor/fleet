# Supervisor health, quota and wakes

## Quota and PARK

Quota reserve withholds launches; it does not request PARK. Main can coordinate
[explicit log-mode PARK](../../.omp/skills/fleet/references/quota-and-park.md#disposable-log-mode-park).
For old governor state, use the [pinned legacy cutover procedure](lane-cutover.md#quiesce-and-retire-under-legacy-authority).

Supervisors and admission commands on the same host and state root share aggregate
provider observations in `${XDG_STATE_HOME:-$HOME/.local/state}/fleet/_shared/`
(`quota-<provider>.json`, mode `0600`). Projects with distinct OMP account pools
must use distinct, non-secret `quota.cache_scope` slugs. This changes only the
quota directory (`fleet/_shared/pool-<lowercase-slug>/`), not project state. Each
project applies its own reserve and source age limit; a failed refresh replaces
passing evidence with a bounded retry delay, never a PARK signal. An invalid cache stays fail-closed;
after verifying the diagnosis, remove only that provider's bad JSON file, not its
lock file. The next collector will refresh usage. See the [README](../../README.md).

## Health signals and wake delivery

Legacy health signals assume the [single private config](installation.md#install-production-and-reporting)
used by the running supervisor. Diagnose with that file and the same state root,
not a second config pointing at live legacy state.

Builder health flags remain in status and snapshots; Fleet does not send
legacy health alerts or queued retries. The log-mode supervisor sends one
`Stalled:` status to Main per stall episode on an unsettled STARTED launch
with a recorded canonical task thread:
an idle composer for `builder.stall_notify_seconds` (default 600), or an
on-screen provider error or crash marker at the current output boundary,
without waiting for the idle limit.
Current work, a live PR watch, an OMP background job (including async waits),
and completed or parked lanes do not qualify. The notice includes the task,
observed PR, idle age and diagnostic marker, not arbitrary terminal output.
A current Codex diagnostic with an explicit content-policy code is labeled
`Provider content-policy refusal` and directed to Main for triage only.
The provider's text and code are not copied into mail; do not retry or
resume the refused work.
If still stalled `coordinator.escalate_after_seconds` (default 1800) after the
Main notice, Fleet sends one question to `coordinator.escalation_run`, if set.
The escalation Run must differ from Main's Run. Progress clears the episode.
A newer output boundary with a different stall signature starts a fresh episode
and escalation timer, even if Fleet did not sample progress in between.
Same-diagnostic redraws and unavailable observations do not reset the timer.
Fleet records send intent before calling Orca; an unconfirmed send is not
repeated. When it has a request ID, Fleet checks the native receipt before
starting the escalation clock. Inspect native inbox history if a cycle reports
a delivery failure.
Separately, the log-mode supervisor sends an `Unavailable:` status to Main
after the same unavailable lane has been observed for
`builder.unavailable_notify_seconds` (default 900; positive integer).
This covers `UNAVAILABLE` lanes and `STARTED` lanes whose exact OMP session
journal is missing or whose matching pane is back at a shell prompt. No
recorded task thread is required. The notice includes the phase, reason,
launch and age of the last committed lane-log event, when known.
The grace starts at the first qualifying observation, not the last event.
Recovery, a different launch or a different reason starts a fresh grace
period. If still unavailable for the same reason after the Main notice,
the same optional `coordinator.escalation_run` and
`coordinator.escalate_after_seconds` govern a single escalation question.
This notice reports lost capacity; it does not establish that the lane is
safe to reuse.

The supervisor sends mail only: no builder input, retry, model change or restart.
The legacy lane-free and `settled, no ready report` fallbacks are retired,
including queued retries. Use native
[completion reports](task-threads.md#builder-task-threads).

Main may declare intentional scratch paths with
`coordinator.expected_worktree_globs: ['/var/tmp/project-scratch/TASK-*/wt*']`.
The optional list defaults to empty; every pattern must be a nonempty absolute
path glob. Matching uses case-sensitive Python `fnmatch` semantics (`*` also
matches path separators), without filesystem expansion or symlink resolution.
Configured lanes and the project root are excluded before matching.
Matches stay in `status --json` inventory `stray_worktrees`, additionally listed
in `expected_worktrees`; text status marks them `Expected scratch worktree`.
Fleet does not send expected or stray worktree notices or retry old ones.
This does not permit builders to create extra worktrees or remove any worktree.


The `stalled` flag means working UI without a new canonical session JSONL
event for `builder.stall_minutes` (60), or an owned open PR's terminal failed/
cancelled CI older than `builder.stall_after_ci_minutes` (20) with no later event
in working/idle/draft UI. A matching fork branch or unknown head repository
does not count. Background UI counts as progress; spinner output does not.
For `progress_unknown`, inspect the task, PR/check names, event age and UI.
Status alone does not authorize lane input or restart.

The current launch's JSONL supplies `progress.assistant_turns` when readable
and unambiguous. Fleet does not send turn-ceiling notices or retry old ones.
Use the count to plan a clean commit or review boundary with the
[builder handoff procedure](../../.omp/skills/fleet/references/builder-threads.md#rotate-at-a-clean-boundary).
For unfinished work, confirm watch and decision coverage through the transition
and check fresh admission before asking for a cooperative PARK. Keep the current
owner working if a handoff would strand the PR. For finished work, use the normal
FRESH-READY path; neither route waives idle, admission, or publication gates.

Use `fleet status --json` or the supervisor snapshot for Main liveness and
collection diagnostics. Missing, disconnected or orphaned terminals are down;
a recognized omp UI counts as up only with a matching process and terminal
identity. A corroborated Ask form or booldeck is up, awaiting owner input, not
idle. Unknown liveness is not permission to restart.
The supervisor no longer sends Main liveness, collection, quota or disk alerts.
Existing `coordinator.liveness_minutes`, `coordinator.unknown_alert_cycles`,
`quota.unknown_alert_cycles` and the `main_down`
entry in `urgent.events` no longer control supervision.
Main receives native mail through the [bound wait](inbox-wait.md#run-the-bound-wait).

Fleet does not send decision reminders to builders. Use the bounded
[task-thread wait](task-threads.md#builder-task-threads) for native replies.

The supervisor does not read or promote historical lane-free receipts.
Existing native needs-next receipts still guard against duplicate requests;
reconcile uncertain historical messages against native inbox history.

<a id="urgent-relays"></a>

`urgent.events` and `builder.max_turns` remain accepted for config compatibility
but do not control supervision. A historical urgent message is not permission
to act. Keep builders unbound to **every** Run.

### PR churn telemetry

The supervisor does not send churn advisories. Counts and divergence markers in
snapshots and `watch-pr` are GitHub observations, not authority to freeze, close,
or merge a PR. See [churn on reused branches](github-watch.md#churn-on-reused-branches).
