"""Guarded retirement of a disposable log-mode launch."""
from dataclasses import replace
import json
from pathlib import Path
import re
import sys
from urllib.parse import urlencode

from . import dispatcher, health, lane_threads, lane_vacancy, lanelog, legacy_pad, state, steering, threads
from .commands import CommandError, gh, json_run, orca
from .lane_completion import _NO_PR, select_attested_merge, select_attested_no_pr, select_merge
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
    evidence = {**_exact(pending), 'disposition': 'EXITED', 'proof': proof}
    if 'completion' in pending.intent:
        evidence['completion'] = pending.intent['completion']
    if 'error_ended' in pending.intent:
        evidence.update(outcome='ERROR-ENDED', error_ended=pending.intent['error_ended'])
    if 'abandoned_unpublished' in pending.intent:
        evidence.update(outcome='ABANDONED-UNPUBLISHED',
                        abandoned_unpublished=pending.intent['abandoned_unpublished'])
    return log.append('settled_outcome', {
        **lanelog._launch_observation(pending), 'evidence': evidence,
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


def _completion(c, lane, pr, *, attestation=None, match_ready_pr=False):
    parked = lane.phase == 'PARKED'
    _, attempt = lane_threads._read_attempt(c, lane, parked_replay=parked)
    if parked:
        if pr is not None:
            raise ValueError('PARK retirement does not accept --pr')
        if attestation is not None:
            raise ValueError('PARK retirement does not accept --attest-no-pr')
        receipt = attempt.get('park', {})
        if (lane.last_event != 'parked' or not receipt.get('recorded')
                or receipt.get('resume_note') != lane.park['resume_note']):
            raise ValueError('retirement requires the exact recorded PARK receipt')
        return {'kind': 'park', 'finished_ref': lane.ref, 'launch_id': lane.launch_id,
                'resume_note': receipt['resume_note']}
    if 'park' in attempt:
        raise ValueError('PARK in progress; resume the same receipt before retirement')
    # The probe launcher never recorded a Run. Every actual task launch does.
    if 'run' not in lane.request:
        if pr is not None:
            raise ValueError('startup probe does not accept a PR')
        if attestation is not None:
            raise ValueError('startup probe does not accept --attest-no-pr')
        return None
    result = attempt.get('result', {})
    if 'settled_at' not in result:
        raise ValueError('retirement requires the exact canonical attempt to be settled')
    external = lane_threads._external_completion(c, lane, result, pr)
    if external is not None:
        if attestation is not None:
            raise ValueError('canonical external merge cannot be replaced by attestation')
        proof = external
    elif attestation is not None:
        if not result.get('recorded') or not result.get('message_id'):
            raise ValueError('attested retirement requires the recorded canonical result message')
        proof = (select_attested_no_pr(c, lane, settled_at=result['settled_at']) if pr is None
                 else select_attested_merge(c, lane, pr=pr))
        proof['attestation'] = {**attestation, 'result_message_id': result['message_id']}
    elif pr is None:
        proof = lane_threads._investigation_completion(c, lane, attempt)
        return {**proof, 'launch_id': lane.launch_id}
    else:
        if _NO_PR.search(result['body']):
            raise ValueError('canonical No-PR result does not qualify for retirement with --pr')
        if match_ready_pr:
            ready = lane_threads._same_ref_ready_merge(attempt, lane.ref)
            if ready is not None and ready['pr'] != pr:
                raise ValueError(f'retire withheld: same-ref FRESH-READY names PR #{ready["pr"]}; '
                                 f'use --pr {ready["pr"]} instead of --pr {pr}')
        proof = select_merge(c, lane, pr=pr)
    bindings = ('repo_id', 'pad_workspace', 'pad_workspace_id', 'pad_item_id')
    if not all(lane.request.get(key) for key in bindings):
        raise ValueError('retirement requires repository and Pad identities recorded at launch')
    return {**proof, 'launch_id': lane.launch_id, **{key: lane.request[key] for key in bindings}}


def _require_publication_quiescent(c, lane, *, verified_pr):
    """Verify native publication state for all open PRs from the launch branch."""
    repo = c['repo'] if verified_pr else lane.request.get('repo')
    repo_id, branch = lane.request.get('repo_id'), lane.request.get('branch')
    if (not repo or repo.casefold() != c['repo'].casefold()
            or type(repo_id) is not int or repo_id < 1 or not branch):
        raise ValueError('auto-merge retirement requires the repository and branch recorded at launch')
    owner, name = repo.split('/')
    root = f'https://api.github.com/repos/{repo}'
    unavailable = 'retirement withheld: native auto-merge or merge queue state unavailable for the launch branch'
    publication_query = '''
        query($owner: String!, $name: String!, $pr: Int!) {
          repository(owner: $owner, name: $name) {
            databaseId
            pullRequest(number: $pr) {
              state headRefOid headRefName headRepository { databaseId }
              autoMergeRequest { enabledAt enabledBy { login } }
              mergeQueueEntry { id }
            }
          }
        }
    '''
    try:
        live = gh(c, 'api', root)
        if live['id'] != repo_id or live['full_name'].casefold() != repo.casefold():
            raise ValueError('GitHub repository identity changed since launch')
        query = urlencode({'state': 'open', 'head': f'{owner}:{branch}', 'per_page': 100})
        pages = gh(c, 'api', '--paginate', '--slurp', f'{root}/pulls?{query}')
        if not isinstance(pages, list) or not pages or not all(isinstance(page, list) for page in pages):
            raise ValueError(unavailable)
        for page in pages:
            for pull in page:
                head = pull['head']
                if head['ref'] != branch or head['repo']['id'] != repo_id:
                    continue
                number = pull['number']
                if (type(number) is not int or number < 1 or pull['state'] != 'open'
                        or pull['base']['repo']['id'] != repo_id):
                    raise ValueError(unavailable)
                data = gh(c, 'api', 'graphql', '--hostname', 'github.com',
                          '-f', 'query=' + publication_query, '-f', f'owner={owner}',
                          '-f', f'name={name}', '-F', f'pr={number}')
                if data.get('errors'):
                    raise ValueError(unavailable)
                observed_repo = data['data']['repository']
                observed = observed_repo['pullRequest']
                if (observed_repo['databaseId'] != repo_id or observed['state'] != 'OPEN'
                        or observed['headRepository']['databaseId'] != repo_id
                        or observed['headRefName'] != branch or not observed['headRefOid']
                        or observed['headRefOid'] != head['sha']):
                    raise ValueError(unavailable)
                armed, queued = observed['autoMergeRequest'], observed['mergeQueueEntry']
                if armed is not None:
                    raise ValueError(f'retirement withheld: PR #{number} has native auto-merge armed; disarm it first')
                if queued is not None:
                    raise ValueError(f'retirement withheld: PR #{number} is in the native merge queue; dequeue it first')
    except (CommandError, OSError, KeyError, TypeError, AttributeError) as error:
        raise ValueError(unavailable) from error


def _error_ended(c, lane, slot, resume_note, attestation):
    operation = 'error-ended retirement'
    if (lane.phase != 'STARTED' or lane.accepted_at is None
            or lane.request.get('run') != attestation['run']):
        raise ValueError(f'{operation} requires a STARTED task launch on the configured Run')
    _, attempt = lane_threads._read_attempt(c, lane)
    if attempt.get('thread_id') and not attempt.get('recorded'):
        raise ValueError(f'{operation} requires reconciliation of the unfinished thread open receipt')
    if 'park' in attempt:
        raise ValueError('PARK in progress; resume the same receipt before retirement')
    steering_receipts = attempt.get('steering', {}).values()
    if (lane_threads._pending_decision(attempt) or 'result' in attempt
            or any(row['status'] != 'sent' for row in steering_receipts)):
        raise ValueError(f'{operation} requires Main to reconcile pending or ambiguous thread actions')
    note = lane_threads._resume_note(c, lane, resume_note, operation=operation, require_concrete_action=True)
    note_lines = set(note.splitlines())
    outstanding = sorted(row['message_id'] for row in steering_receipts if not row.get('acknowledged_at'))
    if outstanding:
        disposition_ids = set()
        for line in note_lines:
            message_id, _, disposition = line.partition(':')
            if disposition.strip():
                disposition_ids.add(message_id)
        missing = [message_id for message_id in outstanding if message_id not in disposition_ids]
        if missing:
            raise ValueError(f'{operation} requires a dedicated "MESSAGE_ID: disposition" line in the Pad note for: '
                             + ', '.join(missing))
    backup = f'refs/heads/fleet-backup/{lane.ref}-{lane.launch_id}'

    def verify_backup(head):
        line = f'{backup} {head}'
        refs = lane_threads._inspect_git(slot, ('for-each-ref', '--format=%(refname) %(objectname) %(symref)', backup))
        if line + ' ' not in refs.splitlines() or line not in note_lines:
            raise ValueError(f'{operation} requires a direct local backup at HEAD and a matching Pad line: {line}')

    branch, head = lane_threads._clean_checkout(
        slot, lane.request['branch'], verify_backup, operation=operation,
        dirty_error=f'{operation} requires a clean tracked worktree; preserve tracked WIP locally first',
    )
    return {'launch_id': lane.launch_id, 'ref': lane.ref, 'branch': branch, 'head': head,
            'backup_ref': backup, 'resume_note': resume_note, 'outstanding_steering': outstanding,
            'attestation': attestation}


def _unpublished_checkout(c, lane, slot):
    request = lane.request
    repo, repo_id, branch = request.get('repo'), request.get('repo_id'), request.get('branch')
    if (not isinstance(repo, str) or repo.casefold() != c['repo'].casefold()
            or type(repo_id) is not int or repo_id < 1 or not branch):
        raise ValueError('abandon requires the repository ID and task branch recorded at launch')
    base = request.get('base_head')
    legacy = 'base_head' not in request
    main_oid = None

    def verify(head):
        nonlocal main_oid
        owner, name = repo.split('/')
        query = (
            'query($owner: String!, $name: String!, $branch: String!, $ref: String!) {'
            ' repository(owner: $owner, name: $name, followRenames: false) {'
            ' databaseId task: ref(qualifiedName: $ref) { name }'
            ' pullRequests(first: 1, headRefName: $branch) { totalCount }'
            ' main: ref(qualifiedName: "refs/heads/main") { prefix name target { oid } } } }'
        )
        result = gh(c, 'api', 'graphql', '--hostname', 'github.com', '-f', f'query={query}',
                    '-f', f'owner={owner}', '-f', f'name={name}', '-f', f'branch={branch}',
                    '-f', f'ref=refs/heads/{branch}')
        remote = (result.get('data') or {}).get('repository') if not result.get('errors') else None
        if not remote or type(remote.get('databaseId')) is not int or remote['databaseId'] != repo_id:
            raise ValueError('abandon requires the GitHub repository ID recorded at launch')
        if 'task' not in remote or remote['task'] is not None:
            raise ValueError('abandon requires the exact GitHub task branch to be absent')
        count = (remote.get('pullRequests') or {}).get('totalCount')
        if type(count) is not int or count != 0:
            raise ValueError('abandon cannot prove the absence of open, closed or merged PRs for the task branch')
        if not legacy:
            if head != base:
                raise ValueError('abandon requires HEAD to equal the recorded launch base')
            return
        main = remote.get('main') or {}
        oid = (main.get('target') or {}).get('oid')
        if (main.get('prefix') != 'refs/heads/' or main.get('name') != 'main'
                or not isinstance(oid, str) or not re.fullmatch(r'[0-9a-f]{40}', oid)):
            raise ValueError('abandon requires the exact live GitHub main commit for launches without a base')
        grafts = Path(slot) / lane_threads._inspect_git(slot, ('rev-parse', '--git-path', 'info/grafts')).rstrip('\n')
        if grafts.exists() or grafts.is_symlink():
            raise ValueError('abandon cannot prove main ancestry with Git grafts')
        try:
            lane_threads._inspect_git(slot, ('merge-base', '--is-ancestor', head, oid))
        except CommandError as exc:
            raise ValueError('abandon requires HEAD reachable from live GitHub main; '
                             'fetch origin main if the verified commit is missing') from exc
        main_oid = oid

    _, head = lane_threads._clean_checkout(
        slot, branch, verify, operation='abandon', dirty_error='abandon requires a clean tracked worktree',
    )
    return {'branch': branch, 'head': head, 'repo_id': repo_id,
            **({'verified_main': main_oid} if legacy else {'base_head': base})}


def _abandon(c, lane, slot, attestation):
    if (lane.phase != 'STARTED' or lane.accepted_at is None
            or lane.request.get('run') != attestation['run']):
        raise ValueError('abandon requires a STARTED task launch on the configured Run')
    name, attempt = lane_threads._read_attempt(c, lane)
    if attempt.get('thread_id') and not attempt.get('recorded'):
        raise ValueError('abandon requires reconciliation of the unfinished thread open receipt')
    if 'park' in attempt:
        raise ValueError('PARK in progress; resume the same receipt before retirement')
    steering_receipts = attempt.get('steering', {}).values()
    if (lane_threads._pending_decision(attempt) or 'result' in attempt or 'next_report' in attempt
            or any(row['status'] != 'sent' for row in steering_receipts)):
        raise ValueError('abandon requires Main to reconcile pending or ambiguous thread actions')

    ids = legacy_pad.binding(c, lane.request)
    pad_args = ['pad', '--workspace', c['pad_workspace'], 'item']
    item = json_run([*pad_args, 'show', lane.ref, '--format', 'json'], c['root'])
    if legacy_pad.item_ids(item) != ids:
        raise ValueError('abandon requires the Pad workspace and item recorded at launch')
    proof = _unpublished_checkout(c, lane, slot)
    outstanding = sorted(row['message_id'] for row in steering_receipts if not row.get('acknowledged_at'))
    head, branch = proof['head'], proof['branch']
    body = (f'Pad-Ref: {lane.ref}\nFleet Main authorized abandonment of unpublished launch {lane.launch_id} '
            f'under an owner hold (exit still subject to guarded retirement).\n'
            f'Branch: {branch}\nHEAD: {head}\nMain evidence: {attestation["evidence"]}')
    # Steering may be acknowledged while Main waits for idle. Keep that
    # mutable evidence in the final intent, not the replayable Pad comment.
    receipt = attempt.get('abandon_note')
    if receipt is None:
        receipt = attempt['abandon_note'] = {'body': body}
        state.write(c, name, attempt)
        try:
            threads.pad(c, lane.ref, body)
        except CommandError as exc:
            raise ValueError('abandon Pad write unconfirmed; reconcile the journaled comment; do not resend') from exc
    elif receipt['body'] != body:
        raise ValueError('abandon evidence differs from the journaled Pad note; reconcile before retiring')
    if not receipt.get('comment_id'):
        comments = json_run([*pad_args, 'comments', lane.ref, '--format', 'json'], c['root'])
        match = next((row['id'] for row in comments if row.get('body') == body and row.get('id')
                      and legacy_pad.note_matches(row, ids)), None)
        if not match:
            raise ValueError('abandon Pad note unconfirmed; reconcile it before retiring; do not resend')
        receipt['comment_id'] = match
        state.write(c, name, attempt)
    return {**proof, 'ref': lane.ref, 'launch_id': lane.launch_id, 'pad_comment': receipt['comment_id'],
            'outstanding_steering': outstanding, 'attestation': attestation}


def _vanished_pad_status(c, lane, ids):
    item = json_run(['pad', '--workspace', c['pad_workspace'], 'item', 'show',
                     lane.ref, '--format', 'json'], c['root'])
    if legacy_pad.item_ids(item) != ids:
        raise ValueError('vanished-session retirement requires the Pad workspace and item recorded at launch')
    return dispatcher.fields(item).get('status')


def _vanished_unmerged_basis(c, lane, proof, pad_status):
    proof['pad_status'] = pad_status
    proof.pop('remote_branch_absent', None)
    if pad_status in ('done', 'cancelled'):
        return
    request = lane.request
    head = proof['head']
    if head != request.get('base_head'):
        raise ValueError('vanished-session retirement requires Pad done/cancelled, an exact merged PR, '
                         'or HEAD at the recorded launch base with no remote task branch')
    if lane_threads._pushed_ref(c, request['repo'], proof['branch'], head, repo_id=request['repo_id'],
                                allow_absent=True) is not None:
        raise ValueError('vanished-session retirement requires the remote task branch to be absent '
                         'when relying on unchanged HEAD')
    proof['remote_branch_absent'] = True


def _vanished_checkout(c, lane, slot, pr, pad_status):
    request = lane.request
    branch, head = lane_threads._clean_checkout(
        slot, request['branch'], operation='vanished-session retirement',
        dirty_error='vanished-session retirement requires clean tracked files; preserve tracked work first',
    )
    proof = {'branch': branch, 'head': head, 'pad_status': pad_status}
    if pr is not None:
        proof['merge'] = select_merge(c, lane, pr=pr)
    else:
        _vanished_unmerged_basis(c, lane, proof, pad_status)
    if head != request.get('base_head') and head != proof.get('merge', {}).get('head_sha'):
        proof['backup_ref'] = f'refs/heads/fleet-backup/{lane.ref}-{lane.launch_id}'
    return proof


def _vanished_pad_note(c, lane, slot, name, attempt, proof, attestation, ids, *, recorded_id=None):
    pad_args = ['pad', '--workspace', c['pad_workspace'], 'item']
    body = (f'Pad-Ref: {lane.ref}\nFleet Main verified a vanished session for launch {lane.launch_id} '
            f'(slot {slot}, pane {lane.terminal}, incarnation {lane.incarnation}).\n'
            'Complete local Orca rosters show the lane vacant; the local process scan found '
            'no matching live process or open launch journal.\n'
            f'Proof: {json.dumps(proof, sort_keys=True)}\nMain evidence: {attestation["evidence"]}')
    receipt = attempt.get('vanished_note')
    if recorded_id is not None:
        if receipt is None:
            raise ValueError('vanished-session settlement lacks its original Pad note receipt')
        body = receipt['body']
    elif receipt is None:
        receipt = attempt['vanished_note'] = {'body': body}
        state.write(c, name, attempt)
        try:
            threads.pad(c, lane.ref, body)
        except CommandError as exc:
            raise ValueError('vanished-session Pad write unconfirmed; retry only to look up that comment') from exc
    if receipt['body'] != body:
        raise ValueError('vanished-session evidence differs from the journaled Pad note; reconcile before retiring')
    comments = json_run([*pad_args, 'comments', lane.ref, '--format', 'json'], c['root'])
    match = next((row['id'] for row in comments if row.get('body') == body and row.get('id')
                  and (recorded_id is None or row['id'] == recorded_id)
                  and legacy_pad.note_matches(row, ids)), None)
    if not match:
        raise ValueError('vanished-session Pad note unconfirmed; reconcile it before retiring; do not resend')
    return match


def _retire_vanished(c, log, lane, slot, pr, attestation):
    operation = 'retire --vanished-session'
    replay = (lane.phase == 'SETTLED' and lane.last_event == 'settled_outcome'
              and lane.evidence['proof'].get('source') == lane_vacancy.SOURCE)
    if ((lane.phase != 'STARTED' and not replay) or lane.accepted_at is None
            or lane.request.get('run') != attestation['run']):
        raise ValueError(f'{operation} requires an exact STARTED launch on the configured Run')
    started = replace(lane, phase='STARTED', seq=lane.seq - 1) if replay else lane
    name, attempt = lane_threads._read_attempt(c, started)
    steers = attempt.get('steering', {}).values()
    if ('park' in attempt or lane_threads._pending_decision(attempt)
            or (attempt.get('thread_id') and not attempt.get('recorded'))
            or any(key in attempt and not attempt[key].get('recorded') for key in ('result', 'next_report'))
            or any(row['status'] != 'sent' for row in steers)):
        raise ValueError(f'{operation} requires Main to reconcile pending or ambiguous thread actions and PARK')
    if replay:
        recorded = lane.evidence['proof']
        if recorded['attestation'] != attestation or (recorded.get('merge') or {}).get('pr') != pr:
            raise ValueError('retry vanished-session retirement with the original PR and Main evidence')

    vacancy = lane_vacancy.require(c, slot, lane)
    ids = legacy_pad.binding(c, lane.request)
    _require_publication_quiescent(c, lane, verified_pr=False)
    proof = _vanished_checkout(c, started, slot, pr, _vanished_pad_status(c, lane, ids))
    if replay and (proof['head'] != recorded['head'] or proof.get('merge') != recorded.get('merge')):
        raise ValueError('vanished-session checkout or merge differs from the committed settlement')
    if backup := (recorded if replay else proof).get('backup_ref'):
        git = lane_threads._inspect_git
        expected = f'{backup} {proof["head"]} '
        refs = git(slot, ('for-each-ref', '--format=%(refname) %(objectname) %(symref)', backup)).splitlines()
        if expected not in refs:
            git(slot, ('update-ref', '--no-deref', backup, proof['head'], '0' * len(proof['head'])))
    if not replay:
        proof.update(vacancy, outstanding_steering=sorted(row['message_id'] for row in steers
                                                          if not row.get('acknowledged_at')))
    pad_comment = _vanished_pad_note(c, lane, slot, name, attempt, proof, attestation, ids,
                                    recorded_id=recorded['pad_comment'] if replay else None)
    steering._main(c, operation=operation)
    # Pad and GitHub reads can outlive a local observation. Recheck the checkout
    # and both vacancy witnesses at the append boundary, without sending input.
    _, head = lane_threads._clean_checkout(
        slot, proof['branch'], operation=operation,
        dirty_error='vanished-session retirement requires clean tracked files; preserve tracked work first',
    )
    if head != proof['head']:
        raise ValueError('vanished-session retirement HEAD changed during Pad recording')
    if not replay:
        vacancy = lane_vacancy.require(c, slot, lane)
        if pr is None:
            _vanished_unmerged_basis(c, lane, proof, _vanished_pad_status(c, lane, ids))
        evidence = {**_exact(lane), 'disposition': 'EXITED',
                    'proof': {**proof, **vacancy, 'pad_comment': pad_comment, 'attestation': attestation}}
        if 'merge' in proof or proof['pad_status'] in ('done', 'cancelled'):
            evidence['completion'] = {**proof.get('merge', {'kind': 'vanished'}),
                                      'finished_ref': lane.ref, 'launch_id': lane.launch_id}
        lane = log.append('settled_outcome', {
            **lanelog._launch_observation(lane), 'evidence': evidence,
        }, expected_seq=lane.seq)
    vacancy = lane_vacancy.require(c, slot, lane)
    if pr is None:
        _vanished_unmerged_basis(c, lane, proof, _vanished_pad_status(c, lane, ids))
    released = log.append('release', {'launch_id': lane.launch_id, 'shell': {
        **_exact(lane), 'observed_slot': lane.slot, 'observed_seq': lane.seq,
        'state': 'WITNESSED-CLOSED', 'proof': vacancy,
    }}, expected_seq=lane.seq)
    return {'launch_id': lane.launch_id, 'terminal': lane.terminal, 'phase': released.phase,
            'seq': released.seq, 'pad_comment': pad_comment,
            **({'backup_ref': backup, 'head': head} if backup else {})}


def retire(c, slot, launch_id, *, pr=None, attest_pr=None, attest_no_pr=False, error_ended=False,
           abandon_unpublished=False, vanished_session=False, resume_note=None, evidence=None):
    if c.get('lane_log') != 'log':
        raise ValueError('retire is only available in disposable lane_log: log mode')
    if not sys.platform.startswith('linux'):
        raise ValueError('log-mode retirement requires local Linux process proof')
    attestation = None
    if error_ended and not resume_note:
        raise ValueError('retire --error-ended requires --resume-note')
    if not error_ended and resume_note is not None:
        raise ValueError('retire --resume-note requires --error-ended')
    special_modes = (attest_pr is not None, attest_no_pr, error_ended, abandon_unpublished, vanished_session)
    if not any(special_modes):
        if evidence is not None:
            raise ValueError('retire --evidence requires an attested, error-ended, unpublished or vanished retirement')
        actor = steering._main_terminal(c, operation='retire')
    else:
        if sum(special_modes) != 1 or (pr is not None and not vanished_session):
            raise ValueError('retirement modes are mutually exclusive; only --vanished-session accepts --pr')
        operation = 'retire ' + ('--vanished-session' if vanished_session else
                                 '--abandon-unpublished' if abandon_unpublished else
                                 '--error-ended' if error_ended else
                                 '--attest-no-pr' if attest_no_pr else '--attest-pr')
        if evidence is None or not evidence.strip() or len(evidence) > 2000 or not evidence.isprintable():
            raise ValueError(f'{operation} requires one non-empty printable line of evidence (at most 2000 characters)')
        actor = steering._main(c, operation=operation)
        if not vanished_session:
            pr = attest_pr
        attestation = {'evidence': evidence, 'terminal': actor, 'run': c['coordinator']['run']}
    if slot not in c['builder']['slots'] or str(Path(slot).resolve()) != slot:
        raise ValueError('retire requires the exact canonical configured slot path')
    with lanelog.locked(c, slot, wait_seconds=15, existing=True, operation='retire') as log:
        lane = log.snapshot()
        if not lane.imported or lane.launch_id != launch_id:
            raise ValueError('retire requires the exact current imported launch ID')
        if vanished_session:
            if lane.request.get('pty_process') != 'exec-omp' or lane.terminal == actor:
                raise ValueError('vanished-session retirement requires a disposable builder launch')
            return _retire_vanished(c, log, lane, slot, pr, attestation)
        if lane.phase not in ('STARTED', 'PARKED'):
            raise ValueError(f'cannot retire launch in {lane.phase}; do not repeat native actions; reconcile required')
        if lane.request.get('pty_process') != 'exec-omp':
            raise ValueError('only exec-only OMP panes support automatic retirement; manual recovery required')
        if lane.terminal == actor:
            raise ValueError('retire cannot target the coordinator terminal')
        # Finish remote reads before proving the composer is idle.
        completion = (None if error_ended or abandon_unpublished else
                      _completion(c, lane, pr, attestation=attestation, match_ready_pr=True))
        if not abandon_unpublished and (lane.request.get('auto_merge')
                                        or c.get('publication', {}).get('mode') == 'auto_merge'):
            _require_publication_quiescent(c, lane, verified_pr=pr is not None)
        error_proof = _error_ended(c, lane, slot, resume_note, attestation) if error_ended else None
        abandon_proof = _abandon(c, lane, slot, attestation) if abandon_unpublished else None
        if abandon_proof:
            # Pad I/O can outlive the checkout/publication evidence. Refresh it
            # before sampling Main and the exact idle pane.
            fresh = _unpublished_checkout(c, lane, slot)
            if fresh['head'] != abandon_proof['head']:
                raise ValueError('abandon HEAD changed during Pad recording')
            abandon_proof.update(fresh)
        inventory = health.collect(c)
        tree = _exact_tree(inventory, slot)
        expected = {'path': slot, 'terminal': lane.terminal, 'incarnation_id': lane.incarnation}
        if (tree['id'] != lane.request.get('worktree') or
                [pane for pane in inventory['panes'] if pane['path'] == slot] != [expected]):
            raise ValueError('retire requires exactly the journaled pane in the recorded worktree')
        if error_ended or abandon_unpublished:
            # Finish the Main lookup before the final target proof.
            steering._main(c, operation=operation)
        terminal = _terminal(c, lane, tree, active=True)
        if error_ended or abandon_unpublished:
            threads._require_unbound(c, lane.terminal)
        kwargs = {'error_ended': True} if error_ended else {}
        proof = _idle(c, _process_record(lane), tree, lane.terminal, **kwargs)
        process = proof['process']
        intent = {**_exact(lane), 'mode': 'exit', 'slot': lane.slot, 'process': process}
        if error_proof is not None:
            intent['error_ended'] = {**error_proof, 'session_digest': proof['digest']}
        if completion is not None:
            intent['completion'] = completion
        if abandon_proof is not None:
            intent['abandoned_unpublished'] = abandon_proof
        pending = log.append('retire_intent', {'launch_id': launch_id, 'intent': intent}, expected_seq=lane.seq)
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
        return {'launch_id': launch_id, 'terminal': lane.terminal, 'phase': released.phase, 'seq': released.seq,
                **({'outcome': released.evidence['outcome']} if 'outcome' in released.evidence else {})}
