# Owner-approved recovery after an outside exit

Never type `/exit` into a log-mode builder by hand. Use [guarded retirement](retirement-and-recovery.md) while it is live. This procedure is for configured Run-bound Main on the local Linux Orca host, **after** the exact disposable terminal was positively observed to close outside Fleet. It handles completed work only. A missing pane, `UNCONFIRMED`, a disconnect or a Pad status does not establish exit or completion.

## Before either write

Identify the absolute Fleet source checkout actually used by the installed
Fleet command, not the consumer checkout or another clone. The `fleet` on
`PATH` must be a Python entry point with a direct absolute interpreter
shebang. Use that exact interpreter path, including any virtualenv prefix.
The script checks where the actual entry point imports Fleet during `--help`,
without forcing the supplied checkout onto the import path. A non-editable
package installed into `site-packages` does not qualify, even if its original
checkout is still present. The checkout must contain the compatible helper
baseline, with unchanged private helper sources and successful imports.
If an upgrade changes a required helper, re-vendor a compatible Fleet skill.
Unverifiable or incompatible install: **STOP; keep the lane occupied**.
The preflight guards against version drift in a normally operated installation,
not deliberate tampering with checkout metadata, timestamps or bytecode.
Keep `PATH`, the Python environment and the installation unchanged throughout
recovery.

1. Record affirmative owner approval on the launch-bound Pad item **before** acting. Name the slot, worktree ID, launch ID, phase, sequence, session and exact terminal/incarnation, and identify the positive outside-close witness. Preserve the checkout, journals and thread receipts. Resolve pending or ambiguous thread messages and record custody of outstanding steering and readiness decisions. Unfinished work or unresolved evidence: **STOP; keep the lane occupied**.
2. Keep the project and Pad quiescent through both appends. Pause launches, retirement, pane/worktree changes and journal access for this lane. Coordinate with Pad editors: no changes to the task, approval or completion evidence during recovery. Resolve any outstanding GO or arm permission and confirm no publication or merge is in flight. Obtain agreement from each actor who could publish; an unarmed snapshot is not a freeze. Do not send input or change GitHub state.
3. Get fresh affirmative evidence from the local host: no process with the exact session or launch ID and no open file under the launch journal directory. Inspect the process table and recursive open-file inventory with sufficient visibility (including detached helpers and deleted-but-open files); check OMP session ownership as well. Unknown visibility, inaccessible records, disagreement or an open file means STOP. Record the evidence, not raw process arguments or journal contents, on the same Pad item. Use the complete live Orca rosters and exact publication/merge reads below, not cached status.
4. Require the exact attempt's canonical settled result. With a PR, guarded retirement must attribute the merge to this launch and the result must not contain a standalone `No-PR:` line. Without a PR, use the canonical `No-PR: reason` result and live Pad done proof. A merge alone is not completion. Start only from `STARTED`; any PARK intent or receipt means STOP and hold for the normal PARK procedure. Never promote an uncertain startup.

## Reference append sequence

Save the Python block to a private script. Run it unmodified first with the
Fleet interpreter as `/absolute/python -B /private/outside-exit.py /absolute/installed-fleet`.
Exit 0 means the compatibility preflight passed; without a call at the end it
does not read or write a lane. After the checklist, append the reviewed call to
`record_outside_exit` and rerun the same command in the configured Main terminal.
The script reruns preflight before the call. In that one process, call it
immediately after collecting the manual host proofs. Pass the canonical
configured path and exact current launch, phase and sequence. `approval` is the
recorded Pad comment ID for the owner approval and close witness; before
calling, verify it and record fresh process/journal proofs on the same item.
`pr` is the proven merged PR number or `None` for canonical No-PR. These are
reviewed operator inputs, not evidence inferred from strings.

```python
import contextlib
import io
import runpy
import shutil
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path


def require(ok, message):
    if not ok:
        raise ValueError(message)


def preflight():
    require(not sys.flags.isolated and len(sys.argv) == 2,
            'Use the installed Fleet interpreter with -B SCRIPT /absolute/installed-fleet')
    checkout = Path(sys.argv[1])
    require(checkout.is_absolute(), 'Installed Fleet checkout must be absolute')
    checkout = checkout.resolve(strict=True)
    git = ['git', '--no-replace-objects', '-C', str(checkout)]
    baseline = '7feb156fdc55883ca336cf0cc30502084d665eea'
    require(Path(subprocess.check_output(
        [*git, 'rev-parse', '--show-toplevel'], text=True).strip()).resolve() == checkout,
        'Expected the installed Fleet checkout root')
    require(subprocess.run(
        [*git, 'merge-base', '--is-ancestor', baseline, 'HEAD']).returncode == 0,
        'Installed Fleet does not contain the outside-exit helper baseline')
    for helper in ('commands', 'lane_reconcile', 'lane_retirement', 'lanelog', 'steering'):
        path = f'fleet/{helper}.py'
        pinned = subprocess.check_output([*git, 'cat-file', 'blob', f'{baseline}:{path}'])
        require((checkout / path).read_bytes() == pinned,
                f'Installed Fleet helper differs from the outside-exit baseline: {path}')
    return checkout


def verify_entry_point(checkout):
    entry = shutil.which('fleet')
    require(entry, 'No installed Fleet entry point on PATH')
    entry = Path(entry).resolve(strict=True)
    with entry.open('rb') as script:
        require(script.readline(4096).rstrip() == b'#!' + bytes(Path(sys.executable)),
                'Use the exact Python interpreter from the Fleet entry-point shebang')
    require('fleet' not in sys.modules, 'Fleet was loaded before entry-point verification')
    # Match the entry point's script-directory import path; never prepend checkout.
    if not sys.flags.safe_path:
        sys.path[0] = str(entry.parent)
    saved_argv = sys.argv
    sys.argv = [str(entry), '--help']
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            runpy.run_path(str(entry), run_name='__main__')
    except SystemExit as exc:
        require(exc.code == 0, 'Installed Fleet --help failed')
    finally:
        sys.argv = saved_argv
    cli = sys.modules.get('fleet.cli')
    require(cli and Path(cli.__file__).resolve() == checkout / 'fleet' / 'cli.py',
            'Installed Fleet entry point did not load from the verified checkout')


# Do not read stale bytecode from the installed checkout or write new caches.
bytecode_cache = tempfile.TemporaryDirectory(prefix='fleet-outside-exit-')
sys.pycache_prefix = bytecode_cache.name
sys.dont_write_bytecode = True
verify_entry_point(preflight())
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
