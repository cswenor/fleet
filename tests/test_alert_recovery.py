import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import yaml

from fleet import config, state, supervisor


class HealthRecoveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.c = {'_state': directory.name, 'coordinator': {'run': 'scratch'},
                  'hooks': {}, 'status': {'url': '', 'token_env': ''}}
        self.builder = {'terminal': 'builder', 'incarnation_id': 'one', 'worktree': 'w',
                        'path': '/slot', 'model': 'provider/model', 'task': 'TASK-59',
                        'title': 'Builder', 'flags': ['wrong_model']}
        self.s = {'errors': [], 'inventory': {'errors': [], 'builders': [self.builder]},
                  'quota': {'known': True, 'may_start': True}, 'disk': {'low': False}}
        self.calls = []
        collect = patch.object(supervisor.snapshot, 'collect', side_effect=lambda c: copy.deepcopy(self.s))
        collect.start()
        self.addCleanup(collect.stop)
        self.native_enqueue = supervisor.enqueue
        enqueue = patch.object(supervisor, 'enqueue',
                               side_effect=lambda c, e, r: self.calls.append(copy.deepcopy(e)))
        enqueue.start()
        self.addCleanup(enqueue.stop)

    def cycle(self):
        supervisor.cycle(self.c)

    def test_two_terminals_alternate_without_resending(self):
        scratch = {**self.builder, 'terminal': 'scratch', 'incarnation_id': 'two'}
        for terminal in [self.builder, scratch] * 3:
            self.s['inventory']['builders'] = [terminal]
            self.cycle()
        self.assertEqual([e['body'].split()[0] for e in self.calls], ['builder', 'scratch'])

    def test_flicker_and_configured_recovery_survive_restart(self):
        self.c['builder'] = {'alert_recovery_cycles': 3}
        self.cycle()
        first_key = self.calls[0]['key']
        for _ in range(2):
            self.builder['flags'] = []
            self.cycle()
        self.builder['flags'] = ['wrong_model']
        self.cycle()
        self.assertEqual(len(self.calls), 1)
        self.builder['flags'] = []
        for _ in range(3):
            self.cycle()
        self.builder['flags'] = ['wrong_model']
        self.cycle()
        self.assertEqual(len(self.calls), 2)
        self.assertNotEqual(first_key, self.calls[1]['key'])

    def test_absences_must_be_consecutive_and_one_cycle_can_be_configured(self):
        self.cycle()
        for _ in range(3):
            self.builder['flags'] = []
            self.cycle()
            self.builder['flags'] = ['wrong_model']
            self.cycle()
        self.assertEqual(len(self.calls), 1)
        self.c['builder'] = {'alert_recovery_cycles': 1}
        self.builder['flags'] = []
        self.cycle()
        self.builder['flags'] = ['wrong_model']
        self.cycle()
        self.assertEqual(len(self.calls), 2)

    def test_new_incarnation_and_changed_content_alert_immediately(self):
        self.cycle()
        self.builder['incarnation_id'] = 'replacement'
        self.cycle()
        self.builder['model'] = 'other/model'
        self.cycle()
        self.cycle()
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(len({e['key'] for e in self.calls}), 3)

    def test_legacy_signature_migrates_only_matching_terminal(self):
        old = supervisor.urgent_event(self.c, supervisor.alerts(self.s, self.c)[0])
        state.write(self.c, 'supervisor', {'github': {}, 'pending': [], 'sent': {},
                    'active_alerts': {'health:w:wrong_model': supervisor.event_signature(old)}})
        scratch = {**self.builder, 'terminal': 'scratch', 'incarnation_id': 'two'}
        self.s['inventory']['builders'].append(scratch)
        self.cycle()
        self.cycle()
        self.assertEqual([e['body'].split()[0] for e in self.calls], ['scratch'])
        self.assertNotIn('health:w:wrong_model', state.read(self.c, 'supervisor')['active_alerts'])

    def test_legacy_changed_content_is_not_suppressed(self):
        old = supervisor.urgent_event(self.c, supervisor.alerts(self.s, self.c)[0])
        state.write(self.c, 'supervisor', {'github': {}, 'pending': [], 'sent': {},
                    'active_alerts': {'health:w:wrong_model': supervisor.event_signature(old)}})
        self.builder['model'] = 'new/model'
        self.cycle()
        self.assertEqual([e['body'] for e in self.calls],
                         ['builder /slot; model=new/model; flag=wrong_model'])

    def turn_progress(self):
        progress = {'launch_id': 'launch', 'task': 'TASK-59', 'assistant_turns': 299}
        self.builder.update(flags=[], connected=True, ui_state='working', progress=progress)
        self.launch = {'id': 'launch', 'at': 10, 'terminal': 'builder',
                       'terminal_incarnation_id': 'one', 'worktree': {'path': '/slot'}}
        state.write(self.c, 'launches', {'/slot': self.launch})
        return progress

    def test_soft_ceiling_notifies_only_main_once_per_launch(self):
        progress = self.turn_progress()
        self.c['repo'] = 'owner/project'
        self.c['coordinator'].update(terminal='main', wake=False)
        self.cycle()
        self.assertEqual(self.calls, [])
        progress['assistant_turns'] = 300
        # Verify the real enqueue routing; any attempt to send input or mutate PR
        # state would require a command not accepted by this transport.
        with patch.object(supervisor, 'enqueue', wraps=self.native_enqueue), \
                patch.object(supervisor, 'orca', return_value={}) as native:
            self.cycle()
        args = native.call_args.args
        self.assertEqual(native.call_count, 1)
        self.assertEqual(args[1:3], ('orchestration', 'send'))
        self.assertEqual(args[args.index('--to') + 1], 'run:scratch')
        self.assertEqual(args[args.index('--type') + 1], 'question')
        self.assertTrue(args[args.index('--subject') + 1].startswith('[urgent] '))
        self.assertIn('/slot; task=TASK-59; launch=launch; assistant turns=300; ceiling=300',
                      args[args.index('--body') + 1])
        # Reloaded cycles keep the launch memo after missing evidence and receipt expiry.
        self.builder['progress'] = None
        self.cycle()
        ledger = state.read(self.c, 'supervisor', {})
        ledger['sent'].clear()
        state.write(self.c, 'supervisor', ledger)
        progress['assistant_turns'] = 301
        self.builder['progress'] = progress
        self.cycle()
        self.assertEqual(self.calls, [])
        progress['launch_id'] = 'replacement'
        state.write(self.c, 'launches', {'/slot': {**self.launch, 'id': 'replacement'}})
        self.cycle()
        self.assertEqual(len(self.calls), 1)
        self.assertIn('launch=replacement; assistant turns=301', self.calls[0]['body'])

    def test_disabled_or_unobserved_session_does_not_notify(self):
        self.turn_progress()['assistant_turns'] = 500
        for value in (0, None):
            self.c['builder'] = {'max_turns': value}
            self.cycle()
        self.c['builder'] = {'max_turns': 123}
        self.builder['connected'] = False
        self.cycle()
        self.builder.update(connected=True, ui_state='unknown')
        self.cycle()
        self.assertEqual(self.calls, [])
        self.builder['ui_state'] = 'background'
        self.cycle()
        self.assertEqual(len(self.calls), 1)
        self.assertIn('assistant turns=500; ceiling=123', self.calls[0]['body'])

    def test_turn_notice_honors_urgent_opt_out(self):
        self.turn_progress()['assistant_turns'] = 300
        _, report = supervisor.cycle(self.c, deliver=False)
        self.assertEqual(report['pending'], 1)
        self.c['urgent'] = {'events': []}
        self.cycle()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0].get('type', 'status'), 'status')
        self.assertFalse(self.calls[0]['subject'].startswith('[urgent] '))

    def test_turn_notice_retries_stock_delivery_failure(self):
        self.turn_progress()['assistant_turns'] = 300
        with patch.object(supervisor, 'enqueue', side_effect=supervisor.CommandError('Orca unavailable')):
            _, report = supervisor.cycle(self.c)
        self.assertEqual(report['pending'], 1)
        self.cycle()
        self.cycle()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0]['type'], 'question')

    def test_queued_turn_notice_is_dropped_when_launch_is_no_longer_active(self):
        self.turn_progress()['assistant_turns'] = 300
        for transition in ('replacement', 'shell', 'starting', 'retired', 'reconciled'):
            with self.subTest(transition=transition):
                (state.directory(self.c) / 'supervisor.json').unlink(missing_ok=True)
                state.write(self.c, 'launches', {'/slot': self.launch})
                state.write(self.c, 'launch-preparations', {})
                state.write(self.c, 'retirements', {})
                self.builder['shell_ready'] = False
                _, report = supervisor.cycle(self.c, deliver=False)
                self.assertEqual(report['pending'], 1)
                if transition == 'replacement':
                    state.write(self.c, 'launches', {'/slot': {'id': 'replacement'}})
                elif transition == 'shell':
                    self.builder['shell_ready'] = True
                elif transition == 'starting':
                    state.write(self.c, 'launch-preparations',
                                {'/slot': {'stage': 'launch-attempted', 'started_at': 20}})
                elif transition == 'retired':
                    state.write(self.c, 'retirements', {'/slot': {
                        'launch_id': 'launch', 'retired': True, 'stage': 'shell-verified',
                        'terminal': 'builder', 'terminal_incarnation_id': 'one'}})
                else:
                    state.write(self.c, 'reconciliations', {'launch': {'slot': '/slot', 'launch_id': 'launch'}})
                _, report = supervisor.cycle(self.c)
                self.assertEqual(report['pending'], 0)
                self.assertEqual(self.calls, [])

    def test_exact_ready_shell_drops_modern_turn_notice_without_releasing_capacity(self):
        self.c['builder'] = {'slots': ['/slot'], 'max': 1}
        self.turn_progress()['assistant_turns'] = 300
        self.launch.update(ref='TASK-59', startup='session_started')
        state.write(self.c, 'launches', {'/slot': self.launch})
        self.builder['shell_ready'] = False
        with patch.object(supervisor, 'enqueue', side_effect=supervisor.CommandError('Orca unavailable')):
            _, queued = supervisor.cycle(self.c)
        self.assertEqual(queued['pending'], 1)

        self.builder['shell_ready'] = True
        self.s['pending_starts'] = supervisor.snapshot._pending_starts(self.c)
        _, after_exit = supervisor.cycle(self.c)
        self.assertEqual(after_exit['pending'], 0)
        self.assertEqual(self.calls, [])
        self.assertIn('builder cap reached', supervisor.snapshot.may_start(self.c, self.s)['reasons'])

    def test_unrelated_shell_does_not_suppress_live_launch(self):
        self.turn_progress()['assistant_turns'] = 300
        self.s['inventory']['builders'].append(
            {'path': '/slot', 'terminal': 'old', 'incarnation_id': 'other', 'shell_ready': True, 'flags': []})
        self.cycle()
        self.assertEqual(len([e for e in self.calls if e['key'] == 'builder_turn_limit:launch']), 1)

    def test_published_launch_outranks_its_leftover_preparation(self):
        self.turn_progress()['assistant_turns'] = 300
        state.write(self.c, 'launch-preparations', {'/slot': {'stage': 'launch-attempted', 'started_at': 5}})
        self.cycle()
        self.assertEqual([e['key'] for e in self.calls], ['builder_turn_limit:launch'])


