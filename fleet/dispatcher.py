"""Read-only Main-confirmed proposals and shared launch eligibility checks."""
import json
import os
import time
import re
from contextlib import nullcontext
from pathlib import Path
from . import config, governor, health, legacy_pad, quota, snapshot, state
from .commands import CommandError, json_run, run

PRIORITY = {'critical': 4, 'high': 3, 'medium': 2, 'low': 1}
# Strip presentation prefixes only; arbitrary prose before a ref is not ownership.
CARD_STATUS = re.compile(
    r'(?:open|ready|working|in-progress|blocked|done|completed|parked|cancelled)(?:\s*:\s*|\s+)',
    re.I)
CARD_DECORATION = re.compile(r'(?:[^\w]|[0-9]\ufe0f?\u20e3)*')


def _card_ref(text):
    pos = CARD_DECORATION.match(text).end()
    status = CARD_STATUS.match(text, pos)
    if status:
        pos = status.end()
    return health.REF.match(text, pos)


def pad(c, *args):
    return json_run(['pad', '--workspace', c['pad_workspace'], *args, '--format', 'json'], c['root'])


def fields(item):
    value = item.get('fields', {})
    return json.loads(value) if isinstance(value, str) else value


def status_policy(c):
    override = c.get('pad', {}).get('statuses')
    if override is not None:
        return config.validate_statuses(override)
    try:
        collections = pad(c, 'collection', 'list')
    except CommandError:
        return config.STATUS_DEFAULTS
    try:
        task_collection = next(row for row in collections if row['slug'] == 'tasks')
        schema = task_collection['schema']
        schema = json.loads(schema) if isinstance(schema, str) else schema
        status = next(f for f in schema['fields'] if f['key'] == 'status')
        options = status['options']
        policy = {'not_started': [status['default']],
                  'in_progress': ['in-progress'] if 'in-progress' in options else [],
                  'terminal': status['terminal_options']}
        config.validate_statuses(policy, allow_no_progress=True)
        if any(name not in options for names in policy.values() for name in names):
            raise ValueError('status category not in options')
        return policy
    except (KeyError, StopIteration, TypeError, ValueError) as e:
        raise ValueError('Pad task status schema invalid; configure pad.statuses explicitly') from e


def eligibility(c, item, statuses, *, continuing=False, cache=None):
    return _task_eligibility(c, item, statuses, continuing=continuing, cache=cache)[1]


def _task_eligibility(c, item, statuses, *, continuing=False, cache=None):
    status = fields(item).get('status')
    allowed = statuses['not_started'] + (statuses['in_progress'] if continuing else [])
    plan, reasons = _plan_eligibility(c, item, cache)
    if status not in allowed:
        reasons.insert(0, 'task status is not eligible: ' + str(status))
    return plan, reasons


def plan_reasons(c, item, cache=None):
    return _plan_eligibility(c, item, cache)[1]


def _plan_eligibility(c, item, cache):
    """Require the nearest PLAN, never skip an inactive nearer plan."""
    cache = {} if cache is None else cache
    seen = {item['ref']}
    for _ in range(20):
        parent = item.get('parent_ref')
        if not parent:
            return None, ['task ancestry has no PLAN']
        if parent in seen:
            return None, ['task ancestry cycle at ' + parent]
        seen.add(parent)
        try:
            if parent not in cache:
                cache[parent] = pad(c, 'item', 'show', parent)
            item = cache[parent]
            if item.get('ref') != parent:
                return None, ['task ancestry missing parent ' + parent]
            if parent.startswith('PLAN-'):
                return parent, ([] if fields(item).get('status') == 'active'
                                else ['nearest plan ' + parent + ' is not active'])
        except (CommandError, ValueError, TypeError, KeyError):
            return None, ['task ancestry unreadable parent ' + parent]
    return None, ['task ancestry exceeds 20 parent links']


def dependencies(c, ref, statuses=None):
    reasons = []
    try:
        edges = pad(c, 'item', 'deps', ref)
    except (CommandError, ValueError, TypeError):
        return ['dependency state unavailable']
    for edge in edges:
        if edge['link_type'] == 'blocks' and edge['target_ref'] == ref:
            if edge.get('source_status') not in (statuses or status_policy(c))['terminal']:
                reasons.append('blocked by ' + edge['source_ref'] + ' (' + str(edge.get('source_status', 'unknown')) + ')')
    return reasons


