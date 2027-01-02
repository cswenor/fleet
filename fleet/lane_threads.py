"""Disposable task thread receipts; only the lane fold grants ownership."""
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
import time
from uuid import uuid4

from . import github_api, lane_completion, lanelog, restart, state, steering, threads
from .commands import CommandError, _require_omp_lease, gh, json_run, orca, run
from .github import external_read_target, external_repo, require_named_repo_id
from .launcher import resolve_model
from .mailbox import NativeProcessNotStarted, request, send_with_receipt
from .parking import _has_cross_repo_marker


_COMMANDS = ('open', 'question', 'report', 'wait', 'send', 'check',
             'result', 'ready', 'needs-next', 'parked', 'reconcile-result')
_INBOX_LIMIT = 1000


class QuestionNotSent(ValueError):
    """The new question did not reach native send."""


def _io_timeout():
    return 60


def _live(c, lane, slot, *, timeout=_io_timeout):
    row = orca(c, 'terminal', 'show', '--terminal', lane.terminal, timeout=timeout())['terminal']
    launch = lane.request
    if (row.get('handle') != lane.terminal or row.get('incarnationId') != lane.incarnation
            or row.get('worktreePath') != slot or row.get('worktreeId') != launch['worktree']
            or row.get('connected') is not True or row.get('writable') is not True or row.get('orphaned')):
        raise ValueError('thread terminal ownership is unknown or changed')
    threads._require_unbound(c, lane.terminal, timeout=timeout())
    authority, argv = launch['authority'], launch['argv']
    identity = authority.get('file_identity')
    if (authority.get('executable') != argv[0] or not isinstance(identity, list)
            or len(identity) != 4 or any(type(value) is not int for value in identity)):
        raise ValueError('launch lacks the approved OMP executable identity')
    record = {'argv': argv, 'session_id': lane.session_id, 'session_dir': launch['journal_dir'],
              'executable_identity': tuple(identity), 'pty_process': 'exec-omp'}
    restart._session_log(record, purpose='thread')
    _require_omp_lease(c['root'], lane.session_id, 'recorded OMP session is not positively live',
                       timeout=timeout(), retry_safe=True)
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


def _wire_body(report):
    return report['body'] + report.get('object_note', '')


def _submit(c, receipts, save, key, report, *args, before_intent=None, recover=False):
    """One native send: absent -> SENDING -> SENT."""
    previous = receipts.get(key)
    if previous is not report:
        def intent():
            if before_intent is not None:
                before_intent()
            report['status'] = 'sending'
            receipts[key] = report
            save()

        send_args = (*args, '--body', _wire_body(report))
        try:
            if recover:
                reply = send_with_receipt(request, c, report, save, *send_args, before_submit=intent)
            else:
                reply = request(c, 'send', *send_args, before_submit=intent)
        except NativeProcessNotStarted:
            if previous is None:
                del receipts[key]
            else:
                receipts[key] = previous
            save()
            raise
        except (CommandError, OSError, UnicodeError) as exc:
            if receipts.get(key) is not report:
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


def _deliver(c, lane, slot, attempt, save, key, report, *, kind, subject, label):
    thread_id = attempt['thread_id']
    _live(c, lane, slot)
    # Refresh mutable closure and Pad evidence after capability preflight.
    def check_completion():
        proof = report.get('completion', {})
        if 'closed_pr' in proof:
            lane_completion.require_closed_pr(c, lane, pr=proof['closed_pr'])
        if proof.get('kind') == 'investigation':
            lane_completion.require_investigation_done(c, lane)

    _submit(c, attempt, save, key, report, '--from', lane.terminal,
            '--to', 'run:' + lane.request['run'], '--type', kind, '--thread-id',
            thread_id, '--subject', subject, before_intent=check_completion, recover=key in ('next_report', 'park'))
    _record_delivery(c, lane, slot, attempt, save, report, label)


def _record_delivery(c, lane, slot, attempt, save, report, label):
    if not report.get('recorded'):
        evidence = ('native message not confirmed; settled by Main from the saved text'
                    if report['status'] == 'settled_by_main' else report['message_id'])
        threads.pad(c, lane.ref, f'Pad-Ref: {lane.ref}\nFleet task thread: {attempt["thread_id"]}\n'
                    f'Attempt: {lane.launch_id}\nBranch: {lane.request["branch"]}\nSlot: {slot}\n'
                    f'{label}: {evidence}\n{report["body"]}')
        report['recorded'] = True
        save()


def _pending_decision(attempt):
    question = attempt.get('question')
    return question if question and not question.get('reply_recorded') else None


def _record_question(c, lane, attempt, save, question, *, timeout=_io_timeout):
    if not question.get('question_recorded'):
        threads._record_question(c, lane.ref, {'id': attempt['thread_id']}, lane.launch_id, question,
                                 timeout=timeout())
        save()


def _verify_external_report(c, lane, repo, pr, head):
    launch_repo = lane.request['repo']
    if repo == c['repo'] or repo.casefold() == launch_repo.casefold():
        raise ValueError('external report requires another repository; omit --repo for the task slot HEAD')
    target = external_read_target(c, repo)
    root = f'https://api.github.com/repos/{repo}'
    with github_api.Session(target) as session:
        session.require_app = bool(target.get('github', {}).get('read_auth'))
        repo_id = require_named_repo_id(gh(target, 'api', root), repo)
        if repo_id == lane.request['repo_id']:
            raise ValueError('external report requires a different repository ID than the launch')
        pull = gh(target, 'api', f'{root}/pulls/{pr}')
    try:
        number = pull['number']
        base_id = pull['base']['repo']['id']
        source = pull['head']
        source_id = source['repo']['id']
        branch, sha = source['ref'], source['sha']
    except (KeyError, TypeError) as exc:
        raise ValueError('external report PR evidence unavailable') from exc
    if type(number) is not int or number != pr:
        raise ValueError('external report requires the exact PR number')
    if any(type(value) is not int or value != repo_id for value in (base_id, source_id)):
        raise ValueError('external report requires the exact PR base and source repository IDs')
    if not isinstance(sha, str) or sha.lower() != head.lower():
        raise ValueError('external report head differs from current GitHub PR head')
    prefix = f'{lane.ref.lower()}-'
    if not isinstance(branch, str) or not branch.startswith(prefix):
        raise ValueError(f'external report source branch must start with {prefix}')


