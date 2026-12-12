"""Service environment helpers and private literal launchd entry point."""
import json
import os
from pathlib import Path
import re
import shutil
import stat
from subprocess import SubprocessError, run
import sys


LOADER_ENV_KEYS = ('LD_LIBRARY_PATH', 'DYLD_LIBRARY_PATH')


def service_path(path=None):
    """Keep existing absolute PATH directories outside ephemeral AppImage mounts."""
    mount_prefix = os.path.realpath('/tmp') + '/.mount_'
    paths = os.environ.get('PATH', '') if path is None else path
    return ':'.join(
        path for path in paths.split(':')
        if os.path.isabs(path) and not os.path.normpath(path).startswith('/tmp/.mount_')
        and not os.path.realpath(path).startswith(mount_prefix) and os.path.isdir(path)
    ) or '/usr/local/bin:/usr/bin:/bin'


def check_session_id(*, cwd=None, env, executable='omp'):
    """Probe the receiving OMP binary without opening a session or running a turn."""
    try:
        response = run([executable, '--help'], cwd=cwd, env=env, capture_output=True,
                       check=True, timeout=15)
    except (OSError, SubprocessError):
        raise ValueError('launch withheld: could not check omp --session-id support') from None
    if not re.search(rb'(?m)^\s+--session-id(?:[=\s]|$)', response.stdout):
        raise ValueError('launch withheld: lane omp lacks --session-id support (requires omp 19.4.2+)')


def check_saved_resets(overlay, *, cwd=None, env, executable='omp'):
    """Require read-only evidence that automatic saved-reset spending is off."""
    prefix = 'launch withheld: saved-reset guard: '
    try:
        response = run([executable, '--config', str(overlay), 'config', 'list', '--json'],
                       cwd=cwd, env=env, capture_output=True, check=True, timeout=15)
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


def main():
    if sys.argv[1:2] == ['--exec-builder'] and len(sys.argv) >= 3:
        argv = sys.argv[2:]
        env = {**os.environ, 'PATH': service_path()}
        executable = shutil.which(argv[0], path=env['PATH'])
        try:
            if not executable:
                raise OSError
            executable = os.path.realpath(executable)
            identity = _executable_identity(executable)
            if '--session-id' in argv:
                check_session_id(env=env, executable=executable)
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
