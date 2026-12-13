"""Fail-closed process observation for Main's disposable vacancy override."""
import os
from pathlib import Path
import shlex

from .restart import _process_exited


_PROC = Path('/proc')
# Linux include/linux/proc_ns.h reserves PROC_PID_INIT_INO for init_pid_ns.
_HOST_PID_NAMESPACE = 'pid:[4026531836]'
# Linux include/linux/sched.h; kernel threads do not run the userspace launch.
_PF_KTHREAD = 0x00200000


def _require_host_proc(proc):
    if (os.readlink(proc / 'self/ns/pid') != _HOST_PID_NAMESPACE
            or os.readlink(proc / 'self') != str(os.getpid())):
        raise ValueError('operator vacancy requires procfs in the host PID namespace')
    mounts = []
    for line in (proc / 'self/mountinfo').read_text(errors='surrogateescape').splitlines():
        left, _, right = line.partition(' - ')
        fields = left.split()
        if len(fields) < 6:
            raise ValueError('operator vacancy: malformed procfs mount information')
        mountpoint = fields[4]
        if mountpoint == str(proc):
            mounts.append((fields, right.split()))
        elif mountpoint.startswith(str(proc) + '/') and mountpoint[len(str(proc)) + 1:].split('/')[0].isdecimal():
            raise ValueError('operator vacancy: a PID subtree of procfs is overmounted')
    if len(mounts) != 1:
        raise ValueError('operator vacancy requires one unambiguous procfs mount')
    fields, filesystem = mounts[0]
    if fields[3] != '/' or len(filesystem) != 3 or filesystem[0] != 'proc':
        raise ValueError('operator vacancy requires the full procfs root mount')
    options = fields[5].split(',') + filesystem[2].split(',')
    if any(option.partition('=')[0] in ('hidepid', 'subset') for option in options):
        raise ValueError('operator vacancy requires procfs without hidepid or subset')
    return fields[0], fields[2]  # Mount and device IDs from mountinfo.


def _require_classified_empty_argv(process_dir):
    # cmdline is also empty during exec, so only exclude a kernel thread or
    # a dead process with no surviving threads. comm may contain ')' or spaces.
    _, sep, tail = (process_dir / 'stat').read_bytes().rpartition(b') ')
    fields = tail.split(None, 18)
    if not sep or len(fields) < 18 or not fields[6].isdigit() or not fields[17].isdigit():
        raise ValueError('operator vacancy: malformed procfs process state')
    if int(fields[6]) & _PF_KTHREAD or (fields[0] in (b'Z', b'X') and fields[17] == b'1'):
        return
    raise ValueError(f'operator vacancy withheld: PID {process_dir.name} has no readable command line')


def require_no_process(lane):
    """Return the boot witnessed by an unrestricted scan or refuse vacancy."""
    try:
        mount = _require_host_proc(_PROC)
        boot_id = (_PROC / 'sys/kernel/random/boot_id').read_text().strip()
        if not boot_id:
            raise ValueError('operator vacancy: boot identity unavailable')
        process = (lane.intent or {}).get('process')
        if process and process.get('boot_id') == boot_id and not _process_exited(process):
            raise ValueError('operator vacancy withheld: intent-bound OMP process is still present')
        session = os.fsencode(lane.session_id)
        # The stock create shell embeds the invocation in one -c argument. The
        # exec bootstrap and OMP carry the session ID as a separate argument.
        embedded = os.fsencode(' --session-id ' + shlex.quote(lane.session_id) + ' ')
        with os.scandir(_PROC) as entries:
            for entry in entries:
                if not entry.name.isdecimal():
                    continue
                try:
                    process_dir = Path(entry.path)
                    cmdline = (process_dir / 'cmdline').read_bytes()
                    if not cmdline:
                        _require_classified_empty_argv(process_dir)
                        continue
                except (FileNotFoundError, ProcessLookupError):
                    continue  # Exited before procfs observation completed.
                argv = cmdline.split(b'\0')
                if session in argv or any(embedded in arg for arg in argv):
                    raise ValueError('operator vacancy withheld: live process names the exact session')
        # A remount can hide PIDs from enumeration without a read error.
        if _require_host_proc(_PROC) != mount:
            raise ValueError('operator vacancy withheld: procfs mount changed during the scan')
        return boot_id
    except OSError as exc:
        raise ValueError('operator vacancy: procfs visibility unavailable') from exc
