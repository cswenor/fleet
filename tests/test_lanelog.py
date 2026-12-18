from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from fleet import lanelog, state


IDENTITY = {'launch_id': 'A', 'ref': 'TASK-1', 'session_id': 'uuid-A',
            'request': {'argv': ['omp', '--session-id', 'uuid-A'], 'journal_dir': '/journals',
                        'authority': {'executable': '/bin/omp'}}}
EXACT = {'launch_id': 'A', 'evidence': {'receipt': 'exact'}}
NO_DISPATCH = {'launch_id': 'A', 'evidence': {
    'disposition': 'DISPATCH-NOT-APPLIED', 'proof': {'request': 'cannot still apply'},
}}
SLOT_A = state.slot_key('/lane-a')
LEGACY_FREE = {'evidence': {
    'disposition': 'NO-LEGACY-OCCUPANCY', 'proof': {'all_claims': 'stale pointers'},
}}
LEGACY_CLAIMS = {'legacy': {'session_id': 'no-known-launch-id'}}
PENDING_CLAIMS = {'legacy': {'exit': 'attempted', 'session_id': 'uuid-A'}}


def resolves_import(payload, claims=LEGACY_CLAIMS):
    return payload | {'evidence': payload['evidence'] | {
        'slot': SLOT_A, 'import_seq': 1, 'claims': claims,
    }}


def acceptance(launch='A', terminal='pane', incarnation='incarnation'):
    return {'launch_id': launch, 'terminal': terminal, 'incarnation': incarnation}


def accepted(launch='A', terminal='pane', incarnation='incarnation'):
    identity = acceptance(launch, terminal, incarnation)
    return identity | {'evidence': identity | {
        'session_id': f'uuid-{launch}', 'disposition': 'DISPATCH-ACCEPTED',
        'proof': {'native': 'exact'},
    }}


ACCEPTED = accepted()


def outcome(disposition, launch='A'):
    return {'launch_id': launch, 'evidence': {
        'session_id': f'uuid-{launch}', 'terminal': 'pane', 'incarnation': 'incarnation',
        'disposition': disposition, 'proof': {'native': 'exact'},
    }}


def shell_observation(state, launch='A'):
    return {'launch_id': launch, 'shell': {
        'session_id': f'uuid-{launch}', 'terminal': 'pane', 'incarnation': 'incarnation',
        'state': state, 'proof': {'observation': 'exact'},
    }}


EXITED = outcome('EXITED')
RESIDUE = shell_observation('RESIDUE')
CLEAN = shell_observation('CLEAN')
CLOSED = shell_observation('WITNESSED-CLOSED')
ABORTED = outcome('EXIT-NOT-APPLIED')
NEVER_STARTED = outcome('NEVER-STARTED')
PROVEN = {'launch_id': 'A', 'proof': {'journal': 'uuid-A'}}
PARK = {'launch_id': 'A', 'resume_note': 'pad-comment'}
ADOPTED = {key: value for key, value in (IDENTITY | acceptance()).items() if key != 'request'}
ADOPTION = resolves_import(IDENTITY | acceptance() | {
    'evidence': ADOPTED | {'proof': {'ownership': 'exact'}},
})
ADOPTION_PARKED = ADOPTION | PARK | {
    'evidence': ADOPTION['evidence'] | PARK,
    'proof': ADOPTED | PROVEN['proof'],
}

# Independent expected transition matrix: entry order gives the starting prefix.
PREFIXES = {
    'empty': (),
    'FREE': ('import_free',),
    'RESERVED': ('reserve',),
    'DISPATCHING': ('reserve', 'dispatch_intent'),
    'DISPATCHED': ('reserve', 'dispatch_intent', 'dispatch_accepted'),
    'UNCONFIRMED': ('reserve', 'dispatch_intent', 'dispatch_accepted', 'startup_unconfirmed'),
    'STARTED': ('reserve', 'dispatch_intent', 'dispatch_accepted', 'started'),
    'PARKED': ('reserve', 'dispatch_intent', 'dispatch_accepted', 'started', 'parked'),
    'RETIRING': ('reserve', 'dispatch_intent', 'dispatch_accepted', 'started', 'retire_intent'),
    'parked-retiring': ('reserve', 'dispatch_intent', 'dispatch_accepted', 'started', 'parked',
                        'retire_intent'),
    'RESIDUE': ('reserve', 'dispatch_intent', 'dispatch_accepted', 'started', 'retire_intent',
                'settled_outcome', 'record_residue'),
    'SETTLED': ('reserve', 'dispatch_intent', 'dispatch_accepted', 'started', 'retire_intent',
                'settled_outcome'),
    'LEGACY_UNRESOLVED': ('import_unresolved',),
    'LEGACY_INPUT_PENDING': ('import_pending_input',),
}
CASES = {
    'import_free': (LEGACY_FREE, {'empty': 'FREE'}),
    'import_unresolved': ({'evidence': LEGACY_CLAIMS},
                          {'empty': 'LEGACY_UNRESOLVED'}),
    'import_pending_input': ({'evidence': PENDING_CLAIMS},
                             {'empty': 'LEGACY_INPUT_PENDING'}),
    'resolve_legacy_input': ({'evidence': {'disposition': 'not_applied',
                                          'slot': SLOT_A, 'import_seq': 1,
                                          'claims': PENDING_CLAIMS,
                                          'proof': {'request': 'cannot still apply'}}},
                             {'LEGACY_INPUT_PENDING': 'LEGACY_UNRESOLVED'}),
    'reserve': (IDENTITY, {'empty': 'RESERVED', 'FREE': 'RESERVED'}),
    'cancel_reservation': ({'launch_id': 'A', 'reason': 'no input intent'}, {'RESERVED': 'FREE'}),
    'dispatch_intent': ({'launch_id': 'A', 'intent': {'mode': 'create'}},
                        {'RESERVED': 'DISPATCHING'}),
    'dispatch_accepted': (ACCEPTED, {'DISPATCHING': 'DISPATCHED'}),
    'reconcile_dispatch_accepted': (ACCEPTED, {'DISPATCHING': 'DISPATCHED'}),
    'reconcile_no_dispatch': (NO_DISPATCH, {'DISPATCHING': 'FREE'}),
    'started': (PROVEN, {'DISPATCHED': 'STARTED'}),
    'startup_unconfirmed': ({'launch_id': 'A', 'reason': 'journal enumeration: EIO'},
                            {'DISPATCHED': 'UNCONFIRMED'}),
    'reconcile_started': (PROVEN, {'DISPATCHED': 'STARTED', 'UNCONFIRMED': 'STARTED'}),
    'parked': (PARK, {'STARTED': 'PARKED'}),
    'retire_intent': ({'launch_id': 'A', 'intent': {
        'mode': 'exit', 'terminal': 'pane', 'incarnation': 'incarnation'}},
                      {'STARTED': 'RETIRING', 'PARKED': 'RETIRING'}),
    'settled_outcome': (EXITED, dict.fromkeys(('DISPATCHED', 'UNCONFIRMED', 'STARTED', 'PARKED',
                                              'RETIRING', 'parked-retiring'), 'SETTLED')),
    'reconcile_retirement_aborted': (ABORTED, {'RETIRING': 'STARTED', 'parked-retiring': 'PARKED'}),
    'record_residue': (RESIDUE, {'SETTLED': 'RESIDUE'}),
    'release': (CLEAN, {'SETTLED': 'FREE', 'RESIDUE': 'FREE'}),
    'reconcile_legacy_accepted': (ADOPTION, {'LEGACY_UNRESOLVED': 'DISPATCHED'}),
    'reconcile_legacy_parked': (ADOPTION_PARKED, {'LEGACY_UNRESOLVED': 'PARKED'}),
    'reconcile_legacy_free': (resolves_import(LEGACY_FREE), {'LEGACY_UNRESOLVED': 'FREE'}),
}


