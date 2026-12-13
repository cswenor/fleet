"""Account-pool capacity by quota window; strip identities before persistence."""
import hashlib
import os
from pathlib import Path
import re
import stat
import sys
import time

from . import state
from .commands import CommandError, json_run, run


_BACKOFF = (60, 120, 240, 480, 600)
_CACHE_MISSING = object()
# Only fixed, identity-free labels may cross the persistence boundary.
_PUBLIC_WINDOWS = frozenset({
    '1h', '5h', '7d', '30d', 'hourly', 'daily', 'weekly', 'monthly',
    'session', 'five_hour', 'seven_day', 'primary', 'secondary',
})


def _cache_name(provider):
    # Keep ordinary names readable; the disjoint prefix and lowercase digest
    # preserve exact provider identity on case-insensitive filesystems too.
    if re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,63}', provider):
        return f'quota-{provider}'
    return 'quota-hash.' + hashlib.sha256(os.fsencode(provider)).hexdigest()


def _public_window(value):
    return isinstance(value, str) and (
        value in _PUBLIC_WINDOWS or re.fullmatch(r'window-[1-9][0-9]*', value))


def _in_range(value, low, high):
    return type(value) in (int, float) and low <= value <= high


def _result(config, sample=None, *, unavailable=None, command_failed=False):
    provider, reserve = config['provider'], config['reserve_percent']
    windows = sample['windows'] if sample else []
    allowed = bool(windows) and all(w['remaining_percent'] > reserve for w in windows)
    reason = (('capacity available' if allowed else 'quota reserve reached') if windows
              else f'{provider} usage {unavailable or "unavailable or stale"}')
    result = {'provider': provider, 'reserve_percent': reserve, 'windows': windows,
              'known': bool(windows), 'may_start': allowed, 'reason': reason}
    if command_failed:
        result['error'] = 'OMP usage command failed'
    return result


def collect(c):
    """Share observations, not the project's reserve/admission decision."""
    config = {**c['quota'], 'provider': c['builder']['resolved_model'].split('/')[0]}
    provider = config['provider']
    shared = {'_state': Path(c['_state']).with_name('_shared')}
    name = _cache_name(provider)
    try:
        if scope := config.get('cache_scope'):
            shared['_state'] = state.directory(shared) / ('pool-' + scope.lower())
        # A concurrent reader must not admit on capacity being refreshed.
        with state.lock(shared, name, track_holder=False):
            return _collect_locked(c['root'], config, shared, name)
    except (OSError, ValueError, RecursionError):
        return _result(config, unavailable='cache unavailable (busy or invalid)')


def _read_cache(shared, name):
    path = state.directory(shared) / (name + '.json')
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return _CACHE_MISSING
    if metadata.st_uid != os.getuid() or metadata.st_mode != (stat.S_IFREG | 0o600):
        raise ValueError('unsafe quota cache file')
    return state.read(shared, name)


def _failure_count(record):
    count = record.get('failures')
    if type(count) is not int or not 1 <= count <= len(_BACKOFF):
        raise ValueError('invalid quota failure count')
    return count


def _backed_off(retry, now):
    return bool(retry and 0 <= now - retry['checked_at'] < _BACKOFF[retry['failures'] - 1])


def _cache_state(record, now, max_age, refresh):
    """Return a reusable observation, retry metadata, and the admission cooldown."""
    if record is _CACHE_MISSING:
        return None, 0, None, False
    if not isinstance(record, dict) or not _in_range(record.get('checked_at'), 0, sys.float_info.max):
        raise ValueError('invalid quota cache timestamp')
    elapsed = now - record['checked_at']
    stale_retry = record.get('stale_retry')
    if 'stale_retry' in record:
        if (not isinstance(stale_retry, dict)
                or stale_retry.keys() != {'checked_at', 'failures', 'max_age'}
                or not _in_range(stale_retry['checked_at'], 0, record['checked_at'])
                or not _in_range(stale_retry['max_age'], 0, sys.float_info.max)
                or stale_retry['max_age'] == 0):
            raise ValueError('invalid stale quota retry')
        _failure_count(stale_retry)
    fields = record.keys() - {'stale_retry'}
    if fields in ({'checked_at', 'failures'}, {'checked_at', 'failures', 'command_failed'}):
        if 'command_failed' in record and record['command_failed'] is not True:
            raise ValueError('invalid quota command failure')
        failures = _failure_count(record)
        if elapsed < 0:
            return None, 0, None, False
        return None, failures, stale_retry, _backed_off(record, now)
    if (fields != {'checked_at', 'fetched_at', 'windows'}
            or not _in_range(record['fetched_at'], 0, record['checked_at'])
            or not isinstance(record['windows'], list) or not record['windows']):
        raise ValueError('invalid quota cache observation')
    for window in record['windows']:
        if (not isinstance(window, dict)
                or window.keys() != {'window', 'accounts', 'remaining_percent'}
                or not _public_window(window['window'])
                or type(window['accounts']) is not int or window['accounts'] < 1
                or not _in_range(window['remaining_percent'], 0, 100)):
            raise ValueError('invalid quota cache window')
    if elapsed < 0:
        return None, 0, None, False
    if now - record['fetched_at'] <= max_age:
        return (record if elapsed < refresh else None), 0, stale_retry, False
    return None, 0, stale_retry, _backed_off(stale_retry, now)


