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
    def add(target, value, source):
        if not lane_import._text(value) or value.split() != [value]:
            raise ValueError(f'cutover withheld: {source} lacks an exact PARK identity')
        target.add(value)

    request_ids = set()
    for row in sources['park-reconciliations'].values():
        if row:
            add(park_ids, row.get('launch_id'), 'park-reconciliations')
            add(request_ids, row.get('park_key'), 'park-reconciliations')
    for key, row in sources[lane_import._GOVERNOR_HISTORY].items():
        # launch_id is the governor's chosen identity. launch_record_id is
        # only the slot's receipt at the time and need not match the pane.
        add(request_ids, key, lane_import._GOVERNOR_HISTORY)
        add(park_ids, row.get('launch_id'), lane_import._GOVERNOR_HISTORY)
    return {'stop_ids': stop_ids, 'park_ids': sorted(park_ids), 'park_request_ids': sorted(request_ids)}


def _authorize(c, action):
    operation = f'lane-cutover {action}'
    if c.get('lane_log', 'legacy') != 'legacy':
        raise ValueError(f'{operation} requires legacy mode')
    return steering._main(c, operation=operation)


def _require_pad_ref(action, pad_ref):
    if not lane_import._pad_ref(pad_ref):
        raise ValueError(f'lane-cutover {action} requires --pad-ref TASK-N')


def claims(c, *, pad_ref):
    _authorize(c, 'claims')
    _require_pad_ref('claims', pad_ref)
    sources = _read_sources(c)
    slots = set(c['builder']['slots'])
    return {
        'claim_digest': lane_import._claim_digest(c, sources, pad_ref),
        'pad_workspace': c['pad_workspace'],
        'pad_ref': pad_ref,
        **_disposition_ids(sources),
        'slots': {slot: lane_import._event(lane_import._collect(sources, slot, slots))[1].get('claims', {})
                  for slot in c['builder']['slots']},
    }


def attest(c, digest, evidence, *, pad_ref):
    actor = _authorize(c, 'attest')
    _require_pad_ref('attest', pad_ref)
    evidence = evidence.strip()
    if not evidence or not evidence.isprintable():
        raise ValueError('lane-cutover attest requires one line of printable, non-secret evidence')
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
        claim_digest = lane_import._claim_digest(c, sources, pad_ref)
        if digest != claim_digest:
            raise ValueError('cutover withheld: claim digest changed; check the Pad workspace and --pad-ref, '
                             'then rerun lane-cutover claims and review if needed')
        if sources['supervisor']:
            raise ValueError('cutover withheld: active legacy PARK request')
        if snapshot.pending_dispatches(c):
            raise ValueError('cutover withheld: unresolved legacy dispatch; use legacy reconcile')
        if dispatcher.unresolved(c, inventory):
            raise ValueError('cutover withheld: unresolved legacy launch; reconcile before closing the shell')
        words = set(evidence.split())
        dispositions = _disposition_ids(sources)
        for name, label in (('stop_ids', 'STOP launch'), ('park_ids', 'PARK launch'),
                            ('park_request_ids', 'PARK request')):
            if missing := [key for key in dispositions[name] if key not in words]:
                raise ValueError(f'cutover evidence must name exact {label} IDs: {", ".join(missing)}; '
                                 f'use space-separated words without added punctuation, e.g. EXACT-IDS: {" ".join(missing)}')
        receipt = {'version': lane_import.ATTESTATION_VERSION, 'actor': actor, 'at': time.time(), 'evidence': evidence,
                   'claim_digest': claim_digest, 'pad_ref': pad_ref, 'pad_workspace': c['pad_workspace']}
        state.write(c, lane_import.ATTESTATION, receipt)
        return receipt
