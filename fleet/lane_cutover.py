"""Record Main's disposition of legacy claims without changing legacy authority."""
from pathlib import Path
import time

from . import dispatcher, health, lane_import, snapshot, state, steering
from .config import resolve_orca


def _read_claims(c):
    sources = lane_import._read_sources(Path(c['_state']))
    claims = lane_import._slot_claims(sources)
    slots = set(c['builder']['slots'])
    return sources, claims, {slot: rows for slot, rows in claims.items() if slot not in slots}


def _finished_retirement(row):
    cleanup = row.get('residue_cleanup')
    return (row.get('stage') in ('shell-verified', 'launched')
            and lane_import._text(row.get('launch_id'))
            and (row['stage'] != 'launched' or lane_import._text(row.get('next_launch_id')))
            and (cleanup is None or isinstance(cleanup, dict) and cleanup.get('stage') == 'clean-prompt-verified'))


def _require_resolved_former(sources, former):
    if sources['supervisor']:
        raise ValueError('cutover withheld: active legacy PARK request')
    for slot, rows in former.items():
        launches = [row for (name, _), row in rows.items() if name in ('launches', 'last-launch')]
        for row in launches:
            if not all(lane_import._text(row.get(key)) for key in ('id', 'terminal')):
                raise ValueError(f'cutover withheld: unknown launch identity on {slot}')
        for (name, key), row in rows.items():
            if name == 'retirements' and not _finished_retirement(row):
                raise ValueError(f'cutover withheld: unresolved former retirement on {slot}')
            if name == 'launch-preparations':
                stage = row.get('stage')
                session = row.get('session_id')
                recorded = any(session and launch.get('session_id') == session for launch in launches)
                if stage == 'launch-attempted':
                    token = snapshot.dispatch_id(slot, row)
                    resolution = sources['reconciliations'].get(token, {})
                    if recorded or (resolution.get('slot'), resolution.get('launch_id')) == (slot, token):
                        continue
                elif stage == 'prepared' or (stage == 'launched' and (recorded or not session and launches)):
                    continue
                elif (stage == 'preparation-attempted' and row.get('action') == 'task-branch'
                      and row.get('safe_state') == 'no-builder-input-sent'):
                    continue
                raise ValueError(f'cutover withheld: unresolved former preparation on {slot}')
            if name == 'parks' and (row.get('launch_id') != key
                                    or row.get('status') != 'sent'
                                    or not lane_import._text(row.get('message_id'))):
                raise ValueError(f'cutover withheld: unresolved former builder PARK {key} on {slot}')
            if name == lane_import._GOVERNOR_HISTORY:
                _require_resolved_archive(slot, key, row)


def _require_resolved_archive(slot, key, row):
    status = row.get('status')
    resolution = row.get('resolution')
    if status == 'parked' and resolution is None:
        return
    if isinstance(resolution, dict):
        if (status == 'reconciled' and resolution.get('park_key') == key
                and lane_import._text(row.get('launch_record_id'))
                and resolution.get('launch_id') == row['launch_record_id']):
            return
        if status == 'superseded' and isinstance(retired := resolution.get('retirement'), dict):
            successor = resolution.get('next_launch_id')
            if (_finished_retirement(retired) and retired['launch_id'] == row.get('launch_record_id')
                    and lane_import._text(row.get('terminal')) and retired.get('terminal') == row['terminal']
                    and lane_import._text(row.get('incarnation_id'))
                    and retired.get('terminal_incarnation_id') == row['incarnation_id']
                    and lane_import._text(successor) and successor != retired['launch_id']
                    and retired.get('next_launch_id') in (None, successor)):
                return
    raise ValueError(f'cutover withheld: unresolved archived governor PARK {key} on {slot}')


def _require_former_disposition(c, sources, former, receipt):
    ref = receipt.get('pad_ref')
    digests = lane_import._former_dispositions(former)
    if not (c.get('lane_log', 'legacy') == 'legacy'
            and type(receipt.get('version')) is int and receipt['version'] == lane_import.FORMER_ATTESTATION_VERSION
            and lane_import._pad_ref(ref) and lane_import._text(c.get('pad_workspace'))
            and receipt.get('pad_workspace') == c['pad_workspace']
            and lane_import._text(receipt.get('actor')) and lane_import._text(evidence := receipt.get('evidence'))
            and receipt.get('claim_digest') == lane_import._claim_digest(c, sources, ref)
            and receipt.get('former_receipt_digests') == digests
            and set(evidence.split()).issuperset(digests)):
        raise ValueError(f'legacy claims name unconfigured slots: {", ".join(sorted(former))}; '
                         'require a matching former-slot disposition')
    _require_resolved_former(sources, former)


