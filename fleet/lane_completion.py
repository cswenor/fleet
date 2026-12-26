"""Read-only completion proof for a disposable journal-backed launch."""

from dataclasses import dataclass
from math import isfinite
import re
from urllib.parse import urlencode

from . import dispatcher, github_api
from .commands import CommandError, gh, json_run, run
from .github import external_read_target, external_repo, github_com_repo_id, require_named_repo_id
from .lanelog import Snapshot
from .restart import _has_handoff_action, _timestamp

_MARGIN = 60
_REF = re.compile(r'[A-Z]+-\d+')
_SHA = re.compile(r'[0-9a-f]{40}')
_NO_PR = re.compile(r'^No-PR:[ \t]*(\S[^\r\n]*)\r?$', re.M | re.I)
_ACTION_SEPARATOR = re.compile(r'[^A-Za-z0-9]+')
_ACTION_LETTER = re.compile('[a-z]')
_ACTION_PLACEHOLDER = re.compile(
    r'\b(?:t ?b ?[dac]|t ?o ?d ?o|placeholder|next step|'
    r'to be (?:determined|announced|decided|confirmed))\b',
)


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


def _pull(c, lane, pr, *, exact_branch, allow_closed=False):
    _require_started(lane)
    request = lane.request or {}
    repo, repo_id, branch = request.get('repo'), request.get('repo_id'), request.get('branch')
    if (not isinstance(repo, str) or not re.fullmatch(r'[\w.-]+/[\w.-]+', repo)
            or type(repo_id) is not int or repo_id < 1 or not isinstance(branch, str) or not branch):
        raise ValueError('merge proof requires a repository ID and exact branch recorded at launch')
    if type(pr) is not int or pr < 1:
        raise ValueError('merge proof requires a positive PR number')
    _require_clock(c)

    configured_repo = c['repo'].casefold()
    repos = 'https://api.github.com/repos/'
    root = repos + c['repo']
    if repo.casefold() != configured_repo:
        try:
            recorded_id = github_com_repo_id(gh(c, 'api', repos + repo))
            configured_id = github_com_repo_id(gh(c, 'api', root))
        except CommandError as exc:
            raise ValueError('merge proof could not verify the renamed repository ID') from exc
        if not recorded_id == configured_id == repo_id:
            raise ValueError('merge proof requires both repository names to resolve to the launch repository ID')
    return _pull_at(c, lane, root, configured_repo, repo_id, pr,
                    branch if exact_branch else None, allow_closed=allow_closed)


def _pull_at(c, lane, root, repo, repo_id, pr, branch, *, allow_closed=False):
    try:
        pull = gh(c, 'api', f'{root}/pulls/{pr}')
        head = pull['head']
        source = head['repo']
        source_repo = source['full_name'].casefold()
        source_id, base_id = source['id'], pull['base']['repo']['id']
        source_branch, head_sha = head['ref'], head['sha']
        number = pull['number']
        closed = allow_closed and pull.get('state') == 'closed' and pull['merged_at'] is None
        if closed:
            closed_at = _timestamp(pull['closed_at']).timestamp()
            merged_at = None
        else:
            merged_at = _timestamp(pull['merged_at']).timestamp()
    except (CommandError, KeyError, TypeError, AttributeError, ValueError) as exc:
        raise ValueError('merged GitHub PR evidence unavailable') from exc
    if (number != pr or source_repo != repo or source_id != repo_id or base_id != repo_id
            or (branch is not None and source_branch != branch)):
        requirement = ' and source branch' if branch is not None else ''
        raise ValueError('merge proof requires the exact PR base and source repository IDs' + requirement)
    if closed and closed_at <= lane.accepted_at:
        raise ValueError('PR must have closed after launch acceptance')
    return root, source_branch, head_sha, merged_at


def select_merge(c, lane: Snapshot, *, pr: int, allow_closed=False):
    """Prove a merge, or return None for an exact closed unmerged PR when allowed."""
    root, _, head_sha, merged_at = _pull(c, lane, pr, exact_branch=True, allow_closed=allow_closed)
    if merged_at is None:
        return None
    return _merge_head(c, lane, root, pr, head_sha, merged_at, ordinary=True)


