"""Install one non-privileged foreground supervisor per configured project."""
from pathlib import Path
import http.client
import os
import re
import shutil
import signal
import sys
import time
from .commands import CommandError, run
from . import launchd
from .service_env import service_path


_LOG_DROP_IN = 'lane-log.conf'


def install(c, deliver=False, environment_file=None):
    log_mode = c.get('lane_log') == 'log'
    if log_mode and (deliver or not sys.platform.startswith('linux')):
        raise ValueError('log-mode installation requires Linux systemd and does not allow --deliver')
    name = 'fleet-' + re.sub(r'[^a-zA-Z0-9_.-]', '-', c['repo']) + '.service'
    arguments = ['--config', c['_path'], 'serve']
    if not deliver:
        arguments.append('--no-deliver')
    if log_mode:
        arguments.append('--require-log-mode')
    result = _install(name, arguments, c['root'], 'Agent fleet supervisor (' + c['repo'] + ')', environment_file,
                      new_log_unit=log_mode, supervisor_unit=True)
    return {**result, 'delivery_enabled': deliver, 'config': c['_path']}


def install_central(c, environment_file):
    if sys.platform == 'darwin':
        from .service_env import read_environment
        read_environment(environment_file)
    environment_file = Path(environment_file).expanduser()
    environment_file = environment_file.absolute() if sys.platform == 'darwin' else environment_file.resolve()
    if not environment_file.is_file() or environment_file.stat().st_mode & 0o077:
        raise ValueError('central EnvironmentFile must exist and be private (chmod 600)')
    result = _install('fleet-central.service', ['--config', c['_path'], 'central-serve'],
                      str(Path(c['_path']).parent), 'Agent fleet central status', str(environment_file))
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        connection = http.client.HTTPConnection(c['host'], c['port'], timeout=1)
        try:
            connection.request('GET', '/')
            if connection.getresponse().status == 200:
                return result
        except (OSError, http.client.HTTPException):
            pass
        finally:
            connection.close()
        time.sleep(0.1)
    raise ValueError('central service did not become ready; inspect fleet-central.service')


