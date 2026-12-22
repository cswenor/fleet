"""Retire one proven finished idle session, never interrupt or retry uncertain input."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sys
import time
from . import dispatcher, github, health, launcher, legacy_pad, quota, snapshot, state, steering, threads
from .commands import CommandError, _require_omp_lease, gh, json_run, orca
from .process_identity import omp_executable
from .service_env import _executable_identity, require_session_id_support

# Exact observed omp (type, customType) encodings; never allow arbitrary custom events.
POST_TURN_METADATA = frozenset({
    ('credential_pin', None), ('title_change', None), ('custom', 'todo_hud_state'),
    ('model_usage', None),
    ('custom_message', 'eval-state-context'),
})
PROC = Path('/proc')


class _StaleScreen(ValueError):
    """The pane must be refit before considering any terminal input."""


def _post_turn_metadata(events):
    """Accept only known metadata and adjacent omp 18.18.1 compaction pairs."""
    index = 0
    while index < len(events):
        event = events[index]
        encoding = (event.get('type'), event.get('customType'))
        if (encoding in POST_TURN_METADATA and
                (encoding != ('custom_message', 'eval-state-context') or
                 event.get('display') is False)):
            index += 1
        elif (event.get('type') == 'compaction' and index + 1 < len(events) and
              _compaction_summary(events[index + 1])):
            index += 2
        else:
            return False
    return True


def _compaction_summary(event):
    message = event.get('message', {})
    return (event.get('type') == 'message' and message.get('role') == 'custom' and
            message.get('customType') == 'eval-state-context')


def _final_stop(events, *, reason='stop'):
    messages = [i for i, event in enumerate(events) if event.get('type') == 'message' and
                not (i > 0 and events[i - 1].get('type') == 'compaction' and
                     _compaction_summary(event))]
    if not messages:
        raise ValueError('session has no completed assistant turn')
    last = messages[-1]
    message = events[last]['message']
    if (message.get('role') != 'assistant' or message.get('stopReason') != reason or
            any(part.get('type') == 'toolCall' for part in message.get('content', []))):
        raise ValueError(f'session has no final assistant {reason}; turn running or unfinished')
    if not _post_turn_metadata(events[last + 1:]):
        raise ValueError('session has later work or unknown events after final assistant stop')



def _recorded_executable(record):
    argv = record.get('argv')
    if argv is None:
        return 'omp'
    if (not isinstance(argv, list) or len(argv) < 2
            or not all(isinstance(arg, str) and arg for arg in argv)
            or (argv[0] != 'omp' and (not Path(argv[0]).is_absolute() or Path(argv[0]).name != 'omp'))):
        raise ValueError('old launch receipt has invalid recorded argv; retirement withheld')
    return argv[0]


def _foreground(c, record, slot, handle):
    """Bind the one private launch directory to a live foreground Linux OMP."""
    if not sys.platform.startswith('linux') or not PROC.is_dir():
        raise ValueError('automatic restart unsupported on this platform: requires local Linux /proc '
                         'exact foreground argv/cwd/terminal-routing ownership proof; retirement withheld')
    if not record.get('session_dir') or (
            'executable_identity' not in record and not (record.get('overlay') and record.get('prompt'))):
        raise ValueError('launch lacks foreground process binding')
    argv = record.get('argv')
    executable = _recorded_executable(record)
    if argv is None:
        nonce = record.get('id')
        if (not isinstance(nonce, str) or not nonce.isdecimal()
                or Path(record['session_dir']).name != 'sessions-' + nonce
                or Path(record['overlay']).name != 'omp-' + nonce + '.yml'):
            raise ValueError('old launch receipt lacks recorded argv and unique launch artifacts; '
                             'config model/thinking changes cannot be verified safely. Use positively '
                             'verified idle /exit + reconcile + launch; retirement withheld')
        expected = None
        extension = c['builder'].get('orca_status_extension')
    else:
        expected = argv[1:]
        extension = record.get('orca_status_extension')
    permitted = [expected]
    if extension and expected is not None:
        permitted.append(['--extension', extension, *expected])
    owners = []
    for proc in PROC.glob('[0-9]*'):
        try:
            argv = [part.decode() for part in (proc / 'cmdline').read_bytes().split(b'\0') if part]
            if not argv or (Path(argv[0]).name != 'omp' if executable == 'omp' else argv[0] != executable):
                continue
            if expected is None:
                args = argv[1:]
                if extension and args[:2] == ['--extension', extension]:
                    args = args[2:]
                if (len(args) != 9 or args[0] != '--model' or args[2] != '--thinking'
                        or args[4:] != ['--config', record['overlay'], '--session-dir',
                                        record['session_dir'], '@' + record['prompt']]):
                    continue
            elif argv[1:] not in permitted:
                continue
            before = (proc / 'stat').read_text().rsplit(')', 1)[1].split()
            # Only the launched process, not a stopped old process or a shell's
            # background group, can own the terminal input we are about to send.
            if before[0] not in ('R', 'S') or before[2] != before[5] or int(before[4]) == 0 or int(before[5]) <= 0:
                continue
            if record.get('pty_process') == 'exec-omp' and (before[2] != proc.name or before[3] != proc.name):
                continue  # OMP must own the PTY session, not run under a returning shell.
            if not omp_executable((proc / 'exe').readlink(), argv[0]) or str((proc / 'cwd').resolve()) != slot:
                continue
            if ('executable_identity' in record and
                    _executable_identity(proc / 'exe') != record['executable_identity']):
                continue
            # Inspect only equality of this routing key; never log environments.
            if ('ORCA_TERMINAL_HANDLE=' + handle).encode() not in (proc / 'environ').read_bytes().split(b'\0'):
                continue
            after = (proc / 'stat').read_text().rsplit(')', 1)[1].split()
            if after[0] not in ('R', 'S') or before[1:6] != after[1:6] or before[19] != after[19]:
                continue
            owners.append({'pid': int(proc.name), 'start': before[19], 'tty': before[4], 'pgrp': before[2],
                           'boot_id': (PROC / 'sys/kernel/random/boot_id').read_text().strip()})
        except (OSError, ValueError, IndexError, UnicodeError):
            continue
    if len(owners) != 1:
        raise ValueError('recorded session has no unique matching foreground OMP process; '
                         'argv must match the old launch receipt exactly, with only its recorded Orca status extension permitted; retirement withheld')
    return owners[0]


def _timestamp(value):
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.utcoffset() is not None:
            return parsed
    except (AttributeError, TypeError, ValueError):
        pass
    raise ValueError('publication/handoff timestamp is missing, malformed, or lacks timezone')


def _merged_prs(c, finished, date_filter, *, fresh_piece=False):
    """Search is only a prefilter; prove every page arrived before using it."""
    query = '''
    query($search: String!, $cursor: String) {
      search(query: $search, type: ISSUE, first: 100, after: $cursor) {
        issueCount
        pageInfo { hasNextPage endCursor }
        nodes { ... on PullRequest {
          number title body mergedAt url baseRefName mergeCommit { oid }
          repository { nameWithOwner databaseId }
        } }
      }
    }'''
    search = f'repo:{c["repo"]} is:pr is:merged in:title,body "{finished}" merged:{date_filter}'
    prs, numbers, cursors = [], set(), set()
    cursor, total = None, None
    while True:
        args = ['api', 'graphql', '-f', 'query=' + query, '-f', 'search=' + search]
        if fresh_piece:
            args += ['--hostname', 'github.com']
        if cursor is not None:
            args += ['-f', 'cursor=' + cursor]
        try:
            response = gh(c, *args)
        except CommandError as exc:
            raise ValueError('completion PR search API failed; retirement withheld') from exc
        try:
            if response.get('errors'):
                raise ValueError
            page = response['data']['search']
            count, nodes, info = page['issueCount'], page['nodes'], page['pageInfo']
            if type(count) is not int or count < 0:
                raise ValueError
            if count >= 1000:
                raise ValueError('completion PR search reaches GitHub 1000-result cap; retirement withheld')
            if total is None:
                total = count
            if count != total or not isinstance(nodes, list) or len(nodes) > 100:
                raise ValueError
            for pr in nodes:
                number = pr['number']
                if (type(number) is not int or number in numbers or not pr['mergedAt']
                        or not isinstance(pr['title'], str) or not isinstance(pr['body'], str)
                        or not isinstance(pr['url'], str) or not pr['url']):
                    raise ValueError
                _timestamp(pr['mergedAt'])
                numbers.add(number)
                prs.append(pr)
            more, end = info['hasNextPage'], info['endCursor']
            if type(more) is not bool or len(prs) > total:
                raise ValueError
            if not more:
                if len(prs) != total:
                    raise ValueError
                return prs
            if not nodes or len(prs) >= total or not isinstance(end, str) or not end or end in cursors:
                raise ValueError
            cursors.add(end)
            cursor = end
        except (KeyError, TypeError, AttributeError, ValueError) as exc:
            if '1000-result cap' in str(exc):
                raise
            raise ValueError('completion PR search incomplete or inconsistent; retirement withheld') from exc


def _launch_time(record):
    started = record.get('at')
    if isinstance(started, bool) or not isinstance(started, (int, float)):
        raise ValueError('restart requires a valid launch timestamp')
    try:
        return datetime.fromtimestamp(started, timezone.utc)
    except (ValueError, OverflowError, OSError) as exc:
        raise ValueError('restart requires a valid launch timestamp') from exc


def _finished_completion(c, ref, record):
    """Prove this launch completed, without requiring a next-task handoff."""
    if 'pad_workspace' in record:
        legacy_pad.binding(c, record)
    launched = _launch_time(record)
    from .parking import completion
    parked = completion(c, ref, record)
    if parked:
        return parked
    investigation = _investigation_completion(c, ref, record)
    if investigation:
        return investigation
    boundary = (launched - timedelta(days=1)).date().isoformat()
    pattern = re.compile(r'(?<![\w-])' + re.escape(ref) + r'(?![\w-])')
    for pr in _merged_prs(c, ref, '>=' + boundary):
        if (pattern.search(pr['title'] + '\n' + (pr['body'] or ''))
                and _timestamp(pr['mergedAt']) > launched):
            return {'finished_ref': ref, 'pr': pr['url']}
    raise ValueError('finished task requires a new merged PR after this launch, a validated park receipt, '
                     'or a settled No-PR result with Pad done')


def _investigation_completion(c, finished, record, evidence=None):
    if not record.get('id'):
        if evidence is not None:
            raise ValueError('no-PR completion requires an exact launch ID')
        return None
    task = state.read(c, threads._name(finished), {}).get(finished, {})
    attempt = task.get('attempts', {}).get(record['id'], {})
    result = attempt.get('result', '')
    explicit_main = evidence is not None
    if not explicit_main:
        marker = (re.search(r'^No-PR:[ \t]*(\S[^\r\n]*)$', result, re.M | re.I)
                  if isinstance(result, str) else None)
        receipt = state.read(c, 'retirements', {}).get(record.get('worktree', {}).get('path'), {})
        recorded = receipt.get('completion', {})
        if marker:
            evidence = marker[1]
        elif (receipt.get('launch_id') == record['id'] and recorded.get('kind') == 'investigation'
              and recorded.get('actor') == c['coordinator']['terminal']
              and recorded.get('result') == result and recorded.get('evidence')):
            evidence = recorded['evidence']
        else:
            return None
    if (not task.get('id') or attempt.get('settled') is not True
            or not result or attempt.get('terminal') != record['terminal']
            or attempt.get('slot') != record['worktree']['path']):
        raise ValueError('no-PR completion requires the exact launch settled thread result; '
                         'record fleet thread result before restarting or reporting readiness')
    if 'pad_workspace' in record:
        legacy_pad.binding(c, record)
    item = json_run(['pad', '--workspace', c['pad_workspace'], 'item', 'show',
                     finished, '--format', 'json'], c['root'])
    if 'pad_workspace' in record:
        legacy_pad.check_primary(c, record, item)
    if dispatcher.fields(item).get('status') != 'done':
        raise ValueError('no-PR completion requires Pad done; finish the investigation on Pad first')
    if not explicit_main and _launch_time({'at': attempt.get('settled_at')}) <= _launch_time(record):
        raise ValueError('no-PR completion requires settlement after this launch')
    return {'kind': 'investigation', 'finished_ref': finished, 'pad_status': 'done',
            'evidence': evidence,
            'actor': c['coordinator']['terminal'] if explicit_main else record['terminal'],
            'at': attempt.get('settled_at'), 'attempt': attempt.get('attempt_id', record['id']),
            'result': result}


def _has_handoff_action(action, *, letters_only=False):
    if not letters_only and (action.casefold() == 'tbd' or (action.startswith('<') and action.endswith('>'))):
        return False
    # Angle spans can nest. Legacy also counts alphanumerics in unmatched spans.
    open_spans = []
    for char in action:
        if char == '<':
            open_spans.append(False)
        elif char == '>' and open_spans:
            open_spans.pop()
        elif char.isascii() and (char.isalpha() if letters_only else char.isalnum()):
            if not open_spans:
                return True
            open_spans[-1] = True
    return not letters_only and any(open_spans)


def _handoff_proofs(c, ref, finished, record, boundaries, *, concrete, structured=False):
    ids = legacy_pad.binding(c, record)
    if ref != finished:
        item = json_run(['pad', '--workspace', c['pad_workspace'], 'item', 'show',
                         ref, '--format', 'json'], c['root'])
        next_ids = legacy_pad.item_ids(item)
        if not next_ids[1] or ids[0] != next_ids[0]:
            raise ValueError('next Pad item does not match the legacy launch workspace')
        ids = next_ids
    pattern = re.compile(r'(?<![\w-])' + re.escape(finished) + r'(?![\w-])')
    handoff = re.compile(r'\bhandoff\b', re.I)
    prefix = f'{finished} handoff: Next-Action:'
    # Fresh-piece plans survive exit and are replayed by launch. Keep the
    # verified item with the candidate, not just the comment ID.
    plan_identity = (dict(pad_workspace=c['pad_workspace'], pad_workspace_id=ids[0], pad_item_id=ids[1])
                     if structured else {})
    comments = json_run(['pad', '--workspace', c['pad_workspace'], 'item', 'comments',
                         ref, '--format', 'json'], c['root'])
    for comment in comments:
        if not legacy_pad.note_matches(comment, ids):
            continue
        body = comment.get('body', '')
        if structured:
            line = next(iter(body.splitlines()), '')
            if not line.startswith(prefix):
                continue
            action = line[len(prefix):].strip()
            if not _has_handoff_action(action):
                continue
        else:
            task_ref = pattern.search(body)
            if not (task_ref and handoff.search(body)):
                continue
            if concrete and not handoff.sub('', body[task_ref.end():]).strip(' \t\r\n:;,.!-'):
                continue
        created = _timestamp(comment.get('created_at'))
        remaining = []
        for boundary, proof in boundaries:
            if created > boundary:
                yield boundary, {**proof, **plan_identity, 'handoff': comment['id']}
            else:
                remaining.append((boundary, proof))
        if not remaining:
            return
        boundaries = remaining


def _completion(c, ref, finished, record, *, require_handoff=False):
    if 'pad_workspace' in record:
        legacy_pad.binding(c, record)
    launched = _launch_time(record)
    same_ref = ref == finished
    from .parking import completion
    parked = completion(c, finished, record)
    if parked:
        if require_handoff:
            raise ValueError('parked attempts cannot send FRESH-READY; Main must confirm a fresh '
                             'resume with same-ref fleet restart REF --slot SLOT --finished-ref REF')
        return parked
    investigation = _investigation_completion(c, finished, record)
    if investigation:
        if not (same_ref or require_handoff):
            return investigation
        settled = _launch_time({'at': investigation['at']})
        if settled <= launched:
            raise ValueError('no-PR readiness requires settlement after this launch')
        for _, proof in _handoff_proofs(c, ref, finished, record, [(settled, investigation)], concrete=True):
            return proof
        raise ValueError(f'no-PR readiness requires a concrete handoff on {ref} after settlement')
    item = json_run(['pad', '--workspace', c['pad_workspace'], 'item', 'show', finished, '--format', 'json'], c['root'])
    if 'pad_workspace' in record:
        legacy_pad.check_primary(c, record, item)
    boundary = (launched - timedelta(days=1)).date().isoformat()
    pattern = re.compile(r'(?<![\w-])' + re.escape(finished) + r'(?![\w-])')
    def matches(prs):
        return [p for p in prs if pattern.search(p['title'] + '\n' + (p['body'] or ''))]
    fresh_piece = same_ref and not require_handoff
    prs = matches(_merged_prs(c, finished, '>=' + boundary, fresh_piece=fresh_piece))
    if not prs and not same_ref:
        prs = matches(_merged_prs(c, finished, '<' + boundary))
    if not prs:
        moved = github.repo_move_error(c)
        if moved:
            raise ValueError(moved)
        raise ValueError('finished task has no merged PR carrying its Pad ref; for a completed '
                         'investigation use fleet restart NEXT --slot SLOT --finished-ref FINISHED '
                         '--no-pr-evidence TEXT (Pad done and settled thread result required)')
    if same_ref or require_handoff:
        prs = [p for p in prs if _timestamp(p['mergedAt']) > launched]
        if not prs:
            raise ValueError('same-ref restart or ready report requires a new PR merged after this launch')
    fields = item.get('fields', {})
    if isinstance(fields, str):
        fields = json.loads(fields)
    if not same_ref and not require_handoff and fields.get('status') == 'done':
        return {'finished_ref': finished, 'pr': prs[0]['url'], 'pad_status': 'done'}
    boundaries = []
    for pr in prs:
        proof = {'finished_ref': finished, 'pr': pr['url']}
        if fresh_piece:
            merge = pr.get('mergeCommit') or {}
            oid = merge.get('oid')
            if pr.get('baseRefName') != 'main' or not isinstance(oid, str) or not re.fullmatch(r'[0-9a-f]{40}', oid):
                continue
            repository = pr.get('repository') or {}
            name, repo_id = repository.get('nameWithOwner'), repository.get('databaseId')
            if (not isinstance(name, str) or name.casefold() != c['repo'].casefold()
                    or type(repo_id) is not int or repo_id < 1):
                raise ValueError('same-ref restart requires the GitHub repository ID of the merged PR')
            proof.update(main_merge=oid, main_repo_id=repo_id)
        boundaries.append((_timestamp(pr['mergedAt']), proof))
    if fresh_piece and not boundaries:
        raise ValueError('same-ref restart requires a new PR merged into main with a known merge commit')
    handoffs = _handoff_proofs(c, ref, finished, record, boundaries,
                               concrete=same_ref or require_handoff, structured=fresh_piece)
    if fresh_piece:
        numbers = {pr['url']: pr['number'] for pr in prs}
        ordered = sorted(handoffs, key=lambda entry: (entry[0], numbers[entry[1]['pr']]), reverse=True)
        candidates = [proof for _, proof in ordered]
        if candidates:
            return {'fresh_piece_candidates': candidates}
    else:
        for _, proof in handoffs:
            return proof
    if require_handoff:
        raise ValueError(f'ready report requires a concrete handoff on {ref} after the new merge')
    if same_ref:
        _, latest = max(boundaries, key=lambda entry: entry[0])
        pr = next(pr for pr in prs if pr['url'] == latest['pr'])
        raise ValueError(f"same-task restart needs a concrete next-piece note on {ref} posted after "
                         f"PR #{pr['number']} merged at {pr['mergedAt']} ({pr['url']}); post a Pad comment "
                         f'whose first line is "{ref} handoff: Next-Action: <action>", '
                         'then rerun the same command.')
    raise ValueError('finished task is neither Pad done nor handed off after publication on next task')


def _target(c, slot):
    inventory = health.collect(c)
    if inventory['errors']:
        raise ValueError('terminal health incomplete; retirement withheld')
    trees = [w for w in inventory['worktrees'] if w['path'] == slot]
    candidates = [b for b in inventory['builders'] if b['path'] == slot and health.active(b)]
    if len(trees) != 1 or len(candidates) != 1:
        raise ValueError('slot must have exactly one non-shell session; ambiguous or absent target; '
                         'if already retired, inspect retirement/launch receipts and, after fixing admission '
                         'and confirming no replacement started, use fleet launch NEXT --slot PATH, not restart')
    target = candidates[0]
    if not target['connected']:
        raise ValueError('target disconnected or orphaned; retirement withheld')
    if target.get('ui_state') == 'draft':
        raise ValueError('OMP composer contains a draft or is ambiguous; leave input untouched')
    # Launcher bypasses ready Run-bound shells without touching them. They cannot
    # compete for the subsequent launch; every other extra terminal stays ambiguous.
    extras = [b for b in inventory['builders'] if b['path'] == slot and b['terminal'] != target['terminal']]
    if any(not (b['connected'] and b.get('shell_ready') and
                b.get('binding', {}).get('state') == 'bound') for b in extras):
        raise ValueError('slot has multiple terminals; retirement withheld')
    return trees[0], target


def _session_log(record, *, purpose):
    directory = record.get('session_dir')
    # A switched session can share the same argv. Never select one of several logs.
    logs = list(Path(directory).glob('*.jsonl')) if directory else []
    if len(logs) != 1:
        raise ValueError(f'{purpose} session log absent or ambiguous')
    log = logs[0]
    if 'session_id' in record and not log.name.endswith(f"_{record['session_id']}.jsonl"):
        raise ValueError(f'{purpose} session log filename does not match the recorded session ID')
    return log


def _lease_cutoff(log, session, process, events, completed_at):
    """Recognize only the offline re-enrollment failure of this live writer."""
    now = time.time()
    started = now - time.clock_gettime(time.CLOCK_BOOTTIME) + (int(process['start']) + 1) / os.sysconf('SC_CLK_TCK')
    first = None
    try:
        for path in (Path.home() / '.omp' / 'logs').glob(f"omp.*.{process['pid']}.log"):
            with path.open('rb') as lines:
                for line in lines:
                    if b'Session persistence error.' not in line:
                        continue
                    row = json.loads(line)
                    if (row.get('message'), row.get('level'), row.get('pid'),
                        row.get('sessionId'), row.get('sessionFile'), row.get('error')) != (
                            'Session persistence error.', 'error', process['pid'], session, str(log),
                            f'Another writer holds session:{session}; cannot enroll an offline session'):
                        continue
                    stamp = health._event_time(row['timestamp'])
                    if stamp > started and (first is None or stamp < first):
                        first = stamp
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    if first is None:
        return None
    try:
        last = max(health._event_time(event['timestamp']) for event in events
                   if event.get('type') != 'title' or 'timestamp' in event)
        if completed_at is not None and last <= first < completed_at <= now:
            return {'error_at': first, 'last_event_at': last}
    except (ValueError, KeyError, TypeError, AttributeError):
        pass
    return {}


def _session(record, slot, previous=None, *, stopped=None, error_ended=False, unfinished=None):
    if not record.get('session_dir'):
        raise ValueError('launch record has no session directory; manual reconciliation required')
    log = _session_log(record, purpose='launch')
    data = log.read_bytes()
    try:
        events = [json.loads(line) for line in data.splitlines()]
    except (ValueError, UnicodeError) as e:
        raise ValueError('session log incomplete or unreadable') from e
    headers = [e for e in events if e.get('type') == 'session']
    if len(headers) != 1 or headers[0].get('cwd') != slot:
        raise ValueError('session log does not belong to this slot')
    if 'session_id' in record and headers[0].get('id') != record['session_id']:
        raise ValueError('session log header does not match the recorded session ID')
    proof = {'path': str(log), 'id': headers[0]['id'],
             'digest': hashlib.sha256(data).hexdigest(), 'size': len(data)}
    if stopped is None:
        try:
            _final_stop(events, reason='error' if error_ended else 'stop')
        except ValueError as exc:
            cutoff = unfinished(log, proof['id'], events) if unfinished is not None else None
            if cutoff is None:
                raise
            if not cutoff:
                raise ValueError(f'{exc}. Persistence error found, but log cutoff or later completion is unproven.') from None
            proof['lease_cutoff'] = {**cutoff, 'digest': proof['digest']}
    elif stopped.get('session') != headers[0].get('id'):
        raise ValueError('stop journal belongs to a different session')
    for event in events:
        if event.get('type') == 'model_change':
            proof['model'] = event.get('model')
        elif event.get('type') == 'thinking_level_change':
            proof['thinking'] = event.get('thinkingLevel')
    if previous is not None:
        size = previous['size']
        if (proof['path'] != previous['path'] or proof['id'] != previous['id'] or
                len(data) < size or hashlib.sha256(data[:size]).hexdigest() != previous['digest']):
            raise ValueError('retirement evidence changed; input withheld')
        try:
            appended = [json.loads(line) for line in data[size:].splitlines()]
        except (ValueError, UnicodeError) as e:
            raise ValueError('session log incomplete or unreadable') from e
        if not _post_turn_metadata(appended):
            raise ValueError('retirement evidence changed; input withheld')
    return proof


def _terminal_predates_runtime(c, record, tree, handle):
    """Best-effort local chronology for diagnostics only, never input authority."""
    try:
        process = _foreground(c, record, tree['path'], handle)
        fields = (PROC / str(process['pid']) / 'stat').read_text().rsplit(')', 1)[1].split()
        shell = PROC / fields[3]  # The controlling terminal's session leader.
        before = (shell / 'stat').read_text()
        session = before.rsplit(')', 1)[1].split()
        if (session[0] not in ('R', 'S') or session[3] != shell.name or
                session[4] != process['tty'] or
                (shell / 'exe').resolve(strict=True).name not in ('bash', 'zsh', 'sh') or
                ('ORCA_TERMINAL_HANDLE=' + handle).encode()
                not in (shell / 'environ').read_bytes().split(b'\0')):
            return False
        status = orca(c, 'status')
        pid = status.get('app', {}).get('pid')
        if type(pid) is not int or pid <= 0 or status.get('runtime', {}).get('reachable') is not True:
            return False
        runtime = PROC / str(pid) / 'stat'
        runtime_fields = runtime.read_text().rsplit(')', 1)[1].split()
        runtime_after = runtime.read_text().rsplit(')', 1)[1].split()
        shell_after = (shell / 'stat').read_text().rsplit(')', 1)[1].split()
        return (runtime_fields[0] in ('R', 'S') and runtime_after[0] in ('R', 'S') and
                int(session[19]) < int(runtime_fields[19]) and
                shell_after[19] == session[19] and shell_after[1:6] == session[1:6] and
                runtime_after[19] == runtime_fields[19] and
                _foreground(c, record, tree['path'], handle) == process)
    except (CommandError, OSError, ValueError, IndexError, KeyError, TypeError):
        return False


def _idle_pane(c, record, tree, handle, *, error_ended):
    terminal = orca(c, 'terminal', 'show', '--terminal', handle)['terminal']
    if (not terminal.get('connected') or terminal.get('orphaned') or not terminal.get('writable') or
            terminal.get('worktreeId') != tree['id'] or terminal.get('agentIdentity') != 'omp' or
            not record.get('terminal_incarnation_id') or
            terminal.get('incarnationId') != record['terminal_incarnation_id']):
        raise ValueError('target identity disconnected, changed, or unknown')
    screen = orca(c, 'terminal', 'read', '--terminal', handle, '--screen')['terminal']
    ui = health.omp_ui('\n'.join(screen.get('tail', [])))
    if ui == 'background':
        raise ValueError('background job status visible; retirement withheld')
    if ui == 'draft':
        raise ValueError('OMP composer contains a draft or is ambiguous; leave input untouched')
    if ui != 'idle':
        refusal = 'no positive idle OMP composer; working, dialog, background job, or stale screen'
        if ui == 'unknown' and _terminal_predates_runtime(c, record, tree, handle):
            raise _StaleScreen(
                f'{refusal}; pane {handle} predates the current Orca runtime and may have a stale screen. '
                'Open this terminal in Orca and resize/refit it once (do not type), '
                'then rerun the same fleet command.')
        raise ValueError(refusal)
    ps = orca(c, 'worktree', 'ps')
    if ps.get('truncated') or ps.get('hostScope', {}).get('omittedHostIds'):
        raise ValueError('agent status inventory incomplete')
    trees = [w for w in ps['worktrees'] if w['worktreeId'] == tree['id']]
    key = terminal.get('tabId', '') + ':' + terminal.get('leafId', '')
    agents = [a for w in trees for a in w.get('agents', []) if a.get('paneKey') == key and not a.get('parentPaneKey')]
    agent = agents[0] if len(agents) == 1 else {}
    status = agent.get('programStatus')
    states = ('done', 'idle', 'error') if error_ended else ('done', 'idle')
    if agent.get('agentType') != 'omp' or agent.get('state') not in states or agent.get('interrupted'):
        raise ValueError('exact-pane agent is running, interrupted, or unknown')
    if error_ended:
        if not isinstance(status, dict) or status.get('state') != 'error':
            raise ValueError('error-ended retirement requires exact-pane programStatus error')
    elif status is not None and (not isinstance(status, dict) or status.get('state') not in states):
        raise ValueError('exact-pane agent is running, interrupted, or unknown')


def _idle(c, record, tree, handle, previous=None, *, stopped=None, error_ended=False, cutoff_boundary=None):
    cutoff_process = None

    def unfinished(log, session, events):
        nonlocal cutoff_process
        try:
            process = _foreground(c, record, tree['path'], handle)
        except ValueError:
            return None
        if cutoff_process is not None and cutoff_process != process:
            raise ValueError('retirement evidence changed; input withheld')
        cutoff_process = process
        return _lease_cutoff(log, session, process, events, cutoff_boundary)

    def session_proof(previous):
        _idle_pane(c, record, tree, handle, error_ended=error_ended)
        return _session(record, tree['path'], previous, stopped=stopped, error_ended=error_ended,
                        unfinished=unfinished if cutoff_boundary is not None else None)

    proof = session_proof(previous)
    if _require_omp_lease(c['root'], proof['id'],
                          'recorded session is no longer positively owned by a live omp process',
                          retry_safe=True):
        proof = session_proof(proof)
    proof['process'] = _foreground(c, record, tree['path'], handle)
    if cutoff_process is not None and cutoff_process != proof['process']:
        raise ValueError('retirement evidence changed; input withheld')
    if stopped is not None and stopped.get('process') != proof['process']:
        raise ValueError('stop journal belongs to a different process')
    return proof

def _process_exited(process):
    if not process.get('boot_id') or (PROC / 'sys/kernel/random/boot_id').read_text().strip() != process['boot_id']:
        raise ValueError('boot identity changed or unknown')
    try:
        fields = (PROC / str(process['pid']) / 'stat').read_text().rsplit(')', 1)[1].split()
    except FileNotFoundError:
        return True
    return fields[19] != process['start']


def _exited_shell(process, handle):
    """Positive same-boot exit and sole foreground shell on the recorded pts."""
    if not _process_exited(process):
        raise ValueError('bound OMP process is still present')
    occupants = []
    for proc in PROC.glob('[0-9]*'):
        try:
            fields = (proc / 'stat').read_text().rsplit(')', 1)[1].split()
        except FileNotFoundError:
            continue
        if fields[4] == process['tty']:
            occupants.append((proc, fields))
    if len(occupants) != 1:
        raise ValueError('recorded pts has no unique shell occupant')
    proc, before = occupants[0]
    if (before[0] not in ('R', 'S') or int(before[4]) == 0 or
            before[2] != before[5] or before[2] != proc.name or
            (proc / 'exe').resolve(strict=True).name not in ('bash', 'zsh', 'sh') or
            ('ORCA_TERMINAL_HANDLE=' + handle).encode() not in (proc / 'environ').read_bytes().split(b'\0')):
        raise ValueError('recorded pts is not owned by the foreground POSIX shell')
    after = (proc / 'stat').read_text().rsplit(')', 1)[1].split()
    if before[0:6] != after[0:6] or before[19] != after[19]:
        raise ValueError('foreground shell changed during verification')
    return {'pid': int(proc.name), 'start': before[19], 'tty': before[4], 'pgrp': before[2]}



def relaunch(c, ref, slot, reason, *, keep_uncommitted=False, model=None, thinking=None):
    """Main explicitly replaces an unfinished same-task session, never interrupts."""
    if (not isinstance(reason, str) or not reason.strip() or len(reason) > 2000
            or any(not char.isprintable() for char in reason)):
        raise ValueError('relaunch reason must be a non-empty printable single line (at most 2000 characters)')
    return _replace(c, ref, slot, ref, reason=reason, keep_uncommitted=keep_uncommitted,
                    model=model, thinking=thinking)


def restart(c, ref, slot, finished_ref, *, model=None, thinking=None, no_pr_evidence=None):
    if no_pr_evidence is not None:
        if (not isinstance(no_pr_evidence, str) or not no_pr_evidence.strip()
                or len(no_pr_evidence) > 2000 or any(not ch.isprintable() for ch in no_pr_evidence)):
            raise ValueError('no-PR evidence must be a non-empty printable single line (at most 2000 characters)')
    return _replace(c, ref, slot, finished_ref, model=model, thinking=thinking,
                    no_pr_evidence=no_pr_evidence)


def _replace(c, ref, slot, finished_ref, *, reason=None, keep_uncommitted=False,
             model=None, thinking=None, no_pr_evidence=None):
    operation = 'relaunch' if reason is not None else 'restart'
    if not sys.platform.startswith('linux'):
        raise ValueError('automatic restart unsupported on this platform: exact local Linux process proof required; use verified manual retirement and reconcile')
    if not all(re.fullmatch(r'[A-Z]+-\d+', x) for x in (ref, finished_ref)):
        raise ValueError('restart requires uppercase next and finished Pad refs')
    slot = str(Path(slot).expanduser().resolve())
    if slot not in c['builder']['slots']:
        raise ValueError('requested slot is not in builder.slots')
    if reason is None and no_pr_evidence is None:
        actor = steering._main_terminal(c, operation=operation)
    else:
        actor = steering._main(c, operation=operation)
    with state.lock(c, 'launcher', operation=operation), state.slot_lock(
            c, slot, wait_seconds=15, operation=operation):
        launch_config = c
        c = launcher.resolve_model(c, ref, model=model, thinking=thinking)
        tree, target = _target(c, slot)
        record = state.read(c, 'launches', {}).get(slot, {})
        if (not record.get('id') or record.get('ref') != finished_ref or
                record.get('terminal') != target['terminal'] or
                record.get('worktree', {}).get('id') != tree['id']):
            raise ValueError('no exact finished-task launch record for slot/terminal; use the primary '
                             'launch ref as --finished-ref (not its carried ref), or positively verified '
                             'manual retirement + fleet reconcile + fleet launch')
        retirements = state.read(c, 'retirements', {})
        previous = retirements.get(slot, {})
        if previous.get('launch_id') == record['id']:
            raise ValueError('retirement already attempted for this launch; inspect retirement and launch receipts, never retry blindly')
        stopped = None
        if reason is not None:
            stop = state.read(c, 'stops', {}).get(record['id'], {})
            if stop.get('ref'):
                ledger = state.read(c, threads._name(stop['ref']), {})
                attempt = ledger.get(stop['ref'], {}).get('attempts', {}).get(record['id'], {})
                row = attempt.get('steering', {}).get(stop.get('token'), {})
                steps = row.get('steps', [])
                if any(step.get('step') == 'submitted' for step in steps):
                    stopped = next((step.get('proof') for step in steps
                                    if step.get('step') == 'identity-proven'), None)
        try:
            proof = _idle(c, record, tree, target['terminal'], **(
                {'stopped': stopped} if stopped is not None else {}))
        except _StaleScreen:
            raise
        except ValueError as exc:
            if reason is not None:
                raise ValueError(f"{exc}; run `fleet thread stop {ref}` first") from exc
            raise
        completion = ({'kind': 'relaunch', 'reason': reason} if reason is not None else
                      _investigation_completion(c, finished_ref, record, no_pr_evidence)
                      if no_pr_evidence is not None else _completion(c, ref, finished_ref, record))
        if completion.get('kind') == 'investigation':
            if no_pr_evidence is None:
                # The Run binding may have changed while reading completion evidence.
                actor = steering._main(c, operation=operation)
            completion['actor'] = actor
        next_piece_candidates = completion.pop('fresh_piece_candidates', ())
        next_piece_branch = f'{ref.lower()}-piece-{record["id"]}' if next_piece_candidates else None
        try:
            s = snapshot.collect(c)
            current = s.get('inventory')
            if current is None:
                raise ValueError('terminal health unavailable')
            # Only this exact proven old launch is exempt; competing receipts still block.
            item = dispatcher.check_launch(c, ref, current, slot, retiring=record,
                                           expected_plan=c['_model_selection']['plan_ref'])
            current['builders'] = [b for b in current['builders']
                                   if (b['path'], b['terminal']) != (slot, target['terminal'])]
            admission = launcher._legacy_snapshot_admission(c, s, slot)
            if not admission['may_start']:
                raise ValueError('; '.join(admission['reasons']))
            launcher.orca(c, 'terminal', 'show', '--terminal', c['coordinator']['terminal'])
            launcher.orca(c, 'orchestration', 'run-show', '--id', c['coordinator']['run'])
            tracked_files = launcher._tracked(slot) if reason is not None else []
            if tracked_files and not keep_uncommitted:
                raise ValueError('uncommitted tracked/staged work: ' + json.dumps(tracked_files) +
                                 '; use --keep-uncommitted to preserve it')
            branch, selected, _, _ = launcher._prepare_branch(c, ref, item, slot, dry_run=True,
                                                               keep_uncommitted=keep_uncommitted,
                                                               next_piece_branch=next_piece_branch,
                                                               next_piece_candidates=next_piece_candidates)
            if next_piece_branch:
                completion = selected
        except (ValueError, CommandError) as exc:
            raise ValueError(f'{operation} preflight withheld: {exc}; old session untouched') from exc
        fresh_tree, fresh_target = _target(c, slot)
        fresh_proof = _idle(c, record, tree, target['terminal'], previous=proof, **(
            {'stopped': stopped} if stopped is not None else {}))
        if (fresh_tree != tree or fresh_target['terminal'] != target['terminal'] or
                fresh_proof['process'] != proof['process']):
            raise ValueError('retirement evidence changed; input withheld')
        proof = fresh_proof
        receipt = {'at': time.time(), 'launch_id': record['id'], 'next_ref': ref,
                   'finished_ref': finished_ref, 'terminal': target['terminal'],
                   'terminal_incarnation_id': record['terminal_incarnation_id'],
                   'session': proof, 'completion': completion, 'stage': 'exit-attempted'}
        if next_piece_branch:
            receipt['next_piece_branch'] = next_piece_branch
        if completion.get('kind') == 'investigation':
            threads.pad(c, finished_ref, 'Main authorized investigation-only restart:\n' +
                        json.dumps(completion, ensure_ascii=True, sort_keys=True))
            latest = _idle(c, record, tree, target['terminal'], previous=proof)
            latest_tree, latest_target = _target(c, slot)
            if (latest_tree != tree or latest_target['terminal'] != target['terminal']
                    or latest['process'] != proof['process']):
                raise ValueError('retirement evidence changed after Pad recording; input withheld')
            receipt['session'] = proof = latest
        if reason is not None:
            receipt['relaunch'] = {
                'reason': reason, 'at': receipt['at'], 'actor': actor,
                'old_launch_id': record['id'], 'old_session_id': proof['id'],
                'old_model': proof.get('model'), 'old_thinking': proof.get('thinking'),
                'old_model_source': 'session_events',
                'new_model': c['builder']['resolved_model'],
                'new_thinking': c['builder']['thinking'],
                'new_model_source': c['_model_selection']['model_source'],
                'plan_ref': c['_model_selection']['plan_ref'],
                'branch': branch, 'keep_uncommitted': keep_uncommitted,
                'tracked_files': tracked_files}
            # Pad failure refuses before retirement; the user keeps their live session.
            threads.pad(c, ref, 'Pad-Ref: ' + ref + '\nMain authorized same-task relaunch:\n' +
                        json.dumps(receipt['relaunch'], ensure_ascii=True, sort_keys=True))
            latest = _idle(c, record, tree, target['terminal'], previous=proof, **(
                {'stopped': stopped} if stopped is not None else {}))
            latest_tree, latest_target = _target(c, slot)
            if (latest_tree != tree or latest_target['terminal'] != target['terminal'] or
                    latest['process'] != proof['process']):
                raise ValueError('retirement evidence changed after Pad recording; input withheld')
            receipt['session'] = proof = latest
        def journal_retirement():
            retirements[slot] = receipt
            state.write(c, 'retirements', retirements)

        try:
            replacement_omp = require_session_id_support(cwd=slot)
            # Check the selected pool again after the slow preview. Normal
            # launch will still recheck every gate after exit.
            usage = quota.collect(c)
            if not usage['may_start']:
                raise ValueError(usage['reason'])
        except ValueError as exc:
            raise ValueError(f'{operation} preflight withheld: {exc}; old session untouched') from exc
        latest_tree, latest_target = _target(c, slot)
        if latest_tree != tree or latest_target['terminal'] != target['terminal']:
            raise ValueError('retirement evidence changed before exit; input withheld')
        latest = _idle(c, record, tree, target['terminal'], previous=proof, **(
            {'stopped': stopped} if stopped is not None else {}))
        if latest['process'] != proof['process']:
            raise ValueError('retirement evidence changed before exit; input withheld')
        receipt['session'] = proof = latest
        with state.lock(c, 'retirements', wait_seconds=0):
            journal_retirement()
            if next_piece_branch:
                # A crash after exit must not let recovery mistake this for an ordinary same-ref launch.
                fd = os.open(state.directory(c), os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        # Journal BEFORE input: transport failure or crash can never authorize a second /exit.
        try:
            receipt['exit_receipt'] = orca(c, 'terminal', 'send', '--terminal', target['terminal'], '--text', '/exit', '--enter')
            receipt['stage'] = 'exit-sent'
            state.write(c, 'retirements', retirements)
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                terminal = orca(c, 'terminal', 'show', '--terminal', target['terminal'])['terminal']
                if (not terminal.get('connected') or terminal.get('orphaned') or not terminal.get('writable') or
                        terminal.get('incarnationId') != record['terminal_incarnation_id'] or terminal.get('worktreeId') != tree['id']):
                    raise ValueError('target identity lost after exit; inspect retirement receipt, no retry')
                screen = orca(c, 'terminal', 'read', '--terminal', target['terminal'], '--screen')['terminal']
                text = '\n'.join(screen.get('tail', []))
                if health.shell_ready(screen):
                    break
                residue = health.shell_reply_residue(text)
                if residue:
                    receipt['stage'] = 'shell-verified-with-residue'
                    state.write(c, 'retirements', retirements)
                    try:
                        shell = _exited_shell(proof['process'], target['terminal'])
                        # Re-read identity, process and exact residue immediately before input.
                        latest = orca(c, 'terminal', 'show', '--terminal', target['terminal'])['terminal']
                        latest_screen = orca(c, 'terminal', 'read', '--terminal', target['terminal'], '--screen')['terminal']
                        if (not latest.get('connected') or latest.get('orphaned') or not latest.get('writable') or
                                latest.get('incarnationId') != record['terminal_incarnation_id'] or
                                latest.get('worktreeId') != tree['id'] or
                                '\n'.join(latest_screen.get('tail', [])) != text or
                                _exited_shell(proof['process'], target['terminal']) != shell):
                            raise ValueError('residue cleanup evidence changed')
                        with state.lock(c, 'retirements', wait_seconds=0):
                            receipt['retired'] = True
                            receipt['residue_cleanup'] = {'stage': 'input-attempted', 'shell': shell, 'reply': residue}
                            journal_retirement()
                        orca(c, 'terminal', 'send', '--terminal', target['terminal'], '--text', '\x15')
                        clean = orca(c, 'terminal', 'read', '--terminal', target['terminal'], '--screen')['terminal']
                        current = orca(c, 'terminal', 'show', '--terminal', target['terminal'])['terminal']
                        clean_text = '\n'.join(clean.get('tail', []))
                        clean_lines = [line.strip() for line in clean_text.splitlines() if line.strip()]
                        expected_prompt = text.splitlines()[-1][:-len(residue)].rstrip()
                        if (not current.get('connected') or current.get('orphaned') or not current.get('writable') or
                                current.get('incarnationId') != record['terminal_incarnation_id'] or
                                current.get('worktreeId') != tree['id'] or
                                not health.shell_ready(clean) or not clean_lines or
                                clean_lines[-1] != expected_prompt or
                                _exited_shell(proof['process'], target['terminal']) != shell):
                            raise ValueError('line-kill did not produce a verified clean prompt')
                        receipt['residue_cleanup']['stage'] = 'clean-prompt-verified'
                        break
                    except (OSError, ValueError, IndexError, RuntimeError) as exc:
                        raise ValueError('residue remains unconfirmed; launch withheld; manually verify and clear '
                                         'the shell line before fleet launch; never retry cleanup or restart') from exc
                time.sleep(0.25)
            else:
                raise ValueError('exit timed out without verified shell; inspect retirement receipt, no retry')
            receipt['retired'] = True
            receipt['stage'] = 'shell-verified'
            state.write(c, 'retirements', retirements)
            if reason is not None:
                name = threads._name(ref)
                with state.lock(c, name):
                    ledger = state.read(c, name, {})
                    attempt = ledger.get(ref, {}).get('attempts', {}).get(record['id'])
                    if attempt is not None:
                        attempt.update(settled=True, settled_at=time.time(),
                                       result='Main authorized same-task relaunch: ' + reason,
                                       relaunch=receipt['relaunch'])
                        state.write(c, name, ledger)
            receipt['stage'] = 'launch-attempted'
            state.write(c, 'retirements', retirements)
            launched = launcher.launch(launch_config, ref, slot, model=model, thinking=thinking,
                                       _locked=True, _replacement_omp=replacement_omp, **(
                {'_keep_uncommitted': True} if keep_uncommitted else {}))
            receipt['next_launch_id'] = launched['id']
            receipt['stage'] = 'launched'
            state.write(c, 'retirements', retirements)
        except Exception as exc:
            receipt['failure'] = type(exc).__name__
            receipt['failure_reason'] = snapshot._collection_reason(exc)
            for key in ('command', 'stderr'):
                detail = getattr(exc, key, None)
                if detail:
                    receipt[key] = detail
            receipt['retry_guidance'] = (
                'old session retired; inspect retirement, launch-preparations and launch receipts; '
                'after confirming no replacement session started and admission recovers, retry fleet launch '
                'for next_ref and this slot, not fleet restart'
                if receipt['stage'] in ('launch-attempted', 'launched') else
                'launch withheld; manually verify and clear the shell line before fleet launch; '
                'never retry cleanup or restart'
                if receipt['stage'] == 'shell-verified-with-residue' else
                'retirement unconfirmed; inspect terminal and retirement receipt; never resend /exit or retry fleet restart')
            if (operation == 'restart' and receipt['stage'] == 'exit-attempted'
                    and isinstance(exc, CommandError) and exc.code == 'agent_prompt_blocked'):
                receipt['retry_guidance'] = (
                    'retirement unconfirmed; do not retry fleet restart; '
                    'see docs/MAIN.md: Manual recovery after agent_prompt_blocked (Main only)')
            if receipt.get('retired'):
                recovery_argv = [
                    'fleet', '--config',
                    str(c.get('_path') or Path(c['root']) / 'fleet.yml'),
                    'launch', ref, '--slot', slot]
                if model is not None:
                    recovery_argv.extend(['--model', model, '--thinking', thinking])
                recovery = shlex.join(recovery_argv)
                if keep_uncommitted:
                    receipt['retry_guidance'] += (
                        '; preserved tracked work still requires a coordinated relaunch recovery; '
                        'normal launch refuses it, never discard or stash it')
                receipt['recovery_command'] = recovery
                published = state.read(c, 'last-launch', {})
                replacement = (published.get('id') != record['id'] and published.get('ref') == ref and
                               published.get('worktree', {}).get('path') == slot)
                if receipt['stage'] == 'launched' or replacement:
                    receipt['launch_outcome'] = 'replacement-receipt-present'
                    receipt['error'] = (
                        f"restart retired {record['id']} but launch {ref} completion failed: "
                        f"{receipt['failure_reason']}; replacement may already be running; "
                        f"do not retry launch without reconciliation; recover with: {recovery}")
                else:
                    receipt['error'] = (
                        f"restart retired {record['id']} but did not launch {ref}: "
                        f"{receipt['failure_reason']}; recover with: {recovery}")
                    if receipt['stage'] == 'launch-attempted':
                        receipt['launch_outcome'] = 'unconfirmed'
                        receipt['error'] += (
                            '; replacement may already be running; do not retry launch without reconciliation')
                for key in ('command', 'stderr'):
                    if key in receipt:
                        receipt['error'] += f"; {key}: {receipt[key]}"
                state.write(c, 'retirements', retirements)
                message = f"{receipt['error']}; {receipt['retry_guidance']}"
                if isinstance(exc, CommandError):
                    raise CommandError(message, code=exc.code) from exc
                raise ValueError(message) from exc
            state.write(c, 'retirements', retirements)
            if isinstance(exc, ValueError):
                raise ValueError(f"{exc}; {receipt['retry_guidance']}") from exc
            if isinstance(exc, CommandError):
                raise CommandError(f"{exc}; {receipt['retry_guidance']}", code=exc.code) from exc
            exc.add_note(receipt['retry_guidance'])
            raise
        return {'retirement': receipt, 'launch': launched}
