"""Per-slot lifecycle log. Native actions and proof checks belong to callers."""
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from threading import current_thread

from . import state


class LaneLogError(ValueError):
    """Invalid record or transition; the lane must not be treated as free."""


@dataclass(frozen=True)
class Snapshot:
    seq: int = 0
    slot: str | None = None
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
    shell: dict | None = None
    park: dict | None = None
    released_completion: dict | None = None
    released_merge_attempt: tuple[str, int, str, str, str] | None = None
    retirement_started_seq: int | None = None
    last_event: str | None = None
    origin: str | None = None
    accepted_at: float | None = None
    dispatch_intent_at: float | None = None
    cutover_pad_workspace: str | None = None
    last_event_at: float | None = None

    @property
    def imported(self):
        return self.origin is not None and self.origin.startswith('import_')


def _cutover_workspace_error(c, lane):
    workspace = lane.cutover_pad_workspace
    if workspace is not None and c.get('pad_workspace') != workspace:
        return f'pad_workspace does not match the lane cutover attestation (expected {workspace!r})'
    return None


def _launch_observation(current):
    return {'launch_id': current.launch_id, 'observed_slot': current.slot,
            'observed_seq': current.seq, 'observed_session_id': current.session_id}


def _native_launch_acceptance(current, result):
    """Build an event payload from a correlated Orca result; no receipt is not a refusal."""
    if current.phase != 'DISPATCHING' or not isinstance(result, dict):
        return None
    intent = current.intent
    if intent['mode'] == 'create':
        receipt = result.get('terminal')
        worktree = intent.get('worktree')
        if not _text(worktree) or not isinstance(receipt, dict) or receipt.get('worktreeId') != worktree:
            return None
        terminal, incarnation = receipt.get('handle'), receipt.get('incarnationId')
        source = 'orca_terminal_create'
    else:
        receipt = result.get('send')
        if not isinstance(receipt, dict) or receipt.get('accepted') is not True:
            return None
        prompt = receipt.get('prompt')
        terminal = receipt.get('handle')
        incarnation = prompt.get('processIncarnation') if isinstance(prompt, dict) else None
        if terminal != intent.get('terminal') or incarnation != intent.get('incarnation'):
            return None
        source = 'orca_terminal_send'
    if not _text(terminal) or not _text(incarnation):
        return None
    return _launch_acceptance(current, terminal, incarnation, {'source': source})


def _launch_acceptance(current, terminal, incarnation, proof):
    return {**_launch_observation(current), 'terminal': terminal, 'incarnation': incarnation,
            'evidence': {'disposition': 'DISPATCH-ACCEPTED', 'slot': current.slot,
                         'launch_id': current.launch_id, 'session_id': current.session_id,
                         'intent_seq': current.seq, 'terminal': terminal, 'incarnation': incarnation,
                         'proof': proof}}