def _merge_head(c, lane, root, pr, head_sha, merged_at, *, ordinary=False):
    cutoff = lane.accepted_at + _MARGIN
    if merged_at < cutoff:
        raise ValueError('PR merged less than 60 seconds after launch acceptance')
    if not isinstance(head_sha, str) or not _SHA.fullmatch(head_sha):
        raise ValueError('merged PR has no valid final head SHA')

    try:
        commit = gh(c, 'api', f'{root}/git/commits/{head_sha}')
        commit_sha = commit['sha']
        committed_at = _timestamp(commit['committer']['date']).timestamp()
    except (CommandError, KeyError, TypeError, ValueError) as exc:
        raise ValueError('GitHub final head commit evidence unavailable') from exc
    if commit_sha != head_sha:
        raise ValueError('GitHub commit does not match the final PR head')
    if committed_at < cutoff:
        resumed_head = lane.request.get('resumed_park', {}).get('head') if ordinary else None
        if head_sha != resumed_head:
            message = 'final head committed less than 60 seconds after launch acceptance'
            if ordinary:
                message += '; Main can use retire --attest-pr N --evidence TEXT after verifying the merge'
            raise ValueError(message)
    return {'kind': 'merge', 'finished_ref': lane.ref, 'pr': pr, 'head_sha': head_sha,
            'merged_at': merged_at, 'committed_at': committed_at}


def require_manual_external(c, lane):
    if lane.request.get('auto_merge') or c.get('publication', {}).get('mode', 'manual') != 'manual':
        raise ValueError('external merge attribution requires manual publication')


def select_external_merge(c, lane, *, repo, pr, branch, head):
    """Prove the declared external merge before storing it in this launch's canonical result."""
    _require_started(lane)
    require_manual_external(c, lane)
    repo = external_repo(c, repo)
    if repo == c['repo'] or repo == lane.request['repo'].casefold():
        raise ValueError('external merge attribution requires a repository other than the launch repository')
    if (type(pr) is not int or pr < 1 or not branch or any(ch.isspace() for ch in branch)
            or not head or not _SHA.fullmatch(head)):
        raise ValueError('external merge requires a positive PR number, exact branch and full head SHA')
    prefix = f'{lane.ref.lower()}-'
    if not branch.startswith(prefix):
        raise ValueError(f'external merge source branch must start with {prefix}')
    target = external_read_target(c, repo)
    _require_clock(c)
    root = f'https://api.github.com/repos/{repo}'
    with github_api.Session(target) as session:
        session.require_app = bool(target.get('github', {}).get('read_auth'))
        repo_id = require_named_repo_id(gh(target, 'api', root), repo)
        if repo_id == lane.request['repo_id']:
            raise ValueError('external merge attribution requires a different repository ID than the launch')
        _, source_branch, head_sha, merged_at = _pull_at(target, lane, root, repo, repo_id, pr, branch)
        if head_sha != head:
            raise ValueError('merged PR does not match the declared final head SHA')
        proof = _merge_head(target, lane, root, pr, head_sha, merged_at)
    return {**proof, 'repo': repo, 'pr_repo_id': repo_id, 'source_branch': source_branch}


def _continuation_merge(c, release):
    """Resolve the exact retired PR to a commit on the next piece's target."""
    pr = release['pr']
    refusal = 'launch withheld: continuation requires the exact merge into main for the retired PR'
    try:
        pull = gh(c, 'api', f'https://api.github.com/repos/{c["repo"]}/pulls/{pr}')
        head, base = pull['head'], pull['base']
        merge = pull['merge_commit_sha']
        if (pull['number'] == pr and base['ref'] == 'main'
                and head['repo']['id'] == base['repo']['id'] == release['repo_id']
                and head['sha'] == release['head_sha']
                and _timestamp(pull['merged_at']).timestamp() == release['merged_at']
                and isinstance(merge, str) and _SHA.fullmatch(merge)):
            return {'main_merge': merge, 'main_repo_id': release['repo_id']}
    except (CommandError, OSError, KeyError, TypeError, ValueError) as exc:
        raise ValueError(refusal) from exc
    raise ValueError(refusal)


def require_closed_pr(c, lane: Snapshot, *, pr: int):
    """Refresh closure evidence at the send boundary without reading a commit."""
    _, _, _, merged_at = _pull(c, lane, pr, exact_branch=True, allow_closed=True)
    if merged_at is not None:
        raise ValueError('PR is no longer closed without merge; retry with merge proof')


