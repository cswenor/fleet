"""Record Main's disposition of legacy claims without changing legacy authority."""
from pathlib import Path
import time

from . import dispatcher, health, lane_import, snapshot, state, steering


def _read_sources(c):
    root = Path(c['_state'])
    return lane_import._read_sources(root)


def _retired_slots(former_slots):
    retired = {}
    for slot, launch_id, method, evidence in former_slots:
        launches = retired.setdefault(slot, {})
        if launch_id in launches:
            raise ValueError(f'duplicate former slot disposition for {slot} launch {launch_id}')
        launches[launch_id] = {'method': method, 'evidence': evidence.strip()}
    return retired


def _former_pane_scope(sources, configured, retired):
    """Inventory includes historical PARK paths even without launch dispositions."""
    archived = sources[lane_import._GOVERNOR_HISTORY]
    former = retired.keys() | {row['path'] for row in archived.values() if row['path'] not in configured}
    handles, incarnations = set(), set()

    def add(row, incarnation_key='terminal_incarnation_id'):
        if lane_import._text(row.get('terminal')):
            handles.add(row['terminal'])
        if lane_import._text(row.get(incarnation_key)):
            incarnations.add(row[incarnation_key])

    if former:
        for name in ('launches', 'launch-preparations', 'retirements'):
            for slot in former:
                add(sources[name].get(slot, {}))
        pointer = sources['last-launch']
        if lane_import._declared_slot(pointer) in former:
            add(pointer)
        for row in sources['parks'].values():
            if lane_import._declared_slot(row) in former:
                add(row)
        for row in archived.values():
            if row['path'] in former:
                add(row, 'incarnation_id')
    return sorted(former), (handles, incarnations)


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


def claims(c, *, pad_ref, former_slots=()):
    _authorize(c, 'claims')
    _require_pad_ref('claims', pad_ref)
    sources = _read_sources(c)
    slots = set(c['builder']['slots'])
    retired = _retired_slots(former_slots)
    lane_import._check_former_slots(sources, slots, retired)
    known = slots | retired.keys()

    def summary(slot):
        return lane_import._event(lane_import._collect(sources, slot, known))[1].get('claims', {})

    return {
        'claim_digest': lane_import._claim_digest(c, sources, pad_ref, retired),
        'pad_workspace': c['pad_workspace'],
        'pad_ref': pad_ref,
        **_disposition_ids(sources),
        'slots': {slot: summary(slot) for slot in c['builder']['slots']},
        **({'retired_slots': {slot: {'dispositions': rows, 'claims': summary(slot)}
                              for slot, rows in retired.items()}} if retired else {}),
    }


def attest(c, digest, evidence, *, pad_ref, former_slots=()):
    actor = _authorize(c, 'attest')
    _require_pad_ref('attest', pad_ref)
    evidence = evidence.strip()
    if not evidence or not evidence.isprintable():
        raise ValueError('lane-cutover attest requires one line of printable, non-secret evidence')
    # The supervisor holds its lock for the life of serve. Main quiesces the
    # other writers and freezes any direct Orca actions through the cutover.
    with state.lock(c, 'supervisor'), state.lock(c, 'launcher', operation='lane-cutover attest'):
        sources = _read_sources(c)
        retired = _retired_slots(former_slots)
        configured = set(c['builder']['slots'])
        lane_import._check_former_slots(sources, configured, retired)
        former, pane_identities = _former_pane_scope(sources, configured, retired)
        inventory = health.collect(
            {**c, 'lane_log': 'log', 'builder': {**c['builder'], 'slots': [*c['builder']['slots'], *former]}},
            pane_identities=pane_identities)
        if inventory['errors'] or inventory['panes']:
            raise ValueError('cutover withheld: configured or former lane inventory is not complete and empty')
        for slot in c['builder']['slots']:
            path = Path(slot)
            if (not path.is_dir() or str(path.resolve()) != slot or sum(
                    w['path'] == slot and bool(w['id']) for w in inventory['worktrees']) != 1):
                raise ValueError(f'cutover withheld: no exact registered worktree for {slot}')
        claim_digest = lane_import._claim_digest(c, sources, pad_ref, retired)
        if digest != claim_digest:
            raise ValueError('cutover withheld: claim digest changed; check the Pad workspace and --pad-ref, '
                             'then rerun lane-cutover claims and review if needed')
        if sources['supervisor']:
            raise ValueError('cutover withheld: active legacy PARK request')
        if snapshot.pending_dispatches(c):
            raise ValueError('cutover withheld: unresolved legacy dispatch; use legacy reconcile')
        if any(launch['worktree']['path'] not in retired for launch in dispatcher.unresolved(c, inventory)):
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
        if retired:
            receipt['retired_slots'] = retired
        state.write(c, lane_import.ATTESTATION, receipt)
        return receipt
