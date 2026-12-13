"""Read-only investigation proof for a disposable journal-backed launch."""

from dataclasses import dataclass
from math import isfinite
import re

from . import dispatcher
from .commands import json_run, run
from .lanelog import Snapshot
from .restart import _timestamp

_MARGIN = 60
_REF = re.compile(r'[A-Z]+-\d+')
_NO_PR = re.compile(r'^No-PR:[ \t]*(\S[^\r\n]*)\r?$', re.M | re.I)


@dataclass(frozen=True)
class Settlement:
    """An already durable canonical result; this module does not create one."""

    launch_id: str
    slot: str
    seq: int
    session_id: str
    terminal: str
    incarnation: str
    result: str
    settled_at: float
    handoff_boundary: float | None


def select(c, lane: Snapshot, *, settlement: Settlement, next_ref: str | None = None):
    """Select proof for the supplied fold; caller owns its freshness and delivery."""
    if (not lane.imported or lane.phase != 'STARTED' or lane.accepted_at is None
            or not lane.ref or not _REF.fullmatch(lane.ref)):
        raise ValueError('completion requires an accepted STARTED journal launch')
    request = lane.request or {}
    if request.get('pad_workspace') != c['pad_workspace']:
        raise ValueError('completion requires the Pad workspace recorded at launch')
    workspace_id, item_id = request.get('pad_workspace_id'), request.get('pad_item_id')
    if not workspace_id or not item_id:
        raise ValueError('completion requires the Pad workspace and item IDs recorded at launch')
    if next_ref is not None and not _REF.fullmatch(next_ref):
        raise ValueError('expected an uppercase next Pad reference')
    if run(['timedatectl', 'show', '-p', 'NTPSynchronized', '--value'], c['root']).strip() != 'yes':
        raise ValueError('log-mode completion proof requires an NTP-synchronized host')
    if any(getattr(settlement, field) != getattr(lane, field) for field in (
            'launch_id', 'slot', 'seq', 'session_id', 'terminal', 'incarnation')):
        raise ValueError('investigation proof requires the exact launch settlement')
    marker = _NO_PR.search(settlement.result)
    at, boundary = settlement.settled_at, settlement.handoff_boundary
    if (marker is None or boundary is None or not isfinite(at) or not isfinite(boundary)
            or at < lane.accepted_at + _MARGIN or boundary < at):
        raise ValueError('investigation proof requires a standalone No-PR marker and ordered settlement boundaries')
    pad_item = ['pad', '--workspace', c['pad_workspace'], 'item']
    proof = {'kind': 'investigation', 'finished_ref': lane.ref, 'evidence': marker[1], 'settled_at': at}
    if next_ref is not None:
        comments = json_run([*pad_item, 'comments', next_ref, '--format', 'json'], c['root'])
        prefix = f'{lane.ref} handoff: Next-Action:'
        for comment in comments:
            if (comment.get('workspace_id') == workspace_id and comment['body'].startswith(prefix)
                    and _timestamp(comment['created_at']).timestamp() >= boundary + _MARGIN):
                proof['handoff'] = comment['id']
                break
        else:
            raise ValueError(f'no structured handoff on {next_ref} at least 60 seconds after completion')
    # Read done after the handoff so previously observed status can't mask a reopen.
    item = json_run([*pad_item, 'show', lane.ref, '--format', 'json'], c['root'])
    if item.get('workspace_id') != workspace_id or item.get('id') != item_id:
        raise ValueError('finished Pad item does not match the recorded launch identity')
    if dispatcher.fields(item).get('status') != 'done':
        raise ValueError('investigation proof requires the finished Pad task to be done')
    return proof
