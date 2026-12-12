"""Disposable log-mode task receipts; the slot fold alone authorizes actions."""
from pathlib import Path
import json
import time
import uuid

from . import lanelog, parking, restart, state, threads
from .commands import orca, run
from .launcher import resolve_model
from .mailbox import request


def _check_terminal(row, caller, slot, lane):
    if (row.get('handle') != caller or row.get('incarnationId') != lane.incarnation
            or row.get('worktreePath') != slot or row.get('worktreeId') != lane.request.get('worktree')
            or row.get('connected') is not True or row.get('writable') is not True or row.get('orphaned')):
        raise ValueError('thread terminal ownership is unknown or changed')


def _current_session(c, lane, slot, caller):
    authority = lane.request.get('authority', {})
    identity = authority.get('file_identity')
    argv = lane.request['argv']
    if (authority.get('executable') != argv[0] or not isinstance(identity, list)
            or len(identity) != 4 or any(type(value) is not int for value in identity)):
        raise ValueError('launch lacks the approved OMP executable identity')
    record = {'argv': argv, 'session_id': lane.session_id, 'session_dir': lane.request['journal_dir'],
              'executable_identity': tuple(identity), 'pty_process': 'exec-omp'}
    restart._session_log(record, purpose='thread')
    restart._require_live_session(c, lane.session_id)
    restart._foreground(c, record, slot, caller)


def _open(c, ref, slot, launch, ledger, name, binding):
    branch = run(['git', 'branch', '--show-current'], slot).strip()
    if not branch or branch != launch['branch']:
        raise ValueError('thread open requires the journaled task branch')
    task = ledger.setdefault(ref, {'id': 'fleet-' + str(uuid.uuid4()), 'attempts': {}})
    key = launch['id']
    attempt = task['attempts'].setdefault(key, {
        **binding, 'attempt_id': key, 'branch': branch, 'questions': {}, 'settled': False})
    _check_attempt(attempt, binding, launch)
    if attempt['settled'] or 'park' in attempt or 'result_report' in attempt:
        raise ValueError('this attempt is completing or settled')
    if not attempt.get('recorded'):
        state.write(c, name, ledger)
        threads.pad(c, ref, f'Pad-Ref: {ref}\nFleet task thread: {task["id"]}\nAttempt: {key}\n'
                    f'Branch: {branch}\nSlot: {slot}\nTerminal (disposable): {binding["terminal"]}')
        attempt['recorded'] = True
        state.write(c, name, ledger)
    return {'ref': ref, 'thread_id': task['id'], 'attempt': key, **attempt}


def _check_attempt(attempt, binding, launch):
    if attempt and attempt.get('delivery') != binding['delivery']:
        raise ValueError('thread delivery context differs from thread open; use its Run and Pad workspace')
    if (any(attempt.get(field) != value for field, value in binding.items())
            or attempt.get('branch') != launch['branch'] or attempt.get('attempt_id') != launch['id']):
        raise ValueError('thread requires the exact canonical attempt; run thread open first')


def _deliver(c, save, ref, task_id, attempt, report, scope, *, kind, subject, label):
    """One native send: prepared -> sending (unknown) -> sent -> Pad recorded."""
    if report['scope'] != scope:
        raise ValueError('report belongs to a different lane observation; inspect the journal')
    if report['status'] == 'prepared':
        report['status'] = 'sending'
        save()
        message = request(c, 'send', '--from', attempt['terminal'], '--to', 'run:' + attempt['delivery']['run'],
                          '--type', kind, '--thread-id', task_id, '--subject', subject,
                          '--body', report['body']).get('message')
        message_id = message.get('id') if isinstance(message, dict) else None
        if not isinstance(message_id, str) or not message_id:
            raise ValueError('native send outcome unknown; never resend')
        report.update(status='sent', message_id=message_id, at=time.time())
        save()
    if report['status'] != 'sent' or not report.get('message_id'):
        raise ValueError('ambiguous native send; reconcile native inbox before retrying; never resend')
    if not report.get('recorded'):
        threads.pad(c, ref, f'Fleet task thread: {task_id}\nAttempt: {attempt["attempt_id"]}\n'
                    f'{label}: {report["message_id"]}\n{report["body"]}')
        report['recorded'] = True
        save()


def _settle(attempt, report, save):
    if not attempt['settled']:
        settled_at = time.time()
        report['settled_at'] = settled_at
        attempt.update(settled=True, settled_at=settled_at, result=report['body'])
        save()


