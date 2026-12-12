"""One-time import from an isolated, quiesced copy of the legacy state."""
from hashlib import sha256
import json
import os
from pathlib import Path
import stat

from . import lanelog, state


_SLOT_FILES = ('launches', 'launch-preparations', 'retirements')
_RECEIPT_FILES = ('reconciliations', 'parks', 'park-reconciliations')
_RECORD_FILES = (*_SLOT_FILES, 'last-launch', *_RECEIPT_FILES)


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _unique_members(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate legacy receipt member')
        result[key] = value
    return result


def _invalid_constant(_):
    raise ValueError('invalid legacy JSON constant')


def _regular_entry(path, *, exclusive=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode) or (exclusive and info.st_nlink != 1):
        raise ValueError(f'{path.name} is not an allowed regular file')
    return True


def _read(c, name):
    path = c['_state'] / (name + '.json')
    if not _regular_entry(path):
        return {}
    with path.open(encoding='utf-8') as file:
        value = json.load(file, object_pairs_hook=_unique_members, parse_constant=_invalid_constant)
    if not isinstance(value, dict):
        raise ValueError(f'{name} is not an object')
    rows = (('', value),) if name == 'last-launch' else value.items()
    for key, row in rows:
        if not isinstance(row, dict):
            raise ValueError(f'{name} contains a malformed receipt')
        declared = _declared_slot(row)
        if name in _SLOT_FILES:
            if not _slot_path(key):
                raise ValueError(f'{name} contains an invalid slot key')
            if declared is not None and declared != key:
                raise ValueError(f'{name} contains a conflicting slot assignment')
    return value


def _slot_path(value):
    return (_text(value) and value.startswith('/') and not value.startswith('//')
            and '\0' not in value and os.path.normpath(value) == value)


def _declared_slot(row):
    slot, tree = row.get('slot'), row.get('worktree')
    if tree is not None and not isinstance(tree, dict):
        raise ValueError('invalid legacy worktree')
    path = tree.get('path') if tree else None
    if any(value is not None and not _slot_path(value) for value in (slot, path)):
        raise ValueError('invalid legacy slot assignment')
    if slot is not None and path is not None and slot != path:
        raise ValueError('conflicting legacy slot assignment')
    return slot if slot is not None else path


def _collect(c, slot):
    rows = {name: _read(c, name).get(slot, {}) for name in _SLOT_FILES}
    pointer = _read(c, 'last-launch')
    rows['last-launch'] = pointer if _declared_slot(pointer) in (None, slot) else {}
    for name in _RECEIPT_FILES:
        # A slotless receipt cannot prove a particular slot empty. Preserve it
        # wherever it cannot be excluded without cross-file inference.
        rows[name] = {key: row for key, row in _read(c, name).items()
                      if _declared_slot(row) in (None, slot)}
    return rows


def _summary(row):
    # Retain exact correlation and a digest without copying commands, PTY bytes,
    # prompts, arbitrary evidence prose or environments.
    fields = ('id', 'launch_id', 'next_launch_id', 'session_id', 'ref', 'terminal', 'slot',
              'terminal_incarnation_id', 'stage', 'safe_state', 'resume_note',
              'attempt', 'message_id', 'park_key')
    summary = {key: row[key] for key in fields if _text(row.get(key))}
    if isinstance(session := row.get('session'), dict) and _text(session.get('id')):
        summary.setdefault('session_id', session['id'])
    if isinstance(tree := row.get('worktree'), dict):
        for key in ('id', 'path'):
            if _text(tree.get(key)):
                summary['worktree_' + key] = tree[key]
    if isinstance(cleanup := row.get('residue_cleanup'), dict) and _text(cleanup.get('stage')):
        summary['cleanup_stage'] = cleanup['stage']
    summary['digest'] = sha256(json.dumps(row, sort_keys=True).encode('ascii')).hexdigest()
    return summary


def _event(rows):
    if not any(rows.values()):
        return 'import_free', {'disposition': 'NO-LEGACY-OCCUPANCY', 'proof': {'checked': list(_RECORD_FILES)}}
    claims = {name: _summary(row) for name, row in rows.items() if row and name not in _RECEIPT_FILES}
    for name in _RECEIPT_FILES:
        if rows[name]:
            claims[name] = {key: _summary(row) for key, row in rows[name].items()}
    prep, retirement = rows['launch-preparations'], rows['retirements']
    reasons = []
    if prep.get('stage') == 'launch-attempted':
        reasons.append('legacy launch input needs explicit reconciliation')
    if retirement.get('stage') == 'launch-attempted':
        reasons.append('legacy replacement input needs explicit reconciliation')
    if retirement.get('stage') in ('exit-attempted', 'exit-sent', 'shell-verified-with-residue'):
        reasons.append('legacy exit or residue needs explicit reconciliation')
    cleanup = retirement.get('residue_cleanup')
    if isinstance(cleanup, dict) and cleanup.get('stage') == 'input-attempted':
        reasons.append('legacy Ctrl-U input needs explicit reconciliation')
    if reasons:
        return 'import_pending_input', {'claims': claims, 'reasons': reasons}
    return 'import_unresolved', {'claims': claims, 'reasons': ['legacy claims require explicit reconciliation']}


def import_legacy(c, scratch_dir):
    """Import an explicit, quiescent scratch copy, never the configured live directory."""
    scratch = Path(scratch_dir)
    if not scratch.is_absolute():
        raise ValueError('scratch directory must be absolute')
    scratch = scratch.resolve()
    default_live = Path.home() / '.local/state/fleet' / c['repo'].replace('/', '--')
    if scratch in (Path(c['_state']).resolve(), default_live.resolve()):
        raise ValueError('scratch directory must not be live state')
    c = {**c, '_state': scratch}
    slots = dict.fromkeys(c['builder']['slots'])
    try:
        if not scratch.is_dir():
            raise FileNotFoundError('legacy source directory is absent')
    except OSError as exc:
        return {slot: {'phase': 'UNAVAILABLE', 'reason': type(exc).__name__} for slot in slots}
    result = {}
    for slot in slots:
        try:
            key = state.slot_key(slot)
            for suffix in ('.lock', '.jsonl'):
                _regular_entry(scratch / (key + suffix), exclusive=True)
            with lanelog.locked(c, slot) as log:
                current = log.snapshot()
                if current.seq == 0:
                    kind, evidence = _event(_collect(c, slot))
                    current = log.append(kind, {'evidence': evidence, 'observed_slot': key,
                                                'observed_seq': current.seq}, expected_seq=0)
                if not current.imported:
                    raise lanelog.LaneLogError('log does not originate from a legacy import')
                result[slot] = {'phase': current.phase, 'seq': current.seq}
        except (OSError, ValueError, RecursionError) as exc:
            result[slot] = {'phase': 'UNAVAILABLE', 'reason': type(exc).__name__}
    return result
