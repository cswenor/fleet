"""Per-slot lifecycle log. Native actions and proof checks belong to callers."""
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import json
import os
from threading import current_thread

from . import state


class LaneLogError(ValueError):
    """Invalid record or transition; the lane must not be treated as free."""


@dataclass(frozen=True)
class Snapshot:
    seq: int = 0
    phase: str = 'FREE'
    launch_id: str | None = None
    ref: str | None = None
    session_id: str | None = None
    request: dict | None = None
    terminal: str | None = None
    incarnation: str | None = None
    intent: dict | None = None
    retiring_from: str | None = None
    proof: dict | None = None
    reason: str | None = None
    evidence: dict | None = None
    input_resolution: dict | None = None
    park: dict | None = None


# Sources, destination (None restores retiring_from), required payload keys.
_LAUNCH = 'launch_id ref session_id request'
_ACCEPTANCE = 'terminal incarnation'
_LEGACY_ACCEPTANCE = f'{_LAUNCH} {_ACCEPTANCE} evidence'
_POST_DISPATCH = ('DISPATCHED', 'UNCONFIRMED', 'STARTED', 'PARKED', 'RETIRING')
_TRANSITIONS = {
    'import_free': (('FREE',), 'FREE', 'evidence'),
    'import_unresolved': (('FREE',), 'LEGACY_UNRESOLVED', 'evidence'),
    'import_pending_input': (('FREE',), 'LEGACY_INPUT_PENDING', 'evidence'),
    'resolve_legacy_input': (('LEGACY_INPUT_PENDING',), 'LEGACY_UNRESOLVED', 'evidence'),
    'reserve': (('FREE',), 'RESERVED', _LAUNCH),
    'cancel_reservation': (('RESERVED',), 'FREE', 'launch_id reason'),
    'dispatch_intent': (('RESERVED',), 'DISPATCHING', 'launch_id intent'),
    'dispatch_accepted': (('DISPATCHING',), 'DISPATCHED', f'launch_id {_ACCEPTANCE}'),
    'reconcile_dispatch_accepted': (
        ('DISPATCHING',), 'DISPATCHED', f'launch_id {_ACCEPTANCE} evidence'),
    'reconcile_no_dispatch': (('DISPATCHING',), 'FREE', 'launch_id evidence'),
    'started': (('DISPATCHED',), 'STARTED', 'launch_id proof'),
    'startup_unconfirmed': (('DISPATCHED',), 'UNCONFIRMED', 'launch_id reason'),
    'reconcile_started': (('DISPATCHED', 'UNCONFIRMED'), 'STARTED', 'launch_id proof'),
    'reconcile_never_started': (('DISPATCHED', 'UNCONFIRMED'), 'FREE', 'launch_id evidence'),
    'parked': (('STARTED',), 'PARKED', 'launch_id resume_note'),
    'retire_intent': (('STARTED', 'PARKED'), 'RETIRING', 'launch_id intent'),
    'retired': (('RETIRING',), 'RETIRED', 'launch_id evidence'),
    'exit_with_residue': (_POST_DISPATCH, 'RESIDUE', 'launch_id evidence'),
    'reconcile_retirement_aborted': (('RETIRING',), None, 'launch_id evidence'),
    'reconcile_retired': ((*_POST_DISPATCH, 'RESIDUE'), 'RETIRED', 'launch_id evidence'),
    'release': (('RETIRED',), 'FREE', 'launch_id'),
    'reconcile_legacy_accepted': (('LEGACY_UNRESOLVED',), 'DISPATCHED', _LEGACY_ACCEPTANCE),
    'reconcile_legacy_parked': (
        ('LEGACY_UNRESOLVED',), 'PARKED', f'{_LEGACY_ACCEPTANCE} proof resume_note'),
    'reconcile_legacy_free': (('LEGACY_UNRESOLVED',), 'FREE', 'evidence'),
}
_OBJECT_FIELDS = {'request', 'intent', 'proof', 'evidence', 'park'}
_RECONCILED_SHELL = ('CLEAN', 'WITNESSED-CLOSED')
_EXACT_EVIDENCE = {
    'exit_with_residue': ('EXITED', ('RESIDUE',)),
    'retired': ('EXITED', ('CLEAN',)),
    'reconcile_retired': ('EXITED', _RECONCILED_SHELL),
    'reconcile_retirement_aborted': ('EXIT-NOT-APPLIED', ()),
    'reconcile_never_started': ('NEVER-STARTED', _RECONCILED_SHELL),
}