def _park(c, ref, slot, launch, log, lane, attempt, task_id, save, note):
    if not note.strip():
        raise ValueError('park requires a resume-note comment ID')
    if 'result_report' in attempt:
        raise ValueError('cannot park an attempt completing through thread result')
    report = attempt.get('park')
    if report is not None and report['resume_note'] != note:
        raise ValueError('park already prepared for a different resume note')
    if lane.phase == 'STARTED':
        if (attempt['settled'] or (report is not None and
                (report['status'] != 'prepared' or report['observation'] != _scope(lane)))):
            raise ValueError('park requires the current unsettled canonical launch')
        # After a crash before the append, recheck pushed WIP and the note.
        branch, head, tolerated, count = parking._evidence(c, ref, launch, slot, note, attempt)
        body = (f'Pad-Ref: {ref}\nPARKED\nLaunch: {launch["id"]}\nAttempt: {attempt["attempt_id"]}\n'
                f'Branch: {branch}\nHEAD: {head}\nResume note: {note}\n'
                'Committed WIP is pushed; fresh session required for resume.')
        if count:
            body += (f'\nUntracked files preserved ({count} total; listing {len(tolerated)}):\n'
                     + '\n'.join(json.dumps(path, ensure_ascii=True) for path in tolerated))
        report = attempt['park'] = {
            'status': 'prepared', 'body': body, 'resume_note': note, 'branch': branch, 'head': head,
            'untracked_count': count, 'untracked_files': tolerated, 'observation': _scope(lane),
        }
        save()
        lane = log.append('parked', {**lanelog._launch_observation(lane), 'resume_note': note},
                          expected_seq=lane.seq)
    if (report is None or lane.park != {'launch_id': lane.launch_id, 'resume_note': note}
            or report['observation'] != _scope(lane, seq=lane.seq - 1)):
        raise ValueError('park receipt does not match the lane journal')
    scope = _scope(lane)
    report.setdefault('scope', scope)
    _deliver(c, save, ref, task_id, attempt, report, scope, kind='status',
             subject=f'{ref}: PARKED', label='Park report')
    _settle(attempt, report, save)
    return report


def _scope(lane, *, seq=None):
    return {'slot': lane.slot, 'seq': lane.seq if seq is None else seq, 'launch_id': lane.launch_id,
            'session_id': lane.session_id, 'terminal': lane.terminal, 'incarnation': lane.incarnation}


def _completion(c, ref, next_ref, launch, task, attempt, lane):
    if lane.phase == 'PARKED':
        if next_ref:
            raise ValueError('parked attempts cannot send FRESH-READY')
        park = attempt.get('park', {})
        if (park.get('scope') != _scope(lane) or not park.get('message_id') or not park.get('recorded')
                or park.get('resume_note') != lane.park['resume_note']
                or park.get('settled_at') != attempt['settled_at'] or park.get('body') != attempt['result']):
            raise ValueError('finish the exact PARK report before requesting a next ref')
        return {'finished_ref': ref, 'park': park}
    investigated = restart._investigation_completion(c, ref, launch, journal_attempt=(task, attempt))
    if investigated:
        report = attempt.get('result_report', {})
        at = report.get('handoff_boundary')
        if at is None or report.get('scope') != _scope(lane):
            raise ValueError('no-PR handoff boundary is missing; retry the same thread result')
        if not restart._after_completion_boundary(restart._launch_time({'at': investigated['at']}),
                                                   restart._launch_time(launch), log_mode=True):
            raise ValueError('no-PR settlement must be at least 60 seconds after launch')
        boundaries = [(restart._launch_time({'at': at}), investigated)]
    else:
        boundaries = restart._new_merge_boundaries(c, ref, restart._launch_time(launch),
                                                   branch=launch['branch'])
    if next_ref:
        boundaries = list(boundaries)
        if not boundaries:
            raise ValueError('ready requires a new merge of the launch branch or a no-PR settlement')
        handoff = restart._handoff_after(c, next_ref, ref, boundaries, concrete=True,
                                         require_declaration=True)
        if not handoff:
            raise ValueError(f'ready requires a later handoff on {next_ref} starting with '
                             f'"{ref} handoff: <next step>", at least 60 seconds after completion')
        return handoff
    for _, proof in boundaries:
        return proof
    raise ValueError('needs-next requires a new merge, no-PR settlement, or a completed PARK')


def _next(c, ref, next_ref, body, slot, launch, lane, task, attempt, save):
    if attempt['settled'] is not True:
        raise ValueError('readiness requires the exact canonical attempt to be settled')
    if next_ref and lane.phase == 'PARKED':
        raise ValueError('parked attempts cannot send FRESH-READY')
    report = attempt.get('next_report')
    if report:
        if report.get('next_ref') != next_ref:
            raise ValueError('a different next report already exists; use its native thread')
    else:
        proof = _completion(c, ref, next_ref, launch, task, attempt, lane)
        report = {'status': 'prepared', 'scope': _scope(lane), 'completion': proof, 'next_ref': next_ref}
        if next_ref:
            selection = resolve_model(c, next_ref)['_model_selection']
            outcome = (f'Published: {proof["pr"]}' if 'pr' in proof else
                       f'Investigation complete (no PR): {proof["evidence"]}')
            report.update(selection, handoff=proof['handoff'], body=(
                f'Pad-Ref: {ref}\nFRESH-READY {next_ref}\nHandoff: {next_ref} comment {proof["handoff"]}\n'
                f'Next {selection["model_description"]}; re-resolved at Main-approved launch\n'
                f'{outcome}\n{body}').rstrip())
            if 'pr' in proof:
                report['pr'] = proof['pr']
        else:
            report['body'] = f'Pad-Ref: {ref}\nNEEDS-NEXT-REF\n{ref} complete in {slot}; needs next ref'
        attempt['next_report'] = report
    _deliver(c, save, ref, task['id'], attempt, report, _scope(lane), kind='question',
             subject=f'{ref}: FRESH-READY {next_ref}' if next_ref else f'{ref}: NEEDS-NEXT-REF',
             label='Ready report' if next_ref else 'Needs-next report')
    return report


