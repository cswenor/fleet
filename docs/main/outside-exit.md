# Owner-approved recovery after an outside exit

Never type `/exit` into a log-mode builder by hand. Use [guarded retirement](retire-builders.md#guarded-retirement) while it is live. This procedure is for configured Run-bound Main on the local Linux Orca host, **after** the exact disposable terminal was positively observed to close outside Fleet. It handles completed work only. A missing pane, `UNCONFIRMED`, a disconnect or a Pad status does not establish exit or completion.

## Before either write

Read this file from the clean Fleet source checkout the project supervisor
actually runs. For a non-editable install, stop and refer the lane to Fleet Main,
which must confirm a source checkout matching the deployed Fleet revision before
performing any owner-approved recovery. Use that same checkout and its Python
environment for every Fleet step; do not use a copy of this procedure, another
revision, or `fleet` from `PATH`. Keep the checkout and environment unchanged
throughout recovery. If the checkout or runbook cannot be verified locally,
**STOP; keep the lane occupied**.

1. Record affirmative owner approval on the launch-bound Pad item **before** acting. Name the slot, worktree ID, launch ID, phase, sequence, session and exact terminal/incarnation, and identify the positive outside-close witness. Preserve the checkout, journals and thread receipts. Resolve pending or ambiguous thread messages and record custody of outstanding steering and readiness decisions. Unfinished work or unresolved evidence: **STOP; keep the lane occupied**.
2. Keep the project and Pad quiescent through both appends. Pause launches, retirement, pane/worktree changes and journal access for this lane. Coordinate with Pad editors: no changes to the task, approval or completion evidence during recovery. Resolve any outstanding GO or arm permission and confirm no publication or merge is in flight. Obtain agreement from each actor who could publish; an unarmed snapshot is not a freeze. Do not send input or change GitHub state.
3. Get fresh affirmative evidence from the local host: no process with the exact session or launch ID and no open file under the launch journal directory. Inspect the process table and recursive open-file inventory with sufficient visibility (including detached helpers and deleted-but-open files); check OMP session ownership as well. Unknown visibility, inaccessible records, disagreement or an open file means STOP. Record the evidence, not raw process arguments or journal contents, on the same Pad item. Use the complete live Orca rosters and exact publication/merge reads below, not cached status.
4. Require the exact attempt's canonical settled result. With a PR, guarded retirement must attribute the merge to this launch and the result must not contain a standalone `No-PR:` line. Without a PR, use the canonical `No-PR: reason` result and live Pad done proof. A merge alone is not completion. Start only from `STARTED`; any PARK intent or receipt means STOP and hold for the normal PARK procedure. Never promote an uncertain startup.

## Reference append sequence

Save the Python block from this installed file to a private script. Run it with
that install's interpreter as
`/absolute/python -IB /private/outside-exit.py /absolute/installed-fleet`.
Without a call at the end it only loads the definitions and does not read or
write a lane. After the checklist, append the reviewed call to
`record_outside_exit` and run the same command in the configured Main terminal
immediately after collecting the manual host proofs. Pass the canonical
configured path and exact current launch, phase and sequence. `approval` is the
recorded Pad comment ID for the owner approval and close witness; before
calling, verify it and record fresh process/journal proofs on the same item.
`pr` is the proven merged PR number or `None` for canonical No-PR. These are
reviewed operator inputs, not evidence inferred from strings.

```python
import sys
from dataclasses import replace
from pathlib import Path


def require(ok, message):
    if not ok:
        raise ValueError(message)


require(sys.flags.isolated and len(sys.argv) == 2,
        'Use the Fleet interpreter with -IB SCRIPT /absolute/installed-fleet')
checkout = Path(sys.argv[1])
require(checkout.is_absolute(), 'Installed Fleet checkout must be absolute')
checkout = checkout.resolve(strict=True)
require((checkout / 'docs/main/outside-exit.md').is_file(),
        'Read this procedure from the installed Fleet checkout')
require('fleet' not in sys.modules, 'Fleet was loaded before checkout selection')
sys.path.insert(0, str(checkout))
import fleet
require(Path(fleet.__file__).resolve().parent == checkout / 'fleet',
        'Fleet package did not load from the installed checkout')
from fleet.commands import orca
from fleet.lane_reconcile import _OUTSIDE_EXIT_SOURCE
from fleet.lane_retirement import _completion, _exact, _require_publication_quiescent
from fleet.lanelog import _launch_observation, locked
from fleet.steering import _main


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
    proof = _completion(c, started, pr)
    require(proof and proof['kind'] == ('investigation' if pr is None else 'merge'),
            'No exact canonical completion')
    return proof


def record_outside_exit(c, slot, launch, phase, seq, approval, *, pr=None):
    actor = _main(c, operation='outside-exit recovery')
    require(c['lane_log'] == 'log' and slot in c['builder']['slots']
            and str(Path(slot).resolve()) == slot and approval, 'Wrong config, slot or approval')
    with locked(c, slot, existing=True) as log:
        lane = log.snapshot()
        require(phase in ('STARTED', 'SETTLED') and (lane.phase, lane.seq, lane.launch_id) == (phase, seq, launch)
                and lane.accepted_at is not None and lane.request['run'] == c['coordinator']['run']
                and lane.request['pty_process'] == 'exec-omp' and lane.terminal != actor,
                'Launch, authority or phase changed')
        if phase == 'STARTED':
            _require_publication_quiescent(c, lane)
            proof = {**vacancy(c, slot, lane), 'owner_approval': approval, 'actor': actor}
            started = lane
            settled = log.append('settled_outcome', {
                **_launch_observation(lane),
                'evidence': {**_exact(lane), 'disposition': 'EXITED',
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
        _require_publication_quiescent(c, settled)
        proof = {**vacancy(c, slot, settled), 'owner_approval': approval, 'actor': actor}
        require(completion(c, started, pr) == settled.evidence['completion'], 'Completion proof changed')
        return log.append('release', {'launch_id': launch, 'shell': {
            **_exact(settled), 'observed_slot': settled.slot, 'observed_seq': settled.seq,
            'state': 'WITNESSED-CLOSED', 'proof': proof,
        }}, expected_seq=settled.seq)
```

Record both committed sequence numbers and the resulting phase on Pad. If interrupted after settlement, inspect the log read-only and escalate to Main and the owner. `SETTLED` is occupied; stock `reconcile` refuses this receipt. Do not launch or append settlement again. With owner confirmation and the same checklist refreshed, pass `SETTLED` and its current sequence to resume only release against the original approval and completion. `FREE` is not launch approval. The lease serializes Fleet's log, not replacement journal inodes, Pad edits or authorized publication. Do not write without operator quiescence.

**Worked precedent:** fleet `TASK-489` records the owner approval and observed Email Sherpa release separately. Main verified the exact `STARTED` launch at sequence 5 and merged PR #967, appended `EXITED` at 6, re-observed closure and vacancy, then appended `WITNESSED-CLOSED` at 7. It became `FREE`; no pane input or remote write was used. This is historical evidence, not permission to repeat it. `TASK-495` tracks automated abandonment of unfinished attempts and new-slot enrollment separately.