def _text(value):
    return isinstance(value, str) and bool(value)


def _validate_action(kind, payload):
    if 'request' in payload:
        request = payload['request']
        argv = request.get('argv')
        authority = request.get('authority')
        if (not isinstance(argv, list) or not argv or not all(_text(arg) for arg in argv)
                or not _text(request.get('journal_dir'))
                or not isinstance(authority, dict) or not authority):
            raise LaneLogError('request requires argv, journal_dir and authority')
    if 'intent' not in payload:
        return
    intent = payload['intent']
    mode = intent.get('mode')
    if kind == 'dispatch_intent':
        if mode not in ('create', 'reuse'):
            raise LaneLogError('dispatch intent requires create or reuse mode')
        if mode == 'reuse' and not all(_text(intent.get(key)) for key in ('terminal', 'incarnation')):
            raise LaneLogError('reuse requires exact terminal and incarnation')
    elif mode != 'exit':
        raise LaneLogError(f'invalid {kind} mode')


def _validate_exact_evidence(current, evidence, disposition, allowed_shell_states):
    fields = {'receipt', 'shell'} if allowed_shell_states else {'receipt'}
    receipt = evidence.get('receipt')
    if (evidence.keys() != fields or not isinstance(receipt, dict)
            or receipt.get('disposition') != disposition
            or receipt.get('session_id') != current.session_id
            or receipt.get('terminal') != current.terminal
            or receipt.get('incarnation') != current.incarnation
            or not isinstance(receipt.get('proof'), dict) or not receipt['proof']):
        raise LaneLogError(f'exact {disposition} receipt required')
    if not allowed_shell_states:
        intent_seq = receipt.get('intent_seq')
        if type(intent_seq) is not int or intent_seq != current.seq:
            raise LaneLogError('abort receipt must name the pending exit intent sequence')
        return

    shell = evidence['shell']
    if (not isinstance(shell, dict) or shell.get('session_id') != current.session_id
            or shell.get('terminal') != current.terminal
            or shell.get('incarnation') != current.incarnation):
        raise LaneLogError('exact shell session, terminal and incarnation required')
    if current.phase == 'RESIDUE':
        after_seq = shell.get('observed_after_seq')
        if type(after_seq) is not int or after_seq != current.seq:
            raise LaneLogError('shell observation must follow the recorded residue')
    if shell.get('state') not in allowed_shell_states:
        raise LaneLogError('shell observation cannot establish this transition')
    proof = shell.get('proof')
    if not isinstance(proof, dict) or not proof:
        raise LaneLogError('shell observation proof required')