def _launch_startup_evidence(current, slot, journal, records):
    """Classify a supplied OMP journal sample; folder/executable checks belong to the observer."""
    if current.phase not in ('DISPATCHING', 'DISPATCHED', 'UNCONFIRMED') or state.slot_key(slot) != current.slot:
        raise LaneLogError('startup evidence requires a dispatch for this slot')
    scope = _launch_observation(current)
    reason = 'no complete startup journal header'
    if journal is not None and not journal.endswith(f'_{current.session_id}.jsonl'):
        reason = 'startup journal names a different session'
    elif journal is not None:
        for record in records:
            if not record.endswith(b'\n'):
                break
            try:
                header = _decode(record)
            except (ValueError, RecursionError):
                reason = 'startup journal unreadable'
                break
            if isinstance(header, dict) and header.get('type') == 'title':
                continue
            if (isinstance(header, dict) and header.get('type') == 'session'
                    and header.get('id') == current.session_id and header.get('cwd') == slot):
                proof = {'source': 'omp_session_header', 'journal': journal, 'session_id': current.session_id}
                if current.phase == 'DISPATCHING' and isinstance(header.get('timestamp'), str):
                    proof['startup_at'] = header['timestamp']
                return 'started', {**scope, 'proof': proof}
            reason = 'startup journal header does not match launch'
            break
    return 'startup_unconfirmed', {**scope, 'reason': reason}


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
    'dispatch_accepted': (('DISPATCHING',), 'DISPATCHED', f'launch_id {_ACCEPTANCE} evidence'),
    'reconcile_dispatch_accepted': (
        ('DISPATCHING',), 'DISPATCHED', f'launch_id {_ACCEPTANCE} evidence'),
    'reconcile_no_dispatch': (('DISPATCHING',), 'FREE', 'launch_id evidence'),
    'started': (('DISPATCHED',), 'STARTED', 'launch_id proof'),
    'startup_unconfirmed': (('DISPATCHED',), 'UNCONFIRMED', 'launch_id reason'),
    'reconcile_started': (('DISPATCHED', 'UNCONFIRMED'), 'STARTED', 'launch_id proof'),
    'reattached': (('STARTED',), 'STARTED', f'launch_id {_ACCEPTANCE} evidence'),
    'parked': (('STARTED',), 'PARKED', 'launch_id resume_note'),
    'retire_intent': (('STARTED', 'PARKED'), 'RETIRING', 'launch_id intent'),
    'settled_outcome': (_POST_DISPATCH, 'SETTLED', 'launch_id evidence'),
    'reconcile_retirement_aborted': (('RETIRING',), None, 'launch_id evidence'),
    'record_residue': (('SETTLED',), 'RESIDUE', 'launch_id shell'),
    'release': (('SETTLED', 'RESIDUE'), 'FREE', 'launch_id shell'),
    'reconcile_legacy_accepted': (('LEGACY_UNRESOLVED',), 'DISPATCHED', _LEGACY_ACCEPTANCE),
    'reconcile_legacy_parked': (
        ('LEGACY_UNRESOLVED',), 'PARKED', f'{_LEGACY_ACCEPTANCE} proof resume_note'),
    'reconcile_legacy_free': (('LEGACY_UNRESOLVED',), 'FREE', 'evidence'),
}
_OBJECT_FIELDS = {'request', 'intent', 'proof', 'evidence', 'park', 'shell'}
_SHELL_STATES = {'record_residue': ('RESIDUE',), 'release': ('CLEAN', 'WITNESSED-CLOSED')}


def _text(value):
    return isinstance(value, str) and bool(value)


def _validate_action(current, slot, kind, payload):
    if 'request' in payload:
        request = payload['request']
        argv = request.get('argv')
        authority = request.get('authority')
        if (not isinstance(argv, list) or not argv or not all(_text(arg) for arg in argv)
                or not _text(request.get('journal_dir'))
                or not isinstance(authority, dict) or not authority):
            raise LaneLogError('request requires argv, journal_dir and authority')
        if 'pad_workspace' in request and not _text(request['pad_workspace']):
            raise LaneLogError('request Pad workspace must be nonempty text')
        if 'auto_merge' in request and type(request['auto_merge']) is not bool:
            raise LaneLogError('request auto_merge must be a boolean')
        pad_ids = ('pad_workspace_id', 'pad_item_id')
        if any(key in request for key in pad_ids) and not all(_text(request.get(key)) for key in pad_ids):
            raise LaneLogError('request requires both Pad workspace and item IDs')
        session_option = False
        for index in range(1, len(argv)):
            arg = argv[index]
            if arg == '--':
                break
            if arg == '--session-id':
                if session_option or index + 1 == len(argv) or argv[index + 1] != payload['session_id']:
                    raise LaneLogError('request argv must name exactly the reserved session')
                session_option = True
            elif arg.startswith('--session-id='):
                raise LaneLogError('request argv must name exactly the reserved session')
        if not session_option:
            raise LaneLogError('request argv must name exactly the reserved session')
    if 'intent' not in payload:
        return
    intent = payload['intent']
    if intent.get('slot') != slot or intent.get('session_id') != current.session_id:
        raise LaneLogError('intent must name the exact slot and session')
    mode = intent.get('mode')
    if kind == 'dispatch_intent':
        if mode not in ('create', 'reuse'):
            raise LaneLogError('dispatch intent requires create or reuse mode')
        if mode == 'reuse' and not all(_text(intent.get(key)) for key in ('terminal', 'incarnation')):
            raise LaneLogError('reuse requires exact terminal and incarnation')
    elif (mode not in ('exit', 'close') or intent.get('terminal') != current.terminal
          or intent.get('incarnation') != current.incarnation):
        raise LaneLogError('exit intent must name the exact terminal and incarnation')
    elif mode == 'close' and not all(isinstance(intent.get(key), dict) and intent[key]
                                    for key in ('process', 'completion', 'lease_cutoff')):
        raise LaneLogError('close intent requires process, completion and lease cutoff evidence')


