"""One-time import from an isolated, quiesced copy of the legacy state."""
from hashlib import sha256
import json
import math
from pathlib import Path
import re

from . import health, lanelog, parking, state
from .commands import CommandError


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _object(c, name):
    value = state.read(c, name, {})
    if not isinstance(value, dict):
        raise ValueError(f'{name} is not an object')
    return value


def _rows(c, name):
    rows = _object(c, name)
    if any(not isinstance(row, dict) for row in rows.values()):
        raise ValueError(f'{name} contains a malformed receipt')
    return rows


def _launch_path(row):
    tree = row.get('worktree')
    return tree.get('path') if isinstance(tree, dict) else None


def _time(value):
    return type(value) in (int, float) and 0 < value < math.inf


def _accepted(launch):
    receipt = launch.get('receipt', {})
    selection = launch.get('terminal_selection', {})
    if not isinstance(receipt, dict) or not isinstance(selection, dict):
        return False
    if not all(map(_text, _identity(launch).values())):
        return False
    if selection.get('action') == 'reuse':
        sent = receipt.get('send')
        return (isinstance(sent, dict) and sent.get('accepted') is True
                and sent.get('handle') == launch['terminal'])
    if selection.get('action') == 'create':
        terminal = receipt.get('terminal')
        return (isinstance(terminal, dict) and terminal.get('handle') == launch['terminal']
                and terminal.get('incarnationId') == launch['terminal_incarnation_id'])
    return False


def _same_session(prep, launch):
    return (_text(launch.get('id')) and _text(launch.get('session_id'))
            and prep.get('session_id') == launch['session_id'] and prep.get('ref') == launch.get('ref'))


def _released(receipt, launch):
    return (receipt.get('retired') is True
            and receipt.get('stage') in ('shell-verified', 'launch-attempted', 'launched')
            and all(_text(launch.get(key)) for key in ('id', 'terminal', 'terminal_incarnation_id'))
            and receipt.get('launch_id') == launch['id']
            and receipt.get('terminal') == launch['terminal']
            and receipt.get('terminal_incarnation_id') == launch['terminal_incarnation_id'])


def _collect(c, slot):
    launch = _rows(c, 'launches').get(slot, {})
    pointer = _object(c, 'last-launch')
    if _text(_launch_path(pointer)) and _launch_path(pointer) != slot:
        pointer = {}
    prep = _rows(c, 'launch-preparations').get(slot, {})
    retired = _rows(c, 'retirements').get(slot, {})
    reconciled = {key: row for key, row in _rows(c, 'reconciliations').items()
                  if row.get('slot') in (None, slot) or key in (launch.get('id'), pointer.get('id'))}
    parks = {key: row for key, row in _rows(c, 'parks').items()
             if row.get('slot') in (None, slot) or key in (launch.get('id'), pointer.get('id'))}
    return {'launches': launch, 'last-launch': pointer, 'launch-preparations': prep,
            'retirements': retired, 'reconciliations': reconciled, 'parks': parks}


def _summary(row):
    # Retain exact correlation and a digest of the original evidence without copying
    # commands, raw PTY data, prompts, arbitrary evidence prose or environments.
    fields = ('id', 'launch_id', 'next_launch_id', 'session_id', 'ref', 'terminal',
              'terminal_incarnation_id', 'stage', 'safe_state', 'resume_note')
    summary = {key: row[key] for key in fields if _text(row.get(key))}
    if isinstance(session := row.get('session'), dict) and _text(session.get('id')):
        summary.setdefault('session_id', session['id'])
    if isinstance(tree := row.get('worktree'), dict):
        for key in ('id', 'path'):
            if _text(tree.get(key)):
                summary['worktree_' + key] = tree[key]
    if isinstance(cleanup := row.get('residue_cleanup'), dict) and _text(cleanup.get('stage')):
        summary['cleanup_stage'] = cleanup['stage']
    summary['digest'] = sha256(json.dumps(row, sort_keys=True).encode('ascii')).hexdigest()
    return summary


def _evidence(rows, reasons):
    claims = {name: _summary(row) for name, row in rows.items()
              if row and name not in ('parks', 'reconciliations')}
    for name in ('parks', 'reconciliations'):
        if rows[name]:
            claims[name] = {key: _summary(row) for key, row in rows[name].items()}
    return {'claims': claims, 'reasons': reasons}


