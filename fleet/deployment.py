"""Capture local supervisor startup evidence without importing Fleet services."""
import os
from pathlib import Path
import subprocess
import sys


def _source(package):
    checkout = package.parent
    # The service working directory and inherited Git overrides may refer to a
    # different project. Only a source checkout containing this package counts.
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}

    def git(*args):
        return subprocess.run(['git', '--no-optional-locks', '-C', checkout, *args],
                              env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=5)

    unavailable = {'commit': None, 'dirty': None}
    try:
        root = git('rev-parse', '--show-toplevel')
        if (root.returncode or Path(os.fsdecode(root.stdout.rstrip(b'\n'))).resolve() != checkout
                or git('ls-files', '--error-unmatch', 'fleet/__init__.py').returncode):
            return {**unavailable, 'source_reason': 'Fleet package is not in a Git source checkout'}
        status = git('status', '--porcelain=v2', '--branch', '--untracked-files=normal')
        if not status.returncode:
            rows = status.stdout.splitlines()
            commit = next((row.removeprefix(b'# branch.oid ') for row in rows
                           if row.startswith(b'# branch.oid ')), b'(initial)')
            if commit != b'(initial)':
                return {'commit': commit.decode('ascii'),
                        'dirty': any(not row.startswith(b'# ') for row in rows)}
    except (OSError, subprocess.TimeoutExpired):
        pass
    return {**unavailable, 'source_reason': 'Git revision or worktree status unavailable'}


def capture():
    pid = os.getpid()
    package = Path(__file__).resolve().parent
    try:
        # The command name may contain spaces and closing parentheses. Field 22
        # (starttime) is field 19 after stripping fields 1 and 2.
        fields = Path(f'/proc/{pid}/stat').read_bytes().rsplit(b')', 1)[1].split()
        start_ticks = int(fields[19])
    except (OSError, IndexError, ValueError):
        start_ticks = None
    return {'pid': pid, 'start_ticks': start_ticks, 'interpreter': sys.executable,
            'package': str(package), **_source(package)}
