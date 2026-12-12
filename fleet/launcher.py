"""Explicit guarded fresh launches; reuse only a terminal at a verified shell prompt."""
from contextlib import contextmanager, ExitStack, nullcontext
from collections import deque
from pathlib import Path
import json
import os
import re
import shlex
import sys
import time
from uuid import uuid4
import yaml
from . import dispatcher, health, publication as publication_guard, snapshot, state
from .commands import CommandError, gh, orca, run
from .config import model_allowed
from .service_env import (LOADER_ENV_KEYS, builder_environment, check_builder_image,
                          check_builder_resets, require_session_id_support)


SESSION_START_TIMEOUT = 90


class _StartupUnconfirmed(ValueError):
    """A primary startup failure after canonical acceptance."""
    def __init__(self, message, receipt):
        super().__init__(message)
        self.receipt = receipt


def _session_started(events, session_id, slot):
    """Recognize OMP startup, not prompt submission or completed model work."""
    header = False
    for event in events:
        if event.get('type') == 'session':
            if header or event.get('id') != session_id or event.get('cwd') != slot:
                return False
            header = True
        elif header and event.get('type') == 'model_change' and event.get('model'):
            return True
    return False


def _wait_for_session_start(c, receipt):
    from .restart import _foreground

    incarnation = receipt['terminal_incarnation_id']
    if not isinstance(incarnation, str) or not incarnation.strip():
        return 'Orca did not return an exact terminal incarnation; reconcile the launch before retrying'
    session_id = receipt['session_id']
    worktree = receipt['worktree']
    slot = worktree['path']
    handle = receipt['terminal']
    directory = Path(receipt['session_dir'])
    linux = sys.platform.startswith('linux')
    deadline = time.monotonic() + SESSION_START_TIMEOUT
    journal_seen = False
    journal_error = None
    process = None
    suffix = f'_{session_id}.jsonl'
    while True:
        # Path.glob suppresses scan errors on Python 3.13+.
        with os.scandir(directory) as entries:
            logs = (entry.name for entry in entries if entry.name.endswith('.jsonl'))
            journal = next(logs, None)
            sole_match = journal is not None and journal.endswith(suffix) and next(logs, None) is None
        if sole_match:
            try:
                with (directory / journal).open('rb') as stream:
                    events = (json.loads(line.decode('utf-8')) for line in stream)
                    started = _session_started(events, session_id, slot)
            except OSError as exc:
                journal_error = exc
            except (ValueError, AttributeError):
                journal_error = None  # The readable journal may be incomplete.
            else:
                journal_error = None
                if started:
                    journal_seen = True
                    if not linux:
                        break
                    try:
                        process = _foreground(c, receipt, slot, handle)
                    except ValueError:
                        pass  # Foreground process evidence may be transiently unavailable.
                    else:
                        break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if journal_error is not None:
                raise journal_error
            if journal_seen:
                return (f'foreground identity unknown for omp session {session_id} after '
                        f'{SESSION_START_TIMEOUT:g}s; verify the pane is running stock omp')
            return (f'no startup evidence for omp session {session_id} after {SESSION_START_TIMEOUT:g}s; '
                    'verify the pane uses omp 19.4.2+')
        time.sleep(min(0.25, remaining))

    # Process routing identifies the handle, not the native pane incarnation.
    try:
        terminal = orca(c, 'terminal', 'show', '--terminal', handle, timeout=10)['terminal']
    except (CommandError, KeyError, TypeError):
        return 'Orca terminal identity unavailable after session startup; reconcile before retrying'
    if (not isinstance(terminal, dict) or terminal.get('handle') != handle
            or terminal.get('worktreeId') != worktree['id'] or terminal.get('incarnationId') != incarnation):
        return 'Orca terminal identity changed after session startup; reconcile before retrying'
    if not terminal.get('connected') or not terminal.get('writable') or terminal.get('orphaned'):
        return 'Orca terminal pane is unusable after session startup; reconcile before retrying'
    if process is not None:
        # The same shell incarnation can outlive OMP. Fence the native read without another wait.
        try:
            final = _foreground(c, receipt, slot, handle)
        except ValueError:
            final = None
        if final != process:
            return 'foreground OMP process exited or changed during startup verification; reconcile before retrying'
    return None


def _finalize_startup(c, receipt, failure):
    """Report one outcome and set the card independently of outcome storage."""
    details = [failure] if failure else []
    startup = 'launch_unconfirmed' if failure else 'session_started'
    try:
        state.record_launch_startup(c, receipt, startup)
    except OSError as exc:
        details.append('startup outcome write failed: ' + snapshot._collection_reason(exc))
    ref, worktree = receipt['ref'], receipt['worktree']['id']
    comment = 'builder startup unconfirmed' if details else 'fresh pinned builder launched'
    try:
        orca(c, 'worktree', 'set', '--worktree', 'id:' + worktree,
             '--workspace-status', 'todo' if details else 'in-progress', '--comment', f'{ref}: {comment}')
    except (OSError, CommandError, UnicodeDecodeError) as exc:
        if not details:
            raise
        details.append('worktree card update failed: ' + snapshot._collection_reason(exc))
    return details