def _install(unit_name, arguments, directory, description, environment_file=None, *,
             new_log_unit=False, supervisor_unit=False):
    if sys.platform == 'darwin':
        return launchd.install(unit_name, arguments, directory, environment_file)
    if not sys.platform.startswith('linux'):
        raise ValueError('service installation unsupported on this platform')
    legacy_supervisor = supervisor_unit and not new_log_unit
    config_override = os.environ.get('XDG_CONFIG_HOME')
    if config_override is None or (legacy_supervisor and not config_override):
        config_home = Path.home() / '.config'
    else:
        config_home = Path(config_override)
    units = config_home / 'systemd/user'
    fragment = units / unit_name
    write_mode = 'w'
    if legacy_supervisor:
        drop_in = units / (unit_name + '.d') / _LOG_DROP_IN
        try:
            drop_in.lstat()
        except FileNotFoundError:
            pass
        else:
            raise ValueError(f'{unit_name}: log-mode drop-in already exists; restore lane_log: log '
                             'and follow the log-mode supervisor procedure in the Fleet README')
        write_mode = _legacy_supervisor_write_mode(fragment, description)
        manager = _manager_environment('HOME', 'XDG_CONFIG_HOME')
        manager_home = Path(manager.get('XDG_CONFIG_HOME') or Path(manager.get('HOME', '')) / '.config')
        _require_matching_home('XDG_CONFIG_HOME', config_home, manager_home)
        destination = fragment.resolve()
        resolved = _fragment_path(unit_name)
        if resolved is not None and resolved != destination:
            raise ValueError(f'{unit_name}: systemd resolves a different unit file; reconcile it before installing')
    if new_log_unit:
        client = run(['systemctl', '--version']).removeprefix('systemd ')
        _require_systemd_version(client, 'systemctl client')
        _require_systemd_version(_systemctl('show', '--property=Version', '--value'), 'user manager')
        state_home = Path(os.environ.get('XDG_STATE_HOME', Path.home() / '.local/state'))
        _require_matching_homes(config_home, state_home)
        # ExecStart pins the same state tree even if EnvironmentFile sets XDG_STATE_HOME.
        arguments = [*arguments, '--state-home', str(state_home.resolve())]
    # Inherit only executable search paths, never the caller environment or provider tokens.
    paths = service_path()
    executable = shutil.which('fleet', path=paths)
    if executable is None:
        if new_log_unit:
            raise ValueError('install Fleet on PATH before provisioning a log-mode service')
        # Source checkout install: keep code at this stable path. No system Python mutation.
        executable = str(Path.home() / '.local/bin/fleet')
        Path(executable).parent.mkdir(parents=True, exist_ok=True)
        package_root = str(Path(__file__).resolve().parent.parent)
        Path(executable).write_text(f'#!{sys.executable}\nimport sys\nsys.path.insert(0, {package_root!r})\nfrom fleet.cli import main\nsys.exit(main())\n')
        Path(executable).chmod(0o755)
    def literal(s):
        if any(ch in s for ch in ('\n', '\r', '\0')):
            raise ValueError('service values must not contain control characters')
        return s.replace('%', '%%')

    def quote(s, expand_dollars=False):
        result = literal(s).replace('\\', '\\\\').replace('"', '\\"')
        return '"' + (result.replace('$', '$$') if expand_dollars else result) + '"'
    args = [executable] + arguments
    working_directory = directory.replace('%', '%%')
    if any(ch in working_directory for ch in ('\n', '\r', '\0')):
        raise ValueError('invalid service working directory')
    environment_directive = ''
    if environment_file:
        if any(ch in environment_file for ch in ('\n', '\r', '\0')):
            raise ValueError('invalid service EnvironmentFile path')
        # EnvironmentFile is one literal path, not an ExecStart argv or Environment assignment.
        environment_directive = 'EnvironmentFile=' + environment_file.replace('%', '%%')
    exec_start = ' '.join(quote(arg, expand_dollars=True) for arg in args)
    gate = units / (unit_name + '.d') / 'activation-approved'
    condition = ''
    if new_log_unit:
        # A separate marker releases the condition without editing or reloading the verified unit.
        condition = f'ConditionPathExists={literal(str(gate))}\n'
    service_type = 'exec' if new_log_unit else 'simple'
    unit = f'''[Unit]
Description={description}
After=default.target
{condition}
[Service]
Type={service_type}
WorkingDirectory={working_directory}
ExecStart={exec_start}
Environment={quote('PATH=' + paths)}
{environment_directive}
Restart=on-failure
RestartSec=15
UMask=0077
NoNewPrivileges=true

[Install]
WantedBy=default.target
'''
    if new_log_unit:
        _install_new_log(fragment, gate, unit, exec_start, args, directory)
    else:
        units.mkdir(parents=True, exist_ok=True)
        with fragment.open(write_mode) as out:
            out.write(unit)
        _systemctl('daemon-reload')
        if legacy_supervisor and _fragment_path(unit_name) != destination:
            raise ValueError(f'{unit_name}: systemd did not load the installed unit file; '
                             'reconcile it before enabling or restarting')
        _systemctl('enable', unit_name)
        _systemctl('restart', unit_name)
        _systemctl('is-active', '--quiet', unit_name)
    return {'unit': unit_name}


def _legacy_supervisor_write_mode(fragment, description):
    try:
        with fragment.open() as unit:
            in_unit = owned = False
            for raw in unit:
                line = raw.strip(' \t\r\n')
                if not line or line.startswith(('#', ';')):
                    continue
                # Fleet emits neither a BOM nor continued directives. Refuse
                # those forms rather than guessing systemd's logical lines.
                if line.startswith('\ufeff') or line.endswith('\\') or '\0' in line:
                    break
                if line.startswith('['):
                    in_unit = line == '[Unit]'
                elif in_unit:
                    key, sep, value = line.partition('=')
                    if sep and key.rstrip(' \t\r\n') == 'Description':
                        if owned or value.strip(' \t\r\n') != description:
                            break
                        owned = True
            else:
                if owned:
                    return 'w'
    except FileNotFoundError:
        return 'x'
    raise ValueError(f'{fragment.name}: existing unit does not have a single matching Fleet '
                     f'[Unit] Description={description}; reconcile the unit before retrying')


