import os
from pathlib import Path
import signal
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from fleet import deployment, state, supervisor


@unittest.skipUnless(Path('/proc/self/stat').exists(), 'requires Linux process identity')
class DeploymentTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.checkout = Path(scratch.name) / 'source'
        self.checkout.mkdir()
        self.c = {'_state': str(Path(scratch.name) / 'state'), 'interval_seconds': 60}
        self.git('init', '-q')
        package = self.checkout / 'fleet'
        package.mkdir()
        self.module = package / 'deployment.py'
        self.module.write_text('# scratch source\n')
        self.git('add', 'fleet/deployment.py')
        self.git('commit', '-qm', 'deployed')
        source = patch.object(deployment, '__file__', str(self.module))
        source.start()
        self.addCleanup(source.stop)

    def git(self, *args):
        return subprocess.check_output(
            ['git', '-C', self.checkout, '-c', 'user.name=Fleet',
             '-c', 'user.email=fleet@example.invalid', *args], text=True).strip()

    def verify(self, pid=None):
        return deployment.verified_checkout(Path(self.c['_state']), os.getpid() if pid is None else pid)

    def test_service_records_revision_before_first_cycle(self):
        handlers = {}

        def cycle(*args, **kwargs):
            self.assertEqual(self.verify(), self.checkout)
            self.assertEqual(state.read(self.c, deployment.NAME)['commit'], self.git('rev-parse', 'HEAD'))
            handlers[signal.SIGTERM]()
            return {}, {}

        with patch.object(supervisor.signal, 'signal', side_effect=handlers.__setitem__), \
                patch.object(supervisor, 'cycle', side_effect=cycle):
            supervisor.serve(self.c)

    def test_refuses_missing_or_mismatched_deployment(self):
        with self.assertRaises(FileNotFoundError):
            self.verify()
        deployment.record(self.c)
        self.assertEqual(self.verify(), self.checkout)
        with self.assertRaisesRegex(ValueError, 'supervisor PID'):
            self.verify(os.getpid() + 1)
        record = state.read(self.c, deployment.NAME)
        for field, value in (('start_ticks', record['start_ticks'] + 1), ('boot_id', 'previous-boot')):
            with self.subTest(field=field):
                state.write(self.c, deployment.NAME, {**record, field: value})
                with self.assertRaisesRegex(ValueError, 'running supervisor'):
                    self.verify()
        state.write(self.c, deployment.NAME, record)
        self.module.write_text('# updated source\n')
        with self.assertRaisesRegex(ValueError, 'checkout is dirty'):
            self.verify()
        self.git('commit', '-qam', 'not deployed')
        with self.assertRaisesRegex(ValueError, 'does not match the deployed commit'):
            self.verify()

    def test_refuses_index_settings_that_hide_tracked_changes(self):
        deployment.record(self.c)
        self.git('config', 'core.ignoreStat', 'true')
        with self.assertRaisesRegex(ValueError, 'index can hide tracked changes'):
            self.verify()
        self.git('config', '--unset', 'core.ignoreStat')
        for flag in ('assume-unchanged', 'skip-worktree'):
            with self.subTest(flag=flag):
                self.git('update-index', '--' + flag, 'fleet/deployment.py')
                self.module.write_text('# edit hidden from git status\n')
                self.assertEqual(self.git('status', '--porcelain'), '')
                with self.assertRaisesRegex(ValueError, 'index can hide tracked changes'):
                    self.verify()
                self.git('update-index', '--no-' + flag, 'fleet/deployment.py')
                self.git('restore', 'fleet/deployment.py')

    def test_cleaning_a_dirty_start_does_not_authorize_recovery(self):
        self.module.write_text('# local edit at startup\n')
        deployment.record(self.c)
        self.git('restore', 'fleet/deployment.py')
        with self.assertRaisesRegex(ValueError, 'checkout is dirty'):
            self.verify()
