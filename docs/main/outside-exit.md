# Recover a lane after an outside exit

### Vanished-session retirement

From the configured Run-bound Main terminal on the local Linux Orca host:

```sh
fleet --config CONFIG retire --slot SLOT --launch ID --vanished-session \
  --evidence 'Why the lane is being released; disposition of outstanding steering'
```

Add `--pr N` to prove a merge from the exact launch branch and repository
after launch. Otherwise the exact Pad task must be done/cancelled, or the
clean checkout must be at the recorded launch base with no remote task branch.
Keep the lane, Pad task and publication state quiescent; resolve pending or
ambiguous thread actions first. Do not send input or close a pane.

Fleet checks complete local Orca terminal and worktree rosters and scans
local `/proc` for the Orca user's processes and open launch-journal files.
A matching process, an open journal (including a deleted-but-open file),
a pane present in the slot, or incomplete visibility withholds release.
Resolve the reported visibility problem; never bypass it based on Pad status.

Fleet records the proof on Pad without changing task status. It preserves
a local tip not proven published or equal to the launch base under
`refs/heads/fleet-backup/TASK-N-LAUNCH_ID`. No task branch or file is removed.
If interrupted, retry the same command with the original evidence and PR.
An unconfirmed Pad write is only looked up, never sent again.

`FREE` restores capacity, not launch approval. Normal `fleet launch` guards
still apply. A vanished-session retirement of closed or merged work does not
authorize a same-ref continuation. If the old checkout contains unpublished commits, verify the
recorded backup ref and switch to an up-to-date `main`-based lane branch
before launching new work; do not reset or delete the task branch.

### Owner-approved recovery after an outside exit