class RecoveryConfigTests(unittest.TestCase):
    def test_positive_integer_recovery_threshold(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'fleet.yml'
            c = {'version': 1, 'repo': 'owner/project', 'root': directory,
                 'orca_repo_id': 'repo', 'pad_workspace': 'workspace', 'orca': '/orca',
                 'builder': {'model': 'model', 'resolved_model': 'provider/model',
                             'rules_file': 'rules', 'slots': [directory]},
                 'coordinator': {'run': 'r', 'terminal': 'main'}}
            for value in (0, -1, True, False, 1.5, '2', None):
                with self.subTest(value=value):
                    c['builder']['alert_recovery_cycles'] = value
                    path.write_text(yaml.safe_dump(c))
                    with self.assertRaisesRegex(ValueError, 'alert_recovery_cycles'):
                        config.load(path)

    def test_turn_ceiling_default_override_and_disabled_values(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'fleet.yml'
            c = {'version': 1, 'repo': 'owner/project', 'root': directory,
                 'orca_repo_id': 'repo', 'pad_workspace': 'workspace', 'orca': '/orca',
                 'builder': {'model': 'model', 'resolved_model': 'provider/model',
                             'rules_file': 'rules', 'slots': [directory]},
                 'coordinator': {'run': 'r', 'terminal': 'main'}}
            path.write_text(yaml.safe_dump(c))
            self.assertEqual(config.load(path)['builder']['max_turns'], 300)
            for value in (250, 1, 0, None, -1, True, False, 1.5, '2', []):
                with self.subTest(value=value):
                    c['builder']['max_turns'] = value
                    path.write_text(yaml.safe_dump(c))
                    if value is None or (type(value) is int and value >= 0):
                        self.assertEqual(config.load(path)['builder']['max_turns'], value)
                    else:
                        with self.assertRaisesRegex(ValueError, 'builder.max_turns'):
                            config.load(path)
