"""Record Main's disposition of legacy claims without changing legacy authority."""
from pathlib import Path
import time

from . import dispatcher, health, lane_import, snapshot, state, steering


def _retirement_settled(slot, retirement, reconciliations):
    if (retirement.get('residue_cleanup') or {}).get('stage') == 'input-attempted':
        return False
    stage = retirement.get('stage')
    if stage in ('shell-verified', 'launched'):
        return True
    if stage not in ('exit-attempted', 'exit-sent'):
        return False
    launch_id = retirement.get('launch_id')
    receipt = reconciliations.get(launch_id, {})
    at, reconciled_at = retirement.get('at'), receipt.get('at')
    return (bool(launch_id) and receipt.get('launch_id') == launch_id and receipt.get('slot') == slot
            and type(at) in (float, int) and type(reconciled_at) in (float, int) and reconciled_at > at)


def attest(c, evidence):
    if c.get('lane_log', 'legacy') != 'legacy':
        raise ValueError('lane-cutover attest requires legacy mode')
    evidence = evidence.strip()
    if not evidence or not evidence.isprintable():
        raise ValueError('lane-cutover attest requires printable, non-secret evidence')
    actor = steering._main(c, operation='lane-cutover attest')
    # The supervisor holds its lock for the life of serve. Main quiesces the
    # other writers and freezes any direct Orca actions through the cutover.
    with state.lock(c, 'supervisor'), state.lock(c, 'launcher', operation='lane-cutover attest'):
        inventory = health.collect({**c, 'lane_log': 'log'})  # strict native pane inventory only
        if inventory['errors'] or inventory['panes']:
            raise ValueError('cutover withheld: configured lane inventory is not complete and empty')
        root = Path(c['_state'])
        slots = set(c['builder']['slots'])
        for slot in slots:
            path = Path(slot)
            if (not path.is_dir() or str(path.resolve()) != slot or sum(
                    w['path'] == slot and bool(w['id']) for w in inventory['worktrees']) != 1):
                raise ValueError(f'cutover withheld: no exact registered worktree for {slot}')
        sources = {name: lane_import._read(root, name) for name in lane_import._RECORD_FILES}
        if lane_import._unknown_slots(sources, slots):
            raise ValueError('cutover withheld: legacy claims name unconfigured slots')
        if sources['supervisor']:
            raise ValueError('cutover withheld: active legacy PARK request')
        if snapshot.pending_dispatches(c):
            raise ValueError('cutover withheld: unresolved legacy dispatch; use legacy reconcile')
        for slot, retirement in sources['retirements'].items():
            if retirement and not _retirement_settled(slot, retirement, sources['reconciliations']):
                raise ValueError(f'cutover withheld: unresolved legacy retirement input at {slot}')
        if dispatcher.unresolved(c, inventory):
            raise ValueError('cutover withheld: unresolved legacy launch; reconcile before closing the shell')
        if missing := sorted({key for key, row in sources['stops'].items() if row} - set(evidence.split())):
            raise ValueError('cutover evidence must name exact STOP launch IDs: ' + ', '.join(missing))
        receipt = {'version': 1, 'actor': actor, 'at': time.time(), 'evidence': evidence,
                   'claim_digest': lane_import._claim_digest(c, sources)}
        state.write(c, lane_import.ATTESTATION, receipt)
        return receipt