def _report_checkout_state(slot):
    _require_lane_git_context(slot, 'thread report')
    lines = _inspect_git(
        slot, ('status', '--porcelain', '--untracked-files=all', '--ignore-submodules=none')).splitlines()
    tracked = [line for line in lines if len(line) >= 3 and line[2] == ' ' and not line.startswith('?? ')]
    untracked = [line[3:] for line in lines if line.startswith('?? ')]
    if tracked:
        names = [line[3:] for line in tracked]
        shown = names[:10]
        suffix = f'; and {len(names) - len(shown)} more' if len(names) > len(shown) else ''
        raise ValueError(
            'thread report refuses uncommitted tracked files: ' + ', '.join(shown) + suffix +
            '; commit and push them, or restore them, then report again')
    if untracked:
        shown = untracked[:10]
        suffix = f'; and {len(untracked) - len(shown)} more' if len(untracked) > len(shown) else ''
        print('thread report note: untracked files: ' + ', '.join(shown) + suffix,
              file=sys.stderr)


def _question(c, lane, slot, attempt, save, args):
    if 'result' in attempt:
        raise ValueError('this attempt is completing or settled')
    if args.thread_command == 'report' and getattr(args, 'repo', None) is None and args.kind != 'ci_failed':
        _report_checkout_state(slot)
    previous_answer = None
    if question := _pending_decision(attempt):
        if question['status'] == 'sending':
            raise QuestionNotSent(f'not sent: ambiguous earlier question send on {question["thread_id"]}; '
                                  'reconcile native inbox; never resend')
        try:
            _live(c, lane, slot)
        except (CommandError, OSError, ValueError, KeyError, TypeError) as exc:
            raise QuestionNotSent(
                _pending_refusal(lane, question, 'could not verify builder liveness')) from exc
        previous_answer = _finish_pending_question(c, lane, attempt, save, question)
    _live(c, lane, slot)
    if args.thread_command == 'report':
        body, subject = args.text, f'{lane.ref}: {args.kind}'
        payload = threads._report_payload(lane.ref, args.kind, args.pr, args.head, body)
        if (repo := getattr(args, 'repo', None)) is not None:
            repo = external_repo(c, repo)
            _verify_external_report(c, lane, repo, args.pr, args.head)
            payload['fleet_report']['repo'] = repo
        elif args.head.lower() != run(['git', 'rev-parse', 'HEAD'], slot).strip().lower():
            raise ValueError('report head differs from current task slot HEAD')
    else:
        body, subject = args.body, args.subject or f'{lane.ref}: decision'
        payload = None
    if not body.strip():
        raise ValueError('question body is required')
    thread_id = f'{attempt["thread_id"]}/{lane.launch_id}/{uuid4()}'
    question = {'body': body + threads._object_note(c, slot, body), 'subject': subject, 'thread_id': thread_id}
    if payload is not None:
        question['payload'] = payload
    # Keep the last answered question if capability probing refuses before intent.
    # No new question can overwrite an unresolved intent.
    _submit(c, attempt, save, 'question', question, '--from', lane.terminal,
            '--to', 'run:' + lane.request['run'], '--type', 'question',
            '--thread-id', thread_id, '--subject', subject,
            *(['--payload', json.dumps(payload)] if payload is not None else ()), recover=True)
    _record_question(c, lane, attempt, save, question)
    result = {**question, 'sent': True, 'notice': 'Use thread wait; do not send a separate question.'}
    if previous_answer is not None:
        result['previous_answer'] = previous_answer
    return result


def _result_input(c, attempt, body, repo, pr, branch, head):
    if _pending_decision(attempt):
        raise ValueError('pending decision must be resolved and recorded before settlement')
    if not isinstance(body, str) or not body.strip():
        raise ValueError('thread result requires a nonempty outcome')
    fields = (repo, pr, branch, head)
    if any(value is not None for value in fields):
        if any(value is None for value in fields):
            raise ValueError('external merge attribution requires --repo, --pr, --branch and --head together')
        if lane_completion._NO_PR.search(body):
            raise ValueError('external merge attribution cannot include a No-PR result')
        repo = external_repo(c, repo)
    return repo, pr, branch, head


def _result_fields(proof):
    return tuple(proof.get(key) for key in ('repo', 'pr', 'source_branch', 'head_sha'))


def _prepare_result(c, lane, body, repo, pr, branch, head):
    if repo is not None:
        proof = lane_completion.select_external_merge(c, lane, repo=repo, pr=pr, branch=branch, head=head)
        return {'external_merge': proof, 'input_body': body, 'body': (
            f'{body}\nPublished: https://github.com/{repo}/pull/{pr}\n'
            f'External merge: repository ID {proof["pr_repo_id"]}, branch {branch}, head {head}')}
    if lane_completion._NO_PR.search(body):
        lane_completion._require_clock(c)
        if time.time() < lane.accepted_at + lane_completion._MARGIN:
            raise ValueError('wait at least 60 seconds after launch before settling a no-PR result')
    return {'body': body}


def _result(c, lane, slot, attempt, save, body, *, repo=None, pr=None, branch=None, head=None):
    fields = _result_input(c, attempt, body, repo, pr, branch, head)
    report = attempt.get('result')
    if report is None:
        report = _prepare_result(c, lane, body, *fields)
        if note := threads._object_note(c, slot, report['body']):
            # Freeze the advisory with the send intent, not the canonical result.
            report['object_note'] = note
    else:
        if body != report.get('input_body', report['body']):
            raise ValueError('result already journaled with a different body')
        if fields != _result_fields(report.get('external_merge', {})):
            raise ValueError('result already journaled with different external merge evidence')
        if report['status'] == 'settled_by_main':
            _live(c, lane, slot)
            if 'handoff_boundary' not in report:
                raise ValueError('Main is settling this result; rerun thread reconcile-result from Main')
            return report
    _deliver(c, lane, slot, attempt, save, 'result', report, kind='status',
             subject=f'{lane.ref}: result', label='Result report')
    return _settle_result(report, save)


