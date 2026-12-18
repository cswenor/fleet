import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import yaml

from fleet import config, quota, state
from fleet.commands import CommandError


class CollectionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.c = {'root': '/first', '_state': self.base / 'owner--first',
                  'builder': {'resolved_model': 'p/model'}, 'quota': {
                      'provider': 'reviewer', 'reserve_percent': 10, 'max_age_seconds': 900}}
        self.other = {**self.c, 'root': '/second', '_state': self.base / 'owner--second'}
        self.cache = self.base / '_shared' / 'quota-p.json'

    def report(self, at, remaining=.5, **extra):
        return {'reports': [{'provider': 'p', 'fetchedAt': at * 1000,
                             'limits': [{'id': 'weekly', 'amount': {'remainingFraction': remaining}}],
                             **extra}]}

    def assert_unknown(self, result):
        self.assertFalse(result['known'])
        self.assertFalse(result['may_start'])
        self.assertEqual(result['windows'], [])

    def test_share_only_aggregate_observation_and_apply_each_projects_reserve(self):
        data = self.report(1000, .4, email='private@example.test', accountId='account-123',
                           credential={'token': 'secret-456'})
        data['reports'] += self.report(999, .6)['reports']
        data['reports'][0]['limits'][0]['scope'] = {'accountId': 'account-999'}
        for report in data['reports']:
            report['limits'].append({'window': {'id': 'private-account-window'},
                                     'amount': {'remainingFraction': .9}})
        self.other['quota'] = {**self.c['quota'], 'reserve_percent': 50}
        with patch.object(quota, 'json_run', return_value=data) as usage, \
                patch.object(quota.time, 'time', return_value=1000) as clock:
            first = quota.collect(self.c, with_timestamp=True)
            self.assertTrue(first['may_start'])
            self.assertEqual(first['fetched_at'], 999)
            clock.return_value = 1179
            second = quota.collect(self.other, with_timestamp=True)
            self.assertEqual(second['fetched_at'], 999)
            self.assertTrue(second['known'])
            self.assertFalse(second['may_start'])
            usage.assert_called_once_with(['omp', 'usage', '--json', '--provider', 'p'], '/first')
            self.assertEqual(json.loads(self.cache.read_text()), {
                'checked_at': 1000, 'fetched_at': 999,
                'windows': [{'window': 'window-1', 'accounts': 2, 'remaining_percent': 90.0},
                            {'window': 'weekly', 'accounts': 2, 'remaining_percent': 50.0}]})
            self.assertEqual(self.cache.stat().st_mode & 0o777, 0o600)
            clock.return_value = 1180
            usage.return_value = self.report(1180, 0)
            self.assertFalse(quota.collect(self.other)['may_start'])
            self.assertEqual(usage.call_count, 2)

    def test_scoped_pools_isolate_capacity_and_provider_backoff(self):
        self.other['quota'] = {**self.c['quota'], 'cache_scope': 'Isolated.Pool'}
        peer = {**self.c, 'quota': {**self.c['quota'], 'cache_scope': 'isolated.pool'}}
        with patch.object(quota, 'json_run', side_effect=[
                self.report(1000), CommandError('429')]) as usage, \
                patch.object(quota.time, 'time', return_value=1000):
            self.assertTrue(quota.collect(self.c)['may_start'])
            self.assert_unknown(quota.collect(self.other))
            self.assertIn('backed off', quota.collect(peer)['reason'])
            self.assertTrue(quota.collect(self.c)['may_start'])
            self.assertEqual(usage.call_count, 2)

    def test_exact_provider_ids_do_not_share_casefolded_cache_paths(self):
        def usage(argv, root):
            provider = argv[-1]
            remaining = 0 if provider == 'p' else .5
            return {'reports': [{'provider': provider, 'fetchedAt': 1000000,
                                 'limits': [{'id': 'weekly', 'amount': {'remainingFraction': remaining}}]}]}
        with patch.object(quota, 'json_run', side_effect=usage) as fetch, \
                patch.object(quota.time, 'time', return_value=1000):
            for provider, allowed in (('p', False), ('P', True), ('corp.prod', True), ('p', False)):
                self.c['builder']['resolved_model'] = f'{provider}/model'
                result = quota.collect(self.c)
                self.assertTrue(result['known'])
                self.assertEqual(result['may_start'], allowed)
            self.assertEqual(fetch.call_count, 3)
            files = [p.name.casefold() for p in self.cache.parent.glob('*.json')]
            self.assertEqual(len(set(files)), 3)

    def test_missing_balance_is_unknown_not_known_reserve(self):
        data = self.report(1000)
        amount = data['reports'][0]['limits'][0]['amount']
        amount.clear()
        amount['limit'] = 100
        self.assert_unknown(quota.evaluate(data, {**self.c['quota'], 'provider': 'p'}, 1000))
        with patch.object(quota, 'json_run', return_value=data) as usage, \
                patch.object(quota.time, 'time', return_value=1000):
            self.assert_unknown(quota.collect(self.c))
            self.assert_unknown(quota.collect(self.other))
            usage.assert_called_once()

    def test_out_of_range_balance_cannot_crash_collector(self):
        data = self.report(1000)
        data['reports'][0]['limits'][0]['amount'] = {'remaining': 1.0, 'limit': 10**400}
        self.assert_unknown(quota.evaluate(data, {**self.c['quota'], 'provider': 'p'}, 1000))
        with patch.object(quota, 'json_run', return_value=data), \
                patch.object(quota.time, 'time', return_value=1000):
            self.assert_unknown(quota.collect(self.c))

    def test_failed_refresh_discards_success_even_for_project_with_longer_refresh(self):
        self.c['quota'] = {**self.c['quota'], 'refresh_seconds': 30}
        refresh_failure = CommandError('429 synthetic sensitive diagnostic')
        with patch.object(quota, 'json_run', side_effect=[self.report(1000), refresh_failure]) as usage, \
                patch.object(quota, 'run') as invalidate, \
                patch.object(quota.time, 'time', return_value=1000) as clock:
            self.assertTrue(quota.collect(self.other)['may_start'])
            clock.return_value = 1030
            self.assert_unknown(quota.collect(self.c))
            blocked = quota.collect(self.other)
            self.assert_unknown(blocked)
            self.assertIn('backed off', blocked['reason'])
            self.assertEqual(blocked['error'], 'OMP usage command failed')
            self.assertEqual(json.loads(self.cache.read_text()), {
                'checked_at': 1030, 'failures': 1, 'command_failed': True})
            self.assertEqual(usage.call_count, 2)
            invalidate.assert_not_called()

    def test_backoff_is_persisted_grows_caps_and_resets_after_success(self):
        with patch.object(quota, 'json_run') as usage, patch.object(quota, 'run') as invalidate, \
                patch.object(quota.time, 'time') as clock:
            now = 1000
            for attempt, delay in enumerate((60, 120, 240, 480, 600, 600), 1):
                clock.return_value = now
                usage.side_effect = CommandError('429') if attempt % 2 else None
                usage.return_value = self.report(now, error='429')
                self.assert_unknown(quota.collect(self.c))
                clock.return_value = now + delay - 1
                self.assert_unknown(quota.collect(self.other))
                self.assertEqual(usage.call_count, attempt)
                now += delay
            clock.return_value = now
            usage.return_value = self.report(now)
            self.assertTrue(quota.collect(self.other)['may_start'])
            clock.return_value = now + 180
            usage.return_value = {'reports': []}
            self.assert_unknown(quota.collect(self.c))
            clock.return_value += 59
            self.assert_unknown(quota.collect(self.other))
            self.assertEqual(usage.call_count, 8)
            clock.return_value += 1
            usage.return_value = self.report(clock.return_value)
            self.assertTrue(quota.collect(self.other)['may_start'])
            self.assertEqual(usage.call_count, 9)
            invalidate.assert_not_called()

    def test_oldest_report_expiry_overrides_fresh_cache_and_stale_retry_is_shared(self):
        self.c['quota']['max_age_seconds'] = 60
        reports = self.report(1000)
        reports['reports'] += self.report(941)['reports']
        with patch.object(quota, 'json_run', return_value=reports) as usage, \
                patch.object(quota, 'run') as invalidate, \
                patch.object(quota.time, 'time', return_value=1000) as clock:
            self.assertTrue(quota.collect(self.c)['may_start'])
            clock.return_value = 1001
            self.assertTrue(quota.collect(self.other)['may_start'])
            clock.return_value = 1002
            self.assert_unknown(quota.collect(self.other))
            self.assert_unknown(quota.collect(self.c))
            self.assertEqual(usage.call_count, 3)
            invalidate.assert_called_once_with(['omp', 'usage', 'invalidate', '--provider', 'p'], '/second')

    def test_stricter_source_age_does_not_back_off_a_project_with_fresh_usage(self):
        self.c['quota'] = {**self.c['quota'], 'max_age_seconds': 30}
        with patch.object(quota, 'json_run', return_value=self.report(955)) as usage, \
                patch.object(quota, 'run') as invalidate, \
                patch.object(quota.time, 'time', return_value=1000):
            self.assert_unknown(quota.collect(self.c))
            self.assertIn('backed off', quota.collect(self.c)['reason'])
            self.assertTrue(quota.collect(self.other)['may_start'])
            self.assertEqual(usage.call_count, 2)
            invalidate.assert_called_once()

    def test_looser_refresh_does_not_clear_stale_cooldown_without_fresher_reports(self):
        self.c['quota'] = {**self.c['quota'], 'max_age_seconds': 10}
        self.other['quota'] = {**self.other['quota'], 'refresh_seconds': 30}
        with patch.object(quota, 'json_run', return_value=self.report(980)) as usage, \
                patch.object(quota, 'run') as invalidate, \
                patch.object(quota.time, 'time', return_value=1000) as clock:
            self.assert_unknown(quota.collect(self.c))
            clock.return_value = 1030
            self.assertTrue(quota.collect(self.other)['may_start'])
            self.assertIn('backed off', quota.collect(self.c)['reason'])
            self.assertEqual(invalidate.call_count, 1)
            self.assertEqual(usage.call_count, 3)
            clock.return_value = 1060
            self.assert_unknown(quota.collect(self.c))
            self.assertEqual(invalidate.call_count, 2)
            clock.return_value = 1179
            self.assertTrue(quota.collect(self.other)['may_start'])
            self.assertIn('backed off', quota.collect(self.c)['reason'])
            clock.return_value = 1180
            usage.return_value = self.report(1180)
            self.assertTrue(quota.collect(self.c)['may_start'])

    def test_outage_and_stale_backoff_have_independent_counts_and_deadlines(self):
        self.c['quota'] = {**self.c['quota'], 'max_age_seconds': 10}
        self.other['quota'] = {**self.other['quota'], 'refresh_seconds': 30}
        with patch.object(quota, 'json_run', return_value=self.report(980)) as usage, \
                patch.object(quota, 'run') as invalidate, \
                patch.object(quota.time, 'time', return_value=1000) as clock:
            for retry_at in (1000, 1060, 1180):
                clock.return_value = retry_at
                self.assert_unknown(quota.collect(self.c))
            clock.return_value = 1210
            self.assertTrue(quota.collect(self.other)['may_start'])
            clock.return_value = 1240
            usage.side_effect = CommandError('429')
            self.assert_unknown(quota.collect(self.other))
            clock.return_value = 1299
            self.assert_unknown(quota.collect(self.other))
            clock.return_value = 1300
            usage.side_effect = None
            self.assertTrue(quota.collect(self.other)['may_start'])
            self.assertIn('backed off', quota.collect(self.c)['reason'])
            self.assertEqual(invalidate.call_count, 3)

    def test_clock_rollback_refreshes_without_reusing_a_future_sample_or_retry(self):
        with patch.object(quota, 'json_run', side_effect=[
                self.report(1100), CommandError('429'), self.report(980, 0)]) as usage, \
                patch.object(quota.time, 'time', return_value=1100) as clock:
            self.assertTrue(quota.collect(self.c)['may_start'])
            clock.return_value = 1000
            self.assert_unknown(quota.collect(self.other))
            clock.return_value = 980
            reserve = quota.collect(self.c)
            self.assertTrue(reserve['known'])
            self.assertFalse(reserve['may_start'])
            self.assertEqual(usage.call_count, 3)

    def test_locked_or_corrupt_cache_cannot_admit_or_start_a_refresh(self):
        with patch.object(quota, 'json_run', return_value=self.report(1000)) as usage, \
                patch.object(quota.time, 'time', return_value=1000):
            self.assertTrue(quota.collect(self.c)['may_start'])
            with state.lock({'_state': self.cache.parent}, 'quota-p'):
                self.assert_unknown(quota.collect(self.other))
            for corrupt in ('{', 'null', '{"checked_at":1000,"failures":0}',
                            '{"checked_at":1000,"fetched_at":1000,"windows":[{"window":"weekly"}]}',
                            '[' * 10000 + ']' * 10000):
                with self.subTest(corrupt=corrupt):
                    self.cache.write_text(corrupt)
                    self.assert_unknown(quota.collect(self.other))
            usage.assert_called_once()

    def test_new_report_uses_completion_time_not_collection_start(self):
        # A real fetch during a slow snapshot is newer than its start timestamp.
        with patch.object(quota, 'json_run', return_value=self.report(101)), \
                patch.object(quota.time, 'time', return_value=102):
            self.assertTrue(quota.collect(self.c)['may_start'])

    def test_stale_account_requires_refresh_and_rechecks_every_account(self):
        stale = self.report(1000)
        stale['reports'] += self.report(1)['reports']
        for refreshed, known, allowed in (
                (self.report(1001), True, True),
                (stale, False, False),
                (self.report(1001, .1), True, False),
                (self.report(1001, error='unavailable'), False, False)):
            self.cache.unlink(missing_ok=True)
            with self.subTest(known=known, allowed=allowed), \
                    patch.object(quota, 'json_run', side_effect=[stale, refreshed]), \
                    patch.object(quota, 'run'), \
                    patch.object(quota.time, 'time', return_value=1002):
                result = quota.collect(self.c)
                self.assertEqual((result['known'], result['may_start']), (known, allowed))

    def test_refresh_failure_does_not_reuse_capacity_from_older_report(self):
        with patch.object(quota, 'json_run', return_value=self.report(1)), \
                patch.object(quota, 'run', side_effect=CommandError('unavailable')), \
                patch.object(quota.time, 'time', return_value=1002):
            self.assert_unknown(quota.collect(self.c))
            self.assertIn('backed off', quota.collect(self.other)['reason'])

    def test_known_reserve_does_not_retry_until_capacity_appears(self):
        with patch.object(quota, 'json_run', side_effect=[self.report(1001, .1), self.report(1001)]), \
                patch.object(quota.time, 'time', return_value=1002):
            result = quota.collect(self.c)
            self.assertTrue(result['known'])
            self.assertFalse(result['may_start'])

    def test_builder_provider_blocks_even_when_reviewer_has_capacity(self):
        self.c['builder']['resolved_model'] = 'anthropic/claude-fable-5-2'
        reviewer_only = self.report(1001)
        with patch.object(quota, 'json_run', return_value=reviewer_only), \
                patch.object(quota, 'run'), patch.object(quota.time, 'time', return_value=1002):
            result = quota.collect(self.c)
        self.assertEqual(result['provider'], 'anthropic')
        self.assertFalse(result['known'])
        self.assertFalse(result['may_start'])
        self.assertIn('anthropic', result['reason'])

    def test_builder_capacity_not_reviewer_reserve_controls_admission(self):
        self.c['builder']['resolved_model'] = 'anthropic/claude-fable-5-2'
        data = self.report(1001, 0)
        data['reports'] += [{'provider': 'anthropic', 'fetchedAt': 1001000,
                            'limits': [{'id': '7d', 'amount': {'remainingFraction': .81}}]}]
        with patch.object(quota, 'json_run', return_value=data), \
                patch.object(quota.time, 'time', return_value=1002):
            result = quota.collect(self.c)
        self.assertTrue(result['may_start'])
        self.assertEqual(result['windows'], [{'window': '7d', 'accounts': 1, 'remaining_percent': 81}])


