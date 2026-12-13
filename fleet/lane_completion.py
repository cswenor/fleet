"""Read-only completion proof for a disposable journal-backed launch."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from math import isfinite
import re

from . import dispatcher
from .commands import CommandError, json_run, run
from .lanelog import Snapshot, _git_commit
from .restart import _merged_prs, _timestamp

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


def _investigation(c, lane, settlement):
    if settlement is None or any(getattr(settlement, field) != getattr(lane, field) for field in (
            'launch_id', 'slot', 'seq', 'session_id', 'terminal', 'incarnation')):
        return None
    marker = _NO_PR.search(settlement.result)
    at, boundary = settlement.settled_at, settlement.handoff_boundary
    if (marker is None or boundary is None or not isfinite(at) or not isfinite(boundary)
            or at < lane.accepted_at + _MARGIN or boundary < at):
        return None
    item = json_run(['pad', '--workspace', c['pad_workspace'], 'item', 'show',
                     lane.ref, '--format', 'json'], c['root'])
    if dispatcher.fields(item).get('status') != 'done':
        return None
    return boundary, {'kind': 'investigation', 'finished_ref': lane.ref,
                      'evidence': marker[1], 'settled_at': at}


def _publications(c, lane):
    branch_start = lane.request.get('branch_start_oid')
    if not _git_commit(branch_start):
        return
    earliest = datetime.fromtimestamp(lane.accepted_at, timezone.utc) - timedelta(days=1)
    pattern = re.compile(r'(?<![\w-])' + re.escape(lane.ref) + r'(?![\w-])')
    repo = c['repo'].casefold()
    for pr in _merged_prs(c, lane.ref, '>=' + earliest.date().isoformat(), with_head=True):
        source = (pr.get('headRepository') or {}).get('nameWithOwner')
        head = pr.get('headRefOid')
        if (pr.get('headRefName') != lane.request['branch']
                or not source or source.casefold() != repo
                or not _git_commit(head) or head == branch_start
                or not pattern.search(pr['title'] + '\n' + pr['body'])):
            continue
        at = _timestamp(pr['mergedAt']).timestamp()
        if at >= lane.accepted_at + _MARGIN:
            yield at, {'finished_ref': lane.ref, 'pr': pr['url']}


def _handoff_after(comments, ref, boundary):
    prefix = f'{ref} handoff: Next-Action:'
    for comment in comments:
        if (comment['body'].startswith(prefix)
                and _timestamp(comment['created_at']).timestamp() >= boundary + _MARGIN):
            return comment['id']
    return None


def select(c, lane: Snapshot, *, settlement: Settlement | None = None, next_ref: str | None = None):
    """Select proof for the supplied fold; caller owns its freshness and delivery."""
    if (not lane.imported or lane.phase != 'STARTED' or lane.accepted_at is None
            or not (lane.request or {}).get('branch') or not lane.ref or not _REF.fullmatch(lane.ref)):
        raise ValueError('completion requires an accepted STARTED journal launch')
    if lane.request.get('pad_workspace') != c['pad_workspace']:
        raise ValueError('completion requires the Pad workspace recorded at launch')
    if next_ref is not None and not _REF.fullmatch(next_ref):
        raise ValueError('expected an uppercase next Pad reference')
    if run(['timedatectl', 'show', '-p', 'NTPSynchronized', '--value'], c['root']).strip() != 'yes':
        raise ValueError('log-mode completion proof requires an NTP-synchronized host')

    investigation_error = None

    def candidates():
        nonlocal investigation_error
        try:
            investigation = _investigation(c, lane, settlement)
        except CommandError as exc:
            investigation_error = exc
        else:
            if investigation is not None:
                yield investigation
        yield from _publications(c, lane)

    comments = None
    try:
        for boundary, proof in candidates():
            if next_ref is None:
                return proof
            if comments is None:
                comments = json_run(['pad', '--workspace', c['pad_workspace'], 'item', 'comments',
                                     next_ref, '--format', 'json'], c['root'])
            handoff = _handoff_after(comments, lane.ref, boundary)
            if handoff is not None:
                return {**proof, 'handoff': handoff}
    except (CommandError, ValueError) as fallback_error:
        if investigation_error is not None:
            raise investigation_error from fallback_error
        raise
    if investigation_error is not None:
        raise investigation_error
    if comments is not None:
        raise ValueError(f'no structured handoff on {next_ref} at least 60 seconds after completion')
    raise ValueError('no qualifying exact-branch merge or Pad-done investigation')