def _settle_result(report, save):
    if 'settled_at' not in report:
        report['settled_at'] = time.time()
        save()
    if 'handoff_boundary' not in report:
        # Pad writers do not take the lease. Sample only after the canonical
        # settlement is durable; a retry may stamp a later boundary.
        report['handoff_boundary'] = time.time()
        save()
    return report


def _investigation_completion(c, lane, attempt, *, next_ref=None):
    result = attempt['result']
    return lane_completion.select(c, lane, next_ref=next_ref, settlement=lane_completion.Settlement(
        **attempt['scope'], result=result['body'], settled_at=result['settled_at'],
        handoff_boundary=result.get('handoff_boundary')))


def _external_completion(c, lane, result, pr):
    proof = result.get('external_merge')
    if proof is not None:
        lane_completion.require_manual_external(c, lane)
        if pr is not None and pr != proof['pr']:
            raise ValueError('PR number differs from the canonical external merge')
    return proof


def _completion(c, lane, attempt, next_ref, pr, external):
    if external is not None:
        proof = dict(external)
    elif pr is None:
        return _investigation_completion(c, lane, attempt, next_ref=next_ref)
    else:
        proof = lane_completion.select_merge(c, lane, pr=pr, allow_closed=next_ref is None)
        if proof is None:
            proof = _investigation_completion(c, lane, attempt)
            proof['closed_pr'] = pr
    if next_ref is not None:
        proof['handoff'] = lane_completion.select_handoff(c, lane, next_ref=next_ref,
                                                          boundary=proof['merged_at'])
    return proof


def _next(c, lane, slot, attempt, save, next_ref, body, pr):
    if 'settled_at' not in attempt.get('result', {}):
        raise ValueError('readiness requires the exact canonical attempt to be settled')
    external = _external_completion(c, lane, attempt['result'], pr)
    if external is not None:
        pr = external['pr']
    ref = lane.ref
    if next_ref is None:
        subject, label = f'{ref}: NEEDS-NEXT-REF', 'Needs-next report'
    else:
        subject, label = f'{ref}: FRESH-READY {next_ref}', 'Ready report'
    report = attempt.get('next_report')
    if report is not None:
        proof = report['completion']
        if report['next_ref'] != next_ref or proof.get('pr', proof.get('closed_pr')) != pr:
            raise ValueError('a different next report already exists; use its native thread')
    else:
        proof = _completion(c, lane, attempt, next_ref, pr, external)
        if proof['kind'] == 'merge':
            outcome = f'Published: https://github.com/{proof.get("repo", c["repo"])}/pull/{pr}'
        else:
            outcome = f'Investigation complete (no PR): {proof["evidence"]}'
            if 'closed_pr' in proof:
                outcome += f'\nClosed without merge: https://github.com/{c["repo"]}/pull/{pr}'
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


def _park_remote_branch(c, launch, head):
    repo, repo_id, branch = launch.get('repo'), launch.get('repo_id'), launch['branch']
    if (not isinstance(repo, str) or repo.casefold() != c['repo'].casefold()
            or type(repo_id) is not int or repo_id < 1):
        raise ValueError('park requires the GitHub repository and ID recorded at launch')
    base = launch.get('base_head')
    observed = _pushed_ref(c, repo, branch, head, repo_id=repo_id, allow_absent=head == base)
    if observed is None:
        return {'repo': repo, 'repo_id': repo_id, 'ref': f'refs/heads/{branch}', 'base_head': base}


def _pushed_ref(c, repo, branch, head, *, repo_id=None, allow_absent=False):
    owner, name = repo.split('/', 1)
    query = ('query($owner: String!, $name: String!, $ref: String!) {'
             ' repository(owner: $owner, name: $name, followRenames: false) {'
             ' databaseId nameWithOwner ref(qualifiedName: $ref) { prefix name target { oid } } } }')
    result = gh(c, 'api', 'graphql', '--hostname', 'github.com', '-f', f'query={query}',
                '-f', f'owner={owner}', '-f', f'name={name}', '-f', f'ref=refs/heads/{branch}')
    remote = (result.get('data') or {}).get('repository') if not result.get('errors') else None
    observed_id = (remote or {}).get('databaseId')
    if repo_id is not None:
        if type(observed_id) is not int or observed_id != repo_id:
            raise ValueError('park requires the GitHub repository ID recorded at launch')
    elif (type(observed_id) is not int or observed_id < 1
          or (remote.get('nameWithOwner') or '').casefold() != repo.casefold()):
        raise ValueError('park requires the exact GitHub repository named in the resume note')
    if allow_absent and 'ref' in remote and remote['ref'] is None:
        return None
    ref = remote.get('ref')
    if (not ref or ref.get('prefix') != 'refs/heads/' or ref.get('name') != branch
            or (ref.get('target') or {}).get('oid') != head):
        raise ValueError('park requires HEAD pushed to the exact GitHub task branch')
    return observed_id


def _has_action_outside_placeholders(action):
    depth = 0
    for char in action:
        if char == '<':
            depth += 1
        elif char == '>' and depth:
            depth -= 1
        elif depth == 0 and char.isalnum():
            return True
    return False


def _resume_note(c, lane, resume_note, *, operation, require_concrete_action=False):
    launch = lane.request
    workspace_id, item_id = launch.get('pad_workspace_id'), launch.get('pad_item_id')
    if not workspace_id or not item_id or launch.get('pad_workspace') != c['pad_workspace']:
        raise ValueError(f'{operation} requires the Pad workspace and item IDs recorded at launch')
    lane_completion._require_clock(c)
    comments = json_run(['pad', '--workspace', c['pad_workspace'], 'item', 'comments',
                         lane.ref, '--format', 'json'], c['root'])
    notes = [row for row in comments if row.get('id') == resume_note]
    if (len(notes) != 1 or notes[0].get('workspace_id') != workspace_id
            or notes[0].get('item_id') != item_id):
        raise ValueError(f'{operation} requires the exact resume-note comment on the recorded Pad item')
    note = notes[0]
    prefix = f'{lane.ref} resume: Next-Action:'
    if require_concrete_action:
        first = next(iter(note['body'].splitlines()), '')
    else:
        first, _, _ = note['body'].partition('\n')
    action = first[len(prefix):].strip() if first.startswith(prefix) else ''
    if (not any(ch.isalnum() for ch in action) or action.upper() == 'TBD'
            or re.fullmatch(r'<[^<>]+>', action)):
        raise ValueError(f'{operation} resume note must start with "{prefix} <next step>"')
    if require_concrete_action and not (
            _has_action_outside_placeholders(action) and lane_completion._has_concrete_action(action)):
        raise ValueError(f'{operation} resume note needs a concrete Next-Action without listed markers '
                         'and with text outside angle fields')
    if restart._timestamp(note['created_at']).timestamp() < lane.accepted_at + lane_completion._MARGIN:
        raise ValueError(f'{operation} resume note must be written at least 60 seconds after launch')
    return note['body']


