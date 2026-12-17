"""Service environment helpers and private literal launchd entry point."""
from contextlib import contextmanager, nullcontext
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import stat
from subprocess import SubprocessError, run
import sys


LOADER_ENV_KEYS = ('LD_LIBRARY_PATH', 'DYLD_LIBRARY_PATH')
_RETIRE_EXIT_ENV = 'FLEET_RETIRE_EXIT'
_RETIRE_OMP_VERSION = 'omp/19.5.1'


def service_path():
    """Keep existing absolute PATH directories outside ephemeral AppImage mounts."""
    mount_prefix = os.path.realpath('/tmp') + '/.mount_'
    return ':'.join(
        path for path in os.environ.get('PATH', '').split(':')
        if os.path.isabs(path) and not os.path.normpath(path).startswith('/tmp/.mount_')
        and not os.path.realpath(path).startswith(mount_prefix) and os.path.isdir(path)
    ) or '/usr/local/bin:/usr/bin:/bin'


def builder_environment():
    env = {**os.environ, 'PATH': service_path()}
    for key in LOADER_ENV_KEYS:
        value = env.pop(key, '')
        # glibc also treats semicolons as separators in LD_LIBRARY_PATH.
        entries = (re.split('[:;]', value) if key == 'LD_LIBRARY_PATH' and sys.platform == 'linux'
                   else value.split(':'))
        if absolute := ':'.join(entry for entry in entries if os.path.isabs(entry)):
            env[key] = absolute
    return env


def check_saved_resets(overlay, *, cwd=None, env, executable='omp', executable_fd=None):
    """Prove automatic saved-reset spending is off."""
    prefix = 'launch withheld: saved-reset guard: '
    try:
        response = run([executable, '--config', str(overlay), 'config', 'list', '--json'],
                       cwd=cwd, env=env, capture_output=True, check=True, timeout=15,
                       **_probe_executable(executable_fd))
    except (OSError, SubprocessError):
        raise ValueError(prefix + 'omp config list failed or timed out') from None
    try:
        settings = json.loads(response.stdout)
    except ValueError:
        raise ValueError(prefix + 'invalid omp config JSON') from None
    if not isinstance(settings, dict):
        raise ValueError(prefix + 'expected a JSON object from omp config list')

    def require(key, entry, expected):
        value = entry.get('value') if isinstance(entry, dict) else None
        if type(value) is not type(expected) or value != expected:
            raise ValueError(prefix + f'{key!r} must be {json.dumps(expected)}')

    for provider in ('codexResets', 'claudeResets'):
        found = False
        for key, entry in settings.items():
            if key.startswith(provider + '.autoRedeem'):
                require(key, entry, 'no')
                found = True
        if not found:
            raise ValueError(prefix + f'no recognized {provider}.autoRedeem* settings')
    salvage = 'codexResets.expirySalvage'
    if salvage in settings:
        require(salvage, settings[salvage], False)


def read_environment(path):
    """Open once without following a symlink; validate the opened file before reading."""
    try:
        fd = os.open(Path(path).expanduser(), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd) as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or
                    stat.S_IMODE(info.st_mode) != 0o600):
                raise ValueError('service environment requires an owned regular file with mode 0600')
            result = {}
            for number, line in enumerate(stream, 1):
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                key, sep, value = line.partition('=')
                if not sep or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key):
                    raise ValueError(f'invalid service environment line {number}')
                if value[:1] in ('"', "'"):
                    if len(value) < 2 or value[-1] != value[0] or value[0] in value[1:-1]:
                        raise ValueError(f'invalid service environment line {number}')
                    value = value[1:-1]
                elif any(ch.isspace() or ch in ('"', "'") for ch in value):
                    raise ValueError(f'invalid service environment line {number}')
                if any(ch in value for ch in ('\0', '\r', '\n')):
                    raise ValueError(f'invalid service environment line {number}')
                result[key] = value
            return result
    except (OSError, UnicodeError):
        raise ValueError('service environment unavailable or unsafe') from None


def _executable_identity(path):
    info = os.stat(path)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def require_descriptor_exec():
    if os.execve not in os.supports_fd or not os.path.isdir('/proc/self/fd'):
        raise ValueError('log mode requires descriptor-based execution via Linux procfs')


@contextmanager
def pin_executable(path, expected=None):
    """Hold the approved inode for probes and final exec across path replacement."""
    require_descriptor_exec()
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError('launch withheld: omp executable is not a regular file')
        if expected is not None and _executable_identity(fd) != expected:
            raise ValueError('launch withheld: omp executable changed since launcher approval')
        yield fd
    finally:
        os.close(fd)


def _probe_executable(fd):
    return {} if fd is None else {'executable': f'/proc/self/fd/{fd}', 'pass_fds': (fd,)}


