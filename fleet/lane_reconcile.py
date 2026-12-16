"""Main's observation-only recovery for disposable create-only lanes."""
from dataclasses import replace
import os
from pathlib import Path
import sys

from . import health, lane_retirement, lane_threads, lanelog, steering
from .commands import CommandError, json_run, orca
from .launcher import _exact_tree, _observe_startup
from .restart import PROC, _foreground


_OUTSIDE_EXIT = 'outside_exit'
_OUTSIDE_PHASES = ('DISPATCHED', 'UNCONFIRMED', 'STARTED', 'PARKED')


def _startup(c, log, lane, tree, panes):
    if len(panes) != 1:
        raise ValueError('startup reconciliation requires exactly one worktree pane')
    pane = panes[0]
    handle, incarnation = pane['terminal'], pane['incarnation_id']
    if not handle or not incarnation or handle == c['coordinator']['terminal']:
        raise ValueError('startup reconciliation requires an exact builder pane')
    if lane.phase == 'DISPATCHING':
        target = replace(lane, terminal=handle, incarnation=incarnation)
    else:
        if (handle, incarnation) != (lane.terminal, lane.incarnation):
            raise ValueError('startup pane does not match the journaled incarnation')
        target = lane
    lane_retirement._terminal(c, target, tree, active=True)
    kind, observed = _observe_startup(lane, tree['path'], Path(lane.request['journal_dir']), wait_seconds=0)
    if kind != 'started':
        raise ValueError('startup reconciliation withheld: ' + observed['reason'])
    process = _foreground(c, lane_retirement._process_record(target), tree['path'], handle)
    proof = {**observed['proof'], 'process': process}
    if lane.phase == 'DISPATCHING':
        payload = lanelog._launch_acceptance(lane, handle, incarnation, proof | {
            'source': 'orca_pane_and_omp_startup',
        })
        return log.append('reconcile_dispatch_accepted', payload, expected_seq=lane.seq)
    return log.append('reconcile_started', {**observed, 'proof': proof}, expected_seq=lane.seq)


def _local_roster(c, field, *command):
    response = orca(c, *command, '--environment', 'local')
    rows = response.get(field) if isinstance(response, dict) else None
    if (not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows)
            or response.get('truncated') is not False
            or type(response.get('totalCount')) is not int or response['totalCount'] != len(rows)
            or response.get('hostScope') != {'hostIds': ['local'], 'omittedHostIds': []}):
        raise ValueError('outside exit requires a complete local Orca roster')
    return rows


def _vacant(c, lane, slot):
    trees = _local_roster(c, 'worktrees', 'worktree', 'list', '--repo', 'id:' + c['orca_repo_id'])
    tree = _exact_tree({'worktrees': trees}, slot)
    if (tree['id'] != lane.request['worktree'] or tree.get('hostId') != 'local'
            or tree.get('repoId') != c['orca_repo_id'] or tree.get('isArchived') is not False):
        raise ValueError('outside exit requires the exact recorded local worktree')
    state = 'absent'
    for row in _local_roster(c, 'terminals', 'terminal', 'list'):
        handle, incarnation = row.get('handle'), row.get('incarnationId')
        if (row.get('executionHostId') != 'local'
                or not all(isinstance(value, str) and value.strip() for value in (handle, incarnation))
                or not all(key in row and (row[key] is None or isinstance(row[key], str) and row[key].strip())
                           for key in ('worktreeId', 'worktreePath'))
                or (row['worktreePath'] is not None and not Path(row['worktreePath']).is_absolute())):
            raise ValueError('outside exit requires known local pane identities and membership')
        # Unlike the lane-only projection, inspect the recorded identity even
        # when it is reported outside the configured slots.
        if handle == lane.terminal or incarnation == lane.incarnation:
            if (state != 'absent' or handle != lane.terminal or incarnation != lane.incarnation
                    or row.get('connected') is not False or row.get('writable') is not False
                    or row['worktreeId'] is not None or row['worktreePath'] is not None):
                raise ValueError('outside exit requires the exact pane gone from the slot and not live')
            state = 'disconnected'
        elif health._log_pane(row, {tree['id']: tree}, {slot}, None):
            raise ValueError('outside exit requires a vacant slot')
    return state


