"""Blocking process for async shell completion; no model-turn polling."""
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
import time
import uuid
from . import github, github_api, github_usage, groups, snapshot, state
from .commands import CommandError, gh


def _initial_view(current, number):
    runs = current['merge_group_runs']
    pr = next((p for p in current['prs'] if p['number'] == number), {})

    def superseded(run):
        if number not in run.get('prs', []):
            return False
        member_head = run.get('member_heads', {}).get(str(number))
        if member_head and pr.get('head') and member_head != pr['head']:
            return True
        return any(other.get('membership_complete') and number in other.get('prs', [])
                   and groups.newer_group(other, run) for other in runs)

    return {**current, 'merge_group_runs': [r for r in runs if not superseded(r)]}


def _initial_events(current, number):
    return [e for e in github.events({}, _initial_view(current, number)) if e.get('pr') == number]


def _repo_id(c):
    metadata = gh(c, 'api', f'https://api.github.com/repos/{c["repo"]}')
    if c.get('_external_github_read'):
        return github.require_named_repo_id(metadata, c['repo'])
    repo_id = metadata.get('id') if isinstance(metadata, dict) else None
    if type(repo_id) is not int or repo_id < 1:
        raise CommandError('GitHub repository ID unavailable')
    return repo_id


def _watch_state(c, number, repo_id):
    repo = c['repo']
    repo_key = sha256(json.dumps([repo, repo_id]).encode()).hexdigest()
    return {'repo': repo, '_state': str(state.directory(c) / 'watch-pr' / repo_key / str(number))}


def live_watch(c, repo_id, number):
    """Only a live holder for the verified repository counts, not stale receipts."""
    path = Path(_watch_state(c, number, repo_id)['_state']) / 'active.lock'
    try:
        with state.open_regular_read(path) as lease:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True  # Held or unavailable; absence of coverage is not established.
    return False


def _receipt(c, caller, number, initial, include_seen=False, record_only=False):
    if not caller:
        return initial
    key = json.dumps([caller, c['repo'], number])
    keys = [e['key'] for e in initial]
    with state.lock(c, 'watch-pr'):
        receipts = state.read(c, 'watch-pr', {})
        seen = receipts.get(key, [])
        unseen = [e for e in initial if include_seen or e['key'] not in seen]
        if unseen or record_only:
            receipts[key] = keys
            state.write(c, 'watch-pr', receipts)
    return unseen


def _check_baseline(c, caller, number, pr):
    """Retain check observations across bounded watch invocations, not cold starts."""
    if not caller:
        return None
    key = json.dumps([caller, c['repo'], number])
    now = time.time()
    with state.lock(c, 'watch-pr-checks'):
        saved = state.read(c, 'watch-pr-checks', {})
        saved = {k: v for k, v in saved.items()
                 if 0 <= now - v['observed_at'] < 86400}
        previous = saved.pop(key, None)
        if pr.get('state') == 'open':
            saved[key] = {'observed_at': now, 'head': pr['head'],
                          'checks': pr.get('checks', [])}
        saved = dict(sorted(saved.items(), key=lambda item: item[1]['observed_at'])[-128:])
        state.write(c, 'watch-pr-checks', saved)
    if previous is None or previous['head'] != pr.get('head'):
        return None
    return {**pr, 'checks': previous['checks']}


def _claim(c, caller, number):
    key = json.dumps([c['repo'], number, caller])
    generation = uuid.uuid4().hex
    with state.lock(c, 'watch-pr-owners', wait_seconds=5):
        owners = state.read(c, 'watch-pr-owners', {})
        owners[key] = generation
        state.write(c, 'watch-pr-owners', owners)
    return key, generation


