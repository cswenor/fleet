"""Read-only completion proof for a disposable journal-backed launch."""

from dataclasses import dataclass
from math import isfinite
import re
from urllib.parse import urlencode

from . import dispatcher
from .commands import CommandError, gh, json_run, run
from .lanelog import Snapshot
from .restart import _timestamp

_MARGIN = 60
_REF = re.compile(r'[A-Z]+-\d+')
_SHA = re.compile(r'[0-9a-f]{40}')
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


def _require_started(lane):
    if (not lane.imported or lane.phase != 'STARTED' or lane.accepted_at is None
            or not lane.ref or not _REF.fullmatch(lane.ref)):
        raise ValueError('completion requires an accepted STARTED journal launch')


def _require_clock(c):
    if run(['timedatectl', 'show', '-p', 'NTPSynchronized', '--value'], c['root']).strip() != 'yes':
        raise ValueError('log-mode completion proof requires an NTP-synchronized host')


def _moved_branch_creation(c, root, pull, branch, *, accepted_at, merged_at):
    ref = f'refs/heads/{branch}'
    query = urlencode({'ref': ref, 'activity_type': 'branch_creation', 'direction': 'desc', 'per_page': 1})
    try:
        opened_at = _timestamp(pull['created_at']).timestamp()
        activity, = gh(c, 'api', f'{root}/activity?{query}')
        if activity['ref'] != ref or activity['activity_type'] != 'branch_creation':
            raise ValueError('unexpected branch activity')
        created_at = _timestamp(activity['timestamp']).timestamp()
    except (CommandError, KeyError, TypeError, ValueError) as exc:
        raise ValueError('GitHub moved PR branch creation evidence unavailable') from exc
    # A local tracking ref does not date the GitHub branch. Requiring creation
    # by PR opening also prevents attributing a later re-creation to an old PR.
    if not accepted_at < created_at <= opened_at <= merged_at:
        raise ValueError('moved PR branch must have been created after launch and by PR opening')
    return created_at


def select_merge(c, lane: Snapshot, *, pr: int, settled_result: str):
    """Attribute a known merged PR to the supplied fold, without authorizing delivery."""
    _require_started(lane)
    request = lane.request or {}
    repo, repo_id, branch = request.get('repo'), request.get('repo_id'), request.get('branch')
    if (not isinstance(repo, str) or repo.casefold() != c['repo'].casefold()
            or type(repo_id) is not int or repo_id < 1 or not isinstance(branch, str) or not branch):
        raise ValueError('merge proof requires the configured repository and exact branch recorded at launch')
    if type(pr) is not int or pr < 1:
        raise ValueError('merge proof requires a positive PR number')
    _require_clock(c)

    root = f'https://api.github.com/repos/{c["repo"]}'
    cutoff = lane.accepted_at + _MARGIN
    try:
        pull = gh(c, 'api', f'{root}/pulls/{pr}')
        head = pull['head']
        source = head['repo']
        source_repo = source['full_name'].casefold()
        source_id, base_id = source['id'], pull['base']['repo']['id']
        source_branch, head_sha = head['ref'], head['sha']
        number = pull['number']
        merged_at = _timestamp(pull['merged_at']).timestamp()
    except (CommandError, KeyError, TypeError, AttributeError, ValueError) as exc:
        raise ValueError('merged GitHub PR evidence unavailable') from exc
    if number != pr or source_repo != repo.casefold() or source_id != repo_id or base_id != repo_id:
        raise ValueError('merge proof requires the exact PR base and source repository IDs')
    if merged_at < cutoff:
        raise ValueError('PR merged less than 60 seconds after launch acceptance')
    if not isinstance(head_sha, str) or not _SHA.fullmatch(head_sha):
        raise ValueError('merged PR has no valid final head SHA')

    moved = {}
    if source_branch != branch:
        url = re.escape(f'https://github.com/{repo}/pull/')
        named = re.findall(rf'^(?:Merged(?: docs-only)?(?: PR)?[ \t]+|Published:[ \t]*)'
                           rf'(?:(?:#|{url})([1-9][0-9]*)|\[#([1-9][0-9]*)\]\({url}\2\))'
                           rf'(?=$|[\s.,;)])', settled_result, re.M | re.I)
        if _NO_PR.search(settled_result) or {bare or link for bare, link in named} != {str(pr)}:
            raise ValueError('moved PR source branch requires the exact canonical result to name this merge')
        created_at = _moved_branch_creation(c, root, pull, source_branch, accepted_at=lane.accepted_at,
                                            merged_at=merged_at)
        moved = {'source_branch': source_branch, 'branch_created_at': created_at}

    try:
        commit = gh(c, 'api', f'{root}/git/commits/{head_sha}')
        commit_sha = commit['sha']
        committed_at = _timestamp(commit['committer']['date']).timestamp()
    except (CommandError, KeyError, TypeError, ValueError) as exc:
        raise ValueError('GitHub final head commit evidence unavailable') from exc
    if commit_sha != head_sha:
        raise ValueError('GitHub commit does not match the final PR head')
    if committed_at < cutoff:
        raise ValueError('final head committed less than 60 seconds after launch acceptance')
    return {'kind': 'merge', 'finished_ref': lane.ref, 'pr': pr, 'head_sha': head_sha,
            'merged_at': merged_at, 'committed_at': committed_at, **moved}