def _session_gone(c, lane):
    refusal = 'outside exit cannot verify local process ownership'
    # The lease catches a resumed owner even if it did not use the original
    # argv. Match the private session/journal in procfs as well: startup and
    # stopped processes can exist without a live broker lease.
    try:
        lease = json_run(['omp', 'session', 'lease', '--json', '--', lane.session_id], c['root'])
        if not isinstance(lease, dict) or lease.get('unknown') != [] or not isinstance(lease.get('held'), list):
            raise ValueError(refusal)
        if lease['held']:
            raise ValueError('outside exit refused: OMP session still has an owner')
        journal = Path(lane.request['journal_dir'])
        if not journal.is_absolute() or not (PROC / 'self/cmdline').read_bytes():
            raise ValueError(refusal)
        mount = next((line.split(' - ', 1) for line in (PROC / 'self/mountinfo').read_text().splitlines()
                      if line.split()[4] == str(PROC)), None)
        if (mount is None or mount[1].split()[0] != 'proc'
                or any(opt.startswith('hidepid=') and opt not in ('hidepid=0', 'hidepid=off')
                       for opt in mount[1].split()[2].split(','))):
            raise ValueError(refusal)
        session_key = os.fsencode(lane.session_id)
        journal_key = os.fsencode(str(journal))
        for proc in PROC.iterdir():
            if not proc.name.isdecimal():
                continue
            try:
                cmdline = (proc / 'cmdline').read_bytes()
            except FileNotFoundError:
                continue  # Vanished during the scan.
            if session_key in cmdline or journal_key in cmdline:
                raise ValueError('outside exit refused: local process still names the session or journal')
            if cmdline.partition(b'\0')[0].rsplit(b'/', 1)[-1] != b'omp':
                continue
            try:
                # The local Fleet builder runs under this UID. Other users'
                # OMP descriptors are not readable; exact argv still blocks above.
                uid = next((line.split()[1:] for line in (proc / 'status').read_text().splitlines()
                            if line.startswith('Uid:')), ())
                if len(uid) != 4 or not all(value.isdecimal() for value in uid):
                    raise ValueError(refusal)
                if str(os.getuid()) not in uid:
                    continue
                for fd in (proc / 'fd').iterdir():
                    try:
                        path = fd.readlink()
                    except FileNotFoundError:
                        continue
                    if path.is_absolute() and path.is_relative_to(journal):
                        raise ValueError('outside exit refused: local OMP still has the journal open')
            except FileNotFoundError:
                continue  # OMP exited before the descriptor scan.
    except (CommandError, OSError) as exc:
        raise ValueError(refusal) from exc


def _outside_proof(c, lane, slot):
    pane = _vacant(c, lane, slot)
    _session_gone(c, lane)
    return {'source': _OUTSIDE_EXIT, 'worktree': lane.request['worktree'], 'pane': pane,
            'process': 'lease_and_procfs_clear'}


def _settle_outside(c, log, lane, slot, actor, evidence, pr, resume_note):
    run = c['coordinator']['run']
    if (lane.phase not in _OUTSIDE_PHASES or lane.accepted_at is None
            or not lane.terminal or lane.terminal == actor or not lane.incarnation
            or lane.request.get('run') != run):
        raise ValueError('outside exit requires an exact accepted task launch on the configured Run')
    _, attempt = lane_threads._read_attempt(c, lane, parked_replay=lane.phase == 'PARKED')
    result = attempt.get('result')
    receipts = attempt.get('steering', {}).values()
    if (lane_threads._pending_decision(attempt)
            or (attempt.get('thread_id') and not attempt.get('recorded'))
            or (result is not None and not result.get('settled_at'))
            or ('next_report' in attempt and not attempt['next_report'].get('recorded'))
            or any(row['status'] != 'sent' for row in receipts)):
        raise ValueError('outside exit requires Main to reconcile pending or ambiguous thread actions')
    if lane.request.get('auto_merge') or c.get('publication', {}).get('mode') == 'auto_merge':
        lane_retirement._require_publication_quiescent(c, lane)

    attestation = {'evidence': evidence, 'terminal': actor, 'run': run}
    details = {}
    if resume_note is not None:
        if lane.phase == 'PARKED':
            raise ValueError('PARKED task requires its retirement completion proof')
        proof = _outside_proof(c, lane, slot)
        details = {'outcome': 'EXITED-OUTSIDE', 'resume': lane_retirement._resume_evidence(
            c, lane, slot, resume_note, attestation, receipts, operation='outside exit')}
    elif lane.phase not in ('STARTED', 'PARKED'):
        raise ValueError('unconfirmed task outside exit requires --resume-note')
    else:
        details['completion'] = lane_retirement._completion(c, lane, pr)
        proof = _outside_proof(c, lane, slot)
    steering._main(c, operation='outside exit reconcile')
    return log.append('settled_outcome', {**lanelog._launch_observation(lane), 'evidence': {
        **lane_retirement._exact(lane), 'disposition': 'EXITED', 'proof': proof,
        'attestation': attestation, **details,
    }}, expected_seq=lane.seq)


