"""Main-only recovery of a running log-mode launch after terminal loss."""
from dataclasses import replace
import os
from pathlib import Path
import sys

from . import health, lane_threads, lanelog, restart, state, steering
from .commands import CommandError, orca
from .launcher import _exact_tree
from .service_env import _executable_identity


def _old_terminal(c, terminal):
    try:
        result = orca(c, 'terminal', 'show', '--terminal', terminal)
    except CommandError as exc:
        if exc.code == 'terminal_handle_stale':
            return exc.code
        raise ValueError(f'Cannot verify that the previous terminal is gone ({exc.code}).') from exc
    row = result.get('terminal') if isinstance(result, dict) else None
    if not isinstance(row, dict) or row.get('handle') != terminal or type(row.get('connected')) is not bool:
        raise ValueError('Previous terminal response does not prove its connection state.')
    return 'disconnected' if row['connected'] is False else None


def _resumed_process(journal_dir):
    uid = os.getuid()
    directory_arg = os.fsencode(journal_dir)
    owner = None
    for proc in restart.PROC.iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            if proc.stat().st_uid != uid:
                continue
            args = (proc / 'cmdline').read_bytes().split(b'\0')
        except (FileNotFoundError, ProcessLookupError):
            continue
        if directory_arg not in args[1:]:
            continue
        if owner is not None:
            raise ValueError('More than one local process has the launch journal directory in its argv.')
        owner = proc, args
    if owner is None:
        raise ValueError('No local process has the launch journal directory in its argv.')
    proc, args = owner
    if args[-1] == b'':
        args.pop()
    return [os.fsdecode(arg) for arg in args], list(_executable_identity(proc / 'exe'))


def _carry_attempt(c, name, before, after, *, retry):
    missing = object()
    attempt = state.read(c, name, missing)
    if attempt is missing or (retry and isinstance(attempt, dict) and attempt.get('scope') == after):
        return None, None
    if not isinstance(attempt, dict) or attempt.get('scope') != before:
        raise ValueError('Thread scope does not match the previous launch pane and sequence.')
    if 'park' in attempt:
        raise ValueError('PARK has already begun for this launch.')
    receipts = [attempt.get(key, {}) for key in ('question', 'result', 'next_report')]
    receipts.extend(attempt.get('steering', {}).values())
    if any(receipt.get('status') == 'sending' for receipt in receipts):
        raise ValueError('Thread has an unresolved sending receipt; reconcile it before reattaching.')
    message_id = None
    question = lane_threads._pending_decision(attempt)
    if question and question.get('reply') is None:
        message_id = question.get('message_id')
        if question.get('status') != 'sent' or not isinstance(message_id, str) or not message_id:
            raise ValueError('Open question lacks a confirmed native message ID.')
        attempt.setdefault('set_aside', []).append(attempt.pop('question'))
    attempt['scope'] = after
    return attempt, message_id


def reattach(c, slot, launch_id):
    actor = steering._main(c, operation='reattach')
    if not sys.platform.startswith('linux'):
        raise ValueError('Reattach requires local Linux process proof.')
    if slot not in c['builder']['slots'] or str(Path(slot).resolve()) != slot:
        raise ValueError('Reattach requires the exact canonical configured slot path.')
    with lanelog.locked(c, slot, wait_seconds=15, existing=True, operation='reattach') as log:
        lane = log.snapshot()
        if str(Path(slot).resolve()) != slot:
            raise ValueError('Slot path changed before the lease; reattach withheld.')
        if (not lane.imported or not launch_id or lane.launch_id != launch_id or lane.phase != 'STARTED'
                or lane.request.get('pty_process') != 'exec-omp' or not lane.request.get('worktree')):
            raise ValueError('Reattach requires the exact STARTED imported exec-OMP launch.')
        if lane.request.get('run') != c['coordinator']['run']:
            raise ValueError('Configured coordinator Run differs from the Run recorded at launch.')
        if lane.request.get('pad_workspace') != c['pad_workspace']:
            raise ValueError('Configured Pad workspace differs from the workspace recorded at launch.')
        gone = _old_terminal(c, lane.terminal)
        retry = gone is None and lane.last_event == 'reattached'
        if gone is None and not retry:
            raise ValueError('Previous terminal is still connected.')
        inventory = health.collect(c)
        if _exact_tree(inventory, slot)['id'] != lane.request['worktree']:
            raise ValueError('Reattach requires the recorded worktree.')
        panes = [pane for pane in inventory['panes'] if pane['path'] == slot]
        if len(panes) != 1:
            raise ValueError('Reattach requires exactly one pane in the slot.')
        terminal, incarnation = panes[0].get('terminal'), panes[0].get('incarnation_id')
        if not terminal or not incarnation or terminal == actor:
            raise ValueError('Reattach requires an exact pane other than Main.')
        if retry and (terminal, incarnation) != (lane.terminal, lane.incarnation):
            raise ValueError('Previous terminal is still connected and does not match the reattached pane.')
        if not retry and terminal == lane.terminal:
            raise ValueError('Reattach requires a different terminal handle.')
        argv, identity = _resumed_process(lane.request['journal_dir'])
        if retry:
            if argv != lane.request['argv'] or identity != lane.request['authority']['file_identity']:
                raise ValueError('Running command or executable no longer matches the reattached pane.')
            target = lane
            previous = lane.evidence['previous']
        else:
            target = replace(lane, seq=lane.seq + 1, terminal=terminal, incarnation=incarnation,
                             request=lanelog._reattached_request(lane, argv, identity))
            previous = {'terminal': lane.terminal, 'incarnation': lane.incarnation}
        try:
            lane_threads._live(c, target, slot)
        except (KeyError, TypeError) as exc:
            raise ValueError('Cannot prove the resumed terminal and session are live.') from exc
        name, after = lane_threads._attempt_name(lane), lane_threads._attempt_scope(target)
        before = {**after, **previous, 'seq': target.seq - 1}
        attempt, message_id = _carry_attempt(c, name, before, after, retry=retry)
        if retry:
            recorded_id = lane.evidence['proof'].get('set_aside_question')
            if attempt is not None and message_id != recorded_id:
                raise ValueError('Thread question does not match the committed reattachment proof.')
            message_id = recorded_id
        else:
            proof = {'source': 'orca_pane_and_live_omp_session', 'previous_terminal': gone,
                     'set_aside_question': message_id}
            target = log.append('reattached', {**lanelog._launch_observation(lane),
                'terminal': terminal, 'incarnation': incarnation,
                'evidence': {'disposition': 'RESUMED', 'slot': lane.slot, 'launch_id': launch_id,
                             'session_id': lane.session_id, 'terminal': terminal, 'incarnation': incarnation,
                             'previous': previous, 'argv': argv, 'file_identity': identity, 'proof': proof},
            }, expected_seq=lane.seq)
        if attempt is not None:
            state.write(c, name, attempt)
        return {'launch_id': launch_id, 'ref': lane.ref, 'slot': slot, 'phase': target.phase,
                'seq': target.seq, 'event': target.last_event, 'terminal': terminal,
                'previous_terminal': previous['terminal'], 'set_aside_question': message_id}