def _require_vacant(c, claims=None):
    if claims:
        c = {**c, 'orca': resolve_orca(c)}
        inventory = _cutover_inventory(c, claims)
    else:
        inventory = health.collect({**c, 'lane_log': 'log'})
    if inventory['errors'] or inventory['panes']:
        raise ValueError('cutover withheld: lane inventory is not complete and empty')
    for slot in c['builder']['slots']:
        path = Path(slot)
        if (not path.is_dir() or str(path.resolve()) != slot or sum(
                w['path'] == slot and bool(w['id']) for w in inventory['worktrees']) != 1):
            raise ValueError(f'cutover withheld: no exact registered worktree for {slot}')
    return inventory


def _cutover_inventory(c, claims):
    """Check all panes, including unscoped/disconnected panes and archived tree IDs."""
    slots = set(c['builder']['slots']) | claims.keys()
    trees = health.orca(c, 'worktree', 'list', '--repo', 'id:' + c['orca_repo_id'])
    panes = health.orca(c, 'terminal', 'list', '--limit', '1000')
    for reply, key in ((trees, 'worktrees'), (panes, 'terminals')):
        if (reply.get('truncated') is not False or reply.get('hostScope', {}).get('omittedHostIds') != []
                or reply.get('totalCount') != len(reply[key])):
            raise ValueError('cutover withheld: incomplete Orca roster')
    tree_ids = {row['id'] for row in trees['worktrees'] if row['path'] in slots}
    handles, incarnations = set(), set()

    def add_identity(identity):
        tree = identity.get('worktree')
        tree_ids.add(tree.get('id') if isinstance(tree, dict) else tree)
        handles.add(identity.get('terminal'))
        incarnations.add(identity.get('terminal_incarnation_id') or identity.get('incarnation_id'))

    for rows in claims.values():
        for (name, _), row in rows.items():
            add_identity(row)
            if name == lane_import._GOVERNOR_HISTORY and isinstance(resolution := row.get('resolution'), dict):
                if isinstance(retired := resolution.get('retirement'), dict):
                    add_identity(retired)
            if name in ('launches', 'last-launch'):
                skipped = (row.get('terminal_selection') or {}).get('skipped_terminals', ())
                handles.update(pane['terminal'] for pane in skipped)
    tree_ids.discard(None)
    by_id = {row['id']: row for row in trees['worktrees']}
    for pane in panes['terminals']:
        if (not all(lane_import._text(pane.get(key)) for key in ('handle', 'incarnationId'))
                or not all(key in pane and (pane[key] is None or lane_import._text(pane[key]))
                           for key in ('worktreeId', 'worktreePath'))
                or (pane['worktreePath'] is not None and not Path(pane['worktreePath']).is_absolute())):
            raise ValueError('cutover withheld: unknown Orca pane identity or membership')
        if (pane['worktreeId'] in tree_ids or pane['handle'] in handles or pane['incarnationId'] in incarnations
                or health._log_pane(pane, by_id, slots, None)):
            raise ValueError('cutover withheld: a configured or former lane has a matching Orca pane')
    registered = [row for row in trees['worktrees']
                  if row.get('repoId') == c['orca_repo_id'] and not row.get('isArchived')]
    return {'errors': [], 'panes': [], 'worktrees': registered}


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
    sources, _, former = _read_claims(c)
    slots = set(c['builder']['slots'])
    return {
        'claim_digest': lane_import._claim_digest(c, sources, pad_ref),
        'pad_workspace': c['pad_workspace'],
        'pad_ref': pad_ref,
        **_disposition_ids(sources),
        'slots': {slot: lane_import._event(lane_import._collect(sources, slot, slots))[1].get('claims', {})
                  for slot in c['builder']['slots']},
        **({'former_slots': {slot: [
            {'source': name, 'key': key or name, **lane_import._former_summary(name, row)}
            for (name, key), row in sorted(rows.items())] for slot, rows in sorted(former.items())},
            'former_receipt_digests': lane_import._former_dispositions(former)} if former else {}),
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
        sources, claims, former = _read_claims(c)
        inventory = _require_vacant(c, claims if former else None)
        claim_digest = lane_import._claim_digest(c, sources, pad_ref)
        if digest != claim_digest:
            raise ValueError('cutover withheld: claim digest changed; check the Pad workspace and --pad-ref, '
                             'then rerun lane-cutover claims and review if needed')
        if sources['supervisor']:
            raise ValueError('cutover withheld: active legacy PARK request')
        if snapshot.pending_dispatches(c):
            raise ValueError('cutover withheld: unresolved legacy dispatch; use legacy reconcile')
        if any(launch['worktree']['path'] not in former for launch in dispatcher.unresolved(c, inventory)):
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
        if former:
            digests = lane_import._former_dispositions(former)
            if missing := set(digests) - words:
                raise ValueError(f'cutover evidence must name exact former receipt digests: {", ".join(sorted(missing))}')
            receipt.update(version=lane_import.FORMER_ATTESTATION_VERSION, former_receipt_digests=digests)
            _require_former_disposition(c, sources, former, receipt)
        state.write(c, lane_import.ATTESTATION, receipt)
        return receipt
