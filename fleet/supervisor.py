"""Per-project observation and snapshot publishing."""
import hashlib
import json
import os
import signal
import time
import urllib.request
from . import github_idle, orphan_prs, snapshot, stall_notices, state
from .config import require_observation_hooks


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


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


def cycle(c, *, deployment=None, github_scheduler=None, push_status=False, notify_orphan_prs=False):
    previous_snapshot = state.read(c, 'snapshot', {})
    collection_started = time.time()
    s = snapshot.collect(c, github_scheduler=github_scheduler, lane_projection=True)
    _collection_timing(c, s, previous_snapshot, collection_started)
    if deployment is not None:
        s['deployment'] = deployment
    state.write(c, 'snapshot', s)
    report = {'pending': 0, 'delivery_failures': [], 'delivery_enabled': False, 'lane_log': s['lane_log']}
    try:
        report['delivery_failures'].extend(stall_notices.notify(c, s))
    except (OSError, ValueError):
        report['delivery_failures'].append('stall notice state unavailable')
    if notify_orphan_prs and s.get('orphan_prs'):
        try:
            report['delivery_failures'].extend(orphan_prs.notify(c, s['github']['repo_id'], s['orphan_prs']))
        except (OSError, ValueError):
            report['delivery_failures'].append('orphan PR notice state unavailable')
    if push_status:
        try:
            _push_logged(c, s)
        except Exception:
            # Preserve the local snapshot; do not expose URL, token or transport details.
            report['delivery_failures'].append('snapshot push unavailable')
    if c.get('_github_debug'):
        report['github_requests'] = s.get('github_requests', {})
    return s, report


def serve(c, *, once=False, deployment, push_status=False, notify_orphan_prs=False):
    require_observation_hooks(c)
    stopping = False
    def stop(*_):
        nonlocal stopping
        stopping = True
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    with state.lock(c, 'supervisor'):
        github_scheduler = None if once else github_idle.Scheduler(c['interval_seconds'])
        while not stopping:
            _, report = cycle(c, deployment=deployment, github_scheduler=github_scheduler,
                              push_status=push_status, notify_orphan_prs=notify_orphan_prs)
            print(json.dumps(report), flush=True)
            if once:
                break
            end = time.monotonic() + c['interval_seconds']
            while not stopping and time.monotonic() < end:
                time.sleep(min(1, max(0, end - time.monotonic())))
