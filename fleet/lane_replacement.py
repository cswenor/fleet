"""Fence an outside exit permanently; enroll capacity at a different path."""
import errno
import fcntl
import os
from pathlib import Path
import signal
import sys

from . import lane_completion, lane_retirement, lane_threads, lanelog, state, steering
from .commands import CommandError, json_run, orca
from .launcher import _exact_tree

_PROC = Path('/proc')


def _authorize(c, slot, operation):
    if c.get('lane_log') != 'log':
        raise ValueError(f'{operation} requires lane_log: log')
    if str(Path(slot).resolve()) != slot or not Path(slot).is_dir():
        raise ValueError(f'{operation} requires an existing canonical slot path')
    return steering._main(c, operation=operation)


def _roster(c, field, *command):
    reply = orca(c, *command, '--environment', 'local', '--limit', '1000')
    rows = reply.get(field) if isinstance(reply, dict) else None
    if (not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows)
            or reply.get('truncated') is not False or type(reply.get('totalCount')) is not int
            or reply['totalCount'] != len(rows)
            or reply.get('hostScope') != {'hostIds': ['local'], 'omittedHostIds': []}):
        raise ValueError('slot replacement requires a complete local Orca roster')
    return rows


def _vacant(c, slot, lane=None):
    if str(Path(slot).resolve()) != slot or not Path(slot).is_dir():
        raise ValueError('canonical slot path changed during replacement')
    trees = _roster(c, 'worktrees', 'worktree', 'list', '--repo', 'id:' + c['orca_repo_id'])
    tree = _exact_tree({'worktrees': trees}, slot)
    if (tree.get('repoId') != c['orca_repo_id'] or tree.get('hostId') != 'local'
            or tree.get('isArchived') is not False or (lane and tree['id'] != lane.request['worktree'])):
        raise ValueError('slot replacement requires the exact registered local worktree')
    for pane in _roster(c, 'terminals', 'terminal', 'list'):
        handle, incarnation = pane.get('handle'), pane.get('incarnationId')
        if (pane.get('executionHostId') != 'local' or not lanelog._text(handle)
                or not lanelog._text(incarnation) or not all(
                    key in pane and (pane[key] is None or lanelog._text(pane[key]))
                    for key in ('worktreeId', 'worktreePath'))):
            raise ValueError('slot replacement requires known local pane identity and membership')
        path = pane['worktreePath']
        if path is not None and not Path(path).is_absolute():
            raise ValueError('slot replacement requires an absolute pane path')
        if (pane['worktreeId'] == tree['id'] or (path is not None and str(Path(path).resolve()) == slot)
                or (lane and (handle == lane.terminal or incarnation == lane.incarnation))):
            raise ValueError('slot replacement requires a vacant slot and no recorded pane')
    return tree['id']


def _journal_has_no_writer(journal):
    # A Linux read lease refuses any open writer regardless of process name,
    # including writers whose /proc fd links this user cannot inspect. Closing
    # each probe descriptor releases the lease immediately. A concurrent open
    # can request a lease break; use the normally ignored SIGURG, not SIGIO.
    with os.scandir(journal) as entries:
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                _journal_has_no_writer(entry.path)
                continue
            fd = state.open_private_regular(Path(entry.path), os.O_RDONLY)
            try:
                fcntl.fcntl(fd, fcntl.F_SETSIG, signal.SIGURG)
                fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_RDLCK)
            except OSError as error:
                if error.errno in (errno.EAGAIN, errno.EACCES):
                    raise ValueError('slot abandonment refused: journal writer or conflicting lease') from error
                raise
            finally:
                os.close(fd)


def _session_absent(c, lane):
    refusal = 'slot abandonment cannot verify local process ownership'
    journal = Path(lane.request['journal_dir'])
    try:
        lease = json_run(['omp', 'session', 'lease', '--json', '--', lane.session_id], c['root'])
        if not isinstance(lease, dict) or lease.get('unknown') != [] or not isinstance(lease.get('held'), list):
            raise ValueError(refusal)
        if lease['held']:
            raise ValueError('slot abandonment refused: OMP session still has an owner')
        if not journal.is_absolute() or journal.resolve() != journal or not (_PROC / 'self/cmdline').read_bytes():
            raise ValueError(refusal)
        mount = next((line.split(' - ', 1)[1].split() for line in
                      (_PROC / 'self/mountinfo').read_text().splitlines()
                      if line.split()[4] == str(_PROC)), ())
        if (len(mount) < 3 or mount[0] != 'proc' or any(
                opt.startswith('hidepid=') and opt not in ('hidepid=off', 'hidepid=0')
                for opt in mount[2].split(','))):
            raise ValueError(refusal)
        identities = (os.fsencode(lane.session_id), os.fsencode(journal))
        for proc in _PROC.iterdir():
            if not proc.name.isdecimal():
                continue
            try:
                argv = (proc / 'cmdline').read_bytes()
                if any(identity in argv for identity in identities):
                    raise ValueError('slot abandonment refused: local process names the session or journal')
            except FileNotFoundError:
                continue  # Process disappeared during inspection.
        _journal_has_no_writer(journal)
    except (CommandError, OSError, IndexError, RecursionError, UnicodeError) as error:
        raise ValueError(refusal) from error