_GIT = ('git', '--no-replace-objects')


def _require_lane_git_context(slot, operation):
    overrides = sorted(os.environ.keys() & set(_inspect_git(
        slot, ('rev-parse', '--local-env-vars')).splitlines()))
    if overrides:
        raise ValueError(f'{operation} requires the lane Git context; unset {", ".join(overrides)}')


def _inspect_git(slot, args, *, text=True):
    return run([*_GIT, *args], slot, text=text, require_silent_stderr=True)


def _clean_checkout(slot, branch, verify_head=None, *, operation, dirty_error):
    def git(*args):
        return _inspect_git(slot, args).strip()

    _require_lane_git_context(slot, operation)
    if git('rev-parse', '--show-toplevel') != slot:
        raise ValueError(f'{operation} requires the exact Git worktree root')
    if git('branch', '--show-current') != branch:
        raise ValueError(f'{operation} requires the expected task branch: {branch}')
    head = git('rev-parse', 'HEAD')
    if verify_head is not None:
        verify_head(head)
    if git('branch', '--show-current') != branch or git('rev-parse', 'HEAD') != head:
        raise ValueError(f'{operation} branch or HEAD changed during verification')
    if git('config', '--type=bool', '--default=false', '--get', 'core.sparseCheckout') == 'true':
        raise ValueError(f'{operation} does not support sparse checkouts')
    index = _inspect_git(slot, ('ls-files', '-v', '--stage', '-z'), text=False)
    if re.search(rb'(?:^|\x00)[A-Za-z] 160000 ', index):
        raise ValueError(f'{operation} does not support Git submodules')
    if re.search(rb'(?:^|\x00)[a-zS] ', index):
        raise ValueError(f'{operation} cannot prove tracked cleanliness with assume-unchanged or skip-worktree files')
    status = ('--no-optional-locks', '-c', 'core.fsmonitor=false', '-c', 'core.ignoreStat=false',
              '-c', 'core.fileMode=true', '-c', 'core.symlinks=true',
              'status', '--porcelain', '--untracked-files=no', '--ignore-submodules=dirty')
    if git(*status):
        raise ValueError(dirty_error)
    # A same-size edit with restored timestamps can match default Git's cached
    # stat fields. Verify against HEAD with no cached stat data.
    with TemporaryDirectory(prefix='fleet-checkout-index-') as scratch:
        fresh_git = ['env', f'GIT_INDEX_FILE={scratch}/index', *_GIT, '-c', 'core.splitIndex=false']
        run([*fresh_git, 'read-tree', '--no-sparse-checkout', head], slot, require_silent_stderr=True)
        if run([*fresh_git, *status], slot, require_silent_stderr=True).strip():
            raise ValueError(dirty_error)
    return branch, head


def _cross_repo_checkout(c, lane, checkout):
    if (lane.request.get('auto_merge')
            or c.get('publication', {}).get('mode', 'manual') != 'manual'):
        raise ValueError('park --repo-checkout requires manual publication')
    checkout = Path(checkout).resolve()
    for path in (c['root'], *c['builder']['slots']):
        root = Path(path).resolve()
        if checkout.is_relative_to(root) or root.is_relative_to(checkout):
            raise ValueError('park --repo-checkout must be outside the Fleet checkout and lanes')
    return str(checkout)


def _cross_repo_wip(c, lane, checkout, lines, dirty_error):
    match = re.fullmatch(r'GitHub WIP: ([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+) (\S+) ([0-9a-f]{40})',
                         lines[0]) if len(lines) == 1 else None
    if not match:
        raise ValueError('cross-repo park requires one "GitHub WIP: OWNER/REPO BRANCH FULL_SHA" resume-note line')
    repo, branch, expected = match.groups()
    if repo.casefold() == c['repo'].casefold():
        raise ValueError('cross-repo park requires a different GitHub repository')
    prefix = lane.ref.lower()
    if branch != prefix and not branch.startswith(prefix + '-'):
        raise ValueError(f'cross-repo park requires a {prefix} task branch')

    observed_id = None

    def verify_head(head):
        nonlocal observed_id
        if head != expected:
            raise ValueError('cross-repo park checkout HEAD does not match the resume note')
        origin = re.compile(r'(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)'
                            rf'(?i:{re.escape(repo)})(?:\.git)?')
        for flags in ((), ('--push', '--all')):
            url = _inspect_git(checkout, ('remote', 'get-url', *flags, 'origin')).removesuffix('\n')
            if not origin.fullmatch(url):
                raise ValueError('cross-repo park requires matching GitHub fetch and sole push URLs for origin')
        # The Fleet repository's App, if configured, cannot read a different
        # project. Use the same stock GitHub.com access as the bot PR workflow.
        observed_id = _pushed_ref({'root': checkout, 'repo': repo}, repo, branch, head)

    _, head = _clean_checkout(checkout, branch, verify_head, operation='cross-repo park', dirty_error=dirty_error)
    files, rendered = _untracked(checkout, label='Cross-repo')
    return {'path': checkout, 'repo': repo, 'repo_id': observed_id, 'branch': branch, 'head': head,
            **files}, rendered