def _validate_observation(current, observation, slot):
    if observation.get('observed_slot') != slot:
        raise LaneLogError('observation names a different slot')
    observed_seq = observation.get('observed_seq')
    if type(observed_seq) is not int or observed_seq != current.seq:
        raise LaneLogError(f'observation must follow the committed event at seq {current.seq}')


def _validate_exact(current, observation):
    if any(observation.get(key) != getattr(current, key)
           for key in ('session_id', 'terminal', 'incarnation')):
        raise LaneLogError('exact observation session, terminal and incarnation required')
    proof = observation.get('proof')
    if not isinstance(proof, dict) or not proof:
        raise LaneLogError('exact observation proof required')


def _reattached_request(current, argv, identity):
    old = current.request['argv']
    split = next((i for i, arg in enumerate(old) if arg in ('--session-id', '--resume')), None)
    if (split is None or not isinstance(argv, list) or not all(_text(arg) for arg in argv)
            or len(argv) not in (split + 2, split + 3) or argv[:split] != old[:split]
            or argv[split] != '--resume' or (len(argv) == split + 3 and not argv[-1].startswith('@'))):
        raise LaneLogError('reattach requires unchanged launch settings and exactly --resume JOURNAL with at most one @argument')
    journal = Path(argv[split + 1])
    if (journal.parent != Path(current.request['journal_dir'])
            or not journal.name.endswith(f'_{current.session_id}.jsonl')):
        raise LaneLogError('reattach requires the exact session journal directly in the launch journal directory')
    if not isinstance(identity, list) or len(identity) != 4 or any(type(n) is not int for n in identity):
        raise LaneLogError('reattach requires a four-integer executable file identity')
    return {**current.request, 'argv': argv,
            'authority': {**current.request['authority'], 'file_identity': identity}}


def _validate_reattachment(current, payload):
    evidence = payload['evidence']
    expected = {'disposition': 'RESUMED', 'slot': current.slot, 'launch_id': current.launch_id,
                'session_id': current.session_id, 'terminal': payload['terminal'],
                'incarnation': payload['incarnation'],
                'previous': {'terminal': current.terminal, 'incarnation': current.incarnation}}
    if any(evidence.get(key) != value for key, value in expected.items()):
        raise LaneLogError('reattach evidence must name the exact launch, session, and previous and resumed panes')
    if not isinstance(evidence.get('proof'), dict) or not evidence['proof']:
        raise LaneLogError('reattach requires nonempty proof')
    return _reattached_request(current, evidence.get('argv'), evidence.get('file_identity'))


def _validate_import_resolution(current, evidence, slot):
    # Every import is the first event; pending-input resolution retains its evidence.
    if (evidence.get('slot') != slot or type(evidence.get('import_seq')) is not int
            or evidence['import_seq'] != 1
            or json.dumps(evidence.get('claims'), sort_keys=True)
            != json.dumps(current.evidence, sort_keys=True)):
        raise LaneLogError('legacy resolution must name the exact pending import and claims')


