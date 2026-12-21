"""Local Orca and Linux vacancy evidence for a vanished disposable session."""
import os
from pathlib import Path

from .commands import orca


PROC = Path('/proc')
SOURCE = 'vanished_session_local_roster_and_proc'


def _rows(c, resource, field):
    report = orca(c, resource, 'list', '--environment', 'local', '--limit', '1000')
    rows = report.get(field)
    if (not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows)
            or report.get('errors') or report.get('truncated') is not False
            or type(report.get('totalCount')) is not int or report['totalCount'] != len(rows)
            or report.get('hostScope') != {'hostIds': ['local'], 'omittedHostIds': []}):
        raise ValueError(f'vanished-session retirement requires a complete local Orca {resource} roster')
    return rows


def _local_roster(c, slot, lane):
    trees = {}
    matches = []
    for row in _rows(c, 'worktree', 'worktrees'):
        tree, path = row.get('id'), row.get('path')
        if (not isinstance(tree, str) or not tree or tree in trees or row.get('hostId') != 'local'
                or not isinstance(path, str) or not Path(path).is_absolute()):
            raise ValueError('unknown worktree identity or path in the local Orca roster')
        trees[tree] = Path(path).resolve()
        if trees[tree] == Path(slot):
            matches.append(row)
    if (len(matches) != 1 or matches[0]['id'] != lane.request['worktree']
            or matches[0].get('repoId') != c['orca_repo_id'] or matches[0].get('isArchived') is not False):
        raise ValueError('vanished-session retirement requires the exact recorded local Orca worktree')
    for row in _rows(c, 'terminal', 'terminals'):
        tree, path = row.get('worktreeId'), row.get('worktreePath')
        if (not all(isinstance(row.get(key), str) and row[key] for key in ('handle', 'incarnationId'))
                or row.get('executionHostId') != 'local'
                or not all(key in row and (row[key] is None or isinstance(row[key], str) and row[key])
                           for key in ('worktreeId', 'worktreePath'))
                or (path is not None and not Path(path).is_absolute())
                or (path is None and tree is not None and tree not in trees)):
            raise ValueError('unknown terminal identity or worktree membership in the local Orca roster')
        if (tree == lane.request['worktree'] or row['handle'] == lane.terminal
                or row['incarnationId'] == lane.incarnation or trees.get(tree) == Path(slot)
                or (path is not None and Path(path).resolve() == Path(slot))):
            raise ValueError('recorded pane or another pane in the lane is still present in Orca')


def _require_visible_proc():
    mounts = (PROC / 'self/mountinfo').read_text().splitlines()
    proc_mounts = [line.split() for line in mounts if line.split()[4] == '/proc']
    if len(proc_mounts) != 1 or (PROC / 'self').readlink().name != str(os.getpid()):
        raise ValueError('complete local /proc mount is not visible')
    mount = proc_mounts[0]
    fs, _, options = mount[mount.index('-') + 1:]
    if fs != 'proc' or mount[3] != '/' or any(
            option.startswith(('hidepid=', 'subset=')) and option not in ('hidepid=0', 'hidepid=off')
            for option in options.split(',')):
        raise ValueError('local /proc visibility is restricted by its mount options')


def _no_process_or_open_journal(lane):
    _require_visible_proc()
    directory = Path(lane.request['journal_dir'])
    uid = os.getuid()
    if (not directory.is_absolute() or directory.resolve(strict=True) != directory
            or not directory.is_dir() or directory.stat().st_uid != uid):
        raise ValueError('recorded journal directory is not a canonical directory owned by the local Orca user')
    markers = tuple(os.fsencode(value) for value in (str(directory), lane.session_id, lane.terminal, lane.incarnation))
    launch_id = os.fsencode(lane.launch_id)
    for proc in PROC.iterdir():
        if not proc.name.isdecimal():
            continue
        field = 'status'
        try:
            status = dict(line.split(':', 1) for line in (proc / field).read_text().splitlines() if ':' in line)
            uids = status['Uid'].split()
            if len(uids) != 4 or not all(value.isdecimal() for value in uids):
                raise ValueError(f'local /proc/{proc.name}/status has unknown credentials')
            if str(uid) not in uids:
                continue
            if status['State'].split()[0] in ('Z', 'X'):
                # Linux may keep a dead thread-group leader in /proc while
                # surviving threads still hold files not visible via leader/fd.
                if status.get('Threads', '').strip() != '1':
                    raise ValueError(f'local /proc/{proc.name}/fd is not visible for a dead leader '
                                     'without proof that no sibling threads remain')
                continue
            for field in ('cmdline', 'environ'):
                data = (proc / field).read_bytes()
                if any(marker in data for marker in markers):
                    raise ValueError(f'a live launch process is visible at /proc/{proc.name}/{field}')
                if field == 'cmdline' and launch_id in data:
                    # Main's --launch ID selects the journal; it is not an OMP identity.
                    args = data.split(b'\0')
                    if any(arg == launch_id and (i == 0 or args[i - 1] != b'--launch')
                           for i, arg in enumerate(args)):
                        raise ValueError(f'a live launch process is visible at /proc/{proc.name}/{field}')
            field = 'fd'
            for fd in (proc / field).iterdir():
                try:
                    opened = fd.readlink()
                except FileNotFoundError:
                    continue  # That descriptor closed after enumeration.
                path = Path(str(opened).removesuffix(' (deleted)'))
                if path.is_absolute() and path.is_relative_to(directory):
                    raise ValueError(f'launch journal is open at /proc/{proc.name}/fd')
        except (FileNotFoundError, ProcessLookupError) as exc:
            if not proc.exists():
                continue
            raise ValueError(f'local /proc/{proc.name}/{field} is not visible') from exc
        except (OSError, KeyError, IndexError) as exc:
            raise ValueError(f'local /proc/{proc.name}/{field} is not visible') from exc


def require(c, slot, lane):
    _local_roster(c, slot, lane)
    try:
        _no_process_or_open_journal(lane)
    except OSError as exc:
        raise ValueError('local /proc or the recorded launch journal directory is not visible') from exc
    return {'source': SOURCE, 'worktree': lane.request['worktree']}