def _pending(slot, rows):
    launch, pointer = rows['launches'], rows['last-launch']
    prep, retirement = rows['launch-preparations'], rows['retirements']
    reasons = []
    accepted = bool(_launch_path(launch) == slot and _same_session(prep, launch) and _accepted(launch)
                    and (not pointer or pointer == launch or _released(retirement, pointer)))
    if prep and not (
        (prep.get('slot') == slot and not prep.get('session_id')
         and (prep.get('stage') == 'prepared' or (prep.get('stage') == 'preparation-attempted'
              and prep.get('safe_state') == 'no-builder-input-sent')))
        or (prep.get('slot') == slot and prep.get('stage') in ('launch-attempted', 'launched') and accepted)
    ):
        reasons.append('unsettled or unclassified launch preparation')
    if retirement:
        stage = retirement.get('stage')
        cleanup = retirement.get('residue_cleanup', {})
        if isinstance(cleanup, dict) and cleanup.get('stage') == 'input-attempted':
            reasons.append('legacy Ctrl-U input was journaled without a clean outcome')
        elif (not isinstance(cleanup, dict) or (cleanup and cleanup.get('stage') != 'clean-prompt-verified')
              or stage not in ('shell-verified', 'launch-attempted', 'launched')
              or retirement.get('retired') is not True):
            reasons.append('legacy exit or residue is unresolved')
        elif stage == 'launched':
            # The legacy writer publishes this together with its successful successor ID.
            # Later ordinary launches do not supersede that historical outcome.
            if (not _text(retirement.get('launch_id')) or not _text(retirement.get('next_launch_id'))
                    or retirement['next_launch_id'] == retirement['launch_id']):
                reasons.append('completed replacement lacks a recorded successor')
        elif stage == 'launch-attempted':
            # A later canonical receipt can overwrite the replacement's preparation.
            reasons.append('legacy replacement dispatch lacks its own recorded outcome')
    return reasons


def _request(launch):
    argv = launch.get('argv')
    journal_dir, session_id = launch.get('session_dir'), launch.get('session_id')
    # Only import the invocation shape written by the legacy launcher. No command
    # strings, arbitrary args or reconstructed executable proofs belong here.
    if (not isinstance(argv, list) or len(argv) != 12 or not all(_text(arg) for arg in argv)
            or argv[1:11:2] != ['--model', '--thinking', '--config', '--session-dir', '--session-id']
            or not Path(argv[0]).is_absolute() or not _text(journal_dir)
            or argv[6] != launch.get('overlay') or argv[8] != journal_dir or argv[10] != session_id
            or not _text(launch.get('prompt')) or argv[11] != '@' + launch['prompt']):
        return None
    return {'argv': argv, 'journal_dir': journal_dir,
            'authority': {'source': 'legacy-launch-receipt', 'executable': argv[0]}}


def _identity(launch):
    return {'launch_id': launch.get('id'), 'ref': launch.get('ref'),
            'session_id': launch.get('session_id'), 'terminal': launch.get('terminal'),
            'incarnation': launch.get('terminal_incarnation_id')}


def _relaunch_rewrote_park(attempt, receipt, retired, launch):
    relaunch = retired.get('relaunch')
    session = retired.get('session')
    completion = retired.get('completion')
    if not all(isinstance(row, dict) for row in (relaunch, session, completion)):
        return False
    reason, prior_session = relaunch.get('reason'), relaunch.get('old_session_id')
    return (
        _text(reason) and _text(prior_session) and session.get('id') == prior_session
        and (receipt['launch_id'] != launch.get('id') or (
            launch.get('ref') == receipt['ref'] and launch.get('session_id') == prior_session
            and launch.get('terminal') == receipt['terminal']
            and launch.get('terminal_incarnation_id') == receipt['terminal_incarnation_id']
            and _time(launch.get('at')) and launch['at'] < receipt['at']))
        and retired.get('launch_id') == relaunch.get('old_launch_id') == receipt['launch_id']
        and retired.get('terminal') == receipt['terminal']
        and retired.get('terminal_incarnation_id') == receipt['terminal_incarnation_id']
        and retired.get('finished_ref') == retired.get('next_ref') == receipt['ref']
        and retired.get('retired') is True
        and retired.get('stage') in ('shell-verified', 'launch-attempted', 'launched')
        and completion.get('kind') == 'relaunch' and completion.get('reason') == reason
        and attempt.get('relaunch') == relaunch
        and attempt.get('result') == 'Main authorized same-task relaunch: ' + reason
        and _time(retired.get('at')) and _time(attempt.get('settled_at'))
        and receipt['at'] < retired['at'] == relaunch.get('at') <= attempt['settled_at']
    )


