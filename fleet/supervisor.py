"""Per-project observation and legacy delivery."""
import hashlib
import json
import os
import re
import signal
import time
import urllib.request
from . import dispatcher, github_idle, snapshot, state
from .commands import orca, run, CommandError
from .config import URGENT_EVENTS


_RETIRED_RELAY = re.compile(
    r'^(?:pr:|group:|github-budget:|pr_churn:|pr_stuck:|missing_ready:|park-reconciliation:|'
    r'main:|error:|github-unknown:|quota:|quota-provider:|disk:|lane_free:|health:)')


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def event_signature(event):
    content = [event['subject'], event['body'], event.get('branch')]
    if event.get('type', 'status') != 'status':
        content.append(event['type'])
    return digest(content)


def _turn_limit_reports(c, s, ledger):
    """Keep one queued notice per launch."""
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


def _worktree_notices(s):
    result = []
    def add(key, subject, body):
        result.append({'key': key, 'subject': subject, 'body': body, 'branch': None})
    for path in s.get('inventory', {}).get('stray_worktrees', []):
        if path in s['inventory'].get('expected_worktrees', []):
            add('expected:' + path, 'expected scratch worktree: ' + path, path)
        else:
            add('stray:' + path, 'Stray project worktree', path)
    return result


def urgent_event(c, event):
    """Urgency is a wake advisory, never sender authentication or authority."""
    key = event['key']
    kind = None
    if key.startswith('stray:'):
        kind = 'stray_worktree'
    elif key.startswith('builder_turn_limit:'):
        kind = 'builder_turn_limit'
    if kind in c.get('urgent', {}).get('events', URGENT_EVENTS):
        # Native Orca has no urgent type; question permits ordinary terminal senders.
        return {**event, 'type': 'question', 'subject': '[urgent] ' + event['subject']}
    return event


def enqueue(c, event, recipient):
    prefix = 'DRILL ' if c.get('_drill_usage_file') else ''
    # Explicit sender permits a systemd process. Never inject terminal input.
    target_run = (recipient[4:] if event['key'].startswith('main:') and recipient.startswith('run:')
                  else c['coordinator']['run'])
    args = ('--from', c['coordinator']['terminal'], '--to', recipient, '--run', target_run,
            '--type', event.get('type', 'status'), '--subject', prefix + event['subject'],
            '--body', prefix + f"[fleet {c['repo']}] {event['body']}")
    return orca(c, 'orchestration', 'send', *args)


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
    # Paths and process identity are private to the supervisor host.
    if 'deployment' in s:
        s = {key: value for key, value in s.items() if key != 'deployment'}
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


