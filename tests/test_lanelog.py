from concurrent.futures import ThreadPoolExecutor
import io
import json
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
ACCEPTED = {'launch_id': 'A', 'terminal': 'pane', 'incarnation': 'incarnation'}
EXACT = {'launch_id': 'A', 'evidence': {'receipt': 'exact'}}


def retirement(shell_state, launch='A', *, disposition='EXITED', observed_after_seq=None):
    evidence = {'receipt': {'session_id': f'uuid-{launch}', 'terminal': 'pane',
                            'incarnation': 'incarnation', 'disposition': disposition,
                            'proof': {'native': 'exact'}}}
    if shell_state:
        evidence['shell'] = {'session_id': f'uuid-{launch}', 'terminal': 'pane',
                             'incarnation': 'incarnation', 'state': shell_state,
                             'proof': {'observation': 'exact'}}
        if observed_after_seq is not None:
            evidence['shell']['observed_after_seq'] = observed_after_seq
    return {'launch_id': launch, 'evidence': evidence}


EXITED = retirement('CLEAN')
RESIDUE = retirement('RESIDUE')
ABORTED = retirement(None, disposition='EXIT-NOT-APPLIED')
NEVER_STARTED = retirement('CLEAN', disposition='NEVER-STARTED')
PROVEN = {'launch_id': 'A', 'proof': {'journal': 'uuid-A'}}
PARK = {'launch_id': 'A', 'resume_note': 'pad-comment'}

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
                'exit_with_residue'),
    'RETIRED': ('reserve', 'dispatch_intent', 'dispatch_accepted', 'started', 'retire_intent',
                'retired'),
    'LEGACY_UNRESOLVED': ('import_unresolved',),
    'LEGACY_INPUT_PENDING': ('import_pending_input',),
}
CASES = {
    'import_free': ({'evidence': {'legacy': 'empty'}}, {'empty': 'FREE'}),
    'import_unresolved': ({'evidence': {'legacy': {'session_id': 'no-known-launch-id'}}},
                          {'empty': 'LEGACY_UNRESOLVED'}),
    'import_pending_input': ({'evidence': {'legacy': {'exit': 'attempted', 'session_id': 'uuid-A'}}},
                             {'empty': 'LEGACY_INPUT_PENDING'}),
    'resolve_legacy_input': ({'evidence': {'disposition': 'not_applied',
                                          'proof': {'request': 'cannot still apply'}}},
                             {'LEGACY_INPUT_PENDING': 'LEGACY_UNRESOLVED'}),
    'reserve': (IDENTITY, {'empty': 'RESERVED', 'FREE': 'RESERVED'}),
    'cancel_reservation': ({'launch_id': 'A', 'reason': 'no input intent'}, {'RESERVED': 'FREE'}),
    'dispatch_intent': ({'launch_id': 'A', 'intent': {'mode': 'create'}},
                        {'RESERVED': 'DISPATCHING'}),
    'dispatch_accepted': (ACCEPTED, {'DISPATCHING': 'DISPATCHED'}),
    'reconcile_dispatch_accepted': (ACCEPTED | EXACT, {'DISPATCHING': 'DISPATCHED'}),
    'reconcile_no_dispatch': (EXACT, {'DISPATCHING': 'FREE'}),
    'started': (PROVEN, {'DISPATCHED': 'STARTED'}),
    'startup_unconfirmed': ({'launch_id': 'A', 'reason': 'journal enumeration: EIO'},
                            {'DISPATCHED': 'UNCONFIRMED'}),
    'reconcile_started': (PROVEN, {'DISPATCHED': 'STARTED', 'UNCONFIRMED': 'STARTED'}),
    'reconcile_never_started': (NEVER_STARTED, {'DISPATCHED': 'FREE', 'UNCONFIRMED': 'FREE'}),
    'parked': (PARK, {'STARTED': 'PARKED'}),
    'retire_intent': ({'launch_id': 'A', 'intent': {'mode': 'exit'}},
                      {'STARTED': 'RETIRING', 'PARKED': 'RETIRING'}),
    'retired': (EXITED, {'RETIRING': 'RETIRED', 'parked-retiring': 'RETIRED'}),
    'exit_with_residue': (RESIDUE, dict.fromkeys(('DISPATCHED', 'UNCONFIRMED', 'STARTED', 'PARKED',
                                                'RETIRING', 'parked-retiring'), 'RESIDUE')),
    'reconcile_retirement_aborted': (ABORTED, {'RETIRING': 'STARTED', 'parked-retiring': 'PARKED'}),
    'reconcile_retired': (EXITED, dict.fromkeys(('DISPATCHED', 'UNCONFIRMED', 'STARTED', 'PARKED',
                                               'RETIRING', 'parked-retiring', 'RESIDUE'), 'RETIRED')),
    'release': ({'launch_id': 'A'}, {'RETIRED': 'FREE'}),
    'reconcile_legacy_accepted': (IDENTITY | ACCEPTED | EXACT, {'LEGACY_UNRESOLVED': 'DISPATCHED'}),
    'reconcile_legacy_parked': (IDENTITY | ACCEPTED | EXACT | PROVEN | PARK,
                                {'LEGACY_UNRESOLVED': 'PARKED'}),
    'reconcile_legacy_free': ({'evidence': EXACT['evidence']}, {'LEGACY_UNRESOLVED': 'FREE'}),
}


