"""Private startup evidence for choosing a matching Fleet runbook and code."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from . import state

NAME = 'deployment'
PROC = Path('/proc')


def _process(pid):
    fields = (PROC / str(pid) / 'stat').read_bytes().rsplit(b')', 1)[1].split()
    if fields[0] in (b'Z', b'X'):
        raise ValueError('supervisor is no longer running')
    return {'pid': pid, 'start_ticks': int(fields[19]),
            'boot_id': (PROC / 'sys/kernel/random/boot_id').read_text().strip()}


def _source(checkout):
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}

    def git(*args):
        return subprocess.check_output(['git', '--no-optional-locks', '-C', checkout, *args],
                                       env=env, stderr=subprocess.DEVNULL, timeout=5).rstrip(b'\n')

    if Path(os.fsdecode(git('rev-parse', '--show-toplevel'))).resolve() != checkout:
        raise ValueError('Fleet package is not installed from a source checkout')
    commit = git('rev-parse', '--verify', 'HEAD').decode('ascii')
    git('ls-files', '--error-unmatch', 'fleet/deployment.py')
    if (git('config', '--type=bool', '--default=false', '--get', 'core.ignoreStat') == b'true'
            or re.search(rb'(?:^|\x00)[a-zS] ', git('ls-files', '-v', '-z'))):
        raise ValueError('Fleet checkout index can hide tracked changes')
    dirty = bool(git('status', '--porcelain', '--untracked-files=normal'))
    if git('rev-parse', '--verify', 'HEAD').decode('ascii') != commit:
        raise ValueError('Fleet checkout changed during verification')
    return {'commit': commit, 'dirty': dirty}


def _location():
    return {'interpreter': os.path.abspath(sys.executable),
            'package': str(Path(__file__).resolve().parent)}


def record(c):
    pid = os.getpid()
    evidence = {'pid': pid, **_location()}
    try:
        evidence.update(_process(pid))
    except (OSError, ValueError, IndexError):
        # Other platforms can still supervise without Linux process identity.
        pass
    try:
        evidence.update(_source(Path(evidence['package']).parent))
    except (OSError, ValueError, subprocess.SubprocessError):
        # A package-only or unverifiable source install can still supervise.
        pass
    state.write(c, NAME, evidence)


def verified_checkout(directory, pid):
    with os.fdopen(state.open_private_regular(directory / f'{NAME}.json', os.O_RDONLY)) as stream:
        evidence = json.load(stream)
    if not isinstance(evidence, dict) or pid <= 0 or evidence.get('pid') != pid:
        raise ValueError('deployment record does not match the supervisor PID')
    identity = _process(pid)
    if not identity['boot_id'] or any(evidence.get(key) != value for key, value in identity.items()):
        raise ValueError('deployment record does not match the running supervisor')
    location = _location()
    if any(evidence.get(key) != value for key, value in location.items()):
        raise ValueError('use the recorded Fleet interpreter and package')
    checkout = Path(location['package']).parent
    source = _source(checkout)
    if evidence.get('dirty') is not False or source['dirty'] or evidence.get('commit') != source['commit']:
        raise ValueError('checkout is dirty or does not match the deployed commit')
    if _process(pid) != identity:
        raise ValueError('supervisor changed during verification')
    return checkout


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('state_directory', type=Path)
    parser.add_argument('main_pid', type=int)
    args = parser.parse_args()
    try:
        checkout = verified_checkout(args.state_directory, args.main_pid)
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        parser.exit(1, 'Cannot verify the deployed Fleet checkout; stop and ask Fleet Main.\n')
    print(checkout)


if __name__ == '__main__':
    main()
