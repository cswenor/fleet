"""Main-only abandonment and create-only enrollment; no native mutations."""
import os
from pathlib import Path
import re
import sys

from . import dispatcher, lane_import, lane_retirement, lane_threads, lanelog, publication, restart, steering
from .commands import CommandError, json_run, orca

_PROC = Path('/proc')


def _authorize(c, slot, operation):
    if c.get('lane_log') != 'log' or not sys.platform.startswith('linux'):
        raise ValueError(f'{operation} requires disposable log mode on the local Linux Orca host')
    if not Path(slot).is_dir() or str(Path(slot).resolve()) != slot:
        raise ValueError(f'{operation} requires an existing canonical slot path')
    return steering._main(c, operation=operation)


def _roster(c, resource):
    field = resource + 's'
    reply = orca(c, resource, 'list', '--environment', 'local', '--limit', '1000')
    rows = reply.get(field) if isinstance(reply, dict) else None
    if (not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows)
            or reply.get('errors') or reply.get('truncated') is not False
            or type(reply.get('totalCount')) is not int or reply['totalCount'] != len(rows)
            or reply.get('hostScope') != {'hostIds': ['local'], 'omittedHostIds': []}):
        raise ValueError('slot replacement requires a complete local Orca roster')
    return rows


def _vacant(c, slot, lane=None):
    paths, matches = {}, []
    for row in _roster(c, 'worktree'):
        tree_id, path = row.get('id'), row.get('path')
        if (not lanelog._text(tree_id) or not lanelog._text(path) or not Path(path).is_absolute()
                or tree_id in paths or row.get('hostId') != 'local'):
            raise ValueError('slot replacement requires known local worktree identities and paths')
        paths[tree_id] = str(Path(path).resolve())
        if paths[tree_id] == slot:
            matches.append(row)
    if (len(matches) != 1 or matches[0].get('repoId') != c['orca_repo_id']
            or matches[0].get('isArchived') is not False
            or (lane and matches[0]['id'] != lane.request['worktree'])):
        raise ValueError('slot replacement requires the exact registered local worktree')
    target = matches[0]['id']
    for pane in _roster(c, 'terminal'):
        handle, incarnation = pane.get('handle'), pane.get('incarnationId')
        if (pane.get('executionHostId') != 'local' or not lanelog._text(handle)
                or not lanelog._text(incarnation) or not all(
                    key in pane and (pane[key] is None or lanelog._text(pane[key]))
                    for key in ('worktreeId', 'worktreePath'))):
            raise ValueError('slot replacement requires known local pane identity and membership')
        path, tree_id = pane['worktreePath'], pane['worktreeId']
        if ((path is not None and not Path(path).is_absolute())
                or (path is None and tree_id is not None and tree_id not in paths)):
            raise ValueError('slot replacement requires known local pane membership')
        if (tree_id == target or (path is not None and str(Path(path).resolve()) == slot)
                or (lane and (handle == lane.terminal or incarnation == lane.incarnation))):
            raise ValueError('slot replacement requires a vacant slot and no recorded pane')
    if not Path(slot).is_dir() or str(Path(slot).resolve()) != slot:
        raise ValueError('canonical slot changed while observing vacancy')
    return target


def _session_absent(c, lane):
    # This corroborates the witnessed close. It is not a journal-writer barrier:
    # neither old OMP filenames nor their bytes authorize either transition.
    refusal = 'slot abandonment cannot verify local process ownership'
    try:
        lease = json_run([lane.request['argv'][0], 'session', 'lease', '--json', '--', lane.session_id], c['root'])
        if not isinstance(lease, dict) or not isinstance(lease.get('held'), list) or lease.get('unknown') != []:
            raise ValueError(refusal)
        if lease['held']:
            raise ValueError('slot abandonment refused: OMP session still has an owner')
        mounts = (line.split(' - ', 1) for line in (_PROC / 'self/mountinfo').read_text().splitlines())
        proc_mount = next((right.split() for left, right in mounts if left.split()[4] == str(_PROC)), ())
        if (len(proc_mount) < 3 or proc_mount[0] != 'proc' or not (_PROC / 'self/cmdline').read_bytes()
                or any(opt.startswith('hidepid=') and opt not in ('hidepid=off', 'hidepid=0')
                       for opt in proc_mount[2].split(','))):
            raise ValueError(refusal)
        names = {os.fsencode(value) for value in (lane.launch_id, lane.session_id, lane.request['journal_dir'])}
        caller = str(os.getpid())
        for process in _PROC.iterdir():
            if not process.name.isdecimal() or process.name == caller:
                continue
            try:
                argv = (process / 'cmdline').read_bytes().split(b'\0')
            except FileNotFoundError:
                continue  # Exited during inspection.
            if any(arg in names or arg.partition(b'=')[2] in names for arg in argv):
                raise ValueError('slot abandonment refused: local process names the exact launch or session')
    except (CommandError, OSError, IndexError, UnicodeError) as error:
        raise ValueError(refusal) from error


