"""Record Main's disposition of legacy claims without changing legacy authority."""
from pathlib import Path
import time
from uuid import uuid4

from . import dispatcher, health, lane_import, snapshot, state, steering
from .config import resolve_orca


def _review(c, pad_ref, former_slots, *, complete):
    sources = lane_import._read_sources(Path(c['_state']))
    claims = lane_import._slot_claims(sources)
    configured = set(c['builder']['slots'])
    former = {slot: rows for slot, rows in claims.items() if slot not in configured}
    required = {slot: lane_import._former_launch_ids(sources, slot, rows) for slot, rows in former.items()}
    dispositions = {}
    for slot, launch_id, method, evidence in former_slots:
        rows = dispositions.setdefault(slot, {})
        if launch_id in rows:
            raise ValueError(f'duplicate former slot disposition: {slot} launch {launch_id}')
        rows[launch_id] = {'method': method, 'evidence': evidence.strip()}
    lane_import._check_dispositions(sources, required, dispositions, complete=complete)
    digest = lane_import._claim_digest(c, sources, pad_ref, former, dispositions)
    return sources, claims, former, required, dispositions, digest


def _pane_scope(slot_claims):
    trees, handles, incarnations = set(), set(), set()
    for claims in slot_claims.values():
        for name, row in claims:
            governor = name in ('supervisor', lane_import._GOVERNOR_HISTORY)
            tree = row.get('worktree')
            for target, value in (
                    (trees, tree if governor and isinstance(tree, str)
                     else tree.get('id') if isinstance(tree, dict) else None),
                    (handles, row.get('terminal')),
                    (incarnations, row.get('incarnation_id' if governor else 'terminal_incarnation_id'))):
                if lane_import._text(value):
                    target.add(value)
            if name in ('launches', 'last-launch'):
                # Creating a builder can leave a skipped shell in this lane.
                skipped = (row.get('terminal_selection') or {}).get('skipped_terminals', ())
                handles.update(pane['terminal'] for pane in skipped if lane_import._text(pane.get('terminal')))
    return trees, handles, incarnations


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


def _require_legacy(c, operation):
    if c.get('lane_log', 'legacy') != 'legacy':
        raise ValueError(f'{operation} requires legacy mode')


def _require_pad_ref(action, pad_ref):
    if not lane_import._pad_ref(pad_ref):
        raise ValueError(f'lane-cutover {action} requires --pad-ref TASK-N')


def claims(c, *, pad_ref, former_slots=()):
    _require_legacy(c, 'lane-cutover claims')
    steering._main(c, operation='lane-cutover claims')
    _require_pad_ref('claims', pad_ref)
    sources, _, former, required, dispositions, digest = _review(c, pad_ref, former_slots, complete=False)

    def summary(slot):
        return lane_import._event(lane_import._collect(sources, slot))[1].get('claims', {})

    return {
        'claim_digest': digest,
        'pad_workspace': c['pad_workspace'],
        'pad_ref': pad_ref,
        **_disposition_ids(sources),
        'slots': {slot: summary(slot) for slot in c['builder']['slots']},
        **({'former_slots': {slot: {'required_launch_ids': required[slot],
                                    'dispositions': dispositions.get(slot, {}), 'claims': summary(slot)}
                             for slot in sorted(former)}} if former else {}),
    }


def attest(c, digest, evidence, *, pad_ref, former_slots=()):
    operation = 'lane-cutover attest'
    _require_legacy(c, operation)
    steering._main_terminal(c, operation=operation)
    _require_pad_ref('attest', pad_ref)
    evidence = evidence.strip()
    if not evidence or not evidence.isprintable():
        raise ValueError('lane-cutover attest requires one line of printable, non-secret evidence')
    # The supervisor holds its lock for the life of serve. Main quiesces the
    # other writers and freezes any direct Orca actions through the cutover.
    with state.lock(c, 'supervisor'), state.lock(c, 'launcher', operation=operation):
        root = Path(c['_state'])
        previous = lane_import._read_attestation(root)
        if previous.get('version') == lane_import.FORMER_SLOT_ATTESTATION_VERSION:
            # Revoke before any check that could fail or be interrupted. A
            # scratch copy of this attempt then no longer authorizes import.
            (root / (lane_import.ATTESTATION + '.json')).unlink()
        if not c.get('orca'):
            c = {**c, 'orca': resolve_orca(c)}
        actor = steering._main(c, operation=operation)
        sources, slot_claims, former, _, dispositions, claim_digest = _review(c, pad_ref, former_slots, complete=True)
        if digest != claim_digest:
            raise ValueError('cutover withheld: claim digest changed; check the Pad workspace and --pad-ref, '
                             'then rerun lane-cutover claims and review if needed')
        if sources['supervisor']:
            raise ValueError('cutover withheld: active legacy PARK request')
        inventory = health.collect({**c, 'lane_log': 'log'}, former_paths=former,
                                   former_identities=_pane_scope(slot_claims) if former else None)
        if inventory['errors'] or inventory['panes']:
            raise ValueError('cutover withheld: configured or former lane inventory is not complete and empty')
        for slot in c['builder']['slots']:
            path = Path(slot)
            if (not path.is_dir() or str(path.resolve()) != slot or sum(
                    w['path'] == slot and bool(w['id']) for w in inventory['worktrees']) != 1):
                raise ValueError(f'cutover withheld: no exact registered worktree for {slot}')
        if snapshot.pending_dispatches(c):
            raise ValueError('cutover withheld: unresolved legacy dispatch; use legacy reconcile')
        # A former receipt is released per exact ID, never by exempting its path.
        if any(launch.get('id') not in dispositions.get(launch['worktree']['path'], {})
               for launch in dispatcher.unresolved(c, inventory)):
            raise ValueError('cutover withheld: unresolved legacy launch; reconcile before closing the shell')
        words = set(evidence.split())
        disposition_ids = _disposition_ids(sources)
        for name, label in (('stop_ids', 'STOP launch'), ('park_ids', 'PARK launch'),
                            ('park_request_ids', 'PARK request')):
            if missing := [key for key in disposition_ids[name] if key not in words]:
                raise ValueError(f'cutover evidence must name exact {label} IDs: {", ".join(missing)}; '
                                 f'use space-separated words without added punctuation, e.g. EXACT-IDS: {" ".join(missing)}')
        version = lane_import.FORMER_SLOT_ATTESTATION_VERSION if former else lane_import.ATTESTATION_VERSION
        receipt = {'version': version, 'actor': actor, 'at': time.time(), 'evidence': evidence,
                   'claim_digest': claim_digest, 'pad_ref': pad_ref, 'pad_workspace': c['pad_workspace']}
        if former:
            receipt.update(attempt_id=str(uuid4()), former_dispositions=dispositions)
        state.write(c, lane_import.ATTESTATION, receipt)
        return receipt