def _systemctl(*args, **kwargs):
    return run(['systemctl', '--user', *args], **kwargs)


def _fragment_path(name):
    value = _systemctl('show', '--property=FragmentPath', '--value', name).removesuffix('\n')
    if not value:
        return None
    path = Path(value)
    if not path.is_absolute():
        raise ValueError(f'{name}: could not verify the systemd unit file path')
    return path.resolve()


def _require_systemd_version(value, source):
    version = re.match(r'(\d+)(?=[.\s~+-]|$)', value)
    if not version or int(version[1]) < 255:
        raise ValueError(f'log-mode installation requires systemd 255 or later ({source})')


def _manager_environment(*keys):
    manager = {}
    for line in _systemctl('show-environment', '--no-pager').split('\n'):
        key, sep, value = line.partition('=')
        if sep and key in keys:
            path = _systemd_word(value)
            if path is None:
                raise ValueError(f'could not decode {key} from the systemd user environment')
            manager[key] = path
    return manager


def _require_matching_home(key, shell_home, manager_home):
    if (not shell_home.is_absolute() or not manager_home.is_absolute()
            or shell_home.resolve() != manager_home.resolve()):
        raise ValueError(f'{key} must match the systemd user manager before installing a supervisor')


def _require_matching_homes(config_home, state_home):
    manager = _manager_environment('HOME', 'XDG_CONFIG_HOME', 'XDG_STATE_HOME')
    home = Path(manager.get('HOME', ''))
    for key, shell_home, default in (('XDG_CONFIG_HOME', config_home, '.config'),
                                    ('XDG_STATE_HOME', state_home, '.local/state')):
        _require_matching_home(key, shell_home, Path(manager[key]) if key in manager else home / default)


# Any dependency on the absent name is outside the new-unit contract.
_REVERSE = ('RequiredBy', 'RequisiteOf', 'WantedBy', 'BoundBy', 'UpheldBy',
            'ConflictedBy', 'ConsistsOf', 'TriggeredBy', 'OnSuccessOf', 'OnFailureOf',
            'StopPropagatedFrom', 'ReloadPropagatedFrom')
_EMPTY = (*_REVERSE, 'Wants', 'Requisite', 'BindsTo', 'PartOf', 'Upholds', 'Triggers',
          'OnSuccess', 'OnFailure', 'PropagatesStopTo', 'PropagatesReloadTo', 'JoinsNamespaceOf')
_INACTIVE = {'ActiveState': 'inactive', 'Job': ''}
_ABSENT = {**_INACTIVE, 'LoadState': 'not-found', 'FragmentPath': '', 'DropInPaths': '',
           'Transient': 'no', **dict.fromkeys(_EMPTY, ''), 'Conflicts': '', 'Before': '', 'After': ''}


def _show(name, *properties):
    return dict(line.split('=', 1) for line in
                _systemctl('show', '--all', '--full', '--property=' + ','.join(properties), name).splitlines()
                if '=' in line)


def _require(name, observed, expected):
    for prop, value in expected.items():
        if observed.get(prop) != value:
            raise ValueError(f'{name}: unexpected systemd {prop}; reconcile the unit before retrying')


# shell_maybe_quote uses POSIX ($'…') for show-environment and double quotes
# for string arrays. Match complete words before decoding; never evaluate shell.
_SYSTEMD_WORD = re.compile(
    r"""\$'((?:[^'\\]|\\[abfnrtv'\\]|\\[0-3][0-7]{2})*)'"""
    r'|"((?:[^"\\]|\\[abfnrtv"\\`$]|\\[0-3][0-7]{2})*)"'
    r"""|((?a:[^'"\\\s]+))""")
_SYSTEMD_ESCAPES = dict(zip('abfnrtv"\'\\`$', '\a\b\f\n\r\t\v"\'\\`$'))