def select_handoff(c, lane: Snapshot, *, next_ref: str, boundary: float):
    """Check a NEXT declaration in the original Pad workspace after the selected proof."""
    request = lane.request
    workspace_id = request.get('pad_workspace_id')
    if request.get('pad_workspace') != c['pad_workspace'] or not workspace_id:
        raise ValueError('handoff requires the Pad workspace recorded at launch')
    if not _REF.fullmatch(next_ref):
        raise ValueError('expected an uppercase next Pad reference')
    comments = json_run(['pad', '--workspace', c['pad_workspace'], 'item', 'comments',
                         next_ref, '--format', 'json'], c['root'])
    prefix = f'{lane.ref} handoff: Next-Action:'
    for comment in comments:
        if (comment.get('workspace_id') == workspace_id and comment['body'].startswith(prefix)
                and _timestamp(comment['created_at']).timestamp() >= boundary + _MARGIN):
            return comment['id']
    raise ValueError(f'no structured handoff on {next_ref} at least 60 seconds after completion')


def require_investigation_done(c, lane: Snapshot):
    """Observe the live, exact finished Pad item; never accept cached done."""
    item = json_run(['pad', '--workspace', c['pad_workspace'], 'item', 'show',
                     lane.ref, '--format', 'json'], c['root'])
    if (item.get('workspace_id') != lane.request['pad_workspace_id']
            or item.get('id') != lane.request['pad_item_id']):
        raise ValueError('finished Pad item does not match the recorded launch identity')
    if dispatcher.fields(item).get('status') != 'done':
        raise ValueError('investigation proof requires the finished Pad task to be done')


def select(c, lane: Snapshot, *, settlement: Settlement, next_ref: str | None = None):
    """Select proof for the supplied fold; caller owns its freshness and delivery."""
    _require_started(lane)
    request = lane.request or {}
    if request.get('pad_workspace') != c['pad_workspace']:
        raise ValueError('completion requires the Pad workspace recorded at launch')
    workspace_id, item_id = request.get('pad_workspace_id'), request.get('pad_item_id')
    if not workspace_id or not item_id:
        raise ValueError('completion requires the Pad workspace and item IDs recorded at launch')
    _require_clock(c)
    if any(getattr(settlement, field) != getattr(lane, field) for field in (
            'launch_id', 'slot', 'seq', 'session_id', 'terminal', 'incarnation')):
        raise ValueError('investigation proof requires the exact launch settlement')
    marker = _NO_PR.search(settlement.result)
    at, boundary = settlement.settled_at, settlement.handoff_boundary
    if (marker is None or boundary is None or not isfinite(at) or not isfinite(boundary)
            or at < lane.accepted_at + _MARGIN or boundary < at):
        raise ValueError('investigation proof requires a standalone No-PR marker and ordered settlement boundaries')
    proof = {'kind': 'investigation', 'finished_ref': lane.ref, 'evidence': marker[1], 'settled_at': at}
    if next_ref is not None:
        proof['handoff'] = select_handoff(c, lane, next_ref=next_ref, boundary=boundary)
    # Read done after the handoff so previously observed status can't mask a reopen.
    require_investigation_done(c, lane)
    return proof