def _release(c, key, generation):
    try:
        with state.lock(c, 'watch-pr-owners', wait_seconds=0):
            owners = state.read(c, 'watch-pr-owners', {})
            if owners.get(key) != generation:
                return False
            del owners[key]
            state.write(c, 'watch-pr-owners', owners)
            return True
    except ValueError as error:
        if not isinstance(error.__cause__, BlockingIOError):
            raise
        # The receipt is atomically replaced. Check it without waiting; the next
        # claim replaces any generation we couldn't clean up.
        return _owns(c, key, generation)


def _owns(c, key, generation):
    return state.read(c, 'watch-pr-owners', {}).get(key) == generation


def _shared_snapshot(c, number, repo_id):
    try:
        saved, info = snapshot.shared(c, repo_id=repo_id)
        if saved is None or info['source'] != 'fresh':
            return None, info['source'], saved.get('github_budget') if saved else None
        current = saved.get('github')
        if not isinstance(current, dict) or not isinstance(current.get('prs'), list):
            return None, 'unavailable', saved.get('github_budget')
        if not any(p.get('number') == number for p in current['prs']):
            return None, 'pr_absent', saved.get('github_budget')
        if not isinstance(current.get('merge_group_runs'), list):
            current = {**current, 'merge_group_runs': []}
        # Missing group membership must not hide fresh queue or terminal state.
        # Defer only failures whose supersession is still unproven this cycle.
        runs = _initial_view(current, number)['merge_group_runs']
        current = {**current, 'merge_group_runs': [
            r for r in runs if not (
                number in r.get('prs', []) and
                r.get('conclusion') in ('failure', 'cancelled', 'timed_out', 'action_required') and
                any(not other.get('membership_complete') and groups.newer_group(other, r)
                    for other in runs))]}
        return current, 'fresh', saved.get('github_budget')
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None, 'unavailable', None


def _queue_progress(current, number):
    if current.get('merge_queue_unknown'):
        return None
    entry = next((e for e in current.get('merge_queue', [])
                  if e.get('pullRequest', {}).get('number') == number), None)
    if entry is None or entry.get('progress_unknown'):
        return None
    return {k: entry.get(k) for k in ('position', 'state', 'headCommit', 'runs')}


def _queue_events(before, after, number):
    old = _queue_progress(before, number)
    progress = _queue_progress(after, number)
    pr = next((p for p in after['prs'] if p['number'] == number), {})
    if old is None or progress is None or old == progress or pr.get('state') != 'open':
        return []
    evidence = json.dumps(progress, sort_keys=True)
    return [{'key': f'pr:{number}:queue_progress:{evidence}', 'pr': number,
             'subject': f'PR #{number} merge_queue progress',
             'branch': pr.get('branch'), 'body': pr.get('url', '') + '\n' + evidence}]


def watch(c, number, timeout=14400, interval=60, terminal=None, include_seen=False, *, repo=None):
    if repo is not None:
        repo = github.external_repo(c, repo)
        if repo != c['repo']:
            if os.environ.get('GH_HOST', 'github.com') not in ('github.com', 'api.github.com'):
                raise ValueError('external watch-pr requires GitHub.com')
            c = {**c, 'repo': repo, '_external_github_read': True, '_github_project_repo': c['repo']}
    deadline = time.monotonic() + timeout
    caller = os.environ.get('ORCA_TERMINAL_HANDLE') or terminal
    # Claim before usage accounting or GitHub I/O so a slow watch cannot reclaim ownership.
    owners = _watch_state(c, number, None)
    key, generation = _claim(owners, caller, number)
    error = None
    try:
        github_usage.record()
        result = _watch_repo(c, number, timeout, interval, caller, include_seen, owners,
                             key, generation, deadline)
    except github_api.CollectionDeadlineExpired:
        # Session construction and entry can authenticate before the metadata read.
        result = {'pr': number, 'event': 'timeout', 'seconds': timeout}
    except (ValueError, OSError, CommandError) as exc:
        # These are the errors the CLI reports as re-armable watch outcomes.
        error = exc
    finally:
        owned = _release(owners, key, generation)
    if error is not None:
        if owned:
            raise error
    elif owned or 'events' in result:
        # Event results were committed while holding the ownership lock.
        return result
    return {'pr': number, 'event': 'superseded'}