def _release_outside(c, log, lane, slot):
    operation = 'outside exit release'
    if lane.request.get('run') != c['coordinator']['run']:
        raise ValueError(f'{operation} requires the configured Run recorded at launch')
    resume = lane.evidence.get('resume')
    if resume is not None:
        note_lines = lane_retirement._resume_note_lines(
            c, lane, resume['resume_note'], resume['outstanding_steering'], operation=operation)
        lane_retirement._resume_checkout(lane, slot, resume['backup_ref'], operation=operation,
                                         note_lines=note_lines, recorded_head=resume['head'])
    steering._main(c, operation=operation)
    _session_gone(c, lane)
    pane = _vacant(c, lane, slot)
    return lane_retirement._record_release(log, lane, {**lane.evidence['proof'], 'pane': pane})


def reconcile(c, slot, launch_id, seq, *, evidence=None, pr=None, resume_note=None):
    actor = os.environ.get('ORCA_TERMINAL_HANDLE')
    if not actor or actor != c['coordinator']['terminal']:
        raise ValueError('reconcile requires the configured Main terminal identity')
    if evidence is not None:
        if not evidence.strip() or len(evidence) > 2000 or not evidence.isprintable():
            raise ValueError('outside exit requires one non-empty printable line of evidence (at most 2000 characters)')
        if pr is not None and (pr < 1 or resume_note is not None):
            raise ValueError('outside exit requires a positive --pr and does not combine it with --resume-note')
    elif pr is not None or resume_note is not None:
        raise ValueError('log-mode reconcile --pr or --resume-note requires outside exit --evidence')
    if not sys.platform.startswith('linux'):
        raise ValueError('log-mode reconciliation requires local Linux process proof')
    if slot not in c['builder']['slots'] or str(Path(slot).resolve()) != slot:
        raise ValueError('reconcile requires the exact canonical configured slot path')
    with lanelog.locked(c, slot, wait_seconds=15, existing=True) as log:
        lane = log.snapshot()
        if not lane.imported or not launch_id or lane.launch_id != launch_id:
            raise ValueError('reconcile requires the exact current imported launch ID')
        if type(seq) is not int or seq != lane.seq:
            raise ValueError(f'stale lane sequence {seq}; current is {lane.seq}')
        if str(Path(slot).resolve()) != slot:
            raise ValueError('slot path changed before the lease; reconcile withheld')
        request = lane.request
        if (request.get('pty_process') != 'exec-omp' or not request.get('worktree') or
                (lane.phase == 'DISPATCHING' and (
                    lane.intent.get('mode') != 'create' or lane.intent.get('worktree') != request['worktree']))):
            raise ValueError('reconciliation requires a disposable create-only exec-OMP launch')
        if lane.phase == 'STARTED':
            lane_threads.require_no_pending_park(c, lane)
        if evidence is not None:
            steering._main(c, operation='outside exit reconcile')
            settled = _settle_outside(c, log, lane, slot, actor, evidence, pr, resume_note)
            updated = _release_outside(c, log, settled, slot)
        elif lane.phase == 'SETTLED' and lane.evidence['proof'].get('source') == _OUTSIDE_EXIT:
            updated = _release_outside(c, log, lane, slot)
        elif lane.phase == 'RESERVED':
            updated = log.append('cancel_reservation', {'launch_id': launch_id,
                                 'reason': 'no committed dispatch intent'}, expected_seq=seq)
        else:
            inventory = health.collect(c)
            tree = _exact_tree(inventory, slot)
            if tree['id'] != request['worktree']:
                raise ValueError('reconcile requires the recorded worktree')
            panes = [pane for pane in inventory['panes'] if pane['path'] == slot]
            if lane.phase in ('DISPATCHING', 'DISPATCHED', 'UNCONFIRMED'):
                updated = _startup(c, log, lane, tree, panes)
            elif lane.phase == 'RETIRING':
                expected = {'path': slot, 'terminal': lane.terminal, 'incarnation_id': lane.incarnation}
                if panes and panes != [expected]:
                    raise ValueError('retirement reconciliation has conflicting worktree membership')
                process = lane.intent.get('process')
                if not process:
                    raise ValueError('retirement reconciliation lacks the intent-bound process')
                proof = lane_retirement._wait_exited(c, lane, process)
                lane_retirement._terminal(c, lane, tree, active=False)
                updated = lane_retirement._settle(log, lane, proof)
            elif lane.phase == 'SETTLED':
                updated = lane_retirement._release(c, log, lane, tree)
            else:
                raise ValueError(f'no witness-based reconciliation is available in {lane.phase}')
        result = {'launch_id': launch_id, 'phase': updated.phase, 'seq': updated.seq, 'event': updated.last_event}
        if outcome := (updated.evidence or {}).get('outcome'):
            result['outcome'] = outcome
        return result
