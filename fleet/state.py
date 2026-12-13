"""Private state and advisory single-writer locks on Linux user services."""
from contextlib import contextmanager
import fcntl
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
import time


def project_path(repo):
    base = os.environ.get('XDG_STATE_HOME')
    return (Path(base) if base is not None else Path.home() / '.local/state') / 'fleet' / repo.replace('/', '--')


def _check_project_root_creation(path, repo):
    try:
        path.lstat()
    except FileNotFoundError:
        pass
    except OSError:
        return
    else:
        return
    folded = path.name.lower()
    try:
        with os.scandir(path.parent) as siblings:
            matches = [entry.name for entry in siblings
                       if entry.name.lower() == folded and entry.is_dir(follow_symlinks=False)]
    except OSError:
        return
    if len(matches) == 1 and matches[0] != path.name:
        name = matches[0]
        separator = repo.index('/')
        original = f'{name[:separator]}/{name[separator + 2:]}'
        raise ValueError(
            'repo spelling matches existing state only by case; '
            f'if this is the same repository, restore the original spelling {original}; '
            'if this is a different repository reusing the name, use an isolated XDG_STATE_HOME '
            'or quiesce the old project and archive its state outside the Fleet state parent'
        )


def _create_project_root(path, repo):
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    # All spellings must lock the same inode. Leave the file in place for waiters.
    fd = os.open(parent / '.project-root.lock', os.O_WRONLY | os.O_CREAT, 0o600)
    with os.fdopen(fd, 'wb') as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        _check_project_root_creation(path, repo)
        path.mkdir(mode=0o700, exist_ok=True)


def directory(c):
    path = Path(c['_state'])
    repo = c.get('repo')
    # Derived paths (e.g. PR shards and scratch state) are not project roots.
    if repo and path == project_path(repo) and not os.path.lexists(path):
        _create_project_root(path, repo)
    else:
        path.mkdir(parents=True, mode=0o700, exist_ok=True)
    if path.is_symlink() or path.stat().st_uid != os.getuid():
        raise ValueError('unsafe fleet state directory')
    path.chmod(0o700)
    return path


def read(c, name, default=None):
    path = directory(c) / (name + '.json')
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


def write(c, name, value):
    if name.startswith('threads-') and not name.endswith('-holder'):
        from .threads import compact_ledger
        compact_ledger(c, value)
    path = directory(c)
    fd, temp = tempfile.mkstemp(dir=path, prefix='.')
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(value, f, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path / (name + '.json'))
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def launch_exit_recorded(receipt, path, retirements, reconciliations, *, include_residue=False):
    """Match durable exit evidence to this launch, not merely its slot."""
    launch_id = receipt.get('id')
    if not launch_id:
        return False
    retirement = retirements.get(path, {})
    incarnation = receipt.get('terminal_incarnation_id')
    if (retirement.get('launch_id') == launch_id
            and retirement.get('terminal') == receipt['terminal']
            and incarnation and retirement.get('terminal_incarnation_id') == incarnation
            and (retirement.get('stage') in ('shell-verified', 'launch-attempted', 'launched')
                 or (include_residue and retirement.get('stage') == 'shell-verified-with-residue'
                     and retirement.get('retired') is True))):
        return True
    reconciliation = reconciliations.get(launch_id, {})
    return reconciliation.get('slot') == path and reconciliation.get('launch_id') == launch_id


class LauncherBusy(ValueError):
    """Lock contention is retryable, not an ownership/admission failure."""


def slot_key(slot):
    return 'slot-' + hashlib.sha256(os.fsencode(slot)).hexdigest()


def slot_lock(c, slot, wait_seconds=0, *, operation='slot terminal lease', track_holder=True,
              existing=False):
    """Terminal-mutation lease; interactive callers may wait, supervisors never do."""
    return lock(c, slot_key(slot), wait_seconds=wait_seconds, operation=operation,
                display_name=f'slot {slot}', track_holder=track_holder, existing=existing)


def open_private_regular(path, flags):
    """Open an existing private state file without following a link or blocking on a FIFO."""
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f'{path.name} must be a regular state file with no other links')
        return fd
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def open_regular_read(path):
    """Open existing data without waiting on a nonregular entry such as a FIFO."""
    with open(path, 'rb', opener=lambda name, flags: os.open(name, flags | os.O_NONBLOCK)) as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise ValueError(f'{path.name} is not a regular file')
        yield file


@contextmanager
def read_slot_lock(c, slot):
    """Share an existing slot lease without creating a lock or writing diagnostics."""
    with open_regular_read(Path(c['_state']) / (slot_key(slot) + '.lock')) as file:
        try:
            fcntl.flock(file, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise LauncherBusy(f'slot {slot} busy') from exc
        yield


def _busy(c, name, display_name=None, *, track_holder=True):
    if name.startswith('launch-ref-'):
        return LauncherBusy(f'launch withheld: a log-mode launch for {name.removeprefix("launch-ref-")} is already in progress')
    if name not in ('launcher', 'launch-publication') and not name.startswith(('threads-', 'thread-wait-', 'slot-')):
        return ValueError(f'fleet {name} already running')
    holder = (read(c, name + '-holder', {}) or {}) if track_holder else {}
    if name.startswith('slot-'):
        return LauncherBusy(
            f"{display_name or name} busy: held by pid {holder.get('pid', 'unknown')} "
            f"({holder.get('op', 'unknown')}) since {holder.get('start', 'unknown')}; retry in ~60s")
    if name.startswith(('threads-', 'thread-wait-')):
        return LauncherBusy(
            f"thread busy: held by pid {holder.get('pid', 'unknown')} "
            f"({holder.get('op', 'unknown')}) since {holder.get('start', 'unknown')}; retry")
    if name == 'launch-publication':
        return LauncherBusy(
            f"launch publishing; retry (held by pid {holder.get('pid', 'unknown')} "
            f"({holder.get('op', 'unknown')}) since {holder.get('start', 'unknown')})")
    return LauncherBusy(
        f"launcher busy: held by pid {holder.get('pid', 'unknown')} "
        f"({holder.get('op', 'unknown')}) since {holder.get('start', 'unknown')}; retry in ~60s")


@contextmanager
def lock(c, name, wait_seconds=None, *, operation=None, display_name=None, track_holder=True,
         existing=False):
    path = directory(c) / (name + '.lock')
    file = (os.fdopen(open_private_regular(path, os.O_RDWR), 'rb+') if existing
            else path.open('a'))
    with file as f:
        if wait_seconds is None:
            wait_seconds = 15 if name.startswith(('threads-', 'thread-wait-')) else 0
        if name == 'launcher':
            wait_seconds = min(wait_seconds, 15)
        elif name == 'launch-publication':
            wait_seconds = min(wait_seconds, 5)
        elif name.startswith(('threads-', 'thread-wait-', 'slot-')):
            wait_seconds = min(wait_seconds, 15)
        deadline = time.monotonic() + wait_seconds if wait_seconds > 0 else None
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as e:
                if deadline is None:
                    raise _busy(c, name, display_name, track_holder=track_holder) from e
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _busy(c, name, display_name, track_holder=track_holder) from e
                time.sleep(min(0.1, remaining))
        if not track_holder:
            yield
            return
        write(c, name + '-holder', {
            'pid': os.getpid(), 'op': operation or name,
            'start': datetime.now(timezone.utc).isoformat()})
        try:
            yield
        finally:
            (directory(c) / (name + '-holder.json')).unlink(missing_ok=True)
