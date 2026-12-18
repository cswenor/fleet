import copy
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from fleet import health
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
