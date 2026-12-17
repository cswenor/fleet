# Owner-approved recovery after an outside exit

Never type `/exit` into a log-mode builder by hand. Use [guarded retirement](retire-builders.md#guarded-retirement) while it is live. This procedure is for configured Run-bound Main on the local Linux Orca host, **after** the exact disposable terminal was positively observed to close outside Fleet. It handles completed work only. A missing pane, `UNCONFIRMED`, a disconnect or a Pad status does not establish exit or completion.

## Before either write

1. Record affirmative owner approval on the launch-bound Pad item **before** acting. Name the slot, worktree ID, launch ID, phase, sequence, session and exact terminal/incarnation, and identify the positive outside-close witness. Preserve the checkout, journals and thread receipts. Resolve pending or ambiguous thread messages and record custody of outstanding steering and readiness decisions. Unfinished work or unresolved evidence: **STOP; keep the lane occupied**.
2. Keep the project quiescent through both appends. Pause launch, retirement, pane/worktree changes and journal readers/writers for this lane. Resolve any outstanding GO or arm permission and confirm no publication command or merge is in flight. Obtain agreement from each actor who could publish; an unarmed snapshot is not a freeze. Do not send input or change GitHub state as part of this procedure.
3. Get fresh affirmative evidence from the local host: no process with the exact session or launch ID and no open file under the launch journal directory. Inspect the process table and recursive open-file inventory with sufficient visibility (including detached helpers and deleted-but-open files); check OMP session ownership as well. Unknown visibility, inaccessible records, disagreement or an open file means STOP. Record the evidence, not raw process arguments or journal contents, on the same Pad item. Use the complete live Orca rosters and exact publication/merge reads below, not cached status.
4. Identify completion: an exact launch-linked merged PR, a canonical exact-launch No-PR result with its live Pad proof, or a recorded PARK receipt matching the folded `PARKED` event and resume note. A closed-unmerged PR by itself does not qualify. Only `STARTED` or `PARKED` is supported here; do not promote an uncertain startup.

## Reference append sequence

Use the Fleet Python modules matching the installed version. In a single Main process, call `record_outside_exit` below immediately after collecting the manual host proofs. Pass the canonical configured path and the exact observed launch, phase and sequence. `approval` is the recorded Pad comment ID containing the owner approval, close witness and process/journal proofs; Main verifies the comment and its scope before invoking the code. `pr` is the proven merged PR number, or `None` for canonical No-PR/PARK. These are reviewed operator inputs, not evidence inferred from supplied strings.

```python
from pathlib import Path

from fleet import lane_retirement as retirement, lanelog, steering
from fleet.commands import orca
from fleet.lane_completion import select_merge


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
    return {'source': 'owner_approved_outside_close_and_local_roster', 'worktree': matches[0]['id']}


def record_outside_exit(c, slot, launch, phase, seq, approval, *, pr=None):
    actor = steering._main(c, operation='outside-exit recovery')
    require(c['lane_log'] == 'log' and slot in c['builder']['slots']
            and str(Path(slot).resolve()) == slot and approval, 'Wrong config, slot or approval')
    with lanelog.locked(c, slot, existing=True) as log:
        lane = log.snapshot()
        require(phase in ('STARTED', 'PARKED') and (lane.phase, lane.seq, lane.launch_id) == (phase, seq, launch)
                and lane.accepted_at is not None and lane.request['run'] == c['coordinator']['run']
                and lane.request['pty_process'] == 'exec-omp' and lane.terminal != actor,
                'Launch, authority or phase changed')
        if pr is None:
            completion = retirement._completion(c, lane, None)
            require(completion and completion['kind'] in ('investigation', 'park'), 'No canonical completion')
        else:
            require(phase == 'STARTED', 'A parked launch requires its PARK receipt')
            completion = select_merge(c, lane, pr=pr)
        retirement._require_publication_quiescent(c, lane)
        proof = {**vacancy(c, slot, lane), 'owner_approval': approval, 'actor': actor}
        settled = log.append('settled_outcome', {
            **lanelog._launch_observation(lane),
            'evidence': {**retirement._exact(lane), 'disposition': 'EXITED',
                         'proof': proof, 'completion': {**completion, 'launch_id': launch}},
        }, expected_seq=seq)
        proof = {**vacancy(c, slot, settled), 'owner_approval': approval, 'actor': actor}
        return log.append('release', {'launch_id': launch, 'shell': {
            **retirement._exact(settled), 'observed_slot': settled.slot, 'observed_seq': settled.seq,
            'state': 'WITNESSED-CLOSED', 'proof': proof,
        }}, expected_seq=settled.seq)
```

Record both committed sequence numbers and the resulting phase on Pad. If interrupted or a proof fails after settlement, inspect the log without writing. `SETTLED` is still occupied; do not rerun this two-append sequence or launch. Main must re-establish proof and reconcile the remaining release before reuse. `FREE` is not launch approval. The slot lease only serializes Fleet's log: neither the manual checks nor the sample freezes replacement journal inodes or racing authorized publication. Main must keep those actors quiescent; if that is not possible, do not write.

**Worked precedent:** fleet `TASK-489` records the owner approval and observed Email Sherpa release separately. Main verified the exact `STARTED` launch at sequence 5 and merged PR #967, appended `EXITED` at 6, re-observed closure and vacancy, then appended `WITNESSED-CLOSED` at 7. It became `FREE`; no pane input or remote write was used. This is historical evidence, not permission to repeat it. `TASK-495` tracks automated abandonment of unfinished attempts and new-slot enrollment separately.
