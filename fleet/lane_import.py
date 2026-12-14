"""One-time import from an isolated, quiesced copy of the legacy state."""
from contextlib import nullcontext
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
FORMER_SLOT_ATTESTATION_VERSION = 4


def _claim_digest(c, sources, pad_ref, former, dispositions):
    scope = [c['repo'], c.get('orca_repo_id'), c.get('pad_workspace'), pad_ref,
             sorted(set(c['builder']['slots'])), sources]
    if former:
        scope.extend((FORMER_SLOT_ATTESTATION_VERSION, dispositions))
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


def _slot_claims(sources):
    """Project all claimed paths, retaining their exact source rows."""
    claims = {}

    def add(slot, name, row):
        if row and slot is not None:
            claims.setdefault(slot, []).append((name, row))

    for name in _SLOT_FILES:
        for slot, row in sources[name].items():
            add(slot, name, row)
    pointer = sources['last-launch']
    add(_declared_slot(pointer), 'last-launch', pointer)
    for name in _RECEIPT_FILES:
        if name == 'stops':
            continue  # STOP is a launch-wide guard, not a slot assignment.
        for row in sources[name].values():
            slot = row['path'] if name == _GOVERNOR_HISTORY else _declared_slot(row)
            add(slot, name, row)
    return claims


def _accepted_dispatch(slot, claims, preparation):
    # Legacy writes last-launch before publishing the per-slot receipt. Either
    # can prove acceptance, but only for the dispatch session in this slot.
    accepted = {}
    if session := preparation.get('session_id'):
        for name, row in claims:
            if name in ('launches', 'last-launch') and row.get('session_id') == session:
                if accepted and accepted != row:
                    raise ValueError(f'cutover withheld: conflicting accepted dispatch receipts for former slot {slot}')
                accepted = row
    return accepted


def _settled_replacement(retirement, preparation, successor):
    """Correlate a verified old exit with the accepted dispatch in this slot."""
    old_session = retirement.get('session')
    times = (retirement.get('at'), preparation.get('started_at'), successor.get('at'))
    session = preparation.get('session_id')
    next_ref = retirement.get('next_ref')
    return (
        retirement.get('retired') is True
        and isinstance(old_session, dict) and _text(old_session.get('id'))
        and _text(session) and session != old_session['id'] and successor.get('session_id') == session
        and preparation.get('stage') in ('launch-attempted', 'launched')
        and _text(next_ref) and preparation.get('ref') == successor.get('ref') == next_ref
        and _text(successor.get('id')) and successor['id'] != retirement.get('launch_id')
        and all(type(value) in (float, int) for value in times) and times[0] <= times[1] <= times[2]
    )


def _former_launch_ids(sources, slot, claims):
    ids = set()
    preparation = sources['launch-preparations'].get(slot, {})
    launch = _accepted_dispatch(slot, claims, preparation)
    reconciliations = sources['reconciliations']

    def require(value):
        if not _text(value):
            raise ValueError(f'cutover withheld: unknown launch identity for former slot {slot}')
        ids.add(value)

    for name, row in claims:
        stage = row.get('stage')
        if name in ('launches', 'last-launch'):
            if not _text(row.get('terminal')):
                raise ValueError(f'cutover withheld: unknown launch ownership for former slot {slot}')
            require(row.get('id'))
        elif name == 'launch-preparations':
            # The launcher records this failure before persisting dispatch intent.
            no_input = (stage == 'preparation-attempted' and row.get('action') == 'task-branch'
                        and row.get('safe_state') == 'no-builder-input-sent')
            if not (no_input or stage in ('prepared', 'launched', 'launch-attempted')):
                raise ValueError(f'cutover withheld: unknown preparation for former slot {slot}')
            if stage == 'launch-attempted' and not snapshot.dispatch_settled(slot, row, launch, reconciliations):
                raise ValueError(f'cutover withheld: unresolved legacy dispatch for former slot {slot}: '
                                 f'{snapshot.dispatch_id(slot, row)}')
            if stage == 'launched' and not launch and (row.get('session_id') or not any(
                    other in ('launches', 'last-launch') for other, _ in claims)):
                raise ValueError(f'cutover withheld: unmatched launched preparation for former slot {slot}')
        elif name == 'retirements':
            cleanup = row.get('residue_cleanup')
            if cleanup is not None and (not isinstance(cleanup, dict) or cleanup.get('stage') != 'clean-prompt-verified'):
                raise ValueError(f'cutover withheld: unresolved retirement or input for former slot {slot}')
            if stage == 'launch-attempted':
                if not _settled_replacement(row, preparation, launch):
                    raise ValueError(f'cutover withheld: unresolved replacement for former slot {slot}')
                require(launch['id'])
            elif stage == 'launched':
                require(row.get('next_launch_id'))
            elif stage != 'shell-verified':
                raise ValueError(f'cutover withheld: unresolved retirement or input for former slot {slot}')
            require(row.get('launch_id'))
        elif name == 'parks':
            require(row.get('launch_id'))
    return sorted(ids)