def _apply(current, event):
    if not isinstance(event, dict) or event.keys() != {'seq', 'timestamp', 'type', 'payload'}:
        raise LaneLogError('invalid event fields')
    seq = event['seq']
    if type(seq) is not int or seq != current.seq + 1:
        raise LaneLogError('non-contiguous event sequence')
    try:
        stamp = datetime.fromisoformat(event['timestamp'])
    except (TypeError, ValueError) as exc:
        raise LaneLogError('invalid event timestamp') from exc
    if stamp.utcoffset() != timedelta(0):
        raise LaneLogError('event timestamp must be UTC')
    kind = event['type']
    if not isinstance(kind, str) or kind not in _TRANSITIONS:
        raise LaneLogError('unknown event type')
    sources, destination, fields = _TRANSITIONS[kind]
    if current.phase not in sources or (kind.startswith('import_') and current.seq != 0):
        raise LaneLogError(f'{kind} is not allowed from {current.phase} at seq {current.seq}')

    payload = event['payload']
    required = set(fields.split())
    allowed = required | {'park'} if kind in ('import_free', 'reconcile_legacy_free') else required
    if not isinstance(payload, dict) or not required <= payload.keys() <= allowed:
        raise LaneLogError(f'invalid {kind} payload fields')
    for key, value in payload.items():
        if not isinstance(value, dict if key in _OBJECT_FIELDS else str) or not value:
            raise LaneLogError(f'invalid {kind} payload: {key}')
    if 'launch_id' in required and current.launch_id is not None:
        if payload['launch_id'] != current.launch_id:
            raise LaneLogError('event names a different launch')

    _validate_action(kind, payload)
    if kind == 'resolve_legacy_input':
        evidence = payload['evidence']
        if (evidence.get('disposition') not in ('not_applied', 'applied_and_settled')
                or not isinstance(evidence.get('proof'), dict) or not evidence['proof']):
            raise LaneLogError('legacy native input requires a settled disposition and proof')
        return replace(current, seq=seq, phase=destination, input_resolution=evidence)
    if kind in _EXACT_EVIDENCE:
        _validate_exact_evidence(current, payload['evidence'], *_EXACT_EVIDENCE[kind])
    if current.phase == 'DISPATCHING' and 'terminal' in payload and current.intent['mode'] == 'reuse':
        if any(payload[key] != current.intent[key] for key in ('terminal', 'incarnation')):
            raise LaneLogError('acceptance does not match the reused terminal incarnation')

    park = payload.get('park', current.park)
    if 'park' in payload and (
        park.keys() != {'launch_id', 'resume_note'}
        or any(not isinstance(value, str) or not value for value in park.values())
    ):
        raise LaneLogError('invalid imported PARK receipt')
    if 'terminal' in payload:
        park = None  # The first later acceptance supersedes an earlier PARK.
    if 'resume_note' in payload:
        park = {key: payload[key] for key in ('launch_id', 'resume_note')}
    if destination == 'FREE':
        return Snapshot(seq, evidence=payload.get('evidence'), park=park)

    changes = {key: value for key, value in payload.items() if key != 'resume_note'}
    changes.update(
        seq=seq, phase=destination or current.retiring_from, park=park,
        intent=payload.get('intent'), retiring_from=current.phase if destination == 'RETIRING' else None,
    )
    if 'proof' in payload:
        changes['reason'] = None
    if destination == 'RETIRING':
        changes['evidence'] = None
    return replace(current, **changes)


def _invalid_constant(value):
    raise LaneLogError(f'invalid JSON constant: {value}')


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise LaneLogError(f'duplicate event member: {key}')
        result[key] = value
    return result


def _decode(line):
    return json.loads(line.decode('utf-8'), parse_constant=_invalid_constant,
                      object_pairs_hook=_unique_object)


def _scan(lines):
    current, committed = Snapshot(), 0
    lines = iter(lines)
    for line in lines:
        lf = line.find(b'\n')
        if lf < 0:
            try:
                next(lines)
            except StopIteration:
                break  # Only an unterminated final item is an uncommitted tail.
            raise LaneLogError('unterminated lane record before end of input')
        if lf != len(line) - 1:
            raise LaneLogError('each lane record must be one LF-framed line')
        try:
            current = _apply(current, _decode(line))
        except (ValueError, RecursionError) as exc:
            raise LaneLogError(f'invalid lane record {current.seq + 1}: {exc}') from exc
        committed += len(line)
    return current, committed


def fold(lines):
    """Fold LF-framed byte lines from a binary file or iterable, ignoring a partial tail."""
    return _scan(lines)[0]


class _LockedLog:
    def __init__(self, file):
        self._file = file
        self._owner = current_thread()

    def _read(self):
        if current_thread() is not self._owner:
            raise LaneLogError('lane log must be used on the thread holding the slot lease')
        self._file.seek(0)
        with open(self._file.fileno(), 'rb', closefd=False) as reader:
            return _scan(reader)

    def snapshot(self):
        return self._read()[0]

    def append(self, kind, payload, *, expected_seq):
        current, committed = self._read()
        if expected_seq != current.seq:
            raise LaneLogError(f'stale lane sequence {expected_seq}; current is {current.seq}')
        line = (json.dumps({
            'seq': current.seq + 1,
            'timestamp': datetime.now(timezone.utc).isoformat(),
            'type': kind,
            'payload': payload,
        }, ensure_ascii=False, allow_nan=False, separators=(',', ':')) + '\n').encode('utf-8')
        updated = _apply(current, _decode(line))
        if self._file.tell() != committed:
            self._file.truncate(committed)
        if self._file.write(line) != len(line):
            raise OSError('short lane log write; outcome not committed')
        return updated


@contextmanager
def locked(c, slot, wait_seconds=0):
    """Read and append on the thread holding the existing slot lease."""
    with state.slot_lock(c, slot, wait_seconds, track_holder=False):
        path = state.directory(c) / (state.slot_key(slot) + '.jsonl')
        fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, 'a+b', buffering=0) as file:
            yield _LockedLog(file)
