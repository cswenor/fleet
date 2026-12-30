"""Advisory native mail for stalled or unavailable disposable lanes."""
from contextlib import nullcontext
import re
import time
from pathlib import Path

from . import health, lane_threads, lanelog, mailbox, state, watcher
from .commands import CommandError, orca


# Match renderer diagnostics, not prose mentioning a refusal or a rate limit.
# Forward only the diagnostic marker: adjacent provider payloads can contain secrets.
_ERROR = re.compile(
    r'^\s*(?:[✗✘✖×!]\s*)?(Codex error event|No API key|Retry failed after \d+ attempts|'
    r'Provider error|Rate limit (?:reached|exceeded)|(?:429 )?Too Many Requests|'
    r'You(?:\'ve| have) hit your usage limit|Usage limit (?:reached|exceeded)|Quota exceeded|'
    r'Spend a saved Claude reset|Provider refused|Request refused)\b', re.I)
_CRASH = re.compile(r'^\s*(\[(?:Uncaught Exception|Recovery)\])', re.I)
# OMP's Codex formatter appends (code=..., status=...) to the diagnostic.
# Match that metadata, not mentions of a policy code in provider prose.
_CODEX_POLICY = re.compile(
    r'^\s*(?:(?:[✗✘✖×!\uf00d]|\[-\])\s*)?Codex (?:error event|response failed)(?::.*)?'
    r'\s+\(code=(?:cyber_policy|content_policy_violation)(?:, status=[\w-]+)?\)\s*$', re.I)
_POLICY_REFUSAL = 'Provider content-policy refusal'
_BANNER_RULE = re.compile(r'(─{4,}|-{4,})')
_BANNER_DISMISSAL = 'Dismissed when you send your next message.'


def _policy_banner(lines, end):
    # OMP pins its error immediately above the idle composer, between matching
    # rules, with up to four message rows followed by the dismissal note.
    closing = lines[end - 1].rstrip()
    if not _BANNER_RULE.fullmatch(closing):
        return False
    dismissal = ''
    footer = end - 1
    while footer > 0 and len(dismissal) < len(_BANNER_DISMISSAL):
        footer -= 1
        dismissal = (lines[footer].strip() + ' ' + dismissal).rstrip()
        if dismissal == _BANNER_DISMISSAL:
            break
        if not _BANNER_DISMISSAL.endswith(' ' + dismissal):
            return False
    if dismissal != _BANNER_DISMISSAL:
        return False
    for opening in range(footer - 2, max(-1, footer - 6), -1):
        if lines[opening].rstrip() == closing:
            return bool(_CODEX_POLICY.fullmatch(' '.join(row.strip() for row in lines[opening + 1:footer])))
    return False


def _error_marker(text, rows, ui):
    lines = text.splitlines()
    end = len(lines) - (2 if ui == 'idle' else 0)
    while end > 0 and not lines[end - 1].strip():
        end -= 1
    if end <= 0:
        return None
    if ui == 'idle' and _policy_banner(lines, end):
        return _POLICY_REFUSAL
    start = end - 1
    if rows is not None and len(rows) >= end:
        while start and rows[start].get('wrapped') is True:
            start -= 1
        if rows[start].get('wrapped') is True:
            return None  # The diagnostic line starts outside the captured screen.
    diagnostic = lines[start] if start == end - 1 else ''.join(
        lines[i] + (' ' if i < end - 1 and rows[i].get('trailingSpaces', 0) else '')
        for i in range(start, end))
    if _CODEX_POLICY.match(diagnostic):
        return _POLICY_REFUSAL
    if match := _CRASH.match(lines[start]) or _ERROR.match(lines[start]):
        return match[1]
    if ui == 'unknown':
        # An exited omp process can leave a bounded stack/resume tail and a
        # shell prompt after the crash. Ordinary newer output invalidates it.
        for line in reversed(lines[max(0, start - 11):end]):
            if match := _CRASH.match(line):
                return match[1]
            if not (health.shell_ready(line) or re.match(
                    r'^\s*(?:at\s+\S|Resume this session with\s*$|omp --resume\s+\S|Run omp --resume\b)', line)):
                break
    return None


def _started(c, row):
    lane = lanelog.observe_snapshot(c, row['slot'])
    if lane.phase == 'STARTED' and lane.seq == row['seq'] and lane.launch_id == row['launch_id']:
        return lane
    return None


def _stall_eligible(c, lane):
    if lane is None or lane.request.get('run') != c['coordinator']['run']:
        return False
    _, attempt = lane_threads._read_attempt(c, lane)
    return (attempt.get('recorded') and attempt.get('thread_id')
            and 'park' not in attempt and 'settled_at' not in attempt.get('result', {}))


