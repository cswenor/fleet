"""Record Main's disposition of legacy claims without changing legacy authority."""
from pathlib import Path
import time

from . import dispatcher, health, lane_import, snapshot, state, steering


def _read_sources(c):
    root = Path(c['_state'])
    sources = lane_import._read_sources(root)
    if lane_import._unknown_slots(sources, set(c['builder']['slots'])):
        raise ValueError('cutover withheld: legacy claims name unconfigured slots')
    return sources


def _disposition_ids(sources):
    stop_ids = sorted(key for key, row in sources['stops'].items() if row)
    park_ids = {key for key, row in sources['parks'].items() if row}
    for source, field in (('park-reconciliations', 'launch_id'),
                          (lane_import._GOVERNOR_HISTORY, 'launch_record_id')):
        for row in sources[source].values():
            if row:
                launch_id = row.get(field)
                if not lane_import._text(launch_id) or launch_id.split() != [launch_id]:
                    raise ValueError(f'cutover withheld: {source} lacks an exact PARK launch ID')
                park_ids.add(launch_id)
    return {'stop_ids': stop_ids, 'park_ids': sorted(park_ids)}


def _authorize(c, action):
    operation = f'lane-cutover {action}'
    if c.get('lane_log', 'legacy') != 'legacy':
        raise ValueError(f'{operation} requires legacy mode')
    return steering._main(c, operation=operation)


def claims(c):
    _authorize(c, 'claims')
    sources = _read_sources(c)
    return {
        'claim_digest': lane_import._claim_digest(c, sources),
        **_disposition_ids(sources),
        'slots': {slot: lane_import._event(lane_import._collect(sources, slot))[1].get('claims', {})
                  for slot in c['builder']['slots']},
    }


def attest(c, digest, evidence):
    actor = _authorize(c, 'attest')
    evidence = evidence.strip()
    if not evidence or not evidence.isprintable():
        raise ValueError('lane-cutover attest requires printable, non-secret evidence')
    # The supervisor holds its lock for the life of serve. Main quiesces the
    # other writers and freezes any direct Orca actions through the cutover.
    with state.lock(c, 'supervisor'), state.lock(c, 'launcher', operation='lane-cutover attest'):
        inventory = health.collect({**c, 'lane_log': 'log'})  # strict native pane inventory only
        if inventory['errors'] or inventory['panes']:
            raise ValueError('cutover withheld: configured lane inventory is not complete and empty')
        for slot in c['builder']['slots']:
            path = Path(slot)
            if (not path.is_dir() or str(path.resolve()) != slot or sum(
                    w['path'] == slot and bool(w['id']) for w in inventory['worktrees']) != 1):
                raise ValueError(f'cutover withheld: no exact registered worktree for {slot}')
        sources = _read_sources(c)
        claim_digest = lane_import._claim_digest(c, sources)
        if digest != claim_digest:
            raise ValueError('cutover withheld: claim digest changed; rerun lane-cutover claims and review')
        if sources['supervisor']:
            raise ValueError('cutover withheld: active legacy PARK request')
        if snapshot.pending_dispatches(c):
            raise ValueError('cutover withheld: unresolved legacy dispatch; use legacy reconcile')
        if dispatcher.unresolved(c, inventory):
            raise ValueError('cutover withheld: unresolved legacy launch; reconcile before closing the shell')
        words = set(evidence.split())
        for name, ids in _disposition_ids(sources).items():
            if missing := [key for key in ids if key not in words]:
                label = name.split('_')[0].upper()
                raise ValueError(f'cutover evidence must name exact {label} launch IDs: ' + ', '.join(missing))
        receipt = {'version': 1, 'actor': actor, 'at': time.time(), 'evidence': evidence,
                   'claim_digest': claim_digest}
        state.write(c, lane_import.ATTESTATION, receipt)
        return receipt