def _untracked(checkout, *, label=None):
    paths = _inspect_git(checkout, ('-c', 'core.fsmonitor=false', '-c', 'core.untrackedCache=false',
                                   'ls-files', '--others', '--exclude-standard', '-z'), text=False)
    count = paths.count(b'\0')
    files, rendered = [], []
    # Bound ASCII JSON bytes after escaping filenames for native and Pad argv.
    remaining, start = 8192, 0
    for _ in range(min(count, 50)):
        end = paths.index(b'\0', start)
        file = os.fsdecode(paths[start:end])
        line = json.dumps(file)
        if len(line) + 1 > remaining:
            break
        files.append(file)
        rendered.append(line)
        remaining -= len(line) + 1
        start = end + 1
    heading = f'{label} untracked' if label else 'Untracked'
    text = (f'\n{heading} files preserved ({count} total; listing {len(files)}):'
            + ''.join('\n' + line for line in rendered)) if count else ''
    return {'untracked_files': files, 'untracked_count': count}, text


def _park_evidence(c, lane, slot, resume_note, repo_checkout=None):
    note = _resume_note(c, lane, resume_note, operation='park')
    wip_lines = [line for line in note.splitlines() if _has_cross_repo_marker(line)]
    dirty = 'park requires a clean tracked worktree; commit and push WIP first'
    proof, repo_files = None, ''
    verify_head = None
    remote_absence = None
    if repo_checkout is None:
        if wip_lines:
            raise ValueError('park with a GitHub WIP resume-note line requires --repo-checkout')
        def verify_head(head):
            nonlocal remote_absence
            remote_absence = _park_remote_branch(c, lane.request, head)
    else:
        checkout = _cross_repo_checkout(c, lane, repo_checkout)
        proof, repo_files = _cross_repo_wip(c, lane, checkout, wip_lines, f'cross-repo {dirty}')
    branch, head = _clean_checkout(slot, lane.request['branch'], verify_head, operation='park', dirty_error=dirty)
    files, fleet_files = _untracked(slot, label='Fleet' if proof else None)
    report = {'branch': branch, 'head': head, **files}
    if remote_absence is not None:
        report['remote_branch_absent'] = remote_absence
    return report, proof, fleet_files + repo_files


def _park(c, lane, slot, log, attempt, save, resume_note, repo_checkout=None):
    if _pending_decision(attempt):
        raise ValueError('pending decision must be resolved and recorded before PARK')
    if 'result' in attempt:
        if repo_checkout is None:
            raise ValueError('park requires an unsettled canonical attempt with no result in progress')
        result = attempt['result']
        if ('settled_at' not in result or not result.get('recorded') or 'external_merge' in result
                or lane_completion._NO_PR.search(result['body'])):
            raise ValueError('cross-repo park requires a recorded, settled pause without No-PR if a result exists')
    if repo_checkout is not None and 'next_report' in attempt:
        raise ValueError('cross-repo park cannot replace a next report')
    if not resume_note.strip():
        raise ValueError('park requires a resume-note comment ID')
    report = attempt.get('park')
    if report is not None:
        if report['resume_note'] != resume_note:
            raise ValueError('park already journaled with a different resume note')
        retry_path = str(Path(repo_checkout).resolve()) if repo_checkout is not None else None
        if report.get('repo_checkout', {}).get('path') != retry_path:
            raise ValueError('park already journaled with a different checkout')
    if lane.phase == 'PARKED':
        if not report or not report.get('recorded') or lane.park['resume_note'] != resume_note:
            raise ValueError('park receipt does not match the journaled completion')
        _live(c, lane, slot)
        return report
    if report is None:
        report, proof, file_listing = _park_evidence(c, lane, slot, resume_note, repo_checkout)
        report['resume_note'] = resume_note
        body = (f'Pad-Ref: {lane.ref}\nPARKED\nLaunch: {lane.launch_id}\nAttempt: {lane.launch_id}\n'
                f'Branch: {report["branch"]}\nHEAD: {report["head"]}\nResume note: {resume_note}\n')
        if proof:
            report['repo_checkout'] = proof
            body += f'GitHub WIP: {proof["repo"]} {proof["branch"]} {proof["head"]}\n'
        absent = report.get('remote_branch_absent')
        if absent:
            body += (f'No remote branch: {absent["repo"]} (ID {absent["repo_id"]}) {absent["ref"]}; '
                     f'HEAD matches launch base {absent["base_head"]}.\nFresh session required for resume.')
        else:
            body += 'Committed WIP is pushed; fresh session required for resume.'
        report['body'] = body + file_listing
    _deliver(c, lane, slot, attempt, save, 'park', report, kind='status',
             subject=f'{lane.ref}: PARKED', label='Park report')
    log.append('parked', {'launch_id': lane.launch_id, 'resume_note': resume_note,
                          'observed_seq': lane.seq, 'observed_slot': lane.slot,
                          'observed_session_id': lane.session_id}, expected_seq=lane.seq)
    return report


def _same_ref_ready_merge(attempt, ref):
    """Return the recorded merge proof from an exact attempt's same-ref readiness."""
    report = attempt.get('next_report', {})
    completion = report.get('completion', {})
    handoff = completion.get('handoff')
    if (report.get('status') == 'sent' and report.get('recorded') and report.get('message_id')
            and report.get('next_ref') == ref and handoff and report.get('handoff') == handoff
            and completion.get('kind') == 'merge'):
        return completion


def _require_same_ref_ready(c, lane):
    """Match the released merge to the exact retired primary attempt and handoff."""
    release = lane.released_completion
    launch_id, seq, session_id, terminal, incarnation = lane.released_merge_attempt
    ref = release['finished_ref']
    retired = lanelog.Snapshot(slot=lane.slot, launch_id=launch_id, seq=seq,
                               session_id=session_id, terminal=terminal, incarnation=incarnation,
                               ref=ref, request=release)
    _, attempt = _read_attempt(c, retired)
    completion = _same_ref_ready_merge(attempt, ref)
    fields = ('kind', 'finished_ref', 'pr', 'merged_at', 'head_sha', 'committed_at',
              'repo', 'pr_repo_id', 'source_branch')
    if completion is None or any(completion.get(key) != release.get(key) for key in fields):
        raise ValueError('launch withheld: continuation requires recorded same-ref FRESH-READY for the retired PR')
    lane_completion.select_handoff(c, retired, next_ref=ref, boundary=release['merged_at'],
                                   comment_id=completion['handoff'])