def _publish_launch(c, receipt, preparation):
    """Publish canonical ownership and mark acceptance before updating the pointer."""
    launches = state.read(c, 'launches', {})
    slot = receipt['worktree']['path']
    warning = None
    try:
        last = state.read(c, 'last-launch', {})
        if not isinstance(last, dict) or (last and not all(
                isinstance(value, str) and value
                for value in (last['id'], last['terminal'], last['worktree']['path']))):
            raise ValueError('invalid last-launch receipt identity')
        orphan = state.last_launch_orphan(c, launches, last)
        if last and orphan is None and last['worktree']['path'] == slot:
            # A crash before updating last-launch must not resurrect the replaced receipt.
            receipt['superseded_last_launch_id'] = last['id']
    except (OSError, KeyError, TypeError, ValueError) as exc:
        # Auxiliary read or classification failure must not block canonical ownership.
        # Without the old pointer's identity, leave it untouched and release no hold.
        warning = 'last-launch.json pointer not classified: ' + snapshot._collection_reason(exc)
    launches[slot] = receipt
    state.write(c, 'launches', launches)
    preparation['stage'] = 'accepted'
    if warning is not None:
        return warning
    if orphan is None:
        try:
            state.write(c, 'last-launch', receipt)
        except OSError as exc:
            return 'last-launch.json pointer not updated: ' + snapshot._collection_reason(exc)
    return None


def _record_slot_locked(c, ledger, slot, receipt):
    records = state.read(c, ledger, {})
    if ledger == 'launch-preparations':
        prior = records.get(slot, {})
        if prior.get('launch_id') and prior['launch_id'] != receipt.get('launch_id'):
            unresolved = state.unresolved_launch_attempt(
                prior, state.read(c, 'launches', {}).get(slot, {}),
                state.read(c, 'reconciliations', {}))
            if unresolved is not None:
                raise ValueError(f"slot has unresolved launch attempt {unresolved['id']}; "
                                 'reconcile it before preparing another launch')
    records[slot] = receipt
    state.write(c, ledger, records)


def _record_slot(c, ledger, slot, receipt):
    with state.lock(c, ledger, wait_seconds=5):
        _record_slot_locked(c, ledger, slot, receipt)


class _LaunchHandoff(ExitStack):
    """Own the project lock until the exact pre-send reservation is written."""
    def __init__(self):
        super().__init__()
        self.dispatch = None
        self.warnings = []

    def acquire(self, c, operation):
        self.enter_context(state.lock(c, 'launcher', operation=operation,
                                      cleanup_failed=self._holder_cleanup_failed))

    def reserve(self, c, slot, attempt):
        # Never wait on a shared lock after the final shell observation.
        with state.lock(c, 'launch-preparations', cleanup_failed=self._holder_cleanup_failed):
            _record_slot_locked(c, 'launch-preparations', slot, attempt)
            self.dispatch = (attempt['launch_id'], attempt['terminal'])

    def warn_cleanup(self, name, error):
        self.warnings.append(name + ' lock cleanup failed: ' + snapshot._collection_reason(error))

    def _holder_cleanup_failed(self, name, error):
        # Holder sidecars are diagnostics; reservation records are ownership.
        if self.dispatch is None:
            raise error
        self.warn_cleanup(name, error)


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
def _preparation_receipt(c, ref, warnings):
    """Keep preparation failures distinct from receipts that may own a session."""
    preparation = {}
    try:
        yield preparation
    except Exception as exc:
        if not preparation or isinstance(exc, _StartupUnconfirmed):
            raise
        attempted = preparation.get('stage') in ('launch-attempted', 'accepted')
        accepted = preparation.get('stage') == 'accepted'
        guidance = ('inspect launch and terminal receipts; do not retry blindly' if attempted else
                    'no builder input sent; inspect prepared slot and hooks, then retry fleet launch '
                    'for this ref and slot after admission recovers')
        failure_reason = snapshot._collection_reason(exc)
        receipt_name = ('launches.json receipt and per-slot startup outcome' if accepted
                        else 'launch-preparations receipt and launches.json')
        if not attempted:
            preparation['safe_state'] = 'no-builder-input-sent'
            preparation.update(at=time.time(), ref=ref, failure=type(exc).__name__,
                               failure_reason=failure_reason, retry_guidance=guidance)
            for key in ('command', 'stderr'):
                detail = getattr(exc, key, None)
                if detail:
                    preparation[key] = detail
            try:
                _record_slot(c, 'launch-preparations', preparation['slot'], preparation)
            except (OSError, ValueError) as journal_error:
                failure_reason += '; preparation diagnostic write failed: ' + snapshot._collection_reason(journal_error)
        message = f'{failure_reason}; {guidance} ({receipt_name})'
        if attempted:
            terminal = preparation.get('terminal') or 'not returned; inspect the slot'
            message += f"; launch {preparation['launch_id']}; terminal {terminal}"
        for key in ('command', 'stderr'):
            if detail := getattr(exc, key, None):
                message += f'; {key}: {detail}'
        if warnings:
            message += '; ' + '; '.join(warnings)
        if isinstance(exc, state.LauncherBusy) and not attempted:
            raise state.LauncherBusy(message) from exc
        if isinstance(exc, ValueError):
            raise ValueError(message) from exc
        if isinstance(exc, OSError) and attempted:
            raise OSError(message) from exc
        if isinstance(exc, CommandError):
            error = CommandError(message, code=exc.code)
            for key in ('command', 'stderr'):
                if detail := getattr(exc, key, None):
                    setattr(error, key, detail)
            raise error from exc
        exc.add_note(f'{guidance} ({receipt_name})')
        raise


