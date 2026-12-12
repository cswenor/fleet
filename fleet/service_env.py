"""Service environment helpers and private literal launchd entry point."""
from contextlib import contextmanager
import errno
import fcntl
import json
import os
from pathlib import Path
import re
import stat
from subprocess import SubprocessError, run
import sys


LOADER_ENV_KEYS = ('LD_LIBRARY_PATH', 'DYLD_LIBRARY_PATH')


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


def check_saved_resets(overlay, *, cwd=None, env, executable):
    """Require read-only evidence that automatic saved-reset spending is off."""
    prefix = 'launch withheld: saved-reset guard: '
    try:
        response = run([executable, '--config', str(overlay), 'config', 'list', '--json'],
                       cwd=cwd, env=env, capture_output=True, check=True, timeout=15,
                       encoding='utf-8')
    except UnicodeDecodeError:
        raise ValueError(prefix + 'invalid omp config JSON') from None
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


def _stock_omp():
    return str(Path.home() / '.local/bin/omp')


@contextmanager
def _stock_image(executable, approved=None):
    if executable != _stock_omp() or not os.path.isabs(executable):
        raise ValueError('launch withheld: expected stock ~/.local/bin/omp')
    # Stock omp's updater locks the resolved target's persistent .lock sidecar.
    # Fleet readers coexist but exclude the stock writer (Linux OFD, macOS flock).
    lock_path = Path(executable).parent.resolve() / 'omp.lock'
    lock = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(lock).st_mode):
            raise ValueError('launch withheld: unsafe stock omp update lock')
        try:
            acquire = fcntl.lockf if sys.platform.startswith('linux') else fcntl.flock
            acquire(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN):
                raise
            raise ValueError('launch withheld: stock omp updater lock is busy') from None
        identity = _executable_identity(os.lstat(executable))
        if approved is not None and identity != approved:
            raise ValueError('launch withheld: stock omp executable changed since preflight')
        fd = os.open(executable, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        try:
            if _executable_identity(os.fstat(fd)) != identity:
                raise ValueError('launch withheld: stock omp executable changed while opening')
            magic = os.read(fd, 4)
            if magic not in (b'\x7fELF', b'\xfe\xed\xfa\xce', b'\xce\xfa\xed\xfe',
                             b'\xfe\xed\xfa\xcf', b'\xcf\xfa\xed\xfe', b'\xca\xfe\xba\xbe',
                             b'\xbe\xba\xfe\xca', b'\xca\xfe\xba\xbf', b'\xbf\xba\xfe\xca'):
                raise ValueError('~/.local/bin/omp must be a native ELF or Mach-O omp binary (19.4.2+)')
            yield fd, identity
        finally:
            os.close(fd)
    finally:
        os.close(lock)


def check_builder_image(executable, identity):
    try:
        with _stock_image(executable, identity):
            pass
    except OSError:
        raise ValueError('launch withheld: stock builder executable unavailable') from None


def check_builder_resets(overlay, *, cwd, env, executable, identity):
    try:
        with _stock_image(executable, identity):
            check_saved_resets(overlay, cwd=cwd, env=env, executable=executable)
    except OSError:
        raise ValueError('launch withheld: stock builder executable unavailable') from None


def require_session_id_support(*, cwd):
    """Return the checked stock installer path and its on-disk identity."""
    executable = _stock_omp()
    try:
        with _stock_image(executable) as (_, identity):
            version = run([executable, '--version'], cwd=cwd,
                          env=builder_environment(), capture_output=True,
                          check=True, timeout=5).stdout.decode('ascii').strip()
            if _executable_identity(os.lstat(executable)) != identity:
                raise ValueError('stock omp executable changed during preflight; retry from fresh preflight')
    except (OSError, SubprocessError, UnicodeError):
        raise ValueError('cannot run ~/.local/bin/omp; requires omp 19.4.2 or newer') from None
    match = re.fullmatch(r'(?:omp/)?(\d+)\.(\d+)\.(\d+)(-[\w.-]+)?(?:\+[\w.-]+)?', version)
    minimum = (19, 4, 2)
    if (match is None or (actual := tuple(map(int, match.groups()[:3]))) < minimum
            or (actual == minimum and match[4])):
        raise ValueError('~/.local/bin/omp requires omp 19.4.2 or newer')
    return executable, identity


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


def _executable_identity(info):
    if not stat.S_ISREG(info.st_mode):
        raise ValueError('stock omp executable must be a regular file, not a symlink')
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def main():
    if sys.argv[1:2] == ['--exec-builder'] and len(sys.argv) >= 4:
        argv = sys.argv[3:]
        env = builder_environment()
        executable = argv[0]
        try:
            approved = tuple(map(int, sys.argv[2].split(':')))
            with _stock_image(executable, approved) as (fd, identity):
                check_saved_resets(argv[argv.index('--config') + 1], env=env, executable=executable)
                if _executable_identity(os.lstat(executable)) != identity:
                    raise ValueError('launch withheld: omp executable changed during saved-reset check')
                # The updater lock closes at exec, not when this new session exits.
                # Linux also loads the exact opened image, not a second path lookup.
                os.execve(fd if sys.platform.startswith('linux') else executable, argv, env)
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 2
        except OSError:
            print('stock builder executable unavailable', file=sys.stderr)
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
