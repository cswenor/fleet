import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fleet import lane_vacancy


class LaneVacancyTests(unittest.TestCase):
    def setUp(self):
        self.proc = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(lane_vacancy, '_PROC', self.proc))
        self.caller = self.proc / str(os.getpid())
        (self.caller / 'ns').mkdir(parents=True)
        (self.proc / 'self').symlink_to(self.caller.name)
        self.namespace = self.caller / 'ns/pid'
        self.namespace.symlink_to('pid:[4026531836]')
        self.cmdline = self.caller / 'cmdline'
        self.cmdline.write_bytes(b'python\0unrelated\0')
        boot = self.proc / 'sys/kernel/random/boot_id'
        boot.parent.mkdir(parents=True)
        boot.write_text('current-boot\n')
        self.mountinfo = self.caller / 'mountinfo'
        self.mount('rw')
        self.lane = SimpleNamespace(session_id='exact-session', intent={})

    def mount(self, options):
        self.mountinfo.write_text(f'25 29 0:23 / {self.proc} rw,relatime - proc proc {options}\n')

    def test_namespace_and_mount_visibility_must_be_proven(self):
        for options in ('rw,hidepid=2', 'rw,hidepid=invisible', 'rw,subset=pid'):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, 'without hidepid or subset'):
                self.mount(options)
                lane_vacancy.require_no_process(self.lane)
        self.mount('rw')
        with self.mountinfo.open('a') as records:
            records.write(f'26 25 0:42 / {self.proc}/1 ro - tmpfs tmpfs ro\n')
        with self.assertRaisesRegex(ValueError, 'PID subtree.*overmounted'):
            lane_vacancy.require_no_process(self.lane)
        self.mount('rw')
        self.namespace.unlink()
        self.namespace.symlink_to('pid:[4026533000]')
        with self.assertRaisesRegex(ValueError, 'host PID namespace'):
            lane_vacancy.require_no_process(self.lane)
        self.namespace.unlink()
        with self.assertRaisesRegex(ValueError, 'visibility unavailable'):
            lane_vacancy.require_no_process(self.lane)

    def test_lost_visibility_during_pid_enumeration_is_not_vacancy(self):
        scandir = os.scandir
        for line, diagnosis in (
            (f'25 29 0:23 / {self.proc} rw - proc proc rw,hidepid=2\n', 'without hidepid'),
            (f'26 29 0:42 / {self.proc} rw - proc proc rw\n', 'mount changed'),
        ):
            self.mount('rw')

            def changed_mount(path):
                self.mountinfo.write_text(line)
                return scandir(path)

            with self.subTest(diagnosis=diagnosis), patch.object(os, 'scandir', side_effect=changed_mount):
                with self.assertRaisesRegex(ValueError, diagnosis):
                    lane_vacancy.require_no_process(self.lane)

    def test_empty_argv_requires_proof_pid_cannot_run_a_launch(self):
        self.cmdline.write_bytes(b'')
        stat = self.caller / 'stat'
        for state, flags, threads, blocked in (
            ('R', 0, 1, True),  # Live userspace task, possibly in exec.
            ('Z', 0, 2, True),  # Dead leader with a surviving thread.
            ('Z', 0, 1, False),
            ('I', 0x00200000, 1, False),
        ):
            with self.subTest(state=state, flags=flags, threads=threads):
                stat.write_text(f'{self.caller.name} (comm) with close paren) {state} '
                                f'0 0 0 0 0 {flags} 0 0 0 0 0 0 0 0 0 0 {threads} 0')
                if blocked:
                    with self.assertRaisesRegex(ValueError, 'no readable command line'):
                        lane_vacancy.require_no_process(self.lane)
                else:
                    self.assertEqual(lane_vacancy.require_no_process(self.lane), 'current-boot')
        stat.write_text('invalid')
        with self.assertRaisesRegex(ValueError, 'malformed procfs process state'):
            lane_vacancy.require_no_process(self.lane)
        stat.unlink()  # Disappeared after the empty argv read.
        self.assertEqual(lane_vacancy.require_no_process(self.lane), 'current-boot')

    def test_scan_vetoes_exact_session_in_exec_or_pending_shell(self):
        (self.proc / '999999').mkdir()  # A PID that disappeared during enumeration.
        for cmdline in (b'/bin/omp\0--session-id\0exact-session\0',
                        b'/bin/sh\0-c\0cd /tmp && exec /bin/omp --session-id exact-session @prompt\0'):
            with self.subTest(cmdline=cmdline), self.assertRaisesRegex(ValueError, 'live process'):
                self.cmdline.write_bytes(cmdline)
                lane_vacancy.require_no_process(self.lane)
        self.cmdline.write_bytes(b'/bin/omp\0--session-id\0exact-session-other\0')
        self.assertEqual(lane_vacancy.require_no_process(self.lane), 'current-boot')
        self.cmdline.unlink()
        self.cmdline.mkdir()  # A scan error other than a disappearing process.
        with self.assertRaisesRegex(ValueError, 'visibility unavailable'):
            lane_vacancy.require_no_process(self.lane)
