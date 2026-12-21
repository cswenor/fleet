"""Read-only lane projections; neither authorizes a live Fleet command."""
from pathlib import Path

from . import lanelog, state


_LABEL = 'lane-log capacity preview (partial; full admission unchanged)'
_UNCLASSIFIED = {'LEGACY_INPUT_PENDING': 'legacy native input is unresolved',
                 'LEGACY_UNRESOLVED': 'legacy ownership is unresolved',
                 'DISPATCHING': 'dispatch input is unresolved',
                 'RETIRING': 'retirement input is unresolved'}


def collect(c):
    return _collect(c)


def supervise(c, inventory, repo_id):
    """Project locked folds and separately report branches claimed by live lanes."""
    owned_branches = set()

    def conflict(path, lane):
        directory = Path(path)
        try:
            canonical = directory.is_dir() and str(directory.resolve()) == path
        except (OSError, RuntimeError):
            canonical = False
        if not canonical:
            return 'configured slot directory unavailable or no longer canonical'
        if inventory is None or inventory['errors']:
            return 'Orca inventory unavailable'
        if reason := inventory.get('lane_errors', {}).get(path):
            return reason
        trees = [w['id'] for w in inventory['worktrees'] if w['path'] == path]
        if len(trees) != 1 or not trees[0]:
            return 'slot has no unique registered Orca worktree'
        worktree = (lane.request or {}).get('worktree')
        if worktree and trees[0] != worktree:
            return 'registered Orca worktree differs from the lane log'
        panes = [p for p in inventory['panes'] if p['path'] == path]
        if panes and (not lane.terminal or not lane.incarnation or panes != [
                {'path': path, 'terminal': lane.terminal, 'incarnation_id': lane.incarnation}]):
            return 'Orca pane membership conflicts with the lane log'
        if not panes and lane.phase in ('DISPATCHED', 'UNCONFIRMED', 'STARTED', 'PARKED'):
            return 'journaled Orca pane missing from inventory'
        if lane.phase in ('RESERVED', 'DISPATCHED', 'UNCONFIRMED', 'STARTED'):
            request = lane.request
            if (request.get('repo', c['repo']) == c['repo']
                    and request.get('repo_id', repo_id) == repo_id
                    and (branch := request.get('branch'))):
                owned_branches.add(branch)
        return None

    result = _collect(c, conflict=conflict)
    return ({**result['lane_log'], 'lane_capacity_available': result['lane_capacity_available'],
             'reasons': result['reasons']}, owned_branches)


def _collect(c, *, conflict=None):
    rows = []
    errors = []
    occupied = free = 0
    for path in dict.fromkeys(c['builder']['slots']):
        try:
            lane = lanelog.read_snapshot(c, path)
            if not lane.imported:
                raise FileNotFoundError
        except FileNotFoundError:
            reason = 'no readable committed lane import'
        except state.LauncherBusy:
            reason = 'slot lease busy'
        except (OSError, ValueError):
            reason = 'lane log unreadable or invalid'
        else:
            row = {'slot': path, 'phase': lane.phase, 'seq': lane.seq, 'last_event': lane.last_event}
            if lane.phase != 'FREE':
                occupied += 1
            reason = _UNCLASSIFIED.get(lane.phase)
            if conflict is not None:
                row['last_event_at'] = lane.last_event_at
                if lane.launch_id is not None:
                    row.update(launch_id=lane.launch_id, ref=lane.ref)
            discrepancy = lanelog._cutover_workspace_error(c, lane) if c.get('lane_log') == 'log' else None
            if not discrepancy and conflict is not None:
                discrepancy = conflict(path, lane)
            if discrepancy:
                row.update(phase='UNAVAILABLE', folded_phase=lane.phase)
                reason = discrepancy
            if row['phase'] == 'FREE':
                free += 1
            if reason:
                row['reason'] = reason
                errors.append(f'{path}: {reason}')
            rows.append(row)
            continue
        rows.append({'slot': path, 'phase': 'UNAVAILABLE', 'reason': reason})
        errors.append(f'{path}: {reason}')
    capacity = c['builder']['max']
    reasons = errors.copy()
    if not free:
        reasons.append('no free configured lane')
    if occupied >= capacity:
        reasons.append('builder cap reached')
    return {'scope': _LABEL, 'lane_log': {'lanes': rows, 'occupied': occupied,
                                         'capacity': capacity, 'errors': errors},
            'lane_capacity_available': not reasons, 'reasons': reasons}


def render(result, command):
    preview = result['lane_log']
    lines = [result['scope'], f"{preview['occupied']}/{preview['capacity']} occupied (known)"]
    for row in preview['lanes']:
        line = f"  {row['slot']}: {row['phase']}"
        if 'last_event' in row:
            line += f" ({row['last_event']} #{row['seq']})"
        if 'reason' in row:
            line += f" — {row['reason']}"
        lines.append(line)
    if command == 'may-start':
        lines.append('Lane capacity available' if result['lane_capacity_available'] else 'Lane capacity withheld')
        lines.extend('  ' + reason for reason in result['reasons'][len(preview['errors']):])
    return '\n'.join(lines)
