"""Retire a finished, disposable log-mode probe, without touching legacy state."""
import os
from pathlib import Path
import sys
 
from . import health, lane_threads, lanelog
from .commands import CommandError, orca
from .launcher import _exact_tree
from .restart import _idle, _process_exited


def _terminal(c, lane, tree, *, active):
    row = orca(c, 'terminal', 'show', '--terminal', lane.terminal)['terminal']
    if (row.get('handle') != lane.terminal or row.get('incarnationId') != lane.incarnation
            or row.get('worktreeId') != tree['id'] or row.get('worktreePath') != tree['path']
            or row.get('connected') is not active or row.get('writable') is not active
            or row.get('orphaned') or not row.get('tabId') or not row.get('leafId')):
        raise ValueError('exact retirement pane disconnected, changed or unknown')
    return row


def _exact(lane):
    return {'session_id': lane.session_id, 'terminal': lane.terminal, 'incarnation': lane.incarnation}


def _wait_exited(c, lane, process):
    refusal = 'clean terminal exit unconfirmed; do not resend /exit; reconcile required'
    try:
        result = orca(c, 'terminal', 'wait', '--terminal', lane.terminal,
                      '--for', 'exit', '--timeout-ms', '15000')
        witness = result.get('wait') if isinstance(result, dict) else None
        if not isinstance(witness, dict):
            raise ValueError(refusal)
        cause = witness.get('exitCause')
        if (witness.get('handle') != lane.terminal or witness.get('condition') != 'exit'
                or witness.get('satisfied') is not True or witness.get('status') != 'exited'
                or type(witness.get('exitCode')) is not int or witness['exitCode'] != 0
                or not isinstance(cause, dict) or cause.get('kind') != 'exited'
                or type(cause.get('exitCode')) is not int or cause['exitCode'] != 0
                or not _process_exited(process)):
            raise ValueError(refusal)
    except (CommandError, OSError) as exc:
        raise ValueError(refusal) from exc
    return {'source': 'orca_terminal_wait', 'exit_code': 0, 'process': process}


def _process_record(lane):
    authority = lane.request['authority']
    file_identity = authority.get('file_identity')
    argv = lane.request['argv']
    if (authority.get('executable') != argv[0] or not isinstance(file_identity, list)
            or len(file_identity) != 4 or any(type(value) is not int for value in file_identity)):
        raise ValueError('launch lacks the approved OMP executable identity')
    return {'argv': argv, 'session_id': lane.session_id, 'session_dir': lane.request['journal_dir'],
            'terminal_incarnation_id': lane.incarnation, 'executable_identity': tuple(file_identity),
            'pty_process': 'exec-omp'}


def _settle(log, pending, proof):
    return log.append('settled_outcome', {
        **lanelog._launch_observation(pending), 'evidence': {
            **_exact(pending), 'disposition': 'EXITED', 'proof': proof,
        },
    }, expected_seq=pending.seq)


def _release(c, log, settled, tree, *, previous=None):
    closed = _terminal(c, settled, tree, active=False)
    fresh = health.collect(c)
    if ((previous is not None and (closed['tabId'], closed['leafId']) != previous)
            or _exact_tree(fresh, tree['path'])['id'] != tree['id']
            or any(pane['path'] == tree['path'] for pane in fresh['panes'])):
        raise ValueError('exact exited pane or slot vacancy unconfirmed; reconcile required')
    return log.append('release', {'launch_id': settled.launch_id, 'shell': {
        **_exact(settled), 'observed_slot': settled.slot, 'observed_seq': settled.seq,
        'state': 'WITNESSED-CLOSED', 'proof': {'source': 'orca_terminal_show_and_inventory',
                                             'tab': closed['tabId'], 'leaf': closed['leafId']},
    }}, expected_seq=settled.seq)


def retire(c, slot, launch_id):
    if c.get('lane_log') != 'log':
        raise ValueError('retire is only available in disposable lane_log: log mode')
    if not sys.platform.startswith('linux'):
        raise ValueError('log-mode retirement requires local Linux process proof')
    if slot not in c['builder']['slots'] or str(Path(slot).resolve()) != slot:
        raise ValueError('retire requires the exact canonical configured slot path')
    with lanelog.locked(c, slot, wait_seconds=15, existing=True) as log:
        lane = log.snapshot()
        if not lane.imported or lane.launch_id != launch_id:
            raise ValueError('retire requires the exact current imported launch ID')
        if lane.phase != 'STARTED':
            raise ValueError(f'cannot retire launch in {lane.phase}; do not repeat native actions; reconcile required')
        lane_threads.require_no_pending_park(c, lane)
        if lane.request.get('pty_process') != 'exec-omp':
            raise ValueError('only exec-only OMP panes support automatic retirement; manual recovery required')
        if lane.terminal in (os.environ.get('ORCA_TERMINAL_HANDLE'), c['coordinator']['terminal']):
            raise ValueError('retire cannot target the operator or coordinator terminal')
        inventory = health.collect(c)
        tree = _exact_tree(inventory, slot)
        expected = {'path': slot, 'terminal': lane.terminal, 'incarnation_id': lane.incarnation}
        if (tree['id'] != lane.request.get('worktree') or
                [pane for pane in inventory['panes'] if pane['path'] == slot] != [expected]):
            raise ValueError('retire requires exactly the journaled pane in the recorded worktree')
        terminal = _terminal(c, lane, tree, active=True)
        process = _idle(c, _process_record(lane), tree, lane.terminal)['process']
        pending = log.append('retire_intent', {'launch_id': launch_id, 'intent': {
            **_exact(lane), 'mode': 'exit', 'slot': lane.slot, 'process': process,
        }}, expected_seq=lane.seq)
        try:
            result = orca(c, 'terminal', 'send', '--terminal', lane.terminal, '--text', '/exit', '--enter')
        except (CommandError, OSError) as exc:
            raise ValueError('exit delivery unknown; do not resend /exit; reconcile required') from exc
        send = result.get('send') if isinstance(result, dict) else None
        prompt = send.get('prompt') if isinstance(send, dict) else None
        if (not isinstance(prompt, dict) or send.get('accepted') is not True
                or send.get('handle') != lane.terminal or prompt.get('processIncarnation') != lane.incarnation):
            raise ValueError('exit reply does not match the journaled pane; do not resend /exit; reconcile required')
        witness = _wait_exited(c, pending, process)
        settled = _settle(log, pending, {**witness, 'exit_input': 'orca_terminal_send_accepted'})
        released = _release(c, log, settled, tree, previous=(terminal['tabId'], terminal['leafId']))
        return {'launch_id': launch_id, 'terminal': lane.terminal, 'phase': released.phase, 'seq': released.seq}
