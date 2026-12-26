"""Explicit guarded fresh launches; reuse only a terminal at a verified shell prompt."""
from contextlib import contextmanager, nullcontext, ExitStack
from collections import deque
from itertools import chain
from pathlib import Path
import json
import os
import re
import shlex
import stat
import sys
import time
from uuid import uuid4
import yaml
from . import dispatcher, health, lanelog, legacy_pad, publication as publication_guard, snapshot, state
from .commands import CommandError, gh, git_has_promisor_remote, git_is_ancestor, orca, run
from .config import model_allowed
from .mailbox import terminal_send_with_receipt
from .service_env import (LOADER_ENV_KEYS, builder_environment, check_saved_resets, pin_executable,
                          require_descriptor_exec, require_session_id_support)


def resolve_model(c, ref, *, model=None, thinking=None, item=None):
    """Resolve one launch without changing project defaults or persisting a choice."""
    if (model is None) != (thinking is None):
        raise ValueError('--model and --thinking must be supplied together')
    item = dispatcher.pad(c, 'item', 'show', ref) if item is None else item
    if not isinstance(item, dict) or item.get('ref') != ref:
        raise ValueError('model selection: unreadable task')
    seen = set()
    plan = None
    for _ in range(21):
        current = item.get('ref')
        if not current or current in seen:
            raise ValueError('model selection: unreadable or cyclic task ancestry')
        seen.add(current)
        if current.startswith('PLAN-'):
            plan = current
            break
        parent = item.get('parent_ref')
        if not parent:
            raise ValueError('model selection: task ancestry has no PLAN')
        item = dispatcher.pad(c, 'item', 'show', parent)
        if not isinstance(item, dict) or item.get('ref') != parent:
            raise ValueError('model selection: unreadable task ancestry')
    if plan is None:
        raise ValueError('model selection: task ancestry exceeds 20 parent links')
    builder = c['builder']
    mapped = builder.get('plan_models', {}).get(plan)
    source = 'default'
    selected = {key: builder[key] for key in ('model', 'resolved_model', 'thinking')}
    if mapped is not None:
        selected = {'model': mapped['model'], 'resolved_model': mapped['model'],
                    'thinking': mapped['thinking']}
        source = 'plan:' + plan
    if model is not None:
        selected = {'model': model, 'resolved_model': model, 'thinking': thinking}
        source = 'override'
    if source != 'default' and not model_allowed(builder, selected['resolved_model'], selected['thinking']):
        raise ValueError('model selection: model/thinking pair is not allowed by builder.allowed_models')
    description = f"model {selected['resolved_model']} {selected['thinking']} ({source})"
    selection = {**selected, 'model_source': source, 'plan_ref': plan,
                 'model_description': description}
    return {**c, 'builder': {**builder, **selected},
            'quota': {**c['quota'], 'provider': selected['resolved_model'].split('/')[0]},
            '_model_selection': selection}


@contextmanager
def _preparation_receipt(c, ref):
    """Keep preparation failures distinct from receipts that may own a session."""
    preparation = {}
    try:
        yield preparation
    except Exception as exc:
        if not preparation:
            raise
        attempted = preparation.get('stage') in ('launch-attempted', 'launched')
        guidance = ('inspect launch and terminal receipts; do not retry blindly' if attempted else
                    'no builder input sent; inspect prepared slot and hooks, then retry fleet launch '
                    'for this ref and slot after admission recovers')
        preparation['safe_state'] = 'inspect-session' if attempted else 'no-builder-input-sent'
        preparation.update(at=time.time(), ref=ref, failure=type(exc).__name__,
                           failure_reason=snapshot._collection_reason(exc), retry_guidance=guidance)
        for key in ('command', 'stderr'):
            detail = getattr(exc, key, None)
            if detail:
                preparation[key] = detail
        preparations = state.read(c, 'launch-preparations', {})
        preparations[preparation['slot']] = preparation
        state.write(c, 'launch-preparations', preparations)
        message = f"{preparation['failure_reason']}; {guidance} (launch-preparations receipt)"
        for key in ('command', 'stderr'):
            if key in preparation:
                message += f"; {key}: {preparation[key]}"
        if isinstance(exc, ValueError):
            raise ValueError(message) from exc
        if isinstance(exc, CommandError):
            error = CommandError(message, code=exc.code)
            for key in ('command', 'stderr'):
                if key in preparation:
                    setattr(error, key, preparation[key])
            raise error from exc
        exc.add_note(guidance + ' (launch-preparations receipt)')
        raise


def _untracked_paths(slot, *, env=None):
    paths = run(['git', 'ls-files', '--others', '--exclude-standard', '-z'], slot, text=False, env=env)
    return paths.split(b'\0')[:-1]


def _untracked(slot, *, env=None):
    paths = _untracked_paths(slot, env=env)
    return [os.fsdecode(path) for path in paths[:50]], len(paths)


def _rules_after_checkout(c, slot, destination, *, env=None):
    """Resolve the rules file against the target tree plus preserved user files."""
    root = Path(slot).resolve()
    path = root / c['builder']['rules_file']

    def entry(tree, relative):
        data = run(['git', 'ls-tree', '-z', tree, '--', str(relative)], slot, text=False, env=env)
        return data.split(b'\t', 1)[0].split() if data else None

    pending = deque(path.parts[1:])
    current = Path(path.anchor)
    links = 0
    while pending:
        part = pending.popleft()
        if part == '..':
            current = current.parent
            continue
        candidate = current / part
        try:
            relative = candidate.relative_to(root)
        except ValueError:
            relative = None
        target = entry(destination, relative) if relative and relative.parts else None
        link = None
        if target:
            mode, kind, oid = target
            if mode == b'120000':
                link = os.fsdecode(run(['git', 'cat-file', 'blob', oid.decode('ascii')],
                                       slot, text=False, env=env))
            directory, regular = kind == b'tree', kind == b'blob'
        else:
            old = entry('HEAD', relative) if relative and relative.parts else None
            if old and old[1] != b'tree':
                break  # A removed tracked file/symlink does not survive checkout.
            if candidate.is_symlink():
                link = os.readlink(candidate)
            directory, regular = candidate.is_dir(), candidate.is_file()
            if old and directory:
                directory = bool(run(['git', 'ls-files', '--others', '--directory', '-z',
                                      '--', str(relative)], slot, text=False, env=env))
        if link is not None:
            links += 1
            if links > 40:
                break
            target_path = Path(link)
            if target_path.is_absolute():
                current = Path(target_path.anchor)
                parts = target_path.parts[1:]
            else:
                parts = target_path.parts
            pending.extendleft(reversed(parts))
            continue
        if not pending:
            if regular:
                return
            break
        if not directory:
            break
        current = candidate
    raise ValueError('configured project rules_file would be absent after checkout')


def _tracked(slot):
    paths = set()
    for args in ([], ['--cached']):
        data = run(['git', 'diff', *args, '--name-only', '-z'], slot, text=False)
        paths.update(os.fsdecode(path) for path in data.split(b'\0') if path)
    return sorted(paths)


def _file_id(info):
    return info.st_dev, info.st_ino


def _checkout_entries_on_disk(slot, entries):
    """Probe tree paths without following directory symlinks."""
    parents = {b'': _file_id(os.lstat(slot))}
    # ls-tree lists each tree before its children. Only descend on disk
    # through actual directories, never a symlink in place of a target tree.
    for entry in entries.split(b'\0'):
        if not entry:
            continue
        metadata, path = entry.split(b'\t', 1)
        parent = path.rpartition(b'/')[0]
        if parent not in parents:
            continue
        try:
            info = os.lstat(os.path.join(slot, path))
        except FileNotFoundError:
            continue
        mode = metadata.split(b' ', 1)[0]
        if mode == b'040000' and stat.S_ISDIR(info.st_mode):
            parents[path] = _file_id(info)
        yield path, mode, info, parents[parent]


def _next_piece_target_conflicts(slot, entries, tracked):
    leaves, collapsed = set(), set()
    for path, mode, info, parent in _checkout_entries_on_disk(slot, entries):
        if path in tracked:
            continue  # Clean tracked leaves are not user-path collisions.
        if not stat.S_ISDIR(info.st_mode):
            # A different spelling may name this same entry. Same-directory
            # hard links can conservatively cause a refusal, never a pass.
            leaves.add((parent, _file_id(info)))
        elif mode != b'040000':
            collapsed.add(_file_id(info))
    return leaves, collapsed


def _check_occupied_gitlinks(slot, tree):
    if not re.search(rb'(?:^|\x00)160000 ', tree):
        return
    for path, mode, info, _ in _checkout_entries_on_disk(slot, tree):
        if mode != b'160000':
            continue
        if stat.S_ISDIR(info.st_mode):
            with os.scandir(os.path.join(slot, path)) as children:
                if next(children, None) is None:
                    continue
        raise ValueError(f'task branch checkout withheld: occupied submodule path '
                         f'{os.fsdecode(path)!r}; move it aside and retry')


def _collapsed_collision(slot, path, is_tracked):
    """Find a nontracked entry below a directory Git would replace."""
    pending = [path]
    while pending:
        path = pending.pop()
        with os.scandir(os.path.join(slot, path)) as entries:
            empty = True
            for entry in entries:
                empty = False
                child = path + b'/' + entry.name
                if entry.is_dir(follow_symlinks=False):
                    pending.append(child)
                elif not is_tracked(child):
                    return child
            if empty:
                return path  # Empty directories have no Git tree entry to preserve.
    return None


def _check_task_checkout(slot, head, target):
    tracked = {entry.split(b'\t', 1)[1]: entry[:6] for entry in head.split(b'\0')
               if entry and not entry.startswith(b'040000 ')}
    tracked_ids = None

    def is_tracked(path, info=None, parent=None):
        nonlocal tracked_ids
        if path in tracked:
            return True
        if tracked_ids is None:
            tracked_ids = {(parent, _file_id(info))
                           for _, mode, info, parent in _checkout_entries_on_disk(slot, head)
                           if mode not in (b'040000', b'160000') and not stat.S_ISDIR(info.st_mode)}
        directory = os.path.join(slot, os.path.dirname(path))
        if info is None:
            info = os.lstat(os.path.join(slot, path))
            parent = _file_id(os.lstat(directory))
        if (parent, _file_id(info)) not in tracked_ids:
            return False
        # A case-insensitive spelling can resolve to the tracked directory entry.
        # An untracked hardlink in the same directory has the same inode but
        # occupies a second entry, so ambiguous matches are not exempt.
        with os.scandir(directory) as entries:
            matches = (entry for entry in entries if entry.inode() == info.st_ino)
            return next(matches, None) is not None and next(matches, None) is None

    for path, mode, info, parent in _checkout_entries_on_disk(slot, target):
        if mode == b'160000' or tracked.get(path) == b'160000':
            continue  # Both trees' gitlink paths have already been checked for occupancy.
        if stat.S_ISDIR(info.st_mode):
            if mode == b'040000':
                continue  # Shared directory: inspect its target children individually.
            conflict = _collapsed_collision(slot, path, is_tracked)
        else:
            conflict = None if is_tracked(path, info, parent) else path
        if conflict is not None:
            raise ValueError('task branch checkout would overwrite ignored or untracked paths: '
                             f'{os.fsdecode(conflict)!r}; move conflicting paths aside and retry')


