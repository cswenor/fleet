"""Read-only lane projection; never an authority for live Fleet commands."""
from . import lanelog, state


_LABEL = 'lane-log capacity preview (partial; full admission unchanged)'
_UNCLASSIFIED = {'LEGACY_INPUT_PENDING': 'legacy native input is unresolved',
                 'LEGACY_UNRESOLVED': 'legacy ownership is unresolved',
                 'DISPATCHING': 'dispatch input is unresolved',
                 'RETIRING': 'retirement input is unresolved',
                 'CLOSING': 'terminal close is unresolved'}


def collect(c):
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
            if lane.phase == 'FREE':
                free += 1
            else:
                occupied += 1
            if reason := _UNCLASSIFIED.get(lane.phase):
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