def _untracked(slot):
    paths = run(['git', 'ls-files', '--others', '--exclude-standard', '-z'], slot, text=False)
    names = [os.fsdecode(path) for path in paths.split(b'\0') if path]
    return names[:50], len(names)


def _rules_after_checkout(c, slot, destination):
    """Resolve the rules file against the target tree plus preserved user files."""
    root = Path(slot).resolve()
    path = root / c['builder']['rules_file']

    def entry(tree, relative):
        data = run(['git', 'ls-tree', '-z', tree, '--', str(relative)], slot, text=False)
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
                                       slot, text=False))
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
                                      '--', str(relative)], slot, text=False))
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


def _prepare_branch(c, ref, item, slot, *, dry_run=False, keep_uncommitted=False):
    """Check preparation without switching a live session's branch during preflight."""
    current = run(['git', 'branch', '--show-current'], slot).strip()
    if not current:
        raise ValueError('launch withheld: slot has detached HEAD')
    previous = state.read(c, 'launches', {}).get(slot, {})
    same_ref = previous.get('ref') == ref
    if keep_uncommitted and not same_ref:
        raise ValueError('uncommitted work can only be kept for the current launch ref')
    if not keep_uncommitted and run(['git', 'status', '--porcelain', '--untracked-files=no'], slot).strip():
        raise ValueError('launch withheld: slot has uncommitted tracked work')
    if same_ref or re.match(re.escape(ref.lower()) + r'(?:-|$)', current.lower()):
        if dry_run and c.get('builder', {}).get('rules_file'):
            if keep_uncommitted:
                if not (Path(slot) / c['builder']['rules_file']).is_file():
                    raise ValueError('configured project rules_file is absent in preserved worktree')
            else:
                _rules_after_checkout(c, slot, 'HEAD')
        return current
    run(['git', 'fetch', '--prune', 'origin'], slot)
    # Untracked user files are allowed, unless the target checkout would overwrite them.
    if run(['git', 'rev-list', 'HEAD', '--not', '--remotes=origin'], slot).strip():
        # Squash/rebase publication may outlive the deleted origin task ref.
        head = run(['git', 'rev-parse', 'HEAD'], slot).strip()
        published = gh(c, 'pr', 'list', '--repo', c['repo'], '--state', 'merged',
                       '--head', current, '--limit', '1', '--json', 'headRefOid')
        if not published or published[0].get('headRefOid') != head:
            raise ValueError('launch withheld: current branch has unpushed work')
    slug = re.sub(r'[^a-z0-9]+', '-', item['title'].lower()).strip('-')[:80].rstrip('-')
    base = ref.lower() + ('-' + slug if slug else '')
    refs = set(run(['git', 'for-each-ref', '--format=%(refname)',
                    'refs/heads/', 'refs/remotes/origin/'], slot).splitlines())
    branch = base
    suffix = 1
    while True:
        local = 'refs/heads/' + branch
        remote = 'refs/remotes/origin/' + branch
        target = local if local in refs else remote if remote in refs else None
        # An unused prepared branch can equal main without ever being published.
        # PR state also recognizes squash/rebase merges without guessing ancestry.
        merged = bool(gh(c, 'pr', 'list', '--repo', c['repo'], '--state', 'merged',
                         '--head', branch, '--limit', '1', '--json', 'number'))
        if merged:
            suffix += 1
            branch = f'{base}-{suffix}'
            continue
        if local in refs:
            owner = run(['git', 'for-each-ref', '--format=%(worktreepath)', local], slot).strip()
            if owner and Path(owner).resolve() != Path(slot).resolve():
                raise ValueError('launch withheld: task branch is checked out in another worktree')
        if target and run(['git', 'rev-list', target, '--not', '--remotes=origin'], slot).strip():
            raise ValueError('launch withheld: existing task branch has unpushed work')
        if local in refs and remote in refs:
            if run(['git', 'rev-list', remote, '--not', local], slot).strip():
                raise ValueError('launch withheld: existing task branch is behind or diverged from origin')
        destination = target or 'origin/main'
        run(['git', 'read-tree', '--dry-run', '-m', '-u', 'HEAD', destination], slot)
        if dry_run:
            if c.get('builder', {}).get('rules_file'):
                _rules_after_checkout(c, slot, destination)
            break
        if target is None:
            run(['git', 'switch', '--no-track', '-c', branch, 'origin/main'], slot)
            break
        if local in refs:
            run(['git', 'switch', branch], slot)
        else:
            run(['git', 'switch', '--track', '-c', branch, 'origin/' + branch], slot)
        break
    return branch


