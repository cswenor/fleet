"""One-time import from an isolated, quiesced copy of the legacy state."""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat

from . import lanelog, snapshot, state


_SLOT_FILES = ('launches', 'launch-preparations', 'retirements', 'supervisor')
_DISK_RECEIPTS = ('reconciliations', 'parks', 'park-reconciliations', 'stops')
_GOVERNOR_HISTORY = 'governor-park-history'
_RECEIPT_FILES = (*_DISK_RECEIPTS, _GOVERNOR_HISTORY)
_RECORD_FILES = (*_SLOT_FILES, 'last-launch', *_DISK_RECEIPTS)
ATTESTATION = 'lane-cutover'
ATTESTATION_VERSION = 2


def _claim_digest(c, sources, pad_ref, retired_slots=None):
    scope = [c['repo'], c.get('orca_repo_id'), c.get('pad_workspace'), pad_ref,
             sorted(set(c['builder']['slots'])), sources]
    if retired_slots:
        scope.append(retired_slots)
    return sha256(json.dumps(scope, sort_keys=True).encode('ascii')).hexdigest()


def _read_attestation(scratch):
    path = scratch / (ATTESTATION + '.json')
    try:
        # Keep the no-symlinks rule used for the other import receipts.
        if not stat.S_ISREG(path.lstat().st_mode):
            return {}
        with path.open(encoding='utf-8') as file:
            value = json.load(file, object_pairs_hook=_unique_members, parse_constant=_invalid_constant)
    except (OSError, ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _pad_ref(value):
    return isinstance(value, str) and re.fullmatch(r'TASK-[1-9][0-9]*', value) is not None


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


def _read(scratch, name):
    path = scratch / (name + '.json')
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return {}
    if not stat.S_ISREG(mode):
        raise ValueError(f'{path.name} is not a regular file')
    with path.open(encoding='utf-8') as file:
        value = json.load(file, object_pairs_hook=_unique_members, parse_constant=_invalid_constant)
    if not isinstance(value, dict):
        raise ValueError(f'{name} is not an object')
    if name == 'supervisor':
        return value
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


def _governor_slot(row):
    path = row.get('path')
    declared = _declared_slot(row, worktree_is_id=True)
    if not _slot_path(path) or declared not in (None, path):
        raise ValueError('supervisor PARK receipt has no exact slot')
    return path


def _read_sources(root):
    sources = {name: _read(root, name) for name in _RECORD_FILES}
    governor = sources['supervisor'].get('governor', {})
    if not isinstance(governor, dict):
        raise ValueError('supervisor governor is not an object')
    active = governor.get('active')
    if active is None or active == {}:
        sources['supervisor'] = {}
    elif isinstance(active, dict):
        sources['supervisor'] = {_governor_slot(active): active}
    else:
        raise ValueError('invalid active supervisor PARK receipt')
    parked = governor.get('parked', [])
    if not isinstance(parked, list):
        raise ValueError('supervisor PARK history is not a list')
    history = sources[_GOVERNOR_HISTORY] = {}
    for entry in parked:
        if not isinstance(entry, dict) or not _text(key := entry.get('key')) or key in history:
            raise ValueError('invalid or ambiguous supervisor PARK history')
        _governor_slot(entry)
        history[key] = entry
    return sources


def _slot_path(value):
    return (_text(value) and value.startswith('/') and not value.startswith('//')
            and '\0' not in value and os.path.normpath(value) == value)


def _declared_slot(row, *, worktree_is_id=False):
    slot, tree = row.get('slot'), row.get('worktree')
    if worktree_is_id and _text(tree):
        tree = None
    if tree is not None and not isinstance(tree, dict):
        raise ValueError('invalid legacy worktree')
    path = tree.get('path') if tree else None
    if any(value is not None and not _slot_path(value) for value in (slot, path)):
        raise ValueError('invalid legacy slot assignment')
    if slot is not None and path is not None and slot != path:
        raise ValueError('conflicting legacy slot assignment')
    return slot if slot is not None else path


def _unknown_slots(sources, slots):
    unknown = {key for name in _SLOT_FILES for key, row in sources[name].items()
               if row and key not in slots}
    for name in ('last-launch', *_DISK_RECEIPTS):
        if name == 'stops':
            continue  # The launch-wide guard has no slot attribution.
        records = (sources[name],) if name == 'last-launch' else sources[name].values()
        for row in records:
            declared = _declared_slot(row)
            if declared is not None and declared not in slots:
                unknown.add(declared)
    return unknown


def _check_former_slots(sources, slots, retired):
    """Validate all former-slot dispositions and return their recorded pane identities."""
    unknown = _unknown_slots(sources, slots)
    if missing := unknown - retired.keys():
        raise ValueError(f'legacy claims name unconfigured slots: {", ".join(sorted(missing))}; '
                         'supply exact --former-slot dispositions')
    if extra := retired.keys() - unknown:
        raise ValueError(f'not a former slot with legacy claims: {", ".join(sorted(extra))}')

    handles, incarnations = set(), set()
    if not retired:
        return handles, incarnations

    def add_pane(row, incarnation_key='terminal_incarnation_id'):
        if _text(row.get('terminal')):
            handles.add(row['terminal'])
        if _text(row.get(incarnation_key)):
            incarnations.add(row[incarnation_key])

    pointer = sources['last-launch']
    pointer_slot = _declared_slot(pointer)
    reconciliations = sources['reconciliations']
    for slot, dispositions in retired.items():
        launch = sources['launches'].get(slot, {})
        launches = [row for row in (launch, pointer if pointer_slot == slot else {}) if row]
        prep = sources['launch-preparations'].get(slot, {})
        retirement = sources['retirements'].get(slot, {})
        cleanup = retirement.get('residue_cleanup')
        prep_stage = prep.get('stage')
        if ((prep and prep_stage not in ('prepared', 'launched', 'launch-attempted'))
                or (prep_stage == 'launch-attempted'
                    and not snapshot.dispatch_settled(slot, prep, launch, reconciliations))
                or (retirement and retirement.get('stage') not in ('shell-verified', 'launched'))
                or (cleanup is not None and (not isinstance(cleanup, dict)
                                             or cleanup.get('stage') != 'clean-prompt-verified'))):
            raise ValueError(f'cutover withheld: pending or unknown native input for former slot {slot}')

        def reconciled(launch_id):
            row = reconciliations.get(launch_id, {})
            return row.get('slot') == slot and row.get('launch_id') == launch_id

        ids = set()
        for row in launches:
            if (not _text(row.get('id')) or (row.get('worktree') or {}).get('path') != slot
                    or not _text(row.get('terminal'))):
                raise ValueError(f'cutover withheld: unknown launch ownership for former slot {slot}')
            ids.add(row['id'])
        if prep_stage == 'launched' and (
                not launches or prep.get('session_id')
                and not any(prep['session_id'] == row.get('session_id') for row in launches)):
            raise ValueError(f'cutover withheld: unmatched launched preparation for former slot {slot}')
        if retirement.get('stage') == 'launched':
            successor = retirement.get('next_launch_id')
            if not _text(successor):
                raise ValueError(f'cutover withheld: unknown replacement launch for former slot {slot}')
            ids.add(successor)
        if not ids:
            ids = {key for key in reconciliations if reconciled(key)}
        if not ids or not isinstance(dispositions, dict) or ids != dispositions.keys():
            expected = ', '.join(sorted(ids)) or 'no exact launch identity found'
            raise ValueError(f'cutover withheld: former slot {slot} requires dispositions for {expected}')
        for launch_id, disposition in dispositions.items():
            if not isinstance(disposition, dict) or disposition.keys() != {'method', 'evidence'}:
                raise ValueError(f'invalid former slot disposition for {slot} launch {launch_id}')
            method, evidence = disposition['method'], disposition['evidence']
            if (method not in ('RECONCILED', 'EXITED-ATTESTED') or not _text(evidence)
                    or not evidence.isprintable()):
                raise ValueError(f'invalid former slot disposition for {slot} launch {launch_id}')
            if method == 'RECONCILED' and not reconciled(launch_id):
                raise ValueError(f'cutover withheld: no exact reconciliation for {slot} launch {launch_id}')
        for row in (*launches, prep, retirement):
            add_pane(row)
    for row in sources['parks'].values():
        if _declared_slot(row) in retired:
            add_pane(row)
    for row in sources[_GOVERNOR_HISTORY].values():
        if row['path'] in retired:
            add_pane(row, 'incarnation_id')
    return handles, incarnations


def _collect(sources, slot, slots):
    rows = {name: sources[name].get(slot, {}) for name in _SLOT_FILES}
    pointer = sources['last-launch']
    rows['last-launch'] = pointer if _declared_slot(pointer) in (None, slot) else {}
    for name in _RECEIPT_FILES:
        # A slotless receipt cannot prove a particular slot empty. Preserve it
        # wherever it cannot be excluded without cross-file inference.
        if name == _GOVERNOR_HISTORY:
            # Archived receipts can outlive a slot. Keep them visible and
            # blocking until attested; an old path does not require a live pane.
            rows[name] = {key: row for key, row in sources[name].items()
                          if row['path'] == slot or row['path'] not in slots}
        else:
            rows[name] = {key: row for key, row in sources[name].items()
                          if row and (name == 'stops' or _declared_slot(row) in (None, slot))}
    return rows


def _summary(row):
    # Retain exact correlation and a digest without copying commands, PTY bytes,
    # prompts, arbitrary evidence prose or environments.
    fields = ('id', 'launch_id', 'next_launch_id', 'session_id', 'ref', 'terminal', 'slot',
              'terminal_incarnation_id', 'stage', 'safe_state', 'resume_note',
              'attempt', 'message_id', 'park_key', 'launch_record_id', 'finished_ref', 'next_ref',
              'token')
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


def _governor_summary(row, summary):
    for key, source in (('slot', 'path'), ('terminal_incarnation_id', 'incarnation_id'),
                        ('park_key', 'key'), ('worktree_id', 'worktree'), ('stage', 'status')):
        if _text(row.get(source)):
            summary[key] = row[source]


def _event(rows):
    if not any(rows.values()):
        return 'import_free', {'disposition': 'NO-LEGACY-OCCUPANCY', 'proof': {'checked': list(_RECORD_FILES)}}
    claims = {name: _summary(row) for name, row in rows.items() if row and name not in _RECEIPT_FILES}
    if active := rows['supervisor']:
        _governor_summary(active, claims['supervisor'])
    for name in _RECEIPT_FILES:
        if rows[name]:
            claims[name] = {key: _summary(row) for key, row in rows[name].items()}
    for key, row in rows[_GOVERNOR_HISTORY].items():
        _governor_summary(row, claims[_GOVERNOR_HISTORY][key])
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
    if rows['stops']:
        reasons.append('legacy STOP guard has unclassified input and no slot attribution')
    if reasons:
        return 'import_pending_input', {'claims': claims, 'reasons': reasons}
    return 'import_unresolved', {'claims': claims, 'reasons': ['legacy claims require explicit reconciliation']}


def _check_output(path):
    try:
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            info = path.stat()
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f'{path.name} is not a regular file')


