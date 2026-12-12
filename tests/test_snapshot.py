from contextlib import redirect_stdout
import io
import json
import tempfile
import unittest
from unittest.mock import patch
from fleet import cli, github_usage, launcher, snapshot, state


class MainStatusTests(unittest.TestCase):
    def test_plain_status_renders_unconfirmed_and_only_held_legacy_receipts(self):
        with tempfile.TemporaryDirectory() as directory:
            slots = ('/legacy-held', '/legacy-released', '/startup-failed')
            c = {'_state': directory, 'builder': {'slots': slots}}
            launches = {slot: {'id': 'launch-' + slot[1:], 'ref': 'TASK-1', 'terminal': 'pane-' + slot[1:],
                               'worktree': {'path': slot}, 'terminal_incarnation_id': 'inc'}
                        for slot in slots}
            launches[slots[2]]['startup'] = 'launch_unconfirmed'
            state.write(c, 'launches', launches)
            state.write(c, 'retirements', {slots[0]: {
                'launch_id': 'launch-legacy-held', 'terminal': 'pane-legacy-held',
                'terminal_incarnation_id': 'inc', 'stage': 'shell-verified-with-residue',
                'residue_cleanup': {'stage': 'input-attempted'}}})
            builders = [{'path': slot, 'terminal': launches[slot]['terminal'], 'incarnation_id': 'inc',
                         'connected': True, 'shell_ready': True, 'task': None, 'model': None,
                         'flags': [], 'state': 'idle'} for slot in slots[:2]]
            data = {'repo': 'owner/project', 'errors': [], 'inventory': {'builders': builders},
                    'pending_starts': snapshot._pending_starts(c)}
            with patch.object(cli, 'load', return_value=c), patch('sys.argv', ['fleet', 'status']), \
                    patch.object(github_usage, 'consumers', return_value=None), \
                    patch.object(snapshot, 'collect', return_value=data), redirect_stdout(io.StringIO()) as out:
                self.assertEqual(cli.main(), 0)
            rows = [line.strip() for line in out.getvalue().splitlines() if line.startswith('  Launch ')]
            self.assertCountEqual(rows, [
                'Launch TASK-1 launch-legacy-held /legacy-held: legacy startup unknown',
                'Launch TASK-1 launch-startup-failed /startup-failed: launch_unconfirmed',
            ])

    def test_expected_scratch_and_unmatched_stray_are_distinct(self):
        result = snapshot.render({
            'repo': 'owner/project', 'errors': [],
            'inventory': {'stray_worktrees': ['/scratch/wt', '/other'],
                          'expected_worktrees': ['/scratch/wt']}})
        self.assertIn('Expected scratch worktree: /scratch/wt', result.splitlines())
        self.assertIn('Stray worktree: /other', result.splitlines())
        self.assertNotIn('Stray worktree: /scratch/wt', result.splitlines())

    def test_coordinator_observation_is_visible(self):
        for state, reason, expected in (
                ('up', 'live omp UI', 'Main: up (live omp UI)'),
                ('down', 'terminal missing', 'Main: DOWN (terminal missing)'),
                ('suspect', 'bare shell prompt', 'Main: suspect (bare shell prompt)'),
                ('unknown', 'screen state unrecognized', 'Main: unknown (screen state unrecognized)')):
            with self.subTest(state=state):
                result = snapshot.render({'repo': 'owner/project', 'errors': [],
                                          'coordinator': {'terminal': 'main', 'state': state,
                                                          'reason': reason}})
                self.assertEqual([line for line in result.splitlines() if line.startswith('Main:')],
                                 [expected])

    def test_unconfigured_coordinator_is_omitted(self):
        for observation in (None, {}, {'terminal': None, 'state': 'unknown'}):
            with self.subTest(observation=observation):
                data = {'repo': 'owner/project', 'errors': []}
                if observation is not None:
                    data['coordinator'] = observation
                self.assertFalse(any(line.startswith('Main:')
                                     for line in snapshot.render(data).splitlines()))