def _outstanding(c, lane):
    _, attempt = lane_threads._read_attempt(c, lane)
    if ('park' in attempt or 'result' in attempt
            or ('thread_id' in attempt and attempt.get('recorded') is not True)):
        raise ValueError('slot abandonment requires an unfinished attempt without PARK or ambiguous thread registration')
    outstanding = set()

    def collect(row):
        if row.get('status') != 'sent' or not lanelog._text(row.get('message_id')):
            raise ValueError('slot abandonment requires reconciliation of ambiguous task-thread actions')
        if not row.get('acknowledged_at'):
            outstanding.add(row['message_id'])

    for row in attempt.get('steering', {}).values():
        collect(row)
    if question := lane_threads._pending_decision(attempt):
        if question.get('question_recorded') is not True:
            raise ValueError('slot abandonment requires reconciliation of an unrecorded decision')
        collect(question)
    if 'next_report' in attempt:
        report = attempt['next_report']
        if report.get('recorded') is not True:
            raise ValueError('slot abandonment requires reconciliation of an unrecorded next report')
        collect(report)
    return outstanding


_NON_AFFIRMATIVE = re.compile(r'^(?:none|unknown|pending|tbd|draft|unverified|unconfirmed|n/a)\b', re.I)
_PUBLICATION_GRANT = re.compile(r'^(?:MERGE GO|RELEASE) PR\b', re.M)


def _concrete(value):
    return (not _NON_AFFIRMATIVE.match(value)
            and lane_threads._has_action_outside_placeholders(value))


def _note(rows, ids, comment, header, after, scope, extra, *, backup_prefix=None):
    matches = [row for row in rows if row.get('id') == comment]
    if (len(matches) != 1 or (matches[0].get('workspace_id'), matches[0].get('item_id')) != ids
            or not isinstance(matches[0].get('body'), str)):
        raise ValueError('slot abandonment requires the exact comments on the launch-bound Pad item')
    row = matches[0]
    timestamp = restart._timestamp(row.get('created_at')).timestamp()
    first, _, tail = row['body'].partition('\n')
    if first != header or timestamp < after:
        raise ValueError('Pad abandonment comment has the wrong action or predates the required boundary')
    lines = tail.splitlines()
    if not lines or lines[-1] != 'Attestation: FINAL':
        raise ValueError('Pad abandonment requires a final signed-off attestation, not a draft')
    allowed = scope.keys() | extra
    fields = {}
    backup_line = None
    for line in lines[:-1]:
        if backup_prefix is not None and line.startswith(backup_prefix):
            if backup_line is not None:
                raise ValueError('duplicate Pad backup ref')
            backup_line = line
            continue
        field, sep, value = line.partition(': ')
        if not sep or field not in allowed or field in fields:
            raise ValueError('unexpected or duplicate Pad abandonment field')
        fields[field] = value.strip()
    if any(fields.get(key) != value for key, value in scope.items()):
        raise ValueError('Pad abandonment approval and custody must both name the exact launch and branch')
    return fields, backup_line, timestamp


def _require_no_new_grants(rows, ids, approved_at):
    # Main records authorizations on the exact Pad item before issuing them.
    # Refuse even a different PR on this item rather than assuming it used a
    # different branch. Equal timestamps cannot prove the grant came first.
    for row in rows:
        body = row.get('body')
        if (row.get('workspace_id'), row.get('item_id')) != ids or not isinstance(body, str):
            raise ValueError('slot abandonment requires complete publication history on the launch-bound Pad item')
        if (_PUBLICATION_GRANT.search(body)
                and restart._timestamp(row.get('created_at')).timestamp() >= approved_at):
            raise ValueError('slot abandonment withheld: publication grant recorded at or after owner approval')


