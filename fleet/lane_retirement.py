"""Retire a finished or positively error-ended disposable log-mode launch."""
from hashlib import sha256
import json
from pathlib import Path
import sys
from urllib.parse import urlencode

from . import health, lane_threads, lanelog, steering, threads
from .commands import CommandError, gh, orca
from .lane_completion import _NO_PR, select_attested_merge, select_attested_no_pr, select_merge
from .launcher import _exact_tree
from .restart import PROC, _idle, _process_exited
from .service_env import _RETIRE_EXIT_ENV, _RETIRE_OMP_VERSION, _stock_exit_bindings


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


def _exit_binding(lane, process):
    refused = 'retirement withheld: launch does not prove stock Ctrl+D on the verified OMP version and overlay'
    try:
        argv = lane.request['argv']
        overlay = argv[argv.index('--config') + 1]
        entries = (PROC / str(process['pid']) / 'environ').read_bytes().split(b'\0')
        prefix = (_RETIRE_EXIT_ENV + '=').encode()
        raw, = (entry[len(prefix):] for entry in entries if entry.startswith(prefix))
        proof = json.loads(raw)
        if (proof['version'] != _RETIRE_OMP_VERSION or proof['overlay'] != overlay
                or proof['sha256'] != sha256(Path(overlay).read_bytes()).hexdigest()
                or not _stock_exit_bindings(proof['agent_dir'])):
            raise ValueError(refused)
    except (OSError, IndexError, KeyError, TypeError, ValueError) as exc:
        raise ValueError(refused) from exc
    return proof['version']


def _send_exit_key(c, handle):
    try:
        result = orca(c, 'terminal', 'send', '--terminal', handle, '--text', '\x04')
    except (CommandError, OSError) as exc:
        raise ValueError('exit delivery unknown; do not resend the exit key; reconcile required') from exc
    # Raw input acknowledgments do not carry prompt/process metadata. The
    # exact-incarnation closure and process exit proofs are separate.
    send = result.get('send') if isinstance(result, dict) else None
    if (not isinstance(send, dict) or send.get('accepted') is not True
            or send.get('handle') != handle or type(send.get('bytesWritten')) is not int
            or send['bytesWritten'] != 1):
        raise ValueError('exit reply does not match the journaled pane; do not resend the exit key; reconcile required')


def _wait_exited(c, lane, process):
    refusal = 'clean terminal exit unconfirmed; do not resend the exit key; reconcile required'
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


def _completion(c, lane, pr, *, attestation=None):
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
    if attestation is not None:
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
        proof = select_merge(c, lane, pr=pr)
    bindings = ('repo_id', 'pad_workspace', 'pad_workspace_id', 'pad_item_id')
    if not all(lane.request.get(key) for key in bindings):
        raise ValueError('retirement requires repository and Pad identities recorded at launch')
    return {**proof, 'launch_id': lane.launch_id, **{key: lane.request[key] for key in bindings}}


def _require_publication_quiescent(c, lane):
    """Verify native publication state for all open PRs from the launch branch."""
    repo, repo_id, branch = (lane.request.get(key) for key in ('repo', 'repo_id', 'branch'))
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
        query = urlencode({'state': 'open', 'head': f'{repo.split("/")[0]}:{branch}', 'per_page': 100})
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
        lane, slot, verify_backup, operation=operation,
        dirty_error=f'{operation} requires a clean tracked worktree; preserve tracked WIP locally first',
    )
    return {'launch_id': lane.launch_id, 'ref': lane.ref, 'branch': branch, 'head': head,
            'backup_ref': backup, 'resume_note': resume_note, 'outstanding_steering': outstanding,
            'attestation': attestation}


