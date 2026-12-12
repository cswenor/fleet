"""Retire a finished, disposable log-mode probe, without touching legacy state."""
import os
from pathlib import Path
import sys
import time

from . import health, lanelog
from .commands import CommandError, orca
from .launcher import _exact_tree
from .restart import _exited_shell, _idle, _process_exited


def _terminal(c, lane, tree):
    row = orca(c, 'terminal', 'show', '--terminal', lane.terminal)['terminal']
    if (row.get('handle') != lane.terminal or row.get('incarnationId') != lane.incarnation
            or row.get('worktreeId') != tree['id'] or row.get('worktreePath') != tree['path']
            or row.get('connected') is not True or row.get('writable') is not True
            or row.get('orphaned') or not row.get('tabId') or not row.get('leafId')):
        raise ValueError('exact retirement pane disconnected, changed or unknown')
    return row


def _exact(lane):
    return {'session_id': lane.session_id, 'terminal': lane.terminal, 'incarnation': lane.incarnation}


def _shell_event(lane, shell_state, proof):
    return {'launch_id': lane.launch_id, 'shell': {
        **_exact(lane), 'observed_slot': lane.slot, 'observed_seq': lane.seq,
        'state': shell_state, 'proof': proof,
    }}


def _wait_exited(process):
    deadline = time.monotonic() + 15
    while not _process_exited(process):
        if time.monotonic() >= deadline:
            raise ValueError('exact OMP exit unconfirmed; do not resend /exit; reconcile required')
        time.sleep(0.25)


def _shell(c, lane, tree, process):
    # Only called after EXITED is committed. A shell frame alone is not proof.
    deadline = time.monotonic() + 5
    while True:
        terminal = _terminal(c, lane, tree)
        screen = orca(c, 'terminal', 'read', '--terminal', lane.terminal, '--screen')['terminal']
        if screen.get('handle') != lane.terminal:
            raise ValueError('shell screen belongs to another terminal; reconcile required')
        try:
            shell = _exited_shell(process, lane.terminal)
        except (ValueError, OSError):
            shell = None
        if shell:
            proof = {'process': shell, 'tab': terminal['tabId']}
            if health.shell_ready(screen):
                return 'CLEAN', proof
            if health.shell_reply_residue('\n'.join(screen.get('tail', []))):
                return 'RESIDUE', proof
        if time.monotonic() >= deadline:
            raise ValueError('exact shell unconfirmed after exit; leave the pane untouched and reconcile')
        time.sleep(0.25)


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
        if lane.phase == 'RESIDUE':
            raise ValueError('shell residue; clear the pane manually and run reconcile')
        if lane.phase != 'STARTED':
            raise ValueError(f'cannot retire launch in {lane.phase}; do not repeat native actions; reconcile required')
        if lane.terminal in (os.environ.get('ORCA_TERMINAL_HANDLE'), c['coordinator']['terminal']):
            raise ValueError('retire cannot target the operator or coordinator terminal')
        inventory = health.collect(c)
        tree = _exact_tree(inventory, slot)
        expected = {'path': slot, 'terminal': lane.terminal, 'incarnation_id': lane.incarnation}
        if (tree['id'] != lane.request.get('worktree') or
                [pane for pane in inventory['panes'] if pane['path'] == slot] != [expected]):
            raise ValueError('retire requires exactly the journaled pane in the recorded worktree')
        _terminal(c, lane, tree)
        authority = lane.request['authority']
        file_identity = authority.get('file_identity')
        argv = lane.request['argv']
        if (authority.get('executable') != argv[0] or not isinstance(file_identity, list)
                or len(file_identity) != 4 or any(type(value) is not int for value in file_identity)):
            raise ValueError('launch lacks the approved OMP executable identity')
        record = {'argv': argv, 'session_id': lane.session_id, 'session_dir': lane.request['journal_dir'],
                  'terminal_incarnation_id': lane.incarnation, 'executable_identity': tuple(file_identity)}
        process = _idle(c, record, tree, lane.terminal)['process']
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
        _wait_exited(process)
        settled = log.append('settled_outcome', {
            'launch_id': launch_id, 'observed_slot': pending.slot, 'observed_seq': pending.seq,
            'observed_session_id': pending.session_id, 'evidence': {
                **_exact(pending), 'disposition': 'EXITED', 'proof': {'process': process},
            },
        }, expected_seq=pending.seq)
        shell_state, shell = _shell(c, settled, tree, process)
        observation = _shell_event(settled, shell_state, shell)
        if shell_state == 'RESIDUE':
            log.append('record_residue', observation, expected_seq=settled.seq)
            raise ValueError('shell residue; clear the pane manually and run reconcile')
        closing = log.append('close_intent', observation, expected_seq=settled.seq)
        try:
            result = orca(c, 'terminal', 'close', '--terminal', closing.terminal)
        except (CommandError, OSError) as exc:
            raise ValueError('pane close unknown; do not retry close; reconcile required') from exc
        closed = result.get('close') if isinstance(result, dict) else None
        if (not isinstance(closed, dict) or closed.get('ptyKilled') is not True
                or closed.get('handle') != closing.terminal or closed.get('tabId') != shell['tab']):
            raise ValueError('pane close reply does not match the journaled pane; do not retry; reconcile required')
        fresh = health.collect(c)
        if (_exact_tree(fresh, slot)['id'] != tree['id'] or
                any(pane['path'] == slot for pane in fresh['panes'])):
            raise ValueError('pane closed but slot is not verified empty; do not retry; reconcile required')
        released = log.append('release', _shell_event(closing, 'WITNESSED-CLOSED', {
            'source': 'orca_terminal_close', 'tab': closed['tabId'], 'ptyKilled': True,
        }), expected_seq=closing.seq)
        return {'launch_id': launch_id, 'terminal': lane.terminal, 'phase': released.phase, 'seq': released.seq}
