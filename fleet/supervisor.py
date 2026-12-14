"""Per-project supervision with journaled, positively idle inbox/decision wakes."""
from contextlib import ExitStack, nullcontext
from datetime import datetime, timezone
import hashlib
import json
import math
import os
import re
import shlex
import signal
import time
import urllib.request
import uuid
from . import critical_path, dispatcher, github, github_idle, health, legacy_pad, local_notices, snapshot, state, governor
from .commands import orca, run, json_run, CommandError
from .config import PR_CHURN_DEFAULTS, URGENT_EVENTS
from .mailbox import send_with_receipt, terminal_send_with_receipt


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def event_signature(event):
    if 'occurrence' in event:
        return digest([event['subject'], event['occurrence'], event.get('type', 'status')])
    content = [event['subject'], event['body'], event.get('branch')]
    if event.get('type', 'status') != 'status':
        content.append(event['type'])
    return digest(content)


def _completed_idle(c, builder):
    """Suppress only positively settled current attempts; uncertainty keeps alerts."""
    try:
        slot = builder['path']
        launch = state.read(c, 'launches', {}).get(slot, {})
        ref = launch.get('ref')
        if (not launch.get('id') or not isinstance(ref, str)
                or not re.fullmatch(r'[A-Z]+-\d+', ref)
                or launch.get('terminal') != builder['terminal']
                or not builder.get('incarnation_id')
                or launch.get('terminal_incarnation_id') != builder['incarnation_id']):
            return False
        pad_ids = legacy_pad.binding(c, launch)
        task = state.read(c, 'threads-' + ref, {}).get(ref, {})
        attempt = task.get('attempts', {}).get(launch['id'], {})
        cache = c.setdefault('_completed_idle_launches', {})
        identity = (launch['id'], attempt.get('attempt_id', launch['id']), pad_ids)
        if cache.get(slot) == identity:
            return True
        cache.pop(slot, None)
        if (not task.get('id') or attempt.get('settled') is not True
                or not isinstance(attempt.get('result'), str) or not attempt['result'].strip()
                or attempt.get('terminal') != builder['terminal'] or attempt.get('slot') != slot):
            return False
        item = json_run(['pad', '--workspace', c['pad_workspace'], 'item', 'show',
                         ref, '--format', 'json'], c['root'])
        legacy_pad.check_primary(c, launch, item)
        fields = item.get('fields', {})
        if isinstance(fields, str):
            fields = json.loads(fields)
        completed = fields.get('status') == 'done'
        if not completed:
            # Match the retirement publication/handoff convention, not prose alone.
            from . import restart
            comments = json_run(['pad', '--workspace', c['pad_workspace'], 'item',
                                 'comments', ref, '--format', 'json'], c['root'])
            text = attempt['result'] + '\n' + '\n'.join(row['body'] for row in comments)
            refs = set(re.findall(r'(?<![\w-])[A-Z]+-\d+(?![\w-])', text)) - {ref}
            for next_ref in sorted(refs):
                try:
                    proof = restart._completion(c, next_ref, ref, launch)
                except ValueError:
                    continue
                if proof.get('handoff'):
                    completed = True
                    break
        if completed:
            # Process-local only. A replacement launch must earn its own proof.
            cache[slot] = identity
        return completed
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError):
        return False


def _ready_candidate(c, identity):
    """Re-read authority and ready receipts, including when completion is cached."""
    try:
        launch = state.read(c, 'launches', {}).get(identity['slot'], {})
        if any(launch.get(field) != identity[field] for field in
               ('id', 'ref', 'terminal', 'terminal_incarnation_id')):
            return False
        task = state.read(c, 'threads-' + identity['ref'], {}).get(identity['ref'], {})
        attempt = task.get('attempts', {}).get(identity['id'], {})
        if attempt.get('attempt_id', identity['id']) != identity.get('attempt_id', identity['id']):
            return False
        if attempt.get('ready', {}).get('message_id'):
            return False
        if (not task.get('id') or attempt.get('settled') is not True
                or not isinstance(attempt.get('result'), str) or not attempt['result'].strip()
                or attempt.get('slot') != identity['slot']
                or attempt.get('terminal') != identity['terminal']):
            return None
        return attempt
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError):
        return None


def _lane_free_candidate(c, builder):
    """Require positive idle, exact canonical settlement and finished-work proof."""
    try:
        flags = builder.get('flags', [])
        if (not builder.get('connected') or
                any('stalled' in flag or 'blocked' in flag for flag in flags) or
                not (builder.get('shell_ready') or builder.get('ui_state') == 'idle')):
            return None
        slot = builder['path']
        launch = state.read(c, 'launches', {}).get(slot, {})
        if (not launch.get('id') or not re.fullmatch(r'[A-Z]+-\d+', launch.get('ref', ''))
                or launch.get('terminal') != builder['terminal']
                or not builder.get('incarnation_id')
                or launch.get('terminal_incarnation_id') != builder['incarnation_id']):
            return None
        identity = {field: launch[field] for field in
                    ('id', 'ref', 'terminal', 'terminal_incarnation_id')}
        identity['slot'] = slot
        task = state.read(c, 'threads-' + launch['ref'], {}).get(launch['ref'], {})
        attempt = task.get('attempts', {}).get(launch['id'], {})
        identity['attempt_id'] = attempt.get('attempt_id', launch['id'])
        if (not task.get('id') or attempt.get('settled') is not True
                or not isinstance(attempt.get('result'), str) or not attempt['result'].strip()
                or attempt.get('terminal') != builder['terminal'] or attempt.get('slot') != slot):
            return None
        cache = c.setdefault('_lane_free_completions', {})
        proof_key = (launch['id'], identity['attempt_id'], launch['terminal_incarnation_id'])
        cached_key, requires_pad_done = cache.get(slot, (None, False))
        if cached_key != proof_key:
            cache.pop(slot, None)
            from . import restart
            proof = restart._finished_completion(c, launch['ref'], launch)
            if not proof:
                return None
            requires_pad_done = proof.get('kind') == 'investigation'
            if requires_pad_done:
                legacy_pad.binding(c, launch)
            cache[slot] = (proof_key, requires_pad_done)
        return identity, launch if requires_pad_done else None
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError):
        return None


def _lane_free_pad_skip(c, launch):
    try:
        item = json_run(['pad', '--workspace', c['pad_workspace'], 'item', 'show',
                         launch['ref'], '--format', 'json'], c['root'])
        legacy_pad.check_primary(c, launch, item)
        status = dispatcher.fields(item).get('status')
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError):
        return 'pad_status_unavailable'
    if not status:
        return 'pad_status_unavailable'
    if status != 'done':
        return 'pad_not_done'
    return None


def _lane_free_reported(c, identity):
    """Pending/ambiguous reports also own the decision and forbid a second send."""
    try:
        task = state.read(c, 'threads-' + identity['ref'], {}).get(identity['ref'], {})
        from .threads import _launch_report
        return (bool(_launch_report(task, identity['id'], 'ready'))
                or bool(_launch_report(task, identity['id'], 'needs_next'))
                or identity['id'] in state.read(c, 'needs-next', {}))
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError):
        return None


def lane_free_reports(c, candidates, ledger):
    """Persist launch-level dedupe separately from expiring transport receipts."""
    queued = ledger.setdefault('lane_free_reports', {})
    result = []
    for identity in candidates.values():
        key = digest([identity['slot'], identity['id'], identity['terminal_incarnation_id']])
        if key in queued or _lane_free_reported(c, identity) is not False:
            continue
        result.append({'key': 'lane_free:' + key, 'type': 'question',
                       'subject': f"Lane free: {identity['slot']} finished {identity['ref']}; needs next task",
                       'body': f"{identity['terminal']} finished {identity['ref']} in "
                               f"{identity['slot']}. The canonical attempt is settled and "
                               "the builder is positively idle. Decide the next task or retirement.",
                       'branch': None, 'lane_free': identity})
        queued[key] = identity
    return result


