"""Main's observation-only recovery for disposable create-only lanes."""
from dataclasses import replace
import os
from pathlib import Path
import sys

from . import health, lane_retirement, lane_threads, lanelog
from .launcher import _exact_tree, _observe_startup
from .restart import PROC, _foreground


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


def _vacant_processes(lane):
    boot = (PROC / 'sys/kernel/random/boot_id').read_text().strip()
    if not boot:
        raise ValueError('local boot identity unavailable; vacancy withheld')
    process = (lane.intent or {}).get('process')
    if process and process.get('boot_id') == boot and not lane_retirement._process_exited(process):
        raise ValueError('vacancy withheld: the exact retirement process is still present')
    # Match the entire invocation including the private session dir and UUID.
    # Check suffixes to include the pinned Python bootstrap before it execs OMP.
    argv = [os.fsencode(arg) for arg in lane.request['argv']]
    uid = os.geteuid()
    for proc in PROC.iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            if proc.stat().st_uid != uid:
                continue
            cmdline = (proc / 'cmdline').read_bytes().split(b'\0')[:-1]
        except (FileNotFoundError, ProcessLookupError):
            continue  # Exited during enumeration.
        if cmdline[-len(argv):] == argv:
            raise ValueError('vacancy withheld: a matching local launch process is present')
    return boot


def _operator_settle(c, log, lane, tree, panes, reason):
    if lane.phase not in lanelog._OPERATOR_SETTLE:
        raise ValueError(f'operator vacancy is unavailable in {lane.phase}')
    if not reason.strip() or len(reason) > 2000 or not reason.isprintable():
        raise ValueError('--operator-vacate requires a non-secret printable reason (1–2000 characters)')
    if panes:
        raise ValueError('vacancy withheld: the recorded worktree still contains a pane')
    boot = _vacant_processes(lane)
    return log.append('operator_settled', {**lanelog._launch_observation(lane), 'evidence': {
        'actor': c['coordinator']['terminal'], 'reason': reason, 'worktree': tree['id'],
        'boot_id': boot, 'panes': [], 'matching_processes': [],
    }}, expected_seq=lane.seq)


def reconcile(c, slot, launch_id, seq, operator_reason=None):
    actor = os.environ.get('ORCA_TERMINAL_HANDLE')
    if not actor or actor != c['coordinator']['terminal']:
        raise ValueError('reconcile requires the configured Main terminal identity')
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
        if lane.phase == 'RESERVED' and operator_reason is None:
            updated = log.append('cancel_reservation', {'launch_id': launch_id,
                                 'reason': 'no committed dispatch intent'}, expected_seq=seq)
        else:
            inventory = health.collect(c)
            tree = _exact_tree(inventory, slot)
            if tree['id'] != request['worktree']:
                raise ValueError('reconcile requires the recorded worktree')
            panes = [pane for pane in inventory['panes'] if pane['path'] == slot]
            if operator_reason is not None:
                updated = _operator_settle(c, log, lane, tree, panes, operator_reason)
            elif lane.phase in ('DISPATCHING', 'DISPATCHED', 'UNCONFIRMED'):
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
        return {'launch_id': launch_id, 'phase': updated.phase, 'seq': updated.seq, 'event': updated.last_event}