def _watch_repo(c, number, timeout, interval, caller, include_seen, owners, key, generation, deadline):
    expired = {'pr': number, 'event': 'timeout', 'seconds': timeout}
    with github_api.Session(c, deadline=deadline if timeout else None) as session:
        # Metadata is a one-time read even in stock mode. Configured App
        # credentials must never silently fall back to stock.
        session.require_app = bool(c.get('github', {}).get('read_auth'))
        try:
            repo_id = _repo_id(c)
        except github_api.CollectionDeadlineExpired:
            return expired
        except CommandError as error:
            if timeout and time.monotonic() >= deadline:
                return expired
            if isinstance(error, github_api.BudgetLow):
                return {'pr': number, 'event': 'github_budget_deferred', 'until': error.reset}
            if error.code == 'app_read_unavailable':
                return {'pr': number, 'event': 'snapshot_unavailable', 'reason': 'repo_identity_unavailable'}
            raise
        if timeout and time.monotonic() >= deadline:
            return expired
        if not c.get('_external_github_read'):
            session.require_app = True
        pr_state = _watch_state(c, number, repo_id)
        # Shared holders let successor invocations start without waiting for the
        # superseded process. The kernel drops coverage even after a hard exit.
        with (state.directory(pr_state) / 'active.lock').open('a') as lease:
            fcntl.flock(lease, fcntl.LOCK_SH)
            return _watch(c, number, timeout, interval, caller, include_seen, pr_state, owners,
                          key, generation, deadline, session, repo_id)


def _snapshot_unavailable(number, source):
    result = {'pr': number, 'event': 'snapshot_unavailable', 'reason': source}
    if source == 'repo_id_missing':
        result['hint'] = 'supervisor snapshot predates repo-ID binding; restart the project supervisor'
    return result