def unresolved(c, inventory):
    receipts = list(state.read(c, 'launches', {}).values())
    last = state.read(c, 'last-launch', {})
    if last:
        receipts.append(last)
    retirements = state.read(c, 'retirements', {})
    reconciled = state.read(c, 'reconciliations', {})
    pending = {}
    for receipt in receipts:
        path = receipt['worktree']['path']
        incarnation = receipt.get('terminal_incarnation_id')
        exited = bool(incarnation) and any(
            b['path'] == path and b['terminal'] == receipt['terminal']
            and b.get('incarnation_id') == incarnation and not health.active(b)
            for b in inventory.get('builders', []))
        retirement = retirements.get(path, {})
        retired = (bool(receipt.get('id')) and retirement.get('launch_id') == receipt['id']
                   and retirement.get('terminal') == receipt['terminal']
                   and bool(incarnation) and retirement.get('terminal_incarnation_id') == incarnation
                   and retirement.get('stage') in ('shell-verified', 'launch-attempted', 'launched'))
        reconciliation = reconciled.get(receipt.get('id'), {})
        acknowledged = (bool(receipt.get('id')) and reconciliation.get('slot') == path
                        and reconciliation.get('launch_id') == receipt['id'])
        if not (exited or retired or acknowledged):
            pending[(path, receipt.get('id'))] = receipt
    return list(pending.values())


def receipt_reasons(c, inventory, path, *, retiring=None):
    reasons = sorted({f"slot has unresolved launch receipt {r.get('id', 'unknown')} ({r['ref']})"
                      for r in unresolved(c, inventory) if r['worktree']['path'] == path and r != retiring})
    if pending := snapshot.pending_dispatches(c).get(path):
        reasons.append(snapshot.dispatch_reason(path, pending))
    return reasons


