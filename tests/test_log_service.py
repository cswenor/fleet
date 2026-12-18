import os
from pathlib import Path
import signal
import tempfile
import unittest
from unittest.mock import patch

from fleet import service
from fleet.commands import CommandError


class LogServiceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / 'Project Config'
        self.root.mkdir()
        self.state_home = self.root / "state's storage"
        self.manager = {'XDG_CONFIG_HOME': str(self.root), 'XDG_STATE_HOME': str(self.state_home)}
        self.version = 'systemd 255 (255.4)\n'
        self.manager_version = '255.4-1ubuntu8.18\n'
        self.units = self.root / 'systemd/user'
        self.legacy_fragment = None
        self.vendor = self.root / 'vendor'
        self.vendor.mkdir()
        self.name = 'fleet-owner-project.service'
        self.fragment = self.units / self.name
        self.drop_in = self.units / (self.name + '.d') / 'lane-log.conf'
        self.marker = self.drop_in.with_name('activation-approved')
        self.config = {'repo': 'owner/project', 'root': '/project', '_path': '/private/fleet.yml', 'lane_log': 'log'}
        self.calls = []
        self.absent = {}
        self.effective = {}
        self.cache_miss = False
        self.active = True
        self.exec_ok = True
        self.late_conflict = False
        self.incumbent_active = True
        self.candidate_active = False
        self.enable_ok = True
        self.exits_on_enable = False
        self.stop_ok = True
        self.interrupt_at = None
        for mock in (patch.dict(os.environ, self.manager),
                     patch.object(service.sys, 'platform', 'linux'),
                     patch.object(service.shutil, 'which', return_value='/bin/fleet'),
                     patch.object(service, 'run', side_effect=self.systemctl)):
            mock.start()
            self.addCleanup(mock.stop)

    @property
    def enable_link(self):
        return self.units / 'default.target.wants' / self.name

    @property
    def candidate_enabled(self):
        return self.enable_link.is_symlink()

    def systemctl(self, argv, **kwargs):
        if argv == ['systemctl', '--version']:
            return self.version
        self.assertEqual(argv[:2], ['systemctl', '--user'])
        verb = argv[2]
        if verb == 'show-environment':
            assignments = []
            for key, path in self.manager.items():
                quoted = path.replace('\\', '\\\\').replace("'", "\\'")
                assignments.append(f"{key}=$'{quoted}'")
            return '\n'.join(assignments)
        if '--property=Version' in argv:
            return self.manager_version
        if '--property=UnitPath' in argv:
            return f'"{self.units}" "{self.vendor}"\n'
        if '--property=FragmentPath' in argv:
            if self.legacy_fragment is not None:
                return self.legacy_fragment + '\n'
            return f'{self.fragment}\n' if self.fragment.exists() else ''
        if verb == 'daemon-reload':
            self.calls.append('reload-staged' if self.fragment.exists() else 'reload-absent')
        elif verb == 'show':
            keys = argv[5].split('=', 1)[1].split(',')
            data = {'LoadState': 'not-found', 'ActiveState': 'inactive', 'Transient': 'no'}
            if 'stop' in self.calls:
                self.calls.append('check-stopped')
                data['ActiveState'] = 'active' if self.candidate_active else 'inactive'
            elif self.marker.exists():
                self.calls.append('check-started')
                if self.late_conflict:
                    data['ConflictedBy'] = 'incumbent.service'
            elif self.fragment.exists() and not (self.cache_miss and 'reload-staged' not in self.calls):
                self.calls.append('verify')
                data.update(LoadState='loaded', Id=self.name, Names=self.name,
                            FragmentPath=str(self.fragment), DropInPaths=f'"{self.drop_in}"',
                            UnitFileState='disabled', NeedDaemonReload='no', DefaultDependencies='yes',
                            WorkingDirectory=self.config['root'], RequiresMountsFor='/project', Type='exec',
                            Slice='app.slice', Requires='basic.target app.slice', Conflicts='shutdown.target',
                            Before='shutdown.target', After='app.slice basic.target default.target',
                            ExecStart=('{ path=/bin/fleet ; argv[]=/bin/fleet --config /private/fleet.yml '
                                       f'serve --no-deliver --require-log-mode --state-home {self.state_home} ; '
                                       'ignore_errors=no ; start_time=[n/a] ; '
                                       'stop_time=[n/a] ; pid=0 ; code=(null) ; status=0/0 }'))
                data.update(self.effective)
            elif not self.fragment.exists():
                self.calls.append('check-absent')
                data.update(self.absent)
            return '\n'.join(f'{key}={data.get(key, "")}' for key in keys)
        else:
            self.calls.append(verb)
            if verb == 'start':
                self.assertTrue(self.marker.is_file())
                text = self.fragment.read_text()
                self.assertIn(f'ConditionPathExists={self.marker}\n', text)
                if self.late_conflict and '--job-mode=ignore-requirements' not in argv:
                    self.incumbent_active = False
                if not self.exec_ok and '\nType=exec\n' in text:
                    raise CommandError('systemctl exited 1')
                self.candidate_active = True
                if self.interrupt_at == 'start':
                    signal.raise_signal(signal.SIGINT)
                self.assertEqual(self.drop_in.read_text(), '[Service]\nExecStart=\n'
                                 'ExecStart="/bin/fleet" "--config" "/private/fleet.yml" "serve" '
                                 f'"--no-deliver" "--require-log-mode" "--state-home" "{self.state_home}"\n')
            elif verb == 'is-active' and not self.active:
                raise CommandError('systemctl exited 3')
            elif verb == 'enable':
                self.enable_link.parent.mkdir(exist_ok=True)
                if not self.candidate_enabled:
                    self.enable_link.symlink_to(self.fragment)
                if self.exits_on_enable:
                    self.active = self.candidate_active = False
                if self.interrupt_at == 'enable':
                    signal.raise_signal(signal.SIGINT)
                if self.interrupt_at == 'terminate':
                    signal.raise_signal(signal.SIGTERM)
                if '--no-reload' not in argv:
                    self.calls.append('implicit-reload')
                if not self.enable_ok:
                    raise CommandError('systemctl exited 1 after creating a link')
            elif verb == 'stop':
                if self.interrupt_at == 'cleanup':
                    signal.raise_signal(signal.SIGINT)
                if not self.stop_ok:
                    raise CommandError('systemctl unavailable or timed out')
                self.candidate_active = False
                if self.late_conflict and '--job-mode=ignore-dependencies' not in argv:
                    self.incumbent_active = False
            elif verb == 'disable':
                raise AssertionError('broad disable can remove unrelated links')
            elif verb == 'list-unit-files':
                state = 'enabled' if self.candidate_enabled else 'disabled'
                return f'{self.name} {state} enabled\n'
        return ''

    def test_verifies_before_start_and_enables_only_after_active(self):
        self.assertFalse(service.install(self.config)['delivery_enabled'])
        self.assertEqual(self.calls, ['reload-absent', 'check-absent', 'verify', 'start', 'is-active',
                                      'check-started', 'enable', 'is-active'])
        with self.assertRaisesRegex(ValueError, 'already exists'):
            service.install(self.config)
        self.assertEqual(self.calls.count('start'), 1)

    def test_refuses_all_existing_unit_paths_including_dangling_links(self):
        for directory in (self.units, self.vendor):
            directory.mkdir(parents=True, exist_ok=True)
            for suffix in ('', '.d', '.wants', '.requires', '.upholds'):
                with self.subTest(directory=directory, suffix=suffix):
                    path = directory / (self.name + suffix)
                    path.symlink_to(self.root / 'missing')
                    with self.assertRaisesRegex(ValueError, 'already exists'):
                        service.install(self.config)
                    self.assertTrue(path.is_symlink())
                    self.assertEqual(self.calls, [])
                    path.unlink()

    def test_refuses_reverse_dependencies_while_name_is_still_absent(self):
        for prop in ('UpheldBy', 'ConflictedBy', 'WantedBy', 'RequiredBy', 'TriggeredBy'):
            with self.subTest(prop=prop):
                self.absent = {prop: 'incumbent.service'}
                self.calls.clear()
                with self.assertRaisesRegex(ValueError, prop):
                    service.install(self.config)
                self.assertEqual(self.calls, ['reload-absent', 'check-absent'])
                self.assertFalse(self.fragment.exists())

    def test_refuses_effective_unit_mismatch_before_releasing_gate(self):
        for props in ({'FragmentPath': '/other/unit'}, {'DropInPaths': '/other/override.conf'},
                      {'ExecStart': '/bin/fleet serve'}, {'Conflicts': 'incumbent.service shutdown.target'},
                      {'ConflictedBy': 'incumbent.service'}, {'After': 'incumbent.service'},
                      {'Requires': 'basic.target app.slice incumbent.service'}):
            with self.subTest(props=props), tempfile.TemporaryDirectory(dir=self.root) as tmp:
                self.units = Path(tmp) / 'systemd/user'
                self.fragment = self.units / self.name
                self.drop_in = self.units / (self.name + '.d') / 'lane-log.conf'
                self.marker = self.drop_in.with_name('activation-approved')
                self.effective = props
                self.calls.clear()
                with (patch.dict(os.environ, {'XDG_CONFIG_HOME': tmp}),
                      patch.dict(self.manager, {'XDG_CONFIG_HOME': tmp}),
                      self.assertRaises(ValueError)):
                    service.install(self.config)
                self.assertEqual(self.calls, ['reload-absent', 'check-absent', 'verify'])
                self.assertFalse(self.marker.exists())

    def test_late_conflict_does_not_stop_incumbent_or_enable_candidate(self):
        self.late_conflict = True
        with self.assertRaisesRegex(ValueError, 'ConflictedBy.*stopped and disabled'):
            service.install(self.config)
        self.assertTrue(self.incumbent_active)
        self.assertFalse(self.candidate_active)
        self.assertFalse(self.candidate_enabled)
        self.assertFalse(self.marker.exists())
        self.assertTrue(self.fragment.is_file())

    def test_exec_failure_never_enables(self):
        self.exec_ok = False
        with self.assertRaisesRegex(ValueError, 'stopped and disabled'):
            service.install(self.config)
        self.assertNotIn('enable', self.calls)
        self.assertFalse(self.marker.exists())

    def test_legacy_reinstall_uses_per_service_state_home_on_older_systemd(self):
        self.config.pop('lane_log')
        self.version = 'systemd 249 (249.11)\n'
        self.manager['XDG_STATE_HOME'] = str(self.root / 'manager-state')
        environment = self.root / 'legacy.env'
        environment.write_text(f'XDG_STATE_HOME="{self.state_home}"\n')
        service.install(self.config)
        service.install(self.config, environment_file=str(environment))
        unit = self.fragment.read_text()
        self.assertIn(f'EnvironmentFile={environment}\n', unit)
        self.assertIn('"serve" "--no-deliver"', unit)
        self.assertEqual(self.calls.count('restart'), 2)

    def test_legacy_install_refuses_a_different_manager_config_home(self):
        self.config.pop('lane_log')
        home = self.root / 'manager'
        other_unit = home / '.config/systemd/user' / self.name
        other_unit.parent.mkdir(parents=True)
        other_unit.write_text('[Unit]\nDescription=Another project supervisor\n')
        self.manager.pop('XDG_CONFIG_HOME')
        self.manager['HOME'] = str(home)
        with self.assertRaisesRegex(ValueError, 'XDG_CONFIG_HOME must match'):
            service.install(self.config)
        self.assertFalse(self.units.exists())
        self.assertEqual(other_unit.read_text(), '[Unit]\nDescription=Another project supervisor\n')
        self.assertEqual(self.calls, [])

    def test_legacy_install_refuses_when_systemd_resolves_a_different_fragment(self):
        self.config.pop('lane_log')
        other_unit = self.root / 'manager/.config/systemd/user' / self.name
        other_unit.parent.mkdir(parents=True)
        other_unit.write_text('[Unit]\nDescription=Another project supervisor\n')
        self.legacy_fragment = str(other_unit)
        with self.assertRaisesRegex(ValueError, 'systemd resolves a different unit file'):
            service.install(self.config)
        self.assertFalse(self.units.exists())
        self.assertEqual(other_unit.read_text(), '[Unit]\nDescription=Another project supervisor\n')
        self.assertEqual(self.calls, [])

    def test_legacy_install_refuses_to_enable_or_restart_if_reload_does_not_load_destination(self):
        self.config.pop('lane_log')
        for later_fragment in ('', str(self.root / 'manager' / self.name)):
            with self.subTest(later_fragment=later_fragment):
                def systemctl(argv, **kwargs):
                    if '--property=FragmentPath' in argv:
                        return later_fragment + '\n' if 'reload-staged' in self.calls else ''
                    return self.systemctl(argv, **kwargs)

                with (patch.object(service, 'run', side_effect=systemctl),
                      self.assertRaisesRegex(ValueError, 'systemd did not load the installed unit file')):
                    service.install(self.config)
                self.assertTrue(self.fragment.exists())
                self.assertEqual(self.calls, ['reload-staged'])
                self.fragment.unlink()
                self.calls.clear()

    def test_legacy_install_accepts_unquoted_unicode_space_in_matching_homes(self):
        self.config.pop('lane_log')
        home = self.root.parent / 'config\u00a0home'
        self.units = home / 'systemd/user'
        self.fragment = self.units / self.name

        def systemctl(argv, **kwargs):
            if argv[2] == 'show-environment':
                return f'XDG_CONFIG_HOME={home}\n'
            if '--property=UnitPath' in argv:
                self.fail('legacy install must not depend on textual UnitPath')
            return self.systemctl(argv, **kwargs)

        with (patch.dict(os.environ, {'XDG_CONFIG_HOME': str(home)}),
              patch.object(service, 'run', side_effect=systemctl)):
            service.install(self.config)
        self.assertTrue(self.fragment.is_file())
        self.assertIn('restart', self.calls)

    def test_legacy_install_uses_default_config_home_for_unset_and_empty_overrides(self):
        self.config.pop('lane_log')
        self.manager.pop('XDG_CONFIG_HOME')
        self.manager['HOME'] = str(self.root)
        self.units = self.root / '.config/systemd/user'
        self.fragment = self.units / self.name
        with patch.dict(os.environ, {'HOME': str(self.root)}):
            del os.environ['XDG_CONFIG_HOME']
            service.install(self.config)
            self.manager['XDG_CONFIG_HOME'] = os.environ['XDG_CONFIG_HOME'] = ''
            service.install(self.config)
        self.assertIn('Agent fleet supervisor (owner/project)', self.fragment.read_text())
        self.assertEqual(self.calls.count('restart'), 2)

    def test_legacy_install_refuses_a_name_collision_without_touching_the_owner(self):
        self.config.update(repo='team-a/widget', lane_log='legacy')
        self.name = 'fleet-team-a-widget.service'
        self.fragment = self.units / self.name
        service.install(self.config)
        service.install(self.config)
        self.assertEqual(self.calls.count('restart'), 2)
        original = self.fragment.read_bytes()
        self.calls.clear()
        with self.assertRaisesRegex(ValueError, r'Description=Agent fleet supervisor \(team/a-widget\)'):
            service.install({**self.config, 'repo': 'team/a-widget', '_path': '/private/other.yml'})
        self.assertEqual(self.fragment.read_bytes(), original)
        self.assertEqual(self.calls, [])

    def test_legacy_install_refuses_a_unit_without_an_unambiguous_description(self):
        self.config.pop('lane_log')
        self.units.mkdir(parents=True)
        expected = 'Description=Agent fleet supervisor (owner/project)\n'
        for text in ('[Unit]\nDescription=Hand-written service\n',
                     '[Service]\n' + expected,
                     '[Unit]\n' + expected + 'Description=Other service\n',
                     '[Unit]\n' + expected + 'Documentation=https://example.com/\\  \n'
                     'Description=Other service\n',
                     '[Unit]\nDocumentation=https://example.com/\\\n' + expected):
            with self.subTest(unit=text):
                self.fragment.write_text(text)
                with self.assertRaisesRegex(ValueError, 'matching Fleet'):
                    service.install(self.config)
                self.assertEqual(self.fragment.read_text(), text)
                self.assertEqual(self.calls, [])

    def test_legacy_first_install_creates_the_unit_exclusively(self):
        self.config.pop('lane_log')

        def unit_appears():
            self.units.mkdir(parents=True)
            self.fragment.write_text('other installer owns the unit')
            return '/bin'

        with patch.object(service, 'service_path', side_effect=unit_appears):
            with self.assertRaises(FileExistsError):
                service.install(self.config)
        self.assertEqual(self.fragment.read_text(), 'other installer owns the unit')
        self.assertEqual(self.calls, [])

    def test_log_install_refuses_older_systemd_before_publishing(self):
        self.version = 'systemd 254 (254.7)\n'
        with self.assertRaisesRegex(ValueError, 'requires systemd 255 or later'):
            service.install(self.config)
        self.assertFalse(self.fragment.exists())
        self.assertEqual(self.calls, [])

    def test_log_install_refuses_older_running_user_manager(self):
        self.manager_version = '254.7\n'
        with self.assertRaisesRegex(ValueError, 'requires systemd 255 or later .*user manager'):
            service.install(self.config)
        self.assertFalse(self.fragment.exists())
        self.assertEqual(self.calls, [])

    def test_log_install_refuses_preexisting_enablement_link(self):
        self.enable_link.parent.mkdir(parents=True)
        self.enable_link.symlink_to(self.fragment)
        with self.assertRaisesRegex(ValueError, 'already exists'):
            service.install(self.config)
        self.assertFalse(self.fragment.exists())
        self.assertTrue(self.enable_link.is_symlink())
        self.assertEqual(self.calls, [])

    def test_log_install_refuses_a_different_config_home(self):
        other = self.root / 'other-config'
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(other)}):
            with self.assertRaisesRegex(ValueError, 'XDG_CONFIG_HOME must match'):
                service.install(self.config)
        self.assertFalse(other.exists())
        self.assertEqual(self.calls, [])

    def test_rejects_mismatched_manager_state_home_before_publishing(self):
        self.manager['XDG_STATE_HOME'] = str(self.root / 'manager-state')
        with self.assertRaisesRegex(ValueError, 'XDG_STATE_HOME must match'):
            service.install(self.config)
        self.assertFalse(self.fragment.exists())
        self.assertEqual(self.calls, [])

    def test_legacy_reinstall_preserves_same_service_without_systemctl(self):
        service.install(self.config)
        self.config.pop('lane_log')
        fragment = self.fragment.read_bytes()
        drop_in = self.drop_in.read_bytes()
        with patch.object(service, 'run', side_effect=AssertionError('unexpected systemctl')):
            with self.assertRaisesRegex(ValueError, 'log-mode supervisor procedure'):
                service.install(self.config)
            self.assertEqual(self.fragment.read_bytes(), fragment)
            self.assertEqual(self.drop_in.read_bytes(), drop_in)

            self.drop_in.unlink()
            self.drop_in.symlink_to(self.drop_in.with_name('removed.conf'))
            with self.assertRaisesRegex(ValueError, 'log-mode supervisor procedure'):
                service.install(self.config)
            self.assertEqual(self.fragment.read_bytes(), fragment)
            self.assertTrue(self.drop_in.is_symlink())

    def test_extra_mount_path_is_refused_before_start(self):
        self.config['root'] = '/work projects/fleet'
        self.effective['RequiresMountsFor'] = '"/work projects/fleet" "/unrelated data"'
        with self.assertRaisesRegex(ValueError, 'unexpected systemd RequiresMountsFor'):
            service.install(self.config)
        self.assertNotIn('start', self.calls)

    def test_supervisor_exiting_during_enable_rolls_back(self):
        self.exits_on_enable = True
        with self.assertRaisesRegex(ValueError, 'stopped and disabled'):
            service.install(self.config)
        self.assertFalse(self.candidate_enabled)
        self.assertFalse(self.marker.exists())

    def test_first_signal_during_rollback_does_not_skip_cleanup(self):
        self.enable_ok = False
        self.interrupt_at = 'cleanup'
        self.assert_interrupt_cleanup('SIGINT')

    def test_partial_enable_failure_removes_only_the_candidates_link(self):
        self.enable_ok = False
        other = self.enable_link.with_name('helper.service')
        other.parent.mkdir(parents=True)
        other.symlink_to(self.fragment)
        with self.assertRaisesRegex(ValueError, 'stopped and disabled'):
            service.install(self.config)
        self.assertFalse(self.candidate_active)
        self.assertFalse(self.candidate_enabled)
        self.assertEqual(other.readlink(), self.fragment)
        self.assertFalse(self.marker.exists())

    def test_sigint_after_accepted_start_rolls_back(self):
        self.interrupt_at = 'start'
        self.assert_interrupt_cleanup('SIGINT')

    def test_sigint_after_partial_enable_rolls_back(self):
        self.interrupt_at = 'enable'
        self.assert_interrupt_cleanup('SIGINT')

    def test_sigterm_after_partial_enable_rolls_back(self):
        self.interrupt_at = 'terminate'
        self.assert_interrupt_cleanup('SIGTERM')

    def assert_interrupt_cleanup(self, signal_name):
        with self.assertRaisesRegex(ValueError, f'{signal_name}.*stopped and disabled'):
            service.install(self.config)
        self.assertFalse(self.candidate_active)
        self.assertFalse(self.candidate_enabled)
        self.assertFalse(self.marker.exists())

    def test_stop_timeout_does_not_skip_disable_after_partial_enable(self):
        self.enable_ok = self.stop_ok = False
        with self.assertRaisesRegex(ValueError, 'stop failed: .*inactive state unverified'):
            service.install(self.config)
        self.assertFalse(self.candidate_enabled)
        self.assertFalse(self.marker.exists())

    def test_negative_cache_fallback_does_not_skip_verification(self):
        self.cache_miss = True
        self.active = False
        with self.assertRaisesRegex(ValueError, 'stopped and disabled'):
            service.install(self.config)
        self.assertEqual(self.calls, ['reload-absent', 'check-absent', 'reload-staged', 'verify', 'start',
                                      'is-active', 'stop', 'check-stopped', 'list-unit-files'])