def missing_ready_reports(c, s, ledger, now, lane_free=None):
    """Persist a timer and one queue identity per verified, exact launch."""
    timers = ledger.setdefault('missing_ready_reports', {})
    result = []
    for builder in (s.get('inventory') or {}).get('builders', []):
        try:
            slot = builder['path']
            if slot in (lane_free or {}):
                continue
            launch = state.read(c, 'launches', {}).get(slot, {})
            if (not launch.get('id') or not re.fullmatch(r'[A-Z]+-\d+', launch.get('ref', ''))
                    or launch.get('terminal') != builder['terminal']
                    or not builder.get('incarnation_id')
                    or launch.get('terminal_incarnation_id') != builder['incarnation_id']):
                continue
            identity = {field: launch[field] for field in
                        ('id', 'ref', 'terminal', 'terminal_incarnation_id')}
            identity['slot'] = slot
            task = state.read(c, 'threads-' + launch['ref'], {}).get(launch['ref'], {})
            current = task.get('attempts', {}).get(launch['id'], {})
            identity['attempt_id'] = current.get('attempt_id', launch['id'])
            attempt = _ready_candidate(c, identity)
            if not attempt:
                continue
            parts = [slot, launch['id'], launch['terminal'], launch['terminal_incarnation_id']]
            if identity['attempt_id'] != launch['id']:
                parts.append(identity['attempt_id'])
            key = digest(parts)
            handoffs = c.setdefault('_verified_ready_handoffs', {})
            next_ref = handoffs.get(key)
            if not next_ref:
                from . import restart
                comments = json_run(['pad', '--workspace', c['pad_workspace'], 'item',
                                     'comments', launch['ref'], '--format', 'json'], c['root'])
                text = attempt['result'] + '\n' + '\n'.join(row['body'] for row in comments)
                refs = set(re.findall(r'(?<![\w-])[A-Z]+-\d+(?![\w-])', text))
                for ref in sorted(refs):
                    try:
                        proof = restart._completion(c, ref, launch['ref'], launch, require_handoff=True)
                    except ValueError:
                        continue
                    if proof.get('handoff'):
                        next_ref = handoffs[key] = ref
                        break
            if not next_ref:
                continue
            settled_at = attempt.get('settled_at')
            valid_time = (isinstance(settled_at, (int, float)) and not isinstance(settled_at, bool)
                          and math.isfinite(settled_at) and 0 <= settled_at <= now)
            timer = timers.setdefault(key, {'since': settled_at if valid_time else now})
            minutes = c.get('builder', {}).get('ready_report_minutes', 15)
            if timer.get('queued') or now - timer['since'] < minutes * 60:
                continue
            result.append({'key': 'missing_ready:' + key, 'type': 'status',
                           'subject': f"Builder settled, no ready report: {launch['ref']}",
                           'body': f"{launch['terminal']} {slot}; settled {launch['ref']} has a verified "
                                   f"post-publication handoff to {next_ref}, but no ready report "
                                   f"after {minutes:g} minutes.",
                           'branch': None, 'missing_ready': identity})
            # Persisted with pending before delivery, also in --no-deliver mode.
            timer['queued'] = True
            timer['queued_at'] = now
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError):
            # Unknown evidence must never change the ordinary health policy.
            continue
    return result


def _startup_grace(c, builder, observed_at):
    """Grace unknown startup evidence only for a receipt or exact preparation."""
    def recent(started_at):
        return (isinstance(started_at, (int, float)) and not isinstance(started_at, bool)
                and isinstance(observed_at, (int, float)) and not isinstance(observed_at, bool)
                and math.isfinite(started_at) and math.isfinite(observed_at)
                and started_at > 0 and 0 <= observed_at - started_at < 120)

    if recent(builder.get('launch_at')):
        return True
    try:
        slot, ref = builder['path'], builder['task']
        if not isinstance(ref, str) or not re.fullmatch(r'[A-Z]+-\d+', ref):
            return False
        preparation = state.read(c, 'launch-preparations', {}).get(slot, {})
        # A native create may not have a terminal handle yet. Match the persisted
        # slot and task, and never refresh the grace from later stage updates.
        return (preparation.get('slot') == slot and preparation.get('ref') == ref
                and preparation.get('stage') == 'launch-attempted'
                and 'failure' not in preparation
                and recent(preparation.get('started_at')))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False



def _turn_limit_reports(c, s, ledger):
    """Keep one queued notice per launch, independent of health recovery."""
    ceiling = c.get('builder', {}).get('max_turns', 300)
    if not ceiling:
        return []
    reported = ledger.setdefault('turn_limit_reports', {})
    reports = []
    for builder in s.get('inventory', {}).get('builders', []):
        progress = builder.get('progress') or {}
        launch_id, ref = progress.get('launch_id'), progress.get('task')
        turns = progress.get('assistant_turns')
        if (not builder.get('connected') or builder.get('shell_ready')
                or builder.get('ui_state') in (None, 'unknown')
                or not launch_id or not ref or turns is None or turns < ceiling):
            continue
        slot = builder['path']
        if reported.get(slot) == launch_id:
            continue
        reports.append({
            'key': f'builder_turn_limit:{launch_id}', 'branch': None,
            'slot': slot, 'launch_id': launch_id,
            'subject': f'Builder session reached its turn ceiling: {ref}',
            'body': f'{slot}; task={ref}; launch={launch_id}; assistant turns={turns}; '
                    f'ceiling={ceiling}. Coordinate a clean Pad handoff and Main-confirmed fresh '
                    'session at the next safe commit or review boundary. Use cooperative PARK '
                    'for pushed WIP, or FRESH-READY only after eligible completion. Keep open '
                    'PRs covered; defer rotation if a successor cannot take over. Do not '
                    'interrupt the builder or freeze the PR.',
        })
        reported[slot] = launch_id
    return reports


def _builder_alert(builder, flag):
    identity = digest([builder['worktree'], builder['terminal'], builder.get('incarnation_id')])
    return {'key': f'health:{identity}:{flag}',
            'legacy_key': f'health:{builder["worktree"]}:{flag}',
            'subject': f'Builder {flag}: {builder["task"] or builder["title"]}',
            'body': f'{builder["terminal"]} {builder["path"]}; '
                    f'model={builder["model"] or "unknown"}; flag={flag}',
            'branch': None}


def alerts(s, c, lane_free=None):
    result = []
    def add(key, subject, body):
        result.append({'key': key, 'subject': subject, 'body': body, 'branch': None})
    for error in s.get('errors', []) + s.get('inventory', {}).get('errors', []):
        add('error:' + error, 'Fleet collection error', error)
    for message in (s.get('github') or {}).get('unavailable', []):
        add('github-unknown:' + digest(message), 'GitHub optional data unknown', message)
    for b in s.get('inventory', {}).get('builders', []):
        observed_at = s.get('generated_at')
        starting = _startup_grace(c, b, observed_at)
        for flag in b['flags']:
            if starting and flag in ('model_unknown', 'progress_unknown'):
                continue
            if flag == 'idle' and (b['path'] in (lane_free or {}) or _completed_idle(c, b)):
                continue
            alert = _builder_alert(b, flag)
            if flag in ('model_unknown', 'progress_unknown'):
                observed = (datetime.fromtimestamp(observed_at, timezone.utc).isoformat()
                            if isinstance(observed_at, (int, float))
                            and not isinstance(observed_at, bool)
                            and math.isfinite(observed_at) else 'unknown')
                alert['body'] += f'; observed at {observed}'
            if flag in ('stalled', 'progress_unknown'):
                progress = b.get('progress') or {}
                prs = b.get('owned_prs', [])
                alert['body'] += (f'; task={progress.get("task") or b["task"]}; '
                                  f'last JSONL event age={progress.get("event_age_seconds", "unknown")}s; '
                                  f'UI={b.get("ui_state", "unknown")}; '
                                  f'PRs/failed checks={json.dumps(prs, sort_keys=True)}')
            result.append(alert)
            if flag == 'model_unknown':
                # Delivery can be delayed; observation time is not new evidence.
                result[-1]['occurrence'] = [b['terminal'], b.get('incarnation_id'),
                                           b.get('launch_id'), b.get('ui_state')]
            if flag in ('stalled', 'progress_unknown'):
                # Ages change every cycle; only evidence changes or recovery re-alert.
                result[-1]['occurrence'] = [b['terminal'], b.get('incarnation_id'),
                                           progress.get('launch_id') or b.get('launch_id'),
                                           progress.get('last_event_at'),
                                           prs]
    for path in s.get('inventory', {}).get('stray_worktrees', []):
        if path in s['inventory'].get('expected_worktrees', []):
            add('expected:' + path, 'expected scratch worktree: ' + path, path)
        else:
            add('stray:' + path, 'Stray project worktree', path)
    if not s.get('quota', {}).get('may_start', False):
        q = s.get('quota', {})
        key = 'quota:' + q.get('reason', 'unavailable') if q.get('known') else 'quota:unknown'
        add(key, 'Fleet quota reserve: new builders withheld',
            json.dumps(q, sort_keys=True) + ' ' + governor.CONSENT)
        if not q.get('known'):
            result[-1]['occurrence'] = 'unknown'
    for provider, q in s.get('quota_by_provider', {}).items():
        if q is s.get('quota') or q == s.get('quota'):
            continue
        if not q.get('may_start', False):
            add('quota-provider:' + provider, 'Fleet quota reserve: ' + provider + ' builders withheld',
                json.dumps(q, sort_keys=True) + ' ' + governor.CONSENT)
            if not q.get('known'):
                result[-1]['occurrence'] = 'unknown'
    if s.get('disk', {}).get('low'):
        add('disk', 'Fleet disk reserve reached', json.dumps(s['disk'], sort_keys=True))
    result.extend(_churn_alerts(c, (s.get('github') or {}).get('prs', [])))
    return result