def _park(c, slot, launch, parks, retired):
    # Only a recorded, settled pushed-WIP completion qualifies. A newer exact
    # accepted successor clears it; a preparation or pointer alone does not.
    candidates = []
    for key, receipt in parks.items():
        if receipt.get('slot') != slot or receipt.get('launch_id') != key:
            continue
        ref = receipt.get('ref')
        if not isinstance(ref, str) or not health.REF.fullmatch(ref):
            continue
        try:
            if key == launch.get('id'):
                done = parking.completion(c, ref, launch)
                if done:
                    candidates.append(receipt)
                    continue
            task = _object(c, 'threads-' + ref).get(ref, {})
            attempt = task.get('attempts', {}).get(key, {})
            if (receipt.get('recorded') is True and _text(receipt.get('message_id'))
                    and _text(receipt.get('resume_note')) and _time(receipt.get('at'))
                    and isinstance(receipt.get('head'), str) and re.fullmatch(r'[0-9a-fA-F]{40,64}', receipt['head'])
                    and all(_text(receipt.get(field)) for field in ('terminal', 'terminal_incarnation_id',
                                                                    'attempt', 'branch', 'body'))
                    and attempt.get('settled') is True
                    and attempt.get('terminal') == receipt.get('terminal') and attempt.get('slot') == slot
                    and attempt.get('attempt_id', key) == receipt.get('attempt')
                    and attempt.get('branch') == receipt.get('branch')
                    and ((key != launch.get('id') and attempt.get('settled_at') == receipt['at']
                          and attempt.get('result') == receipt['body'])
                         or _relaunch_rewrote_park(attempt, receipt, retired, launch))):
                candidates.append(receipt)
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise ValueError('invalid PARK evidence') from exc
    if not candidates:
        return None
    receipt = max(candidates, key=lambda row: row['at'])
    if (_launch_path(launch) == slot and _accepted(launch)
            and _request(launch) and launch['id'] != receipt['launch_id']
            and _time(launch.get('at')) and _time(receipt.get('at')) and launch['at'] > receipt['at']):
        return None
    return {key: receipt[key] for key in ('launch_id', 'resume_note')}


def _classify(c, slot, rows, inventory):
    launch, pointer, retired = rows['launches'], rows['last-launch'], rows['retirements']
    park = _park(c, slot, launch, rows['parks'], retired)
    if pending := _pending(slot, rows):
        return 'import_pending_input', _evidence(rows, pending), park
    trees = [w for w in inventory['worktrees'] if w['path'] == slot]
    builders = [b for b in inventory['builders'] if b['path'] == slot]
    reasons = []
    if (inventory['errors'] or len(trees) != 1
            or any(not _text(builder.get('incarnation_id')) for builder in builders)):
        reasons.append('terminal inventory incomplete')
    if (launch and _launch_path(launch) != slot) or (pointer and _launch_path(pointer) != slot):
        reasons.append('unclassifiable launch receipt slot')
    if pointer and pointer != launch and not _released(retired, pointer):
        reasons.append('pointer lacks matching canonical acceptance or exact legacy release')
    if reasons:
        return 'import_unresolved', _evidence(rows, reasons), park
    prior = launch or pointer
    released = (bool(prior) and _released(retired, prior)
                and all(_reconciliation_matches(key, row, slot)
                        and (key == prior['id'] or _historical_reconciliation(key, row, slot, prior))
                        for key, row in rows['reconciliations'].items()))
    if (len(builders) == 1 and not health.active(builders[0])
            and builders[0].get('worktree') == trees[0]['id']
            and (released or (not launch and not pointer and not retired and not rows['reconciliations']
                              and not rows['parks']))):
        shell = builders[0]
        if not released or (shell['terminal'] == prior['terminal']
                            and shell['incarnation_id'] == prior['terminal_incarnation_id']):
            return 'import_free', {
                'disposition': 'LEGACY-RELEASED' if released else 'NO-LEGACY-OCCUPANCY',
                'proof': {'worktree': trees[0]['id'], 'terminal': shell['terminal'],
                          'incarnation': shell['incarnation_id'],
                          **({'release': _summary(retired)} if released else {})},
            }, park
    return 'import_unresolved', _evidence(rows, ['legacy ownership requires classification']), park