def select_attested_merge(c, lane: Snapshot, *, pr: int):
    """Check independent PR facts; only guarded retirement accepts Main's attribution."""
    _, source_branch, head_sha, merged_at = _pull(c, lane, pr, exact_branch=False)
    if merged_at <= lane.accepted_at:
        raise ValueError('attested PR must have merged after launch acceptance')
    if not isinstance(head_sha, str) or not _SHA.fullmatch(head_sha):
        raise ValueError('merged PR has no valid final head SHA')
    return {'kind': 'merge', 'finished_ref': lane.ref, 'pr': pr, 'head_sha': head_sha,
            'source_branch': source_branch, 'merged_at': merged_at}


def select_attested_no_pr(c, lane: Snapshot, *, settled_at: float):
    """Check Pad and branch history without interpreting the settled result's prose."""
    _require_started(lane)
    request = lane.request
    repo, repo_id, branch = request.get('repo'), request.get('repo_id'), request.get('branch')
    if (not isinstance(repo, str) or repo.casefold() != c['repo'].casefold()
            or type(repo_id) is not int or repo_id < 1 or not branch):
        raise ValueError('no-PR attestation requires the repository and branch recorded at launch')
    if (request.get('pad_workspace') != c['pad_workspace']
            or not request.get('pad_workspace_id') or not request.get('pad_item_id')):
        raise ValueError('no-PR attestation requires the Pad workspace and item recorded at launch')
    if not isfinite(settled_at) or settled_at <= lane.accepted_at:
        raise ValueError('no-PR attestation requires settlement after launch acceptance')
    _require_clock(c)
    require_investigation_done(c, lane)

    root = f'https://api.github.com/repos/{c["repo"]}'
    unavailable = 'could not verify merged PR history for the launch branch'
    cutoff = lane.accepted_at - _MARGIN
    try:
        remote_repo = gh(c, 'api', root)
        full_name = remote_repo['full_name']
        if remote_repo['id'] != repo_id or full_name.casefold() != repo.casefold():
            raise ValueError('GitHub repository identity changed since launch')
        query = urlencode({'state': 'closed', 'head': f'{full_name.split("/")[0]}:{branch}', 'per_page': 100})
        pages = gh(c, 'api', '--paginate', '--slurp', f'{root}/pulls?{query}')
        if not isinstance(pages, list) or not pages or not all(isinstance(page, list) for page in pages):
            raise ValueError('invalid GitHub PR pages')
        for page in pages:
            for pull in page:
                merged = pull['merged_at']
                if merged is None:
                    continue
                # Reuse the clock margin in reverse: a recent pre-launch
                # timestamp does not reliably establish that the merge predates launch.
                if _timestamp(merged).timestamp() < cutoff:
                    continue
                head = pull['head']
                if head['ref'] != branch:
                    continue
                if pull['base']['repo']['id'] != repo_id:
                    raise ValueError('GitHub PR base repository ID changed')
                if head['repo']['id'] == repo_id:
                    raise ValueError(f"PR #{pull['number']} merged from the launch branch within 60 seconds before launch or later")
    except (CommandError, KeyError, TypeError, AttributeError) as exc:
        raise ValueError(unavailable) from exc
    return {'kind': 'investigation', 'finished_ref': lane.ref, 'settled_at': settled_at}


def _has_concrete_action(action, *, reject_angle_fields=False):
    # Only the declaration line counts; context below it cannot supply the action.
    first = next(iter(action.splitlines()), '')
    if reject_angle_fields and not _has_handoff_action(first, letters_only=True):
        return False
    # Non-ASCII characters and markup are word separators. Any listed
    # marker vetoes the line, even when it also contains real action text.
    normalized = _ACTION_SEPARATOR.sub(' ', first).lower()
    return _ACTION_LETTER.search(normalized) is not None and not _ACTION_PLACEHOLDER.search(normalized)


def select_handoff(c, lane: Snapshot, *, next_ref: str, boundary: float, comment_id=None):
    """Check NEXT in the original Pad workspace; a recorded continuation needs text outside angle fields."""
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
        if comment.get('workspace_id') != workspace_id:
            continue
        if comment_id is not None and (comment.get('id') != comment_id
                                       or comment.get('item_id') != request.get('pad_item_id')):
            continue
        body = comment['body']
        if (body.startswith(prefix)
                and _has_concrete_action(body[len(prefix):], reject_angle_fields=comment_id is not None)
                and _timestamp(comment['created_at']).timestamp() >= boundary + _MARGIN):
            return comment['id']
    raise ValueError(f'no structured handoff with a concrete Next-Action on {next_ref} '
                     'at least 60 seconds after completion')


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