def _attempt_name(lane):
    return f'{lane.slot}-thread-{sha256(lane.launch_id.encode()).hexdigest()}'


def _attempt_scope(lane):
    return {field: getattr(lane, field) for field in (
        'slot', 'seq', 'launch_id', 'session_id', 'terminal', 'incarnation')}


def _read_attempt(c, lane, *, parked_replay=False):
    # The slot lease covers the read and every atomic replacement.
    name, scope = _attempt_name(lane), _attempt_scope(lane)
    if parked_replay:
        # PARK is the immediately following event; replay its original receipt.
        scope['seq'] -= 1
    attempt = state.read(c, name, {'scope': scope})
    if attempt.get('scope') != scope:
        raise ValueError('thread receipt does not match the current journal launch and sequence')
    return name, attempt


def require_no_pending_park(c, lane):
    """Refuse retirement under the slot lease until the same PARK is resolved."""
    if 'park' in _read_attempt(c, lane)[1]:
        raise ValueError('PARK in progress; resume the same receipt or reconcile before retirement')


@contextmanager
def _attempt(c, args, slot, caller=None, *, timeout=_io_timeout):
    command = args.thread_command
    with lanelog.locked(c, slot, wait_seconds=min(15, timeout()), existing=True,
                        operation='thread open' if command == 'open' else None) as log:
        if str(Path(slot).resolve()) != slot:
            raise ValueError('slot path changed before the lease; thread command withheld')
        lane = log.snapshot()
        launch = lane.request or {}
        parked_replay = command == 'parked' and lane.phase == 'PARKED' and lane.last_event == 'parked'
        if (not lane.imported or (lane.phase != 'STARTED' and not parked_replay)
                or (caller is not None and lane.terminal != caller) or lane.accepted_at is None
                or launch.get('pty_process') != 'exec-omp' or not launch.get('worktree')
                or not launch.get('branch') or (command != 'ready' and args.ref != lane.ref)):
            raise ValueError('thread requires the exact current primary journal launch')
        if launch.get('run') != c['coordinator']['run'] or launch.get('pad_workspace') != c['pad_workspace']:
            raise ValueError('thread requires the Run and Pad workspace recorded at launch')
        name, attempt = _read_attempt(c, lane, parked_replay=parked_replay)
        if command != 'open' and not attempt.get('recorded'):
            raise ValueError('thread requires the recorded primary attempt; run thread open first')

        def save():
            state.write(c, name, attempt)

        if command != 'parked' and 'park' in attempt:
            raise ValueError('PARK report in progress; finish the same park receipt or reconcile it')
        yield log, lane, attempt, save


def _sender_stopped(send_args):
    # The lease excludes other Fleet writers, not an Orca child orphaned by
    # SIGKILL. Match the fixed argv prefix through the exact native thread.
    if sys.platform != 'linux' or not Path('/proc/self/cmdline').is_file():
        raise ValueError('reconciliation requires local Linux process visibility')
    marker = b'\0' + b'\0'.join(map(os.fsencode, ('orchestration', 'send', *send_args))) + b'\0'
    for proc in Path('/proc').iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            if proc.stat().st_uid == os.getuid() and marker in (proc / 'cmdline').read_bytes():
                raise ValueError('native sender is still live; reconcile only after it exits')
        except (FileNotFoundError, ProcessLookupError):
            continue  # The process exited during the scan.


def _result_history(c, lane, thread_id, to, body):
    history = _inbox(c, to, _io_timeout)
    messages = history['messages']
    truncated = history.get('truncated', False)
    if type(truncated) is not bool or len(messages) > _INBOX_LIMIT:
        raise ValueError('native Run history has invalid completeness fields')

    ids, matches = set(), []
    for row in messages:
        message_id = row.get('id')
        if (not isinstance(message_id, str) or not re.fullmatch(r'msg_[A-Za-z0-9_-]+', message_id)
                or message_id in ids or row.get('to_handle') != to or row.get('run_id') != lane.request['run']
                or not isinstance(row.get('from_handle'), str) or not row['from_handle']
                or 'thread_id' not in row or not isinstance(row['thread_id'], (str, type(None)))):
            raise ValueError('native Run history has unreadable message identity')
        ids.add(message_id)
        if row['from_handle'] != lane.terminal or row['thread_id'] != thread_id:
            continue
        if (not isinstance(row.get('type'), str) or not isinstance(row.get('subject'), str)
                or not isinstance(row.get('body'), str) or 'payload' not in row):
            raise ValueError('native Run history has an unreadable message in the task thread')
        if row['subject'] == f'{lane.ref}: result':
            if (row['type'], row['body'], row['payload']) != ('status', body, None):
                raise ValueError('native message conflicts with the journaled result')
            matches.append(message_id)
    if len(matches) > 1:
        raise ValueError('several native messages match the journaled result')
    incomplete = truncated or len(messages) == _INBOX_LIMIT
    return {
        'count': len(messages), 'incomplete': incomplete,
        'matching_message_id': matches[0] if matches else None,
    }


def _reconcile_result(c, args):
    caller = steering._main(c, operation='result reconciliation')
    slot = str(Path(args.slot).resolve())
    if slot not in c['builder']['slots']:
        raise ValueError('result reconciliation requires the exact configured slot')
    with _attempt(c, args, slot) as (_, lane, attempt, save):
        if lane.launch_id != args.launch:
            raise ValueError('result reconciliation requires the exact current launch ID')
        report = attempt.get('result', {})
        if report.get('status') == 'sending' and 'message_id' not in report:
            body = report.get('body')
            if not isinstance(body, str) or not body.strip():
                raise ValueError('result reconciliation requires a saved nonempty result')
            proof = report.get('external_merge', {})
            if not isinstance(proof, dict):
                raise ValueError('saved external merge evidence is invalid')
            fields = _result_input(c, attempt, report.get('input_body', body), *_result_fields(proof))
            checked = _prepare_result(c, lane, report.get('input_body', body), *fields)
            if checked['body'] != body or checked.get('external_merge') != report.get('external_merge'):
                raise ValueError('saved result does not match the ordinary result evidence')
            thread_id = attempt['thread_id']
            to = 'run:' + lane.request['run']
            _sender_stopped(('--from', lane.terminal, '--to', to, '--type', 'status', '--thread-id', thread_id))
            observed = _result_history(c, lane, thread_id, to, _wire_body(report))
            report['reconciliation'] = {'main': caller, 'at': time.time(), 'history': observed}
            if observed['incomplete'] or observed['matching_message_id'] is None:
                report['status'] = 'settled_by_main'
            else:
                report.update(status='sent', message_id=observed['matching_message_id'])
            # Persist the decision before Pad. Neither branch can start a send.
            save()
        elif report.get('status') not in ('sent', 'settled_by_main') or 'reconciliation' not in report:
            raise ValueError('no unfinished result on this exact launch')
        _record_delivery(c, lane, slot, attempt, save, report, 'Result report')
        _settle_result(report, save)
        return {'ref': lane.ref, 'thread_id': attempt['thread_id'], 'attempt': lane.launch_id, 'slot': slot,
                'settled': True, **report}


