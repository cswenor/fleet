"""One snapshot contract for CLI, daemon, and central status."""
from hashlib import sha256
import json
import os
import re
import math
from pathlib import Path
import shutil
import time
from . import github, github_api, health, lanelog, publication, quota, state
from .commands import CommandError
from .display import duration


def _github(c, result, **kwargs):
    with github_api.Session(c, persistent=True) as session:
        try:
            return github.collect(c, **kwargs)
        finally:
            result['github_requests'] = dict(session.stats)
            result['github_auth'] = dict(session.auth)
            if session.budget:
                result['github_budget'] = dict(session.budget)
            if session.blocked_until > time.time():
                result['github_budget'] = {**result.get('github_budget', {}),
                                           'blocked': True, 'reset': session.blocked_until}


def _collection_reason(error):
    lines = str(error).splitlines()
    message = lines[0] if lines else ''
    message = re.sub(r'\x1b\][^\x07]*(?:\x07|\x1b\\)', '', message)
    message = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', message)
    # Exception messages may contain shell assignments or private configured values.
    for name, value in os.environ.items():
        if value and (len(value) >= 8 or re.search(
                r'(?i)token|secret|password|credential|auth|api_?key', name)):
            message = message.replace(value, '[redacted]')
    message = re.sub(
        r'(?i)\b(?:[A-Z_][A-Z_0-9]*\s*=|(?:password|secret|api[_-]?key|token)\s*:)\s*'
        r'(?:"(?:\\.|[^"\\])*"?|\'(?:\\.|[^\'\\])*\'?|\S+)',
        '[redacted assignment]', message)
    message = re.sub(
        r'(?i)(--?(?:password|secret|token|api[_-]?key|authorization))(?:=|\s+)'
        r'(?:"(?:\\.|[^"\\])*"?|\'(?:\\.|[^\'\\])*\'?|\S+)',
        r'\1 [redacted]', message)
    message = re.sub(r'\b[a-zA-Z][a-zA-Z0-9+.-]*://[^\s/]*@[^\s]*',
                     '[redacted URL]', message)
    return (type(error).__name__ + ': ' + health._screen_evidence(message))[:200]


def shared(c, *, repo_id=None):
    """Read GitHub evidence age, optionally requiring the live GitHub repository ID."""
    try:
        saved = state.read(c, 'snapshot')
        if not isinstance(saved, dict) or saved.get('repo') != c['repo']:
            return None, {'source': 'missing' if saved is None else 'repo_mismatch'}
        if repo_id is not None:
            github_data = saved.get('github')
            if isinstance(github_data, dict):
                saved_id = github_data.get('repo_id')
                if saved_id is None:
                    return None, {'source': 'repo_id_missing'}
                if type(saved_id) is not int or saved_id != repo_id:
                    return None, {'source': 'repo_id_mismatch'}
        timing = saved.get('github_collection', saved.get('collection', {}))
        if timing.get('successful') is False:
            return None, {'source': 'unavailable'}
        started = timing.get('started_at', saved['generated_at'])
        finished = timing.get('finished_at')
        if finished is None:
            finished = (state.directory(c) / 'snapshot.json').stat().st_mtime
        period = timing.get('period_seconds', finished - started + c.get('interval_seconds', 60))
        if (not all(isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)
                    for x in (started, finished, period)) or finished < started or period <= 0):
            raise ValueError('invalid snapshot timing')
        age = time.time() - finished
        expected = finished + period
        info = {'source': 'fresh' if 0 <= age <= period + 15 else 'stale',
                'age_seconds': age, 'collection_seconds': finished - started,
                'period_seconds': period, 'expected_next_at': expected,
                'unavailable': age < 0 or age > 3 * period + 15}
        return saved, info
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None, {'source': 'unavailable'}