def _churn_alerts(c, prs):
    settings = c.get('github', {}).get('pr_churn', {})
    if not settings.get('enabled', True):
        return
    for pr in prs:
        if pr['state'] != 'open' or _pr_paused(c, pr) or 'churn' not in pr:
            continue
        churn = pr['churn']
        signals = [f'{field}>={limit}' for field, default in PR_CHURN_DEFAULTS.items()
                   if (limit := settings.get(field, default)) and churn[field] >= limit]
        marker = churn.get('divergence')
        if marker is not None:
            signals.append('divergence marker')
        if not signals:
            continue
        number = pr['number']
        body = (f'PR #{number}: {pr["url"]}; branch={pr.get("branch") or "unknown"}; '
                f'commits={churn["commits"]}; review_rounds={churn["review_rounds"]}; '
                f'max_finding=F{churn["max_finding"]}; diff_lines={churn["diff_lines"]}; '
                f'signals={", ".join(signals)}.\n'
                'Evaluate narrowing, redesigning, or closing-and-rewriting before continuing reviews.')
        if marker is not None:
            summary = json.dumps(marker, sort_keys=True)
            if len(summary) > 1600:
                summary = summary[:1600] + '… (full marker in watch-pr)'
            body += f'\nDivergence (untrusted PR telemetry): {summary}'
        yield {'key': f'pr_churn:{number}', 'subject': f'PR #{number} churn advisory',
               'body': body, 'branch': None, 'pr': number}


def main_alerts(c, s, ledger, now):
    observation = s.get('coordinator')
    if observation is None:
        return []
    previous = ledger.get('main_liveness', {})
    identity = [observation['terminal'], observation.get('incarnation_id')]
    status = observation['state']
    if status == 'up':
        ledger.pop('main_liveness', None)
        return []
    if status == 'unknown' and identity[1] is None and previous.get('identity', [None])[0] == identity[0]:
        identity = previous['identity']
    same = previous.get('identity') == identity
    since = previous.get('since', now) if same else now
    # Unknown reads are not recovery. Before an alert, restart the threshold
    # rather than treating an observation gap as continuous shell/crash evidence.
    if status == 'unknown':
        if not previous.get('alerted'):
            since = now
        ledger['main_liveness'] = {**(previous if same else {}),
                                   'identity': identity, 'since': since,
                                   'unknown_since': previous.get('unknown_since', now) if same else now}
        unknown_cycles = previous.get('unknown_cycles', 0) + 1 if same else 1
        ledger['main_liveness']['unknown_cycles'] = unknown_cycles
        if not previous.get('alerted') or not same:
            ledger['main_liveness']['status'] = 'unknown'
        if unknown_cycles < c['coordinator'].get('unknown_alert_cycles', 3):
            return []
        kind = 'main_unknown'
    else:
        if not same or previous.get('status') not in ('suspect', 'down'):
            since = now
        ledger['main_liveness'] = {'identity': identity, 'since': since, 'status': status}
        if (status == 'suspect' and not (same and previous.get('alerted')) and
                now - since < c['coordinator'].get('liveness_minutes', 5) * 60):
            return []
        kind = 'main_down'
        ledger['main_liveness']['alerted'] = True
    minutes = max(0, now - since) / 60
    body = (f'{observation["terminal"]}; {observation["reason"]}; minutes down={minutes:.2f}; '
            f'evidence={observation.get("evidence", "")}; '
            f'recovery hint={observation.get("recovery_hint", "")}')
    recipients = ['run:' + c['coordinator']['run']]
    extra = c['coordinator'].get('escalation_run')
    if extra and 'run:' + extra not in recipients:
        recipients.append('run:' + extra)
    return [{'key': 'main:' + kind, 'subject': 'Main ' + kind, 'body': body,
             'branch': None, 'recipients': recipients,
             'occurrence': [identity, ledger['main_liveness'].get('unknown_since', since), kind]}]


def urgent_event(c, event):
    """Urgency is a wake advisory, never sender authentication or authority."""
    key = event['key']
    kind = None
    if key.startswith('health:'):
        kind = key.rsplit(':', 1)[-1]
    elif key.startswith('main:'):
        kind = key.split(':', 1)[1]
    elif key.startswith('stray:'):
        kind = 'stray_worktree'
    elif key.startswith('group:') and not event.get('superseded_cancelled'):
        kind = 'merge_group_failure'
    elif key.startswith('pr_stuck:'):
        kind = 'pr_stuck'
    elif key.startswith('builder_turn_limit:'):
        kind = 'builder_turn_limit'
    elif key.startswith('pr_churn:'):
        kind = 'pr_churn'
    if kind in c.get('urgent', {}).get('events', URGENT_EVENTS):
        # Native Orca has no urgent type; question permits ordinary terminal senders.
        return {**event, 'type': 'question', 'subject': '[urgent] ' + event['subject']}
    return event


def _pr_paused(c, p, *, include_hold=False):
    parked = c.get('github', {}).get('parked_labels', ['parked'])
    publication = c.get('publication', {})
    if include_hold and publication.get('mode') == 'auto_merge':
        parked = [*parked, publication.get('hold_label', 'hold')]
    return p.get('draft', False) or any(
        label.casefold() == configured.casefold()
        for label in p.get('labels', []) for configured in parked)


def _stuck_pr_paused(c, p):
    return _pr_paused(c, p, include_hold=True)


def _stuck_queue_entries(current, number):
    entries = current.get('merge_queue', [])
    for index, entry in enumerate(entries):
        if entry.get('pullRequest', {}).get('number') == number:
            # A waiting entry without its own group depends on the queue ahead.
            return [entry] if entry.get('runs') else entries[:index + 1]
    return []


def _stuck_progress_unknown(current, queue):
    return current.get('merge_queue_unknown', False) or any(
        entry.get('progress_unknown', False) for entry in queue)


def _notice_queue_conflicts(pr, own_entry):
    # The bulk sample covers only the default branch. Trust unknown per-PR
    # membership only when the bulk sample positively includes this PR.
    if pr.get('merge_queue_unknown'):
        return own_entry is None
    pr_entry = pr.get('merge_queue_entry')
    if own_entry is None or pr_entry is None:
        return own_entry is not None or pr_entry is not None
    # Both reads may agree the PR is queued while disagreeing on its group.
    return (own_entry.get('headCommit') or {}).get('oid') != (pr_entry.get('headCommit') or {}).get('oid')


def stuck_pr_alerts(c, ledger, current, now, *, critical_prs=(), notice_checks=None):
    """Persist observed semantic progress, ignoring comments and updated_at."""
    timers = ledger.setdefault('pr_progress', {})
    repo_id = current.get('repo_id')
    active = {}
    result = []
    urgent = c.get('urgent', {})
    for p in current['prs']:
        if p['state'] != 'open' or _stuck_pr_paused(c, p):
            continue
        key = str(p['number'])
        prior = timers.get(key)
        if prior is not None and prior.get('repo_id') != repo_id:
            prior = None
        queue = _stuck_queue_entries(current, p['number'])
        if (_stuck_progress_unknown(current, queue)
                or (notice_checks is not None and _notice_queue_conflicts(p, queue[-1] if queue else None))):
            if prior is not None:
                active[key] = prior
            continue
        progress = {field: p.get(field) for field in ('state', 'head')}
        reviews = p.get('reviews', [])
        if notice_checks is not None:
            # Derived mergeability, carrier display and App attribution are not activity.
            fields = ('id', 'state', 'submitted_at', 'commit_id')
            reviews = [{field: row.get(field) for field in fields} for row in reviews]
            progress['checks'] = notice_checks.get(p['number'])
        else:
            progress['merge_state'] = p.get('merge_state')
            progress['checks'] = sorted(p.get('checks', []), key=lambda row: json.dumps(row, sort_keys=True))
        progress['reviews'] = sorted(reviews, key=lambda row: json.dumps(row, sort_keys=True))
        progress['queue'] = [
            {field: entry.get(field) for field in ('state', 'headCommit', 'runs', 'pullRequest')}
            for entry in queue]
        signature = digest(progress)
        # Legacy considers a busy predecessor ongoing activity. Local notices
        # require a change in the observed queue evidence.
        if (prior is None or prior['signature'] != signature
                or (notice_checks is None and any(run.get('status') in ('queued', 'in_progress')
                    for entry in queue[:-1] for run in entry.get('runs', [])))):
            timer = {'repo_id': repo_id, 'signature': signature, 'since': now}
        else:
            timer = prior
        active[key] = timer
        critical = p['number'] in critical_prs
        minutes = (urgent.get('critical_path_stall_minutes', 60) if critical
                   else urgent.get('pr_stuck_minutes', 45))
        elapsed = (now - timer['since']) / 60
        if elapsed >= minutes:
            subject = (f'Critical path stalled: PR #{p["number"]}, {int(elapsed)}m since last activity'
                       if critical else f'PR #{p["number"]} stuck')
            body = p['url'] if critical else p['url'] + f'\nNo state/check/review progress for {minutes:g} minutes.'
            result.append({'key': 'pr_stuck:' + key, 'subject': subject, 'body': body,
                           'branch': p['branch'], 'pr': p['number']})
    ledger['pr_progress'] = active
    return result