def _apply(current, event):
    if not isinstance(event, dict) or event.keys() != {'slot', 'seq', 'timestamp', 'type', 'payload'}:
        raise LaneLogError('invalid event fields')
    slot = event['slot']
    if not _text(slot) or (current.slot is not None and current.slot != slot):
        raise LaneLogError('event names a different or invalid slot')
    seq = event['seq']
    if type(seq) is not int or seq != current.seq + 1:
        raise LaneLogError('non-contiguous event sequence')
    try:
        stamp = datetime.fromisoformat(event['timestamp'])
    except (TypeError, ValueError) as exc:
        raise LaneLogError('invalid event timestamp') from exc
    if stamp.utcoffset() != timedelta(0):
        raise LaneLogError('event timestamp must be UTC')
    event_at = stamp.timestamp()
    kind = event['type']
    if not isinstance(kind, str) or kind not in _TRANSITIONS:
        raise LaneLogError('unknown event type')
    sources, destination, fields = _TRANSITIONS[kind]
    if current.phase not in sources or (kind.startswith('import_') and current.seq != 0):
        raise LaneLogError(f'{kind} is not allowed from {current.phase} at seq {current.seq}')

    payload = event['payload']
    required = set(fields.split())
    if required & {'evidence', 'proof', 'terminal', 'resume_note'} or kind == 'startup_unconfirmed':
        required.update(('observed_slot', 'observed_seq'))
        if current.session_id is not None:
            required.add('observed_session_id')
    allowed = required | {'park'} if kind.startswith('import_') else required
    if not isinstance(payload, dict) or not required <= payload.keys() <= allowed:
        raise LaneLogError(f'invalid {kind} payload fields')
    for key, value in payload.items():
        if key == 'observed_seq':
            _validate_observation(current, payload, slot)
        elif key == 'observed_session_id':
            if value != current.session_id:
                raise LaneLogError('observation names a different session')
        elif not isinstance(value, dict if key in _OBJECT_FIELDS else str) or not value:
            raise LaneLogError(f'invalid {kind} payload: {key}')
    if 'launch_id' in required and current.launch_id is not None:
        if payload['launch_id'] != current.launch_id:
            raise LaneLogError('event names a different launch')

    _validate_action(current, slot, kind, payload)
    if kind in ('reconcile_legacy_accepted', 'reconcile_legacy_parked'):
        evidence = payload['evidence']
        _validate_import_resolution(current, evidence, slot)
        identity = ('launch_id', 'ref', 'session_id', 'terminal', 'incarnation')
        if (any(evidence.get(key) != payload[key] for key in identity)
                or not isinstance(evidence.get('proof'), dict) or not evidence['proof']):
            raise LaneLogError('legacy ownership evidence must name the adopted identity')
        if kind == 'reconcile_legacy_parked':
            if (evidence.get('resume_note') != payload['resume_note']
                    or any(payload['proof'].get(key) != payload[key] for key in identity)):
                raise LaneLogError('legacy startup and PARK evidence must name the adopted attempt')
    if kind in ('dispatch_accepted', 'reconcile_dispatch_accepted', 'reconcile_no_dispatch'):
        evidence = payload['evidence']
        if (evidence.get('slot') != slot or evidence.get('session_id') != current.session_id
                or evidence.get('launch_id') != current.launch_id
                or type(evidence.get('intent_seq')) is not int or evidence['intent_seq'] != current.seq
                or not isinstance(evidence.get('proof'), dict) or not evidence['proof']):
            raise LaneLogError('dispatch evidence must name the exact pending intent and include proof')
        disposition = 'DISPATCH-NOT-APPLIED' if kind == 'reconcile_no_dispatch' else 'DISPATCH-ACCEPTED'
        if evidence.get('disposition') != disposition:
            raise LaneLogError(f'dispatch evidence requires {disposition}')
        if disposition == 'DISPATCH-ACCEPTED' and any(
            evidence.get(key) != payload[key] for key in ('terminal', 'incarnation')
        ):
            raise LaneLogError('acceptance evidence must name the accepted terminal and incarnation')
    cutover_pad_workspace = current.cutover_pad_workspace
    if kind in ('reconcile_legacy_free', 'import_free'):
        dispositions = {
            'reconcile_legacy_free': ('NO-LEGACY-OCCUPANCY',),
            'import_free': ('NO-LEGACY-OCCUPANCY', 'LEGACY-RELEASED'),
        }[kind]
        evidence = payload['evidence']
        fields = {'disposition', 'proof'}
        if kind == 'reconcile_legacy_free':
            fields.update(('slot', 'import_seq', 'claims'))
        if (evidence.keys() != fields or evidence['disposition'] not in dispositions
                or not isinstance(evidence['proof'], dict) or not evidence['proof']):
            raise LaneLogError(f'{kind} requires {" or ".join(dispositions)} with proof')
        if kind == 'reconcile_legacy_free':
            _validate_import_resolution(current, evidence, slot)
        elif evidence['disposition'] == 'LEGACY-RELEASED':
            cutover_pad_workspace = evidence['proof'].get('pad_workspace')
            if not _text(cutover_pad_workspace):
                raise LaneLogError('LEGACY-RELEASED requires an attested Pad workspace')
    if kind == 'resolve_legacy_input':
        evidence = payload['evidence']
        if (evidence.get('disposition') not in ('not_applied', 'applied_and_settled')
                or not isinstance(evidence.get('proof'), dict) or not evidence['proof']):
            raise LaneLogError('legacy native input requires a settled disposition and proof')
        _validate_import_resolution(current, evidence, slot)
        return replace(current, seq=seq, phase=destination, input_resolution=evidence,
                       last_event=kind, last_event_at=event_at)
    if kind in ('settled_outcome', 'reconcile_retirement_aborted'):
        evidence = payload['evidence']
        _validate_exact(current, evidence)
        disposition = evidence.get('disposition')
        if kind == 'settled_outcome':
            if disposition != 'EXITED' and not (
                disposition == 'NEVER-STARTED' and current.phase in ('DISPATCHED', 'UNCONFIRMED')
            ):
                raise LaneLogError('settled outcome requires EXITED or an accepted NEVER-STARTED')
        else:
            if disposition != 'EXIT-NOT-APPLIED':
                raise LaneLogError('abort requires EXIT-NOT-APPLIED')
            intent_seq = evidence.get('intent_seq')
            if type(intent_seq) is not int or intent_seq != current.seq:
                raise LaneLogError('abort receipt must name the pending exit intent sequence')
    if kind in _SHELL_STATES:
        shell = payload['shell']
        _validate_exact(current, shell)
        _validate_observation(current, shell, slot)
        if shell.get('state') not in _SHELL_STATES[kind]:
            raise LaneLogError('shell observation cannot establish this transition')
    if current.phase == 'DISPATCHING' and 'terminal' in payload and current.intent['mode'] == 'reuse':
        if any(payload[key] != current.intent[key] for key in ('terminal', 'incarnation')):
            raise LaneLogError('acceptance does not match the reused terminal incarnation')

    park = payload.get('park', current.park)
    if 'park' in payload and (
        park.keys() != {'launch_id', 'resume_note'}
        or any(not isinstance(value, str) or not value for value in park.values())
    ):
        raise LaneLogError('invalid imported PARK receipt')
    if kind in ('dispatch_accepted', 'reconcile_dispatch_accepted'):
        park = None  # A newly reserved successor has been accepted.
    if 'resume_note' in payload:
        park = {key: payload[key] for key in ('launch_id', 'resume_note')}
    origin = current.origin or kind
    released_completion = current.released_completion
    released_merge_attempt = current.released_merge_attempt
    if kind == 'release':
        released_merge_attempt = None
        released_completion = current.evidence.get('completion')
        if released_completion and released_completion.get('kind') == 'park':
            # Recover the Fleet branch and Pad identity from the retired launch,
            # including for older logs and cross-repo PARK.
            released_completion = {**released_completion, **{
                key: current.request.get(key) for key in ('branch', 'pad_workspace_id', 'pad_item_id')
            }}
            if 'base_head' in current.request:
                released_completion.update(base_head=current.request['base_head'],
                                           repo_id=current.request['repo_id'])
        if (released_completion and released_completion.get('kind') == 'merge'
                and 'attestation' not in released_completion
                and current.evidence['proof'].get('source') in
                ('orca_terminal_wait', 'orca_local_roster_and_process_exit')
                and current.retirement_started_seq is not None):
            # Reconstruct the original thread scope even for already-released logs.
            released_merge_attempt = (current.launch_id, current.retirement_started_seq,
                                      current.session_id, current.terminal, current.incarnation)
    elif kind in ('dispatch_accepted', 'reconcile_dispatch_accepted'):
        released_completion = None
        released_merge_attempt = None
    if destination == 'FREE':
        return Snapshot(seq, slot=slot,
                        evidence=current.evidence if kind == 'release' else payload.get('evidence'),
                        shell=payload.get('shell'), park=park, released_completion=released_completion,
                        released_merge_attempt=released_merge_attempt,
                        last_event=kind, last_event_at=event_at, origin=origin,
                        cutover_pad_workspace=cutover_pad_workspace)

    if kind == 'reserve':
        return Snapshot(seq, slot=slot, phase=destination, park=park, released_completion=released_completion,
                        released_merge_attempt=released_merge_attempt,
                        last_event=kind, last_event_at=event_at, origin=origin,
                        cutover_pad_workspace=cutover_pad_workspace, **payload)
    changes = {key: value for key, value in payload.items()
               if key != 'resume_note' and not key.startswith('observed_')}
    changes.update(
        seq=seq, slot=slot, phase=destination or current.retiring_from, park=park, last_event=kind, origin=origin,
        released_completion=released_completion, last_event_at=event_at,
        intent=payload.get('intent'), retiring_from=current.phase if destination == 'RETIRING' else None,
    )
    if kind == 'reattached':
        changes['request'] = _validate_reattachment(current, payload)
    if kind == 'dispatch_intent':
        changes['dispatch_intent_at'] = event_at
    if kind in ('dispatch_accepted', 'reconcile_dispatch_accepted'):
        accepted_at = event_at
        if (kind == 'reconcile_dispatch_accepted' and current.intent['mode'] == 'create'
                and current.request.get('pty_process') == 'exec-omp'):
            try:
                startup = datetime.fromisoformat(payload['evidence']['proof'].get('startup_at'))
            except (TypeError, ValueError):
                raise LaneLogError('recovered create requires the exact OMP startup timestamp') from None
            if (startup.utcoffset() != timedelta(0)
                    or not current.dispatch_intent_at <= startup.timestamp() <= accepted_at):
                raise LaneLogError('recovered create requires intent <= UTC startup <= recovery append')
            accepted_at = startup.timestamp()
        changes['accepted_at'] = accepted_at
    if 'proof' in payload:
        changes['reason'] = None
    if destination == 'RETIRING':
        changes['evidence'] = None
        changes['retirement_started_seq'] = current.seq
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


