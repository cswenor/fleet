import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import yaml

from fleet import config, health, state, supervisor
from fleet.commands import CommandError


class MainObservationTests(unittest.TestCase):
    def observe(self, text='', terminal=None, truncated=False, current=None,
                omitted_hosts=None, require_current_agent=False,
                pane_agents=('omp',), process_inventory_truncated=False):
        terminal = terminal or {'handle': 'main', 'connected': True, 'incarnationId': 'one',
                                'worktreeId': 'tree', 'tabId': 'tab', 'leafId': 'leaf',
                                'agentIdentity': 'omp'}
        def native(c, *args):
            if args[:2] == ('terminal', 'list'):
                return {'terminals': [] if terminal == 'missing' else [terminal], 'truncated': truncated,
                        'hostScope': {'omittedHostIds': omitted_hosts or []}}
            if args[:2] == ('terminal', 'read'):
                return {'terminal': {'tail': text.splitlines()}}
            if args[:2] == ('worktree', 'ps'):
                return {'truncated': process_inventory_truncated,
                        'worktrees': [{'worktreeId': 'tree',
                                       'agents': [{'paneKey': 'tab:leaf', 'agentType': kind}
                                                  for kind in pane_agents]}]}
            if args[:2] == ('terminal', 'show'):
                return {'terminal': current or terminal}
            self.fail(args)
        with patch.object(health, 'orca', side_effect=native):
            return health.coordinator({'coordinator': {'terminal': 'main'}},
                                      require_current_agent=require_current_agent)

    def test_strict_admission_does_not_borrow_omp_screen_after_process_exits(self):
        screens = json.loads((Path(__file__).parent / 'fixtures' /
                              'orca-main-ui.json').read_text())
        text = '\n'.join(next(iter(screens.values()))['tail'])
        terminal = {'handle': 'main', 'connected': True, 'incarnationId': 'one',
                    'worktreeId': 'tree', 'tabId': 'tab', 'leafId': 'leaf',
                    'agentIdentity': 'omp'}
        self.assertEqual(self.observe(text, terminal, require_current_agent=True)['state'], 'up')
        shell = {**terminal, 'agentIdentity': None}
        self.assertEqual(self.observe(text, terminal, current=shell,
                                      require_current_agent=True)['state'], 'unknown')

    def test_captured_busy_and_idle_main_screens_remain_up(self):
        screens = json.loads((Path(__file__).parent / 'fixtures' /
                              'orca-main-ui.json').read_text())
        for name, screen in screens.items():
            with self.subTest(name=name):
                self.assertEqual(self.observe('\n'.join(screen['tail']))['state'], 'up')

    def test_captured_ask_form_and_booldeck_are_up_but_not_idle(self):
        fixtures = Path(__file__).parent / 'fixtures'
        screens = json.loads((fixtures / 'omp-19.4-ask.json').read_text())
        # Orca terminal read --screen from omp 19.4.9: 40 rows (full), 14 rows
        # (compact), then Tab to the second fieldset (scrolled). The form uses
        # sample values; the UI is real. Only the workspace footer was redacted.
        screens.update(json.loads((fixtures / 'omp-19.4-ask-radio.json').read_text()))
        for name, screen in screens.items():
            with self.subTest(name=name):
                text = '\n'.join(screen)
                self.assertEqual(health.omp_ui(text), 'ask')
                observed = self.observe(text)
                self.assertEqual((observed['state'], observed['reason']),
                                 ('up', 'awaiting owner input (ask prompt)'))

    def test_current_ask_requires_both_widget_and_footer_boundary(self):
        fixtures = Path(__file__).parent / 'fixtures'
        screens = json.loads((fixtures / 'omp-19.4-ask.json').read_text())
        radio = json.loads((fixtures / 'omp-19.4-ask-radio.json').read_text())['scrolled']
        form = screens['form']
        for screen in (form[-3:], form[1:], form[:-1], [*form, 'new transcript'],
                       screens['booldeck'][:-3], radio[:-3], radio[-3:]):
            with self.subTest(screen=screen):
                self.assertEqual(self.observe('\n'.join(screen))['state'], 'unknown')

    def test_draft_and_permission_dialog_remain_distinct_from_ask(self):
        screens = json.loads((Path(__file__).parent / 'fixtures' /
                              'omp-18.17-retirement.json').read_text())
        draft = [*screens['idle'][:-1], '╰─ unsent text']
        for expected, screen in (('idle', screens['idle']), ('draft', draft),
                                 ('dialog', screens['permission'])):
            with self.subTest(ui=expected):
                text = '\n'.join(screen)
                self.assertEqual(health.omp_ui(text), expected)
                self.assertEqual(self.observe(text)['reason'], 'live omp UI')

    def test_screenless_main_requires_unique_exact_pane_agent(self):
        captured = json.loads((Path(__file__).parent / 'fixtures' /
                               'orca-screen-unavailable.json').read_text())
        terminal = captured['terminal']
        processes = captured['processes']

        def observe(screen=None, inventory=None, current=None):
            def native(c, *args):
                if args[:2] == ('terminal', 'list'):
                    return {'terminals': [terminal]}
                if args[:2] == ('terminal', 'read'):
                    return {'terminal': captured['screen'] if screen is None else screen}
                if args[:2] == ('worktree', 'ps'):
                    return processes if inventory is None else inventory
                if args[:2] == ('terminal', 'show'):
                    return {'terminal': terminal if current is None else current}
                self.fail(args)
            with patch.object(health, 'orca', side_effect=native):
                return health.coordinator({'coordinator': {'terminal': terminal['handle']}})

        self.assertEqual(observe()['state'], 'up')
        self.assertEqual(observe()['reason'], 'screen unavailable; omp agent present')
        self.assertFalse(health.shell_ready(captured['screen']))
        self.assertEqual(health.omp_ui('\n'.join(captured['screen']['tail'])), 'unknown')
        for change in ('missing', 'other-pane', 'other-type', 'duplicate', 'truncated',
                       'omitted-host', 'other-worktree'):
            inventory = copy.deepcopy(processes)
            agents = inventory['worktrees'][0]['agents']
            if change == 'missing':
                agents.clear()
            elif change == 'other-pane':
                agents[0]['paneKey'] = 'another:pane'
            elif change == 'other-type':
                agents[0]['agentType'] = 'codex'
            elif change == 'duplicate':
                agents.append(copy.deepcopy(agents[0]))
            elif change == 'truncated':
                inventory['truncated'] = True
            elif change == 'omitted-host':
                inventory['hostScope']['omittedHostIds'] = ['remote']
            else:
                inventory['worktrees'][0]['worktreeId'] = 'another'
            with self.subTest(change=change):
                self.assertEqual(observe(inventory=inventory)['state'], 'unknown')
        self.assertEqual(observe(current={**terminal, 'incarnationId': 'replacement'})['state'],
                         'unknown')
        self.assertEqual(observe(current={**terminal, 'agentIdentity': None})['state'], 'unknown')
        self.assertEqual(observe(current={**terminal, 'connected': False})['state'], 'unknown')
        self.assertEqual(observe(current={**terminal, 'leafId': 'replacement'})['state'], 'unknown')
        self.assertEqual(observe(screen={'tail': ['garbled']})['state'], 'unknown')
        self.assertEqual(observe(screen={'tail': ['dev@host:~/project$']})['state'], 'suspect')

    def test_shell_prompt_after_narrow_footer_without_omp_process_is_suspect(self):
        screen = ' ⠋ 31h > 📁 …ters ▶─────────49%┃─────1M ×21─\n╰─\n   dev@host:~/project$'
        result = self.observe(screen, pane_agents=())
        self.assertEqual((result['state'], result['reason']),
                         ('suspect', 'omp UI on screen but no omp process'))

    def test_retained_nonempty_narrow_frame_needs_current_omp_process(self):
        screen = ' ⠋ 31h > 📁 …ters ▶──49%\n╰─ queued one\n   dev@host:~/project$'
        result = self.observe(screen, pane_agents=())
        self.assertEqual((result['state'], result['reason']),
                         ('suspect', 'omp UI on screen but no omp process'))
        self.assertEqual(self.observe(screen)['state'], 'up')
        self.assertEqual(self.observe(screen, process_inventory_truncated=True)['state'],
                         'unknown')

    def test_captured_retained_omp_frame_after_exit_is_suspect(self):
        # /exit left the identical frame in an isolated pane whose shell waited
        # silently in read. IDs and screen text are masked; unrelated inventory
        # rows are omitted, retaining every agent from the matching worktree.
        captured = json.loads((Path(__file__).parent / 'fixtures' /
                               'orca-retained-omp-frame.json').read_text())
        handle = captured['terminal_show']['terminal']['handle']
        responses = {
            ('terminal', 'list'): captured['terminal_list'],
            ('terminal', 'read', '--terminal', handle, '--screen'): captured['screen'],
            ('worktree', 'ps'): captured['process_inventory'],
            ('terminal', 'show', '--terminal', handle): captured['terminal_show'],
        }
        with patch.object(health, 'orca', side_effect=lambda _, *args: responses[args]):
            result = health.coordinator({'coordinator': {'terminal': handle}})

        self.assertEqual((result['state'], result['reason']),
                         ('suspect', 'omp UI on screen but no omp process'))

    def test_pasted_shell_prompt_in_multiline_draft_keeps_main_up(self):
        for border in ('╰─', '╰─ queued one'):
            with self.subTest(border=border):
                screen = f' π > ◑ Sol > idle\n{border}\n   dev@host:~/project$'
                self.assertEqual(health.omp_ui(screen), 'draft')
                self.assertEqual(self.observe(screen)['state'], 'up')

    def test_shell_crash_and_healthy_ui(self):
        self.assertEqual(self.observe('dev@host:~/project$')['state'], 'suspect')
        crash = '[Uncaught Exception] Error: Native shell returned an invalid execution trace'
        result = self.observe(crash + '\nRun omp --resume to recover\ndev@host:~/project$')
        self.assertEqual(result['reason'], 'omp crash')
        self.assertEqual(result['evidence'], crash)
        self.assertEqual(result['recovery_hint'], 'Run omp --resume to recover')
        for footer in [' π > ◑ GPT-6.1 Sol>', ' ⠋ Working > ◑ GPT-6.1 Sol>']:
            self.assertEqual(self.observe(crash + '\n' + footer + '\n╰─')['state'], 'up')
        self.assertEqual(self.observe('[Recovery] retry required')['state'], 'suspect')

    def test_retained_crash_above_unknown_application_is_not_current(self):
        for tail in ['custom prompt>', 'other application running', 'user@host %']:
            with self.subTest(tail=tail):
                self.assertEqual(self.observe('[Recovery] old error\n' + tail)['state'], 'unknown')
        self.assertEqual(self.observe('[Uncaught Exception] Error: failed\n'
                                      '    at run (/app/main.js:1:2)\n'
                                      'Resume this session with\nomp --resume session-id')['state'],
                         'suspect')

    def test_missing_disconnected_and_unknown_are_distinct(self):
        self.assertEqual(self.observe(terminal='missing')['state'], 'down')
        for fields in [{'connected': False}, {'orphaned': True}]:
            terminal = {'handle': 'main', 'incarnationId': 'one', 'connected': True, **fields}
            self.assertEqual(self.observe(terminal=terminal)['state'], 'down')
        self.assertEqual(self.observe('custom prompt>')['state'], 'unknown')
        self.assertEqual(self.observe(terminal='missing', truncated=True)['state'], 'unknown')
        self.assertEqual(self.observe(terminal={'handle': 'main', 'connected': True})['state'], 'unknown')
        self.assertEqual(self.observe('dev@host:~$', current={'incarnationId': 'two', 'connected': True})['state'], 'unknown')
        with patch.object(health, 'orca', side_effect=CommandError('private diagnostic')):
            result = health.coordinator({'coordinator': {'terminal': 'main'}})
        self.assertEqual(result['state'], 'unknown')
        self.assertNotIn('private diagnostic', str(result))

    def test_omitted_host_is_unknown_not_a_missing_main(self):
        result = self.observe(terminal='missing', omitted_hosts=['remote-host'])
        self.assertEqual(result['state'], 'unknown')

    def test_evidence_is_bounded_and_credentials_are_removed(self):
        result = self.observe('[Uncaught Exception] token=superprivate password=hidden ' + 'x' * 400)
        self.assertNotIn('superprivate', result['evidence'])
        self.assertNotIn('hidden', result['evidence'])
        self.assertLessEqual(len(result['evidence']), 200)


class MainDeliveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.c = {'_state': directory.name, 'coordinator': {'run': 'project', 'terminal': 'main',
                  'escalation_run': 'run_safety', 'liveness_minutes': 5},
                  'hooks': {}, 'status': {'url': '', 'token_env': ''}}
        self.s = {'errors': [], 'inventory': {'builders': []},
                  'quota': {'known': True, 'may_start': True}, 'disk': {'low': False},
                  'coordinator': {'terminal': 'main', 'incarnation_id': 'one', 'state': 'suspect',
                                  'reason': 'bare shell prompt', 'evidence': 'supported bare shell prompt'}}
        self.calls = []

    def cycle(self, now):
        with patch.object(supervisor.snapshot, 'collect', return_value=copy.deepcopy(self.s)), \
                patch.object(supervisor.time, 'time', return_value=now), \
                patch.object(supervisor, 'enqueue', side_effect=lambda c, e, r: self.calls.append((e, r))):
            supervisor.cycle(self.c)

    def test_threshold_dedupe_recovery_and_recurrence(self):
        self.cycle(100)
        self.cycle(399)
        self.assertEqual(self.calls, [])
        self.cycle(400)
        self.cycle(999)
        self.assertEqual([r for _, r in self.calls], ['run:project', 'run:run_safety'])
        self.assertEqual(self.calls[0][0]['type'], 'question')
        self.assertIn('minutes down=5.00', self.calls[0][0]['body'])
        self.s['coordinator']['state'] = 'up'
        self.cycle(1000)
        self.s['coordinator']['state'] = 'suspect'
        self.cycle(1001)
        self.cycle(1301)
        self.assertEqual([r for _, r in self.calls], ['run:project', 'run:run_safety'] * 2)

    def test_crash_threshold_and_new_incarnation_reset(self):
        self.s['coordinator'].update(reason='omp crash', evidence='[Recovery] failure')
        self.cycle(0)
        self.s['coordinator']['incarnation_id'] = 'two'
        self.cycle(299)
        self.cycle(300)
        self.assertEqual(self.calls, [])
        self.cycle(599)
        self.assertIn('[Recovery] failure', self.calls[0][0]['body'])

    def test_missing_is_immediate_unknown_is_nonurgent(self):
        self.s['coordinator'].update(state='down', reason='terminal missing', incarnation_id=None)
        self.cycle(0)
        self.cycle(600)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[0][0]['type'], 'question')
        self.s['coordinator'].update(state='unknown', reason='terminal observation unavailable')
        self.cycle(601)
        self.cycle(602)
        self.assertEqual(len(self.calls), 2)
        self.cycle(603)
        self.assertEqual(len(self.calls), 4)
        self.assertNotIn('type', self.calls[-1][0])

    def test_healthy_main_and_same_run_do_not_duplicate(self):
        self.c['coordinator']['escalation_run'] = 'project'
        self.s['coordinator']['state'] = 'up'
        self.cycle(0)
        self.assertEqual(self.calls, [])
        self.s['coordinator']['state'] = 'down'
        self.cycle(1)
        self.assertEqual([r for _, r in self.calls], ['run:project'])


    def test_unknown_is_not_recovery_and_does_not_repeat(self):
        self.s['coordinator']['state'] = 'down'
        self.cycle(0)
        self.s['coordinator']['state'] = 'unknown'
        self.cycle(10)
        self.cycle(100)
        self.cycle(101)
        self.s['coordinator']['state'] = 'down'
        self.cycle(200)
        self.assertEqual([e['subject'] for e, r in self.calls if r == 'run:project'],
                         ['[urgent] Main main_down', 'Main main_unknown'])

    def test_disconnected_reconnect_to_shell_is_one_outage_until_live_ui(self):
        self.s['coordinator'].update(state='down', reason='terminal disconnected or orphaned')
        self.cycle(0)
        self.s['coordinator'].update(state='suspect', reason='bare shell prompt')
        self.cycle(1)
        self.cycle(300)
        self.assertEqual([r for _, r in self.calls], ['run:project', 'run:run_safety'])
        self.s['coordinator']['state'] = 'up'
        self.cycle(301)
        self.s['coordinator']['state'] = 'suspect'
        self.cycle(302)
        self.cycle(602)
        self.assertEqual([r for _, r in self.calls], ['run:project', 'run:run_safety'] * 2)

    def test_unknown_before_threshold_requires_new_observation_window(self):
        self.cycle(0)
        self.s['coordinator']['state'] = 'unknown'
        self.cycle(299)
        self.cycle(600)
        self.s['coordinator']['state'] = 'suspect'
        self.cycle(601)
        self.assertFalse(any(e.get('type') == 'question' for e, _ in self.calls))
        self.cycle(901)
        self.assertEqual(sum(e.get('type') == 'question' for e, _ in self.calls), 2)

    def test_transient_unknown_and_up_reset_streak(self):
        self.s['coordinator']['state'] = 'unknown'
        self.cycle(0)
        self.cycle(1)
        self.assertEqual(self.calls, [])
        self.s['coordinator']['state'] = 'up'
        self.cycle(2)
        self.s['coordinator']['state'] = 'unknown'
        self.cycle(3)
        self.cycle(4)
        self.assertEqual(self.calls, [])
        self.cycle(5)
        occurrence = self.calls[0][0]['occurrence']
        self.cycle(6)
        self.cycle(600)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(occurrence, [['main', 'one'], 3, 'main_unknown'])
        ledger = state.read(self.c, 'supervisor', {})
        self.assertEqual(ledger['active_alerts']['main:main_unknown'],
                         supervisor.event_signature(self.calls[0][0]))

    def test_identity_change_resets_unknown_streak(self):
        self.s['coordinator']['state'] = 'unknown'
        self.cycle(0)
        self.cycle(1)
        self.s['coordinator']['incarnation_id'] = 'two'
        self.cycle(2)
        self.cycle(3)
        self.assertEqual(self.calls, [])
        self.cycle(4)
        self.assertEqual(self.calls[0][0]['occurrence'],
                         [['main', 'two'], 2, 'main_unknown'])

    def test_suspect_and_down_reset_unknown_streak_without_delaying_down(self):
        for observed in ('suspect', 'down'):
            with self.subTest(observed=observed):
                self.s['coordinator']['state'] = 'up'
                self.cycle(0)
                self.calls.clear()
                self.s['coordinator']['state'] = 'unknown'
                self.cycle(1)
                self.cycle(2)
                self.s['coordinator']['state'] = observed
                self.cycle(3)
                down = [e for e, r in self.calls if r == 'run:project']
                self.assertEqual([e['subject'] for e in down],
                                 ['[urgent] Main main_down'] if observed == 'down' else [])
                self.s['coordinator']['state'] = 'unknown'
                self.cycle(4)
                self.cycle(5)
                self.assertFalse(any(e['subject'] == 'Main main_unknown' for e, _ in self.calls))
                self.cycle(6)
                self.assertEqual(sum(e['subject'] == 'Main main_unknown' for e, _ in self.calls), 2)

    def test_threshold_one_reports_first_unknown(self):
        self.c['coordinator']['unknown_alert_cycles'] = 1
        self.s['coordinator']['state'] = 'unknown'
        self.cycle(0)
        self.assertEqual([r for _, r in self.calls], ['run:project', 'run:run_safety'])