def _decode_systemd_word(match):
    posix, double, raw = match.groups()
    if raw is not None:
        return raw
    return re.sub(r'\\([0-3][0-7]{2}|.)',
                  lambda m: chr(int(m[1], 8)) if len(m[1]) == 3 else _SYSTEMD_ESCAPES[m[1]],
                  posix if posix is not None else double)


def _systemd_word(value):
    if not value:
        return value
    match = _SYSTEMD_WORD.fullmatch(value)
    return _decode_systemd_word(match) if match else None


def _systemd_paths(value):
    paths = []
    end = 0
    for match in _SYSTEMD_WORD.finditer(value):
        if value[end:match.start()] != (' ' if paths else ''):
            return []
        paths.append(_decode_systemd_word(match))
        end = match.end()
    return paths if end == len(value) else []


def _require_unused_name(fragment):
    paths = _systemd_paths(_systemctl('show', '--property=UnitPath', '--value').rstrip('\n'))
    if str(fragment.parent) not in paths or not all(Path(path).is_absolute() for path in paths):
        raise ValueError('could not verify the systemd user unit search path')
    for directory in paths:
        for suffix in ('', '.d', '.wants', '.requires', '.upholds'):
            _require_absent_path(Path(directory) / (fragment.name + suffix))


def _require_absent_path(path):
    try:
        path.lstat()  # A dangling symlink also owns the name.
    except FileNotFoundError:
        return
    raise ValueError(f'not a new systemd unit: {path} already exists')


def _install_new_log(fragment, gate, unit, exec_start, args, directory):
    name = fragment.name
    enable_link = fragment.parent / 'default.target.wants' / name
    _require_absent_path(enable_link)
    _require_unused_name(fragment)
    # A condition prevents execution, not dependency jobs. Reload before exposing
    # a startable definition, so stale Upholds/Conflicts cannot stop an incumbent.
    _systemctl('daemon-reload')
    _require_absent_path(enable_link)
    _require_unused_name(fragment)
    _require(name, _show(name, *_ABSENT), _ABSENT)

    fragment.parent.mkdir(parents=True, exist_ok=True)
    gate.parent.mkdir()
    drop_in = gate.parent / _LOG_DROP_IN
    with drop_in.open('x') as out:
        out.write(f'[Service]\nExecStart=\nExecStart={exec_start}\n')
    with fragment.open('x') as out:
        out.write(unit)

    expected = {**_INACTIVE, 'LoadState': 'loaded', 'Id': name, 'Names': name,
                'FragmentPath': str(fragment),
                'Transient': 'no', 'NeedDaemonReload': 'no', 'UnitFileState': 'disabled',
                'DefaultDependencies': 'yes', 'WorkingDirectory': directory,
                'Type': 'exec', 'Slice': 'app.slice',
                **dict.fromkeys(_EMPTY, ''), 'Conflicts': 'shutdown.target', 'Before': 'shutdown.target'}
    properties = (*expected, 'ExecStart', 'Requires', 'After', 'RequiresMountsFor', 'DropInPaths')
    observed = _show(name, *properties)
    if observed.get('LoadState') == 'not-found':
        # Some managers keep the negative name cache until another reload.
        _systemctl('daemon-reload')
        observed = _show(name, *properties)
    _require(name, observed, expected)
    for prop, expected_path in (('RequiresMountsFor', directory), ('DropInPaths', str(drop_in))):
        if _systemd_paths(observed.get(prop, '')) != [expected_path]:
            raise ValueError(f'{name}: unexpected systemd {prop}; reconcile the unit before retrying')

    # WorkingDirectory can add ordering edges to mounted ancestors. No other
    # edges are allowed beyond the user service defaults and After=default.target.
    default_after = {'app.slice', 'basic.target', 'default.target'}
    after = set(observed.get('After', '').split())
    if not default_after <= after or set(observed.get('Requires', '').split()) != {'app.slice', 'basic.target'}:
        raise ValueError(f'{name}: unexpected systemd default dependencies')
    mounts = after - default_after
    if mounts:
        ancestors = run(['systemd-escape', '--path', '--suffix=mount',
                         *(str(path) for path in (Path(directory), *Path(directory).parents))])
        if not mounts <= set(ancestors.split()):
            raise ValueError(f'{name}: unexpected systemd After dependencies')
    argv = ' '.join(arg.replace('$', '$$') for arg in args)
    prefix = f'{{ path={args[0]} ; argv[]={argv} ; ignore_errors=no ; '
    if not re.fullmatch(re.escape(prefix) + r'[^{}]* \}', observed.get('ExecStart', '')):
        raise ValueError(f'{name}: unexpected systemd ExecStart; refusing to start')

    _activate_new_log(fragment, gate, enable_link)