def _check_dispositions(sources, required, dispositions, *, complete):
    if not isinstance(dispositions, dict):
        raise ValueError('invalid former slot dispositions')
    for slot, rows in dispositions.items():
        if slot not in required or not isinstance(rows, dict) or not rows:
            raise ValueError(f'invalid former slot disposition: {slot}')
        for launch_id, entry in rows.items():
            if (launch_id not in required[slot] or not isinstance(entry, dict)
                    or entry.keys() != {'method', 'evidence'}
                    or entry['method'] not in ('RECONCILED', 'EXITED-ATTESTED')
                    or not _text(entry['evidence']) or not entry['evidence'].isprintable()):
                raise ValueError(f'invalid former slot disposition: {slot} launch {launch_id}')
            if entry['method'] == 'RECONCILED':
                receipt = sources['reconciliations'].get(launch_id, {})
                if receipt.get('slot') != slot or receipt.get('launch_id') != launch_id:
                    raise ValueError(f'no exact reconciliation for former slot {slot} launch {launch_id}')
    if complete:
        for slot, ids in required.items():
            if missing := set(ids) - dispositions.get(slot, {}).keys():
                raise ValueError(f'missing former slot disposition: {slot} launch {", ".join(sorted(missing))}')


def _collect(sources, slot):
    rows = {name: sources[name].get(slot, {}) for name in _SLOT_FILES}
    pointer = sources['last-launch']
    rows['last-launch'] = pointer if _declared_slot(pointer) in (None, slot) else {}
    for name in _RECEIPT_FILES:
        # A slotless receipt cannot prove a particular slot empty. Preserve it
        # wherever it cannot be excluded without cross-file inference.
        if name == _GOVERNOR_HISTORY:
            rows[name] = {key: row for key, row in sources[name].items() if row['path'] == slot}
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
    former = {slot: rows for slot, rows in _slot_claims(sources).items() if slot not in slots}
    attestation = _read_attestation(scratch)
    dispositions = attestation.get('former_dispositions', {})
    version = FORMER_SLOT_ATTESTATION_VERSION if former else ATTESTATION_VERSION
    released = (type(attestation.get('version')) is int and attestation['version'] == version
                and _text(attestation.get('actor')) and _text(attestation.get('evidence'))
                and _pad_ref(attestation.get('pad_ref')) and _text(attestation.get('pad_workspace'))
                and attestation['pad_workspace'] == c.get('pad_workspace')
                and attestation.get('claim_digest') == _claim_digest(
                    c, sources, attestation['pad_ref'], former, dispositions))
    if former and (not released or not _text(attestation.get('attempt_id')) or sources['supervisor']):
        raise ValueError(f'legacy claims name unconfigured slots: {", ".join(sorted(former))}; '
                         'require a fresh matching cutover attestation and no active legacy PARK')
    if not former and attestation.get('version') == FORMER_SLOT_ATTESTATION_VERSION:
        raise ValueError('former slot claims changed; require a fresh matching cutover attestation')
    required = {slot: _former_launch_ids(sources, slot, rows) for slot, rows in former.items()}
    _check_dispositions(sources, required, dispositions, complete=True)
    # Serialize former-scope import with a refresh of the canonical proof.
    # This lease already exists after attest; configured-only import is unchanged.
    lease = (state.lock(c, 'launcher', track_holder=False, existing=True)
             if former else nullcontext())
    with lease:
        if former and attestation != _read_attestation(Path(c['_state'])):
            raise ValueError('former slot attestation is no longer current; attest and take a fresh copy')
        return _seed_lanes({**c, '_state': scratch}, scratch, slots, sources, attestation if released else None)


def _seed_lanes(c, scratch, slots, sources, attestation):
    result = {}
    for slot in slots:
        try:
            key = state.slot_key(slot)
            _check_output(scratch / (key + '.lock'))
            with lanelog.locked(c, slot) as log:
                if attestation:
                    kind, evidence = 'import_free', {
                        'disposition': 'LEGACY-RELEASED',
                        'proof': {'claim_digest': attestation['claim_digest'], 'pad_ref': attestation['pad_ref'],
                                  'pad_workspace': attestation['pad_workspace']},
                    }
                else:
                    kind, evidence = _event(_collect(sources, slot))
                current = log.append(kind, {'evidence': evidence, 'observed_slot': key,
                                            'observed_seq': 0}, expected_seq=0)
                result[slot] = {'phase': current.phase, 'seq': current.seq}
        except (OSError, ValueError, RecursionError) as exc:
            result[slot] = {'phase': 'UNAVAILABLE', 'reason': type(exc).__name__}
    return result