def collect(c, *, shared_github=False, github_scheduler=None, lane_projection=False,
            with_quota=True, quota_timestamps=False):
    """Collect local health; only serve-owned schedulers may defer GitHub reads."""
    now = time.time()
    result = {'version': 1, 'repo': c['repo'], 'generated_at': now, 'errors': []}
    saved, shared_info = shared(c) if shared_github else (None, {})
    reuse = (saved is not None and shared_info['source'] == 'fresh'
             and isinstance(saved.get('github'), dict))
    if shared_github:
        result['github_snapshot'] = shared_info
    if reuse:
        for key in ('github_auth', 'github_budget'):
            if key in saved:
                result[key] = saved[key]
        result['github_requests'] = {'requests': 0, 'not_modified': 0}
        if 'github_collection' in saved:
            result['github_collection'] = dict(saved['github_collection'])
    if c.get('publication', {}).get('mode') == 'auto_merge':
        result['publication'] = publication.guard(c)
    def collect_github():
        if reuse:
            return saved['github']
        if github_scheduler is not None:
            return github_scheduler.collect(c, result, _github)
        return _github(c, result)

    def collect_inventory():
        if lane_projection:
            return health.collect(c, now, isolate_lane_conflicts=True)
        return health.collect(c, now)

    collectors = [('inventory', collect_inventory), ('github', collect_github)]
    if with_quota:
        collectors.append(('quota', lambda: quota.collect(c, with_timestamp=True)
                           if quota_timestamps else quota.collect(c)))
    collectors.append(('coordinator', lambda: health.coordinator(c)))
    for key, fn in collectors:
        try:
            result[key] = fn()
            if key == 'github' and result[key].get('repo_move_error'):
                result['errors'].append(result[key]['repo_move_error'])
        except github_api.BudgetLow as error:
            result['github_budget'] = {**result.get('github_budget', {}), 'reset': error.reset,
                                       'blocked': True}
        except (CommandError, ValueError, KeyError, TypeError) as error:
            label = key + ' collection unavailable'
            result['errors'].append(label)
            result.setdefault('error_details', {})[label] = _collection_reason(error)
    if error := result.get('quota', {}).get('error'):
        label = 'quota collection unavailable'
        result['errors'].append(label)
        result.setdefault('error_details', {})[label] = error
    if result.get('inventory') is not None and result.get('github') is not None:
        health.add_pr_stalls(c, result['inventory'], result['github'], now)
    if with_quota and c.get('_drill_usage_file'):
        result['drill'] = True
        result['real_quota'] = result.get('quota', {})
        result['quota'] = quota.evaluate(json.loads(Path(c['_drill_usage_file']).read_text()),
                                         c['quota'], time.time(), with_timestamp=quota_timestamps)
    inventory = result.get('inventory') or {}
    # Keep the actual provider observations separate from admission-only vetoes.
    providers = set()
    mismatches = {}
    if with_quota and c.get('lane_log') != 'log':
        launches = state.read(c, 'launches', {})
        builders = inventory.get('builders', [])
        mismatches = _legacy_quota_mismatches(c, builders, launches)
        providers = {quota.bound_provider(c, b, launches) for b in builders if health.active(b)}
    elif lane_projection:
        mismatches = dict(_log_quota_mismatches(c, inventory, now=now))
    if mismatches:
        result['lane_quota_mismatches'] = mismatches
    providers.discard(None)
    default = c['builder']['resolved_model'].split('/')[0] if providers else None
    providers.discard(default)
    if providers:
        pools = result['quota_by_provider'] = {default: result.get('quota', {})}
        for provider in sorted(providers):
            selected = {**c, 'builder': {**c['builder'], 'resolved_model': provider + '/selected'}}
            try:
                pools[provider] = quota.collect(selected)
            except (CommandError, ValueError, KeyError, TypeError) as error:
                pools[provider] = {'provider': provider, 'known': False, 'may_start': False,
                                   'reason': provider + ' usage unavailable or stale',
                                   'error': _collection_reason(error)}
    try:
        free = shutil.disk_usage(c['disk']['path']).free / 1_000_000_000
        result['disk'] = {'path': c['disk']['path'], 'free_gb': round(free, 2), 'min_free_gb': c['disk']['min_free_gb'], 'low': free < c['disk']['min_free_gb']}
    except OSError as error:
        label = 'disk collection unavailable'
        result['errors'].append(label)
        result.setdefault('error_details', {})[label] = _collection_reason(error)
    if lane_projection:
        from . import lane_preview
        lanes = lane_preview.supervise(c, result.get('inventory'))
        result['lane_log'] = lanes
        result['errors'].extend(lanes['errors'])
    return result


def _provider_mismatch(path, progress):
    if not progress:
        return None
    expected_model, observed_model = progress.get('expected_model'), progress.get('model')
    if not isinstance(expected_model, str) or not isinstance(observed_model, str):
        return None
    expected, _, expected_name = expected_model.partition('/')
    observed, _, observed_name = observed_model.partition('/')
    if expected and expected_name and observed and observed_name and expected != observed:
        return {'known': False, 'provider': expected, 'observed_provider': observed,
                'reason': (f'{path}: wrong_model: quota unknown '
                           f'(observed provider {observed}, expected {expected})')}
    return None


