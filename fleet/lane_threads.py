"""Disposable task thread receipts; only the lane fold grants ownership."""
from hashlib import sha256
import os
from pathlib import Path
import time
from uuid import uuid4

from . import lane_completion, lanelog, restart, state, threads
from .commands import CommandError, json_run, orca, run
from .launcher import resolve_model
from .mailbox import NativeProcessNotStarted, request


_COMMANDS = ('open', 'result', 'ready', 'needs-next')


def _live(c, lane, slot):
    row = orca(c, 'terminal', 'show', '--terminal', lane.terminal)['terminal']
    launch = lane.request
    if (row.get('handle') != lane.terminal or row.get('incarnationId') != lane.incarnation
            or row.get('worktreePath') != slot or row.get('worktreeId') != launch['worktree']
            or row.get('connected') is not True or row.get('writable') is not True or row.get('orphaned')):
        raise ValueError('thread terminal ownership is unknown or changed')
    threads.identity(c)  # Requires the caller to be unbound; never bind a builder.
    authority, argv = launch['authority'], launch['argv']
    identity = authority.get('file_identity')
    if (authority.get('executable') != argv[0] or not isinstance(identity, list)
            or len(identity) != 4 or any(type(value) is not int for value in identity)):
        raise ValueError('launch lacks the approved OMP executable identity')
    record = {'argv': argv, 'session_id': lane.session_id, 'session_dir': launch['journal_dir'],
              'executable_identity': tuple(identity), 'pty_process': 'exec-omp'}
    restart._session_log(record, purpose='thread')
    lease = json_run(['omp', 'session', 'lease', '--json', '--', lane.session_id], c['root'])
    if lease.get('held') != [lane.session_id] or lease.get('unknown') != []:
        raise ValueError('recorded OMP session is not positively live')
    restart._foreground(c, record, slot, lane.terminal)


def _open(c, lane, slot, attempt, save):
    branch = lane.request['branch']
    if run(['git', 'branch', '--show-current'], slot).strip() != branch:
        raise ValueError('thread open requires the journaled task branch')
    if 'result' in attempt:
        raise ValueError('this attempt is completing or settled')
    if not attempt.get('recorded'):
        # Freeze the thread ID before the first Pad write, including on an
        # ambiguous Pad outcome. A repeat can record only this same thread.
        if 'thread_id' not in attempt:
            attempt['thread_id'] = 'fleet-' + str(uuid4())
            save()
        threads.pad(c, lane.ref, f'Pad-Ref: {lane.ref}\nFleet task thread: {attempt["thread_id"]}\n'
                    f'Attempt: {lane.launch_id}\nBranch: {branch}\nSlot: {slot}\n'
                    f'Terminal (disposable): {lane.terminal}')
        attempt['recorded'] = True
        save()


def _deliver(c, lane, slot, attempt, save, key, report, *, kind, subject, label):
    """One native send: absent -> SENDING -> SENT -> Pad recorded."""
    thread_id = attempt['thread_id']
    # Readiness proof can involve several external reads. Recheck the live
    # binding after those reads, still under the same lease.
    _live(c, lane, slot)
    if key not in attempt:
        def intent():
            if report.get('completion', {}).get('kind') == 'investigation':
                # Pad may have reopened during model, liveness or capability
                # checks. Keep this final read before SENDING, not on replay.
                lane_completion.require_investigation_done(c, lane)
            report['status'] = 'sending'
            attempt[key] = report
            save()

        try:
            reply = request(c, 'send', '--from', lane.terminal, '--to', 'run:' + lane.request['run'],
                            '--type', kind, '--thread-id', thread_id, '--subject', subject,
                            '--body', report['body'], before_submit=intent)
        except NativeProcessNotStarted:
            del attempt[key]
            save()
            raise
        except (CommandError, OSError, UnicodeError) as exc:
            if key not in attempt:
                raise  # Cold capability failure never persisted an intent.
            raise ValueError('native send outcome unknown; reconcile native inbox; never resend') from exc
        message = reply.get('message')
        message_id = message.get('id') if isinstance(message, dict) else None
        if not isinstance(message_id, str) or not message_id:
            raise ValueError('native send outcome unknown; reconcile native inbox; never resend')
        report.update(status='sent', message_id=message_id)
        save()
    if report['status'] != 'sent':
        raise ValueError('ambiguous native send; reconcile native inbox; never resend')
    if not report.get('recorded'):
        threads.pad(c, lane.ref, f'Pad-Ref: {lane.ref}\nFleet task thread: {thread_id}\n'
                    f'Attempt: {lane.launch_id}\nBranch: {lane.request["branch"]}\nSlot: {slot}\n'
                    f'{label}: {report["message_id"]}\n{report["body"]}')
        report['recorded'] = True
        save()


def _result(c, lane, slot, attempt, save, body):
    if not body.strip():
        raise ValueError('thread result requires a nonempty outcome')
    report = attempt.get('result')
    if report is None:
        if lane_completion._NO_PR.search(body):
            lane_completion._require_clock(c)
            if time.time() < lane.accepted_at + lane_completion._MARGIN:
                raise ValueError('wait at least 60 seconds after launch before settling a no-PR result')
        report = {'body': body}
    elif body != report['body']:
        raise ValueError('result already journaled with a different body')
    _deliver(c, lane, slot, attempt, save, 'result', report, kind='status',
             subject=f'{lane.ref}: result', label='Result report')
    if 'settled_at' not in report:
        report['settled_at'] = time.time()
        save()
    if 'handoff_boundary' not in report:
        # Pad writers do not take the lease. Sample only after the canonical
        # settlement is durable; a retry may stamp a later boundary.
        report['handoff_boundary'] = time.time()
        save()
    return report


