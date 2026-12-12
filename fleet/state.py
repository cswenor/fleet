"""Private state and advisory single-writer locks on Linux user services."""
from contextlib import contextmanager
import fcntl
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time


def directory(c):
    path = Path(c['_state'])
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


class LauncherBusy(ValueError):
    """Lock contention is retryable, not an ownership/admission failure."""


def _startup_name(launch):
    slot = launch['worktree']['path']
    return 'launch-startup-' + hashlib.sha256(os.fsencode(slot)).hexdigest()


def record_launch_startup(c, launch, outcome):
    """The slot lease serializes writers; the accepted launch record is immutable."""
    write(c, _startup_name(launch), {'launch_id': launch['id'], 'startup': outcome})


def launch_startup(c, launch):
    startup = launch.get('startup')
    if startup == 'pending':
        observed = read(c, _startup_name(launch), {})
        if observed.get('launch_id') == launch['id']:
            return observed['startup']
    return startup


def unresolved_launch_attempt(attempt, canonical, reconciliations):
    """Return a pre-send reservation only while no exact receipt resolves it."""
    launch_id = attempt.get('launch_id')
    if not launch_id or attempt.get('stage') != 'launch-attempted' or canonical.get('id') == launch_id:
        return None
    slot = attempt['slot']
    reconciled = reconciliations.get(launch_id, {})
    if reconciled.get('slot') == slot and reconciled.get('launch_id') == launch_id:
        return None
    return {'id': launch_id, 'ref': attempt['ref'], 'worktree': attempt['worktree'],
            'terminal': attempt.get('terminal'), 'terminal_incarnation_id': attempt.get('terminal_incarnation_id')}


def last_launch_orphan(c, launches, last):
    """Keep the former write order's pointer-only receipt until it is resolved."""
    if not last:
        return None
    slot = last['worktree']['path']
    launch_id = last['id']
    canonical = launches.get(slot, {})
    if launch_id in (canonical.get('id'), canonical.get('superseded_last_launch_id')):
        return None
    if launch_retired(last, read(c, 'retirements', {}).get(slot, {})):
        return None
    reconciled = read(c, 'reconciliations', {}).get(launch_id, {})
    if reconciled.get('slot') == slot and reconciled.get('launch_id') == launch_id:
        return None
    return last


def exact_ready_shell(inventory, slot, terminal, incarnation):
    return bool(incarnation) and any(
        b['path'] == slot and b['terminal'] == terminal and b.get('incarnation_id') == incarnation
        and b.get('connected') and b.get('shell_ready') for b in inventory.get('builders', ()))


def _same_retirement(retirement, launch_id, terminal, incarnation):
    return (bool(launch_id) and retirement.get('launch_id') == launch_id
            and retirement.get('terminal') == terminal
            and bool(incarnation) and retirement.get('terminal_incarnation_id') == incarnation)


def launch_retired(launch, retirement):
    return (retirement.get('stage') in ('shell-verified', 'launch-attempted', 'launched')
            and _same_retirement(retirement, launch.get('id'), launch['terminal'],
                                 launch.get('terminal_incarnation_id')))


def legacy_ready_shell(inventory, slot, launch_id, terminal, incarnation, retirement):
    cleanup_pending = (retirement.get('stage') == 'shell-verified-with-residue'
                       and _same_retirement(retirement, launch_id, terminal, incarnation)
                       and retirement.get('residue_cleanup', {}).get('stage') == 'input-attempted')
    return not cleanup_pending and exact_ready_shell(inventory, slot, terminal, incarnation)


def slot_lock(c, slot, wait_seconds=0, *, operation='slot terminal lease', cleanup_failed=None):
    """Terminal-mutation lease; interactive callers may wait, supervisors never do."""
    return lock(c, 'slot-' + hashlib.sha256(os.fsencode(slot)).hexdigest(),
                wait_seconds=wait_seconds, operation=operation, display_name=f'slot {slot}',
                cleanup_failed=cleanup_failed)


def launch_authority_name(slot):
    return 'launch-authority-' + hashlib.sha256(os.fsencode(slot)).hexdigest()


def require_launch_authority(c, slot, expected, *, operation):
    """Check current ownership under the caller's held launcher lock."""
    # The launcher lock excludes new reservations. An in-flight launch must
    # either still have its reservation or already have published a new owner.
    with lock(c, launch_authority_name(slot), operation=operation):
        launch = read(c, 'launches', {}).get(slot, {})
        if launch != expected:
            raise ValueError(f'{operation} withheld: slot launch changed')
        preparation = read(c, 'launch-preparations', {}).get(slot, {})
        if unresolved_launch_attempt(preparation, launch, read(c, 'reconciliations', {})):
            raise ValueError(f'{operation} withheld: slot has unresolved launch input')


def _busy(c, name, display_name=None):
    if name not in ('launcher', 'launch-publication') and not name.startswith(
            ('threads-', 'thread-wait-', 'slot-', 'launch-authority-')):
        return ValueError(f'fleet {name} already running')
    holder = read(c, name + '-holder', {}) or {}
    if name.startswith('slot-'):
        return LauncherBusy(
            f"{display_name or name} busy: held by pid {holder.get('pid', 'unknown')} "
            f"({holder.get('op', 'unknown')}) since {holder.get('start', 'unknown')}; retry in ~60s")
    if name.startswith(('threads-', 'thread-wait-')):
        return LauncherBusy(
            f"thread busy: held by pid {holder.get('pid', 'unknown')} "
            f"({holder.get('op', 'unknown')}) since {holder.get('start', 'unknown')}; retry")
    if name == 'launch-publication' or name.startswith('launch-authority-'):
        return LauncherBusy(
            f"launch publishing; retry (held by pid {holder.get('pid', 'unknown')} "
            f"({holder.get('op', 'unknown')}) since {holder.get('start', 'unknown')})")
    return LauncherBusy(
        f"launcher busy: held by pid {holder.get('pid', 'unknown')} "
        f"({holder.get('op', 'unknown')}) since {holder.get('start', 'unknown')}; retry in ~60s")


@contextmanager
def lock(c, name, wait_seconds=None, *, operation=None, display_name=None, track_holder=True,
         cleanup_failed=None):
    with (directory(c) / (name + '.lock')).open('a') as f:
        if wait_seconds is None:
            wait_seconds = 15 if name.startswith(('threads-', 'thread-wait-')) else 0
        if name == 'launcher':
            wait_seconds = min(wait_seconds, 15)
        elif name == 'launch-publication' or name.startswith('launch-authority-'):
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
                    raise _busy(c, name, display_name) from e
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _busy(c, name, display_name) from e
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
            try:
                (directory(c) / (name + '-holder.json')).unlink(missing_ok=True)
            except OSError as error:
                if cleanup_failed is None:
                    raise
                cleanup_failed(name, error)