def execute(c, args):
    command = args.thread_command
    next_ref = args.ref if command == 'ready' else None
    if next_ref is not None:
        threads._name(next_ref)
    caller = threads._caller()
    # Native membership is only a way to find the lease, not authority to act.
    row = orca(c, 'terminal', 'show', '--terminal', caller)['terminal']
    slot = row.get('worktreePath')
    requested_slot = getattr(args, 'slot', None)
    if (slot not in c['builder']['slots'] or str(Path(slot).resolve()) != slot
            or (requested_slot is not None and str(Path(requested_slot).resolve()) != slot)):
        raise ValueError('thread requires the exact configured slot')
    with lanelog.locked(c, slot, wait_seconds=15, existing=True) as log:
        if Path(slot).resolve() != Path(slot):
            raise ValueError('slot path changed before the lease; thread command withheld')
        lane = log.snapshot()
        ref = lane.ref
        if (not lane.imported or lane.phase not in ('STARTED', 'PARKED') or lane.terminal != caller
                or lane.accepted_at is None or lane.request.get('pty_process') != 'exec-omp'
                or not lane.request.get('worktree') or not lane.request.get('branch')
                or (command != 'ready' and args.ref != ref)):
            raise ValueError('thread requires the exact current primary journal launch')
        if lane.phase == 'PARKED' and command in ('open', 'result'):
            raise ValueError('parked launch cannot open or settle another attempt')
        _check_terminal(orca(c, 'terminal', 'show', '--terminal', caller)['terminal'], caller, slot, lane)
        threads._require_unbound(c, caller)
        _current_session(c, lane, slot, caller)
        if run(['timedatectl', 'show', '-p', 'NTPSynchronized', '--value'], c['root']).strip() != 'yes':
            raise ValueError('log-mode threads require an NTP-synchronized Fleet host')
        binding = {'slot': slot, 'terminal': caller, 'session_id': lane.session_id, 'incarnation': lane.incarnation,
                   'delivery': {'run': c['coordinator']['run'], 'pad_workspace': c['pad_workspace']}}
        launch = {'id': lane.launch_id, 'at': lane.accepted_at, 'terminal': caller,
                  'worktree': {'path': slot}, 'branch': lane.request['branch']}
        name = threads._name(ref)
        with state.lock(c, name, operation=f'thread {command}'):
            ledger = state.read(c, name, {})
            if command == 'open':
                return _open(c, ref, slot, launch, ledger, name, binding)
            task = ledger.get(ref, {})
            attempt = task.get('attempts', {}).get(lane.launch_id, {})
            _check_attempt(attempt, binding, launch)
            if not task.get('id') or not attempt.get('recorded'):
                raise ValueError('thread requires the recorded primary attempt')

            def save():
                state.write(c, name, ledger)

            if command == 'parked':
                report = _park(c, ref, slot, launch, log, lane, attempt, task['id'], save, args.resume_note)
            elif command == 'result':
                if 'park' in attempt:
                    raise ValueError('finish the prepared PARK report with thread parked')
                no_pr = restart._no_pr_reason(args.body)
                if no_pr and time.time() < lane.accepted_at + restart._AUTHORITY_MARGIN.total_seconds():
                    raise ValueError('wait at least 60 seconds after launch before settling a no-PR result')
                report = attempt.setdefault('result_report', {
                    'status': 'prepared', 'scope': _scope(lane), 'body': args.body})
                if report['body'] != args.body:
                    raise ValueError('result already prepared with a different body')
                _deliver(c, save, ref, task['id'], attempt, report, _scope(lane), kind='status',
                         subject=f'{ref}: result', label='Result report')
                _settle(attempt, report, save)
                if no_pr and 'handoff_boundary' not in report:
                    # Sample only after canonical settlement is durable; Pad writers
                    # do not take the slot lease. A retry may stamp a later boundary.
                    report['handoff_boundary'] = time.time()
                    save()
            else:
                report = _next(c, ref, next_ref, getattr(args, 'body', ''), slot, launch,
                               lane, task, attempt, save)
            return {'ref': ref, 'attempt': lane.launch_id, 'slot': slot,
                    'settled': attempt['settled'], **report}