def import_legacy(c, scratch_dir):
    """Import an explicit, quiescent scratch copy, never the configured live directory."""
    scratch = Path(scratch_dir)
    if not scratch.is_absolute():
        raise ValueError('scratch directory must be absolute')
    default_live = Path.home() / '.local/state/fleet' / c['repo'].replace('/', '--')
    slots = dict.fromkeys(c['builder']['slots'])
    try:
        scratch_info = scratch.stat()
        if not stat.S_ISDIR(scratch_info.st_mode):
            raise NotADirectoryError('legacy source is not a directory')
        resolved = scratch.resolve()
        for live in (Path(c['_state']), default_live):
            if resolved.is_relative_to(live.resolve()):
                raise ValueError('scratch directory must not be live state or under it')
            try:
                live_info = live.stat()
            except FileNotFoundError:
                continue
            if os.path.samestat(scratch_info, live_info):
                raise ValueError('scratch directory must not be live state')
    except OSError as exc:
        return {slot: {'phase': 'UNAVAILABLE', 'reason': type(exc).__name__} for slot in slots}
    if next(scratch.glob('slot-*.jsonl'), None) is not None:
        raise ValueError('scratch directory already contains a lane log; use a fresh copy')
    try:
        sources = _read_sources(scratch)
    except (OSError, ValueError, RecursionError) as exc:
        return {slot: {'phase': 'UNAVAILABLE', 'reason': type(exc).__name__} for slot in slots}
    attestation = _read_attestation(scratch)
    retired = attestation.get('retired_slots', {})
    if not isinstance(retired, dict):
        raise ValueError('invalid retired_slots in cutover attestation')
    _check_former_slots(sources, slots, retired)
    released = (type(attestation.get('version')) is int and attestation['version'] == ATTESTATION_VERSION
                and _text(attestation.get('actor')) and _text(attestation.get('evidence'))
                and _pad_ref(attestation.get('pad_ref')) and _text(attestation.get('pad_workspace'))
                and attestation['pad_workspace'] == c.get('pad_workspace')
                and attestation.get('claim_digest') == _claim_digest(c, sources, attestation['pad_ref'], retired))
    if retired and (not released or sources['supervisor']):
        raise ValueError('former slot import requires a matching cutover attestation with no active legacy PARK')
    c = {**c, '_state': scratch}
    result = {}
    for slot in slots:
        try:
            key = state.slot_key(slot)
            _check_output(scratch / (key + '.lock'))
            with lanelog.locked(c, slot) as log:
                if released:
                    kind, evidence = 'import_free', {
                        'disposition': 'LEGACY-RELEASED',
                        'proof': {'claim_digest': attestation['claim_digest'], 'pad_ref': attestation['pad_ref'],
                                  'pad_workspace': attestation['pad_workspace']},
                    }
                else:
                    kind, evidence = _event(_collect(sources, slot, slots))
                current = log.append(kind, {'evidence': evidence, 'observed_slot': key,
                                            'observed_seq': 0}, expected_seq=0)
                result[slot] = {'phase': current.phase, 'seq': current.seq}
        except (OSError, ValueError, RecursionError) as exc:
            result[slot] = {'phase': 'UNAVAILABLE', 'reason': type(exc).__name__}
    return result