def launch(c, ref, slot=None, *, model=None, thinking=None, _project_lock=None,
           _replacement_omp=None, _keep_uncommitted=False):
    if not re.fullmatch(r'[A-Z]+-\d+', ref):
        raise ValueError('expected uppercase Pad reference, e.g. TASK-123')
    if _keep_uncommitted and _project_lock is None:
        raise ValueError('keeping uncommitted work requires guarded same-task relaunch')
    if c.get('publication', {}).get('mode') == 'auto_merge':
        protection = publication_guard.guard(c)
        if protection.get('verified') is not True:
            raise ValueError('launch withheld: ' + protection['reason'])
    handoff = _LaunchHandoff() if _project_lock is None else _project_lock
    warnings = handoff.warnings
    project_lock = handoff if _project_lock is None else nullcontext()
    with _preparation_receipt(c, ref, warnings) as preparation, ExitStack() as lease, project_lock:
        preparation_started_at = time.time()

        def lock_cleanup_failed(name, error):
            if preparation.get('stage') != 'accepted':
                raise error
            handoff.warn_cleanup(name, error)

        if slot:
            slot = str(Path(slot).expanduser().resolve())
            if slot not in c['builder']['slots']:
                raise ValueError('requested slot is not in builder.slots')
            if _project_lock is None:
                lease.enter_context(state.slot_lock(c, slot, wait_seconds=15, operation='launch',
                                                     cleanup_failed=lock_cleanup_failed))
        if _project_lock is None:
            handoff.acquire(c, 'launch')
        c = resolve_model(c, ref, model=model, thinking=thinking)
        s = snapshot.collect(c)
        inventory = s.get('inventory', {})
        occupied = {b['path'] for b in inventory.get('builders', []) if health.active(b)}
        slots = c['builder']['slots']
        chosen = str(Path(slot).expanduser().resolve()) if slot else next(
            (p for p in slots if p not in occupied and Path(p).is_dir()
             and not dispatcher.receipt_reasons(c, inventory, p)), None)
        if chosen and chosen not in slots:
            raise ValueError('requested slot is not in builder.slots')
        admission = snapshot.may_start(c, s)
        if s.get('inventory') and not s['inventory'].get('errors'):
            requested = chosen
            admission['reasons'].extend(dispatcher.duplicate_reasons(
                ref, dispatcher.assignments(c, s['inventory']), requested))
            if requested in c['builder']['slots']:
                if any(b['path'] == requested and health.active(b) for b in s['inventory']['builders']):
                    admission['reasons'].append('slot has a live or unconfirmed omp session; finish it first')
                admission['reasons'].extend(dispatcher.receipt_reasons(c, inventory, requested))
            admission['may_start'] = not admission['reasons']
        if not admission['may_start']:
            raise ValueError('launch withheld: ' + '; '.join(admission['reasons']))
        orca(c, 'terminal', 'show', '--terminal', c['coordinator']['terminal'])
        orca(c, 'orchestration', 'run-show', '--id', c['coordinator']['run'])
        if chosen is None:
            chosen = next((p for p in slots if not Path(p).exists()
                           and not dispatcher.receipt_reasons(c, inventory, p)), None)
            if chosen is None:
                raise ValueError('no free configured slot')
        if not slot:
            lease.enter_context(state.slot_lock(c, chosen, operation='launch',
                                                 cleanup_failed=lock_cleanup_failed))
            # A prior launch can finish startup and release this lease after
            # inventory captured its old shell. Do not prepare from that frame.
            inventory = health.collect(c)
            if inventory.get('errors'):
                raise ValueError('slot inventory unavailable after acquiring launch lease')
        if any(b['path'] == chosen and health.active(b) for b in inventory['builders']):
            raise ValueError('slot has a live or unconfirmed omp session; finish it first')
        item = dispatcher.check_launch(c, ref, inventory, chosen)
        existing = Path(chosen).is_dir()
        if _replacement_omp is None:
            executable, image = require_session_id_support(cwd=chosen if existing else c['root'])
        else:
            executable, image = _replacement_omp
            check_builder_image(executable, image)
        shells = []
        skipped = []
        if existing:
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
            # Creation only when the configured slot path is absent. Name must match.
            preparation.update(slot=chosen, stage='preparation-attempted', action='worktree-create')
            if c['hooks'].get('before_launch'):
                run(c['hooks']['before_launch'], c['root'])
            created = orca(c, 'worktree', 'create', '--repo', 'id:' + c['orca_repo_id'], '--name', Path(chosen).name,
                           '--no-parent', '--setup', 'run')['worktree']
            w = {'id': created['id'], 'path': created['path']}
            preparation['worktree'] = w
            if w['path'] != chosen:
                raise ValueError('Orca created a different slot path; inspect it before retrying')
        if existing and c['hooks'].get('before_launch'):
            preparation.update(slot=w['path'], worktree=w, stage='preparation-attempted', action='before-launch-hook')
            run(c['hooks']['before_launch'], w['path'])
        preparation.update(slot=w['path'], worktree=w, stage='prepared')
        preparation.update(stage='preparation-attempted', action='task-branch')
        untracked_files, untracked_count = _untracked(w['path'])
        branch = _prepare_branch(c, ref, item, w['path'], **(
            {'keep_uncommitted': True} if _keep_uncommitted else {}))
        tracked_files = _tracked(w['path']) if _keep_uncommitted else []
        w = dict(w, branch=branch)
        preparation.update(worktree=w, branch=branch, stage='prepared')
        fresh = snapshot.collect(c)
        admission = snapshot.may_start(c, fresh)
        preparation['admission'] = admission
        if not admission['may_start']:
            raise ValueError('launch withheld after preparation: ' + '; '.join(admission['reasons']))
        if any(b['path'] == w['path'] and health.active(b) for b in fresh['inventory']['builders']):
            raise ValueError('slot has a live or unconfirmed omp session; launch withheld')
        if any(not b.get('incarnation_id') for b in fresh['inventory']['builders'] if b['path'] == w['path']):
            raise ValueError('slot terminal incarnation is unknown; launch withheld')
        before = sorted((b['terminal'], str(b.get('incarnation_id'))) for b in inventory['builders'] if b['path'] == w['path'])
        after = sorted((b['terminal'], str(b.get('incarnation_id'))) for b in fresh['inventory']['builders'] if b['path'] == w['path'])
        if before != after:
            raise ValueError('slot terminal identity changed during preparation; launch withheld')
        dispatcher.check_launch(c, ref, fresh['inventory'], w['path'])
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
        prompt = f'''Pad-Ref: {ref}
Fresh builder session for {c['repo']} in {w['path']}. Read {rules} first.
{c['_model_selection']['model_description']}
Prepared task branch: {branch}. Publish this task from this branch.
{untracked_notice}
{preserved_notice}Run pad --workspace {shlex.quote(c['pad_workspace'])} item show {ref}; read all handoff comments and continue the exact task.
Never create extra git worktrees. {publish_instruction}
Open the durable task thread before working: {thread_command}
Never bind this builder terminal to an orchestration Run. Keep terminal identity for thread replies and inbox delivery.
Use the following durable command only for ordinary progress/PARK reports, not decisions or FRESH-READY; never use terminal input:
{shlex.quote(c['orca'])} orchestration send --to run:{c['coordinator']['run']} --type status --subject "{ref}: report" --body "<evidence and outcome>"
Decision requests use EXACTLY ONE channel: fleet thread question {ref}, with the same --config as thread open. It sends the native type question to run:{c['coordinator']['run']} itself; NEVER also send a direct orca send/ask/question for the same decision. Follow-ups use reply/status in the same pending native subthread, not a new direct question. Use fleet thread wait {ref} --timeout 600 for replies and fleet thread result {ref} for the final outcome, with the same --config. Ordinary direct reports use --type status only.
After recording a pending decision and finishing unaffected work, you may end your turn. With supervisor delivery and coordinator.builder_wake enabled, Fleet wakes your positively idle empty-composer pane when Main replies. On wake use the same --config for thread check {ref}, then thread wait {ref} --timeout 600 to read and record the decision before continuing; thread check alone does not read replies. Never settle an unanswered decision or send input to your own terminal.
For release-ready, review, CI-failure or result reports that need Main action, use fleet --config CONFIG thread report {ref} --kind release_ready|review_request|ci_failed|result --pr N --head FULL_SHA "text" (choose one kind; same config as thread open). This sends one typed question, not an ordinary status; await its reply with thread wait. Do not also send thread question or a direct question for the same ask. Typed result asks do not settle the task; thread result remains the final settlement.
If Main authorizes continuing after thread result, run fleet --config CONFIG thread reopen {ref} --authorized-by MSG_ID [--reason TEXT] before any new question, using the same config as thread open; never fall back to direct Run questions.
After merge and a later concrete next-piece handoff, settle the primary thread with thread result. Then make {ready_command} [--body TEXT] your last lane action and stop; replace NEXT with the next ref. This is the only FRESH-READY channel, never raw orca send. It requires work merged after this launch and a concrete handoff after that merge, including for the same ref; inherited boundaries and Pad done alone are insufficient. The idempotent ready receipt records the native message ID and its Pad comment; ambiguous sends forbid duplicates. Ready reports do not schedule launches: Main approves the fresh launch.
Investigation-only exception: mark the canonical thread result with a standalone `No-PR: reason` line and set the finished Pad task done. A settled exact-launch result after launch then qualifies ready/needs-next without a PR; ready still requires a concrete handoff on NEXT strictly after settlement (including same-ref). Main-recorded exact-launch no-PR retirement evidence also qualifies. Never claim a PR was published; all publication and idle/session/ownership guards remain.
FRESH-READY sends a native question requesting Main's launch ruling and wakes its decision-filtered wait. Main replies in that native thread; stop after sending, without waiting for that reply. Existing sent ready receipts remain valid; never resend on upgrade.
If the task is complete but no concrete next ref exists, settle with thread result, then use {needs_next_command} as your last lane action and end your turn. It verifies a new merged PR after launch or an explicit pushed-WIP park completion, sends one NEEDS-NEXT-REF question to Main, and never schedules a launch. Do not substitute a status report.
After a successful ready report, end your turn with a final message and do nothing else: no further tool calls, no background jobs, and never a job that waits on your own terminal/idle state or sends input to your own terminal. Main (or the owner) retires the idle session via the documented retirement path.
An inbox send is durable enqueue, NOT a guaranteed new agent turn. While you own an open PR, MUST keep fleet watch-pr PR --timeout 540 armed as a background job with a separate Bash tool `timeout` of 600 seconds and the same --config as thread open. On omp 19.4.10 or later, start it with `cmd &` instead of the removed `async` flag; on older omp, use `async`. If the effective Bash tool cap is below 600 seconds, round it down to a whole-second deadline and set the watch's `--timeout` to that deadline minus 60 if the result is at least 30, otherwise half the deadline rounded down (minimum 1); if the deadline is below 2 seconds, resolve the tool limit before starting. Process each event and the steering checkpoint below before re-arming after every completion (including timeout/error) until merged or closed. Exception: event superseded means a newer watch owns the same repo/PR/terminal; do not re-arm the older job. PR/check/comment/review/merge-group relays go to Main only; watch-pr retains builder visibility. Never rely on retired pr-wait.sh scripts or single-workflow gh run watch alone; never poll with model turns.
Stop looping on watch-pr event merged or closed (exit 0), including already-terminal PRs. Event github_budget_deferred (exit 5) carries Unix until: wait until that reset in bounded async segments with steering checkpoints before re-arming. Fresh supervisor snapshots serve watches without GitHub calls; --debug shows source/fallback reason and counters.
Run anything that can exceed a few minutes (test suites, evals, profilers) as a background job (in the Bash tool on omp 19.4.10 or later, start it with `cmd &` instead of the removed `async` flag; on older omp, use `async`) with an explicit timeout sized to the expected runtime plus margin, and process its completion when it wakes you. The long job itself may run longer than 600 seconds; EVERY foreground/background inbox or CI wait segment, including wait-tool calls and watch-pr timeouts, MUST be at most 600 seconds (10 minutes). Bound each wait, not total job runtime. On a background job timeout or no progress, inspect (output size, stack/py-spy, logs) before re-running; a timeout is evidence, not a retry signal. Background jobs are exempt from the stalled alert, so the explicit job timeout is the hang detector.
Between EVERY wait segment and at natural work checkpoints, run: {check_command}
This returns one JSON object per pending Fleet-managed steering message per line (empty output means none), scoped to your current launch/attempt; reading does NOT acknowledge it. Process each message BEFORE acknowledging its token with: {check_command} --ack TOKEN
On exit 4 / "launcher busy", retry later (about 60s); never loop tightly. Normal thread check does not take the launcher lock. If acknowledgement reports "launch changed; re-run check", inspect the current launch with a fresh check; never reuse a stale token.
If acknowledgement exits 4 / "launch publishing; retry", its tiny publication lock was busy for 5s; retry later, never tightly. Read-only check never takes that lock.
Do not re-wait before acting on received instructions/events. Also inspect ALL other native inbox message types at natural checkpoints: thread check covers only Fleet-managed steering, does not consume native mail, and does not replace thread wait for decision replies or native inbox inspection for other mail. Acknowledgment records processing, not mere reading. Sender IDs are advisory, not authentication. Priority steering is refused BEFORE side effects: the stock interrupt probe injected text into a running child's PTY, not structured steering, so no safe stock path is proven. Normal steering never uses terminal input. These bounded waits plus actionable checkpoints are event-driven, not repeated model-turn status polling, and override any older foreground-only or longer-wait instruction in the footer.
Plan fresh-context handoffs at clean commit or major review boundaries. The session turn ceiling is advisory: keep working and watching any open PR until Main can cover it and approves a cooperative PARK on this ref, or until ordinary FRESH-READY completion. Keep the same branch and PR; put the full pushed head, review/CI state, pending gates, and first action on Pad. Do not interrupt work, freeze the PR, or park with an unanswered decision.
If Main uses the sanctioned emergency `fleet thread stop {ref} --reason TEXT`, process its journaled STOP through {check_command} before acknowledging the token. Do not resume interrupted work unless Main tells you to. Normal steering and PARK remain cooperative; builders never interrupt other lanes.
On a durable PARK request: finish your current step, commit and push WIP to this task branch, and write a concrete Pad resume-note comment on {ref}. Make {parked_command} --resume-note COMMENT_ID your last lane action, then end your turn: no further tool calls or background jobs, never wait on your own terminal/idle state or send input to your own terminal. It verifies a clean tree and remote branch head, records explicit park completion without a merge, and reports PARKED to Main. Main may retire and reassign the slot; resuming work requires a Main-confirmed fresh session. This replaces older raw-status-only PARK instructions in a project footer.
{b['footer']}
'''
        if auto_merge:
            release = publication.get('release', 'main')
            if release == 'none':
                release_policy = f'''After independent review of the final current head, post its PASS with the full exact head SHA on the PR. Immediately after that exact-head PASS is posted, the builder must arm with {arm_command}, without waiting for CI or the configured Review App to finish. Do not send a release_ready report, request Main RELEASE, or wait for a Main release ruling; publication.release=none overrides those release/report waits, not ordinary task decisions or steering.
GitHub itself must enforce the configured Review App's exact-head APPROVE, App-bound app-approval (which subsumes codex-review in native queue mode; non-queue mode also requires codex-review), and producer-bound required CI through the configured required rules before actual merge. Arming is not approval or proof those gates passed; pending CI/App gates are expected when arming. Respect the configured hold label and any veto: do not arm while either is present, never alter the hold label, and never bypass required rules.
Record the actual actor who armed auto-merge on Pad with the PR/full head SHA and the posted independent PASS evidence.'''
            else:
                release_policy = f'''After independent review and green CI, send the typed fleet --config CONFIG thread report {ref} --kind release_ready --pr N --head FULL_SHA "evidence" for the exact PR and full current head SHA; wait for Main's decision in that native thread. Generic checks_conclusion is never proof of eligibility.
Main must verify the configured GitHub App's successful check on the exact current head and its exact-head APPROVE evidence, green required CI, and no configured hold label or veto. Only Main may issue RELEASE for that exact PR/head; MERGE GO is not authorization in this mode.
Only after that exact-head Main RELEASE, the builder or Main may arm with {arm_command}. Record the actual actor who armed auto-merge on Pad with the PR/head and release evidence.
Any push invalidates the release; obtain fresh independent review, green CI and Main RELEASE for the new head before arming again.'''
            prompt += f'''
PUBLICATION POLICY — auto_merge (overrides ALL conflicting project rules, the rules file, appended footer, handoff comments and earlier self-publish/merge instructions):
Configured review GitHub App slug: {json.dumps(publication['review_app'])}; hold label: {json.dumps(publication.get('hold_label', 'hold'))}; merge method: {publication.get('merge_method', 'squash')}; effective publication.release: {release}.
{release_policy}
Arming MUST use the guarded Fleet command above; it revalidates live operator-visible protection and uses only the separate Builder App token. Never substitute raw GitHub auto-merge commands, direct-merge, --admin, project footer bypasses, or add/remove/change the hold label.
Before ANY push after auto-merge has been armed (including fixes, rebases, force-pushes and PARK/WIP pushes), disarm native auto-merge and remove the PR from any merge queue. Verify from GitHub's native state that both the auto-merge request and any queue entry are absent BEFORE pushing; if removal cannot be verified, do not push. Never leave auto-merge armed across an unreviewed push. After pushing, obtain independent review of the new exact head and post its PASS with the full head SHA on the PR, then satisfy the configured release policy above before re-arming.
Auto-merge armed or queued is not completion. Keep watch-pr armed and process events until the PR is actually merged or closed; only that observed terminal outcome completes the publication watch, and a closed-unmerged PR must be reported as such, never as merged.
'''
        path = state.directory(c)
        nonce = str(time.time_ns())
        prompt_path = path / ('prompt-' + nonce + '.txt')
        overlay = path / ('omp-' + nonce + '.yml')
        role_model = f"{b['resolved_model']}:{b['thinking']}"
        overlay.write_text(yaml.safe_dump({'autoResume': False, 'extendedContext': False,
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
        probe_env = builder_environment()
        loader = ''.join(f'{key}={shlex.quote(probe_env[key])} '
                         for key in LOADER_ENV_KEYS if key in probe_env)
        check_builder_resets(overlay, cwd=w['path'], env=probe_env, executable=executable, identity=image)
        prompt_path.write_text(prompt)
        prompt_path.chmod(0o600)
        session_dir = path / ('sessions-' + nonce)
        session_dir.mkdir(mode=0o700)
        session_id = str(uuid4())
        argv = [executable, '--model', b['model'], '--thinking', b['thinking'], '--config', str(overlay),
                '--session-dir', str(session_dir), '--session-id', session_id, '@' + str(prompt_path)]
        identity = ':'.join(map(str, image))
        invocation = shlex.join(
            [sys.executable, '-I', str(Path(__file__).with_name('service_env.py').resolve()),
             '--exec-builder', identity, *argv])
        # Clear old exports for this child only, then supply the filtered values.
        command = (f'cd -- {shlex.quote(w["path"])} && '
                   f'(unset {" ".join(LOADER_ENV_KEYS)} && {loader}exec {invocation})')
        handle = None
        terminal = None
        reason = 'no_ready_shell'
        authority = state.launch_authority_name(w['path'])
        # Shared ledger locks protect only local I/O. Exact-slot authority stays
        # held across final proof, dispatch and canonical ownership publication.
        with state.lock(c, authority, operation='launch', cleanup_failed=lock_cleanup_failed):
            if shells:
                candidate = shells[0]['terminal']
                terminal = orca(c, 'terminal', 'show', '--terminal', candidate)['terminal']
                latest = orca(c, 'terminal', 'read', '--terminal', candidate, '--screen')['terminal']
                if (terminal.get('handle') != candidate or not terminal.get('connected') or terminal.get('orphaned') or
                        not terminal.get('writable') or terminal.get('worktreeId') != w['id'] or
                        not shells[0].get('incarnation_id') or terminal.get('incarnationId') != shells[0]['incarnation_id'] or
                        not health.shell_ready(latest)):
                    raise ValueError('slot terminal is no longer a ready shell; launch withheld')
                binding = health.binding(c, candidate)
                if binding['state'] == 'none':
                    handle = candidate
                else:
                    skipped.append({'terminal': candidate, 'binding': binding})
            attempt = {**preparation, 'ref': ref, 'stage': 'launch-attempted',
                       'started_at': preparation_started_at, 'launch_id': nonce,
                       'terminal': handle,
                       'terminal_incarnation_id': terminal['incarnationId'] if handle is not None else None,
                       'argv': argv, 'session_id': session_id, 'session_dir': str(session_dir),
                       'prompt': str(prompt_path), 'overlay': str(overlay), 'omp_identity': identity}
            handoff.reserve(c, w['path'], attempt)
            preparation.update(attempt)
            handoff.close()
            if handle is not None:
                reason = 'ready_unbound_shell'
                result = orca(c, 'terminal', 'send', '--terminal', handle, '--text', command, '--enter')
            else:
                if skipped:
                    reason = 'run_bound' if any(t['binding']['state'] == 'bound' for t in skipped) else 'binding_unknown'
                result = orca(c, 'terminal', 'create', '--worktree', 'id:' + w['id'], '--title', ref + ' builder', '--command', command)
            # Publish ownership before waiting: a fast builder may open its thread now.
            receipt = {'id': nonce, 'at': time.time(), 'ref': ref, 'branch': branch, 'worktree': w,
                       'terminal': handle if handle is not None else result['terminal']['handle'],
                       'terminal_incarnation_id': (terminal if handle is not None else result['terminal']).get('incarnationId'),
                       'terminal_selection': {'action': 'reuse' if handle is not None else 'create',
                                              'reason': reason, 'skipped_terminals': skipped},
                       'session_dir': str(session_dir), 'session_id': session_id, 'startup': 'pending',
                       'argv': argv, 'omp_identity': identity, **c['_model_selection'],
                       'orca_status_extension': b.get('orca_status_extension'),
                       'untracked_files': untracked_files, 'untracked_count': untracked_count,
                       'preserved_tracked_files': tracked_files,
                       'receipt': result, 'prompt': str(prompt_path), 'overlay': str(overlay)}
            preparation.update(terminal=receipt['terminal'],
                               terminal_incarnation_id=receipt['terminal_incarnation_id'])
            handoff.dispatch = (nonce, receipt['terminal'])
            with state.lock(c, 'launch-publication', wait_seconds=5, operation='launch',
                            cleanup_failed=lock_cleanup_failed):
                if warning := _publish_launch(c, receipt, preparation):
                    warnings.append(warning)
        try:
            failure = _wait_for_session_start(c, receipt)
        except OSError as exc:
            failure = 'startup proof I/O failed: ' + snapshot._collection_reason(exc)
        except UnicodeDecodeError as exc:
            failure = 'startup proof output was not valid UTF-8: ' + snapshot._collection_reason(exc)
        if details := _finalize_startup(c, receipt, failure):
            lease.close()
            details.extend(warnings)
            details.append(f"do not retry blindly; inspect launches.json receipt {nonce}, "
                           f"terminal {receipt['terminal']} and per-slot startup outcome")
            raise _StartupUnconfirmed('launch_unconfirmed: ' + '; '.join(details), receipt)
        if c['hooks'].get('after_launch'):
            run(c['hooks']['after_launch'], w['path'])
        lease.close()
        return {**receipt, 'startup': 'session_started', **({'warnings': warnings} if warnings else {})}