def _watch(c, number, timeout, interval, caller, include_seen, pr_state, owners, key, generation,
           deadline, session, repo_id):
    before = None
    previous_progress = None
    unknown = []
    churn = {}
    first = True
    superseded = {'pr': number, 'event': 'superseded'}
    delay = interval
    evidence_deadline = None
    waiting_snapshot = False
    external = c.get('_external_github_read', False)
    while first or time.monotonic() < deadline:
        first = False
        if not _owns(owners, key, generation):
            return superseded
        started = dict(session.stats)
        after, source, budget = ((None, 'external_repo', None) if external else
                                 _shared_snapshot(c, number, repo_id))
        deferred = None
        unavailable = False
        waiting_snapshot = after is None
        direct = after is None
        if direct:
            # Stock direct collection is permitted only for an explicit external target
            # without a configured App. App errors never switch credential pools.
            if external or session.auth.get('kind') == 'app_installation':
                try:
                    session.check_deadline()
                    after = github.collect(c, number, expected_repo_id=repo_id, include_carrier=False)
                    waiting_snapshot = False
                except github_api.CollectionDeadlineExpired:
                    waiting_snapshot = False
                    break
                except github_api.BudgetLow as error:
                    deferred = error.reset
                    waiting_snapshot = False
                except CommandError as error:
                    if timeout and time.monotonic() >= deadline:
                        waiting_snapshot = False
                        break
                    if error.code != 'app_read_unavailable':
                        raise
                    if external:
                        source = 'repo_identity_unavailable'
                        unavailable = True
            if waiting_snapshot and not external:
                _, info = snapshot.shared(c, repo_id=repo_id)
                if evidence_deadline is None:
                    period = info.get('period_seconds', c.get('interval_seconds', 60))
                    evidence_deadline = time.monotonic() + 3 * period + 15
                if info.get('unavailable') or time.monotonic() > evidence_deadline:
                    unavailable = True
                delay = min(interval, 15)
        if after is not None:
            evidence_deadline = None
        if c.get('_github_debug'):
            print(json.dumps({'github_poll': {key: value - started.get(key, 0)
                                              for key, value in session.stats.items()},
                              'snapshot': source, 'snapshot_budget': budget,
                              'snapshot_timing': None if external else snapshot.shared(c, repo_id=repo_id)[1],
                              'blocked_until': deferred or session.blocked_until}), file=sys.stderr, flush=True)
        # Serialize the ownership check and event/receipt commit with registration.
        # A replacement may have started while collect was in flight.
        with state.lock(owners, 'watch-pr-owners', wait_seconds=5):
            if not _owns(owners, key, generation):
                return superseded
            if unavailable:
                return _snapshot_unavailable(number, source)
            # Admit a direct result before touching baseline or receipt state.
            # Once admitted, finish publication even if local writes cross the deadline.
            if direct and (after is not None or deferred is not None) and timeout and time.monotonic() >= deadline:
                break
            if deferred is not None:
                return {'pr': number, 'event': 'github_budget_deferred', 'until': deferred}
            if after is not None:
                if after.get('unavailable', []) != unknown:
                    unknown = after.get('unavailable', [])
                    if unknown:
                        print(json.dumps({'pr': number, 'github_unknown': unknown}),
                              file=sys.stderr, flush=True)
                pr = next((p for p in after['prs'] if p['number'] == number), {})
                churn = {'churn': pr['churn']} if 'churn' in pr else {}
                baseline = _check_baseline(pr_state, caller, number, pr)
                if pr.get('state') in ('merged', 'closed'):
                    events = (_initial_events(after, number) if before is None else
                              [e for e in github.events(before, after) if e.get('pr') == number])
                    _receipt(pr_state, caller, number, _initial_events(after, number), record_only=True)
                    return {'pr': number, 'event': pr['state'], 'events': events, **churn}
                if before is None:
                    initial = _receipt(pr_state, caller, number, _initial_events(after, number), include_seen)
                    checks = ([e for e in github.events(
                        {'prs': [baseline]}, after, aggregate_checks=True)
                        if e.get('pr') == number and ':checks:' in e['key']]
                        if baseline is not None else [])
                    if initial or checks:
                        return {'pr': number, 'events': initial + checks, **churn}
                else:
                    changes = [e for e in github.events(
                        before, after, aggregate_checks=True, compare_carrier_display=False)
                        if e.get('pr') == number]
                    changes += _queue_events(before, after, number)
                    if changes:
                        _receipt(pr_state, caller, number, _initial_events(after, number), record_only=True)
                        return {'pr': number, 'events': changes, **churn}
                # Report observed PR events before deferring the incomplete group lookup.
                if direct:
                    reset = next((r['membership_budget_reset'] for r in after['merge_group_runs']
                                  if 'membership_budget_reset' in r), None)
                    if reset is not None:
                        return {'pr': number, 'event': 'github_budget_deferred', 'until': reset}
                # Ignore rolling collection windows and unrelated repository
                # activity; retain all selected-PR progress, even non-waking updates.
                progress = (pr, [r for r in after['merge_group_runs'] if number in r.get('prs', [])],
                            after.get('unavailable', []))
                if previous_progress == progress and pr.get('auto_merge') is not None:
                    delay = min(delay * 2, max(interval, 300))
                else:
                    delay = interval
                previous_progress = progress
                before = after
        # A GitHub read may be backed off, but a new local snapshot can arrive meanwhile.
        remaining = max(0, deadline - time.monotonic())
        if remaining:
            time.sleep(min(delay, remaining))
    with state.lock(owners, 'watch-pr-owners', wait_seconds=5):
        if not _owns(owners, key, generation):
            return superseded
        if waiting_snapshot:
            return _snapshot_unavailable(number, source)
        result = {'pr': number, 'event': 'timeout', 'seconds': timeout, **churn}
        if unknown:
            result['github_unknown'] = unknown
        return result
