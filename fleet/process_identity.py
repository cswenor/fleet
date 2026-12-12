"""Kernel executable-link recognition; callers must prove process ownership separately."""
from pathlib import Path
import re


_OMP_BACKUP = re.compile(r'omp\.[0-9]+\.[0-9]+\.[0-9]+\.bak \(deleted\)')


def omp_executable(executable, argv0, *, exact_recorded_argv=False):
    """Recognize stock OMP and its updater backup, including a proven launch alias."""
    name = Path(executable).name
    return (name.removesuffix(' (deleted)') == 'omp' or
            bool(_OMP_BACKUP.fullmatch(name) and
                 (exact_recorded_argv or Path(argv0).name == 'omp')))
