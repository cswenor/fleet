# Steer or stop a builder

### Busy builder steering (TASK-84, source-only)

Main, from its configured terminal bound to the configured Run, may send to the
unique authoritative open attempt in its exact live unbound builder terminal:

```sh
fleet --config CONFIG thread send REF --body 'Concrete instruction'
fleet --config CONFIG thread pending
```

`send` returns JSON and journals a unique token before native status delivery in
the attempt thread. A known message ID records `sent`; an ambiguous send remains
`sending`, visible to Main in `pending`. Never automatically resend an ambiguous
attempt. `pending` returns JSON lanes for configured current launches only, with
unacknowledged records (including ambiguous `sending`) and `age_seconds`; it is
read-only.
Sender IDs are advisory, not authentication; configured caller/launch ownership
checks provide the Fleet boundary.

At each natural checkpoint and between every bounded wait, the current unbound
builder runs:

```sh
fleet --config CONFIG thread check REF
# Process each returned message, then acknowledge its token:
fleet --config CONFIG thread check REF --ack TOKEN
```

`check` emits one JSON object per message per line; empty output means none.
It exposes only sent, unacknowledged Fleet-managed steering for the current
launch/attempt. Reading leaves messages pending; acknowledgment records processing,
not receipt. Unknown tokens refuse. Main's `pending` reflects outstanding records.
Read-only `check` revalidates the launch and attempt after native ownership
proof. It never acquires a launch lock; if either identity changed, run a fresh
check before acting.
Acknowledgment proves ownership outside locks, then takes the task lock and the
authority guard for that slot to revalidate and write the task files. It does not
take the shared launch ledger lock. Replacement takes the same slot authority
before builder input and releases it after recording the accepted receipt.
Authority contention in acknowledgment waits at most 5s, then exits
4 with `launch publishing; retry` and holder metadata. Retry later, never tightly.
`launch changed; re-run check` refuses a stale acknowledgment; inspect a fresh
check rather than reusing an old token.
Launcher-required commands retain their lock: `thread pending` waits at most 15s,
other immediate-refusal paths stay immediate. Contention exits **4** with
`launcher busy: held by pid N (<op>) since <UTC>; retry in ~60s`.
Retry later, never loop tightly. The private `launcher-holder.json` sidecar holds
only PID, operation and UTC start; older/external holders report `unknown`.
Neither command consumes native inbox mail. Inspect **all** other native inbox
types at natural checkpoints; keep `thread wait` for decisions and native inbox
handling for other mail. Act on every instruction/event before re-waiting.

### Launch-domain lock order

Explicit launch/restart acquires the slot before the project launcher lock;
holders of the project lock may only try a slot without waiting. Acknowledgment
takes task before exact-slot authority. Separate snapshot/proof phases release
their locks before changing order.
Every `state.lock` acquisition writes a private holder sidecar containing only
PID, operation and UTC start, removed on release.

| Path | Locks / held work |
|---|---|
| Launch | Explicit slot → launcher; auto-selection tries the slot without waiting under launcher. Reserve exact-slot authority → launch ledger before input; release both and launcher after recording acceptance. Startup observation and outcome recording keep only the slot lease. |
| Restart | Slot → launcher across retirement and replacement send/create; replacement reuses both leases and releases launcher before startup observation. |
| Builder wake | Launcher for file snapshot only, released; nonblocking slot spans native proof/send, task locks cover file snapshots/revalidation/journal only; busy leases skip |
| Read-only check | Task for file snapshots before and after native ownership proof; no native I/O under the lock. |
| Ack commit | Native proof outside locks; task → exact-slot authority for file revalidation/write only. Never takes launch, preparation or retirement ledger locks. |
| Supervisor PARK | Slot across native proof, file revalidation and send; never launcher |
| Supervisor lane-free | Launcher → needs-next for file-only reservation; released before native send; receipt takes only needs-next, max5s, then own-ledger fallback |
| Thread ready/needs-next | Launcher → task; short needs-next sections reserve/merge report files, never native I/O; known native IDs first persist under task |

Other manual launcher holders keep their existing serialization; the complete
I/O/expected-hold-time audit is attached to TASK-113/PR105. Short acquisition
bounds do not shorten launch/restart's intentionally retained long hold times.

`thread send REF --body TEXT --priority` is refused **before side effects**.
The scratch omp 18.18.1 probe accepted native `terminal send --interrupt` input
but injected the priority text into a foreground `sleep` child's PTY output with
`^C`; the child exited 1 after 25.59 seconds rather than its requested 90 seconds.
The model read the marker from tool output, not structured steering. This is
unsafe arbitrary-child input, not a supported enqueue path. `omp --help` exposed
no enqueue CLI; `steeringMode` configures one-at-a-time delivery, and the collab
control link is not an enqueue API. Normal steering never sends terminal input.

This is source-only; the private scratch Run proof is recorded in ROADMAP.md.
Publication requires independent exact-head review, green CI and Main's
exact-head GO; merge does not authorize deployment.

### Emergency lane stop (TASK-89, source-only)

From the configured Main terminal bound to its Run (owner uses that same
terminal), run asynchronously:

```sh
fleet --config CONFIG thread stop REF --reason 'Concrete emergency' --timeout 120
```

This is the sanctioned emergency interruption, not routine steering, PARK,
retirement or restart. It resolves the unique active opened unsettled attempt;
requires an unbound live terminal/incarnation, exact-pane OMP agent, exact
foreground argv/cwd/routing and live session lease. Linux `/proc` proof is
required; unsupported platforms refuse. No `terminal send --interrupt`.

It journals intent before exactly one bare Escape byte, then waits for positive
idle evidence (default 120 seconds, `--timeout` 1–600). OMP's foreground console
aborts the tool but may let the model finish a continuation. If idle is not
reached, it reports **turn did not stop**, sends no STOP line, and never sends a
second Escape. Unknown/clipped screens and dialogs refuse.

After idle proof, a nonempty composer receives at most one raw Ctrl-C to clear
the whole draft; this is never sent into a working child PTY. Fresh empty
composer/process proof precedes the fixed single-line STOP submission. The same
instruction is sent as native status and retained in PR84's steering journal.
Its check command embeds the absolute shell-quoted configuration path, so a
builder's cwd cannot select another project's journal. Builders act on that
check result before acknowledging its token, and do not
resume interrupted work unless Main says so. `thread pending` exposes all steps,
including ambiguous or refused stops, in the private 0600 task journal.

A terminal acceptance receipt is not proof of model consumption. Inspect the
recipient's actual check/response. A launch-wide 0600 `stops.json` guard blocks
another stop across primary/carried refs and continuations, including after a
transport error or successful submission; reconcile
the recorded phase and native request/message IDs manually. Never delete a
journal or reissue input to overcome ambiguity. Review/CI and exact-head Main
GO remain required before publication; merge is not shared deployment.