def _activate_new_log(fragment, gate, enable_link):
    name = fragment.name
    handlers = {}
    interrupted = None
    failure = None
    enable_attempted = False

    def request_interrupt(signum, _frame):
        nonlocal interrupted
        interrupted = signal.Signals(signum)

    try:
        for signum in (signal.SIGINT, signal.SIGTERM):
            handlers[signum] = signal.getsignal(signum)
            signal.signal(signum, request_interrupt)
        try:
            if interrupted is None:
                gate.touch(exist_ok=False)
                # Keep ordering, but don't enqueue dependency jobs for this one start.
                _systemctl('start', '--job-mode=ignore-requirements', name)
                _systemctl('is-active', '--quiet', name)
                _require(name, _show(name, *_REVERSE), dict.fromkeys(_REVERSE, ''))
                if interrupted is None:
                    enable_attempted = True
                    _systemctl('enable', '--no-reload', name)
                    _systemctl('is-active', '--quiet', name)
        except (CommandError, OSError, ValueError) as error:
            failure = error

        # Don't raise from the signal handler: systemctl may still be submitting
        # its write. Keep the handlers installed until the rollback is finished.
        if interrupted is None and failure is None:
            return
        cleanup = _undo_log_activation(fragment, gate, enable_link, enable_attempted)
        result = '; '.join(cleanup) if cleanup else 'unit stopped and disabled; files retained'
        reason = f'interrupted by {interrupted.name}' if interrupted is not None else str(failure)
        raise ValueError(f'{name}: activation refused ({reason}); {result}') from failure
    finally:
        for signum, handler in handlers.items():
            signal.signal(signum, handler)


def _undo_log_activation(fragment, gate, enable_link, enable_attempted):
    name = fragment.name
    errors = []

    def attempt(label, action):
        try:
            action()
        except (CommandError, OSError, ValueError) as error:
            errors.append(f'{label}: {error}')

    def verify_inactive():
        observed = _show(name, *_INACTIVE)
        if observed.get('ActiveState') == 'failed':
            _systemctl('reset-failed', name, timeout=15)
            observed = _show(name, *_INACTIVE)
        _require(name, observed, _INACTIVE)

    def unlink_owned_enablement():
        try:
            target = enable_link.readlink()
        except FileNotFoundError:
            return
        if Path(os.path.abspath(enable_link.parent / target)) != fragment:
            raise ValueError('enablement link does not point at the staged unit')
        enable_link.unlink()

    def verify_disabled():
        _require_absent_path(enable_link)
        # The unit object's UnitFileState is cached after enable --no-reload.
        fields = _systemctl('list-unit-files', '--no-legend', '--no-pager', '--full', name).split()
        if fields[:2] != [name, 'disabled']:
            raise ValueError('systemd did not report the unit file disabled')

    attempt('could not close activation gate', lambda: gate.unlink(missing_ok=True))
    attempt('stop failed', lambda: _systemctl('stop', '--job-mode=ignore-dependencies', name, timeout=15))
    if enable_attempted:
        # Broad systemctl disable may remove unrelated symlinks targeting the same fragment.
        attempt('could not remove enablement link', unlink_owned_enablement)
    attempt('inactive state unverified', verify_inactive)
    attempt('disabled state unverified', verify_disabled)
    return errors