def _reconciliation_matches(key, row, slot):
    return (_text(key) and key == row.get('launch_id') and row.get('slot') == slot
            and _text(row.get('evidence')) and _time(row.get('at')))


def _historical_reconciliation(key, row, slot, launch):
    return (_reconciliation_matches(key, row, slot) and key != launch['id']
            and _time(launch.get('at')) and row['at'] < launch['at'])


def _adoption(c, slot, claims, observe):
    # Recollect after import commits; proof read before the import cannot resolve it.
    rows = _collect(c, slot)
    if _pending(slot, rows) or _evidence(rows, claims['reasons']) != claims:
        return None
    launch, pointer, retired = rows['launches'], rows['last-launch'], rows['retirements']
    identity = _identity(launch)
    if (not _accepted(launch) or _launch_path(launch) != slot
            or (pointer and launch != pointer and not _released(retired, pointer))
            or _released(retired, launch) or (retired and retired.get('launch_id') == launch['id'])
            or any(not _historical_reconciliation(key, row, slot, launch)
                   for key, row in rows['reconciliations'].items())
            or not (request := _request(launch))):
        return None
    inventory = _observe(c, observe)
    worktree = launch['worktree'].get('id')
    trees = [w['id'] for w in inventory['worktrees'] if w['path'] == slot]
    active = [b for b in inventory['builders'] if b['path'] == slot and health.active(b)]
    if (inventory['errors'] or not _text(worktree) or trees != [worktree] or len(active) != 1
            or not active[0]['connected'] or active[0]['worktree'] != worktree
            or active[0]['terminal'] != identity['terminal']
            or active[0].get('incarnation_id') != identity['incarnation']):
        return None
    return {**identity, 'request': request, 'evidence': {**identity, 'slot': state.slot_key(slot),
            'import_seq': 1, 'claims': claims, 'proof': {'canonical': _summary(launch), 'worktree': worktree}}}


def _observe(c, observe):
    try:
        return observe(c)
    except (CommandError, OSError, ValueError):
        return {'worktrees': [], 'builders': [], 'errors': ['terminal inventory unavailable']}


def import_legacy(c, *, observe=None):
    """Import into a scratch copy; caller must keep legacy writers quiesced.

    No native mutations. The slot lease covers the fold and its observations; no
    project lock spans native reads. Committed imports are never replaced.
    """
    observe = observe or (lambda config: health.collect(config, observe_only=True))
    result = {}
    for slot in dict.fromkeys(c['builder']['slots']):
        try:
            with lanelog.locked(c, slot) as log:
                current = log.snapshot()
                scope = {'observed_slot': state.slot_key(slot), 'observed_seq': current.seq}
                if current.seq == 0:
                    rows = _collect(c, slot)
                    kind, evidence, park = _classify(c, slot, rows, _observe(c, observe))
                    payload = {**scope, 'evidence': evidence}
                    if park:
                        payload['park'] = park
                    current = log.append(kind, payload, expected_seq=0)
                    scope['observed_seq'] = current.seq
                if current.phase == 'LEGACY_UNRESOLVED' and current.seq == 1:
                    if adoption := _adoption(c, slot, current.evidence, observe):
                        current = log.append('reconcile_legacy_accepted', {**scope, **adoption}, expected_seq=1)
                result[slot] = {'phase': current.phase, 'seq': current.seq}
        except (OSError, ValueError, CommandError, KeyError, TypeError, AttributeError) as exc:
            result[slot] = {'phase': 'UNAVAILABLE', 'reason': type(exc).__name__}
    return result