def _legacy_quota_mismatches(c, builders, launches):
    mismatches = {}
    pending = None
    for b in builders:
        progress = b.get('progress')
        if not progress or not health.active(b) or not (report := _provider_mismatch(b['path'], progress)):
            continue
        if pending is None:
            pending = pending_dispatches(c)
            retirements = state.read(c, 'retirements', {})
            reconciliations = state.read(c, 'reconciliations', {})
        path = b['path']
        receipt = launches.get(path, {})
        # Proven exit ends quota attribution, not conservative pane occupancy.
        if (path not in pending and progress['launch_id'] == receipt.get('id')
                and not state.launch_exit_recorded(receipt, path, retirements, reconciliations,
                                                   include_residue=True)):
            mismatches[path] = report
    return mismatches


def _log_quota_mismatches(c, inventory, *, folds=None, now=None):
    """Attribute quota only to a current journaled session in its exact pane."""
    now = time.time() if now is None else now
    panes = inventory.get('panes', [])
    for pane in panes:
        path = pane['path']
        if path in inventory.get('lane_errors', {}) or sum(p['path'] == path for p in panes) != 1:
            continue
        try:
            lane = lanelog.read_snapshot(c, path) if folds is None else folds[path]
        except (OSError, ValueError):
            # Status's separate capacity projection reports unavailable logs.
            continue
        if (lane.phase not in ('DISPATCHED', 'UNCONFIRMED', 'STARTED', 'PARKED')
                or not lane.request or not lane.incarnation
                or (lane.terminal, lane.incarnation) != (pane['terminal'], pane['incarnation_id'])
                or not any(w['path'] == path and w['id'] == lane.request.get('worktree')
                           for w in inventory['worktrees'])):
            continue
        if report := _provider_mismatch(path, health._logged_progress(c, path, lane, now)):
            yield path, report


def dispatch_id(slot, row):
    # Pre-UUID receipts still need an exact operator acknowledgement.
    return row.get('session_id') or 'dispatch-' + sha256(
        json.dumps([slot, row], sort_keys=True).encode()).hexdigest()


def pending_dispatches(c):
    """Legacy dispatch intents not settled by exact acceptance or Main reconciliation."""
    if c.get('lane_log') == 'log':
        return {}
    pending = {slot: row for slot, row in state.read(c, 'launch-preparations', {}).items()
               if row.get('stage') == 'launch-attempted' and slot in c['builder'].get('slots', ())}
    if not pending:
        return pending
    launches = state.read(c, 'launches', {})
    reconciled = state.read(c, 'reconciliations', {})
    for slot in c['builder']['slots']:
        if not (row := pending.get(slot)):
            continue
        session_id = row.get('session_id')
        token = dispatch_id(slot, row)
        resolution = reconciled.get(token, {})
        # The per-slot record is durable; the global last-launch pointer can
        # be overwritten by a launch in a different slot.
        if ((session_id and launches.get(slot, {}).get('session_id') == session_id) or
                (resolution.get('slot') == slot and resolution.get('launch_id') == token)):
            del pending[slot]
    return pending


def dispatch_reason(slot, row):
    return f"{slot} has unresolved dispatch; reconcile with --launch {dispatch_id(slot, row)} ({row['ref']})"


def may_start(c, s, *, with_quota=True):
    reasons = []
    protection = s.get('publication') or {}
    if (c.get('publication', {}).get('mode') == 'auto_merge'
            and protection.get('verified') is not True):
        reasons.append(protection.get(
            'reason', 'auto-merge protection unavailable or unsafe'))
    if s.get('errors'):
        reasons.extend(s['errors'])
    if s.get('github_budget', {}).get('blocked'):
        reasons.append('github budget low; visibility deferred until reset')
    if with_quota:
        if not s.get('quota', {}).get('may_start'):
            reasons.append(s.get('quota', {}).get('reason', 'quota unavailable'))
        if c.get('_drill_usage_file') and not s.get('real_quota', {}).get('may_start'):
            reasons.append('real quota: ' + s.get('real_quota', {}).get('reason', 'quota unavailable'))
        reasons.extend(report['reason'] for report in s.get('lane_quota_mismatches', {}).values())
    if s.get('disk', {}).get('low', True):
        reasons.append('disk reserve reached or unavailable')
    inventory = s.get('inventory', {})
    if inventory.get('errors'):
        reasons.append('terminal health incomplete')
    if c.get('lane_log') != 'log':
        pending = pending_dispatches(c)
        active = sum(health.active(b) for b in inventory.get('builders', []))
        # A pane in the same slot may not belong to the unresolved dispatch.
        capped = active + len(pending) >= c['builder']['max']
        if capped:
            reasons.append('builder cap reached')
        if pending and (capped or pending.keys() == set(c['builder']['slots'])):
            reasons.extend(dispatch_reason(slot, row) for slot, row in sorted(pending.items()))
    return {'may_start': not reasons, 'reasons': reasons}