def _screen(c, slot, lane):
    before = orca(c, 'terminal', 'show', '--terminal', lane.terminal, timeout=5)['terminal']
    screen = orca(c, 'terminal', 'read', '--terminal', lane.terminal, '--screen', timeout=5)['terminal']
    terminal = orca(c, 'terminal', 'show', '--terminal', lane.terminal, timeout=5)['terminal']
    # Orca returns screen and output timestamp separately. Don't associate the
    # earlier screen with a newer boundary if the pane advanced during capture.
    if (any(before.get(key) != terminal.get(key) for key in ('handle', 'incarnationId', 'lastOutputAt'))
            or screen.get('source') != 'screen' or screen.get('handle') != lane.terminal
            or terminal.get('handle') != lane.terminal or terminal.get('incarnationId') != lane.incarnation
            or terminal.get('worktreePath') != slot or terminal.get('worktreeId') != lane.request['worktree']
            or terminal.get('connected') is not True or terminal.get('orphaned')):
        return None
    return terminal, screen


def _observe(c, lane, covered, terminal, screen):
    text = health.ANSI.sub('', '\n'.join(screen.get('tail', []))).rstrip()
    ui = health.omp_ui(text)
    if covered or ui in ('working', 'background', 'ask', 'dialog', 'draft'):
        return False, None, None, None
    now = time.time()
    stamp = terminal.get('lastOutputAt')
    if type(stamp) not in (int, float) or not 0 < stamp <= now * 1000:
        stamp = None
    idle = max(0, now - max(stamp / 1000, lane.accepted_at)) if stamp is not None else None
    marker = _error_marker(text, screen.get('tailRows'), ui)
    if marker and (terminal.get('agentIdentity') == 'omp' or marker.startswith('[')):
        return True, idle, marker, stamp
    if ui == 'idle' and idle is not None:
        return idle >= c['builder'].get('stall_notify_seconds', 600), idle, None, stamp
    return None


def _confirm(record, receipt):
    message = receipt.get('message')
    message_id = message.get('id') if isinstance(message, dict) else None
    if not isinstance(message_id, str) or not message_id:
        raise CommandError('Orca message receipt unavailable')
    record.update(message_id=message_id, at=time.time())


def _send(c, row, episodes, episode, name, current, key, run, kind, subject, body):
    record = {}

    def save():
        state.write(c, name, episodes)

    def intent():
        # A readable fold can be checked again without holding a lease across
        # native I/O. Unreadable/locked lanes have only a snapshot observation.
        slot = row['slot']
        lease = state.read_slot_lock(c, slot) if 'seq' in row else nullcontext()
        with lease:
            if 'seq' in row and not current():
                raise ValueError('lane changed before notice')
            episode[key] = record
            episodes[slot] = episode
            save()

    try:
        receipt = mailbox.send_with_receipt(
            mailbox.request, c, record, save, '--from', c['coordinator']['terminal'],
            '--run', run, '--to', 'run:' + run, '--type', kind, '--subject', subject, '--body', body,
            before_submit=intent, timeout=15)
    except mailbox.NativeProcessNotStarted:
        # The subprocess was proven not to run; this is not an ambiguous send.
        episode.pop(key, None)
        save()
        raise
    _confirm(record, receipt)
    save()


def _deliver(c, row, episodes, episode, name, current, subject, body, escalation_text):
    coordinator = c['coordinator']
    notice = episode.get('notice')
    if notice is not None and 'at' not in notice and (request_id := notice.get('request_id')):
        if receipt := mailbox.recover_send_receipt(c, request_id, timeout=5):
            _confirm(notice, receipt)
            state.write(c, name, episodes)
    escalation = coordinator.get('escalation_run')
    if notice is None:
        _send(c, row, episodes, episode, name, current, 'notice', coordinator['run'], 'status',
              subject, body)
    elif (escalation and 'at' in notice and 'escalation' not in episode
          and time.time() - notice['at'] >= coordinator.get('escalate_after_seconds', 1800)):
        _send(c, row, episodes, episode, name, current, 'escalation', escalation, 'question',
              subject, body + '\n' + escalation_text)


_UNAVAILABLE = 'unavailable-notifications'
_MISSING_JOURNAL = 'journaled OMP session log missing'
_SHELL_PROMPT = 'journaled OMP session no longer at the pane (shell prompt)'


def _unavailable(c, row, episodes, reason):
    slot = row['slot']
    launch = row.get('launch_id')
    now = time.time()
    episode = episodes.get(slot)
    if not episode or (episode['launch_id'], episode['reason']) != (launch, reason):
        episode = episodes[slot] = {'launch_id': launch, 'reason': reason, 'since': now}
        state.write(c, _UNAVAILABLE, episodes)
    if now - episode['since'] < c['builder'].get('unavailable_notify_seconds', 900):
        return
    ref = row.get('ref') or 'unknown task'
    phase = row['phase']
    if folded := row.get('folded_phase'):
        phase += f' (journal: {folded})'
    event_at = row.get('last_event_at')
    age = f'{max(0, int(now - event_at))}s' if event_at is not None else 'unknown'
    subject = f"Unavailable: {c['repo']} {Path(slot).name} {ref}"
    body = (f"[fleet {c['repo']}] Lane: {slot}\nTask: {ref}\nPhase: {phase}\n"
            f"Reason: {reason}\nLaunch: {launch or 'unknown'}\nLast event age: {age}")

    def current():
        lane = lanelog.observe_snapshot(c, slot)
        return lane.seq == row['seq'] and lane.launch_id == launch

    _deliver(c, row, episodes, episode, _UNAVAILABLE, current, subject, body,
             'Still unavailable after the Main notice. Can you coordinate triage?')