def cycle(c, deliver=True, *, deployment=None, github_scheduler=None, push_status=False):
    logged = c.get('lane_log') == 'log'
    if logged and deliver:
        raise ValueError('disposable log-mode serve requires --no-deliver')
    previous_snapshot = state.read(c, 'snapshot', {})
    collection_started = time.time()
    if logged:
        s = snapshot.collect(c, github_scheduler=github_scheduler, lane_projection=True)
        # Never read or advance the legacy delivery ledger in log mode.
        lanes = s['lane_log']
        _collection_timing(c, s, previous_snapshot, collection_started)
        if deployment is not None:
            s['deployment'] = deployment
        state.write(c, 'snapshot', s)
        report = {'pending': 0, 'delivery_failures': [], 'delivery_enabled': False,
                  'lane_log': lanes}
        if push_status:
            try:
                _push_logged(c, s)
            except Exception:
                # As in legacy mode, preserve the local snapshot and redact push errors.
                report['delivery_failures'].append('snapshot push unavailable')
        if c.get('_github_debug'):
            report['github_requests'] = s.get('github_requests', {})
        return s, report
    s = (snapshot.collect(c, github_scheduler=github_scheduler)
         if github_scheduler is not None else snapshot.collect(c))
    ledger = state.read(c, 'supervisor', {'github': {}, 'pending': [], 'sent': {}, 'active_alerts': []})
    # Preserve known IDs from old sends for explicit needs-next, without resending.
    from .threads import _record_next_report
    for launch_id, notice in list(ledger.get('pending_receipts', {}).items()):
        try:
            _record_next_report(c, launch_id, notice)
        except ValueError:
            break
        del ledger['pending_receipts'][launch_id]
    pending = ledger['pending']
    # Retired mail (including the old PARK governor's quota keys) must not replay.
    pending[:] = [event for event in pending if not _RETIRED_RELAY.match(event['key'])]
    current_g = s.get('github')
    if current_g is not None:
        if (current_g.get('merge_group_unknown')
                and current_g.get('repo_id') == ledger['github'].get('repo_id')):
            # Keep same-repository failures when permissions go away, not history
            # from a different repository that used the slug.
            current_g['merge_group_runs'] = ledger['github'].get('merge_group_runs', [])
        ledger['github'] = current_g
    prior = ledger['active_alerts']
    # Old ledgers held only keys; migrate by reporting their current content once.
    prior = prior if isinstance(prior, dict) else {}
    next_active = {}
    for notice in _worktree_notices(s):
        event = urgent_event(c, notice)
        key = event['key']
        signature = event_signature(event)
        next_active[key] = signature
        if prior.get(key) != signature:
            # Content changes and recovery followed by recurrence receive a new identity.
            pending.append({**event, 'key': key + ':' + str(time.time_ns())})
    ledger['active_alerts'] = next_active
    pending.extend(_turn_limit_reports(c, s, ledger))
    _collection_timing(c, s, previous_snapshot, collection_started)
    if deployment is not None:
        s['deployment'] = deployment
    state.write(c, 'snapshot', s)
    state.write(c, 'supervisor', ledger)
    inventory = s.get('inventory')
    remaining = []
    failures = []
    protected = set()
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
        recipients = event.get('recipients', ['run:' + c['coordinator']['run']])
        for recipient in recipients:
            key = digest([event['key'], recipient])
            if key in ledger['sent']:
                continue
            if not deliver:
                continue
            try:
                outgoing = urgent_event(c, event) if event['key'].startswith('builder_turn_limit:') else event
                receipt = enqueue(c, outgoing, recipient)
                ledger['sent'][key] = {'at': time.time(), 'receipt': receipt}
                state.write(c, 'supervisor', ledger)
            except (CommandError, ValueError) as error:
                failures.append({'recipient': recipient,
                                 'code': error.code if isinstance(error, CommandError) else 'delivery_failed'})
        done = all(digest([event['key'], r]) in ledger['sent'] for r in recipients)
        if not done:
            remaining.append(event)
            protected.update(digest([event['key'], r]) for r in recipients)
        elif c['hooks'].get('event'):
            run(c['hooks']['event'], c['root'])
    ledger['pending'] = remaining
    # Pending events retain successful-recipient receipts through arbitrarily long outages.
    cutoff = time.time() - 7 * 86400
    ledger['sent'] = {k: v for k, v in ledger['sent'].items()
                      if k in protected or v['at'] > cutoff}
    try:
        ledger['push'] = push(c, s, ledger.get('push', {}))
    except Exception:
        # External endpoint availability never disables local supervision; redact URL/token/errors.
        failures.append('snapshot push unavailable')
    state.write(c, 'supervisor', ledger)
    report = {'pending': len(remaining), 'delivery_failures': failures, 'delivery_enabled': deliver}
    if c.get('_github_debug'):
        report['github_requests'] = s.get('github_requests', {})
    return s, report


def serve(c, deliver=True, once=False, *, deployment, push_status=False):
    stopping = False
    def stop(*_):
        nonlocal stopping
        stopping = True
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    with state.lock(c, 'supervisor'):
        github_scheduler = None if once else github_idle.Scheduler(c['interval_seconds'])
        while not stopping:
            _, report = cycle(c, deliver, deployment=deployment, github_scheduler=github_scheduler,
                              push_status=push_status)
            print(json.dumps(report), flush=True)
            if once:
                break
            end = time.monotonic() + c['interval_seconds']
            while not stopping and time.monotonic() < end:
                time.sleep(min(1, max(0, end - time.monotonic())))