def _wait(c, args, caller):
    if not 1 <= args.timeout <= 1800:
        raise ValueError('timeout must be 1 to 1800 seconds')
    deadline = time.monotonic() + args.timeout

    def timeout():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('thread wait deadline reached')
        return min(60, remaining)

    result = {'ref': args.ref, 'readOnly': True, 'requestedLimit': _INBOX_LIMIT, 'messages': []}
    try:
        reply = _wait_until(c, args, caller, timeout, result)
        reply.pop('notice', None)
        return reply
    except (CommandError, OSError, state.LauncherBusy) as exc:
        if not isinstance(exc, TimeoutError) and time.monotonic() < deadline:
            raise
        return {**result, 'event': 'timeout'}


def _decision_comment(attempt, lane, question, reply):
    return (f'Fleet task thread: {attempt["thread_id"]}\n'
            f'Attempt: {lane.launch_id}\nQuestion: {question["message_id"]}\n'
            f'Reply: {reply["id"]}\nNative subthread: {question["thread_id"]}\nDecision: {reply["body"]}')


def _recover_cached_decision(c, lane, attempt, question, cached, save, timeout):
    # A prior write may have succeeded despite a lost response.
    comments = json_run(['pad', '--workspace', c['pad_workspace'], 'item', 'comments',
                         lane.ref, '--format', 'json'], c['root'], timeout=timeout())
    body = _decision_comment(attempt, lane, question, cached)
    if any(comment['body'] == body for comment in comments):
        question['reply_recorded'] = True
        save()
        return True
    return False


def _reply_order(reply):
    # Native timestamps have second precision; sequence orders same-second replies.
    return reply.get('created_at', ''), reply.get('sequence', 0)


def _inbox(c, terminal, timeout):
    history = request(c, 'inbox', '--terminal', terminal, '--limit', str(_INBOX_LIMIT), timeout=timeout())
    messages = history.get('messages')
    count = history.get('count')
    if (not isinstance(messages, list) or type(count) is not int or count != len(messages)
            or any(not isinstance(message, dict) for message in messages)):
        raise ValueError('invalid terminal inbox')
    return history


def _latest_reply(c, terminal, question, messages, cached):
    reply = max((m for m in messages if threads._matches_native_reply(c, {'terminal': terminal}, question, m)
                 and isinstance(m.get('body'), str)), key=_reply_order, default=None)
    if cached is not None and (reply is None or _reply_order(cached) >= _reply_order(reply)):
        return cached
    return reply


def _record_decision(c, lane, attempt, question, reply, save, timeout):
    if reply != question.get('reply'):
        question['reply'] = reply
        save()
    threads.pad(c, lane.ref, _decision_comment(attempt, lane, question, reply), timeout=timeout())
    question['reply_recorded'] = True
    save()


def _question_identity(question):
    return {'question': question['message_id'], 'question_subject': question['subject']}


def _missing_reply_notice(ref, question):
    message_id = question['message_id']
    return (f'Question {message_id} ({question["subject"]!r}) on {question["thread_id"]} has no reply yet. '
            'An ordinary message from Main does not count as a reply. '
            f'Run fleet thread wait {ref} to record a reply if one is available. '
            'If Main already answered in another message, send Main an ordinary status '
            f'asking them to run orchestration reply --id {message_id}.')


def _pending_refusal(lane, question, reason=None):
    if reason is None:
        return f'not sent: {_missing_reply_notice(lane.ref, question)}'
    return (f'not sent: earlier question {question["message_id"]} ({question["subject"]!r}) '
            f'on {question["thread_id"]}: {reason}. Run fleet thread wait {lane.ref} to record its reply.')


def _finish_pending_question(c, lane, attempt, save, question):
    # The caller holds the slot lease, from this one inbox read through the
    # new send. Another wait cannot record or replace the question in between.
    try:
        history = _inbox(c, lane.terminal, _io_timeout)
        if history.get('truncated') or len(history['messages']) >= _INBOX_LIMIT:
            raise ValueError('terminal inbox is incomplete')
        cached = question.get('reply')
        reply = _latest_reply(c, lane.terminal, question, history['messages'], cached)
    except (CommandError, OSError, ValueError, TypeError) as exc:
        raise QuestionNotSent(
            _pending_refusal(lane, question, 'could not read complete terminal history')) from exc
    if reply is None:
        raise QuestionNotSent(_pending_refusal(lane, question))
    try:
        _record_question(c, lane, attempt, save, question)
        if cached is not None and _recover_cached_decision(c, lane, attempt, question, cached, save, _io_timeout):
            reply = cached
        else:
            _record_decision(c, lane, attempt, question, reply, save, _io_timeout)
    except (CommandError, OSError, ValueError) as exc:
        raise QuestionNotSent(
            _pending_refusal(lane, question, 'could not record the earlier answer')) from exc
    return {**_question_identity(question), 'reply': reply}