def render(s):
    lines = [f"Fleet {s['repo']}"]
    auth = s.get('github_auth', {})
    budget = s.get('github_budget', {})
    if auth:
        label = auth['kind']
        if auth.get('installation_id'):
            label += f" {auth['installation_id']}"
        lines.append(f"GitHub reads: {label}; REST budget {budget.get('remaining', '?')}/{budget.get('limit', '?')}"
                     + (f"; {auth['fallback']}" if auth.get('fallback') else ''))
    protection = s.get('publication')
    if protection is not None:
        lines.append('Publication: ' + ('live protection verified' if protection.get('verified') is True
                                      else protection.get('reason', 'auto-merge protection unavailable or unsafe')))
    main = s.get('coordinator', {})
    if main.get('terminal'):
        state = main.get('state', 'unknown')
        label = 'DOWN' if state == 'down' else state
        lines.append(f"Main: {label} ({main.get('reason', 'terminal observation unavailable')})")
    g = s.get('github', {})
    since = g.get('since', '')
    prs = g.get('prs', [])
    lines.append('Last 24h: ' + ', '.join(f'{label}={sum(bool(p.get(field)) and p[field] >= since for p in prs)}' for label, field in [('opened', 'created_at'), ('merged', 'merged_at'), ('closed', 'closed_at')]) + f", main commits={len(g.get('commits', []))}")
    for p in prs:
        if p.get('merged_at') and p['merged_at'] >= since:
            lines.append(f"  #{p['number']} {p.get('title') or 'title unavailable'} merged in {duration(p['time_to_merge_seconds'])}")
    lines.append('Merge queue: ' + ', '.join(f"#{x['pullRequest']['number']}:{x['state']}" for x in g.get('merge_queue', [])))
    for r in g.get('merge_group_runs', []):
        if r['conclusion'] in ('failure', 'cancelled', 'timed_out'):
            lines.append(f"  group {r['id']} {r['conclusion']} {r['url']}")
    if lanes := s.get('lane_log'):
        lines.append(f"Lane log: {lanes['occupied']}/{lanes['capacity']} occupied (known)")
        for lane in lanes['lanes']:
            assignment = f" {lane['ref']} (launch {lane['launch_id']})" if lane.get('launch_id') else ''
            lines.append(f"  {lane['slot']}: {lane['phase']}{assignment}")
    else:
        for b in s.get('inventory', {}).get('builders', []):
            lines.append(f"  {b['task'] or '-'} {b['terminal']} {b['model'] or 'UNKNOWN MODEL'} {','.join(b['flags']) or b['state']}")
    lines.extend('  ' + report['reason'] for report in s.get('lane_quota_mismatches', {}).values())
    for path in s.get('inventory', {}).get('stray_worktrees', []):
        label = 'Expected scratch worktree: ' if path in s['inventory'].get('expected_worktrees', []) else 'Stray worktree: '
        lines.append(label + path)
    q = s.get('quota', {})
    lines.append(f"Quota: {q.get('provider', '?')} {q.get('reason', 'unknown')} {q.get('windows', [])}")
    d = s.get('disk', {})
    lines.append(f"Disk: {d.get('free_gb', '?')} GB free; reserve {d.get('min_free_gb', '?')} GB")
    usage = s.get('github_usage')
    if usage is not None:
        lines.append('GitHub consumers, last hour (60s buckets)' +
                     (' [bounded history truncated]' if usage.get('truncated') else '') + ':')
        for row in usage['consumers']:
            target = f" PR #{row['pr']}" if row.get('pr') else ''
            target += f" {row['ref']}" if row.get('ref') else ''
            lines.append(f"  {row['kind']} pid={row['pid']}{target} identity={row.get('identity', 'unknown')}: REST charged={row['rest']} 304={row.get('not_modified', 0)} GraphQL={row['graphql']}")
    lines.extend('ERROR: ' + x for x in s['errors'])
    return '\n'.join(lines)