def _check_next_piece_worktree(slot, destination, *, check_collisions, env=None):
    reason = "next-piece branch preparation doesn't support submodules; reconcile manually"
    tracked = set()
    for tree in ('HEAD', destination):
        args = ['-r', '-t'] if check_collisions and tree != 'HEAD' else ['-r']
        entries = run(['git', 'ls-tree', *args, '-z', tree], slot, text=False, env=env)
        if re.search(rb'(?:^|\x00)160000 ', entries):
            raise ValueError(reason)
        if check_collisions and tree == 'HEAD':
            tracked.update(entry.split(b'\t', 1)[1] for entry in entries.split(b'\0') if entry)
    slot = os.fsencode(slot)
    leaves, collapsed = _next_piece_target_conflicts(slot, entries, tracked) if check_collisions else (set(), set())

    # A previous checkout can leave a populated submodule behind even when
    # neither tree has its gitlink. In the worktree it is a nested repository.
    def unreadable(exc):
        raise ValueError(f'{reason}: cannot inspect {exc.filename!r}') from exc

    collisions, blocked_dirs = [], set()
    for root, directories, files in os.walk(slot, onerror=unreadable):
        if root == slot:
            if b'.git' in directories:
                directories.remove(b'.git')
        elif b'.git' in directories or b'.git' in files:
            raise ValueError(reason)
        if not (leaves or collapsed) or len(collisions) == 50:
            continue

        root_id = _file_id(os.lstat(root))
        blocked = os.path.dirname(root) in blocked_dirs or root_id in collapsed
        relative = root[len(slot) + 1:]
        if blocked:
            if not directories and not files:
                # A switch can erase an empty directory and its metadata too.
                collisions.append(repr(os.fsdecode(relative)))
                continue
            blocked_dirs.add(root)
        elif not leaves:
            continue
        # Include ignored and special files (which ls-files can omit), and
        # symlinks to directories (which os.walk puts in the directory list).
        files.extend(name for name in directories if os.path.islink(os.path.join(root, name)))
        prefix = relative + b'/' if relative else b''
        for name in files:
            path = prefix + name
            if path in tracked:
                continue
            if blocked or (root_id, _file_id(os.lstat(os.path.join(root, name)))) in leaves:
                collisions.append(repr(os.fsdecode(path)))
                if len(collisions) == 50:
                    break
    if collisions:
        raise ValueError('next-piece checkout would overwrite ignored or untracked paths '
                         '(up to 50 shown): ' + ', '.join(collisions) +
                         '; move conflicting paths aside and retry')


def _check_launch_origin(c, slot, *, purpose='next-piece preparation', env=None):
    slug = re.escape(c['repo'].encode('utf-8'))
    canonical = re.compile(rb'(?:https://github\.com/|git@github\.com:)'
                           rb'(?i:' + slug + rb')(?:\.git)?')
    fetch = run(['git', 'remote', 'get-url', 'origin'], slot, text=False, env=env).removesuffix(b'\n')
    if not canonical.fullmatch(fetch):
        raise ValueError(f'{purpose} requires a canonical GitHub fetch URL for lane origin')
    push = run(['git', 'remote', 'get-url', '--push', '--all', 'origin'], slot,
               text=False, env=env).removesuffix(b'\n')
    if not canonical.fullmatch(push):
        raise ValueError(f'{purpose} requires one canonical GitHub push URL for lane origin')


