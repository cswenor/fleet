"""Local critical-path PR designations scoped to a GitHub.com repository."""
import os
import stat
from . import github, github_api, snapshot, state
from .commands import CommandError, gh


_STATE = 'critical-path'


def listed_prs(c, repo_id):
    if repo_id is None:
        return set()
    path = state.directory(c) / f'{_STATE}.json'
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return set()
    if not stat.S_ISREG(mode):
        raise OSError('critical-path.json must be a regular file')
    invalid = 'critical-path.json must contain a GitHub.com repo_id and a list of positive PR numbers'
    try:
        saved = state.read(c, _STATE, [])
    except (ValueError, RecursionError) as error:
        raise ValueError(invalid) from error
    if isinstance(saved, list):  # Legacy designations have no repository authority.
        saved_id, prs = None, saved
    elif (isinstance(saved, dict) and type(saved.get('repo_id')) is int
          and saved['repo_id'] > 0):
        saved_id, prs = saved['repo_id'], saved.get('prs')
    else:
        raise ValueError(invalid)
    if not isinstance(prs, list) or any(type(pr) is not int or pr < 1 for pr in prs):
        raise ValueError(invalid)
    return set(prs) if saved_id == repo_id else set()


def manage(c, action, pr):
    if os.environ.get('ORCA_TERMINAL_HANDLE') != c['coordinator']['terminal']:
        raise ValueError('critical-path requires the configured Main terminal identity')
    if action != 'list' and pr < 1:
        raise ValueError('critical-path PR number must be positive')
    with github_api.Session(c):
        repo_id = github.github_com_repo_id(gh(c, 'api', f'repos/{c["repo"]}'))
    if repo_id is None:
        raise CommandError('GitHub.com repository ID unavailable')
    observed, info = snapshot.shared(c, repo_id=repo_id)
    data = observed.get('github') if observed is not None else None
    if info['source'] != 'fresh' or not isinstance(data, dict) or data.get('repo_move_error'):
        raise CommandError('No fresh matching GitHub.com snapshot; restart or repair the project supervisor')
    if action == 'list':
        return sorted(listed_prs(c, repo_id))
    with state.lock(c, _STATE):
        try:
            prs = listed_prs(c, repo_id)
        except ValueError:
            prs = set()
        if action == 'add':
            prs.add(pr)
        else:
            prs.discard(pr)
        result = sorted(prs)
        state.write(c, _STATE, {'repo_id': repo_id, 'prs': result})
    return result