Never type `/exit` into a log-mode builder by hand. Use [guarded retirement](retire-builders.md#guarded-retirement) while it is live and [vanished-session retirement](#vanished-session-retirement) when its automated guards apply. This fallback procedure is for configured Run-bound Main on the local Linux Orca host, **after** the exact disposable terminal was positively observed to close outside Fleet. It handles completed work only. A missing pane, `UNCONFIRMED`, a disconnect or a Pad status does not establish exit or completion.

## Before either write

1. Record affirmative owner approval on the launch-bound Pad item **before** acting. Name the slot, worktree ID, launch ID, phase, sequence, session and exact terminal/incarnation, and identify the positive outside-close witness. Preserve the checkout, journals and thread receipts. Resolve pending or ambiguous thread messages and record custody of outstanding steering and readiness decisions. Unfinished work or unresolved evidence: **STOP; keep the lane occupied**.
2. Keep the project and Pad quiescent through both appends. Pause launches, retirement, pane/worktree changes and journal access for this lane. Coordinate with Pad editors: no changes to the task, approval or completion evidence during recovery. Resolve any outstanding GO or arm permission and confirm no publication or merge is in flight. Obtain agreement from each actor who could publish; an unarmed snapshot is not a freeze. Do not send input or change GitHub state.
3. Get fresh affirmative evidence from the local host: no process with the exact session or launch ID and no open file under the launch journal directory. Inspect the process table and recursive open-file inventory with sufficient visibility (including detached helpers and deleted-but-open files); check OMP session ownership as well. Unknown visibility, inaccessible records, disagreement or an open file means STOP. Record the evidence, not raw process arguments or journal contents, on the same Pad item. Use the complete live Orca rosters and exact publication/merge reads below, not cached status.
4. Require the exact attempt's canonical settled result. With a PR, guarded retirement must attribute the merge to this launch and the result must not contain a standalone `No-PR:` line. Without a PR, use the canonical `No-PR: reason` result and live Pad done proof. A merge alone is not completion. Start only from `STARTED`; any PARK intent or receipt means STOP and hold for the normal PARK procedure. Never promote an uncertain startup.

## Reference append sequence

Use `deployment` in `fleet status --json` to corroborate the live supervisor’s startup checkout after matching its PID and start ticks; this records the checkout before service imports, not the loaded bytes, and is not sufficient by itself to select a recovery revision.

Use the Fleet Python modules matching the installed version. In a single Main process, call `record_outside_exit` immediately after collecting the manual host proofs. Pass the canonical configured path and exact current launch, phase and sequence. `approval` is the recorded Pad comment ID for the owner approval and close witness; before calling, verify it and record fresh process/journal proofs on the same item. `pr` is the proven merged PR number or `None` for canonical No-PR. These are reviewed operator inputs, not evidence inferred from strings.

```python
from dataclasses import replace
from pathlib import Path

from fleet import lane_retirement as retirement, lanelog, steering
from fleet.commands import orca
from fleet.lane_reconcile import _OUTSIDE_EXIT_SOURCE


def require(ok, message):
    if not ok:
        raise ValueError(message)


def roster(c, resource, field):
    result = orca(c, resource, 'list', '--environment', 'local', '--limit', '1000')
    rows = result[field]
    require(isinstance(rows, list) and not result.get('errors')
            and result['truncated'] is False and result['totalCount'] == len(rows)
            and result['hostScope'] == {'hostIds': ['local'], 'omittedHostIds': []},
            'Incomplete local Orca roster')
    return rows


def vacancy(c, slot, lane):
    trees = roster(c, 'worktree', 'worktrees')
    paths = {row['id']: row['path'] for row in trees}
    matches = [row for row in trees if Path(row['path']).resolve() == Path(slot)]
    require(len(matches) == 1 and matches[0]['id'] == lane.request['worktree']
            and matches[0]['repoId'] == c['orca_repo_id']
            and matches[0]['hostId'] == 'local' and matches[0]['isArchived'] is False,
            'Recorded worktree changed')
    for pane in roster(c, 'terminal', 'terminals'):
        handle, incarnation = pane['handle'], pane['incarnationId']
        tree, path = pane['worktreeId'], pane['worktreePath']
        require(handle and incarnation and pane['executionHostId'] == 'local'
                and (path is not None or tree is None or tree in paths),
                'Unknown terminal identity or membership')
        for candidate in (path, paths.get(tree)):
            if candidate is not None:
                require(Path(candidate).is_absolute() and Path(candidate).resolve() != Path(slot),
                        'Unknown terminal path or a pane in the slot')
        require(tree != lane.request['worktree'] and handle != lane.terminal
                and incarnation != lane.incarnation, 'Slot or recorded pane still present')
    return {'source': _OUTSIDE_EXIT_SOURCE, 'worktree': matches[0]['id']}


def completion(c, started, pr):
    # Guarded retirement checks the exact settled attempt and refuses PARK
    # intents/receipts on STARTED. Folded PARK is excluded by the phase guard.
    proof = retirement._completion(c, started, pr)
    require(proof and proof['kind'] == ('investigation' if pr is None else 'merge'),
            'No exact canonical completion')
    return proof


def record_outside_exit(c, slot, launch, phase, seq, approval, *, pr=None):
    actor = steering._main(c, operation='outside-exit recovery')
    require(c['lane_log'] == 'log' and slot in c['builder']['slots']
            and str(Path(slot).resolve()) == slot and approval, 'Wrong config, slot or approval')
    with lanelog.locked(c, slot, existing=True) as log:
        lane = log.snapshot()
        require(phase in ('STARTED', 'SETTLED') and (lane.phase, lane.seq, lane.launch_id) == (phase, seq, launch)
                and lane.accepted_at is not None and lane.request['run'] == c['coordinator']['run']
                and lane.request['pty_process'] == 'exec-omp' and lane.terminal != actor,
                'Launch, authority or phase changed')
        if phase == 'STARTED':
            retirement._require_publication_quiescent(c, lane, verified_pr=False)
            proof = {**vacancy(c, slot, lane), 'owner_approval': approval, 'actor': actor}
            started = lane
            settled = log.append('settled_outcome', {
                **lanelog._launch_observation(lane),
                'evidence': {**retirement._exact(lane), 'disposition': 'EXITED',
                             'proof': proof, 'completion': completion(c, started, pr)},
            }, expected_seq=seq)
        else:
            proof = lane.evidence['proof']
            require(lane.last_event == 'settled_outcome' and lane.evidence['disposition'] == 'EXITED'
                    and proof['source'] == _OUTSIDE_EXIT_SOURCE
                    and proof['owner_approval'] == approval and proof['worktree'] == lane.request['worktree'],
                    'Not this procedure’s recorded EXITED receipt')
            # The settlement was the only event after STARTED; thread receipts
            # and completion selectors must use the preceding sequence.
            started = replace(lane, phase='STARTED', seq=seq - 1)
            settled = lane
        retirement._require_publication_quiescent(c, settled, verified_pr=False)
        proof = {**vacancy(c, slot, settled), 'owner_approval': approval, 'actor': actor}
        require(completion(c, started, pr) == settled.evidence['completion'], 'Completion proof changed')
        return log.append('release', {'launch_id': launch, 'shell': {
            **retirement._exact(settled), 'observed_slot': settled.slot, 'observed_seq': settled.seq,
            'state': 'WITNESSED-CLOSED', 'proof': proof,
        }}, expected_seq=settled.seq)
```

Record both committed sequence numbers and the resulting phase on Pad. If interrupted after settlement, inspect the log read-only and escalate to Main; Main obtains owner confirmation through [Hestia's mailbox](../../.omp/skills/fleet/SKILL.md#contact). `SETTLED` is occupied; stock `reconcile` refuses this receipt. Do not launch or append settlement again. With owner confirmation and the same checklist refreshed, pass `SETTLED` and its current sequence to resume only release against the original approval and completion. `FREE` is not launch approval. The lease serializes Fleet's log, not replacement journal inodes, Pad edits or authorized publication. Do not write without operator quiescence.

**Worked precedent:** fleet `TASK-489` records the owner approval and observed Email Sherpa release separately. Main verified the exact `STARTED` launch at sequence 5 and merged PR #967, appended `EXITED` at 6, re-observed closure and vacancy, then appended `WITNESSED-CLOSED` at 7. It became `FREE`; no pane input or remote write was used. This is historical evidence, not permission to repeat it. `TASK-495` tracks automated abandonment of unfinished attempts and new-slot enrollment separately.