def _scan(lines, slot=None):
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
            event = _decode(line)
            if slot is not None and isinstance(event, dict) and event.get('slot') != slot:
                raise LaneLogError('record does not belong to the locked slot')
            current = _apply(current, event)
        except (ValueError, RecursionError) as exc:
            raise LaneLogError(f'invalid lane record {current.seq + 1}: {exc}') from exc
        committed += len(line)
    return current, committed


def fold(lines):
    """Fold LF-framed byte lines from a binary file or iterable, ignoring a partial tail."""
    return _scan(lines)[0]


def read_snapshot(c, slot):
    """Read an existing log under its slot lease without creating or repairing it."""
    with state.read_slot_lock(c, slot):
        return observe_snapshot(c, slot)


def observe_snapshot(c, slot):
    """Find a candidate from committed records; revalidate under its lease before acting."""
    key = state.slot_key(slot)
    with state.open_regular_read(Path(c['_state']) / (key + '.jsonl')) as file:
        return _scan(file, key)[0]


class _LockedLog:
    def __init__(self, file, slot):
        self._file = file
        self._slot = slot
        self._pid = os.getpid()
        self._owner = current_thread()

    def _read(self):
        if os.getpid() != self._pid:
            raise LaneLogError('lane log must be used in the process holding the slot lease')
        if current_thread() is not self._owner:
            raise LaneLogError('lane log must be used on the thread holding the slot lease')
        self._file.seek(0)
        with open(self._file.fileno(), 'rb', closefd=False) as reader:
            return _scan(reader, self._slot)

    def snapshot(self):
        return self._read()[0]

    def append(self, kind, payload, *, expected_seq):
        current, committed = self._read()
        if expected_seq != current.seq:
            raise LaneLogError(f'stale lane sequence {expected_seq}; current is {current.seq}')
        line = (json.dumps({
            'slot': self._slot,
            'seq': current.seq + 1,
            'timestamp': datetime.now(timezone.utc).isoformat(),
            'type': kind,
            'payload': payload,
        }, allow_nan=False, separators=(',', ':')) + '\n').encode('ascii')
        updated = _apply(current, _decode(line))
        if self._file.tell() != committed:
            self._file.truncate(committed)
        if self._file.write(line) != len(line):
            raise OSError('short lane log write; outcome not committed')
        return updated


@contextmanager
def locked(c, slot, wait_seconds=0, *, existing=False, operation=None):
    """Read and append in the process and thread holding the existing slot lease.

    Pass an operation to publish advisory holder metadata. No fork without exec
    while a slot lease is held.
    """
    with state.slot_lock(c, slot, wait_seconds, operation=operation,
                         track_holder=operation is not None, existing=existing):
        key = state.slot_key(slot)
        path = state.directory(c) / (key + '.jsonl')
        flags = os.O_APPEND | os.O_RDWR
        fd = (state.open_private_regular(path, flags) if existing else
              os.open(path, flags | os.O_CREAT, 0o600))
        with os.fdopen(fd, 'a+b', buffering=0) as file:
            yield _LockedLog(file, key)