def abort_receipt(intent_seq):
    return {'launch_id': ABORTED['launch_id'], 'evidence': {
        'receipt': ABORTED['evidence']['receipt'] | {'intent_seq': intent_seq},
    }}


def record(seq, kind, payload=None, **fields):
    return (json.dumps({'seq': seq, 'timestamp': '2026-12-12T00:00:00+00:00', 'type': kind,
                        'payload': CASES[kind][0] if payload is None else payload} | fields)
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

    def test_allowed_and_refused_from_every_phase(self):
        for origin, prefix in PREFIXES.items():
            data = log_bytes(prefix)
            for kind, (payload, allowed) in CASES.items():
                with self.subTest(origin=origin, event=kind):
                    seq = len(prefix)
                    if kind == 'reconcile_retirement_aborted':
                        payload = abort_receipt(seq)
                    if origin == 'RESIDUE' and kind == 'reconcile_retired':
                        payload = retirement('CLEAN', observed_after_seq=seq)
                    line = record(seq + 1, kind, payload)
                    self.path.write_bytes(data)
                    with lanelog.locked(self.config, self.slot) as lane:
                        if origin in allowed:
                            lane.append(kind, payload, expected_seq=seq)
                            result = lane.snapshot()
                            self.assertEqual((result.phase, result.seq), (allowed[origin], seq + 1))
                        else:
                            with self.assertRaisesRegex(lanelog.LaneLogError, 'is not allowed'):
                                lane.append(kind, payload, expected_seq=seq)
                            with self.assertRaisesRegex(lanelog.LaneLogError, 'is not allowed'):
                                fold(data + line)
                            self.assertEqual(self.path.read_bytes(), data)

    def test_every_byte_cut_keeps_last_complete_event_and_can_append(self):
        kinds = (*PREFIXES['PARKED'], 'retire_intent', 'exit_with_residue', 'reconcile_retired',
                 'release')
        committed = b''
        for seq, kind in enumerate(kinds, 1):
            payload = (retirement('CLEAN', observed_after_seq=seq - 1)
                       if kind == 'reconcile_retired' else CASES[kind][0])
            line = record(seq, kind, payload)
            before, after = fold(committed), fold(committed + line)
            for cut in range(len(line)):
                with self.subTest(event=kind, cut=cut):
                    self.path.write_bytes(committed + line[:cut])
                    with lanelog.locked(self.config, self.slot) as lane:
                        self.assertEqual(lane.snapshot(), before)
                        lane.append(kind, payload, expected_seq=seq - 1)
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

    def test_exit_without_clean_or_closed_shell_cannot_release_after_crash(self):
        prefix = log_bytes(PREFIXES['RETIRING'])
        residue = record(6, 'exit_with_residue')
        exit_only = {'launch_id': 'A', 'evidence': {'receipt': EXITED['evidence']['receipt']}}
        for data, seq in ((prefix + residue[:-1], 5), (prefix + residue, 6)):
            with self.subTest(seq=seq):
                self.path.write_bytes(data)
                with lanelog.locked(self.config, self.slot) as lane:
                    with self.assertRaisesRegex(lanelog.LaneLogError, 'exact EXITED'):
                        lane.append('reconcile_retired', exit_only, expected_seq=seq)
                    with self.assertRaisesRegex(lanelog.LaneLogError, 'is not allowed'):
                        lane.append('release', {'launch_id': 'A'}, expected_seq=seq)
                    proof = EXITED if seq == 5 else retirement('WITNESSED-CLOSED', observed_after_seq=seq)
                    with self.assertRaisesRegex(lanelog.LaneLogError, 'unknown event type'):
                        lane.append('retire_cleanup_intent', RESIDUE, expected_seq=seq)
                    lane.append('reconcile_retired', proof, expected_seq=seq)
                    self.assertEqual(lane.snapshot().phase, 'RETIRED')

    def test_retirement_evidence_is_fenced_to_current_session_and_shell(self):
        for origin, kind, good in (
            ('RETIRING', 'exit_with_residue', RESIDUE),
            ('RETIRING', 'retired', EXITED),
            ('RETIRING', 'reconcile_retired', EXITED),
            ('RESIDUE', 'reconcile_retired', retirement('CLEAN', observed_after_seq=6)),
            ('DISPATCHED', 'reconcile_never_started', NEVER_STARTED),
            ('UNCONFIRMED', 'reconcile_never_started', NEVER_STARTED),
            ('RETIRING', 'reconcile_retirement_aborted', abort_receipt(5)),
        ):
            evidence = good['evidence']
            receipt = evidence['receipt']
            invalid = [{'receipt': 'generic'}, *(evidence | {'receipt': receipt | {key: value}}
                       for key, value in (('session_id', 'prior-session'),
                                          ('terminal', 'other-pane'),
                                          ('incarnation', 'prior-incarnation'),
                                          ('proof', {}), ('disposition', 'STILL-PENDING')))]
            if 'shell' in evidence:
                shell = evidence['shell']
                invalid.extend(evidence | {'shell': shell | {key: value}} for key, value in (
                    ('session_id', 'prior-session'), ('incarnation', 'prior-incarnation'),
                    ('terminal', 'other-pane'), ('proof', {}),
                    ('state', 'CLEAN' if kind == 'exit_with_residue' else 'RESIDUE')))
            if kind in ('reconcile_never_started', 'reconcile_retirement_aborted'):
                invalid.append(EXITED['evidence'])
            if kind == 'retired':
                invalid.append(retirement('WITNESSED-CLOSED')['evidence'])
            data = log_bytes(PREFIXES[origin])
            self.path.write_bytes(data)
            with lanelog.locked(self.config, self.slot) as lane:
                for payload in invalid:
                    with self.subTest(event=kind, evidence=payload), self.assertRaises(lanelog.LaneLogError):
                        lane.append(kind, CASES[kind][0] | {'evidence': payload},
                                    expected_seq=len(PREFIXES[origin]))
            self.assertEqual(self.path.read_bytes(), data)

    def test_retirement_rejects_reused_shell_observations(self):
        self.path.write_bytes(log_bytes((*PREFIXES['RETIRED'], 'release')))
        with lanelog.locked(self.config, self.slot) as lane:
            lane.append('reserve', IDENTITY | {'launch_id': 'B', 'session_id': 'uuid-B',
                        'request': IDENTITY['request'] | {'argv': ['omp', '--session-id', 'uuid-B']}},
                        expected_seq=7)
            lane.append('dispatch_intent', {'launch_id': 'B', 'intent': {
                'mode': 'reuse', 'terminal': 'pane', 'incarnation': 'incarnation'}}, expected_seq=8)
            lane.append('dispatch_accepted', ACCEPTED | {'launch_id': 'B'}, expected_seq=9)
            lane.append('exit_with_residue', retirement('RESIDUE', 'B'), expected_seq=10)
            fresh = retirement('CLEAN', 'B', observed_after_seq=11)
            for shell in (EXITED['evidence']['shell'], retirement('CLEAN', 'B')['evidence']['shell'],
                          retirement('CLEAN', 'B', observed_after_seq=10)['evidence']['shell']):
                with self.subTest(shell=shell), self.assertRaises(lanelog.LaneLogError):
                    lane.append('reconcile_retired', fresh | {
                        'evidence': fresh['evidence'] | {'shell': shell}}, expected_seq=11)
            self.assertEqual(lane.snapshot().phase, 'RESIDUE')
            lane.append('reconcile_retired', fresh, expected_seq=11)
            result = lane.append('release', {'launch_id': 'B'}, expected_seq=12)
            self.assertEqual(result.phase, 'FREE')

    def test_abort_receipt_for_prior_intent_cannot_abort_a_later_exit(self):
        self.path.write_bytes(log_bytes(PREFIXES['parked-retiring']))
        with lanelog.locked(self.config, self.slot) as lane:
            old = abort_receipt(6)
            lane.append('reconcile_retirement_aborted', old, expected_seq=6)
            result = lane.append('retire_intent', CASES['retire_intent'][0], expected_seq=7)
            self.assertIsNone(result.evidence)
            for stale in (old, ABORTED, abort_receipt('8')):
                with self.assertRaisesRegex(lanelog.LaneLogError, 'pending exit intent sequence'):
                    lane.append('reconcile_retirement_aborted', stale, expected_seq=8)
            self.assertEqual(lane.snapshot().phase, 'RETIRING')
            result = lane.append('reconcile_retirement_aborted', abort_receipt(8), expected_seq=8)
            self.assertEqual((result.phase, result.park), ('PARKED', PARK))

    def test_never_started_can_release_without_an_exit_receipt(self):
        for origin, state in (('DISPATCHED', 'WITNESSED-CLOSED'), ('UNCONFIRMED', 'CLEAN')):
            with self.subTest(origin=origin):
                prefix = PREFIXES[origin]
                self.path.write_bytes(log_bytes(prefix))
                with lanelog.locked(self.config, self.slot) as lane:
                    proof = retirement(state, disposition='NEVER-STARTED')
                    result = lane.append('reconcile_never_started', proof, expected_seq=len(prefix))
                    self.assertEqual((result.phase, result.launch_id), ('FREE', None))
                    self.assertEqual(result.evidence, proof['evidence'])

    def test_complete_record_with_conflicting_identities_cannot_release(self):
        data = log_bytes(PREFIXES['RETIRED'])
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
                    lane.append('dispatch_intent', {'launch_id': 'A', 'intent': intent}, expected_seq=1)
            self.assertEqual((lane.snapshot().seq, lane.snapshot().phase), (1, 'RESERVED'))

    def test_writer_cannot_be_shared_with_a_second_thread(self):
        with lanelog.locked(self.config, self.slot) as lane, ThreadPoolExecutor(1) as pool:
            lane.append('reserve', IDENTITY, expected_seq=0)
            other = pool.submit(lane.append, 'dispatch_intent', CASES['dispatch_intent'][0],
                                expected_seq=1)
            with self.assertRaisesRegex(lanelog.LaneLogError, 'thread holding the slot lease'):
                other.result(timeout=5)
            self.assertEqual((lane.snapshot().phase, lane.snapshot().seq), ('RESERVED', 1))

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
                lane.append('reconcile_dispatch_accepted', ACCEPTED | EXACT, expected_seq=2)
            lane.append('reconcile_dispatch_accepted', EXACT | {
                'terminal': 'old-pane', 'incarnation': 'same-incarnation',
            }, expected_seq=2)
            self.assertEqual(lane.snapshot().terminal, 'old-pane')

    def test_accepted_identity_and_startup_survive_unwritable_holder_metadata(self):
        holder = self.root / (state.slot_key(self.slot) + '-holder.json')
        holder.mkdir()  # Neither atomic replacement nor file unlink can update this.
        self.path.write_bytes(log_bytes(PREFIXES['DISPATCHING']))
        with lanelog.locked(self.config, self.slot) as lane:
            lane.append('dispatch_accepted', ACCEPTED, expected_seq=2)
            lane.append('startup_unconfirmed', CASES['startup_unconfirmed'][0], expected_seq=3)
        persisted = fold(self.path.read_bytes())
        self.assertEqual((persisted.phase, persisted.terminal, persisted.incarnation, persisted.reason),
                         ('UNCONFIRMED', 'pane', 'incarnation', 'journal enumeration: EIO'))

    def test_short_write_requires_read_before_outcome_and_reconcile_repairs_tail(self):
        self.path.write_bytes(log_bytes(PREFIXES['DISPATCHING']))
        with lanelog.locked(self.config, self.slot) as lane:
            write = lane._file.write
            with patch.object(lane._file, 'write', side_effect=lambda data: write(data[:-1])):
                with self.assertRaisesRegex(OSError, 'outcome not committed'):
                    lane.append('dispatch_accepted', ACCEPTED, expected_seq=2)
            self.assertEqual((lane.snapshot().seq, lane.snapshot().phase), (2, 'DISPATCHING'))
            lane.append('reconcile_dispatch_accepted', ACCEPTED | EXACT, expected_seq=2)
        persisted = fold(self.path.read_bytes())
        self.assertEqual((persisted.seq, persisted.phase), (3, 'DISPATCHED'))

    def test_park_survives_exit_and_failed_successor_until_later_acceptance(self):
        for accepted_b in (False, True):
            with self.subTest(accepted_b=accepted_b):
                self.path.write_bytes(log_bytes((*PREFIXES['PARKED'], 'retire_intent', 'retired')))
                with lanelog.locked(self.config, self.slot) as lane:
                    self.assertEqual(lane.snapshot().phase, 'RETIRED')  # Still occupies capacity.
                    result = lane.append('release', {'launch_id': 'A'}, expected_seq=7)
                    self.assertEqual((result.phase, result.park), ('FREE', PARK))
                    seq = 8
                    for launch in ('B', 'C'):
                        request = IDENTITY['request'] | {'argv': ['omp', '--session-id', f'uuid-{launch}']}
                        result = lane.append('reserve', IDENTITY | {
                            'launch_id': launch, 'session_id': f'uuid-{launch}', 'request': request,
                        }, expected_seq=seq)
                        expected_park = None if launch == 'C' and accepted_b else PARK
                        self.assertEqual(result.park, expected_park)
                        result = lane.append('dispatch_intent',
                                             CASES['dispatch_intent'][0] | {'launch_id': launch},
                                             expected_seq=seq + 1)
                        self.assertEqual(result.park, expected_park)
                        seq += 2
                        if launch == 'B' and not accepted_b:
                            result = lane.append('reconcile_no_dispatch', EXACT | {'launch_id': 'B'},
                                                 expected_seq=seq)
                            seq += 1
                            self.assertEqual((result.phase, result.park), ('FREE', PARK))
                            continue
                        result = lane.append('dispatch_accepted', ACCEPTED | {'launch_id': launch},
                                             expected_seq=seq)
                        self.assertIsNone(result.park)
                        result = lane.append('startup_unconfirmed',
                                             CASES['startup_unconfirmed'][0] | {'launch_id': launch},
                                             expected_seq=seq + 1)
                        self.assertIsNone(result.park)
                        if launch == 'B':
                            lane.append('reconcile_retired', retirement('CLEAN', 'B'),
                                        expected_seq=seq + 2)
                            lane.append('release', {'launch_id': 'B'}, expected_seq=seq + 3)
                            seq += 4
                    self.assertEqual((lane.snapshot().phase, lane.snapshot().launch_id,
                                      lane.snapshot().park), ('UNCONFIRMED', 'C', None))

    def test_imported_exit_preserves_parked_builder_hold_until_distinct_input_resolution(self):
        self.path.write_bytes(log_bytes(PREFIXES['LEGACY_INPUT_PENDING']))
        with lanelog.locked(self.config, self.slot) as lane:
            with self.assertRaisesRegex(lanelog.LaneLogError, 'settled disposition'):
                lane.append('resolve_legacy_input', {'evidence': PROVEN['proof']}, expected_seq=1)
            for event in ('reconcile_legacy_parked', 'reconcile_legacy_accepted',
                          'reconcile_legacy_free'):
                with self.subTest(event=event), self.assertRaisesRegex(
                    lanelog.LaneLogError, 'LEGACY_INPUT_PENDING'
                ):
                    lane.append(event, CASES[event][0], expected_seq=1)
            result = lane.append('resolve_legacy_input', CASES['resolve_legacy_input'][0],
                                 expected_seq=1)
            self.assertEqual(result.evidence['legacy']['exit'], 'attempted')
            self.assertEqual(result.input_resolution['disposition'], 'not_applied')
            lane.append('reconcile_legacy_parked', CASES['reconcile_legacy_parked'][0], expected_seq=2)
            result = lane.append('retire_intent', CASES['retire_intent'][0], expected_seq=3)
            self.assertEqual((result.phase, result.park), ('RETIRING', PARK))

    def test_import_preserves_unknown_and_parked_identity_without_synthesizing_a_launch(self):
        prefix = log_bytes(PREFIXES['LEGACY_UNRESOLVED'])
        unresolved = fold(prefix)
        self.assertEqual((unresolved.launch_id, unresolved.evidence['legacy']['session_id']),
                         (None, 'no-known-launch-id'))
        parked = fold(prefix + record(2, 'reconcile_legacy_parked'))
        self.assertEqual((parked.phase, parked.park, parked.proof), ('PARKED', PARK, PROVEN['proof']))
        for data in (record(1, 'import_free', {'evidence': EXACT['evidence'], 'park': PARK}),
                     prefix + record(2, 'reconcile_legacy_free',
                                     {'evidence': EXACT['evidence'], 'park': PARK})):
            result = fold(data)
            self.assertEqual((result.phase, result.park, result.launch_id), ('FREE', PARK, None))