def _completion(c, lane, attempt, next_ref, pr):
    if pr is not None:
        proof = lane_completion.select_merge(c, lane, pr=pr)
        if next_ref is not None:
            proof['handoff'] = lane_completion.select_handoff(c, lane, next_ref=next_ref,
                                                              boundary=proof['merged_at'])
        return proof
    result = attempt['result']
    return lane_completion.select(c, lane, next_ref=next_ref, settlement=lane_completion.Settlement(
        **attempt['scope'], result=result['body'], settled_at=result['settled_at'],
        handoff_boundary=result.get('handoff_boundary')))


def _next(c, lane, slot, attempt, save, next_ref, body, pr):
    if 'settled_at' not in attempt.get('result', {}):
        raise ValueError('readiness requires the exact canonical attempt to be settled')
    ref = lane.ref
    if next_ref is None:
        subject, label = f'{ref}: NEEDS-NEXT-REF', 'Needs-next report'
    else:
        subject, label = f'{ref}: FRESH-READY {next_ref}', 'Ready report'
    report = attempt.get('next_report')
    if report is not None:
        if report['next_ref'] != next_ref or report['completion'].get('pr') != pr:
            raise ValueError('a different next report already exists; use its native thread')
    else:
        proof = _completion(c, lane, attempt, next_ref, pr)
        outcome = (f'Published: https://github.com/{c["repo"]}/pull/{pr}' if pr is not None
                   else f'Investigation complete (no PR): {proof["evidence"]}')
        report = {'next_ref': next_ref, 'completion': proof}
        if next_ref is None:
            report['body'] = f'Pad-Ref: {ref}\nNEEDS-NEXT-REF\n{ref} complete in {slot}; needs next ref\n{outcome}'
        else:
            selection = resolve_model(c, next_ref)['_model_selection']
            handoff = proof['handoff']
            report.update(selection, handoff=handoff, body=(
                f'Pad-Ref: {ref}\nFRESH-READY {next_ref}\nHandoff: {next_ref} comment {handoff}\n'
                f'Next {selection["model_description"]}; re-resolved at Main-approved launch\n'
                f'{outcome}\n{body}').rstrip())
    _deliver(c, lane, slot, attempt, save, 'next_report', report, kind='question', subject=subject, label=label)
    return report


def execute(c, args):
    command = args.thread_command
    if command not in _COMMANDS:
        raise ValueError(f'thread {command} is unavailable in disposable log mode')
    threads._name(args.ref)  # Validate the user-supplied Pad reference.
    caller = os.environ.get('ORCA_TERMINAL_HANDLE')
    if not caller or caller == c['coordinator']['terminal']:
        raise ValueError('log-mode threads require the builder terminal identity')
    slot = orca(c, 'terminal', 'show', '--terminal', caller)['terminal'].get('worktreePath')
    requested = getattr(args, 'slot', None)
    if slot not in c['builder']['slots'] or (requested is not None and str(Path(requested).resolve()) != slot):
        raise ValueError('thread requires the exact configured slot')
    with lanelog.locked(c, slot, wait_seconds=15, existing=True) as log:
        if str(Path(slot).resolve()) != slot:
            raise ValueError('slot path changed before the lease; thread command withheld')
        lane = log.snapshot()
        launch = lane.request or {}
        if (not lane.imported or lane.phase != 'STARTED' or lane.terminal != caller or lane.accepted_at is None
                or launch.get('pty_process') != 'exec-omp' or not launch.get('worktree')
                or not launch.get('branch') or (command != 'ready' and args.ref != lane.ref)):
            raise ValueError('thread requires the exact current primary journal launch')
        if launch.get('run') != c['coordinator']['run'] or launch.get('pad_workspace') != c['pad_workspace']:
            raise ValueError('thread requires the Run and Pad workspace recorded at launch')
        # One file per launch, independent of all legacy receipts. The slot
        # lease covers the read, observations, send and every atomic replacement.
        digest = sha256(lane.launch_id.encode()).hexdigest()
        name = f'{lane.slot}-thread-{digest}'
        scope = {field: getattr(lane, field) for field in (
            'slot', 'seq', 'launch_id', 'session_id', 'terminal', 'incarnation')}
        attempt = state.read(c, name, {'scope': scope})
        if attempt.get('scope') != scope:
            raise ValueError('thread receipt does not match the current journal launch and sequence')
        if command != 'open' and not attempt.get('recorded'):
            raise ValueError('thread requires the recorded primary attempt; run thread open first')

        def save():
            state.write(c, name, attempt)

        if command == 'open':
            _live(c, lane, slot)
            _open(c, lane, slot, attempt, save)
            report = {'recorded': True}
        elif command == 'result':
            report = _result(c, lane, slot, attempt, save, args.body)
        else:
            report = _next(c, lane, slot, attempt, save, args.ref if command == 'ready' else None,
                           getattr(args, 'body', ''), args.pr)
        return {'ref': lane.ref, 'thread_id': attempt['thread_id'], 'attempt': lane.launch_id, 'slot': slot,
                'settled': 'settled_at' in attempt.get('result', {}), **report}