def enqueue(c, event, recipient):
    # PARK is task-addressed mail: prevent retirement/reuse between proof and
    # delivery just as for builder wake, without acquiring the global launcher.
    lease = (state.slot_lock(c, event['attempt']['path'])
             if event.get('park') and recipient == event['recipients'][0]
             else nullcontext())
    with lease:
        return _enqueue(c, event, recipient)


def _enqueue(c, event, recipient):
    prefix = 'DRILL ' if c.get('_drill_usage_file') else ''
    if recipient.startswith('pad:'):
        return run(['pad', '--workspace', c['pad_workspace'], 'item', 'comment', recipient[4:],
                    prefix + event['body']], c['root'])
    builder_park = event.get('park') and recipient == event['recipients'][0]
    if builder_park:
        attempt = event['attempt']
        t = orca(c, 'terminal', 'show', '--terminal', recipient)['terminal']
        screen = orca(c, 'terminal', 'read', '--terminal', recipient, '--screen')['terminal']
        current = {'terminal': recipient, 'path': attempt['path'], 'task': attempt['ref'],
                   'incarnation_id': t.get('incarnationId')}
        if (not t.get('connected') or t.get('orphaned') or not t.get('writable')
                or t.get('worktreeId') != attempt['worktree'] or health.shell_ready(screen)):
            raise CommandError('park owner identity unavailable or changed')
    # Lane-free reservations use only file operations under launcher/needs-next.
    # PARK ownership is protected throughout by enqueue's per-slot lease.
    with (state.lock(c, 'launcher', operation='supervisor enqueue reserve') if event.get('lane_free') else nullcontext(),
          state.lock(c, 'needs-next', wait_seconds=5, operation='supervisor next reserve') if event.get('lane_free') else nullcontext()):
        if event.get('lane_free'):
            identity = event['lane_free']
            if recipient != 'run:' + c['coordinator']['run']:
                raise ValueError('lane-free notice must target the coordinator Run')
            if not _ready_candidate(c, identity):
                raise CommandError('lane-free launch or report changed')
            notices = state.read(c, 'needs-next', {})
            notice = notices.get(identity['id'])
            if notice:
                if not notice.get('message_id'):
                    raise ValueError('ambiguous lane-free send; reconcile native inbox; never resend')
                return {'deduplicated': True, 'report': notice}
            if _lane_free_reported(c, identity) is not False:
                raise CommandError('lane-free launch or report changed')
        if builder_park and not governor.same_attempt(c, attempt, [current]):
            raise CommandError('park owner identity unavailable or changed')
        if event.get('lane_free'):
            notice = {'ref': identity['ref'], 'slot': identity['slot'],
                      'channel': 'supervisor', 'status': 'sending',
                      'body': prefix + f"[fleet {c['repo']}] {event['body']}"}
            notices[identity['id']] = notice
            # Reserve before native I/O; ambiguous sends still forbid duplicates.
            state.write(c, 'needs-next', notices)
    # Explicit sender permits a systemd process. Never inject terminal input.
    target_run = (recipient[4:] if event['key'].startswith('main:') and recipient.startswith('run:')
                  else c['coordinator']['run'])
    args = ('--from', c['coordinator']['terminal'], '--to', recipient, '--run', target_run,
            '--type', event.get('type', 'status'), '--subject', prefix + event['subject'],
            '--body', prefix + f"[fleet {c['repo']}] {event['body']}")
    if not event.get('lane_free'):
        return orca(c, 'orchestration', 'send', *args)
    from .threads import _record_next_report
    def submit(config, *argv):
        return orca(config, 'orchestration', *argv)
    receipt = send_with_receipt(
        submit, c, notice, lambda: _record_next_report(c, identity['id'], notice), *args)
    message_id = receipt.get('message', {}).get('id')
    if not isinstance(message_id, str) or not message_id:
        raise ValueError('ambiguous lane-free response; reconcile native inbox; never resend')
    notice.update(message_id=message_id, status='sent', at=time.time())
    try:
        _record_next_report(c, identity['id'], notice)
    except ValueError:
        # The native ID is known: journal it now, never repeat the send.
        pending = {identity['id']: notice}
        ledger = state.read(c, 'supervisor', {'github': {}, 'pending': [], 'sent': {}, 'active_alerts': []})
        ledger.setdefault('pending_receipts', {}).update(pending)
        state.write(c, 'supervisor', ledger)
        receipt['pending_receipts'] = pending
    return receipt