def _clear_unavailable(c, episodes, slot):
    if slot in episodes:
        del episodes[slot]
        state.write(c, _UNAVAILABLE, episodes)


def _missing_journal(lane):
    # Only an exact filename from the STARTED proof is evidence of absence.
    journal = (lane.proof or {}).get('journal')
    if journal and Path(journal).name == journal and journal.endswith(f'_{lane.session_id}.jsonl'):
        try:
            (Path(lane.request['journal_dir']) / journal).stat()
        except FileNotFoundError:
            return True
    return False


def notify(c, snapshot):
    """One Main notice and one optional escalation per observed episode."""
    if c.get('lane_log') != 'log' or c.get('_drill_usage_file'):
        return []
    rows = snapshot['lane_log']['lanes']
    # Scratch/legacy-free cycles do not create or rewrite notification state.
    episodes = state.read(c, 'stall-notifications', {})
    unavailable = state.read(c, _UNAVAILABLE, {})
    github = snapshot.get('github') or {}
    failures = []
    for row in rows:
        slot = row['slot']
        previous = episodes.get(slot, {})
        try:
            if row['phase'] == 'UNAVAILABLE':
                _unavailable(c, row, unavailable, row['reason'])
                continue  # Unavailable evidence is not progress for stall episodes.
            if row['phase'] == 'STARTED':
                with state.read_slot_lock(c, slot):
                    started = _started(c, row)
                if started is None:
                    continue
                # STARTED clears projection failures even when the screen is unreadable.
                if (episode := unavailable.get(slot)) and (
                        episode['launch_id'] != started.launch_id
                        or episode['reason'] not in (_MISSING_JOURNAL, _SHELL_PROMPT)):
                    _clear_unavailable(c, unavailable, slot)
                if _missing_journal(started):
                    _unavailable(c, row, unavailable, _MISSING_JOURNAL)
                    continue
                screen = _screen(c, slot, started)
                if screen is None:
                    continue  # Unknown screen evidence neither confirms nor clears a session loss.
                if health.shell_ready(screen[1]):
                    _unavailable(c, row, unavailable, _SHELL_PROMPT)
                else:
                    _clear_unavailable(c, unavailable, slot)
                lane = started if _stall_eligible(c, started) else None
            else:
                _clear_unavailable(c, unavailable, slot)
                lane = None
            if lane is None or previous and previous['launch_id'] != lane.launch_id:
                if previous:
                    del episodes[slot]
                    state.write(c, 'stall-notifications', episodes)
                previous = {}
            if lane is None:
                continue
            repo_id = github.get('repo_id')
            prs = []
            if type(repo_id) is int and repo_id == lane.request.get('repo_id'):
                prs = [p['number'] for p in github.get('prs', []) if p['state'] == 'open'
                       and p.get('head_in_project') is True and p['branch'] == lane.request.get('branch')]
            covered = any(watcher.live_watch(c, repo_id, pr) for pr in prs)
            observation = _observe(c, lane, covered, *screen)
            if observation is None:
                continue
            stalled, idle, marker, stamp = observation
            if not stalled:
                if previous:
                    del episodes[slot]
                    state.write(c, 'stall-notifications', episodes)
                continue
            signature = marker.casefold() if marker else None
            if previous:
                boundary = previous.get('output_at')
                newer = stamp is not None and (boundary is None or stamp > boundary)
                if 'signature' not in previous:
                    # Upgrade an existing receipt without duplicating its notice.
                    previous.update(signature=signature, output_at=stamp)
                    state.write(c, 'stall-notifications', episodes)
                elif signature != previous['signature'] and newer and boundary is not None:
                    previous = {}
                elif newer:
                    previous['output_at'] = stamp
                    state.write(c, 'stall-notifications', episodes)
            episode = previous or {'launch_id': lane.launch_id, 'signature': signature, 'output_at': stamp}
            label = f"{c['repo']} {Path(slot).name} {lane.ref}"
            minutes = f'{idle / 60:.1f}' if idle is not None else 'unknown'
            body = (f"[fleet {c['repo']}] Builder stall (launch {lane.launch_id})\nLane: {slot}\n"
                    f'Task: {lane.ref}\nPR: {", ".join(f"#{pr}" for pr in prs) or "none observed"}\n'
                    f'Idle minutes: {minutes}\nError: {marker or "none observed"}')
            if marker == _POLICY_REFUSAL:
                body += '\nMain triage only. Do not retry or resume the refused work.'
            _deliver(c, row, episodes, episode, 'stall-notifications',
                     lambda: _stall_eligible(c, _started(c, row)), 'Stalled: ' + label, body,
                     'Still stalled after the Main notice. Can you coordinate triage?')
        except (CommandError, OSError, ValueError, KeyError, TypeError):
            failures.append(f"{row.get('ref', slot)} lane observation or notice unavailable")
    return failures