def _collect_locked(root, config, shared, name):
    max_age = config['max_age_seconds']
    refresh = min(config.get('refresh_seconds', 180), max_age)
    record = _read_cache(shared, name)
    now = time.time()
    cached, failures, stale_retry, backed_off = _cache_state(record, now, max_age, refresh)
    if cached:
        return _result(config, cached)
    if backed_off:
        return _result(config, unavailable='refresh backed off',
                       command_failed=record.get('command_failed', False))

    # Replace old passing evidence before invoking omp, even if killed mid-refresh.
    failure = {'checked_at': now, 'failures': min(failures + 1, len(_BACKOFF))}
    if stale_retry:
        failure['stale_retry'] = stale_retry
    state.write(shared, name, failure)
    provider = config['provider']
    command = ['omp', 'usage', '--json', '--provider', provider]
    sample = None
    try:
        data = json_run(command, root)
        now = time.time()
        sample = _sample(data, provider, now)
        if sample and now - sample['fetched_at'] > max_age and not _backed_off(stale_retry, now):
            sample = None
            # One recovery attempt only for stale omp reports, never for errors/429s.
            run(['omp', 'usage', 'invalidate', '--provider', provider], root)
            data = json_run(command, root)
            now = time.time()
            sample = _sample(data, provider, now)
    except (CommandError, UnicodeError, RecursionError):
        failure['command_failed'] = True
        now = time.time()
    if stale_retry and stale_retry['checked_at'] > now:
        stale_retry = None
        failure.pop('stale_retry')
    if sample:
        age = now - sample['fetched_at']
        stale = age > max_age
        old_stale_limit = stale_retry['max_age'] if stale_retry else max_age
        if stale and not _backed_off(stale_retry, now):
            stale_failures = stale_retry['failures'] if stale_retry else 0
            sample['stale_retry'] = {'checked_at': now,
                                     'failures': min(stale_failures + 1, len(_BACKOFF)),
                                     'max_age': min(max_age, old_stale_limit)}
        elif stale_retry and age > old_stale_limit:
            # A looser caller can refresh the observation without lifting the
            # stricter caller's retry deadline.
            sample['stale_retry'] = stale_retry
        state.write(shared, name, sample)
        return _result(config, None if stale else sample)
    failure['checked_at'] = now
    state.write(shared, name, failure)
    return _result(config, command_failed=failure.get('command_failed', False))


def bound_provider(c, builder, launches):
    """Return only the provider of an exact current launch, never a pane label."""
    record = launches.get(builder.get('path'), {})
    if (record.get('terminal') != builder.get('terminal')
            or not builder.get('incarnation_id')
            or record.get('terminal_incarnation_id') != builder['incarnation_id']
            or record.get('ref') != builder.get('task')):
        return None
    model = record.get('resolved_model')
    if not model and not record.get('model_source'):
        progress = builder.get('progress') or {}
        if record.get('id') and progress.get('launch_id') == record['id']:
            model = progress.get('expected_model')
        model = model or c['builder']['resolved_model']
    return model.split('/')[0] if isinstance(model, str) and '/' in model else None


def mismatched_provider(expected, model):
    if expected and isinstance(model, str):
        observed, _, name = model.partition('/')
        if observed and name and observed != expected:
            return observed
    return None


def _sample(data, provider, now):
    """Project provider data to aggregate windows and the oldest source timestamp."""
    if not isinstance(data, dict) or data.get('error') or not isinstance(data.get('reports'), list):
        return None
    pools = {}
    oldest = now
    for report in data['reports']:
        if not isinstance(report, dict):
            return None
        if report.get('provider') != provider:
            continue
        fetched, limits = report.get('fetchedAt'), report.get('limits')
        if (report.get('error') or not isinstance(limits, list) or not limits
                or not _in_range(fetched, 0, now * 1000)):
            return None
        oldest = min(oldest, fetched / 1000)
        for limit in limits:
            if not isinstance(limit, dict):
                return None
            scope = limit.get('scope', {})
            if not isinstance(scope, dict):
                return None
            if scope.get('tier'):
                continue
            window, amount = limit.get('window', {}), limit.get('amount', {})
            if not isinstance(window, dict) or not isinstance(amount, dict):
                return None
            key = window.get('id') or limit.get('id')
            remaining = amount.get('remainingFraction')
            if remaining is None:
                available, total = amount.get('remaining'), amount.get('limit')
                if (_in_range(total, 0, sys.float_info.max) and total > 0
                        and _in_range(available, 0, total)):
                    remaining = available / total
            if not isinstance(key, str) or not key or not _in_range(remaining, 0, 1):
                return None
            pools.setdefault(key, []).append(remaining * 100)
    if not pools:
        return None
    windows = []
    anonymous = 0
    for key, values in sorted(pools.items()):
        if key not in _PUBLIC_WINDOWS:
            anonymous += 1
            key = f'window-{anonymous}'
        windows.append({'window': key, 'accounts': len(values),
                        'remaining_percent': round(sum(values) / len(values), 2)})
    return {'checked_at': now, 'fetched_at': oldest, 'windows': windows}


def evaluate(data, config, now):
    sample = _sample(data, config['provider'], now)
    if sample and now - sample['fetched_at'] > config['max_age_seconds']:
        sample = None
    return _result(config, sample)