class RefreshConfigTests(unittest.TestCase):
    def test_refresh_is_positive_bounded_and_defaults_to_at_most_max_age(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'XDG_STATE_HOME': tmp}):
            path = Path(tmp) / 'fleet.yml'
            fixture = {'version': 1, 'repo': 'test/project', 'root': tmp, 'orca': '/fake/orca', 'lane_log': 'log',
                       'orca_repo_id': 'repo', 'pad_workspace': 'test',
                       'builder': {'model': 'p/m', 'resolved_model': 'p/m', 'rules_file': 'rules',
                                   'slots': [str(Path(tmp).resolve())]},
                       'coordinator': {'terminal': 'main', 'run': 'run'}}
            for settings, expected in (({}, 180), ({'max_age_seconds': 30}, 30),
                                       ({'max_age_seconds': 30, 'refresh_seconds': 30}, 30)):
                path.write_text(yaml.safe_dump({**fixture, 'quota': settings}))
                self.assertEqual(config.load(path)['quota']['refresh_seconds'], expected)
            for invalid in (0, -1, True, '30', float('nan'), float('inf'), 31):
                path.write_text(yaml.safe_dump({**fixture, 'quota': {
                    'max_age_seconds': 30, 'refresh_seconds': invalid}}))
                with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, 'quota.refresh_seconds'):
                    config.load(path)
            path.write_text(yaml.safe_dump({**fixture, 'quota': {'cache_scope': 'Pool.Name-1'}}))
            self.assertEqual(config.load(path)['quota']['cache_scope'], 'Pool.Name-1')
            for scope in (None, '', '..', 'a/b', '\\a', 'a b', True, 'x' * 65):
                path.write_text(yaml.safe_dump({**fixture, 'quota': {'cache_scope': scope}}))
                with self.subTest(scope=scope), self.assertRaisesRegex(ValueError, 'quota.cache_scope'):
                    config.load(path)