def push(c, s, receipt):
    config = c['status']
    if c.get('_drill_usage_file'):
        return receipt
    url = config['url']
    token = os.environ.get(config['token_env'], '') if config['token_env'] else ''
    if not url or not token:
        return receipt
    # Only send credentials over TLS; never follow redirects carrying Authorization.
    if not url.startswith('https://'):
        raise ValueError('status.url must use https')
    github_view = s.get('github') or {}
    prs = github_view.get('prs', [])
    if any('churn' in p for p in prs):
        # Churn is local operator telemetry, not part of Central's PR projection.
        s = {**s, 'github': {**github_view,
             'prs': [{k: v for k, v in p.items() if k != 'churn'} for p in prs]}}
    comparable = {k: v for k, v in s.items() if k != 'generated_at'}
    signature = digest(comparable)
    now = time.time()
    if receipt.get('signature') == signature and now - receipt.get('at', 0) < config['push_seconds']:
        return receipt
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None
    req = urllib.request.Request(url, data=json.dumps(s).encode(), headers={
        'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token}, method='POST')
    with urllib.request.build_opener(NoRedirect).open(req, timeout=15) as response:
        if not 200 <= response.status < 300:
            raise ValueError('snapshot push rejected')
    return {'signature': signature, 'at': now}


def _group_alerts(events, current):
    """Downgrade only positively superseded cancellations, once per run."""
    if 'merge_queue' not in current or current.get('merge_queue_unknown'):
        return events
    heads = {(entry.get('headCommit') or {}).get('oid')
             for entry in current['merge_queue']}
    superseded = {
        str(run['id']): run for run in current.get('merge_group_runs', [])
        if run['conclusion'] == 'cancelled' and run.get('head_sha')
        and run['head_sha'] not in heads}
    result = []
    seen = set()
    for event in events:
        parts = event['key'].split(':')
        run = (superseded.get(parts[1])
               if parts[0] == 'group' and parts[2] == 'cancelled' else None)
        if run:
            if run['id'] in seen:
                continue
            seen.add(run['id'])
            event = {**event, 'key': f'group:{run["id"]}:cancelled:superseded',
                     'subject': f'Merge group {run["id"]} superseded, cancelled',
                     'body': run['url'] + '\nsuperseded, cancelled',
                     'branch': None, 'pr': None, 'type': 'status',
                     'superseded_cancelled': True}
        result.append(event)
    return result


def github_relays(ledger, events, current):
    """Collapse identical consecutive content per GitHub transition stream.

    Retain the last identity, not a forever-seen content set: A→B→A is new.
    Pending retries share that identity and keep per-recipient receipts.
    """
    streams = ledger.setdefault('github_relays', {})
    # Recovery emits no group relay, but ends this failure occurrence.
    failed_groups = {
        f'group:{r["id"]}:{r["conclusion"]}:{number}'
        for r in current.get('merge_group_runs', [])
        if r['conclusion'] in ('failure', 'cancelled', 'timed_out', 'action_required')
        for number in r.get('prs', []) or [None]}
    failed_groups.update(
        f'group:{r["id"]}:cancelled:superseded'
        for r in current.get('merge_group_runs', []) if r['conclusion'] == 'cancelled')
    # An absent PR has lost its transition baseline. A positively armed
    # observation also ends the last disarm episode, even without an armed relay.
    retained_auto_merge = {
        f'pr:{p["number"]}:auto_merge' for p in current['prs']
        if p.get('auto_merge') is None or p.get('auto_merge_unknown')}
    for scope in list(streams):
        if (scope.startswith('group:') and scope not in failed_groups
                or scope.startswith('pr:') and scope.endswith(':auto_merge')
                and scope not in retained_auto_merge):
            del streams[scope]
    result = []
    for event in events:
        scope = ':'.join(event['key'].split(':')[:3]) if event['key'].startswith('pr:') else event['key']
        stream = {'signature': event_signature(event)}
        if scope.startswith('pr:') and scope.endswith(':auto_merge'):
            stream['repo_id'] = current.get('repo_id')
        if streams.get(scope) == stream:
            continue
        event = {**event, 'key': event['key'] + ':relay:' + str(time.time_ns())}
        streams[scope] = stream
        result.append(event)
    return result


def wake_main(c, ledger, now, deliver):
    """Peek only. Journal before input so ambiguous sends cannot cause rapid repeats."""
    coordinator = c['coordinator']
    if not coordinator.get('wake', True) or not coordinator.get('terminal'):
        return []
    from .orca_capture import _mailbox, _peek_run

    def query(label, *args):
        return orca(c, *args)

    def aged_questions(messages):
        # Status-only relays do not affect age, cooldown or relay dedupe.
        dated = []
        for message in messages:
            if message.get('type') not in ('question', 'escalation'):
                continue
            created = datetime.fromisoformat(message['created_at'].replace('Z', '+00:00'))
            if created.tzinfo is None:
                return None
            dated.append((created.timestamp(), message))
        if not dated:
            return None
        oldest = min(dated, key=lambda row: (row[0], row[1]['id']))
        if now - oldest[0] < coordinator.get('wake_after_seconds', 120):
            return None
        return dated, oldest

    try:
        mailbox = _mailbox(query, coordinator['run'])
        if not mailbox['valid'] or not aged_questions(mailbox['messages']):
            return []
    except (RuntimeError, ValueError, KeyError, TypeError, AttributeError, OverflowError, OSError):
        return []
    terminal = mailbox['run'].get('coordinator_handle')

    def pane():
        try:
            if terminal != coordinator['terminal']:
                raise ValueError('Main Run binding unproven')
            return health.main_wake_proof(c), None
        except ValueError as exc:
            # Only our fixed proof diagnostics can enter the relay, not native output.
            reason = str(exc)
            if reason in (
                'Main terminal identity unproven', 'Main Run binding unproven',
                'Main pane inventory incomplete', 'Main exact pane is not idle',
                'Main screen unavailable', 'Main terminal identity changed',
                *(f'Main composer state: {ui}' for ui in
                  ('draft', 'working', 'dialog', 'ask', 'background', 'unknown'))
            ):
                return None, reason
        except (RuntimeError, KeyError, TypeError, AttributeError):
            pass
        return None, 'Main observation unavailable'

    proof, reason = pane()

    # Ack can expose older mail beyond the first capped prefix. Use the new
    # prefix itself, not its intersection with the initial candidates.
    try:
        valid, rows = _peek_run(query, coordinator['run'], terminal)
        refreshed = aged_questions(rows) if valid else None
    except (RuntimeError, ValueError, KeyError, TypeError, AttributeError, OverflowError, OSError):
        return []
    if refreshed is None:
        return []
    dated, (oldest_at, oldest) = refreshed
    signature = digest([coordinator['run'], sorted(message['id'] for _, message in dated)])
    journal = ledger.setdefault('main_wakes', {'attempts': [], 'unwakeable': []})
    if proof is not None:
        # A draft can start during the peek. Use the latest proof for both paths.
        proof, reason = pane()
    if proof is not None:
        previous = [w['at'] for w in journal['attempts'] if w['messages'] == signature]
        if not deliver or (previous and now - max(previous) < coordinator.get('wake_cooldown_seconds', 600)):
            return []
        since = datetime.fromtimestamp(oldest_at, timezone.utc).isoformat()
        attempt = {'at': now, 'run': coordinator['run'], 'oldest_unread_id': oldest['id'],
                   'messages': signature, 'proof': proof, 'status': 'attempted'}
        journal['attempts'].append(attempt)
        journal['attempts'] = journal['attempts'][-200:]
        state.write(c, 'supervisor', ledger)
        try:
            attempt['receipt'] = terminal_send_with_receipt(
                orca, c, attempt, lambda: state.write(c, 'supervisor', ledger),
                coordinator['terminal'], proof['incarnation_id'],
                f'fleet: unread messages on Run {coordinator["run"]} since {since}; '
                'check your inbox (fleet wait / orchestration check) and act on them.')
            attempt['status'] = 'sent'
        except (RuntimeError, ValueError):
            attempt['status'] = 'unknown'
        state.write(c, 'supervisor', ledger)
        return []
    extra = coordinator.get('escalation_run')
    if (not extra or signature in journal['unwakeable'] or
            now - oldest_at < coordinator.get('unwakeable_after_seconds', 900)):
        return []
    journal['unwakeable'].append(signature)
    journal['unwakeable'] = journal['unwakeable'][-200:]
    return [{'key': 'main:main_unread_unwakeable:' + signature,
             'subject': 'Main main_unread_unwakeable', 'type': 'status', 'branch': None,
             'recipients': ['run:' + extra],
             'body': f'Run {coordinator["run"]}; oldest unread {oldest["id"]}; {reason}'}]


def wake_builders(c, ledger, now, deliver):
    """Wake only current pending decisions with native reply and exact idle proof."""
    if not c['coordinator'].get('builder_wake', True):
        return []
    from . import threads
    events = []
    try:
        with state.lock(c, 'launcher', operation='supervisor builder wake snapshot'):
            launches = state.read(c, 'launches', {})
    except (RuntimeError, ValueError, OSError):
        return []
    for slot in c.get('builder', {}).get('slots', []):
        launch = launches.get(slot, {})
        if not launch.get('id') or not launch.get('terminal'):
            continue
        try:
            refs = [launch.get('ref')]
            refs.extend(state.read(c, 'carries', {}).get(launch['id'], {}))
            for ref in dict.fromkeys(refs):
                if not isinstance(ref, str) or not re.fullmatch(r'[A-Z]+-\d+', ref):
                    continue
                with state.slot_lock(c, slot), ExitStack() as decision_lease:
                    # Exclude decision completion until wake input has returned.
                    decision_lease.enter_context(state.lock(
                        c, 'thread-wait-' + launch['terminal'], wait_seconds=0,
                        operation='supervisor builder wake'))
                    with state.lock(c, 'threads-' + ref, wait_seconds=0):
                        # Snapshot only file-backed state under the task lock.
                        latest = state.read(c, 'launches', {}).get(slot, {})
                        if any(latest.get(field) != launch.get(field)
                               for field in ('id', 'terminal', 'terminal_incarnation_id')):
                            continue
                        question = next((q for r, q in threads.pending_questions(c, slot, latest)
                                         if r == ref), None)
                        if question is None:
                            continue
                    # The slot lease excludes restart; the decision lease excludes
                    # a wait returning and resuming work before wake input arrives.
                    reply = threads.decision_reply(c, launch, question)
                    if reply is None:
                        continue
                    replied = datetime.fromisoformat(reply['created_at'].replace('Z', '+00:00'))
                    if replied.tzinfo is None or not math.isfinite(replied.timestamp()):
                        continue
                    journal = ledger.setdefault('builder_wakes', {})
                    lane = journal.get(slot)
                    if lane is None or lane['launch_id'] != launch['id']:
                        lane = {'launch_id': launch['id'], 'attempts': {},
                                'unwakeable': [], 'last_at': None}
                        journal[slot] = lane
                    signature = digest([question['message_id'], reply['id']])
                    if signature in lane['attempts']:
                        continue
                    reason = 'builder idle launch/composer or config-path proof unavailable'
                    try:
                        # Reusing a ready shell keeps the pane identity. Until
                        # exact per-slot acceptance, the old receipt cannot
                        # authorize input. The slot lease excludes new dispatch.
                        if slot in snapshot.pending_dispatches(c):
                            reason = f'builder launch {launch["id"]} not proven current; unresolved dispatch'
                            raise ValueError(reason)
                        config_path = c.get('_path')
                        if (not isinstance(config_path, str) or not os.path.isabs(config_path)
                                or not all(char.isprintable() for char in config_path)):
                            raise ValueError('Builder config path unproven')
                        check = shlex.join(['fleet', '--config', config_path,
                                            'thread', 'check', ref])
                        wait = shlex.join(['fleet', '--config', config_path,
                                           'thread', 'wait', ref, '--timeout', '600'])
                        proof = health.builder_wake_proof(c, launch, slot)
                    except (RuntimeError, ValueError, KeyError, TypeError, AttributeError):
                        if (now - replied.timestamp() >= c['coordinator'].get(
                                'unwakeable_after_seconds', 900)
                                and signature not in lane['unwakeable']):
                            lane['unwakeable'].append(signature)
                            events.append({
                                'key': 'builder_reply_unwakeable:' + signature,
                                'subject': ref + ' builder_reply_unwakeable',
                                'type': 'status', 'branch': None,
                                'recipients': ['run:' + c['coordinator']['run']],
                                'body': f'{ref}; question {question["message_id"]}; {reason}'})
                        continue
                    if (not deliver or (lane['last_at'] is not None
                            and now - lane['last_at'] < c['coordinator'].get(
                                'wake_cooldown_seconds', 600))):
                        continue
                    with state.lock(c, 'threads-' + ref, wait_seconds=0):
                        # Native observation may race settlement or a new decision.
                        # Revalidate exact authority before journaling permission.
                        latest = state.read(c, 'launches', {}).get(slot, {})
                        if (any(latest.get(field) != launch.get(field)
                                for field in ('id', 'terminal', 'terminal_incarnation_id'))
                                or not any(r == ref and q == question
                                           for r, q in threads.pending_questions(c, slot, latest))):
                            continue
                        attempt = {'at': now, 'ref': ref, 'question_id': question['message_id'],
                                   'reply_id': reply['id'], 'proof': proof, 'status': 'attempted'}
                        lane['attempts'][signature] = attempt
                        lane['last_at'] = now
                        state.write(c, 'supervisor', ledger)

                    def save_uncertain_wake():
                        # Input may already have woken the builder. Do not block
                        # its decision wait on journaling or read-only recovery.
                        decision_lease.close()
                        state.write(c, 'supervisor', ledger)

                    try:
                        attempt['receipt'] = terminal_send_with_receipt(
                            orca, c, attempt, save_uncertain_wake,
                            launch['terminal'], proof['incarnation_id'],
                            f'fleet: Main replied to your pending decision {question["message_id"]} '
                            f'on {ref}; run {check}, then {wait} '
                            'to read and record the decision before continuing.')
                        attempt['status'] = 'sent'
                    except (RuntimeError, ValueError):
                        attempt['status'] = 'unknown'
                    finally:
                        decision_lease.close()
                    state.write(c, 'supervisor', ledger)
        except (RuntimeError, ValueError, KeyError, TypeError, AttributeError, OSError):
            # Busy thread/transport/unknown evidence is not permission for input.
            continue
    return events


def _collection_timing(c, s, previous_snapshot, collection_started):
    finished = time.time()
    started = s.get('generated_at', collection_started)
    previous = previous_snapshot.get('collection', {})
    prior = previous.get('finished_at')
    period = finished - started + c.get('interval_seconds', 60)
    if (isinstance(prior, (int, float)) and 0 <= started - prior <=
            3 * previous.get('period_seconds', period) + 15):
        period = max(period, finished - prior)
    s['collection'] = {'started_at': started, 'finished_at': finished,
                       'period_seconds': period, 'expected_next_at': finished + period}


def _push_logged(c, s):
    # Central renders inventory.builders, not lane_log. Include unreadable lanes
    # so contention is not shown as zero builders. This projection reports
    # lane state, not branch details or PR links.
    builders = []
    for lane in s['lane_log']['lanes']:
        if lane['phase'] == 'FREE':
            continue
        row = {'state': lane['phase']}
        if ref := lane.get('ref'):
            row['task'] = ref
        else:
            row['title'] = lane['slot']
        if 'reason' in lane:
            row['flags'] = [lane['reason']]
        builders.append(row)
    outgoing = {**s, 'inventory': {**s.get('inventory', {}), 'builders': builders}}
    previous = state.read(c, 'snapshot-push', {})
    receipt = push(c, outgoing, previous)
    if receipt is not previous:
        state.write(c, 'snapshot-push', receipt)


def _record_local_notices(c, current, now, notice_checks):
    repo_id = current.get('repo_id')
    if type(repo_id) is not int or repo_id <= 0 or 'prs' not in current or current.get('repo_move_error'):
        return
    # None marks a known head mismatch, not a missing or empty check list.
    # Treat a mixed-head row like an omission for both notices and retirement.
    prs = {p['number']: p for p in current['prs'] if notice_checks.get(p['number'], '') is not None}
    if len(prs) != len(current['prs']):
        current = {**current, 'prs': prs.values()}
    previous = local_notices.progress(c)
    ledger = {'pr_progress': previous}
    try:
        critical_prs = critical_path.listed_prs(c, repo_id)
    except (OSError, ValueError):
        critical_prs = ()
    stuck = stuck_pr_alerts(c, ledger, current, now, critical_prs=critical_prs,
                           notice_checks=notice_checks)
    progress = ledger['pr_progress']
    for row in progress.values():
        if 'episode' not in row:
            row['episode'] = uuid.uuid4().hex
    # Mutable pagination can omit a live PR. An absent row neither ends the
    # episode nor qualifies it for publication on this observation.
    progress.update((key, prior) for key, prior in previous.items()
                    if prior['repo_id'] == repo_id and int(key) not in prs)
    if progress != previous:
        state.write(c, local_notices.PROGRESS, progress)

    journal = local_notices.journal(c)
    same_repo = journal.get('repo_id') == repo_id
    rows = journal['notices'] if same_repo else []
    seen = {row['id'] for row in rows}
    previous_count = len(rows)

    def append(event, kind, episode=None):
        number = event['pr']
        if not (head := prs[number].get('head')):
            return
        identity = [1, repo_id, number, kind, head]
        if episode is not None:
            identity.append(episode)
        key = digest(identity)
        if key in seen:
            return
        seen.add(key)
        urgent = kind in c.get('urgent', {}).get('events', URGENT_EVENTS)
        rows.append({'id': key, 'pr': number, 'head': head, 'kind': kind,
                     'classification': local_notices.URGENT if urgent else local_notices.RELAY,
                     'subject': event['subject'], 'body': event['body']})

    for event in stuck:
        append(event, 'pr_stuck', progress[str(event['pr'])]['episode'])
    for event in _churn_alerts(c, prs.values()):
        append(event, 'pr_churn')
    if len(rows) != previous_count or (journal and not same_repo):
        state.write(c, local_notices.JOURNAL, {'repo_id': repo_id, 'notices': rows})


def cycle(c, deliver=True, *, github_scheduler=None, push_status=False):
    logged = c.get('lane_log') == 'log'
    if logged and deliver:
        raise ValueError('disposable log-mode serve requires --no-deliver')
    previous_snapshot = state.read(c, 'snapshot', {})
    collection_started = time.time()
    if logged:
        observation = {}
        s = snapshot.collect(c, github_scheduler=github_scheduler, lane_projection=True,
                             notice_observation=observation)
        # Never read or advance the legacy delivery ledger in log mode.
        lanes = s['lane_log']
        _collection_timing(c, s, previous_snapshot, collection_started)
        state.write(c, 'snapshot', s)
        report = {'pending': 0, 'delivery_failures': [], 'delivery_enabled': False,
                  'lane_log': lanes}
        if push_status:
            try:
                _push_logged(c, s)
            except Exception:
                # As in legacy mode, preserve the local snapshot and redact push errors.
                report['delivery_failures'].append('snapshot push unavailable')
        try:
            if observation:
                _record_local_notices(c, s['github'], observation['observed_at'], observation['checks'])
        except local_notices.Unavailable as error:
            report['local_notice_error'] = f'{error} unavailable'
        except OSError:
            report['local_notice_error'] = 'local notice write unavailable'
        if c.get('_github_debug'):
            report['github_requests'] = s.get('github_requests', {})
        return s, report
    s = (snapshot.collect(c, github_scheduler=github_scheduler)
         if github_scheduler is not None else snapshot.collect(c))
    ledger = state.read(c, 'supervisor', {'github': {}, 'pending': [], 'sent': {}, 'active_alerts': []})
    from .threads import _record_next_report
    for launch_id, notice in list(ledger.get('pending_receipts', {}).items()):
        try:
            _record_next_report(c, launch_id, notice)
        except ValueError:
            break
        del ledger['pending_receipts'][launch_id]
    pending = ledger['pending']
    # Churn retries are projections of the current observation/config, not stale mail.
    pending[:] = [event for event in pending if not event['key'].startswith('pr_churn:')]
    current_g = s.get('github')
    repo_id = current_g.get('repo_id') if current_g is not None else None
    if repo_id is not None:
        # Persist these removals with the cycle's first ledger write, before delivery.
        pending[:] = [event for event in pending if not (
            event['key'].startswith('pr_stuck:') and event.get('repo_id') not in (None, repo_id))]
    budget = s.get('github_budget', {})
    if budget.get('blocked') and ledger.get('github_budget_window') != budget.get('reset'):
        reset = budget['reset']
        pending.append({'key': f'github-budget:{reset}', 'subject': 'github budget low',
                        'body': f'GitHub reads deferred until {reset}; terminal and quota health continue.',
                        'pr': None, 'branch': None})
        ledger['github_budget_window'] = reset
    pr_alerts = []
    previous_progress = ledger.get('pr_progress', {})
    paused_prs = set()
    if current_g is not None:
        paused_prs = {p['number'] for p in current_g['prs'] if _stuck_pr_paused(c, p)}
        if paused_prs and repo_id is not None:
            # Only a verified same-repository pause can drop a retry before wake journaling.
            pending[:] = [event for event in pending if not (
                event['key'].startswith('pr_stuck:') and event.get('pr') in paused_prs
                and event.get('repo_id') == repo_id)]
        if (current_g.get('merge_group_unknown')
                and current_g.get('repo_id') == ledger['github'].get('repo_id')):
            # Keep same-repository failures when permissions go away, not history
            # from a different repository that used the slug.
            current_g['merge_group_runs'] = ledger['github'].get('merge_group_runs', [])
        changes = github.events(
            ledger['github'], current_g, aggregate_checks=True,
            compare_auto_merge=ledger['github'].get('repo_id') == repo_id)
        seen = set(ledger.get('seen_prs', []))
        initial = [github.initial_event(p) for p in current_g['prs'] if p['number'] not in seen]
        initial = [e for e in initial if e is not None]
        diagnosed = {e['pr'] for e in initial}
        # A saved baseline from before initial-state support is not a notification receipt.
        changes = [e for e in changes if not (e.get('pr') in diagnosed and e['key'].startswith('pr:'))]
        changes = _group_alerts(changes + initial, current_g)
        pending.extend(github_relays(ledger, [urgent_event(c, e) for e in changes], current_g))
        try:
            critical_prs = critical_path.listed_prs(c, repo_id)
        except (ValueError, OSError):
            s['errors'].append('critical-path.json unavailable; inspect with critical-path list, '
                               'repair with critical-path add/remove or delete the file')
            critical_prs = ()
        pr_alerts = stuck_pr_alerts(c, ledger, current_g, time.time(), critical_prs=critical_prs)
        ledger['seen_prs'] = sorted(seen | {p['number'] for p in current_g['prs']})
        ledger['github'] = current_g
        # Retire churn receipts before checking either PR suppression or delivery dedup.
        # Missing collection is not closure; only a current observation can retire them.
        terminal_prs = {pr['number'] for pr in current_g['prs'] if pr['state'] in ('closed', 'merged')}
        ledger['sent'] = {key: receipt for key, receipt in ledger['sent'].items()
                          if 'churn_pr' not in receipt or (
                              receipt.get('repo_id') == repo_id and receipt['churn_pr'] not in terminal_prs)}
    pending.extend(governor.advance(c, s, ledger))
    s['governor'] = ledger['governor']
    lane_free = {}
    for builder in (s.get('inventory') or {}).get('builders', []):
        candidate = _lane_free_candidate(c, builder)
        if candidate:
            lane_free[builder['path']] = candidate[0]
    failures = {error for error in s.get('errors', [])
                if error.endswith(' collection unavailable')}
    previous_failures = ledger.get('collection_failure_streaks', {})
    streaks = {error: min(2, previous_failures.get(error, 0) + 1) for error in failures}
    ledger['collection_failure_streaks'] = streaks
    active = alerts(s, c, lane_free) + pr_alerts + main_alerts(c, s, ledger, time.time())
    active = [a for a in active if a['key'].removeprefix('error:') not in streaks
              or streaks[a['key'].removeprefix('error:')] >= 2]
    for alert in active:
        reason = s.get('error_details', {}).get(alert['key'].removeprefix('error:'))
        if reason:
            alert['body'] += ': ' + reason
    # Unknown progress and designation changes are not a new inactivity episode.
    prior_alerts = ledger.get('active_alerts', {})
    active_stuck = {
        key: value for key, value in prior_alerts.items()
        if key.startswith('pr_stuck:') and (
            current_g is None or (
                (number := key.split(':')[1]) in ledger['pr_progress'] and
                ledger['pr_progress'][number] == previous_progress.get(number)))
    } if isinstance(prior_alerts, dict) else {}
    if s.get('coordinator', {}).get('state') == 'unknown':
        prior_main = ledger.get('active_alerts', {})
        if isinstance(prior_main, dict):
            active_stuck.update({key: value for key, value in prior_main.items()
                                 if key == 'main:main_down'})
    known_quota = s.get('quota', {}).get('known', False)
    ledger['quota_unknown_cycles'] = 0 if known_quota else ledger.get('quota_unknown_cycles', 0) + 1
    if not known_quota and ledger['quota_unknown_cycles'] < c.get('quota', {}).get('unknown_alert_cycles', 3):
        # Keep collection diagnostics in the snapshot/admission gate, but do not
        # let the quota exception path bypass the unknown-quota alert debounce.
        active = [a for a in active if not a['key'].startswith('quota:')
                  and a['key'] != 'error:quota collection unavailable']
    streaks = ledger.setdefault('provider_quota_unknown_cycles', {}) if s.get('quota_by_provider') else {}
    for provider, pool in s.get('quota_by_provider', {}).items():
        streaks[provider] = 0 if pool.get('known') else streaks.get(provider, 0) + 1
        if not pool.get('known') and streaks[provider] < c.get('quota', {}).get('unknown_alert_cycles', 3):
            active = [a for a in active if a['key'] != 'quota-provider:' + provider]
    active = [urgent_event(c, a) for a in active]
    prior = ledger['active_alerts']
    # Old ledgers held only keys; migrate by reporting their current content once.
    prior = prior if isinstance(prior, dict) else {}
    missing = ledger.get('health_absent_cycles', {})
    next_active = dict(active_stuck)
    legacy_keys = set()
    def alert_event(alert):
        key = alert['key']
        signature = event_signature(alert)
        legacy_key = alert.pop('legacy_key', None)
        previous = prior.get(key)
        if legacy_key:
            legacy_keys.add(legacy_key)
            if previous is None:
                previous = prior.get(legacy_key)
        next_active[key] = signature
        if previous != signature:
            # Content changes and every recovery→recurrence receive a new identity.
            return {**alert, 'key': key + ':' + str(time.time_ns())}

    churn_notified = {r['churn_pr'] for r in ledger['sent'].values() if 'churn_pr' in r}
    for a in active:
        if a['key'].startswith('pr_churn:'):
            if a['pr'] not in churn_notified:
                pending.append(a)
            continue
        if a['key'].startswith('pr_stuck:'):
            # Elapsed text and designation can change within one stall; urgency can still upgrade.
            kind = a.get('type', 'status')
            previous = active_stuck.get(a['key'])
            if previous not in (None, 'status', 'question'):
                # Before critical-path support the persisted value hashed the ordinary message.
                minutes = c.get('urgent', {}).get('pr_stuck_minutes', 45)
                ordinary = {**a, 'type': 'status', 'subject': f'PR #{a["pr"]} stuck',
                            'body': a['body'].split('\n', 1)[0]
                            + f'\nNo state/check/review progress for {minutes:g} minutes.'}
                if previous == event_signature(ordinary):
                    previous = 'status'
                elif previous == event_signature({**ordinary, 'type': 'question',
                                                  'subject': '[urgent] ' + ordinary['subject']}):
                    previous = 'question'
            if previous is None or (kind == 'question' and previous == 'status'):
                pending.append({**a, 'key': a['key'] + ':' + str(time.time_ns()),
                                'repo_id': repo_id})
            next_active[a['key']] = kind if previous in (None, 'status') else previous
            continue
        if event := alert_event(a):
            pending.append(event)
    next_missing = {}
    recovery_cycles = c.get('builder', {}).get('alert_recovery_cycles', 2)
    for key, signature in prior.items():
        if key.startswith('health:') and key not in next_active and key not in legacy_keys:
            absent = missing.get(key, 0) + 1
            if absent < recovery_cycles:
                next_active[key] = signature
                next_missing[key] = absent
    ledger['active_alerts'] = next_active
    ledger['health_absent_cycles'] = next_missing
    pending.extend(lane_free_reports(c, lane_free, ledger))
    pending.extend(missing_ready_reports(c, s, ledger, time.time(), lane_free))
    pending.extend(_turn_limit_reports(c, s, ledger))
    pending.extend(wake_main(c, ledger, time.time(), deliver))
    pending.extend(wake_builders(c, ledger, time.time(), deliver))
    _collection_timing(c, s, previous_snapshot, collection_started)
    if not c.get('github', {}).get('relay_status_events', False):
        # Consume PR transitions in the snapshot and dedup ledger without
        # delivering them, including retries queued while opted in.
        pending = [event for event in pending
                   if not (event['key'].startswith('pr:') and event.get('type', 'status') == 'status')]
        ledger['pending'] = pending
    state.write(c, 'snapshot', s)
    state.write(c, 'supervisor', ledger)
    inventory = s.get('inventory')
    remaining = []
    failures = []
    lane_free_skipped = []
    protected = set()
    reclassified_from = {}
    if current_g is not None:
        effective = []
        superseded = set()
        for event in pending:
            updated = _group_alerts([event], current_g)[0]
            if updated.get('superseded_cancelled'):
                key = updated['key']
                if key != event['key']:
                    # A failed downgrade must keep the original classification.
                    reclassified_from.setdefault(key, []).append(event)
                    recipient = 'run:' + c['coordinator']['run']
                    old_key = digest([event['key'], recipient])
                    if old_key in ledger['sent']:
                        ledger['sent'][digest([key, recipient])] = ledger['sent'][old_key]
                if key in superseded:
                    continue
                superseded.add(key)
            effective.append(updated)
        pending = effective
    for event in pending:
        if event['key'].startswith('builder_turn_limit:'):
            slot = event['slot']
            launch = state.read(c, 'launches', {}).get(slot, {})
            preparation = state.read(c, 'launch-preparations', {}).get(slot, {})
            if (launch.get('id') != event['launch_id']
                    or (preparation.get('stage') == 'launch-attempted'
                        and preparation['started_at'] > launch['at'])
                    or launch not in dispatcher.unresolved(c, inventory or {})):
                continue
        if (event['key'].startswith('stray:') and inventory is not None
                and event['body'] in inventory.get('expected_worktrees', [])):
            # A newly declared scratch path must not replay an old urgent retry.
            continue
        if event['key'].startswith('pr_stuck:') and event.get('pr') in paused_prs:
            # Without matching IDs, retain the existing delivery-time skip.
            continue
        if event.get('lane_free'):
            identity = event['lane_free']
            builder = next((b for b in (inventory or {}).get('builders', [])
                            if b.get('path') == identity['slot']), {})
            candidate = _ready_candidate(c, identity)
            reported = _lane_free_reported(c, identity)
            if reported is True:
                continue
            if candidate is False:
                # No delivery occurred: continuation/replacement invalidated this
                # attempt, not the launch's right to a later completion request.
                ledger['lane_free_reports'].pop(event['key'].removeprefix('lane_free:'), None)
                continue
            current = _lane_free_candidate(c, builder)
            if reported is None or not current or current[0] != identity:
                # Unknown/busy observations defer, never authorize a decision alert.
                remaining.append(event)
                protected.update(digest([event['key'], r]) for r in
                                 event.get('recipients', ['run:' + c['coordinator']['run']]))
                continue
            investigation = current[1]
            if deliver and investigation is not None and (reason := _lane_free_pad_skip(c, investigation)):
                # A rejected proof must not mask idle or missing-ready on the next cycle.
                c['_lane_free_completions'].pop(identity['slot'], None)
                c.get('_completed_idle_launches', {}).pop(identity['slot'], None)
                lane_key = event['key']
                ledger['lane_free_reports'].pop(lane_key.removeprefix('lane_free:'), None)
                lane_free_skipped.append({'ref': identity['ref'], 'reason': reason})
                if 'idle' not in builder['flags']:
                    continue
                # Restore the ordinary idle episode that the lane-free candidate suppressed.
                alert = urgent_event(c, _builder_alert(builder, 'idle'))
                next_missing.pop(alert['key'], None)
                if not (event := alert_event(alert)):
                    continue
                # Checkpoint the replacement before transport, just like other alerts.
                ledger['pending'] = [event if queued['key'] == lane_key else queued
                                     for queued in ledger['pending']]
                state.write(c, 'supervisor', ledger)
        if event.get('missing_ready') and event['missing_ready']['slot'] in lane_free:
            continue
        if event.get('missing_ready'):
            candidate = _ready_candidate(c, event['missing_ready'])
            if candidate is False:
                # Ready receipts and replacement launches invalidate queued fallbacks.
                continue
            if candidate is None:
                remaining.append(event)
                protected.update(digest([event['key'], r]) for r in
                                 event.get('recipients', ['run:' + c['coordinator']['run']]))
                continue
        recipients = list(event.get('recipients', ['run:' + c['coordinator']['run']]))
        # watch-pr already exposes PR/group transitions to builders. Only the
        # supervisor's inactivity timer has no watch-pr equivalent.
        if event['key'].startswith('pr_stuck:'):
            owning_terminal = health.owner(inventory, event['branch']) if inventory and event.get('branch') else None
            if owning_terminal:
                recipients.append(owning_terminal)
        if (event['key'].startswith('pr_stuck:') and current_g is not None
                and _stuck_progress_unknown(current_g, _stuck_queue_entries(current_g, event.get('pr')))):
            remaining.append(event)
            protected.update(digest([event['key'], r]) for r in recipients)
            continue
        for recipient in recipients:
            key = digest([event['key'], recipient])
            if key in ledger['sent']:
                continue
            if event.get('park') and recipient == event['recipients'][0]:
                if not governor.deliverable(c, event, s, ledger):
                    # Durable Run/Pad copies retry even after exit/recovery/replacement.
                    active_park = ledger['governor']['active']
                    obsolete = not active_park or active_park['key'] != event['park']
                    if obsolete:
                        ledger['sent'][key] = {'at': time.time(), 'suppressed': 'obsolete builder attempt'}
                    continue
            if not deliver:
                continue
            try:
                outgoing = urgent_event(c, event) if event['key'].startswith('builder_turn_limit:') else event
                receipt = enqueue(c, outgoing, recipient)
                if isinstance(receipt, dict) and receipt.get('pending_receipts'):
                    ledger.setdefault('pending_receipts', {}).update(receipt['pending_receipts'])
                ledger['sent'][key] = {'at': time.time(), 'receipt': receipt}
                if originals := reclassified_from.get(event['key']):
                    # Checkpoint the one effective event with its receipt before
                    # the hook. Recovery need not rediscover the classification.
                    replaced = {original['key'] for original in originals}
                    replaced.add(event['key'])
                    checkpoint = []
                    inserted = False
                    for queued in ledger['pending']:
                        if queued['key'] not in replaced:
                            checkpoint.append(queued)
                        elif not inserted:
                            checkpoint.append(event)
                            inserted = True
                    ledger['pending'] = checkpoint
                if event['key'].startswith('pr_churn:'):
                    ledger['sent'][key].update(churn_pr=event['pr'], repo_id=repo_id)
                state.write(c, 'supervisor', ledger)
            except (CommandError, ValueError) as error:
                failures.append({'recipient': recipient,
                                 'code': error.code if isinstance(error, CommandError) else 'delivery_failed'})
        # Only supervisor-only inactivity alerts need branch ownership discovery.
        resolved = not event['key'].startswith('pr_stuck:') or inventory is not None
        done = resolved and all(digest([event['key'], r]) in ledger['sent'] for r in recipients)
        if not done:
            retry = reclassified_from.get(event['key'], (event,))
            remaining.extend(retry)
            protected.update(digest([queued['key'], r]) for queued in retry for r in recipients)
        elif c['hooks'].get('event'):
            run(c['hooks']['event'], c['root'])
    ledger['pending'] = remaining
    # Pending events retain successful-recipient receipts through arbitrarily long outages.
    cutoff = time.time() - 7 * 86400
    # Missing discovery is not closure: churn receipts never expire on age alone.
    ledger['sent'] = {k: v for k, v in ledger['sent'].items()
                      if 'churn_pr' in v or k in protected or v['at'] > cutoff}
    try:
        ledger['push'] = push(c, s, ledger.get('push', {}))
    except Exception:
        # External endpoint availability never disables local supervision; redact URL/token/errors.
        failures.append('snapshot push unavailable')
    state.write(c, 'supervisor', ledger)
    report = {'pending': len(remaining), 'delivery_failures': failures, 'delivery_enabled': deliver}
    if lane_free_skipped:
        report['lane_free_skipped'] = lane_free_skipped
    if c.get('_github_debug'):
        report['github_requests'] = s.get('github_requests', {})
    return s, report


def serve(c, deliver=True, once=False, *, push_status=False):
    stopping = False
    def stop(*_):
        nonlocal stopping
        stopping = True
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    with state.lock(c, 'supervisor'):
        github_scheduler = None if once else github_idle.Scheduler(c['interval_seconds'])
        while not stopping:
            _, report = cycle(c, deliver, github_scheduler=github_scheduler, push_status=push_status)
            print(json.dumps(report), flush=True)
            if once:
                break
            end = time.monotonic() + c['interval_seconds']
            while not stopping and time.monotonic() < end:
                time.sleep(min(1, max(0, end - time.monotonic())))