def _pad_proof(c, lane, slot, approval_id, custody_id):
    request = lane.request
    ids = request.get('pad_workspace_id'), request.get('pad_item_id')
    if not all(lanelog._text(value) for value in ids) or request.get('pad_workspace') != c['pad_workspace']:
        raise ValueError('slot abandonment requires the Pad workspace and item recorded at launch')
    outstanding = _outstanding(c, lane)
    policy = dispatcher.status_policy(c)
    item = dispatcher.pad(c, 'item', 'show', lane.ref)
    status = dispatcher.fields(item).get('status') if isinstance(item, dict) else None
    if (not isinstance(item, dict) or (item.get('workspace_id'), item.get('id')) != ids
            or item.get('ref') != lane.ref or status not in (*policy['not_started'], *policy['in_progress'])):
        raise ValueError('slot abandonment requires the exact launch-bound Pad item to remain resumable')
    rows = dispatcher.pad(c, 'item', 'comments', lane.ref)
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError('slot abandonment requires readable Pad comments')
    scope = {'Slot': slot, 'Worktree': request['worktree'], 'Launch': lane.launch_id, 'Phase': lane.phase,
             'Seq': str(lane.seq), 'Session': lane.session_id, 'Terminal': lane.terminal,
             'Incarnation': lane.incarnation, 'Repo-ID': str(request['repo_id']), 'Branch': request['branch']}
    approval, _, at = _note(rows, ids, approval_id, f'{lane.ref} outside-exit owner approval', lane.accepted_at,
                            scope, {'Decision', 'Close', 'Close-Evidence'})
    _require_no_new_grants(rows, ids, at)
    drain = {'GO', 'RELEASE', 'Armers', 'In-Flight'}
    custody, backup_line, _ = _note(
        rows, ids, custody_id, f'{lane.ref} outside-exit Main custody', at, scope,
        drain | outstanding | {'Publication', 'Publication-Evidence', 'Host', 'Host-Evidence', 'Next-Action'},
        backup_prefix=f'refs/heads/fleet-backup/{lane.ref}-{lane.launch_id} ',
    )
    if (approval.get('Decision') != 'APPROVED ABANDONMENT' or approval.get('Close') != 'WITNESSED'
            or not _concrete(approval.get('Close-Evidence', ''))):
        raise ValueError('Pad abandonment requires affirmative owner approval and positive close witness evidence')
    if (custody.get('Publication') != 'FROZEN'
            or any(custody.get(key) not in ('NONE', 'DRAINED') for key in drain)
            or not _concrete(custody.get('Publication-Evidence', ''))):
        raise ValueError('Pad abandonment requires affirmative publication freeze and authorization/actor drain')
    if (custody.get('Host') != 'VERIFIED EXITED' or not _concrete(custody.get('Host-Evidence', ''))
            or not _concrete(custody.get('Next-Action', ''))):
        raise ValueError('Pad abandonment requires affirmative host proof and concrete WIP custody')
    missing = sorted(mid for mid in outstanding if not _concrete(custody.get(mid, '')))
    if missing:
        raise ValueError('Pad custody requires a concrete disposition for: ' + ', '.join(missing))
    _, head, backup = lane_threads._backup_checkout(lane, slot, (backup_line,), operation='slot abandonment')
    return {'owner_approval': approval_id, 'custody': custody_id, 'head': head, 'backup_ref': backup,
            'outstanding_messages': sorted(outstanding)}


def abandon(c, slot, launch_id, seq, approval, custody):
    operation = 'slot abandonment'
    actor = _authorize(c, slot, operation)
    if slot not in c['builder']['slots'] or not approval or not custody or approval == custody:
        raise ValueError('slot abandonment requires a configured slot and distinct Pad approval and custody IDs')
    # Fleet arm and abandonment exclude each other; Main must also hold the
    # procedural freeze, including actors using GitHub directly.
    with publication._outside_exit_lock(c), lanelog.locked(
            c, slot, wait_seconds=15, existing=True) as log:
        lane = log.snapshot()
        if (not lane.imported or (lane.launch_id, lane.seq) != (launch_id, seq)
                or lane.phase not in ('STARTED', 'UNCONFIRMED') or lane.accepted_at is None):
            raise ValueError('slot abandonment requires the exact STARTED or UNCONFIRMED launch and sequence')
        request = lane.request
        if (request.get('run') != c['coordinator']['run'] or lane.terminal == actor
                or request.get('pty_process') != 'exec-omp' or not request.get('worktree')
                or type(request.get('repo_id')) is not int or not request.get('branch')):
            raise ValueError('slot abandonment requires the recorded Run, repository and a disposable builder launch')
        steering._main(c, operation=operation)
        worktree = _vacant(c, slot, lane)
        _session_absent(c, lane)
        proof = _pad_proof(c, lane, slot, approval, custody)
        lane_retirement._require_publication_quiescent(c, lane)
        updated = log.append('abandon', {**lanelog._launch_observation(lane), 'evidence': {
            **lane_retirement._exact(lane), 'disposition': 'ABANDONED',
            'proof': {**proof, 'actor': actor, 'run': request['run'], 'worktree': worktree,
                      'source': 'witnessed_outside_close_and_drained_publication'},
        }}, expected_seq=seq)
    return {'slot': slot, 'launch_id': launch_id, 'ref': lane.ref, 'phase': updated.phase, 'seq': updated.seq}


def enroll(c, slot, replaces):
    operation = 'slot enrollment'
    actor = _authorize(c, slot, operation)
    if (slot in c['builder']['slots'] or replaces not in c['builder']['slots']
            or str(Path(replaces).resolve()) != replaces):
        raise ValueError('enroll a different path before replacing the configured ABANDONED slot in builder.slots')
    abandoned = lanelog.read_snapshot(c, replaces)
    if (abandoned.phase != 'ABANDONED' or abandoned.request.get('run') != c['coordinator']['run']
            or abandoned.request.get('pad_workspace') != c['pad_workspace']):
        raise ValueError('slot enrollment requires a configured ABANDONED predecessor on this Run and workspace')

    def observe():
        lane_import._require_unused_slot(Path(c['_state']), slot)
        steering._main(c, operation=operation)
        return {
            'worktree': _vacant(c, slot), 'actor': actor, 'run': c['coordinator']['run'],
            'source': lanelog._ENROLLMENT_SOURCE, 'replaces': abandoned.slot,
            'abandoned_launch': abandoned.launch_id, 'abandoned_seq': abandoned.seq,
        }

    updated = lanelog._enroll(c, slot, observe)
    return {'slot': slot, 'replaces': replaces, 'phase': updated.phase, 'seq': updated.seq}