def retire(c, slot, launch_id, *, pr=None, attest_pr=None, attest_no_pr=False, error_ended=False,
           resume_note=None, evidence=None):
    if c.get('lane_log') != 'log':
        raise ValueError('retire is only available in disposable lane_log: log mode')
    if not sys.platform.startswith('linux'):
        raise ValueError('log-mode retirement requires local Linux process proof')
    attestation = None
    if error_ended and not resume_note:
        raise ValueError('retire --error-ended requires --resume-note')
    if not error_ended and resume_note is not None:
        raise ValueError('retire --resume-note requires --error-ended')
    if attest_pr is None and not attest_no_pr and not error_ended:
        if evidence is not None:
            raise ValueError('retire --evidence requires --attest-pr, --attest-no-pr or --error-ended')
        actor = steering._main_terminal(c, operation='retire')
    else:
        if sum((pr is not None, attest_pr is not None, attest_no_pr, error_ended)) != 1:
            raise ValueError('retire --pr, --attest-pr, --attest-no-pr and --error-ended are mutually exclusive')
        operation = 'retire ' + ('--error-ended' if error_ended else '--attest-no-pr' if attest_no_pr else '--attest-pr')
        if evidence is None or not evidence.strip() or len(evidence) > 2000 or not evidence.isprintable():
            raise ValueError(f'{operation} requires one non-empty printable line of evidence (at most 2000 characters)')
        actor = steering._main(c, operation=operation)
        pr = attest_pr
        attestation = {'evidence': evidence, 'terminal': actor, 'run': c['coordinator']['run']}
    if slot not in c['builder']['slots'] or str(Path(slot).resolve()) != slot:
        raise ValueError('retire requires the exact canonical configured slot path')
    with lanelog.locked(c, slot, wait_seconds=15, existing=True) as log:
        lane = log.snapshot()
        if not lane.imported or lane.launch_id != launch_id:
            raise ValueError('retire requires the exact current imported launch ID')
        if lane.phase not in ('STARTED', 'PARKED'):
            raise ValueError(f'cannot retire launch in {lane.phase}; do not repeat native actions; reconcile required')
        if lane.request.get('pty_process') != 'exec-omp':
            raise ValueError('only exec-only OMP panes support automatic retirement; manual recovery required')
        if lane.terminal == actor:
            raise ValueError('retire cannot target the coordinator terminal')
        # Finish remote reads before proving the composer is idle.
        completion = None if error_ended else _completion(c, lane, pr, attestation=attestation)
        if lane.request.get('auto_merge') or c.get('publication', {}).get('mode') == 'auto_merge':
            _require_publication_quiescent(c, lane)
        error_proof = _error_ended(c, lane, slot, resume_note, attestation) if error_ended else None
        inventory = health.collect(c)
        tree = _exact_tree(inventory, slot)
        expected = {'path': slot, 'terminal': lane.terminal, 'incarnation_id': lane.incarnation}
        if (tree['id'] != lane.request.get('worktree') or
                [pane for pane in inventory['panes'] if pane['path'] == slot] != [expected]):
            raise ValueError('retire requires exactly the journaled pane in the recorded worktree')
        if error_ended:
            # Finish the Main lookup before the final target proof.
            steering._main(c, operation=operation)
        terminal = _terminal(c, lane, tree, active=True)
        if error_ended:
            threads._require_unbound(c, lane.terminal)
        kwargs = {'error_ended': True} if error_ended else {}
        proof = _idle(c, _process_record(lane), tree, lane.terminal, **kwargs)
        process = proof['process']
        version = _exit_binding(lane, process)
        intent = {**_exact(lane), 'mode': 'exit', 'slot': lane.slot, 'process': process,
                  'input': 'ctrl+d', 'omp_version': version}
        if error_proof is not None:
            intent['error_ended'] = {**error_proof, 'session_digest': proof['digest']}
        if completion is not None:
            intent['completion'] = completion
        screen = orca(c, 'terminal', 'read', '--terminal', lane.terminal, '--screen')['terminal']
        if (screen.get('handle') != lane.terminal or screen.get('source') != 'screen'
                or health.omp_ui('\n'.join(screen.get('tail', []))) != 'idle'):
            raise ValueError('final OMP composer is not positively empty and idle; exit input withheld')
        pending = log.append('retire_intent', {'launch_id': launch_id, 'intent': intent}, expected_seq=lane.seq)
        _send_exit_key(c, lane.terminal)
        witness = _wait_exited(c, pending, process)
        settled = _settle(log, pending, {**witness, 'exit_input': 'orca_terminal_send_accepted'})
        released = _release(c, log, settled, tree, previous=(terminal['tabId'], terminal['leafId']))
        return {'launch_id': launch_id, 'terminal': lane.terminal, 'phase': released.phase, 'seq': released.seq,
                **({'outcome': 'ERROR-ENDED'} if error_ended else {})}