class MainConfigTests(unittest.TestCase):
    def test_invalid_liveness_and_escalation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'fleet.yml'
            c = {'version': 1, 'repo': 'owner/project', 'root': directory, 'lane_log': 'log',
                 'orca_repo_id': 'repo', 'pad_workspace': 'workspace', 'orca': '/orca',
                 'builder': {'model': 'model', 'resolved_model': 'provider/model',
                             'rules_file': 'rules', 'slots': [str(Path(directory).resolve())]},
                 'coordinator': {'run': 'r', 'terminal': 'main'}}
            path.write_text(yaml.safe_dump(c))
            self.assertEqual(config.load(path)['coordinator']['unknown_alert_cycles'], 3)
            for value in (1, 5):
                current = copy.deepcopy(c)
                current['coordinator']['unknown_alert_cycles'] = value
                path.write_text(yaml.safe_dump(current))
                self.assertEqual(config.load(path)['coordinator']['unknown_alert_cycles'], value)
            for key, values in [('liveness_minutes', [0, -1, True, '5', None, float('inf'), float('nan')]),
                                ('unknown_alert_cycles', [0, -1, True, False, 1.5, '3', None]),
                                ('escalation_run', ['', True, 'run:run_bad', 'terminal'])]:
                for value in values:
                    with self.subTest(key=key, value=value):
                        current = copy.deepcopy(c)
                        current['coordinator'][key] = value
                        path.write_text(yaml.safe_dump(current))
                        with self.assertRaisesRegex(ValueError, 'coordinator.' + key):
                            config.load(path)