def _custody(c, lane, comment_id):
    launch = lane.request
    workspace, item = launch.get('pad_workspace_id'), launch.get('pad_item_id')
    if not workspace or not item or launch.get('pad_workspace') != c['pad_workspace']:
        raise ValueError('slot abandonment requires the exact Pad identity recorded at launch')
    _, attempt = lane_threads._read_attempt(c, lane)
    steering_rows = attempt.get('steering', {}).values()
    if (('thread_id' in attempt and not attempt.get('recorded')) or 'park' in attempt
            or any(key in attempt and not attempt[key].get('recorded') for key in ('result', 'next_report'))
            or any(row.get('status') != 'sent' or not lanelog._text(row.get('message_id'))
                   for row in steering_rows)):
        raise ValueError('slot abandonment requires reconciliation of ambiguous task-thread actions')
    outstanding = {row['message_id'] for row in steering_rows if not row.get('acknowledged_at')}
    if question := lane_threads._pending_decision(attempt):
        if question.get('status') != 'sent' or not lanelog._text(question.get('message_id')):
            raise ValueError('slot abandonment requires reconciliation of the ambiguous decision send')
        outstanding.add(question['message_id'])
    rows = json_run(['pad', '--workspace', c['pad_workspace'], 'item', 'comments',
                     lane.ref, '--format', 'json'], c['root'])
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError('slot abandonment requires readable Pad comments')
    matches = [row for row in rows if row.get('id') == comment_id and row.get('workspace_id') == workspace
               and row.get('item_id') == item and isinstance(row.get('body'), str)]
    if len(matches) != 1:
        raise ValueError('slot abandonment requires the exact authorization comment on the recorded Pad item')
    header, _, body = matches[0]['body'].partition('\n')
    if header != f'{lane.ref} abandon: Launch: {lane.launch_id} Seq: {lane.seq}':
        raise ValueError('Pad abandonment comment must name the exact ref, launch and sequence')
    dispositions = {}
    for line in body.splitlines():
        field, sep, value = line.partition(':')
        if sep and lane_threads._has_action_outside_placeholders(value) and value.strip().upper() != 'TBD':
            dispositions[field] = value.strip()
    missing = (outstanding | {'Approved-By', 'Next-Action'}) - dispositions.keys()
    if missing:
        raise ValueError('Pad abandonment comment lacks authorization or custody: ' + ', '.join(sorted(missing)))
    return sorted(outstanding)


def abandon(c, slot, launch_id, seq, pad_comment, *, pr=None):
    operation = 'slot abandonment'
    actor = _authorize(c, slot, operation)
    if not lanelog._text(pad_comment):
        raise ValueError('slot abandonment requires a Pad authorization comment ID')
    if not sys.platform.startswith('linux'):
        raise ValueError('slot abandonment requires local Linux process proof')
    if slot not in c['builder']['slots']:
        raise ValueError('slot abandonment requires a configured slot')
    with lanelog.locked(c, slot, wait_seconds=15, existing=True) as log:
        lane = log.snapshot()
        if (not lane.imported or lane.launch_id != launch_id or lane.seq != seq
                or lane.phase not in ('STARTED', 'UNCONFIRMED') or lane.accepted_at is None):
            raise ValueError('slot abandonment requires the exact STARTED or UNCONFIRMED launch and sequence')
        if (lane.request.get('run') != c['coordinator']['run'] or lane.terminal == actor
                or lane.request.get('pty_process') != 'exec-omp' or not lane.request.get('worktree')):
            raise ValueError('slot abandonment requires the recorded Run and a disposable builder launch')
        custody = _custody(c, lane, pad_comment)
        completion = lane_completion.select_merge(c, lane, pr=pr) if pr is not None else None
        lane_retirement._require_publication_quiescent(c, lane)
        steering._main(c, operation=operation)
        _session_absent(c, lane)
        worktree = _vacant(c, slot, lane)
        updated = log.append('abandon', {**lanelog._launch_observation(lane), 'evidence': {
            **lane_retirement._exact(lane), 'disposition': 'ABANDONED',
            'proof': {'worktree': worktree, 'pane': 'absent',
                      'session': 'omp_lease_and_process_argv_clear', 'journal': 'no_open_writer',
                      'publication': 'quiescent'},
            'pad_comment': pad_comment, 'outstanding_messages': custody, 'completion': completion,
            'actor': actor, 'run': lane.request['run'],
        }}, expected_seq=seq)
    return {'slot': slot, 'launch_id': launch_id, 'ref': lane.ref, 'phase': updated.phase,
            'seq': updated.seq, 'completion': completion, 'pad_comment': pad_comment}


def enroll(c, slot):
    actor = _authorize(c, slot, 'slot enrollment')
    if slot in c['builder']['slots']:
        raise ValueError('enroll the vacant replacement before adding it to builder.slots')
    updated = lanelog._enroll(c, slot, lambda: {
        'worktree': _vacant(c, slot), 'pad_workspace': c['pad_workspace'],
        'actor': actor, 'run': c['coordinator']['run'], 'source': 'complete_local_orca_roster',
    })
    return {'slot': slot, 'phase': updated.phase, 'seq': updated.seq}