def _ordinary_origin_heads(origin_git, branch):
    """Read live main and the exact task head, independent of fetch refspecs."""
    candidate, main = 'refs/heads/' + branch, 'refs/heads/main'
    reason = f'launch withheld: cannot verify exact origin heads for task branch {branch}'
    try:
        advertised = origin_git('ls-remote', '--refs', '--heads', 'origin', main, candidate,
                                require_silent_stderr=True)
    except CommandError as exc:
        raise ValueError(reason) from exc
    heads = {}
    for row in advertised.splitlines():
        oid, _, ref = row.partition('\t')
        if (ref not in (main, candidate) or ref in heads
                or not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', oid)):
            raise ValueError(reason)
        heads[ref] = oid
    if main not in heads:
        raise ValueError(reason)
    return heads[main], heads.get(candidate)


def _require_unused_task_tip(branch, commit, main):
    if commit != main:
        raise ValueError(f'launch withheld: existing task branch {branch} is not at live origin main; '
                         'ordinary launch cannot adopt existing work')


def _require_github_main(c, repo_id, destination):
    owner, name = c['repo'].split('/', 1)
    query = ('query($owner: String!, $name: String!) {'
             ' repository(owner: $owner, name: $name, followRenames: false) {'
             ' databaseId ref(qualifiedName: "refs/heads/main") { prefix name target { oid } } } }')
    result = gh(c, 'api', 'graphql', '--hostname', 'github.com', '-f', f'query={query}',
                '-f', f'owner={owner}', '-f', f'name={name}')
    remote = (result.get('data') or {}).get('repository') if not result.get('errors') else None
    if not remote or remote.get('databaseId') != repo_id:
        raise ValueError('next-piece preparation requires the GitHub repository ID from the merged PR')
    ref = remote.get('ref')
    if (not ref or ref.get('prefix') != 'refs/heads/' or ref.get('name') != 'main'
            or (ref.get('target') or {}).get('oid') != destination):
        raise ValueError('next-piece fetched main does not match the configured GitHub repository main; '
                         'check lane origin and retry')


def _prepare_next_piece(c, slot, current, previous, branch, candidates, *, dry_run,
                        retired_pr_head=None, external_piece=False):
    overrides = [key for key in run(['git', 'rev-parse', '--local-env-vars'], slot).split()
                 if key in os.environ]
    if overrides:
        raise ValueError('next-piece preparation refuses Git environment overrides: ' + ', '.join(overrides))
    worktree = run(['git', 'rev-parse', '--show-toplevel'], slot).removesuffix('\n')
    if Path(worktree).resolve() != Path(slot).resolve():
        raise ValueError('next-piece Git worktree is not the configured lane')
    repo_id = candidates[0].get('main_repo_id')
    if (type(repo_id) is not int or repo_id < 1
            or (not external_piece and any(not proof.get('main_merge') or proof.get('main_repo_id') != repo_id
                                          for proof in candidates))):
        raise ValueError('launch withheld: next-piece plan lacks a main merge commit or a common repository ID')
    _check_launch_origin(c, slot)
    replacements = run(['git', 'for-each-ref', '--count=1', '--format=%(refname)', 'refs/replace/'], slot)
    grafts = run(['git', 'rev-parse', '--git-path', 'info/grafts'], slot).rstrip('\n')
    if replacements or os.path.lexists(os.path.join(slot, grafts)):
        raise ValueError('next-piece branch preparation does not support Git replace refs or grafts; reconcile manually')
    multiple = len(candidates) > 1
    if multiple and git_has_promisor_remote(slot):
        raise ValueError('next-piece selection across multiple merges requires a non-partial Git clone')
    # Log mode serializes one slot at a time; do not share a read/modify/write
    # map across independent log-mode launches.
    pins_name = (state.slot_key(slot) + '-piece-branch' if c.get('lane_log') == 'log'
                 else 'piece-branches')
    pins = state.read(c, pins_name, {})
    pin = pins.get(slot, {})
    destination = (pin['base'] if not dry_run and pin.get('launch_id') == previous['id']
                   and pin.get('branch') == branch else None)
    ref = 'refs/heads/' + branch
    existing = run(['git', 'for-each-ref', '--format=%(refname) %(objectname)', ref], slot).strip()
    if existing and (not destination or existing != f'{ref} {destination}'):
        raise ValueError(f'launch withheld: next-piece branch already exists outside its pinned base: {branch}')
    if not existing and run(['git', 'ls-remote', '--heads', 'origin', ref], slot).strip():
        raise ValueError(f'launch withheld: next-piece branch already exists on origin: {branch}')
    if not destination:
        # A narrow fetch refspec can leave origin/main stale. FETCH_HEAD can
        # belong to a concurrent fetch in the same checkout.
        temporary = 'refs/fleet/next-piece/' + str(uuid4())
        run(['git', 'fetch', '--no-tags', '--no-recurse-submodules', '--no-write-fetch-head', '--refmap=',
             'origin', 'refs/heads/main:' + temporary], slot)
        try:
            destination = run(['git', 'rev-parse', '--verify', temporary + '^{commit}'], slot).strip()
        finally:
            run(['git', 'update-ref', '-d', temporary], slot)
        _require_github_main(c, repo_id, destination)
    unreachable = 'launch withheld: next-piece merge commit is not reachable from fetched main'
    if multiple:
        allow_fallback = run(['git', 'rev-parse', '--is-shallow-repository'], slot).strip() == 'false'
        for proof in candidates:
            if git_is_ancestor(proof['main_merge'], destination, slot):
                break
            if not allow_fallback:
                raise ValueError('next-piece fallback requires non-shallow Git history; deepen the lane and retry')
        else:
            raise ValueError(unreachable)
    elif not external_piece:
        proof = candidates[0]
        try:
            run(['git', 'merge-base', '--is-ancestor', proof['main_merge'], destination],
                slot, require_silent_stderr=True)
        except CommandError as exc:
            raise ValueError(unreachable) from exc
    if retired_pr_head is not None or external_piece:
        # External publication does not prove that the configured lane's commits were published.
        outgoing = run(['git', 'rev-parse', 'HEAD'], slot).strip()
        if outgoing != retired_pr_head and not git_is_ancestor(outgoing, destination, slot):
            raise ValueError('launch withheld: current branch has unpushed work or is outside the verified main base')
    _check_next_piece_worktree(slot, destination, check_collisions=current != branch)
    if current != branch:
        run(['git', 'read-tree', '--no-recurse-submodules', '--dry-run', '-m', '-u', 'HEAD', destination], slot)
    if c.get('builder', {}).get('rules_file'):
        _rules_after_checkout(c, slot, destination)
    if dry_run:
        return proof
    if not existing:
        pins[slot] = {'launch_id': previous['id'], 'branch': branch, 'base': destination}
        state.write(c, pins_name, pins)
        fd = os.open(state.directory(c), os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        run(['git', 'switch', '--no-recurse-submodules', '--no-overwrite-ignore', '-c', branch, destination], slot)
    elif current != branch:
        run(['git', 'switch', '--no-recurse-submodules', '--no-overwrite-ignore', branch], slot)
    if current != branch and run(['git', 'status', '--porcelain', '--untracked-files=no'], slot).strip():
        raise ValueError('launch withheld: next-piece checkout left uncommitted tracked work')
    if (run(['git', 'symbolic-ref', 'HEAD'], slot).strip() != ref
            or run(['git', 'rev-parse', 'HEAD'], slot).strip() != destination):
        raise ValueError(f'launch withheld: next-piece checkout changed during preparation: {branch}')
    return destination


def _ordinary_git_env():
    return {key: value for key, value in os.environ.items()
            if not key.startswith('GIT_') and key != 'SSH_ASKPASS'}


def _require_clean_tracked(slot, env, *status_args):
    if run(['git', 'status', '--porcelain', '--untracked-files=no', *status_args], slot, env=env).strip():
        raise ValueError('launch withheld: slot has uncommitted tracked work')


def _require_ordinary_clean_tracked(slot, env, *, keep_uncommitted=False):
    if keep_uncommitted:
        return
    index = run(['git', 'ls-files', '-v', '--stage', '-z'], slot, env=env, text=False)
    if re.search(rb'(?:^|\x00)[a-zS] ', index):
        raise ValueError('launch withheld: cannot prove tracked cleanliness with assume-unchanged or skip-worktree files')
    # Check gitlinks here. Inspect populated submodules separately so their
    # own status honors neither hidden index flags nor nested ignore settings.
    _require_clean_tracked(slot, env, '--ignore-submodules=dirty')
    for entry in re.finditer(rb'(?:^|\x00)H 160000 [^\t]+\t([^\x00]+)', index):
        submodule = Path(slot) / os.fsdecode(entry[1])
        try:
            (submodule / '.git').lstat()
        except FileNotFoundError:
            continue  # Uninitialized submodule, with no checked-out commit.
        root = run(['git', 'rev-parse', '--show-toplevel'], submodule, env=env, text=False)
        if Path(os.fsdecode(root.removesuffix(b'\n'))).resolve() != submodule.resolve():
            raise ValueError(f'launch withheld: cannot verify submodule checkout {str(submodule)!r}')
        _require_ordinary_clean_tracked(submodule, env)


def _check_branch_git_context(slot, env, *, switching):
    local = run(['git', 'rev-parse', '--local-env-vars'], slot, env=env).split()
    overrides = sorted(key for key in (*local, 'GIT_CONFIG_GLOBAL', 'GIT_CONFIG_SYSTEM') if key in os.environ)
    if overrides:
        raise ValueError('branch preparation refuses Git environment overrides: ' + ', '.join(overrides))
    if switching:
        keys = run(['git', 'config', '--null', '--name-only', '--list'], slot, env=env, text=False)
        if b'core.worktree' in keys.split(b'\0'):
            raise ValueError('branch preparation refuses configured core.worktree; remove it from the lane Git context')
    _check_lane_git_paths(slot, env)


def _check_lane_git_paths(slot, env):
    def git_path(option):
        value = run(['git', 'rev-parse', option], slot, env=env, text=False)
        return Path(os.fsdecode(value.removesuffix(b'\n')))

    root = Path(slot).resolve()
    if git_path('--show-toplevel').resolve() != root:
        raise ValueError('branch preparation refuses Git worktree redirection: Git worktree is not the configured lane')
    marker = root / '.git'
    gitdir = git_path('--absolute-git-dir').resolve()
    if gitdir != marker:
        backlink = gitdir / 'gitdir'
        try:
            path = Path(os.fsdecode(backlink.read_bytes().removesuffix(b'\n')))
        except FileNotFoundError:
            raise ValueError('branch preparation refuses a redirected Git directory without a lane backlink') from None
        if (gitdir / path).resolve() != marker:
            raise ValueError('branch preparation refuses a redirected Git directory: backlink does not name this lane')


def _check_prepared_ordinary_checkout(slot, branch, *, keep_uncommitted):
    env = _ordinary_git_env()
    _check_lane_git_paths(slot, env)
    if run(['git', 'branch', '--show-current'], slot, env=env).removesuffix('\n') != branch:
        raise ValueError(f'launch withheld: prepared checkout no longer has expected branch {branch}')
    _require_ordinary_clean_tracked(slot, env, keep_uncommitted=keep_uncommitted)


def _clean_park_checkout(slot, branch):
    from .lane_threads import _clean_checkout
    _, head = _clean_checkout(slot, branch, operation='PARK resume',
                              dirty_error='launch withheld: slot has uncommitted tracked work')
    return head


def _prepare_branch(c, ref, item, slot, *, dry_run=False, keep_uncommitted=False,
                    next_piece_branch=None, next_piece_candidates=(), resume_park=None,
                    merged_piece=None, abandoned=None):
    """Return branch, inventory (selected proof on dry run), next-piece repo ID, and verified base."""
    env = _ordinary_git_env()
    if resume_park is not None:
        env['GIT_NO_REPLACE_OBJECTS'] = '1'

    def git(*args, **kwargs):
        return run(['git', *args], slot, env=env, **kwargs)

    def origin_git(*args, **kwargs):
        transport = {key: os.environ[key] for key in (
            'GIT_SSH_COMMAND', 'GIT_SSH', 'GIT_SSH_VARIANT',
            'GIT_ASKPASS', 'SSH_ASKPASS', 'GIT_TERMINAL_PROMPT',
        ) if key in os.environ}
        return run(['git', *args], slot, env=env | transport if transport else env, **kwargs)

    logged = c.get('lane_log') == 'log'

    def merged_prs(branch):
        # PR state also recognizes squash/rebase merges without guessing ancestry.
        return gh(c, 'pr', 'list', '--repo', c['repo'], '--state', 'merged',
                  '--head', branch, '--limit', '1', '--json', 'number,headRefOid' if logged else 'number')

    def check_origin_heads(branch, merged):
        main, published = _ordinary_origin_heads(origin_git, branch)
        if published is not None and (not merged or merged[0].get('headRefOid') != published):
            raise ValueError(f'launch withheld: task branch {branch} already exists on origin; '
                             'ordinary launch cannot adopt published work')
        return main

    if merged_piece is not None or resume_park is not None:
        # A clean index and pinned HEAD can coexist with an unfinished operation.
        for marker in ('MERGE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'rebase-merge',
                       'rebase-apply', 'BISECT_LOG', 'sequencer'):
            path = git('rev-parse', '--git-path', marker).removesuffix('\n')
            try:
                (Path(slot) / path).lstat()
            except FileNotFoundError:
                continue
            raise ValueError(f'launch withheld: Git operation in progress ({marker}); finish or abort it and retry')

    # An inherited Git override must not select the no-switch route for another checkout.
    raw_branch = git('branch', '--show-current').removesuffix('\n')
    current = raw_branch.strip()
    if not current:
        raise ValueError('launch withheld: slot has detached HEAD')
    previous = {} if logged else state.read(c, 'launches', {}).get(slot, {})
    same_ref = previous.get('ref') == ref
    if keep_uncommitted and not same_ref:
        raise ValueError('uncommitted work can only be kept for the current launch ref')
    if same_ref and not dry_run:
        # Launch admission already proved the old session no longer owns the
        # slot, including recovery through an exact Main reconciliation.
        retirement = state.read(c, 'retirements', {}).get(slot, {})
        if retirement.get('launch_id') == previous.get('id') and retirement.get('next_ref') == ref:
            next_piece_branch = retirement.get('next_piece_branch')
            next_piece_candidates = (retirement.get('completion', {}),)
            if next_piece_branch:
                resolution = state.read(c, 'reconciliations', {}).get(previous['id'], {})
                if (resolution.get('slot') == slot and resolution.get('launch_id') == previous['id']
                        and resolution.get('abandoned_fresh_plan', {}).get('branch') == next_piece_branch):
                    next_piece_branch = None
    if next_piece_branch:
        if not keep_uncommitted:
            _require_clean_tracked(slot, None)
        if previous['id'] in state.read(c, 'parks', {}):
            raise ValueError('stale fresh-piece plan plus PARK record; Main reconciles')
        for proof in next_piece_candidates:
            if 'pad_workspace' not in proof:
                raise ValueError('fresh-piece plan has no Pad identity; Main must reconcile --clear-fresh-plan')
            legacy_pad.check_primary(c, proof, item)
        selected = _prepare_next_piece(c, slot, current, previous, next_piece_branch,
                                       next_piece_candidates, dry_run=dry_run)
        # Published ignore rules determine what the fresh builder can see.
        return (next_piece_branch, selected if dry_run else _untracked(slot),
                next_piece_candidates[0]['main_repo_id'], None)
    # Task-thread readers trim branch output; refuse an identity they cannot recover.
    if raw_branch != current:
        raise ValueError('launch withheld: branch name contains surrounding whitespace')
    if merged_piece is not None:
        _check_branch_git_context(slot, env, switching=True)
        _require_ordinary_clean_tracked(slot, env)
        from .lane_completion import _continuation_merge
        external = 'pr_repo_id' in merged_piece
        proof = {'main_repo_id': merged_piece['repo_id']} if external else _continuation_merge(c, merged_piece)
        launch_id = merged_piece['launch_id']
        branch = f'{ref.lower()}-piece-{launch_id}'
        base = _prepare_next_piece(c, slot, current, {'id': launch_id}, branch, (proof,), dry_run=False,
                                   retired_pr_head=None if external else merged_piece['head_sha'],
                                   external_piece=external)
        return branch, _untracked(slot, env=env), proof['main_repo_id'], base
    if resume_park is not None:
        branch, head = resume_park['branch'], resume_park.get('parked_head')
        switching = current != branch
        _check_branch_git_context(slot, env, switching=switching)
        if head:
            current_head = _clean_park_checkout(slot, current)
        else:
            _require_ordinary_clean_tracked(slot, env)
            current_head = None
        if switching:
            if not head:
                raise ValueError(f'launch withheld: PARK has no recorded Fleet head; Main must verify the '
                                 f'parked checkout {branch} and restore it manually before retrying')
            local = 'refs/heads/' + branch
            records = git('for-each-ref', '--format=%(refname)%00%(objectname)%00%(worktreepath)', local)
            name, _, data = records.partition('\0')
            if name != local:
                raise ValueError(f'launch withheld: PARK branch {branch} does not exist locally')
            tip, _, owner = data.removesuffix('\n').partition('\0')
            if owner and Path(owner).resolve() != Path(slot).resolve():
                raise ValueError(f'launch withheld: PARK branch {branch} is checked out in another worktree')
        else:
            tip = current_head
        if head and tip != head:
            raise ValueError(f'launch withheld: PARK branch {branch} does not match recorded head {head}')
        if switching:
            _check_next_piece_worktree(slot, head, check_collisions=True, env=env)
            git('read-tree', '--no-recurse-submodules', '--dry-run', '-m', '-u', 'HEAD', head)
        if (switching or dry_run) and c.get('builder', {}).get('rules_file'):
            _rules_after_checkout(c, slot, head or 'HEAD', env=env)
        if dry_run:
            return branch, None, None, None
        if not switching:
            return branch, _untracked(slot, env=env), None, None
        paths = set(_untracked_paths(slot, env=env))
        git('switch', '--no-guess', '--no-recurse-submodules', '--no-overwrite-ignore', branch)
        # Ignore rules can hide a user's file on either side of the switch.
        paths.update(_untracked_paths(slot, env=env))
        return branch, ([os.fsdecode(path) for path in sorted(paths)[:50]], len(paths)), None, None
    if abandoned is None and (same_ref or re.match(re.escape(ref.lower()) + r'(?:-|$)', current.lower())):
        _check_branch_git_context(slot, env, switching=False)
        if same_ref:
            from .parking import completion
            parked = completion(c, ref, previous)
            if parked and (expected := parked['park']['branch']) != current:
                raise ValueError(f'launch withheld: PARK resume requires checked-out branch {expected}; '
                                 f'found {current}. Switch the lane back to {expected} and retry')
        _require_ordinary_clean_tracked(slot, env, keep_uncommitted=keep_uncommitted)
        origin_main = None
        if logged:
            _check_launch_origin(c, slot, purpose='ordinary launch', env=env)
            merged = merged_prs(current)
            origin_main = check_origin_heads(current, merged)
            if merged:
                raise ValueError(f'launch withheld: task branch {current} was already merged; '
                                 'use a fresh branch or recorded continuation')
            _require_unused_task_tip(current, git('rev-parse', 'HEAD').strip(), origin_main)
        if dry_run and c.get('builder', {}).get('rules_file'):
            if keep_uncommitted:
                if not (Path(slot) / c['builder']['rules_file']).is_file():
                    raise ValueError('configured project rules_file is absent in preserved worktree')
            else:
                _rules_after_checkout(c, slot, 'HEAD', env=env)
        return current, None if dry_run else _untracked(slot, env=env), None, origin_main
    _check_branch_git_context(slot, env, switching=True)
    disk = os.fsencode(slot)
    head_tree = git('ls-tree', '-r', '-t', '-z', '--full-tree', 'HEAD', text=False)
    _check_occupied_gitlinks(disk, head_tree)
    _require_ordinary_clean_tracked(slot, env)
    if logged:
        _check_launch_origin(c, slot, purpose='ordinary launch', env=env)
    origin_git('fetch', '--prune', 'origin')
    # Untracked user files are allowed, unless the target checkout would overwrite them.
    if git('rev-list', 'HEAD', '--not', '--remotes=origin').strip():
        # Squash/rebase publication may outlive the deleted origin task ref.
        head = git('rev-parse', 'HEAD').strip()
        published = gh(c, 'pr', 'list', '--repo', c['repo'], '--state', 'merged',
                       '--head', current, '--limit', '1', '--json', 'headRefOid')
        if not published or published[0].get('headRefOid') != head:
            raise ValueError('launch withheld: current branch has unpushed work')
    slug = re.sub(r'[^a-z0-9]+', '-', item['title'].lower()).strip('-')[:80].rstrip('-')
    base = (f'{ref.lower()}-after-{abandoned["launch_id"]}' if abandoned
            else ref.lower() + ('-' + slug if slug else ''))
    namespaces = ('refs/heads/',) if logged else ('refs/heads/', 'refs/remotes/origin/')
    refs = set(git('for-each-ref', '--format=%(refname)', *namespaces).splitlines())
    branch = base
    suffix = 1
    while True:
        local = 'refs/heads/' + branch
        remote = 'refs/remotes/origin/' + branch
        local_exists = local in refs
        merged = merged_prs(branch)
        origin_main = check_origin_heads(branch, merged) if logged else None
        if merged:
            suffix += 1
            branch = f'{base}-{suffix}'
            continue
        if local_exists:
            owner = git('for-each-ref', '--format=%(worktreepath)', local).strip()
            if owner and Path(owner).resolve() != Path(slot).resolve():
                raise ValueError('launch withheld: task branch is checked out in another worktree')
        elif not logged and remote in refs:
            raise ValueError(f'launch withheld: task branch {branch} exists only on origin; '
                             'check for local path collisions, then create the local tracking branch '
                             f'with git switch --no-overwrite-ignore -c {branch} --track {remote} and retry')
        destination = local if local_exists else 'refs/remotes/origin/main'
        if not local_exists:
            # Even a fully qualified name can match Git's fallback ref namespaces.
            reason = f'launch withheld: main tracking ref is missing or ambiguous: {destination}'
            try:
                resolved = git('-c', 'core.warnAmbiguousRefs=true', 'rev-parse',
                               '--verify', '--symbolic-full-name', destination,
                               require_silent_stderr=True).strip()
            except CommandError as exc:
                raise ValueError(reason) from exc
            if resolved != destination:
                raise ValueError(reason)
        if local_exists and not logged:
            if git('rev-list', local, '--not', '--remotes=origin').strip():
                raise ValueError('launch withheld: existing task branch has unpushed work')
            if remote in refs and git('rev-list', remote, '--not', local).strip():
                raise ValueError('launch withheld: existing task branch is behind or diverged from origin')
        # An overlapping launch in a linked lane can advance origin's tracking
        # refs. Inspect and check out the same commit, not a series of ref reads.
        commit = git('rev-parse', '--verify', destination + '^{commit}', require_silent_stderr=True).strip()
        if abandoned is not None and local_exists and commit != origin_main:
            # Admission can fail after checkout. Preserve the prepared branch
            # if main advanced before the next attempt.
            suffix += 1
            branch = f'{base}-{suffix}'
            continue
        if logged and (local_exists or abandoned is not None):
            _require_unused_task_tip(branch, commit, origin_main)
        target_tree = git('ls-tree', '-r', '-t', '-z', '--full-tree', commit, text=False)
        _check_occupied_gitlinks(disk, target_tree)
        _check_task_checkout(disk, head_tree, target_tree)
        git('read-tree', '--no-recurse-submodules', '--dry-run', '-m', '-u', 'HEAD', commit)
        if dry_run:
            if c.get('builder', {}).get('rules_file'):
                _rules_after_checkout(c, slot, commit, env=env)
            return branch, None, None, None
        # The new branch's ignore rules can hide files from the prompt inventory.
        inventory = _untracked(slot, env=env)
        switch = ('switch', '--no-recurse-submodules', '--no-overwrite-ignore')
        if local_exists:
            # Switch without resetting the existing branch.
            git(*switch, branch)
        else:
            git(*switch, '--no-track', '-c', branch, commit)
        if logged:
            # A checkout hook can leave a clean branch with a different tip or origin.
            if git('rev-parse', 'HEAD').strip() != commit:
                raise ValueError(f'launch withheld: task branch {branch} changed during checkout')
            _check_launch_origin(c, slot, purpose='ordinary launch', env=env)
        return branch, inventory, None, origin_main if commit == origin_main else None


def _imported_lane(c, log, path):
    folded = log.snapshot()
    if not folded.imported:
        raise ValueError(f'launch withheld: slot {path} has no committed lane import')
    if reason := lanelog._cutover_workspace_error(c, folded):
        raise ValueError(f'launch withheld: {path}: {reason}')
    return folded


def _lane_admission(c, ref, requested, *, selected=None, writer=None, resume_parked=False,
                    continue_merged=False):
    """Classify every configured lane; never count a missing or busy log as free."""
    folds = {}
    for path in c['builder']['slots']:
        if Path(path).resolve() != Path(path):
            raise ValueError(f'launch withheld: slot path is no longer canonical: {path}')
        try:
            if path == selected:
                folds[path] = _imported_lane(c, writer, path)
            else:
                with lanelog.locked(c, path, existing=True) as other:
                    folds[path] = _imported_lane(c, other, path)
        except state.SlotBusy:
            raise
        except (OSError, ValueError) as exc:
            if resume_parked:
                journal = state.slot_key(path) + '.jsonl'
                raise ValueError(f'launch withheld: cannot read PARK evidence from {journal}: {exc}') from exc
            if isinstance(exc, FileNotFoundError):
                raise ValueError(f'launch withheld: slot {path} has no complete lane import') from None
            raise
    if requested is not None and folds[requested].phase != 'FREE':
        raise ValueError(f'launch withheld: slot {requested} is {folds[requested].phase}')
    if any(f.phase in ('LEGACY_UNRESOLVED', 'LEGACY_INPUT_PENDING', 'DISPATCHING', 'RETIRING')
           for f in folds.values()):
        raise ValueError('launch withheld: a lane has unresolved ownership or native input')
    if ref is not None and any(f.ref == ref and f.phase != 'FREE' for f in folds.values()):
        raise ValueError(f'launch withheld: {ref} already assigned in the lane log')
    if resume_parked:
        lane = folds[requested]
        completion = lane.park_releases.get(ref, {})
        if (completion.get('finished_ref') != ref or not completion.get('resume_note')
                or not completion.get('branch')):
            raise ValueError('launch withheld: --resume-parked requires a completed PARK retirement '
                             'for this ref in the requested slot')
        # A same-slot acceptance consumes this proof. The remaining park must
        # belong to the newest accepted launch across all retained journals.
        parked_acceptance = lane.last_acceptance_by_ref.get(ref)
        if parked_acceptance is None:
            raise ValueError(f'launch withheld: no recorded acceptance for the parked {ref} launch')
        other_lanes = chain((other for other in folds.values() if other.slot != lane.slot),
                            lanelog._removed_lane_snapshots(c, (fold.slot for fold in folds.values())))
        if any(other.last_acceptance_by_ref.get(ref, float('-inf')) >= parked_acceptance for other in other_lanes):
            raise ValueError(f'launch withheld: another lane accepted {ref} at or after the parked launch acceptance')
        if not completion.get('parked_head') and completion != lane.released_completion:
            raise ValueError('launch withheld: the lane was reused after PARK without a recorded Fleet head '
                             '(older or cross-repo PARK); Main must verify the original checkout and reconcile')
    if continue_merged:
        retired = folds[requested]
        if (retired.released_merge_attempt is None
                or retired.released_completion['finished_ref'] != ref):
            raise ValueError('launch withheld: --continue-merged requires ordinary PR retirement '
                             'for this ref in the requested slot')
    if ref is not None and any((lane.released_completion or {}).get('finished_ref') == ref
                               for path, lane in folds.items()
                               if not ((resume_parked or continue_merged) and path == requested)):
        hint = '' if resume_parked or continue_merged else _park_resume_hint(folds, ref)
        raise ValueError('launch withheld: select a different task after log-mode retirement' + hint)
    if sum(f.phase != 'FREE' for f in folds.values()) >= c['builder']['max']:
        raise ValueError('launch withheld: builder cap reached in the lane log')
    return folds


def _park_resume_hint(folds, ref):
    if any(ref in lane.park_releases for lane in folds.values()):
        return '; for recorded PARK work, use --slot SLOT --resume-parked in the original slot'
    return ''


_LANE_ADMISSION_WAIT = 15


def _initial_lane_admission(c, ref, requested, *, resume_parked, continue_merged):
    """Wait briefly for a readable initial fold before external observations."""
    deadline = time.monotonic() + _LANE_ADMISSION_WAIT
    last_busy = None
    while True:
        try:
            folds = _lane_admission(c, ref, requested, resume_parked=resume_parked,
                                    continue_merged=continue_merged)
        except state.SlotBusy as busy:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(0.1, remaining))
            if time.monotonic() >= deadline:
                raise
            last_busy = busy
        else:
            if last_busy is not None and time.monotonic() >= deadline:
                raise last_busy
            return folds


def _check_parked_item(park, item):
    workspace, task = park.get('pad_workspace_id'), park.get('pad_item_id')
    if not workspace or not task or legacy_pad.item_ids(item) != (workspace, task):
        raise ValueError('launch withheld: current Pad workspace and item must match the retired PARK launch')


def _check_merged_item(c, merge, item):
    if (merge['pad_workspace'] != c['pad_workspace']
            or legacy_pad.item_ids(item) != (merge['pad_workspace_id'], merge['pad_item_id'])):
        raise ValueError('launch withheld: current Pad workspace and item must match the retired merge')


def _veto_unowned_panes(inventory, folds):
    seen = set()
    for pane in inventory.get('panes', []):
        path = pane['path']
        if path not in folds:
            continue
        lane = folds[path]
        if (path in seen or lane.phase == 'FREE' or not lane.terminal or not lane.incarnation or
                pane['terminal'] != lane.terminal or pane.get('incarnation_id') != lane.incarnation):
            raise ValueError(f'launch withheld: unjournaled or ambiguous pane in slot {path}')
        seen.add(path)


def _exact_tree(inventory, path):
    trees = inventory['worktrees']
    matches = [w for w in trees if w['path'] == path]
    if (len(matches) != 1 or not matches[0].get('id') or
            sum(w['id'] == matches[0]['id'] for w in trees) != 1):
        raise ValueError('slot must map to exactly one Orca worktree')
    return matches[0]


def _log_main_refusal(main):
    status = main.get('state')
    return None if status == 'up' else f"configured Main not proven up ({status or 'unknown'})"


def _legacy_snapshot_admission(c, s, slot):
    reasons = snapshot.may_start(c, s)['reasons']
    for builder in s.get('inventory', {}).get('builders', []):
        if not health.active(builder):
            continue
        if slot is not None and builder['path'] == slot:
            reason = 'slot has a live or unconfirmed omp session; finish it first'
            if reason not in reasons:
                reasons.append(reason)
        if 'wrong_model' in builder.get('flags', ()):
            reasons.append(f"{builder['path']} has an active builder flagged wrong_model")
    return {'may_start': not reasons, 'reasons': reasons}


def _log_snapshot_admission(c, s, *, with_quota=True):
    reasons = snapshot.may_start(c, s, with_quota=with_quota)['reasons']
    if not s.get('inventory'):
        reasons.append('Orca inventory unavailable')
    if reason := _log_main_refusal(s.get('coordinator', {})):
        reasons.append(reason)
    return {'may_start': not reasons, 'reasons': reasons}


def _require_log_main(c):
    from .mailbox import _binding

    before = health.coordinator(c, require_current_agent=True)
    if reason := _log_main_refusal(before):
        raise ValueError('launch withheld: ' + reason)
    main = c['coordinator']
    try:
        bound = orca(c, 'orchestration', 'run-current', '--from', main['terminal'])
        _binding(bound.get('run'), main['run'], main['terminal'])
    except CommandError as error:
        raise ValueError('launch withheld: configured Main Run binding unproven: ' + str(error)) from error
    after = health.coordinator(c, require_current_agent=True)
    if reason := _log_main_refusal(after):
        raise ValueError('launch withheld: ' + reason)
    if not before.get('incarnation_id') or before['incarnation_id'] != after.get('incarnation_id'):
        raise ValueError('launch withheld: configured Main incarnation changed or unproven')


def _log_project_admission(c, s, *, with_quota=True):
    """Apply shared project gates; next checks the candidate quota separately."""
    admission = _log_snapshot_admission(c, s, with_quota=with_quota)
    if not admission['may_start']:
        raise ValueError('launch withheld: ' + '; '.join(admission['reasons']))
    repo_id = s.get('github', {}).get('repo_id')
    if type(repo_id) is not int or repo_id < 1:
        raise ValueError('launch withheld: GitHub repository ID unavailable')
    _require_log_main(c)
    return repo_id


def _log_slot_admission(c, inventory, folds, requested):
    _veto_unowned_panes(inventory, folds)
    chosen = requested or next((path for path, lane in folds.items()
                                if lane.phase == 'FREE' and Path(path).is_dir()), None)
    if not chosen or not Path(chosen).is_dir():
        raise ValueError('log mode requires an existing Orca worktree in the configured slot')
    _exact_tree(inventory, chosen)
    if folds[chosen].released_completion is not None:
        from .steering import _main_terminal
        _main_terminal(c, operation='launch into a retired slot')
    return chosen


def log_proposal_preflight(c):
    """Verify Main liveness and the non-quota gates before sampling providers."""
    require_descriptor_exec()
    s = snapshot.collect(c, with_quota=False, admission_only=True)
    _log_project_admission(c, s, with_quota=False)


def log_proposal_lanes(c):
    inventory = health.collect(c)
    if inventory.get('errors'):
        raise ValueError('terminal health incomplete')
    with state.lock(c, 'lane-admission', track_holder=False):
        folds = _lane_admission(c, None, None)
        _veto_unowned_panes(inventory, folds)
    slots = []
    for path, lane in folds.items():
        reasons = []
        if lane.phase != 'FREE':
            reasons.append('slot is ' + lane.phase)
        elif not Path(path).is_dir():
            reasons.append('slot directory is missing')
        else:
            try:
                _exact_tree(inventory, path)
            except ValueError as error:
                reasons.append(str(error))
        slots.append({'path': path, 'reasons': reasons})
    return folds, slots


def log_may_start(c):
    """Check current project admission without a task, branch prep or reservation."""
    s = {}
    try:
        require_descriptor_exec()
        s = snapshot.collect(c, admission_only=True)
        _log_project_admission(c, s)
        inventory = health.collect(c)
        # Match the reservation boundary: observe folds after the slow native
        # and network reads, and don't wait on slot leases under this lock.
        with state.lock(c, 'lane-admission', track_holder=False):
            folds = _lane_admission(c, None, None)
            _log_slot_admission(c, inventory, folds, None)
    except (ValueError, CommandError, OSError) as error:
        result = {'may_start': False, 'reasons': [str(error).removeprefix('launch withheld: ')]}
    else:
        result = {'may_start': True, 'reasons': []}
    return result, s.get('github_requests', {})


def _observe_startup(fold, slot, session_dir, *, wait_seconds=20):
    # Stock OMP can emit a session timestamp before its journal reaches disk.
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            journals = tuple(session_dir.glob('*.jsonl'))
            if len(journals) > 1:
                reason = 'multiple startup journals'
                break
            if journals:
                path = journals[0]
                fd = state.open_private_regular(path, os.O_RDONLY)
                with os.fdopen(fd, 'rb') as records:
                    observation = lanelog._launch_startup_evidence(fold, slot, path.name, records)
                if observation[0] == 'started':
                    return observation
            else:
                observation = lanelog._launch_startup_evidence(fold, slot, None, ())
        except (OSError, ValueError):
            reason = 'startup journal unavailable'
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return observation
        time.sleep(min(remaining, 0.1))
    return 'startup_unconfirmed', {**lanelog._launch_observation(fold), 'reason': reason}


def _require_fresh_dispatch_quota(c, quota_snapshot):
    now = time.time()
    for key in ('quota', 'real_quota') if c.get('_drill_usage_file') else ('quota',):
        report = quota_snapshot[key]
        if not 0 <= now - report['fetched_at'] <= c['quota']['max_age_seconds']:
            prefix = 'real quota: ' if key == 'real_quota' else ''
            raise ValueError(f"launch withheld: {prefix}{report['provider']} usage unavailable or stale")


def _dispatch_logged(c, log, w, inventory, ref, nonce, session_id, argv, session_dir, executable_id,
                     command, item, repo_id, *, quota_snapshot, base_head=None,
                     resume_parked=False, continue_merged=False, prepared_head=None):
    path = w['path']
    intent = {'mode': 'create', 'slot': state.slot_key(path),
              'session_id': session_id, 'worktree': w['id']}
    request = {'argv': argv, 'journal_dir': str(session_dir), 'worktree': w['id'],
               'branch': w['branch'], 'repo': c['repo'], 'repo_id': repo_id,
               'pad_workspace': c['pad_workspace'], 'pty_process': 'exec-omp',
               'run': c['coordinator']['run'],
               'auto_merge': c.get('publication', {}).get('mode') == 'auto_merge',
               'pad_workspace_id': item.get('workspace_id'), 'pad_item_id': item.get('id'),
               'authority': {'executable': argv[0], 'file_identity': executable_id}}
    if base_head is not None:
        request['base_head'] = base_head
    # Reserve once against fresh native inventory; never wait using an old sample.
    with state.lock(c, 'lane-admission', track_holder=False):
        folds = _lane_admission(c, ref, path, selected=path, writer=log, resume_parked=resume_parked,
                                continue_merged=continue_merged)
        _veto_unowned_panes(inventory, folds)
        _require_fresh_dispatch_quota(c, quota_snapshot)
        if resume_parked and prepared_head is not None:
            park = folds[path].park_releases[ref]
            if park.get('parked_head') and park['parked_head'] != prepared_head:
                raise ValueError('launch withheld: prepared checkout no longer matches the recorded PARK head')
            if park.get('parked_head') and park.get('repo_id') == repo_id:
                request['resumed_park'] = {'launch_id': park['launch_id'], 'head': prepared_head}
        reserved = log.append('reserve', {'launch_id': nonce, 'ref': ref, 'session_id': session_id,
                                          'request': request}, expected_seq=folds[path].seq)
    pending = log.append('dispatch_intent', {'launch_id': nonce, 'intent': intent}, expected_seq=reserved.seq)
    try:
        result = orca(c, 'terminal', 'create', '--worktree', 'id:' + w['id'], '--title', ref + ' builder',
                      '--command', command)
    except (CommandError, OSError) as exc:
        raise ValueError(f'launch {nonce} dispatch acceptance unknown ({type(exc).__name__}); '
                         'inspect the lane log; do not retry') from None
    acceptance = lanelog._native_launch_acceptance(pending, result)
    if acceptance is None:
        raise ValueError(f'launch {nonce} dispatch reply does not match its intent; '
                         'inspect the lane log; do not retry')
    accepted = log.append('dispatch_accepted', acceptance, expected_seq=pending.seq)
    kind, evidence = _observe_startup(accepted, path, session_dir)
    observed = log.append(kind, evidence, expected_seq=accepted.seq)
    if observed.phase != 'STARTED':
        raise ValueError(f'launch {nonce} accepted but startup unconfirmed: {observed.reason}; '
                         'inspect the lane log; do not retry')
    return observed


def launch(c, ref, slot=None, *, model=None, thinking=None, resume_parked=False,
           continue_merged=False, _locked=False, _keep_uncommitted=False, _replacement_omp=None):
    if not re.fullmatch(r'[A-Z]+-\d+', ref):
        raise ValueError('expected uppercase Pad reference, e.g. TASK-123')
    if _keep_uncommitted and not _locked:
        raise ValueError('keeping uncommitted work requires guarded same-task relaunch')
    logged = c.get('lane_log') == 'log'
    if resume_parked or continue_merged:
        flag = '--resume-parked' if resume_parked else '--continue-merged'
        if not logged or not slot:
            raise ValueError(f'{flag} requires log mode and an explicit --slot')
        hooks = [name for name in ('before_launch', 'after_launch') if c['hooks'].get(name)]
        if hooks:
            raise ValueError(f'launch withheld: {flag} does not allow configured launch hooks: '
                             + ', '.join(hooks))
    if logged:
        require_descriptor_exec()
    if c.get('publication', {}).get('mode') == 'auto_merge':
        protection = publication_guard.guard(c)
        if protection.get('verified') is not True:
            raise ValueError('launch withheld: ' + protection['reason'])
    if logged:
        if _locked:
            raise ValueError('guarded replacement is not available in log mode')
        from .steering import _main_terminal
        _main_terminal(c, operation='log-mode launch')
        lock = state.lock(c, f'launch-ref-{ref}', track_holder=False)
    else:
        lock = nullcontext() if _locked else state.lock(c, 'launcher', operation='launch')
    prepare = nullcontext({}) if logged else _preparation_receipt(c, ref)
    with lock, ExitStack() as lease, prepare as preparation:
        preparation_started_at = time.time()
        log = None
        if slot and logged and str(Path(slot).expanduser()) != str(Path(slot).expanduser().resolve()):
            raise ValueError('log mode requires the exact canonical slot path')
        if slot:
            slot = str(Path(slot).expanduser().resolve())
            if slot not in c['builder']['slots']:
                raise ValueError('requested slot is not in builder.slots')
            if not _locked and not logged:
                lease.enter_context(state.slot_lock(c, slot, wait_seconds=15, operation='launch'))
            if pending := snapshot.pending_dispatches(c).get(slot):
                raise ValueError('launch withheld: ' + snapshot.dispatch_reason(slot, pending))
        park = merged = None
        if logged:
            folds = _initial_lane_admission(c, ref, slot, resume_parked=resume_parked,
                                            continue_merged=continue_merged)
            if resume_parked:
                park = folds[slot].park_releases[ref]
            if continue_merged:
                merged = folds[slot].released_completion
        c = resolve_model(c, ref, model=model, thinking=thinking)
        s = snapshot.collect(c, admission_only=logged)
        inventory = s.get('inventory', {})
        slots = c['builder']['slots']
        if logged:
            repo_id = _log_project_admission(c, s)
            chosen = _log_slot_admission(c, inventory, folds, slot)
        else:
            occupied = {b['path'] for b in inventory.get('builders', []) if health.active(b)}
            chosen = str(Path(slot).expanduser().resolve()) if slot else next(
                (p for p in slots if p not in occupied and Path(p).is_dir()
                 and not dispatcher.receipt_reasons(c, inventory, p)), None)
            if chosen and chosen not in slots:
                raise ValueError('requested slot is not in builder.slots')
            admission = _legacy_snapshot_admission(c, s, chosen)
            if inventory and not inventory.get('errors'):
                admission['reasons'].extend(dispatcher.duplicate_reasons(
                    ref, dispatcher.assignments(c, inventory), chosen))
                if chosen in slots:
                    admission['reasons'].extend(dispatcher.receipt_reasons(c, inventory, chosen))
            if admission['reasons']:
                raise ValueError('launch withheld: ' + '; '.join(admission['reasons']))
            orca(c, 'terminal', 'show', '--terminal', c['coordinator']['terminal'])
            orca(c, 'orchestration', 'run-show', '--id', c['coordinator']['run'])
        item = dispatcher.check_launch(c, ref, inventory, chosen)
        if park is not None:
            _check_parked_item(park, item)
        if merged is not None:
            if merged['repo_id'] != repo_id:
                raise ValueError('launch withheld: GitHub repository ID differs from the retired merge')
            _check_merged_item(c, merged, item)
        if not logged:
            pad_identity = legacy_pad.capture(c, item)
        existing = chosen is not None and Path(chosen).is_dir()
        if logged:
            if not existing:
                raise ValueError('log mode requires an existing Orca worktree in the configured slot')
            log = lease.enter_context(lanelog.locked(c, chosen, wait_seconds=15, existing=True, operation='launch'))
            if Path(chosen).resolve() != Path(chosen):
                raise ValueError('slot path changed before preparation; launch withheld')
            current = _imported_lane(c, log, chosen)
            if current.phase != 'FREE':
                raise ValueError(f'launch withheld: slot {chosen} is {current.phase}')
            if current.seq != folds[chosen].seq:
                raise ValueError('launch withheld: slot sequence changed during admission')
            if merged is not None:
                from .lane_threads import _require_same_ref_ready
                _require_same_ref_ready(c, current)
        elif not _locked and chosen and not slot:
            lease.enter_context(state.slot_lock(c, chosen, wait_seconds=15, operation='launch'))
        shells = []
        skipped = []
        if existing:
            if logged:
                native = health.collect(c)
                folds[chosen] = current
                _veto_unowned_panes(native, folds)
                w = _exact_tree(native, chosen)
                if w['id'] != _exact_tree(inventory, chosen)['id']:
                    raise ValueError('slot worktree identity changed before preparation; launch withheld')
                if Path(chosen).resolve() != Path(chosen):
                    raise ValueError('slot path changed before preparation; launch withheld')
            else:
                matches = [w for w in inventory['worktrees'] if w['path'] == chosen]
                if len(matches) != 1:
                    raise ValueError('slot must map to exactly one Orca worktree')
                w = matches[0]
                ready_shells = [b for b in inventory['builders'] if b['path'] == chosen and b['connected'] and b.get('shell_ready')]
                for shell in ready_shells:
                    binding = shell.get('binding', {'state': 'unknown', 'run_id': None})
                    if binding['state'] == 'none':
                        shells.append(shell)
                    else:
                        skipped.append({'terminal': shell['terminal'], 'binding': binding})
                if len(shells) > 1:
                    raise ValueError('slot has multiple ready shells; refusing ambiguous terminal reuse')
        else:
            # Creation only when an explicitly configured slot path is absent. Name must match.
            pending = snapshot.pending_dispatches(c)
            missing = chosen or next((p for p in slots if p not in pending and not Path(p).exists()), None)
            if not missing:
                reasons = ['no free configured slot']
                reasons.extend(snapshot.dispatch_reason(path, row) for path, row in sorted(pending.items()))
                raise ValueError('; '.join(reasons))
            if not _locked and not chosen:
                lease.enter_context(state.slot_lock(c, missing, wait_seconds=15, operation='launch'))
            preparation.update(slot=missing, stage='preparation-attempted', action='worktree-create')
            if c['hooks'].get('before_launch'):
                run(c['hooks']['before_launch'], c['root'])
            created = orca(c, 'worktree', 'create', '--repo', 'id:' + c['orca_repo_id'], '--name', Path(missing).name,
                           '--no-parent', '--setup', 'run')['worktree']
            w = {'id': created['id'], 'path': created['path']}
            preparation['worktree'] = w
            if w['path'] != missing:
                raise ValueError('Orca created a different slot path; inspect it before retrying')
        if existing and c['hooks'].get('before_launch'):
            preparation.update(slot=w['path'], worktree=w, stage='preparation-attempted', action='before-launch-hook')
            run(c['hooks']['before_launch'], w['path'])
        preparation.update(slot=w['path'], worktree=w, stage='prepared')
        preparation.update(stage='preparation-attempted', action='task-branch')
        abandoned = (folds[w['path']].evidence or {}).get('abandoned_unpublished') if logged else None
        if abandoned and (abandoned['ref'] != ref or abandoned['repo_id'] != repo_id):
            abandoned = None
        try:
            branch, (untracked_files, untracked_count), piece_repo_id, base_head = _prepare_branch(
                c, ref, item, w['path'], keep_uncommitted=_keep_uncommitted,
                resume_park=park, merged_piece=merged, abandoned=abandoned)
        except ValueError as exc:
            if logged and not (resume_parked or continue_merged) and (hint := _park_resume_hint(folds, ref)):
                raise ValueError(str(exc) + hint) from exc
            raise
        if park is not None and park.get('repo_id') == repo_id:
            base_head = park.get('base_head')  # A resumed task tip can contain prior WIP.
        tracked_files = _tracked(w['path']) if _keep_uncommitted else []
        w = dict(w, branch=branch)
        preparation.update(worktree=w, branch=branch, stage='prepared')
        if piece_repo_id is not None:
            # Checkout can activate branch-dependent Git configuration.
            _check_launch_origin(c, w['path'])
        if logged:
            executable, executable_id = require_session_id_support(cwd=w['path'], pin=True)
        else:
            executable = _replacement_omp or require_session_id_support(cwd=w['path'])
        fresh = snapshot.collect(c, quota_timestamps=True, admission_only=logged)
        admission = (_log_snapshot_admission(c, fresh) if logged
                     else _legacy_snapshot_admission(c, fresh, w['path']))
        preparation['admission'] = admission
        if not admission['may_start']:
            raise ValueError('launch withheld after preparation: ' + '; '.join(admission['reasons']))
        if logged:
            if fresh.get('github', {}).get('repo_id') != repo_id:
                raise ValueError('launch withheld: GitHub repository identity changed during preparation')
            if _exact_tree(fresh['inventory'], chosen)['id'] != w['id']:
                raise ValueError('slot worktree identity changed during preparation; launch withheld')
        else:
            if piece_repo_id is not None and fresh.get('github', {}).get('repo_id') != piece_repo_id:
                raise ValueError('launch withheld: final admission did not verify the next-piece GitHub repository ID')
            if any(not b.get('incarnation_id') for b in fresh['inventory']['builders'] if b['path'] == w['path']):
                raise ValueError('slot terminal incarnation is unknown; launch withheld')
            before = sorted((b['terminal'], str(b.get('incarnation_id'))) for b in inventory['builders'] if b['path'] == w['path'])
            after = sorted((b['terminal'], str(b.get('incarnation_id'))) for b in fresh['inventory']['builders'] if b['path'] == w['path'])
            if before != after:
                raise ValueError('slot terminal identity changed during preparation; launch withheld')
        # Reuse the final eligibility read for the plan and item checks.
        item = dispatcher.check_launch(c, ref, fresh['inventory'], w['path'],
                                       expected_plan=c['_model_selection']['plan_ref'])
        if park is not None:
            _check_parked_item(park, item)
        if merged is not None:
            _check_merged_item(c, merged, item)
        if not logged and legacy_pad.capture(c, item) != pad_identity:
            raise ValueError('launch withheld: Pad workspace or item changed during preparation')
        b = c['builder']
        rules = Path(w['path']) / b['rules_file']
        if not rules.is_file():
            raise ValueError('configured project rules_file is absent in slot')
        untracked_notice = ('Pre-existing untracked files in this slot belong to the user: '
                            'never stage, commit, move or delete them: ' +
                            json.dumps(untracked_files, ensure_ascii=True) +
                            f' ({untracked_count} total; listing {len(untracked_files)})')
        preserved_notice = (
            'Uncommitted work from the previous session is preserved on this task branch: ' +
            json.dumps(tracked_files, ensure_ascii=True) + '. Continue it without discarding changes.\n'
            if tracked_files else '')
        thread_command = shlex.join(['fleet', '--config',
                                     str(c.get('_config') or c.get('_path') or Path(c['root']) / 'fleet.yml'),
                                     'thread', 'open', ref, '--slot', w['path']])
        check_command = shlex.join(['fleet', '--config',
                                    str(c.get('_config') or c.get('_path') or Path(c['root']) / 'fleet.yml'),
                                    'thread', 'check', ref])
        ready_command = shlex.join(['fleet', '--config',
                                    str(c.get('_config') or c.get('_path') or Path(c['root']) / 'fleet.yml'),
                                    'thread', 'ready', 'NEXT'])
        needs_next_command = shlex.join(['fleet', '--config',
                                         str(c.get('_config') or c.get('_path') or Path(c['root']) / 'fleet.yml'),
                                         'thread', 'needs-next', ref])
        parked_command = shlex.join(['fleet', '--config',
                                     str(c.get('_config') or c.get('_path') or Path(c['root']) / 'fleet.yml'),
                                     'thread', 'parked', ref])
        publication = c.get('publication', {})
        auto_merge = publication.get('mode', 'manual') == 'auto_merge'
        arm_command = shlex.join(['fleet', '--config',
                                  str(c.get('_config') or c.get('_path') or Path(c['root']) / 'fleet.yml'),
                                  'review-bot', 'arm', 'N', '--head', 'FULL_SHA'])
        publish_instruction = (
            'Publish through the auto-merge release policy below, not project self-merge rules.'
            if auto_merge else 'Self-publish according to project rules.')
        decision_wait = (
            f'Supervisor wake is unavailable in disposable log mode. A native Orca reply may wake you, but enqueue is not proof of wake. Keep a bounded asynchronous thread wait armed until the decision arrives. Run thread check {ref} between wait segments; check alone does not read decisions.'
            if logged else
            f'Fleet does not submit builder decision reminders. Keep a bounded asynchronous thread wait armed until the decision arrives. Run thread check {ref} between wait segments; check alone does not read decisions. Never settle an unanswered decision or send input to your own terminal.')
        continuation = (
            'Log-mode thread reopen is unavailable; consult Main before settling if more decisions are needed.'
            if logged else
            f'If Main authorizes continuing after thread result, run fleet --config CONFIG thread reopen {ref} --authorized-by MSG_ID [--reason TEXT] before any new question, using the same --config as thread open; never fall back to direct Run questions.')
        stop_instruction = (
            'Emergency STOP and automatic replacement are unavailable in disposable log mode; do not inject terminal input.'
            if logged else
            f'If Main uses the sanctioned emergency `fleet thread stop {ref} --reason TEXT`, process its journaled STOP through {check_command} before acknowledging the token. Do not resume interrupted work unless Main tells you to. Normal steering and PARK remain cooperative; builders never interrupt other lanes.')
        pr_option = ' [--pr N]' if logged else ''
        log_instructions = (
            'Disposable log mode: if thread open reports a busy slot, retry at the next bounded checkpoint; do not work until open succeeds. '
            'Main verifies watch-pr prerequisites before assigning disposable PR work. For a PR in the configured repository, if github.read_auth is configured, its App must resolve and successfully look up the repository ID; snapshots cannot substitute for that lookup. '
            'Without a configured App, require successful stock repository-ID lookup and continuously refreshed matching supervisor snapshots. '
            'For a PR in an explicitly selected external repository, satisfy the prerequisite without supervisor snapshots by successfully looking up that repository ID (using the configured App if present, otherwise stock gh) and keeping fleet watch-pr N --repo OWNER/REPO armed with the same --repo on every re-arm. '
            'If the applicable prerequisite is not met, do investigation only; do not open a PR. '
            'For merged work pass --pr N with ready or needs-next; omit it only for Pad-done investigation completion. '
            f'For ready, the handoff must begin "{ref} handoff: Next-Action:" at least 60 seconds after the merge or investigation handoff boundary. '
            f'For PARK, start the resume note with "{ref} resume: Next-Action:" and run parked without first settling a result. '
            'PARKED uses its own receipt, not ready or needs-next. These log-mode instructions supersede incompatible project footer steps.\n'
            'A line starting with "not sent" means Main has not seen the new question. Do not pipe fleet thread commands into other commands; that hides the exit code.\n'
            'Give sending fleet thread commands at least 180 seconds of tool time. For a cut-off result, ask Main to reconcile it; never resend an ambiguous send yourself.\n'
            if logged else '')
        no_pr_retirement = '' if logged else ' Main-recorded exact-launch no-PR retirement evidence also qualifies.'
        prompt = f'''Pad-Ref: {ref}
Fresh builder session for {c['repo']} in {w['path']}. Read {rules} first.
{c['_model_selection']['model_description']}
Prepared task branch: {branch}. Publish this task from this branch.
{untracked_notice}
{preserved_notice}Run pad --workspace {shlex.quote(c['pad_workspace'])} item show {ref}; read all handoff comments and continue the exact task.
Never create extra git worktrees. {publish_instruction}
Open the durable task thread before working: {thread_command}
{log_instructions}Never bind this builder terminal to an orchestration Run. Keep terminal identity for thread replies and inbox delivery.
Use the following durable command only for ordinary progress/PARK reports, not decisions or FRESH-READY; never use terminal input:
{shlex.quote(c['orca'])} orchestration send --to run:{c['coordinator']['run']} --type status --subject "{ref}: report" --body "<evidence and outcome>"
Decision requests use EXACTLY ONE channel: fleet thread question {ref}, with the same --config as thread open. It sends the native type question to run:{c['coordinator']['run']} itself; NEVER also send a direct orca send/ask/question for the same decision. Follow-ups use reply/status in the same pending native subthread, not a new direct question. Use fleet thread wait {ref} --timeout 600 for replies and fleet thread result {ref} for the final outcome, with the same --config. Ordinary direct reports use --type status only.
{decision_wait}
For release-ready, review, CI-failure or result reports that need Main action, use fleet --config CONFIG thread report {ref} --kind release_ready|review_request|ci_failed|result --pr N --head FULL_SHA "text" (choose one kind; same config as thread open). This sends one typed question, not an ordinary status; await its reply with thread wait. Do not also send thread question or a direct question for the same ask. Typed result asks do not settle the task; thread result remains the final settlement.
{continuation}
After merge and a later concrete next-piece handoff, settle the primary thread with thread result. Then make {ready_command}{pr_option} [--body TEXT] your last lane action and stop; replace NEXT with the next ref. This is the only FRESH-READY channel, never raw orca send. It requires work merged after this launch and a concrete handoff after that merge, including for the same ref; inherited boundaries and Pad done alone are insufficient. The idempotent ready receipt records the native message ID and its Pad comment; ambiguous sends forbid duplicates. Ready reports do not schedule launches: Main approves the fresh launch.
Investigation-only exception: mark the canonical thread result with a standalone `No-PR: reason` line and set the finished Pad task done. A settled exact-launch result after launch then qualifies ready/needs-next without a PR; ready still requires a concrete handoff on NEXT strictly after settlement (including same-ref).{no_pr_retirement} Never claim a PR was published; all publication and idle/session/ownership guards remain.
FRESH-READY sends a native question requesting Main's launch ruling{' (enqueue only, no automatic wake)' if logged else ' and wakes its decision-filtered wait'}. Main replies in that native thread; stop after sending, without waiting for that reply. Existing sent ready receipts remain valid; never resend on upgrade.
If the task is complete but no concrete next ref exists, settle with thread result, then use {needs_next_command}{pr_option} as your last lane action and end your turn. It verifies {'an exact new merge or settled investigation' if logged else 'a new merged PR after launch or an explicit pushed-WIP park completion'}, sends one NEEDS-NEXT-REF question to Main, and never schedules a launch. Do not substitute a status report.
After a successful ready report, end your turn with a final message and do nothing else: no further tool calls, no background jobs, and never a job that waits on your own terminal/idle state or sends input to your own terminal. Main (or the owner) retires the idle session via the documented retirement path.
An inbox send is durable enqueue, NOT a guaranteed new agent turn. While you own an open PR, MUST keep fleet watch-pr PR --timeout 540 armed as a background job with a separate Bash tool `timeout` of 600 seconds and the same --config as thread open. On omp 19.4.10 or later, start it with `cmd &` instead of the removed `async` flag; on older omp, use `async`. If the effective Bash tool cap is below 600 seconds, round it down to a whole-second deadline and set the watch's `--timeout` to that deadline minus 60 if the result is at least 30, otherwise half the deadline rounded down (minimum 1); if the deadline is below 2 seconds, resolve the tool limit before starting. Process each event and the steering checkpoint below before re-arming after every completion (including timeout/error) until merged or closed. Exception: event superseded means a newer watch owns the same repo/PR/terminal; do not re-arm the older job. The supervisor does not relay PR transitions; use watch-pr for builder visibility. Never rely on retired pr-wait.sh scripts or single-workflow gh run watch alone; never poll with model turns.
Stop looping on watch-pr event merged or closed (exit 0), including already-terminal PRs. Event github_budget_deferred (exit 5) carries Unix until: wait until that reset in bounded async segments with steering checkpoints before re-arming. After the one-time GitHub repository ID lookup, matching fresh supervisor snapshots need no PR requests; --debug shows source/fallback reason and poll counters.
Run anything that can exceed a few minutes (test suites, evals, profilers) as a background job (in the Bash tool on omp 19.4.10 or later, start it with `cmd &` instead of the removed `async` flag; on older omp, use `async`) with an explicit timeout sized to the expected runtime plus margin, and process its completion when it wakes you. The long job itself may run longer than 600 seconds; EVERY foreground/background inbox or CI wait segment, including wait-tool calls and watch-pr timeouts, MUST be at most 600 seconds (10 minutes). Bound each wait, not total job runtime. On a background job timeout or no progress, inspect (output size, stack/py-spy, logs) before re-running; a timeout is evidence, not a retry signal. Use the explicit job timeout to detect background hangs.
Between EVERY wait segment and at natural work checkpoints, run: {check_command}
This returns one JSON object per pending Fleet-managed steering message per line (empty output means none), scoped to your current launch/attempt; reading does NOT acknowledge it. Process each message BEFORE acknowledging its token with: {check_command} --ack TOKEN
On exit 4 / "launcher busy", retry later (about 60s); never loop tightly. Normal thread check does not take the launcher lock. If acknowledgement reports "launch changed; re-run check", inspect the current launch with a fresh check; never reuse a stale token.
If acknowledgement exits 4 / "launch publishing; retry", its tiny publication lock was busy for 5s; retry later, never tightly. Read-only check never takes that lock.
Do not re-wait before acting on received instructions/events. Also inspect ALL other native inbox message types at natural checkpoints: thread check covers only Fleet-managed steering, does not consume native mail, and does not replace thread wait for decision replies or native inbox inspection for other mail. Acknowledgment records processing, not mere reading. Sender IDs are advisory, not authentication. Priority steering is refused BEFORE side effects: the stock interrupt probe injected text into a running child's PTY, not structured steering, so no safe stock path is proven. Normal steering never uses terminal input. These bounded waits plus actionable checkpoints are event-driven, not repeated model-turn status polling, and override any older foreground-only or longer-wait instruction in the footer.
Plan fresh-context handoffs at clean commit or major review boundaries; do not wait for a supervisor turn-count notice. Keep working and watching any open PR until Main can cover it and approves a cooperative PARK on this ref, or until ordinary FRESH-READY completion. Keep the same branch and PR; put the full pushed head, review/CI state, pending gates, and first action on Pad. Do not interrupt work, freeze the PR, or park with an unanswered decision.
{stop_instruction}
On a durable PARK request: finish your current step, commit and push any WIP to this task branch, and write a concrete Pad resume-note comment on {ref}. Make {parked_command} --resume-note COMMENT_ID your last lane action, then end your turn: no further tool calls or background jobs, never wait on your own terminal/idle state or send input to your own terminal. Fleet requires clean tracked files and a matching remote branch head{' or proof the GitHub task branch is absent and HEAD is at the recorded launch base' if logged else ''}. It records explicit park completion without a merge and reports PARKED to Main. {'After retirement Main may reassign the slot or confirm a fresh same-ref launch with --resume-parked.' if logged else 'Main may retire and reassign the slot; resuming work requires a Main-confirmed fresh session.'} This replaces older raw-status-only PARK instructions in a project footer.
{b['footer']}
'''
        verdicts = c.get('review', {}).get('accepted_verdicts')
        baseline_allowed = verdicts is not None and 'BASELINE-ONLY' in verdicts
        if verdicts is not None:
            prompt += f'''
INDEPENDENT REVIEW GATE — accepted exact-head verdicts: {', '.join(verdicts)}.
This list is set at launch. Honor any narrower verdict policy communicated by Main.
Before publishing, requesting RELEASE or arming, require a verdict allowed both by this list and by the pinned target review policy for that action. If either disallows it, do not proceed. Post the accepted verdict with the full exact head SHA on the PR.
'''
            if baseline_allowed:
                prompt += '''BASELINE-ONLY is not PASS: there must be no INTRODUCED findings, and every remaining finding must be confirmed PRE-EXISTING on the pinned base, filed on Pad and listed with its Pad ref in the PR body.
'''
            prompt += '''Required green CI and, where used, the configured Review App's approval still apply to the exact head before merge. Follow the project's publication and release rules.
'''
        if auto_merge:
            verdict = 'accepted verdict' if baseline_allowed else 'PASS'
            accepted = ' with an accepted exact-head verdict' if baseline_allowed else ''
            release = publication.get('release', 'main')
            app_only = verdicts is None
            if app_only:
                app_binding = ('Verify that the pinned target policy explicitly adopts the configured Review App as sole reviewer. '
                               'Under the confirmed App-only policy, do not run a local independent review or post a local verdict.')
                rearm = 'To re-arm after pushing a new publication candidate, repeat the exact-head release_ready report and await Main as above. Never send release_ready for a PARK/WIP push.'
            else:
                rearm = f'Never leave auto-merge armed across an unreviewed push. After pushing, obtain independent review of the new exact head and post its {verdict} with the full head SHA on the PR, then satisfy the configured release policy above before re-arming.'
            if release == 'none':
                if app_only:
                    before_report = f'''{app_binding} If that binding is missing or unclear, do not request arming; ask Main to reconcile the policy and configuration. When ready to publish, push the current head.'''
                    report_when = 'After required CI is green on the exact head and the configured Review App has approved that head, send'
                    early_arming = ' If the pinned target review policy explicitly permits earlier arming, send the report after pushing without waiting for CI/App completion and cite that permission.'
                    evidence = 'live PR/head and pinned policy binding for App-only review'
                else:
                    before_report = f'After independent review of the final current head, post its {verdict} with the full exact head SHA on the PR.'
                    report_when = 'Immediately send'
                    early_arming = ' Do not wait for CI or the configured Review App to finish before sending. Pending CI/App gates are expected when arming.'
                    evidence = 'posted exact-head verdict'
                receipt = 'PR/head and pinned policy evidence' if app_only else 'PR/head and verdict evidence'
                report_evidence = 'pinned target policy citation for App-only review' if app_only else 'evidence'
                release_policy = f'''{before_report} {report_when} fleet --config CONFIG thread report {ref} --kind release_ready --pr N --head FULL_SHA "{report_evidence}" to ask Main to arm; await its reply in that thread.{early_arming} This requests arming, not RELEASE.
Main verifies the {evidence} and no hold or veto, then runs {arm_command} with operator protection-read access. Builders do not arm or obtain operator credentials. Main replies with the observed native state and arming actor; record them on Pad with {receipt}.
GitHub still requires the configured Review App's exact-head APPROVE, App-bound app-approval (plus codex-review outside native queue mode), and producer-bound required CI before actual merge. Arming is not approval. Never alter the hold label or bypass required rules.'''
            else:
                if app_only:
                    before_report = f'''{app_binding} Do not include a local reviewer session ID in the PR body, even if the footer asks for one. If the binding is missing or unclear, do not request RELEASE; ask Main to reconcile the policy and configuration. When ready to publish, push the current head.
After required CI is green on the exact head and the configured Review App has approved that head,'''
                    report_evidence = 'pinned target policy citation, exact-head CI and source-bound Review App review and approval evidence'
                    main_review_check = ("Main must verify the App-only binding. Match the configured Review App's source-bound review evidence "
                                         "to the live target tip and applicable policy; withhold RELEASE if the match is missing or stale. ")
                    renewed_gates = 'obtain fresh exact-head Review App approval, green required CI and Main RELEASE'
                else:
                    before_report = f'After independent review{accepted} and green CI,'
                    report_evidence = 'evidence'
                    main_review_check = ''
                    renewed_gates = f'obtain fresh independent review{accepted}, green CI and Main RELEASE'
                release_policy = f'''{before_report} send the typed fleet --config CONFIG thread report {ref} --kind release_ready --pr N --head FULL_SHA "{report_evidence}" for the exact PR and full current head SHA; wait for Main's decision in that native thread. Generic checks_conclusion is never proof of eligibility.
{main_review_check}Main must verify the configured GitHub App's successful check on the exact current head and its exact-head APPROVE evidence, green required CI, and no configured hold label or veto. Only Main may issue RELEASE for that exact PR/head; MERGE GO is not authorization in this mode.
Only after that exact-head Main RELEASE, the builder or Main may arm with {arm_command}. Record the actual actor who armed auto-merge on Pad with the PR/head and release evidence.
Any push invalidates the release; {renewed_gates} for the new head before arming again.'''
            if app_only:
                review_exception = '; does not override the pinned target review policy on reviewer choice or arming order'
            else:
                review_exception = '; does not override the pinned target review policy on verdict eligibility' if verdicts is not None else ''
            prompt += f'''
PUBLICATION POLICY — auto_merge (overrides ALL conflicting project rules, the rules file, appended footer, handoff comments and earlier self-publish/merge instructions{review_exception}):
Configured review GitHub App slug: {json.dumps(publication['review_app'])}; hold label: {json.dumps(publication.get('hold_label', 'hold'))}; merge method: {publication.get('merge_method', 'squash')}; effective publication.release: {release}.
{release_policy}
Arming MUST use the guarded Fleet command above; it revalidates live operator-visible protection and uses only the separate Builder App token. Never substitute raw GitHub auto-merge commands, direct-merge, --admin, project footer bypasses, or add/remove/change the hold label.
Before ANY push after auto-merge has been armed (including fixes, rebases, force-pushes and PARK/WIP pushes), disarm native auto-merge and remove the PR from any merge queue. Verify from GitHub's native state that both the auto-merge request and any queue entry are absent BEFORE pushing; if removal cannot be verified, do not push. {rearm}
Auto-merge armed or queued is not completion. Keep watch-pr armed and process events until the PR is actually merged or closed; only that observed terminal outcome completes the publication watch, and a closed-unmerged PR must be reported as such, never as merged.
'''
        path = state.directory(c)
        nonce = str(time.time_ns())
        prompt_path = path / ('prompt-' + nonce + '.txt')
        overlay = path / ('omp-' + nonce + '.yml')
        role_model = f"{b['resolved_model']}:{b['thinking']}"
        overlay.write_text(yaml.safe_dump({**b.get('omp_settings', {}),
            'autoResume': False, 'extendedContext': False,
            'composer': {'predictions': False},
            'async': {'widgets': False},
            'title': {'refreshOnReplan': False},
            'modelRoles': dict.fromkeys((
                'default', 'smol', 'fast_worker', 'good_worker', 'task',
                'review', 'designer', 'plan', 'advisor', 'widget',
            ), role_model),
            # Keep the legacy autoRedeem switches for older omp binaries.
            'codexResets': {'autoRedeem': 'no', 'autoRedeem5h': 'no', 'autoRedeemWeekly': 'no',
                           'expirySalvage': False},
            'claudeResets': {'autoRedeem': 'no', 'autoRedeem5h': 'no', 'autoRedeemWeekly': 'no',
                            'autoRedeemFable': 'no'},
            'retry': {'modelFallback': False, 'usageAwareFallback': False,
                      'usageReservePct': c['quota']['reserve_percent'], 'usageReservePolicy': 'fail-closed',
                      'fallbackChains': {b['resolved_model']: []}},
            'compaction': {'modelThresholds': {b['resolved_model']: 'f200000'}}}))
        overlay.chmod(0o600)
        # Both invocations run in the lane, where empty and relative entries are unsafe.
        probe_env = builder_environment()
        loader = ''.join(f'{key}={shlex.quote(probe_env[key])} '
                         for key in LOADER_ENV_KEYS if key in probe_env)
        if logged:
            with pin_executable(executable, executable_id) as fd:
                check_saved_resets(overlay, cwd=w['path'], env=probe_env, executable=executable,
                                   executable_fd=fd)
        else:
            check_saved_resets(overlay, cwd=w['path'], env=probe_env, executable=executable)
        prompt_path.write_text(prompt)
        prompt_path.chmod(0o600)
        session_dir = path / ('sessions-' + nonce)
        session_dir.mkdir(mode=0o700)
        session_id = str(uuid4())
        argv = [executable, '--model', b['model'], '--thinking', b['thinking'], '--config', str(overlay),
                '--session-dir', str(session_dir), '--session-id', session_id, '@' + str(prompt_path)]
        bootstrap = (['--exec-pinned-builder', json.dumps(executable_id)] if logged else ['--exec-builder'])
        invocation = shlex.join(
            [sys.executable, '-I', str(Path(__file__).with_name('service_env.py').resolve()),
             *bootstrap, *argv])
        cwd = f'cd -- {shlex.quote(w["path"])} && '
        clean_exec = f'unset {" ".join(LOADER_ENV_KEYS)} && {loader}exec {invocation}'
        # A log-mode create replaces the PTY's original shell. Legacy reuse
        # still runs in a subshell so the operator gets their shell back.
        command = cwd + (clean_exec if logged else f'({clean_exec})')
        recorded_park_head = park.get('parked_head') if park is not None else None
        if not recorded_park_head and (piece_repo_id is None or merged is not None):
            # Checkout can run a successful hook that leaves tracked edits.
            _check_prepared_ordinary_checkout(w['path'], branch, keep_uncommitted=_keep_uncommitted)
        if logged:
            # Finish the slower Main proof before sampling native lane
            # membership for the local reservation.
            _require_log_main(c)
            native = health.collect(c)
            if _exact_tree(native, chosen)['id'] != w['id']:
                raise ValueError('slot worktree identity changed during preparation; launch withheld')
            prepared_head = _clean_park_checkout(chosen, branch) if recorded_park_head else None
            outcome = _dispatch_logged(c, log, w, native, ref, nonce, session_id, argv,
                                       session_dir, executable_id, command, item, repo_id,
                                       quota_snapshot=fresh, base_head=base_head, resume_parked=resume_parked,
                                       continue_merged=continue_merged, prepared_head=prepared_head)
            orca(c, 'worktree', 'set', '--worktree', 'id:' + w['id'], '--workspace-status',
                 'in-progress', '--comment', ref + ': fresh pinned builder launched')
            if c['hooks'].get('after_launch'):
                run(c['hooks']['after_launch'], w['path'])
            return {'id': outcome.launch_id, 'ref': ref, 'branch': branch, 'worktree': w,
                    'terminal': outcome.terminal, 'terminal_incarnation_id': outcome.incarnation,
                    'session_id': outcome.session_id, 'session_dir': str(session_dir),
                    'phase': outcome.phase, 'seq': outcome.seq}
        handle = None
        terminal = None
        reason = 'no_ready_shell'
        if shells:
            candidate = shells[0]['terminal']
            terminal = orca(c, 'terminal', 'show', '--terminal', candidate)['terminal']
            latest = orca(c, 'terminal', 'read', '--terminal', candidate, '--screen')['terminal']
            if (not terminal.get('connected') or terminal.get('orphaned') or
                    not terminal.get('writable') or terminal.get('worktreeId') != w['id'] or
                    not shells[0].get('incarnation_id') or terminal.get('incarnationId') != shells[0]['incarnation_id'] or
                    not health.shell_ready(latest)):
                raise ValueError('slot terminal is no longer a ready shell; launch withheld')
            # Recheck immediately before sending: collection is not a reuse lease.
            binding = health.binding(c, candidate)
            if binding['state'] == 'none':
                handle = candidate
            else:
                skipped.append({'terminal': candidate, 'binding': binding})
        if handle is not None:
            reason = 'ready_unbound_shell'
        elif skipped:
            reason = 'run_bound' if any(t['binding']['state'] == 'bound' for t in skipped) else 'binding_unknown'
        # All external observations are complete. Refuse before recording a
        # dispatch intent so an expired report cannot leave an ambiguous launch.
        _require_fresh_dispatch_quota(c, fresh)
        preparation.update(ref=ref, stage='launch-attempted', started_at=preparation_started_at,
                           session_id=session_id)
        preparations = state.read(c, 'launch-preparations', {})
        preparations[w['path']] = preparation
        state.write(c, 'launch-preparations', preparations)
        if handle is not None:
            result = terminal_send_with_receipt(
                orca, c, preparation, lambda: state.write(c, 'launch-preparations', preparations),
                handle, terminal['incarnationId'], command)
        else:
            result = orca(c, 'terminal', 'create', '--worktree', 'id:' + w['id'],
                          '--title', ref + ' builder', '--command', command)
        # Persist receipt before any subsequent operation: failure is never permission to relaunch.
        receipt = {'id': nonce, 'at': time.time(), 'ref': ref, 'branch': branch, 'worktree': w,
                   **pad_identity,
                   'terminal': handle if handle is not None else result['terminal']['handle'],
                   'terminal_incarnation_id': (terminal if handle is not None else result['terminal']).get('incarnationId'),
                   'terminal_selection': {'action': 'reuse' if handle is not None else 'create',
                                          'reason': reason, 'skipped_terminals': skipped},
                   'session_dir': str(session_dir), 'session_id': session_id,
                   'argv': argv, **c['_model_selection'],
                   'orca_status_extension': b.get('orca_status_extension'),
                   'untracked_files': untracked_files, 'untracked_count': untracked_count,
                   'preserved_tracked_files': tracked_files,
                   'receipt': result, 'prompt': str(prompt_path), 'overlay': str(overlay)}
        state.write(c, 'last-launch', receipt)
        # No native I/O in this commit section: acknowledgments serialize only
        # against publication, never against the slow launcher operation.
        with state.lock(c, 'launch-publication', wait_seconds=5, operation='launch'):
            launches = state.read(c, 'launches', {})
            launches[w['path']] = receipt
            state.write(c, 'launches', launches)
        preparation['stage'] = 'launched'
        state.write(c, 'launch-preparations', preparations)
        orca(c, 'worktree', 'set', '--worktree', 'id:' + w['id'], '--workspace-status', 'in-progress', '--comment', ref + ': fresh pinned builder launched')
        if c['hooks'].get('after_launch'):
            run(c['hooks']['after_launch'], w['path'])
        return state.read(c, 'last-launch')