def require_session_id_support(*, cwd, pin=False):
    """Return a compatible absolute path, with an approved file identity when pinned."""
    env = builder_environment()
    executable = shutil.which('omp', path=env['PATH'])
    if executable is None:
        raise ValueError('cannot verify omp version; requires omp 19.4.2 or newer')
    try:
        with pin_executable(executable) if pin else nullcontext() as fd:
            identity = _executable_identity(fd) if pin else None
            version = run([executable, '--version'], cwd=cwd, env=env, capture_output=True, check=True,
                          timeout=5, **_probe_executable(fd)).stdout.decode('ascii').strip()
            if pin and _executable_identity(fd) != identity:
                raise ValueError('launch withheld: omp executable changed during version check')
    except (OSError, SubprocessError, UnicodeError):
        raise ValueError('cannot verify omp version; requires omp 19.4.2 or newer') from None
    match = re.fullmatch(r'(?:omp/)?(\d+)\.(\d+)\.(\d+)(-[\w.-]+)?(?:\+[\w.-]+)?', version)
    minimum = (19, 4, 2)
    if (match is None or (actual := tuple(map(int, match.groups()[:3]))) < minimum
            or (actual == minimum and match[4])):
        raise ValueError('requires omp 19.4.2 or newer')
    return (executable, identity) if pin else executable


def _stock_exit_bindings(agent_dir):
    directory = Path(agent_dir)
    if not directory.is_absolute() or not directory.is_dir():
        return False
    for name in ('keybindings.yml', 'keybindings.yaml', 'keybindings.json'):
        try:
            (directory / name).lstat()
        except FileNotFoundError:
            continue
        return False
    return True


def _exit_binding_at_launch(executable, fd, env, overlay):
    # The verified release reads only the default agent directory in the
    # default profile. Named profiles can also inherit another keymap.
    if env.get('OMP_PROFILE') or env.get('PI_PROFILE'):
        return None
    try:
        # Bind the proof to the bytes interactive OMP will load, not a
        # snapshot of user/project settings taken by a separate process.
        content = Path(overlay).read_bytes()
        settings = json.loads(content)
        if not isinstance(settings, dict) or settings.get('input') != {'confirmExit': 'off'}:
            return None

        def probe(*args):
            return run([executable, *args], env=env, capture_output=True, check=True,
                       timeout=5, **_probe_executable(fd)).stdout.decode().strip()

        if probe('--version') != _RETIRE_OMP_VERSION:
            return None
        agent_dir = probe('config', 'path', '--json')
        if _stock_exit_bindings(agent_dir):
            return json.dumps({'version': _RETIRE_OMP_VERSION, 'agent_dir': agent_dir,
                               'overlay': overlay, 'sha256': sha256(content).hexdigest()})
    except (OSError, SubprocessError, UnicodeError, json.JSONDecodeError):
        # Launch remains available, but this process cannot receive an automated exit key.
        return None
    return None


def _exec_pinned_builder(expected, argv):
    env = builder_environment()
    env.pop(_RETIRE_EXIT_ENV, None)
    identity = tuple(json.loads(expected))
    overlay = argv[argv.index('--config') + 1]
    with pin_executable(argv[0], identity) as fd:
        check_saved_resets(overlay, env=env, executable=argv[0], executable_fd=fd)
        if binding := _exit_binding_at_launch(argv[0], fd, env, overlay):
            env[_RETIRE_EXIT_ENV] = binding
        if _executable_identity(fd) != identity:
            raise ValueError('launch withheld: omp executable changed during bootstrap checks')
        if os.pread(fd, 2, 0) == b'#!':
            os.set_inheritable(fd, True)  # The shebang interpreter reopens the descriptor.
        os.execve(fd, argv, env)


def main():
    if sys.argv[1:2] == ['--exec-pinned-builder']:
        try:
            _exec_pinned_builder(sys.argv[2], sys.argv[3:])
        except (ValueError, OSError) as exc:
            print(str(exc) if isinstance(exc, ValueError) else 'pinned builder executable unavailable',
                  file=sys.stderr)
            return 2
    if sys.argv[1:2] == ['--exec-builder'] and len(sys.argv) >= 3:
        argv = sys.argv[2:]
        env = {**os.environ, 'PATH': service_path()}
        executable = shutil.which(argv[0], path=env['PATH'])
        try:
            if not executable:
                raise OSError
            executable = os.path.realpath(executable)
            identity = _executable_identity(executable)
            check_saved_resets(argv[argv.index('--config') + 1], env=env, executable=executable)
            if _executable_identity(executable) != identity:
                raise ValueError('launch withheld: omp executable changed during saved-reset check')
            os.execve(executable, argv, env)
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 2
        except OSError:
            print('builder executable unavailable on filtered PATH', file=sys.stderr)
            return 2
    # argv contains only a file path and executable/CLI arguments, never values.
    try:
        if len(sys.argv) < 4:
            raise ValueError('invalid service environment invocation')
        values = read_environment(sys.argv[1])
        os.execve(sys.argv[2], sys.argv[2:], {**os.environ, **values})
    except (OSError, ValueError) as exc:
        # OSError can contain filenames; only parser's sanitized messages are safe.
        print(str(exc) if isinstance(exc, ValueError) else 'service executable unavailable', file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