def observed(payload, seq, kind=None, *, slot=SLOT_A):
    if 'intent' in payload:
        return payload | {'intent': {'slot': slot, 'session_id': f'uuid-{payload["launch_id"]}'}
                          | payload['intent']}
    scope = {'observed_slot': slot, 'observed_seq': seq}
    if 'shell' in payload:
        return payload | {'shell': payload['shell'] | scope}
    if {'evidence', 'proof', 'terminal', 'resume_note'} & payload.keys() or kind == 'startup_unconfirmed':
        if 'launch_id' in payload and not kind.startswith('reconcile_legacy_'):
            scope['observed_session_id'] = f'uuid-{payload["launch_id"]}'
        if kind in ('dispatch_accepted', 'reconcile_dispatch_accepted', 'reconcile_no_dispatch'):
            receipt = {'slot': slot, 'intent_seq': seq, 'session_id': scope['observed_session_id'],
                       'launch_id': payload['launch_id']}
            payload = payload | {'evidence': receipt | payload['evidence']}
        return payload | scope
    return payload


def abort_receipt(intent_seq):
    return ABORTED | {'evidence': ABORTED['evidence'] | {'intent_seq': intent_seq}}


def append_fixture(lane, kind, payload, *, expected_seq):
    return lane.append(kind, observed(payload, expected_seq, kind), expected_seq=expected_seq)


def record(seq, kind, payload=None, *, slot=SLOT_A, **fields):
    value = CASES[kind][0] if payload is None else payload
    if payload is None and kind == 'reconcile_retirement_aborted':
        value = abort_receipt(seq - 1)
    return encode(seq, kind, observed(value, seq - 1, kind, slot=slot), slot=slot, **fields)


def encode(seq, kind, payload, *, slot=SLOT_A, **fields):
    return (json.dumps({'slot': slot, 'seq': seq, 'timestamp': '2026-12-12T00:00:00+00:00',
                        'type': kind, 'payload': payload} | fields)
            + '\n').encode()


def log_bytes(kinds):
    return b''.join(record(seq, kind) for seq, kind in enumerate(kinds, 1))


def fold(data):
    return lanelog.fold(io.BytesIO(data))


class LaneLogTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = {'_state': temp.name}
        self.slot = '/lane-a'
        self.path = self.root / (state.slot_key(self.slot) + '.jsonl')

    def _launch_intent(self, lane, mode):
        reserved = lane.append('reserve', IDENTITY, expected_seq=0)
        intent = {'mode': mode, 'slot': SLOT_A, 'session_id': reserved.session_id,
                  'worktree': 'scratch-worktree'}
        if mode == 'reuse':
            intent.update(terminal='scratch-pane', incarnation='scratch-incarnation')
        return lane.append('dispatch_intent', {'launch_id': reserved.launch_id, 'intent': intent},
                           expected_seq=reserved.seq)

    def test_launch_records_fold_across_each_crash_boundary(self):
        # Stock Orca 1.4.305 result shapes, reduced to consumed fields and
        # normalized identities (see the design's receipt probe).
        receipts = {
            'create': {'terminal': {'handle': 'scratch-pane', 'incarnationId': 'scratch-incarnation',
                                    'worktreeId': 'scratch-worktree'}},
            'reuse': {'send': {'handle': 'scratch-pane', 'accepted': True,
                              'prompt': {'processIncarnation': 'scratch-incarnation'}}},
        }
        for mode, receipt in receipts.items():
            with self.subTest(mode=mode):
                self.path.write_bytes(b'')
                with lanelog.locked(self.config, self.slot) as lane:
                    pending = self._launch_intent(lane, mode)
                    payload = lanelog._native_launch_acceptance(pending, receipt)
                    accepted = lane.append('dispatch_accepted', payload, expected_seq=pending.seq)
                    title = b'{"type":"title","title":"scratch"}\n'
                    header = json.dumps({'type': 'session', 'id': accepted.session_id,
                                         'cwd': self.slot}).encode() + b'\n'
                    kind, startup = lanelog._launch_startup_evidence(
                        accepted, self.slot, f'log_{accepted.session_id}.jsonl', (title, header))
                    lane.append(kind, startup, expected_seq=accepted.seq)
                committed = b''
                for line, (before, after) in zip(self.path.read_bytes().splitlines(keepends=True), (
                    ('FREE', 'RESERVED'), ('RESERVED', 'DISPATCHING'),
                    ('DISPATCHING', 'DISPATCHED'), ('DISPATCHED', 'STARTED'),
                ), strict=True):
                    self.assertEqual(fold(committed + line[:-1]).phase, before)
                    committed += line
                    self.assertEqual(fold(committed).phase, after)
                final = fold(committed)
                self.assertEqual((final.launch_id, final.session_id, final.terminal, final.incarnation),
                                 ('A', 'uuid-A', 'scratch-pane', 'scratch-incarnation'))

    def test_unavailable_or_mismatched_native_reply_leaves_exact_intent(self):
        receipts = {
            'create': (None, {'terminal': {}},
                       {'terminal': {'handle': 'scratch-pane', 'incarnationId': 'scratch-incarnation',
                                     'worktreeId': 'other-worktree'}}),
            'reuse': (None, {'send': {'handle': 'scratch-pane', 'accepted': True}},
                      {'send': {'handle': 'scratch-pane', 'accepted': True,
                                'prompt': {'processIncarnation': 'replacement'}}}),
        }
        for mode, failures in receipts.items():
            self.path.write_bytes(b'')
            with lanelog.locked(self.config, self.slot) as lane:
                pending = self._launch_intent(lane, mode)
                for result in failures:
                    with self.subTest(mode=mode, result=result):
                        self.assertIsNone(lanelog._native_launch_acceptance(pending, result))
                with self.assertRaisesRegex(lanelog.LaneLogError, 'reserve is not allowed from DISPATCHING'):
                    lane.append('reserve', IDENTITY | {'launch_id': 'B'}, expected_seq=pending.seq)
                self.assertEqual(lane.snapshot(), pending)
                self.assertEqual((pending.phase, pending.launch_id, pending.session_id),
                                 ('DISPATCHING', 'A', 'uuid-A'))

    def test_startup_evidence_does_not_promote_incomplete_or_foreign_samples(self):
        valid = b'{"type":"session","id":"uuid-A","cwd":"/lane-a"}\n'
        for journal, records in ((None, ()), ('log_uuid-B.jsonl', (valid,)),
                                 ('log_uuid-A.jsonl', (valid[:-1],)),
                                 ('log_uuid-A.jsonl', (valid.replace(b'/lane-a', b'/lane-b'),)),
                                 ('log_uuid-A.jsonl', (b'\xff\n',))):
            with self.subTest(journal=journal, records=records):
                self.path.write_bytes(b'')
                with lanelog.locked(self.config, self.slot) as lane:
                    pending = self._launch_intent(lane, 'create')
                    payload = lanelog._native_launch_acceptance(pending, {
                        'terminal': {'handle': 'scratch-pane', 'incarnationId': 'scratch-incarnation',
                                     'worktreeId': 'scratch-worktree'},
                    })
                    accepted = lane.append('dispatch_accepted', payload, expected_seq=pending.seq)
                    kind, observation = lanelog._launch_startup_evidence(accepted, self.slot, journal, records)
                    self.assertEqual(lane.append(kind, observation, expected_seq=accepted.seq).phase,
                                     'UNCONFIRMED')

    def test_allowed_and_refused_from_every_phase(self):
        for origin, prefix in PREFIXES.items():
            data = log_bytes(prefix)
            for kind, (payload, allowed) in CASES.items():
                with self.subTest(origin=origin, event=kind):
                    seq = len(prefix)
                    if kind == 'reconcile_retirement_aborted':
                        payload = abort_receipt(seq)
                    line = record(seq + 1, kind, payload)
                    self.path.write_bytes(data)
                    with lanelog.locked(self.config, self.slot) as lane:
                        if origin in allowed:
                            append_fixture(lane, kind, payload, expected_seq=seq)
                            result = lane.snapshot()
                            self.assertEqual((result.phase, result.seq), (allowed[origin], seq + 1))
                        else:
                            with self.assertRaisesRegex(lanelog.LaneLogError, 'is not allowed'):
                                append_fixture(lane, kind, payload, expected_seq=seq)
                            with self.assertRaisesRegex(lanelog.LaneLogError, 'is not allowed'):
                                fold(data + line)
                            self.assertEqual(self.path.read_bytes(), data)

    def test_every_byte_cut_keeps_last_complete_event_and_can_append(self):
        # Both replay and a fresh append must project the same acceptance timestamp.
        clock = self.enterContext(patch('fleet.lanelog.datetime', wraps=datetime))
        clock.now.return_value = datetime.fromisoformat('2026-12-12T00:00:00+00:00')
        kinds = (*PREFIXES['PARKED'], 'retire_intent', 'settled_outcome', 'release')
        committed = b''
        for seq, kind in enumerate(kinds, 1):
            payload = CLOSED if kind == 'release' else CASES[kind][0]
            line = record(seq, kind, payload)
            before, after = fold(committed), fold(committed + line)
            for cut in range(len(line)):
                with self.subTest(event=kind, cut=cut):
                    self.path.write_bytes(committed + line[:cut])
                    with lanelog.locked(self.config, self.slot) as lane:
                        self.assertEqual(lane.snapshot(), before)
                        append_fixture(lane, kind, payload, expected_seq=seq - 1)
                        self.assertEqual(lane.snapshot(), after)
                    self.assertTrue(self.path.read_bytes().startswith(committed))
            committed += line

    def test_iterable_framing_cannot_hide_complete_records(self):
        data = record(1, 'import_free') + record(2, 'reserve').replace(b'{', b'{\r', 1)
        self.assertEqual(fold(data).phase, 'RESERVED')
        with self.assertRaisesRegex(lanelog.LaneLogError, 'before end of input'):
            lanelog.fold(data.splitlines(keepends=True))
        with self.assertRaisesRegex(lanelog.LaneLogError, 'one LF-framed line'):
            lanelog.fold([data + b'uncommitted'])

    def test_complete_corruption_is_not_a_crash_tail(self):
        prefix = record(1, 'reserve')
        bad = {
            'malformed': b'{\n',
            'wrong_encoding': record(2, 'dispatch_intent').decode().rstrip('\n').encode('utf-16be') + b'\n',
            'invalid_utf8': record(2, 'dispatch_intent').replace(b'create', b'cre\xffate'),
            'gap': record(3, 'dispatch_intent'),
            'duplicate': record(1, 'dispatch_intent'),
            'boolean_sequence': record(True, 'dispatch_intent'),
            'unknown': record(2, 'unknown', {}),
            'timestamp': record(2, 'dispatch_intent', timestamp='2026-12-12T00:00:00'),
            'missing_intent': record(2, 'dispatch_intent', {'launch_id': 'A'}),
            'wrong_attempt': record(2, 'dispatch_intent', {'launch_id': 'B', 'intent': {'mode': 'create'}}),
        }
        for name, line in bad.items():
            with self.subTest(name=name):
                self.path.write_bytes(prefix + line + b'uncommitted')
                with lanelog.locked(self.config, self.slot) as lane:
                    with self.assertRaisesRegex(lanelog.LaneLogError, 'invalid lane record 2'):
                        lane.append('dispatch_intent', CASES['dispatch_intent'][0], expected_seq=1)
                self.assertEqual(self.path.read_bytes(), prefix + line + b'uncommitted')

    def test_sequence_not_wall_clock_orders_events(self):
        data = record(1, 'reserve') + record(2, 'dispatch_intent', timestamp='2025-01-01T00:00:00Z')
        result = fold(data)
        self.assertEqual((result.seq, result.phase), (2, 'DISPATCHING'))

    def test_shell_before_durable_exit_or_residue_cannot_release(self):
        prefix = log_bytes(PREFIXES['RETIRING'])
        settled = record(6, 'settled_outcome')
        residue = record(7, 'record_residue')
        self.path.write_bytes(prefix + settled[:-1])
        with lanelog.locked(self.config, self.slot) as lane:
            with self.assertRaisesRegex(lanelog.LaneLogError, 'is not allowed'):
                append_fixture(lane, 'release', CLEAN, expected_seq=5)
        for data, seq in ((prefix + settled + residue[:-1], 6), (prefix + settled + residue, 7)):
            with self.subTest(seq=seq):
                self.path.write_bytes(data)
                with lanelog.locked(self.config, self.slot) as lane:
                    with self.assertRaisesRegex(lanelog.LaneLogError, 'different slot'):
                        lane.append('release', CLEAN, expected_seq=seq)
                    for stale in (observed(CLEAN, seq - 1), observed(CLEAN, seq + 1)):
                        with self.assertRaisesRegex(lanelog.LaneLogError, 'committed event'):
                            lane.append('release', stale, expected_seq=seq)
                    with self.assertRaisesRegex(lanelog.LaneLogError, 'unknown event type'):
                        lane.append('retire_cleanup_intent', RESIDUE, expected_seq=seq)
                    result = append_fixture(lane, 'release', shell_observation('WITNESSED-CLOSED'),
                                            expected_seq=seq)
                    self.assertEqual(result.phase, 'FREE')
                    self.assertEqual(result.evidence, EXITED['evidence'])

    def test_observations_require_current_sequence_on_append_and_replay(self):
        prefix = log_bytes(PREFIXES['DISPATCHED'])
        self.path.write_bytes(prefix)
        with lanelog.locked(self.config, self.slot) as lane:
            proof = observed(PROVEN, 3, 'started')
            for stale in (PROVEN, proof | {'observed_seq': 2}, proof | {'observed_seq': True}):
                with self.subTest(stale=stale):
                    with self.assertRaises(lanelog.LaneLogError):
                        lane.append('started', stale, expected_seq=3)
                    raw = encode(4, 'started', stale)
                    with self.assertRaises(lanelog.LaneLogError):
                        fold(prefix + raw)
            append_fixture(lane, 'started', PROVEN, expected_seq=3)

    def test_no_dispatch_evidence_cannot_cross_slots_or_sessions(self):
        slot_b = '/lane-b'
        key_b = state.slot_key(slot_b)
        request = IDENTITY['request'] | {'argv': ['omp', '--session-id', 'different']}
        prefix = record(1, 'reserve', IDENTITY | {'session_id': 'different', 'request': request}, slot=key_b)
        prefix += record(2, 'dispatch_intent', CASES['dispatch_intent'][0] | {
            'intent': {'mode': 'create', 'session_id': 'different'}}, slot=key_b)
        path_b = self.root / (key_b + '.jsonl')
        path_b.write_bytes(prefix)
        foreign = observed(NO_DISPATCH, 2, 'reconcile_no_dispatch')
        retargeted = foreign | {'observed_slot': key_b, 'observed_session_id': 'different'}
        local = retargeted | {'evidence': foreign['evidence'] | {
            'slot': key_b, 'session_id': 'different',
        }}
        for rejected in (foreign, foreign | {'observed_session_id': 'different'},
                         foreign | {'observed_slot': key_b}, retargeted,
                         local | {'evidence': local['evidence'] | {'intent_seq': 1}},
                         local | {'evidence': {'proof': {'old': True}}}):
            with self.subTest(rejected=rejected):
                with self.assertRaises(lanelog.LaneLogError):
                    fold(prefix + encode(3, 'reconcile_no_dispatch', rejected, slot=key_b))
                with lanelog.locked(self.config, slot_b) as lane:
                    with self.assertRaises(lanelog.LaneLogError):
                        lane.append('reconcile_no_dispatch', rejected, expected_seq=2)
                    self.assertEqual(lane.snapshot().phase, 'DISPATCHING')
        with lanelog.locked(self.config, slot_b) as lane:
            self.assertEqual(lane.append('reconcile_no_dispatch', local, expected_seq=2).phase, 'FREE')
        self.path.write_bytes(path_b.read_bytes())
        with lanelog.locked(self.config, self.slot) as lane:
            with self.assertRaisesRegex(lanelog.LaneLogError, 'does not belong to the locked slot'):
                lane.snapshot()

    def test_dispatch_acceptance_rejects_mixed_native_receipts(self):
        prefix = log_bytes(PREFIXES['DISPATCHING'])
        for kind in ('dispatch_accepted', 'reconcile_dispatch_accepted'):
            self.path.write_bytes(prefix)
            for key, value in (('launch_id', 'B'), ('session_id', 'uuid-B'),
                               ('terminal', 'B-pane'), ('incarnation', 'B-incarnation'),
                               ('disposition', 'DISPATCH-NOT-APPLIED')):
                mixed = ACCEPTED | {'evidence': ACCEPTED['evidence'] | {key: value}}
                with self.subTest(kind=kind, key=key):
                    with self.assertRaisesRegex(lanelog.LaneLogError, '(dispatch|acceptance) evidence'):
                        fold(prefix + record(3, kind, mixed))
                    with lanelog.locked(self.config, self.slot) as lane:
                        with self.assertRaisesRegex(lanelog.LaneLogError, '(dispatch|acceptance) evidence'):
                            append_fixture(lane, kind, mixed, expected_seq=2)
                        self.assertEqual(lane.snapshot().phase, 'DISPATCHING')

    def test_legacy_exit_cannot_use_the_never_occupied_resolution(self):
        prefix = log_bytes(PREFIXES['LEGACY_UNRESOLVED'])
        exited = {'evidence': EXITED['evidence'] | {'shell': CLEAN['shell']}}
        with self.assertRaisesRegex(lanelog.LaneLogError, 'NO-LEGACY-OCCUPANCY'):
            fold(record(1, 'import_free', exited))
        with lanelog.locked(self.config, self.slot) as lane:
            with self.assertRaisesRegex(lanelog.LaneLogError, 'NO-LEGACY-OCCUPANCY'):
                append_fixture(lane, 'import_free', exited, expected_seq=0)
        self.path.write_bytes(prefix)
        with self.assertRaisesRegex(lanelog.LaneLogError, 'NO-LEGACY-OCCUPANCY'):
            fold(prefix + record(2, 'reconcile_legacy_free', exited))
        with lanelog.locked(self.config, self.slot) as lane:
            with self.assertRaisesRegex(lanelog.LaneLogError, 'NO-LEGACY-OCCUPANCY'):
                append_fixture(lane, 'reconcile_legacy_free', exited, expected_seq=1)
            append_fixture(lane, 'reconcile_legacy_accepted', ADOPTION, expected_seq=1)
            append_fixture(lane, 'settled_outcome', EXITED, expected_seq=2)
            with self.assertRaisesRegex(lanelog.LaneLogError, 'committed event'):
                lane.append('release', observed(CLEAN, 2), expected_seq=3)
            self.assertEqual(append_fixture(lane, 'release', CLEAN, expected_seq=3).phase, 'FREE')

    def test_outcome_and_shell_evidence_remain_fenced_to_current_identity(self):
        for origin, kind, payload, field in (
            ('RETIRING', 'settled_outcome', EXITED, 'evidence'),
            ('RETIRING', 'reconcile_retirement_aborted', abort_receipt(5), 'evidence'),
            ('SETTLED', 'record_residue', RESIDUE, 'shell'),
            ('RESIDUE', 'release', CLEAN, 'shell'),
        ):
            prefix = PREFIXES[origin]
            self.path.write_bytes(log_bytes(prefix))
            invalid = (('session_id', 'prior-session'), ('terminal', 'other-pane'),
                       ('incarnation', 'prior-incarnation'), ('proof', {}),
                       ('state', 'UNKNOWN') if field == 'shell' else ('disposition', 'STILL-PENDING'))
            with lanelog.locked(self.config, self.slot) as lane:
                for key, value in invalid:
                    with self.subTest(kind=kind, key=key), self.assertRaises(lanelog.LaneLogError):
                        append_fixture(lane, kind, payload | {field: payload[field] | {key: value}},
                                       expected_seq=len(prefix))
                if kind == 'reconcile_retirement_aborted':
                    with self.assertRaisesRegex(lanelog.LaneLogError, 'EXIT-NOT-APPLIED'):
                        append_fixture(lane, kind, EXITED, expected_seq=len(prefix))

    def test_retirement_rejects_reused_shell_observations(self):
        self.path.write_bytes(log_bytes((*PREFIXES['SETTLED'], 'release')))
        with lanelog.locked(self.config, self.slot) as lane:
            lane.append('reserve', IDENTITY | {'launch_id': 'B', 'session_id': 'uuid-B',
                        'request': IDENTITY['request'] | {'argv': ['omp', '--session-id', 'uuid-B']}},
                        expected_seq=7)
            append_fixture(lane, 'dispatch_intent', {'launch_id': 'B', 'intent': {
                'mode': 'reuse', 'terminal': 'pane', 'incarnation': 'incarnation'}}, expected_seq=8)
            append_fixture(lane, 'dispatch_accepted', accepted('B'), expected_seq=9)
            cached = observed(shell_observation('CLEAN', 'B'), 10)
            append_fixture(lane, 'settled_outcome', outcome('EXITED', 'B'), expected_seq=10)
            for stale in (cached, observed(CLEAN | {'launch_id': 'B'}, 11)):
                with self.assertRaises(lanelog.LaneLogError):
                    lane.append('release', stale, expected_seq=11)
            append_fixture(lane, 'record_residue', shell_observation('RESIDUE', 'B'), expected_seq=11)
            with self.assertRaisesRegex(lanelog.LaneLogError, 'committed event'):
                lane.append('release', observed(shell_observation('CLEAN', 'B'), 11), expected_seq=12)
            result = append_fixture(lane, 'release', shell_observation('CLEAN', 'B'), expected_seq=12)
            self.assertEqual(result.phase, 'FREE')

    def test_native_intents_cannot_target_a_different_slot_or_attempt(self):
        for origin, kind, mismatches in (
            ('RESERVED', 'dispatch_intent', {'slot': state.slot_key('/lane-b'), 'session_id': 'uuid-B'}),
            ('PARKED', 'retire_intent', {'slot': state.slot_key('/lane-b'), 'session_id': 'uuid-B',
                                         'terminal': 'other-pane', 'incarnation': 'prior'}),
        ):
            prefix = PREFIXES[origin]
            self.path.write_bytes(log_bytes(prefix))
            valid = CASES[kind][0]
            for key, value in mismatches.items():
                with self.subTest(kind=kind, key=key):
                    bad = valid | {'intent': valid['intent'] | {key: value}}
                    with self.assertRaisesRegex(lanelog.LaneLogError, 'intent must name'):
                        fold(log_bytes(prefix) + record(len(prefix) + 1, kind, bad))
                    with lanelog.locked(self.config, self.slot) as lane:
                        with self.assertRaisesRegex(lanelog.LaneLogError, 'intent must name'):
                            append_fixture(lane, kind, bad, expected_seq=len(prefix))
                        self.assertEqual(lane.snapshot().phase, origin)

    def test_abort_receipt_for_prior_intent_cannot_abort_a_later_exit(self):
        self.path.write_bytes(log_bytes(PREFIXES['parked-retiring']))
        with lanelog.locked(self.config, self.slot) as lane:
            old = abort_receipt(6)
            append_fixture(lane, 'reconcile_retirement_aborted', old, expected_seq=6)
            result = append_fixture(lane, 'retire_intent', CASES['retire_intent'][0], expected_seq=7)
            self.assertIsNone(result.evidence)
            for stale in (old, ABORTED, abort_receipt('8')):
                with self.assertRaisesRegex(lanelog.LaneLogError, 'pending exit intent sequence'):
                    append_fixture(lane, 'reconcile_retirement_aborted', stale, expected_seq=8)
            self.assertEqual(lane.snapshot().phase, 'RETIRING')
            result = append_fixture(lane, 'reconcile_retirement_aborted', abort_receipt(8), expected_seq=8)
            self.assertEqual((result.phase, result.park), ('PARKED', PARK))

    def test_never_started_can_release_without_an_exit_receipt(self):
        for origin, state in (('DISPATCHED', 'WITNESSED-CLOSED'), ('UNCONFIRMED', 'CLEAN')):
            with self.subTest(origin=origin):
                prefix = PREFIXES[origin]
                self.path.write_bytes(log_bytes(prefix))
                with lanelog.locked(self.config, self.slot) as lane:
                    result = append_fixture(lane, 'settled_outcome', NEVER_STARTED, expected_seq=len(prefix))
                    self.assertEqual((result.phase, result.launch_id), ('SETTLED', 'A'))
                    result = append_fixture(lane, 'release', shell_observation(state), expected_seq=result.seq)
                    self.assertEqual((result.phase, result.launch_id), ('FREE', None))
                    self.assertEqual(result.evidence, NEVER_STARTED['evidence'])

    def test_complete_record_with_conflicting_identities_cannot_release(self):
        data = log_bytes(PREFIXES['SETTLED'])
        line = record(7, 'release').replace(b'"launch_id": "A"', b'"launch_id": "B", "launch_id": "A"')
        with self.assertRaisesRegex(lanelog.LaneLogError, 'duplicate event member: launch_id'):
            fold(data + line)

    def test_reservation_and_intent_require_minimum_recovery_fields(self):
        with lanelog.locked(self.config, self.slot) as lane:
            for field in ('argv', 'journal_dir', 'authority'):
                with self.subTest(field=field):
                    request = {key: value for key, value in IDENTITY['request'].items() if key != field}
                    with self.assertRaisesRegex(lanelog.LaneLogError, 'request requires'):
                        lane.append('reserve', IDENTITY | {'request': request}, expected_seq=0)
            lane.append('reserve', IDENTITY, expected_seq=0)
            for intent in ({'terminal': 'pane'}, {'mode': 'reuse', 'terminal': 'pane'}):
                with self.subTest(intent=intent), self.assertRaises(lanelog.LaneLogError):
                    append_fixture(lane, 'dispatch_intent', {'launch_id': 'A', 'intent': intent}, expected_seq=1)
            self.assertEqual((lane.snapshot().seq, lane.snapshot().phase), (1, 'RESERVED'))

    def test_reservation_and_adoption_reject_wrong_session_invocations(self):
        for kind, good, prefix in (
            ('reserve', IDENTITY, b''),
            ('reconcile_legacy_accepted', ADOPTION, log_bytes(PREFIXES['LEGACY_UNRESOLVED'])),
        ):
            seq = 1 if prefix else 0
            self.path.write_bytes(prefix)
            for argv in (
                ['omp', '--session-id', 'uuid-B'],
                ['omp', '--session-id', 'uuid-A', '--session-id', 'uuid-B'],
                ['omp', '--session-id', 'uuid-A', '--session-id=uuid-B'],
                ['omp', '--', '--session-id', 'uuid-A'],
                ['--session-id', 'uuid-A'],
                ['omp'],
            ):
                with self.subTest(kind=kind, argv=argv):
                    payload = good | {'request': good['request'] | {'argv': argv}}
                    with self.assertRaisesRegex(lanelog.LaneLogError, 'exactly the reserved session'):
                        fold(prefix + record(seq + 1, kind, payload))
                    with lanelog.locked(self.config, self.slot) as lane:
                        with self.assertRaisesRegex(lanelog.LaneLogError, 'exactly the reserved session'):
                            append_fixture(lane, kind, payload, expected_seq=seq)
                        self.assertEqual(lane.snapshot().seq, seq)

    def test_writer_cannot_be_shared_with_a_second_thread(self):
        with lanelog.locked(self.config, self.slot) as lane, ThreadPoolExecutor(1) as pool:
            lane.append('reserve', IDENTITY, expected_seq=0)
            other = pool.submit(lane.append, 'dispatch_intent', CASES['dispatch_intent'][0],
                                expected_seq=1)
            with self.assertRaisesRegex(lanelog.LaneLogError, 'thread holding the slot lease'):
                other.result(timeout=5)
            self.assertEqual((lane.snapshot().phase, lane.snapshot().seq), ('RESERVED', 1))

    def test_forked_process_cannot_use_inherited_writer(self):
        script = '''
import json, os, sys
from fleet import lanelog
with lanelog.locked({'_state': sys.argv[1]}, sys.argv[2]) as lane:
    lane.append('reserve', json.loads(sys.argv[3]), expected_seq=0)
    pid = os.fork()
    if pid == 0:
        try:
            lane.append('cancel_reservation', {'launch_id': 'A', 'reason': 'child'},
                        expected_seq=1)
        except lanelog.LaneLogError as exc:
            os._exit(0 if 'process holding the slot lease' in str(exc) else 2)
        os._exit(1)
    sys.exit(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]))
'''
        child = subprocess.run([sys.executable, '-c', script, str(self.root), self.slot,
                                json.dumps(IDENTITY)], timeout=5)
        persisted = fold(self.path.read_bytes())
        self.assertEqual((child.returncode, persisted.phase, persisted.seq), (0, 'RESERVED', 1))

    def test_stale_sequence_and_wrong_attempt_cannot_change_current_launch(self):
        with lanelog.locked(self.config, self.slot) as lane:
            lane.append('reserve', IDENTITY, expected_seq=0)
            lane.append('cancel_reservation', CASES['cancel_reservation'][0], expected_seq=1)
            lane.append('reserve', IDENTITY | {'launch_id': 'B'}, expected_seq=2)
            with self.assertRaisesRegex(lanelog.LaneLogError, 'stale lane sequence'):
                lane.append('dispatch_intent', CASES['dispatch_intent'][0], expected_seq=1)
            with self.assertRaisesRegex(lanelog.LaneLogError, 'different launch'):
                lane.append('dispatch_intent', CASES['dispatch_intent'][0], expected_seq=3)
            self.assertEqual((lane.snapshot().seq, lane.snapshot().launch_id), (3, 'B'))

    def test_existing_slot_lease_excludes_writer_but_not_another_slot(self):
        with state.slot_lock(self.config, self.slot):
            with self.assertRaises(state.LauncherBusy), lanelog.locked(self.config, self.slot):
                self.fail('log writer bypassed terminal-mutation lease')
            self.assertFalse(self.path.exists())
            with lanelog.locked(self.config, '/lane-b') as other:
                other.append('reserve', IDENTITY, expected_seq=0)
        with lanelog.locked(self.config, self.slot) as lane:
            lane.append('reserve', IDENTITY, expected_seq=0)
        with self.assertRaisesRegex(ValueError, 'closed file'):
            lane.append('dispatch_intent', CASES['dispatch_intent'][0], expected_seq=1)
        with lanelog.locked(self.config, self.slot) as reopened:
            self.assertEqual(reopened.snapshot().phase, 'RESERVED')

    def test_process_exit_after_input_preserves_exact_unresolved_reservation(self):
        script = '''
import json, os, sys
from pathlib import Path
from fleet import lanelog
with lanelog.locked({'_state': sys.argv[1]}, sys.argv[2]) as lane:
    lane.append('reserve', json.loads(sys.argv[3]), expected_seq=0)
    lane.append('dispatch_intent', {'launch_id': 'A', 'intent': {'mode': 'reuse',
                'slot': lane.snapshot().slot, 'session_id': 'uuid-A',
                'terminal': 'old-pane', 'incarnation': 'same-incarnation'}}, expected_seq=1)
    Path(sys.argv[1], 'simulated-native-input').touch()
    os._exit(42)
'''
        child = subprocess.run([sys.executable, '-c', script, str(self.root), self.slot,
                                json.dumps(IDENTITY)], timeout=5)
        self.assertEqual(child.returncode, 42)
        self.assertTrue((self.root / 'simulated-native-input').exists())
        with lanelog.locked(self.config, self.slot) as lane:
            before = lane.snapshot()
            self.assertEqual((before.phase, before.seq, before.launch_id, before.session_id),
                             ('DISPATCHING', 2, 'A', 'uuid-A'))
            self.assertEqual(before.request, IDENTITY['request'])
            self.assertEqual(before.intent['terminal'], 'old-pane')
            self.assertIsNone(before.terminal)  # Reuse target is not accepted ownership.
            with self.assertRaises(lanelog.LaneLogError):
                lane.append('reserve', IDENTITY | {'launch_id': 'B'}, expected_seq=2)
            with self.assertRaisesRegex(lanelog.LaneLogError, 'does not match the reused terminal'):
                append_fixture(lane, 'reconcile_dispatch_accepted', ACCEPTED, expected_seq=2)
            append_fixture(lane, 'reconcile_dispatch_accepted',
                           accepted(terminal='old-pane', incarnation='same-incarnation'), expected_seq=2)
            self.assertEqual(lane.snapshot().terminal, 'old-pane')

    def test_busy_slot_ignores_nested_or_oversize_holder_metadata(self):
        holder = self.root / (state.slot_key(self.slot) + '-holder.json')
        nested = b'[' * 1800 + b'0' + b']' * 1800
        oversized = b'{"pid":1,"op":"' + b'x' * 4096 + b'","start":"now"}'
        with state.slot_lock(self.config, self.slot):
            for data in (nested, oversized):
                with self.subTest(size=len(data)):
                    holder.write_bytes(data)
                    for contender in (state.read_slot_lock, state.slot_lock):
                        with self.assertRaisesRegex(state.SlotBusy, 'terminal or lane journal lease in use'):
                            with contender(self.config, self.slot):
                                self.fail('busy contender bypassed the slot lease')

    def test_accepted_identity_and_startup_survive_unwritable_holder_metadata(self):
        holder = self.root / (state.slot_key(self.slot) + '-holder.json')
        holder.mkdir()  # Neither atomic replacement nor file unlink can update this.
        self.path.write_bytes(log_bytes(('import_free', *PREFIXES['DISPATCHING'])))
        with lanelog.locked(self.config, self.slot, operation='launch') as lane:
            append_fixture(lane, 'dispatch_accepted', ACCEPTED, expected_seq=3)
            append_fixture(lane, 'startup_unconfirmed', CASES['startup_unconfirmed'][0], expected_seq=4)
        persisted = fold(self.path.read_bytes())
        self.assertEqual((persisted.phase, persisted.terminal, persisted.incarnation, persisted.reason),
                         ('UNCONFIRMED', 'pane', 'incarnation', 'journal enumeration: EIO'))

    def test_short_write_requires_read_before_outcome_and_reconcile_repairs_tail(self):
        self.path.write_bytes(log_bytes(PREFIXES['DISPATCHING']))
        with lanelog.locked(self.config, self.slot) as lane:
            write = lane._file.write
            with patch.object(lane._file, 'write', side_effect=lambda data: write(data[:-1])):
                with self.assertRaisesRegex(OSError, 'outcome not committed'):
                    append_fixture(lane, 'dispatch_accepted', ACCEPTED, expected_seq=2)
            self.assertEqual((lane.snapshot().seq, lane.snapshot().phase), (2, 'DISPATCHING'))
            append_fixture(lane, 'reconcile_dispatch_accepted', ACCEPTED, expected_seq=2)
        persisted = fold(self.path.read_bytes())
        self.assertEqual((persisted.seq, persisted.phase), (3, 'DISPATCHED'))

    def test_park_survives_exit_and_failed_successor_until_later_acceptance(self):
        for accepted_b in (False, True):
            with self.subTest(accepted_b=accepted_b):
                self.path.write_bytes(log_bytes((*PREFIXES['PARKED'], 'retire_intent', 'settled_outcome')))
                with lanelog.locked(self.config, self.slot) as lane:
                    self.assertEqual(lane.snapshot().phase, 'SETTLED')  # Still occupies capacity.
                    result = append_fixture(lane, 'release', CLEAN, expected_seq=7)
                    self.assertEqual((result.phase, result.park), ('FREE', PARK))
                    self.assertEqual((result.evidence, result.shell),
                                     (EXITED['evidence'], observed(CLEAN, 7)['shell']))
                    seq = 8
                    for launch in ('B', 'C'):
                        request = IDENTITY['request'] | {'argv': ['omp', '--session-id', f'uuid-{launch}']}
                        result = lane.append('reserve', IDENTITY | {
                            'launch_id': launch, 'session_id': f'uuid-{launch}', 'request': request,
                        }, expected_seq=seq)
                        expected_park = None if launch == 'C' and accepted_b else PARK
                        self.assertEqual(result.park, expected_park)
                        self.assertEqual((result.evidence, result.shell, result.input_resolution),
                                         (None, None, None))
                        self.assertEqual(lane.snapshot(), result)
                        result = append_fixture(lane, 'dispatch_intent',
                                             CASES['dispatch_intent'][0] | {'launch_id': launch},
                                             expected_seq=seq + 1)
                        self.assertEqual(result.park, expected_park)
                        seq += 2
                        if launch == 'B' and not accepted_b:
                            result = append_fixture(lane, 'reconcile_no_dispatch', NO_DISPATCH | {'launch_id': 'B'},
                                                 expected_seq=seq)
                            seq += 1
                            self.assertEqual((result.phase, result.park), ('FREE', PARK))
                            continue
                        result = append_fixture(lane, 'dispatch_accepted', accepted(launch),
                                             expected_seq=seq)
                        self.assertIsNone(result.park)
                        result = append_fixture(lane, 'startup_unconfirmed',
                                             CASES['startup_unconfirmed'][0] | {'launch_id': launch},
                                             expected_seq=seq + 1)
                        self.assertIsNone(result.park)
                        if launch == 'B':
                            append_fixture(lane, 'settled_outcome', outcome('EXITED', 'B'),
                                           expected_seq=seq + 2)
                            append_fixture(lane, 'release', shell_observation('CLEAN', 'B'),
                                           expected_seq=seq + 3)
                            seq += 4
                    self.assertEqual((lane.snapshot().phase, lane.snapshot().launch_id,
                                      lane.snapshot().park), ('UNCONFIRMED', 'C', None))

    def test_imported_exit_preserves_parked_builder_hold_until_distinct_input_resolution(self):
        self.path.write_bytes(log_bytes(PREFIXES['LEGACY_INPUT_PENDING']))
        with lanelog.locked(self.config, self.slot) as lane:
            with self.assertRaisesRegex(lanelog.LaneLogError, 'settled disposition'):
                append_fixture(lane, 'resolve_legacy_input', {'evidence': PROVEN['proof']}, expected_seq=1)
            settlement = CASES['resolve_legacy_input'][0]['evidence']
            for mismatch in ({'slot': state.slot_key('/lane-b')}, {'import_seq': 0},
                             {'claims': {'legacy': {'exit': 'attempted', 'session_id': 'uuid-B'}}}):
                with self.subTest(mismatch=mismatch):
                    bad = {'evidence': settlement | mismatch}
                    with self.assertRaisesRegex(lanelog.LaneLogError, 'exact pending import'):
                        append_fixture(lane, 'resolve_legacy_input', bad, expected_seq=1)
                    with self.assertRaisesRegex(lanelog.LaneLogError, 'exact pending import'):
                        fold(log_bytes(PREFIXES['LEGACY_INPUT_PENDING'])
                             + record(2, 'resolve_legacy_input', bad))
                    self.assertEqual(lane.snapshot().phase, 'LEGACY_INPUT_PENDING')
            for event in ('reconcile_legacy_parked', 'reconcile_legacy_accepted',
                          'reconcile_legacy_free'):
                with self.subTest(event=event), self.assertRaisesRegex(
                    lanelog.LaneLogError, 'LEGACY_INPUT_PENDING'
                ):
                    lane.append(event, CASES[event][0], expected_seq=1)
            result = append_fixture(lane, 'resolve_legacy_input', CASES['resolve_legacy_input'][0],
                                 expected_seq=1)
            self.assertEqual(result.evidence['legacy']['exit'], 'attempted')
            self.assertEqual(result.input_resolution['disposition'], 'not_applied')
            append_fixture(lane, 'reconcile_legacy_parked', resolves_import(ADOPTION_PARKED, PENDING_CLAIMS),
                           expected_seq=2)
            result = append_fixture(lane, 'retire_intent', CASES['retire_intent'][0], expected_seq=3)
            self.assertEqual((result.phase, result.park), ('RETIRING', PARK))

    def test_legacy_park_note_survives_pending_input_and_ordinary_adoption(self):
        self.path.write_bytes(record(1, 'import_pending_input',
                                    CASES['import_pending_input'][0] | {'park': PARK}))
        with lanelog.locked(self.config, self.slot) as lane:
            self.assertEqual(lane.snapshot().park, PARK)
            append_fixture(lane, 'resolve_legacy_input', CASES['resolve_legacy_input'][0], expected_seq=1)
            result = append_fixture(lane, 'reconcile_legacy_accepted',
                                    resolves_import(ADOPTION, PENDING_CLAIMS), expected_seq=2)
            self.assertEqual((result.phase, result.park), ('DISPATCHED', PARK))
            append_fixture(lane, 'settled_outcome', EXITED, expected_seq=3)
            append_fixture(lane, 'release', CLEAN, expected_seq=4)
            self.assertEqual((lane.snapshot().phase, lane.snapshot().park), ('FREE', PARK))

    def test_legacy_import_preserves_non_utf8_filename_bytes(self):
        claims = {'park': {'untracked': [os.fsdecode(b'invalid-\xff')]}}
        with lanelog.locked(self.config, self.slot) as lane:
            append_fixture(lane, 'import_unresolved', {'evidence': claims}, expected_seq=0)
        imported = fold(self.path.read_bytes())
        self.assertEqual(os.fsencode(imported.evidence['park']['untracked'][0]), b'invalid-\xff')
        with lanelog.locked(self.config, self.slot) as lane:
            result = append_fixture(lane, 'reconcile_legacy_free',
                                    resolves_import(LEGACY_FREE, imported.evidence), expected_seq=1)
        self.assertEqual(result.phase, 'FREE')

    def test_legacy_free_requires_proof_for_the_complete_claim_set(self):
        claims = {'aliases': ['stale-A'], 'possibly_occupied': [{'launch_id': 'B', 'retired': True}]}
        prefix = record(1, 'import_unresolved', {'evidence': claims})
        self.path.write_bytes(prefix)
        with lanelog.locked(self.config, self.slot) as lane:
            for other_claims in (
                {'aliases': ['stale-A']},
                claims | {'possibly_occupied': [{'launch_id': 'B', 'retired': 1}]},
            ):
                with self.subTest(claims=other_claims):
                    incomplete = resolves_import(LEGACY_FREE, other_claims)
                    with self.assertRaisesRegex(lanelog.LaneLogError, 'exact pending import and claims'):
                        fold(prefix + record(2, 'reconcile_legacy_free', incomplete))
                    with self.assertRaisesRegex(lanelog.LaneLogError, 'exact pending import and claims'):
                        append_fixture(lane, 'reconcile_legacy_free', incomplete, expected_seq=1)
                    self.assertEqual(lane.snapshot().phase, 'LEGACY_UNRESOLVED')
            resolved = resolves_import(LEGACY_FREE, dict(reversed(tuple(claims.items()))))
            self.assertEqual(append_fixture(lane, 'reconcile_legacy_free', resolved,
                                            expected_seq=1).phase, 'FREE')

    def test_legacy_adoption_rejects_proof_or_park_note_for_another_attempt(self):
        prefix = log_bytes(PREFIXES['LEGACY_UNRESOLVED'])
        self.path.write_bytes(prefix)
        for kind, good, field, foreign in (
            ('reconcile_legacy_accepted', ADOPTION, 'evidence', {'session_id': 'uuid-B'}),
            ('reconcile_legacy_parked', ADOPTION_PARKED, 'evidence', {'terminal': 'other'}),
            ('reconcile_legacy_parked', ADOPTION_PARKED, 'evidence', {'resume_note': 'different'}),
            ('reconcile_legacy_parked', ADOPTION_PARKED, 'proof', {'launch_id': 'B'}),
        ):
            with self.subTest(kind=kind, foreign=foreign):
                bad = good | {field: good[field] | foreign}
                with self.assertRaisesRegex(lanelog.LaneLogError, 'must name'):
                    fold(prefix + record(2, kind, bad))
                with lanelog.locked(self.config, self.slot) as lane:
                    with self.assertRaisesRegex(lanelog.LaneLogError, 'must name'):
                        append_fixture(lane, kind, bad, expected_seq=1)
                    self.assertEqual(lane.snapshot().phase, 'LEGACY_UNRESOLVED')

    def test_import_preserves_unknown_and_parked_identity_without_synthesizing_a_launch(self):
        prefix = log_bytes(PREFIXES['LEGACY_UNRESOLVED'])
        unresolved = fold(prefix)
        self.assertEqual((unresolved.launch_id, unresolved.evidence['legacy']['session_id']),
                         (None, 'no-known-launch-id'))
        parked = fold(prefix + record(2, 'reconcile_legacy_parked'))
        self.assertEqual((parked.phase, parked.park, parked.proof),
                         ('PARKED', PARK, ADOPTION_PARKED['proof']))
        imported = record(1, 'import_unresolved', CASES['import_unresolved'][0] | {'park': PARK})
        for data in (record(1, 'import_free', LEGACY_FREE | {'park': PARK}),
                     imported + record(2, 'reconcile_legacy_free', resolves_import(LEGACY_FREE))):
            result = fold(data)
            self.assertEqual((result.phase, result.park, result.launch_id), ('FREE', PARK, None))