def reconcile(c, slot, launch_id, evidence, *, clear_fresh_plan=False):
    slot = str(Path(slot).expanduser().resolve())
    actor = os.environ.get('ORCA_TERMINAL_HANDLE')
    if actor != c['coordinator']['terminal']:
        raise ValueError('reconcile requires the configured Main terminal identity')
    if slot not in c['builder']['slots'] or not evidence.strip():
        raise ValueError('reconcile requires a configured slot and non-empty exit evidence')
    with state.lock(c, 'launcher', operation='reconcile'), (
        state.slot_lock(c, slot, wait_seconds=15, operation='reconcile') if clear_fresh_plan else nullcontext()
    ):
        if not clear_fresh_plan:
            if receipt := governor._orphan_reconcile(c, slot, launch_id, evidence, actor):
                return receipt
        inventory = health.collect(c)
        if inventory.get('errors') or any(b['path'] == slot and health.active(b) for b in inventory['builders']):
            raise ValueError('reconcile withheld: slot health is live, unknown or incomplete')
        launches = state.read(c, 'launches', {})
        receipts = list(launches.values()) + [state.read(c, 'last-launch', {})]
        pending = snapshot.pending_dispatches(c).get(slot)
        if (not any(r.get('id') == launch_id and r.get('worktree', {}).get('path') == slot for r in receipts)
                and not (pending and snapshot.dispatch_id(slot, pending) == launch_id)):
            raise ValueError('reconcile requires an exact recorded launch, unresolved dispatch, or orphan PARK ID and slot')
        receipt = {'slot': slot, 'launch_id': launch_id, 'at': time.time(),
                   'actor': actor, 'evidence': evidence.strip()}
        reconciled = state.read(c, 'reconciliations', {})
        prior = reconciled.get(launch_id, {})
        if prior.get('slot') == slot and 'abandoned_fresh_plan' in prior:
            receipt['abandoned_fresh_plan'] = prior['abandoned_fresh_plan']
        if clear_fresh_plan:
            current = launches.get(slot, {})
            plan = state.read(c, 'retirements', {}).get(slot, {})
            branch = plan.get('next_piece_branch')
            if (current.get('id') != launch_id or plan.get('launch_id') != launch_id
                    or plan.get('next_ref') != current.get('ref') or not branch):
                raise ValueError('reconcile --clear-fresh-plan requires the exact current fresh-piece plan')
            completion = plan.get('completion', {})
            if 'pad_workspace' in completion:
                legacy_pad.binding(c, completion)
                if launch_id not in state.read(c, 'parks', {}):
                    raise ValueError('reconcile --clear-fresh-plan requires a PARK record or a pre-upgrade plan without Pad identity')
            abandoned = receipt.get('abandoned_fresh_plan', {})
            if abandoned.get('branch') != branch:
                receipt['abandoned_fresh_plan'] = {
                    'branch': branch, 'at': receipt['at'], 'actor': actor, 'evidence': receipt['evidence'],
                }
        reconciled[launch_id] = receipt
        state.write(c, 'reconciliations', reconciled)
        if clear_fresh_plan:
            fd = os.open(state.directory(c), os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        return receipt


def carry(c, slot, launch_id, ref, evidence):
    """Main explicitly assigns a prerequisite to one existing launch attempt."""
    slot = str(Path(slot).expanduser().resolve())
    actor = os.environ.get('ORCA_TERMINAL_HANDLE')
    if actor != c['coordinator']['terminal']:
        raise ValueError('carry requires the configured Main terminal identity')
    if slot not in c['builder']['slots'] or not evidence.strip():
        raise ValueError('carry requires a configured slot and non-empty approval evidence')
    if not re.fullmatch(r'[A-Z]+-\d+', ref):
        raise ValueError('expected uppercase Pad reference')
    with state.lock(c, 'launcher', operation='carry'):
        launch = state.read(c, 'launches', {}).get(slot, {})
        if not launch_id or launch.get('id') != launch_id:
            raise ValueError('carry requires an exact current launch ID and slot')
        if launch['ref'] == ref:
            raise ValueError('cannot carry the primary ref')
        primary = state.read(c, 'threads-' + launch['ref'], {}).get(launch['ref'], {})
        inventory = health.collect(c)
        if (primary.get('attempts', {}).get(launch_id, {}).get('settled') is not False or
                launch not in unresolved(c, inventory)):
            raise ValueError('cannot carry on an unknown or settled launch primary thread; '
                             'for a completed investigation use fleet restart NEXT --slot SLOT '
                             '--finished-ref PRIMARY --no-pr-evidence TEXT')
        if inventory.get('errors') or not any(
                b['path'] == slot and b.get('terminal') == launch.get('terminal')
                and b.get('incarnation_id') == launch.get('terminal_incarnation_id')
                and bool(b.get('incarnation_id')) and b.get('connected') and health.active(b)
                for b in inventory.get('builders', [])):
            raise ValueError('carry requires positively identified live launch health')
        carries = state.read(c, 'carries', {})
        existing = carries.get(launch_id, {}).get(ref)
        claims = [claim for claim in assignments(c, inventory)
                  if claim != (ref, slot, 'carried launch receipt')]
        reasons = duplicate_reasons(ref, claims, slot)
        if reasons:
            raise ValueError('carry withheld: ' + '; '.join(reasons))
        if existing is not None:
            return existing
        receipt = {'ref': ref, 'slot': slot, 'launch_id': launch_id,
                   'actor': actor, 'at': time.time(), 'evidence': evidence.strip()}
        carries.setdefault(launch_id, {})[ref] = receipt
        state.write(c, 'carries', carries)
        return receipt


def slot_reasons(c, inventory, path):
    reasons = []
    trees = [w for w in inventory.get('worktrees', []) if w['path'] == path]
    builders = [b for b in inventory.get('builders', []) if b['path'] == path]
    if not Path(path).is_dir() or len(trees) != 1:
        reasons.append('slot must map to exactly one existing Orca worktree')
    if any(health.active(b) for b in builders):
        reasons.append('slot has a live or unconfirmed omp session; finish it first')
    shells = [b for b in builders if not health.active(b)]
    if len(shells) > 1:
        reasons.append('slot has multiple ready shells; refusing ambiguous terminal reuse')
    if not shells:
        reasons.append('slot has no verified ready shell')
    if any(not b.get('incarnation_id') for b in shells):
        reasons.append('slot shell incarnation is unknown')
    reasons.extend(receipt_reasons(c, inventory, path))
    return reasons


def assignments(c, inventory, *, retiring=None):
    """Actual Git beats cached Orca branches; retain comments and launch receipts."""
    claims = []
    # Only restart supplies a positively verified canonical launch. Branch-derived
    # task labels can already name NEXT while this exact OLD process is still live.
    if retiring is not None and (
            not retiring.get('id') or
            state.read(c, 'launches', {}).get(retiring.get('worktree', {}).get('path')) != retiring):
        retiring = None
    for w in inventory.get('worktrees', []):
        if w['path'] not in c['builder']['slots']:
            continue
        branch = run(['git', 'branch', '--show-current'], w['path']).strip()
        match = health.REF.match(branch)
        if match:
            claims.append((match[1].upper(), w['path'], 'branch'))
        card = w.get('comment') or ''
        match = _card_ref(card)
        if match:
            claims.append((match[1].upper(), w['path'], 'card (leading ref)'))
    for path, row in snapshot.pending_dispatches(c).items():
        claims.append((row['ref'], path, 'unresolved dispatch; reconcile'))
    carries = state.read(c, 'carries', {})
    for receipt in unresolved(c, inventory):
        if receipt != retiring:
            claims.append((receipt['ref'], receipt['worktree']['path'], 'unresolved launch receipt'))
        for ref, approval in ({} if receipt == retiring else carries.get(receipt.get('id'), {})).items():
            if (approval.get('launch_id') == receipt.get('id') and
                    approval.get('slot') == receipt['worktree']['path'] and
                    approval.get('ref') == ref):
                claims.append((ref, approval['slot'], 'carried launch receipt'))
    for b in inventory.get('builders', []):
        exact_retiring = (retiring is not None and
                          b.get('path') == retiring['worktree']['path'] and
                          b.get('worktree') == retiring['worktree']['id'] and
                          b.get('terminal') == retiring.get('terminal') and
                          bool(retiring.get('terminal_incarnation_id')) and
                          b.get('incarnation_id') == retiring['terminal_incarnation_id'])
        if health.active(b) and b.get('task') and not exact_retiring:
            claims.append((b['task'], b['path'], 'active builder'))
    return claims


def duplicate_reasons(ref, claims, slot=None):
    return sorted({f'{ref} already assigned to {path} ({source})'
                   for task, path, source in claims if task == ref
                   and (path != slot or source not in ('branch', 'card (leading ref)'))})


def check_launch(c, ref, inventory, slot, *, retiring=None, expected_plan=None):
    item = pad(c, 'item', 'show', ref)
    statuses = status_policy(c)
    plan, reasons = _task_eligibility(c, item, statuses, continuing=True)
    if expected_plan is not None and plan is not None and plan != expected_plan:
        raise ValueError(f'launch withheld: task reparented during launch; retry ({expected_plan} → {plan})')
    reasons.extend(dependencies(c, ref, statuses))
    if c.get('lane_log') != 'log':
        reasons.extend(duplicate_reasons(ref, assignments(c, inventory, retiring=retiring), slot))
        reasons.extend(receipt_reasons(c, inventory, slot, retiring=retiring))
    if reasons:
        raise ValueError('launch withheld: ' + '; '.join(reasons))
    return item


def _proposal_tasks(c):
    statuses = status_policy(c)
    tasks = pad(c, 'item', 'list', 'tasks', '--all', '--full', '--limit', '1000')
    if len(tasks) >= 1000:
        raise ValueError('Pad inventory may be truncated; refusing partial proposal')
    ancestors = {item['ref']: item for item in tasks}
    rows, plans = [], {}
    for item in tasks:
        ref, f = item['ref'], fields(item)
        plan, reasons = _task_eligibility(c, item, statuses, cache=ancestors)
        reasons.extend(dependencies(c, ref, statuses))
        if not reasons and c.get('lane_log') == 'log':
            plans[ref] = plan
        rows.append({'ref': ref, 'title': item['title'], 'priority': f.get('priority'),
                     'created_at': item['created_at'], 'not_before': f.get('not_before'), 'reasons': reasons})
    rows.sort(key=lambda r: (-PRIORITY.get(r['priority'], 0), r['created_at'], r['ref']))
    return rows, plans


def _proposal(rows, admission, slots):
    eligible = next((row for row in rows if not row['reasons']), None)
    free = next((slot for slot in slots if not slot['reasons']), None)
    proposal = {'ref': eligible['ref'], 'slot': free['path']} if eligible and free and admission['may_start'] else None
    return _proposal_result(rows, admission, slots, proposal)


def _proposal_result(rows, admission, slots, proposal=None):
    return {'mode': 'main-confirmed', 'proposal': proposal, 'admission': admission,
            'tasks': rows, 'slots': slots}


def _sample_proposal_pools(c, plans):
    builder = c['builder']
    default = builder['resolved_model']
    mappings = builder.get('plan_models', {})
    providers, pools = {}, {}
    for ref, plan in plans.items():
        mapped = mappings.get(plan)
        model = mapped['model'] if mapped else default
        provider = providers[ref] = model.split('/', 1)[0]
        if provider not in pools:
            effective = c if model == default else {
                **c, 'builder': {**builder, 'resolved_model': model}}
            pools[provider] = quota.collect(effective, with_timestamp=True)
    return providers, pools


def _log_proposal(c):
    from .launcher import log_proposal_preflight, log_proposal_lanes
    from .steering import _main_terminal

    _main_terminal(c, operation='log-mode next')
    # Pad inventory failures are command errors, not an ordinary lack of capacity.
    rows, plans = _proposal_tasks(c)
    try:
        log_proposal_preflight(c)
        providers, pools = _sample_proposal_pools(c, plans)
        folds, slots = log_proposal_lanes(c)
    except (ValueError, CommandError, OSError) as error:
        reason = str(error).removeprefix('launch withheld: ')
        slots = [{'path': path, 'reasons': [reason]} for path in c['builder']['slots']]
        return _proposal_result(rows, {'may_start': False, 'reasons': [reason]}, slots)

    claims = [(lane.ref, path, 'lane log') for path, lane in folds.items() if lane.phase != 'FREE']
    retired = {(lane.released_completion or {}).get('finished_ref') for lane in folds.values()}
    free = next((slot['path'] for slot in slots if not slot['reasons']), None)
    max_age = c['quota']['max_age_seconds']
    proposal = None
    blocked_by_quota = False
    passing_quota = False
    selected_at = None
    for row in rows:
        ref = row['ref']
        row['reasons'].extend(duplicate_reasons(ref, claims))
        if ref in retired:
            row['reasons'].append('select a different task after log-mode retirement')
        if row['reasons']:
            continue

        provider = providers[ref]
        sample = pools[provider]
        reason = sample.get('error')
        if not sample['may_start']:
            reason = reason or sample['reason']
        if not reason:
            # Decide freshness at selection, not before walking the candidate rows.
            now = time.time() if selected_at is None else selected_at
            if 0 <= now - sample['fetched_at'] <= max_age:
                if free is not None and proposal is None:
                    proposal = {'ref': ref, 'slot': free}
                    selected_at = now
                passing_quota = True
                continue
            reason = 'usage expired before proposal'
        blocked_by_quota = True
        row['reasons'].append(f'{provider}: {reason}')

    reasons = []
    if free is None:
        reasons.append('no verified vacant log-mode slot')
    if blocked_by_quota and not passing_quota:
        reasons.append('no eligible task has available provider quota')
    return _proposal_result(rows, {'may_start': not reasons, 'reasons': reasons}, slots, proposal)


def propose(c):
    if c.get('lane_log') == 'log':
        return _log_proposal(c)
    with state.lock(c, 'launcher', operation='next'):
        s = snapshot.collect(c)
        admission = snapshot.may_start(c, s)
        inventory = s.get('inventory', {})
        claims = assignments(c, inventory)
        rows, _ = _proposal_tasks(c)
        for row in rows:
            row['reasons'].extend(duplicate_reasons(row['ref'], claims))
        slots = [{'path': path, 'reasons': slot_reasons(c, inventory, path)} for path in c['builder']['slots']]
        return _proposal(rows, admission, slots)


def render(result):
    lines = ['Fleet next: Main-confirmed; no launch performed']
    proposal = result['proposal']
    lines.append(f"Proposed: {proposal['ref']} --slot {proposal['slot']}" if proposal else 'No launchable proposal')
    lines.extend('WITHHELD: ' + reason for reason in result['admission']['reasons'])
    for row in result['tasks']:
        lines.append(row['ref'] + ': ' + ('; '.join(row['reasons']) or 'eligible'))
    for row in result['slots']:
        lines.append(row['path'] + ': ' + ('; '.join(row['reasons']) or 'verified free slot'))
    return '\n'.join(lines)
