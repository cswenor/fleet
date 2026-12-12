"""Read-only lane projection; never an authority for live Fleet commands."""
from . import health, lanelog, state


_UNCLASSIFIED = {'LEGACY_UNRESOLVED', 'LEGACY_INPUT_PENDING'}


def collect(c, inventory):
    slots = dict.fromkeys(c['builder']['slots'])
    rows = []
    errors = []
    trees = {}
    active = set()
    terminal_count = {}
    unknown_identity = set()
    for tree in inventory.get('worktrees', []):
        path = tree['path']
        trees[path] = trees.get(path, 0) + 1
    for builder in inventory.get('builders', []):
        path = builder['path']
        terminal_count[path] = terminal_count.get(path, 0) + 1
        if health.active(builder):
            active.add(path)
        if not builder.get('incarnation_id'):
            unknown_identity.add(path)
    if inventory.get('errors') or any(trees.get(path) != 1 for path in slots) or unknown_identity:
        errors.append('terminal inventory incomplete')
    for path in slots:
        try:
            lane = lanelog.read_snapshot(c, path)
            if not lane.seq:
                raise FileNotFoundError
        except FileNotFoundError:
            rows.append({'slot': path, 'phase': 'UNAVAILABLE', 'reason': 'no committed import'})
            errors.append(f'{path}: no committed lane import')
            continue
        except (OSError, ValueError) as exc:
            reason = 'slot lease busy' if isinstance(exc, state.LauncherBusy) else 'lane log unreadable or invalid'
            rows.append({'slot': path, 'phase': 'UNAVAILABLE', 'reason': reason})
            errors.append(f'{path}: {reason}')
            continue
        row = {'slot': path, 'phase': lane.phase, 'seq': lane.seq}
        if lane.launch_id is not None:
            row.update(launch_id=lane.launch_id, ref=lane.ref, session_id=lane.session_id,
                       terminal=lane.terminal, incarnation=lane.incarnation)
        if lane.park is not None:
            row['park'] = lane.park
        if lane.phase in _UNCLASSIFIED:
            reason = ('legacy native input is unresolved' if lane.phase == 'LEGACY_INPUT_PENDING'
                      else 'legacy ownership is unresolved')
            row['reason'] = reason
            issues = (lane.evidence or {}).get('reasons')
            if isinstance(issues, list) and all(isinstance(issue, str) for issue in issues):
                row['import_reasons'] = issues
            errors.append(f'{path}: {reason}')
        elif lane.phase == 'FREE':
            if path in active:
                row['reason'] = 'observed live or unconfirmed terminal on a free lane'
            elif terminal_count.get(path, 0) > 1:
                row['reason'] = 'multiple shell observations on a free lane'
            if 'reason' in row:
                errors.append(f"{path}: {row['reason']}")
        rows.append(row)
    occupied = sum(row['phase'] not in ('FREE', 'UNAVAILABLE') for row in rows)
    return {'lanes': rows, 'occupied': occupied, 'capacity': c['builder']['max'], 'errors': errors}


def render(preview):
    lines = [f"Lane log preview: {preview['occupied']}/{preview['capacity']} occupied (known)"]
    for row in preview['lanes']:
        line = f"  {row['slot']}: {row['phase']}"
        if row.get('ref'):
            line += f" {row['ref']} ({row['launch_id']})"
        if row.get('reason'):
            line += f" — {row['reason']}"
        if details := row.get('import_reasons'):
            line += ' (' + '; '.join(details) + ')'
        lines.append(line)
    return lines