def _wait_until(c, args, caller, timeout, result):
    slot = _builder_slot(c, args, caller, timeout=timeout())
    scope = token = None
    while True:
        with _attempt(c, args, slot, caller, timeout=timeout) as (_, lane, attempt, save):
            question = attempt.get('question', {})
            if scope is None:
                _live(c, lane, slot, timeout=timeout)
                if not question:
                    raise ValueError('no question to wait for')
                if question['status'] == 'sending':
                    raise ValueError(f'ambiguous question send on {question["thread_id"]}; reconcile native inbox; never resend')
                scope, token = attempt['scope'], question['thread_id']
                result.update(thread_id=attempt['thread_id'], attempt=lane.launch_id,
                              reply_already_recorded=bool(question.get('reply_recorded')), **_question_identity(question))
                _record_question(c, lane, attempt, save, question, timeout=timeout)
            elif scope != attempt['scope'] or token != question.get('thread_id'):
                raise ValueError('launch or question changed; re-run thread wait')
            cached = question.get('reply')
            if cached is not None:
                result.pop('notice', None)
            if question.get('reply_recorded') or (cached is not None and
                    _recover_cached_decision(c, lane, attempt, question, cached, save, timeout)):
                return {**result, 'event': 'reply', 'reply': cached}

        messages = _inbox(c, caller, timeout)['messages']
        result['messages'] = messages
        reply = _latest_reply(c, caller, question, messages, cached)
        if reply is not None:
            result.pop('notice', None)
        elif 'notice' not in result:
            result['notice'] = _missing_reply_notice(args.ref, question)
        with _attempt(c, args, slot, caller, timeout=timeout) as (_, lane, attempt, save):
            question = attempt.get('question', {})
            if scope != attempt['scope'] or token != question.get('thread_id'):
                raise ValueError('launch or question changed; re-run thread wait')
            if question.get('reply_recorded'):
                return {**result, 'event': 'reply', 'reply': question['reply']}
            if question.get('reply') != cached:
                continue  # Another wait staged a reply; check its Pad outcome first.
            if reply is not None:
                _live(c, lane, slot, timeout=timeout)
                timeout()
                # An overlapping (possibly older) wait may have committed the
                # cached reply while the lease was released for native I/O.
                if reply is not cached and cached is not None and _recover_cached_decision(
                        c, lane, attempt, question, cached, save, timeout):
                    return {**result, 'event': 'reply', 'reply': cached}
                _record_decision(c, lane, attempt, question, reply, save, timeout)
                return {**result, 'event': 'reply', 'reply': reply}
        time.sleep(min(2, timeout()))


def _send(c, args):
    if args.priority:
        raise ValueError('priority steering is unavailable; use normal send and bounded checks')
    if not args.body.strip():
        raise ValueError('steering body must be non-empty')
    caller = steering._main(c)
    matches = []
    for slot in c['builder']['slots']:
        lane = lanelog.observe_snapshot(c, slot)
        if lane.phase == 'STARTED' and lane.ref == args.ref:
            matches.append((slot, lane.launch_id))
    if len(matches) != 1:
        raise ValueError('steering requires a unique current journal launch for this ref')
    slot, launch_id = matches[0]
    with _attempt(c, args, slot) as (_, lane, attempt, save):
        if lane.launch_id != launch_id or 'result' in attempt:
            raise ValueError('steering requires the same opened, unsettled attempt')
        _live(c, lane, slot)
        receipts = attempt.setdefault('steering', {})
        if any(r['status'] == 'sending' for r in receipts.values()):
            raise ValueError('ambiguous steering send; reconcile native inbox before sending again')
        token = str(uuid4())
        report = {'token': token, 'body': args.body, 'at': time.time(), 'order': len(receipts) + 1}
        _submit(c, receipts, save, token, report, '--from', caller, '--to', lane.terminal,
                '--type', 'status', '--thread-id', attempt['thread_id'],
                '--subject', f'{lane.ref}: steering')
        return report


def _check(attempt, save, token):
    receipts = attempt.get('steering', {})
    if token is not None:
        receipt = receipts.get(token)
        if not receipt or receipt['status'] != 'sent':
            raise ValueError('unknown or unsent steering acknowledgement token')
        if not receipt.get('acknowledged_at'):
            receipt['acknowledged_at'] = time.time()
            save()
    pending = (r for r in receipts.values() if r['status'] == 'sent' and not r.get('acknowledged_at'))
    return {'messages': sorted(pending, key=lambda r: r['order'])}


def _builder_slot(c, args, caller, *, timeout=60):
    slot = orca(c, 'terminal', 'show', '--terminal', caller, timeout=timeout)['terminal'].get('worktreePath')
    requested = getattr(args, 'slot', None)
    if slot not in c['builder']['slots'] or (requested is not None and str(Path(requested).resolve()) != slot):
        raise ValueError('thread requires the exact configured slot')
    return slot


def execute(c, args):
    command = args.thread_command
    if command not in _COMMANDS:
        raise ValueError(f'thread {command} is unavailable in disposable log mode')
    threads._name(args.ref)
    if command == 'send':
        return _send(c, args)
    if command == 'reconcile-result':
        return _reconcile_result(c, args)
    caller = os.environ.get('ORCA_TERMINAL_HANDLE')
    if not caller or caller == c['coordinator']['terminal']:
        raise ValueError('log-mode threads require the builder terminal identity')
    if command == 'wait':
        return _wait(c, args, caller)
    slot = _builder_slot(c, args, caller)
    with _attempt(c, args, slot, caller) as (log, lane, attempt, save):
        if command == 'parked':
            report = _park(c, lane, slot, log, attempt, save, args.resume_note, args.repo_checkout)
        elif command == 'open':
            _live(c, lane, slot)
            _open(c, lane, slot, attempt, save)
            report = {'recorded': True}
        elif command == 'result':
            report = _result(c, lane, slot, attempt, save, args.body, repo=getattr(args, 'repo', None),
                             pr=getattr(args, 'pr', None), branch=getattr(args, 'branch', None),
                             head=getattr(args, 'head', None))
        elif command in ('question', 'report'):
            report = _question(c, lane, slot, attempt, save, args)
        elif command == 'check':
            _live(c, lane, slot)
            report = _check(attempt, save, args.ack)
        else:
            report = _next(c, lane, slot, attempt, save, args.ref if command == 'ready' else None,
                           getattr(args, 'body', ''), args.pr)
        return {'ref': lane.ref, 'thread_id': attempt['thread_id'], 'attempt': lane.launch_id, 'slot': slot,
                'settled': command == 'parked' or 'settled_at' in attempt.get('result', {}), **report}
