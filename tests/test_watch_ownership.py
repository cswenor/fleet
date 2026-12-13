"""Newest watch-pr invocation owns a repo/PR/caller without process signals."""
from contextlib import ExitStack
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from fleet import github, state, watcher
from fleet.commands import GhError
from test_initial_events import history, pull


class WatchOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.c = {'repo': 'owner/repo', '_state': self.temp.name}
        self.now = 100.0
        self.sleep_hook = None
        self.current = history(pull())
        patches = [
            patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': ''}),
            patch.object(watcher.time, 'monotonic', side_effect=lambda: self.now),
            patch.object(watcher.time, 'time', side_effect=lambda: self.now),
            patch.object(watcher.time, 'sleep', side_effect=self.sleep),
            patch.object(github, 'collect', side_effect=lambda *args: self.current),
            patch('fleet.github_auth.resolve', return_value=(None, {'kind': 'app_installation'})),
        ]
        mocks = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)
        self.collect = mocks[-2]

    def sleep(self, seconds):
        self.now += seconds
        if self.sleep_hook:
            hook, self.sleep_hook = self.sleep_hook, None
            hook()

    def replace(self, *, config=None, number=7, terminal=None):
        return watcher.watch(config or self.c, number, timeout=0, terminal=terminal)

    def test_same_key_replacement_exits_before_next_collect(self):
        self.sleep_hook = lambda: self.assertEqual(
            self.replace(terminal='lane-a')['event'], 'timeout')
        result = watcher.watch(self.c, 7, timeout=30, interval=1, terminal='lane-a')
        self.assertEqual(result, {'pr': 7, 'event': 'superseded'})
        self.assertEqual(self.collect.call_count, 2)
        self.assertEqual(state.read(self.c, 'watch-pr-owners'), {})

    def test_none_caller_is_a_replaceable_key(self):
        self.sleep_hook = lambda: self.replace()
        result = watcher.watch(self.c, 7, timeout=30, interval=1)
        self.assertEqual(result, {'pr': 7, 'event': 'superseded'})
        self.assertEqual(self.collect.call_count, 2)

    def test_other_repo_pr_and_caller_do_not_replace(self):
        variants = [
            {'config': {**self.c, 'repo': 'other/repo'}, 'terminal': 'lane-a'},
            {'number': 8, 'terminal': 'lane-a'},
            {'terminal': 'lane-b'},
            {'terminal': None},
        ]
        for variant in variants:
            with self.subTest(variant=variant):
                self.sleep_hook = lambda: self.replace(**variant)
                result = watcher.watch(self.c, 7, timeout=2, interval=1, terminal='lane-a')
                self.assertEqual(result, {'pr': 7, 'event': 'timeout', 'seconds': 2})
                self.assertEqual(state.read(self.c, 'watch-pr-owners'), {})

    def test_environment_caller_wins_over_terminal_argument(self):
        with patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': 'environment'}):
            self.sleep_hook = lambda: self.replace(terminal='different-fallback')
            result = watcher.watch(self.c, 7, timeout=30, interval=1, terminal='fallback')
        self.assertEqual(result, {'pr': 7, 'event': 'superseded'})

    def test_initial_in_flight_collect_cannot_return_stale_event_or_receipt(self):
        stale = history(pull(merge_state='DIRTY'))

        def collect(*args):
            self.collect.side_effect = lambda *args: self.current
            self.replace(terminal='lane-a')
            return stale

        self.collect.side_effect = collect
        result = watcher.watch(self.c, 7, timeout=0, terminal='lane-a')
        self.assertEqual(result, {'pr': 7, 'event': 'superseded'})
        self.assertNotIn(json.dumps(['lane-a', 'owner/repo', 7]), state.read(self.c, 'watch-pr', {}))

    def test_changed_in_flight_collect_cannot_return_stale_event_or_receipt(self):
        stale = history(pull(merge_state='DIRTY'))
        calls = 0

        def collect(*args):
            nonlocal calls
            calls += 1
            if calls == 2:
                self.replace(terminal='lane-a')
                return stale
            return self.current

        self.collect.side_effect = collect
        result = watcher.watch(self.c, 7, timeout=30, interval=1, terminal='lane-a')
        self.assertEqual(result, {'pr': 7, 'event': 'superseded'})
        self.assertNotIn(json.dumps(['lane-a', 'owner/repo', 7]), state.read(self.c, 'watch-pr', {}))

    def test_replacement_at_deadline_returns_superseded_not_timeout(self):
        self.sleep_hook = lambda: self.replace()
        result = watcher.watch(self.c, 7, timeout=1, interval=60)
        self.assertEqual(result, {'pr': 7, 'event': 'superseded'})

    def test_github_error_after_replacement_returns_superseded(self):
        error = GhError('repos/owner/repo/pulls/7', 502)

        def collect(*args):
            self.collect.side_effect = lambda *args: self.current
            self.replace(terminal='lane-a')
            raise error

        self.collect.side_effect = collect
        result = watcher.watch(self.c, 7, timeout=2, terminal='lane-a')
        self.assertEqual(result, {'pr': 7, 'event': 'superseded'})

    def test_old_cleanup_does_not_remove_active_replacement(self):
        old_key, old_generation = watcher._claim(self.c, None, 7)
        new_key, new_generation = watcher._claim(self.c, None, 7)
        self.assertFalse(watcher._release(self.c, old_key, old_generation))
        self.assertEqual(state.read(self.c, 'watch-pr-owners'),
                         {json.dumps(['owner/repo', 7, None]): new_generation})
        self.assertTrue(watcher._release(self.c, new_key, new_generation))
        self.assertEqual(state.read(self.c, 'watch-pr-owners'), {})

    def test_committed_event_survives_competing_pr_cleanup_contention(self):
        self.current = history(pull(merge_state='DIRTY'))
        competing_key = json.dumps(['owner/repo', 8, 'lane-a'])
        state.write(self.c, 'watch-pr-owners', {competing_key: 'competing-pr'})
        run_watch = watcher._watch

        with ExitStack() as competing:
            def watch_then_contend(*args):
                result = run_watch(*args)
                # The other PR starts its lock-held local writes immediately
                # after this watch has committed the event receipt.
                competing.enter_context(state.lock(self.c, 'watch-pr-owners'))
                return result

            with patch.object(watcher, '_watch', side_effect=watch_then_contend):
                result = watcher.watch(self.c, 7, timeout=2, terminal='lane-a')
            self.assertIn('DIRTY', result['events'][0]['body'])
            self.assertEqual(state.read(self.c, 'watch-pr-owners')[competing_key], 'competing-pr')

        self.assertEqual(self.replace(terminal='lane-a')['event'], 'timeout')

    def test_rearm_recovers_comment_and_review_after_event_commit_lock_timeout(self):
        changed = history(pull(comments=[{'id': 42}], reviews=[{'id': 43, 'state': 'APPROVED'}]))
        # Claiming a different PR does not supersede this watch, but its commit
        # can hold the shared owner lock beyond the five-second wait.
        watcher._claim(self.c, 'lane-a', 8)
        with ExitStack() as competing:
            def publish_under_contention():
                self.current = changed
                competing.enter_context(state.lock(self.c, 'watch-pr-owners'))

            self.sleep_hook = publish_under_contention
            with self.assertRaises(ValueError) as error:
                watcher.watch(self.c, 7, timeout=30, interval=1, terminal='lane-a')
            self.assertIsInstance(error.exception.__cause__, BlockingIOError)
            self.assertGreaterEqual(self.now, 106)

        result = self.replace(terminal='lane-a')
        self.assertEqual([e['subject'] for e in result['events']],
                         ['PR #7 comments changed: open', 'PR #7 reviews changed: open'])
        self.assertEqual(self.replace(terminal='lane-a')['event'], 'timeout')

    def test_failed_atomic_commit_does_not_consume_initial_alert(self):
        self.current = history(pull(checks=[{'name': 'CI', 'conclusion': 'failure'}]))
        write = state.write

        def fail_commit(c, name, value):
            if name == 'watch-pr-checks' or (name == 'watch-pr' and 'baselines' in value):
                raise OSError('disk full')
            write(c, name, value)

        with patch.object(state, 'write', side_effect=fail_commit), self.assertRaises(OSError):
            self.replace(terminal='lane-a')
        result = self.replace(terminal='lane-a')
        self.assertIn('failing checks: CI', result['events'][0]['subject'])

    def test_rearm_ignores_review_display_changes_but_reports_dismissal(self):
        review = {'id': 42, 'state': 'APPROVED', 'carrier': {'reviewed_head': 'old'}}
        self.current = history(pull(reviews=[review]))
        self.assertEqual(self.replace(terminal='lane-a')['event'], 'timeout')

        self.current = history(pull(reviews=[{**review, 'carrier': None}]))
        self.assertEqual(self.replace(terminal='lane-a')['event'], 'timeout')

        self.current = history(pull(reviews=[{**review, 'state': 'DISMISSED', 'carrier': None}]))
        result = self.replace(terminal='lane-a')
        self.assertEqual([e['subject'] for e in result['events']], ['PR #7 reviews changed: open'])

    def test_cold_watch_ignores_history_and_delivers_live_deltas_once(self):
        self.current = history(pull(comments=[{'id': 42}], reviews=[{'id': 43, 'state': 'COMMENTED'}]))
        self.assertEqual(self.replace(terminal='cold')['event'], 'timeout')
        changed = history(pull(comments=[{'id': 42}, {'id': 44}], reviews=[{'id': 43, 'state': 'DISMISSED'}]))
        self.sleep_hook = lambda: setattr(self, 'current', changed)
        result = watcher.watch(self.c, 7, timeout=30, interval=1, terminal='lane-a')
        self.assertEqual([e['subject'] for e in result['events']],
                         ['PR #7 comments changed: open', 'PR #7 reviews changed: open'])
        self.assertEqual(self.replace(terminal='lane-a')['event'], 'timeout')

    def test_ordinary_timeout_preserves_unknown_diagnostics(self):
        self.current = {**self.current, 'unavailable': ['checks unavailable']}
        result = watcher.watch(self.c, 7, timeout=2, interval=1)
        self.assertEqual(result, {'pr': 7, 'event': 'timeout', 'seconds': 2,
                                  'github_unknown': ['checks unavailable']})
        self.assertEqual(state.read(self.c, 'watch-pr-owners'), {})

    def test_initial_and_changed_events_keep_their_existing_shape(self):
        self.current = history(pull(merge_state='DIRTY'))
        result = watcher.watch(self.c, 7, timeout=0)
        self.assertEqual(set(result), {'pr', 'events'})
        self.assertIn('DIRTY', result['events'][0]['body'])
        self.current = history(pull())
        self.sleep_hook = lambda: setattr(self, 'current', history(pull(merge_state='DIRTY')))
        result = watcher.watch(self.c, 7, timeout=30, interval=1)
        self.assertEqual(set(result), {'pr', 'events'})
        self.assertIn('DIRTY', result['events'][0]['body'])
        self.assertEqual(state.read(self.c, 'watch-pr-owners'), {})

    def test_owner_preserves_github_error_and_releases_ownership(self):
        error = GhError('repos/owner/repo/pulls/7', 502)
        self.collect.side_effect = error
        with self.assertRaises(GhError) as raised:
            watcher.watch(self.c, 7, timeout=2)
        self.assertIs(raised.exception, error)
        self.assertEqual(state.read(self.c, 'watch-pr-owners'), {})