class CollectionReasonTests(unittest.TestCase):
    def test_bad_launch_ledgers_refuse_admission_but_preserve_other_sources(self):
        with tempfile.TemporaryDirectory() as directory:
            c = {'repo': 'owner/project', 'root': '.', 'quota': {}, '_state': directory,
                 'builder': {'max': 1, 'slots': ['/lane']}, 'disk': {'path': '/', 'min_free_gb': 0}}
            read = state.read
            order = []

            def read_ledger(config, name, default):
                order.append(name)
                if name == 'last-launch':
                    raise PermissionError('unreadable launch pointer')
                return read(config, name, default)

            def inventory(*args):
                order.append('inventory')
                return {'builders': []}

            with patch.object(state, 'read', side_effect=read_ledger), \
                    patch.object(snapshot.health, 'collect', side_effect=inventory), \
                    patch.object(snapshot.health, 'coordinator', return_value={'state': 'up'}), \
                    patch.object(snapshot.health, 'add_pr_stalls'), \
                    patch.object(snapshot, '_github', return_value={'prs': []}), \
                    patch.object(snapshot.quota, 'collect', return_value={'may_start': True}):
                unreadable = snapshot.collect(c)
                self.assertLess(order.index('last-launch'), order.index('inventory'))
                (state.directory(c) / 'launches.json').write_text('{')
                invalid = snapshot.collect(c)

            self.assertEqual(unreadable['errors'], ['pending_starts collection unavailable'])
            self.assertIn('launches collection unavailable', invalid['errors'])
            for result in (unreadable, invalid):
                self.assertNotIn('pending_starts', result)
                self.assertEqual(snapshot.may_start(c, result)['reasons'], result['errors'])
                self.assertEqual(result['inventory'], {'builders': []})
                self.assertEqual(result['github'], {'prs': []})
                self.assertEqual(result['coordinator'], {'state': 'up'})

    def test_collection_failure_is_immediate_with_safe_reason(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        c = {'repo': 'owner/project', 'root': '.', 'quota': {}, '_state': directory.name,
             'disk': {'path': '/', 'min_free_gb': 0}}
        cases = [
            ('ghp_private', 'ghp_private'),
            ('Authorization: Bearer short-auth', 'short-auth'),
            ('Bearer short-auth', 'short-auth'),
            ('password=pass123', 'pass123'),
            ('custom-private-value', 'custom-private-value'),
            ('z' * 48, 'z' * 48),
            ('https://url-user:url-pass@example.test/path', 'url-pass'),
            ('ssh://url-user:url-pass@example.test/path', 'url-user'),
            ('PRIVATE_SETTING=assignment-value', 'assignment-value'),
            ('--pass\x1b[0mword "alpha beta"', 'beta'),
            ('pass\x1b[0mword="alpha beta"', 'beta'),
            ('--pass\x1b]0;title\x07word "alpha beta"', 'beta'),
            ('password="alpha beta"', 'beta'),
            ("secret: 'alpha beta'", 'beta'),
            ('api_key="alpha \\"beta\\" gamma"', 'gamma'),
            ('--password "alpha beta"', 'beta'),
            ("--password='alpha beta'", 'beta'),
            ('--password="alpha \\"beta\\" gamma"', 'gamma'),
            ('--password "alpha beta', 'beta'),
            ('--token argument-value', 'argument-value')]
        for message, secret in cases:
            with self.subTest(message=message), patch.dict(
                    'os.environ', {'CUSTOM_SETTING': 'custom-private-value'}), patch.object(
                    snapshot.health, 'collect', return_value={}), patch.object(
                    snapshot.health, 'coordinator', return_value={}), patch.object(
                    snapshot.quota, 'collect', return_value={}), patch.object(
                    snapshot.github, 'collect', side_effect=ValueError('failure: ' + message)):
                result = snapshot.collect(c)
            self.assertEqual(result['errors'], ['github collection unavailable'])
            reason = result['error_details']['github collection unavailable']
            self.assertTrue(reason.startswith('ValueError: failure:'))
            self.assertNotIn(secret, reason)

    def test_reasons_redact_before_bounding_and_keep_only_first_line(self):
        secrets = ['ghp_private', 'github_pat_private', 'short-auth', 'pass123',
                   'custom-private-value', 'z' * 48, 'url-user', 'url-pass',
                   'assignment-value', 'argument-value']
        message = ('request failed: ghp_private github_pat_private '
                   'Bearer short-auth password=pass123 custom-private-value ' + 'z' * 48 +
                   ' https://url-user:url-pass@example.test/private?key=hidden '
                   'PRIVATE_SETTING=assignment-value --token argument-value')
        with patch.dict('os.environ', {'CUSTOM_SETTING': 'custom-private-value'}):
            reason = snapshot._collection_reason(ValueError(message + '\nsecond line'))
        self.assertTrue(reason.startswith('ValueError: request failed:'))
        self.assertLessEqual(len(reason), 200)
        self.assertNotIn('second line', reason)
        for secret in secrets:
            self.assertNotIn(secret, reason)


class PublicationAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.c = {'repo': 'owner/project', 'root': '.', '_state': self.directory.name,
                  'builder': {'max': 8, 'slots': ['/lane']}, 'publication': {'mode': 'auto_merge'},
                  'disk': {'path': '/', 'min_free_gb': 0}}
        self.healthy = {'errors': [], 'quota': {'may_start': True},
                        'disk': {'low': False}, 'inventory': {'builders': []}}

    def test_missing_and_unsafe_protection_withhold_otherwise_healthy_launch(self):
        for guard in (None, {}, {'verified': False, 'reason': 'live protection unavailable'}):
            with self.subTest(guard=guard):
                data = dict(self.healthy)
                data['publication'] = guard
                result = snapshot.may_start(self.c, data)
                self.assertFalse(result['may_start'])

    def test_verified_protection_allows_otherwise_healthy_launch(self):
        data = {**self.healthy, 'publication': {'verified': True}}
        self.assertTrue(snapshot.may_start(self.c, data)['may_start'])

    def test_manual_admission_is_unchanged_without_guard(self):
        self.c['publication']['mode'] = 'manual'
        self.assertTrue(snapshot.may_start(self.c, self.healthy)['may_start'])

    def test_pending_and_unconfirmed_receipts_reserve_capacity_until_reconciled(self):
        self.c['publication']['mode'] = 'manual'
        self.c['builder']['max'] = 1
        builder = {'path': '/lane', 'connected': True, 'shell_ready': True,
                   'terminal': 'term', 'incarnation_id': 'inc', 'launch_id': 'launch'}
        self.healthy['inventory']['builders'] = [builder]
        receipt = {'id': 'launch', 'startup': 'pending', 'terminal': 'term',
                   'terminal_incarnation_id': 'inc', 'worktree': {'path': '/lane'}}

        def admission():
            return snapshot.may_start(self.c, {**self.healthy,
                                               'pending_starts': snapshot._pending_starts(self.c)})

        state.write(self.c, 'launches', {'/lane': receipt})
        self.assertIn('builder cap reached', admission()['reasons'])

        self.c['builder']['max'] = 2
        for field in ('terminal', 'incarnation_id', 'launch_id'):
            with self.subTest(different=field):
                self.healthy['inventory']['builders'] = [{**builder, 'connected': False, field: 'old'}]
                self.assertTrue(admission()['may_start'])
        self.healthy['inventory']['builders'] = [{**builder, 'shell_ready': False}]
        self.assertTrue(admission()['may_start'])

        self.c['builder']['max'] = 1
        self.healthy['inventory']['builders'] = [builder]
        state.record_launch_startup(self.c, receipt, 'launch_unconfirmed')
        self.assertIn('builder cap reached', admission()['reasons'])
        state.write(self.c, 'reconciliations', {'launch': {'slot': '/lane', 'launch_id': 'launch'}})
        self.assertTrue(admission()['may_start'])

    def test_legacy_canonical_reserves_capacity_without_an_exact_ready_shell(self):
        self.c['publication']['mode'] = 'manual'
        self.c['builder']['max'] = 1
        receipt = {'id': 'legacy', 'terminal': 'term', 'terminal_incarnation_id': 'inc',
                   'worktree': {'path': '/lane'}, 'ref': 'TASK-1'}
        state.write(self.c, 'launches', {'/lane': receipt})
        ready = {'path': '/lane', 'terminal': 'term', 'incarnation_id': 'inc',
                 'connected': True, 'shell_ready': True, 'launch_id': 'legacy'}
        for builders in ([], [{**ready, 'terminal': 'other'}], [{**ready, 'incarnation_id': 'stale'}],
                         [{**ready, 'connected': False}], [ready]):
            with self.subTest(builders=builders):
                status = {**self.healthy, 'inventory': {'builders': builders},
                          'pending_starts': snapshot._pending_starts(self.c)}
                self.assertEqual(snapshot.may_start(self.c, status)['may_start'], builders == [ready])
        state.write(self.c, 'retirements', {'/lane': {
            'launch_id': receipt['id'], 'terminal': 'term', 'terminal_incarnation_id': 'inc',
            'stage': 'shell-verified'}})
        self.assertEqual(snapshot._pending_starts(self.c), [])

    def test_startup_completing_during_inventory_keeps_earlier_reservation(self):
        self.c['publication']['mode'] = 'manual'
        self.c['builder']['max'] = 1
        receipt = {'id': 'launch', 'startup': 'pending', 'terminal': 'term',
                   'worktree': {'path': '/lane'}}
        state.write(self.c, 'launches', {'/lane': receipt})

        def stale_shell(*args):
            state.record_launch_startup(self.c, receipt, 'session_started')
            return {'builders': [{'path': '/lane', 'connected': True, 'shell_ready': True}]}

        with patch.object(snapshot.health, 'collect', side_effect=stale_shell), \
                patch.object(snapshot.health, 'coordinator', return_value={}), \
                patch.object(snapshot.quota, 'collect', return_value={'may_start': True}), \
                patch.object(snapshot, '_github', return_value={}):
            observed = snapshot.collect(self.c)
        self.assertEqual(snapshot.may_start(self.c, observed)['reasons'], ['builder cap reached'])
        with_startup_complete = {**observed, 'pending_starts': snapshot._pending_starts(self.c)}
        self.assertEqual(snapshot.may_start(self.c, with_startup_complete)['reasons'], ['builder cap reached'])
        self.assertTrue(snapshot.may_start(self.c, with_startup_complete,
                                           retiring=('/lane', 'launch'))['may_start'])
        state.write(self.c, 'launches', {'/lane': {**receipt, 'id': 'next-launch'}})
        self.assertEqual(snapshot._pending_starts(self.c)[0]['launch_id'], 'next-launch')

    def test_may_start_checks_reservations_on_both_sides_of_inventory(self):
        self.c['publication']['mode'] = 'manual'
        self.c['builder']['max'] = 1
        attempt = {'launch_id': 'launch', 'stage': 'launch-attempted', 'ref': 'TASK-1',
                   'slot': '/lane', 'worktree': {'path': '/lane'}}

        for case in ('reserved-during', 'released-during', 'unreadable-after', 'readable-after'):
            with self.subTest(case=case):
                state.write(self.c, 'reconciliations', {})
                state.write(self.c, 'launch-preparations', {'/lane': attempt} if case == 'released-during' else {})

                after_inventory = False

                def inventory(*args):
                    nonlocal after_inventory
                    after_inventory = True
                    if case == 'released-during':
                        state.write(self.c, 'reconciliations', {
                            'launch': {'slot': '/lane', 'launch_id': 'launch'}})
                    elif case == 'reserved-during':
                        state.write(self.c, 'launch-preparations', {'/lane': attempt})
                    return {'builders': []}

                read = state.read
                def read_ledger(config, name, default):
                    if name == 'launch-preparations' and (
                            (case == 'unreadable-after' and after_inventory)
                            or (case == 'readable-after' and not after_inventory)):
                        raise PermissionError('launch ledger unreadable')
                    return read(config, name, default)

                stdout = io.StringIO()
                with patch('sys.argv', ['fleet', 'may-start']), patch.object(cli, 'load', return_value=self.c), \
                        patch.object(snapshot.health, 'collect', side_effect=inventory), \
                        patch.object(snapshot.health, 'coordinator', return_value={}), \
                        patch.object(snapshot.quota, 'collect', return_value={'may_start': True}), \
                        patch.object(snapshot, '_github', return_value={}), \
                        patch.object(state, 'read', side_effect=read_ledger), redirect_stdout(stdout):
                    self.assertEqual(cli.main(), 1)
                reason = ('pending_starts collection unavailable' if case.endswith('-after')
                          else 'builder cap reached')
                reasons = [reason]
                if not case.endswith('-after'):
                    reasons.append('occupied slots with ambiguous ownership: /lane')
                self.assertEqual(json.loads(stdout.getvalue()), {'may_start': False, 'reasons': reasons})

    def test_ownership_switch_during_inventory_keeps_one_occupied_slot(self):
        self.c['publication']['mode'] = 'manual'
        self.c['builder'].update(slots=['/lane', '/other'], max=1)
        old = {'id': 'old', 'ref': 'TASK-1', 'terminal': 'term',
               'terminal_incarnation_id': 'inc', 'worktree': {'path': '/lane'}}
        new = {**old, 'id': 'new', 'ref': 'TASK-2', 'startup': 'pending'}
        attempt = {**new, 'stage': 'launch-attempted', 'launch_id': 'new', 'slot': '/lane'}
        pane = {'path': '/lane', 'terminal': 'term', 'incarnation_id': 'inc',
                'connected': True, 'launch_id': 'old'}

        for in_flight in (True, False):
            with self.subTest(in_flight=in_flight):
                state.write(self.c, 'last-launch', old)
                state.write(self.c, 'launches', {'/lane': old})
                state.write(self.c, 'launch-preparations', {'/lane': attempt} if in_flight else {})

                def inventory(*args):
                    state.write(self.c, 'launch-preparations', {'/lane': attempt})
                    state.write(self.c, 'launches', {'/lane': {**new, 'superseded_last_launch_id': 'old'}})
                    state.write(self.c, 'last-launch', new)
                    return {'builders': [pane]}

                with patch.object(snapshot.health, 'collect', side_effect=inventory), \
                        patch.object(snapshot.health, 'coordinator', return_value={}), \
                        patch.object(snapshot.quota, 'collect', return_value={'may_start': True}), \
                        patch.object(snapshot, '_github', return_value={}):
                    observed = snapshot.collect(self.c, resample_pending=True)
                self.assertEqual({row['launch_id'] for row in observed['pending_starts']}, {'old', 'new'})
                self.assertEqual(snapshot.may_start(self.c, observed)['reasons'],
                                 ['builder cap reached', 'occupied slots with ambiguous ownership: /lane'])
                self.c['builder']['max'] = 2
                self.assertTrue(snapshot.may_start(self.c, observed)['may_start'])
                live_other = {**pane, 'path': '/other', 'terminal': 'other'}
                observed['inventory']['builders'].append(live_other)
                self.assertIn('builder cap reached', snapshot.may_start(self.c, observed)['reasons'])
                self.c['builder']['max'] = 1

    def test_prior_pointer_only_launch_reserves_capacity_without_double_count(self):
        self.c['publication']['mode'] = 'manual'
        receipt = {'id': 'orphan', 'terminal': 'term', 'startup': 'pending',
                   'worktree': {'path': '/lane'}}
        state.write(self.c, 'last-launch', receipt)

        def admission():
            return snapshot.may_start(self.c, {**self.healthy,
                                               'pending_starts': snapshot._pending_starts(self.c)})

        self.c['builder']['max'] = 1
        self.assertIn('builder cap reached', admission()['reasons'])
        state.write(self.c, 'launches', {'/lane': receipt})
        self.c['builder']['max'] = 2
        self.assertTrue(admission()['may_start'])
        state.write(self.c, 'launches', {})
        state.write(self.c, 'reconciliations', {'orphan': {'slot': '/lane', 'launch_id': 'orphan'}})
        self.c['builder']['max'] = 1
        self.assertTrue(admission()['may_start'])

    def test_admission_matrix_counts_configured_slots_independent_of_attribution(self):
        self.c['publication']['mode'] = 'manual'
        slot, launch_id, terminal, incarnation = '/lane', 'launch', 'term', 'inc'
        launch = {'id': launch_id, 'ref': 'TASK-1', 'startup': 'pending',
                  'worktree': {'path': slot}, 'terminal': terminal,
                  'terminal_incarnation_id': incarnation}
        attempt = {**launch, 'stage': 'launch-attempted', 'launch_id': launch_id, 'slot': slot}
        retired = {'stage': 'shell-verified', 'launch_id': launch_id,
                   'terminal': terminal, 'terminal_incarnation_id': incarnation}
        # Columns: exact active, starting/shell, missing, exact disconnected,
        # different terminal disconnected, unattributed active, different launch active.
        cases = {
            'canonical': (1, 1, 1, 1, 1, 1, 1),
            'pre-send': (1, 1, 1, 1, 1, 1, 1),
            'pointer-only': (1, 1, 1, 1, 1, 1, 1),
            'retired': (1, 0, 0, 1, 1, 1, 1),
        }
        for kind, counts in cases.items():
            canonical = {slot: launch} if kind in ('canonical', 'retired') else {}
            pointer = {**launch, 'startup': None} if kind == 'pointer-only' else {}
            retirements = {slot: retired} if kind == 'retired' else {}
            exact = {'path': slot, 'terminal': terminal, 'incarnation_id': incarnation,
                     'launch_id': launch_id, 'connected': True}
            terminal_states = {
                'active': [exact],
                'starting': [{**exact, 'shell_ready': True}],
                'missing': [],
                'disconnected': [{**exact, 'connected': False}],
                'different-disconnected': [{**exact, 'connected': False, 'terminal': 'different'}],
                'unattributed': [{**exact, 'launch_id': None}],
                'different-launch': [{**exact, 'launch_id': 'other'}],
            }
            for (name, builders), count in zip(terminal_states.items(), counts, strict=True):
                with self.subTest(record=kind, terminal=name):
                    state.write(self.c, 'launches', canonical)
                    state.write(self.c, 'last-launch', pointer)
                    state.write(self.c, 'retirements', retirements)
                    state.write(self.c, 'launch-preparations', {slot: attempt} if kind == 'pre-send' else {})
                    observed = {**self.healthy, 'inventory': {'builders': builders},
                                'pending_starts': snapshot._pending_starts(self.c)}
                    for cap in (1, 2, 3):
                        self.c['builder']['max'] = cap
                        self.assertEqual(snapshot.may_start(self.c, observed)['may_start'], count < cap)

                    if name == 'missing':
                        self.c['builder'].update(slots=['/remaining-slot'], max=1)
                        deconfigured = {**observed, 'pending_starts': snapshot._pending_starts(self.c)}
                        self.assertTrue(snapshot.may_start(self.c, deconfigured)['may_start'])
                        self.c['builder']['slots'] = [slot]
                        restored = {**observed, 'pending_starts': snapshot._pending_starts(self.c)}
                        self.assertEqual(snapshot.may_start(self.c, restored)['may_start'], count == 0)

                    diagnostic = {'stage': 'preparation-attempted', 'slot': slot}
                    if kind == 'pre-send':
                        with self.assertRaisesRegex(ValueError, 'unresolved launch attempt launch'):
                            launcher._record_slot(self.c, 'launch-preparations', slot, diagnostic)
                        self.assertEqual(state.read(self.c, 'launch-preparations')[slot], attempt)
                    else:
                        launcher._record_slot(self.c, 'launch-preparations', slot, diagnostic)
                        self.assertEqual(state.read(self.c, 'launches'), canonical)
                        self.assertEqual(state.read(self.c, 'last-launch'), pointer)
                        self.assertEqual(state.read(self.c, 'retirements'), retirements)

    def test_unavailable_live_protection_is_visible_in_snapshot_and_render(self):
        with patch.object(snapshot.health, 'collect', return_value={'builders': []}), patch.object(
                snapshot.health, 'coordinator', return_value={}), patch.object(
                snapshot.quota, 'collect', return_value={'may_start': True}), patch.object(
                snapshot, '_github', return_value={}), patch.object(
                snapshot.health, 'add_pr_stalls'), patch.object(
                snapshot.publication, 'verify_live_ruleset', side_effect=ValueError('private secret')):
            result = snapshot.collect(self.c)
        self.assertFalse(snapshot.may_start(self.c, result)['may_start'])
        self.assertNotIn('private secret', snapshot.render(result))


if __name__ == '__main__':
    unittest.main()
