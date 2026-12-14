"""GitHub reads, pagination, and semantic event identities."""
from base64 import b64decode
from datetime import datetime, timezone, timedelta
import json
import math
import re
import time
from urllib.parse import urlsplit
from urllib.parse import quote
from .commands import CommandError, gh
from . import github_api, groups

_workflow_check_cache = {}
_pr_group_cache = {}
_pr_churn_compare_cache = {}


def repo_move_error(c, repository=None):
    """Diagnose redirects without treating unavailable identity as a move."""
    try:
        live = (repository if repository is not None else
                gh(c, 'api', f'repos/{c["repo"]}'))['full_name']
        if isinstance(live, str) and live.casefold() != c['repo'].casefold():
            return (f'repo moved/renamed: config {c["repo"]}, GitHub {live}; '
                    'follow the MAIN.md repo-move procedure')
    except (CommandError, ValueError, KeyError, TypeError):
        pass
    return None


def _permission_unknown(error, unavailable):
    if (getattr(error, 'status', None) in (403, 404) or
            'Resource not accessible by integration' in str(error)):
        unavailable.append(str(error))
        return True
    return False


def _pr_queue(c, number):
    owner, name = c['repo'].split('/')
    query = 'query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){pullRequest(number:$number){headRefOid mergeQueueEntry{id headCommit{oid}}}}}'
    data = gh(c, 'api', 'graphql', '-f', 'query=' + query,
              '-f', 'owner=' + owner, '-f', 'name=' + name, '-F', f'number={number}')
    if data.get('errors'):
        raise ValueError('GitHub PR queue query failed')
    pull = data['data']['repository']['pullRequest']
    entry = pull['mergeQueueEntry']
    return pull.get('headRefOid'), entry


def _review_snapshot(c, reviews, head, carrier=None):
    """Keep review evidence separate from current-head and producer identity."""
    configured = c.get('publication', {}).get('review_app')
    result = []
    for review in reviews:
        user = review.get('user') or {}
        app = review.get('performed_via_github_app')
        source = 'performed_via_github_app' if app else None
        # GitHub's REST review author is a canonical App profile for App bots,
        # even when performed_via_github_app is omitted. A human's login alone
        # is never App evidence; require the GitHub-owned App URL and Bot type.
        if not app and user.get('type') == 'Bot':
            try:
                profile = urlsplit(user.get('html_url') or '')
                parts = profile.path.split('/')
                if (profile.scheme == 'https' and profile.netloc.casefold() == 'github.com' and
                        not profile.query and not profile.fragment and
                        len(parts) == 3 and parts[1] == 'apps' and parts[2] and
                        user.get('login', '').casefold() == (parts[2] + '[bot]').casefold()):
                    app = {'slug': parts[2]}
                    source = 'github_bot_profile'
            except ValueError:
                pass
        slug = (app or {}).get('slug')
        current_head = (review['commit_id'] == head
                        if review.get('commit_id') is not None else None)
        match = (slug.casefold() == configured.casefold()
                 if slug and configured else None)
        carried = bool(carrier and review.get('commit_id') == carrier['reviewed_head']
                       and review['state'] == 'APPROVED' and current_head is False)
        result.append({
            'id': review['id'], 'state': review['state'],
            'submitted_at': review.get('submitted_at'),
            'commit_id': review.get('commit_id'), 'current_head': current_head,
            'head_display': ('current head' if current_head is True else
                             f"unverified carrier of reviewed head {carrier['reviewed_head']}"
                             if carried else 'stale head' if current_head is False else 'unknown head'),
            'carrier': carrier if carried else None,
            'user': {field: user.get(field) for field in ('id', 'login', 'type', 'html_url')},
            'performed_via_github_app': review.get('performed_via_github_app'),
            'app_id': (app or {}).get('id'), 'app_slug': slug,
            'app_identity_source': source, 'review_app_match': match,
            'classification': ('carrier_of_reviewed_head' if carried else
                               'stale' if current_head is False else
                               'unknown_head' if current_head is None else
                               'wrong_app' if match is False else
                               'current_review_app' if match is True else
                               'unknown_app')})
    return result


def _review_carrier(c, p, reviews, unavailable):
    """Recognize ancestry for display only; never claim a clean remerge or approval."""
    approved = {r.get('commit_id') for r in reviews
                if r['state'] == 'APPROVED' and r.get('commit_id')
                and r['commit_id'] != p['head']['sha']}
    base = (p.get('base') or {}).get('sha')
    if not approved or not base:
        return None
    try:
        commit = gh(c, 'api', f'repos/{c["repo"]}/git/commits/{p["head"]["sha"]}')
        parents = commit['parents']
        if len(parents) != 2 or parents[0]['sha'] not in approved:
            return None
        second = parents[1]['sha']
        if second != base:
            comparison = gh(c, 'api', f'repos/{c["repo"]}/compare/{second}...{base}?per_page=1')
            if (comparison.get('status') != 'ahead' or
                    (comparison.get('merge_base_commit') or {}).get('sha') != second):
                return None
        return {'reviewed_head': parents[0]['sha'], 'head': p['head']['sha'],
                'base_parent': second, 'base': base, 'cleanliness': 'unverified'}
    except (CommandError, ValueError, KeyError, TypeError) as error:
        unavailable.append(f'PR #{p["number"]} carrier evidence unavailable: {error}')
        return None


def _recent(timestamp, cutoff):
    return not timestamp or datetime.fromisoformat(timestamp.replace('Z', '+00:00')) >= cutoff


def pages(c, endpoint):
    # --slurp preserves page boundaries for array endpoints.
    data = gh(c, 'api', '--paginate', '--slurp', endpoint)
    return [row for page in data for row in page]


def _latest_checks(checks):
    """Supersede only attempts with a proven common check producer."""
    latest = {}
    unversioned = []
    for check in checks:
        if check.get('id') is None:
            unversioned.append(check)
            continue
        is_status = check.get('status') in ('pending', 'success', 'failure', 'error')
        app = check.get('app_id', (check.get('app') or {}).get('id'))
        suite = check.get('check_suite_id', (check.get('check_suite') or {}).get('id'))
        if not is_status and (app is None or suite is None):
            # Legacy snapshots and unlinked providers cannot prove supersession.
            unversioned.append(check)
            continue
        key = (check['name'], check.get('head_sha'), is_status,
               None if is_status else (app, suite))
        previous = latest.get(key)
        if previous is None or check['id'] > previous['id']:
            latest[key] = check
    return list(latest.values()) + unversioned


def _workflow_checks(c, sha, checks, unavailable=None):
    if not any(r.get('conclusion') == 'cancelled' or
               (r.get('status') == 'completed' and
                r.get('conclusion') not in (None, 'success')) for r in checks):
        return checks
    signature = json.dumps(sorted(
        ({k: r.get(k) for k in ('id', 'check_suite', 'workflow_run_id',
                                'details_url', 'status', 'conclusion')}
         for r in checks), key=lambda r: r['id']), sort_keys=True)
    key = (c['repo'], sha)
    cached = _workflow_check_cache.get(key)
    if cached and cached[0] == signature:
        removed = cached[1]
        return [r for r in checks if r['id'] not in removed]
    retained, complete = _uncached_workflow_checks(c, sha, checks, unavailable)
    removed = {r['id'] for r in checks} - {r['id'] for r in retained}
    # One signature per head, bounded across long-running supervisor lifetimes.
    _workflow_check_cache.pop(key, None)
    if complete:
        if len(_workflow_check_cache) >= 512:
            _workflow_check_cache.pop(next(iter(_workflow_check_cache)))
        _workflow_check_cache[key] = (signature, removed)
    return retained


def _uncached_workflow_checks(c, sha, checks, unavailable=None):
    runs = []
    complete = False
    # Bounded enrichment: missing history or unavailable Actions permissions must
    # retain checks, never turn a failed check into an apparently healthy PR.
    for page in range(1, 4):
        try:
            data = gh(c, 'api', f'repos/{c["repo"]}/actions/runs?head_sha={sha}&per_page=100&page={page}')
        except CommandError as error:
            if unavailable is not None:
                _permission_unknown(error, unavailable)
            return checks, False
        rows = data.get('workflow_runs', [])
        runs.extend(r for r in rows if r.get('head_sha') == sha)
        if len(rows) < 100:
            complete = True
            break

    def newer(candidate, old):
        if candidate.get('id') == old.get('id'):
            return False
        for field in ('run_number', 'created_at', 'id'):
            if candidate.get(field) is not None and old.get(field) is not None:
                return candidate[field] > old[field]
        return False

    superseded = {
        r['id'] for r in runs
        if r.get('id') is not None and r.get('workflow_id') is not None
        and (r.get('conclusion') == 'cancelled'
             or (r.get('status') == 'completed'
                 and r.get('conclusion') not in (None, 'success')))
        and any(n.get('workflow_id') == r['workflow_id'] and newer(n, r) for n in runs)
    }
    by_suite = {}
    for run in runs:
        if run.get('check_suite_id') is not None and run.get('id') is not None:
            by_suite.setdefault(run['check_suite_id'], set()).add(run['id'])

    by_id = {r['id']: r for r in runs if r.get('id') is not None}

    def obsolete(check):
        suite = check.get('check_suite') or {}
        run_id = check.get('workflow_run_id')
        if run_id is None:
            url = urlsplit(check.get('details_url') or '')
            prefix = f'/{c["repo"]}/actions/runs/'
            if url.scheme == 'https' and url.netloc == 'github.com' and url.path.startswith(prefix):
                value = url.path[len(prefix):].split('/')[0]
                if value.isdigit():
                    run_id = int(value)
        if run_id is not None:
            run = by_id.get(run_id, {})
            if suite.get('id') is not None and suite['id'] != run.get('check_suite_id'):
                return False
            return run_id in superseded
        linked = by_suite.get(suite.get('id'), set())
        # Ambiguous suite linkage (for example a rerun sharing a suite) is not
        # proof that this particular check belongs to the obsolete attempt.
        return bool(linked) and linked <= superseded

    return [check for check in checks if not obsolete(check)], complete


def _queue_progress(c, entries, unavailable):
    """Enrich only queued synthetic heads; never confuse a lead PR with all members."""
    by_head = {}
    for entry in entries:
        head = (entry.get('headCommit') or {}).get('oid')
        if not head:
            entry['runs'] = []
            continue
        if head not in by_head:
            try:
                data = gh(c, 'api', '--paginate', '--slurp',
                          f'repos/{c["repo"]}/actions/runs?event=merge_group&head_sha={head}&per_page=100')
                runs = []
                for page in data:
                    for run in page['workflow_runs']:
                        if run['head_sha'] != head:
                            continue
                        job_pages = gh(c, 'api', '--paginate', '--slurp',
                                       f'repos/{c["repo"]}/actions/runs/{run["id"]}/jobs?filter=latest&per_page=100')
                        jobs = [job for page in job_pages for job in page['jobs']]
                        runs.append({
                            'id': run['id'], 'status': run['status'],
                            'conclusion': run['conclusion'], 'updated_at': run.get('updated_at'),
                            'jobs': sorted(
                                ({field: job.get(field) for field in
                                  ('id', 'status', 'conclusion', 'started_at', 'completed_at', 'steps')}
                                 for job in jobs), key=lambda job: job['id'])})
                by_head[head] = sorted(runs, key=lambda run: run['id'])
            except (CommandError, ValueError, KeyError) as error:
                unavailable.append(f'Merge queue progress unavailable: {error}')
                by_head[head] = None
        if by_head[head] is None:
            entry['progress_unknown'] = True
        else:
            entry['runs'] = by_head[head]


def _repository_queue(c, unavailable, metadata=None):
    repo = c['repo']
    owner, name = repo.split('/')
    metadata = metadata if metadata is not None else gh(c, 'api', f'repos/{repo}')
    branch = metadata['default_branch']
    query = 'query($owner:String!,$name:String!,$branch:String!){repository(owner:$owner,name:$name){mergeQueue(branch:$branch){entries(first:100){nodes{position state headCommit{oid} pullRequest{number}} pageInfo{hasNextPage}}}}}'
    try:
        queue = gh(c, 'api', 'graphql', '-f', 'query=' + query, '-f', 'owner=' + owner,
                   '-f', 'name=' + name, '-f', 'branch=' + branch)
        if queue.get('errors'):
            raise ValueError('GitHub queue query failed')
        mq = queue['data']['repository'].get('mergeQueue')
        if mq and mq['entries']['pageInfo']['hasNextPage']:
            raise ValueError('merge queue exceeds 100 entries')
        entries = sorted(mq['entries']['nodes'], key=lambda entry: entry['position']) if mq else []
        return metadata, entries, False
    except (CommandError, ValueError, KeyError) as error:
        unavailable.append(f'Merge queue unavailable: {error}')
        return metadata, [], True


def _idle_groups(runs):
    # Failed membership and unresolved successors need retries after compare
    # recovery, even when run status/conclusion and repository probes are stable.
    failed = [r for r in runs if r.get('conclusion') in
              ('failure', 'cancelled', 'timed_out', 'action_required')]
    return (all(r.get('status') == 'completed' for r in runs) and
            all(f.get('membership_complete') is True and
                all(r.get('membership_complete') is True or not groups.newer_group(r, f)
                    for r in runs) for f in failed))


def _idle_history(previous, cutoff, since):
    # Advance the rolling window without rescanning unchanged GitHub history.
    return {**previous,
            'prs': [p for p in previous['prs'] if _recent(p['updated_at'], cutoff)],
            'commits': [r for r in previous['commits'] if _recent(r['date'], cutoff)],
            'merge_group_runs': [r for r in previous['merge_group_runs']
                                 if _recent(r.get('created_at'), cutoff)],
            'since': since, 'idle': True, 'full_collection': False}


_REVIEW = re.compile(r'<!-- codex-review review [^\s<>]+ -->')
_FINDING = re.compile(r'F([1-9][0-9]*)')
_INLINE_FINDING = re.compile(r'<!-- codex-review finding ' + _FINDING.pattern + r' -->')
_FINDINGS_MANIFEST = re.compile(r'<!-- dlq-findings v1 ([A-Za-z0-9+/=]+) -->')
_DIVERGENCE = re.compile(r'<!-- codex-review divergence[ \t]+(?=\{)')
_MARKER_END = re.compile(r'[ \t]+-->')
_JSON = json.JSONDecoder()


def _finding_numbers(body, pattern):
    for match in pattern.finditer(body):
        try:
            yield int(match[1])
        except ValueError:
            continue


def _manifest_numbers(body):
    for match in _FINDINGS_MANIFEST.finditer(body):
        try:
            manifest = json.loads(b64decode(match[1], validate=True))
        except (ValueError, RecursionError):
            continue
        if isinstance(manifest, list):
            for finding in manifest:
                if isinstance(finding, dict) and isinstance(finding.get('id'), str):
                    if _FINDING.fullmatch(finding['id']):
                        yield from _finding_numbers(finding['id'], _FINDING)


def _bounded_marker(value, depth=16):
    # Validate before passing untrusted data into snapshot copies and serializers.
    if isinstance(value, dict):
        children = value.values()
    elif isinstance(value, list):
        children = value
    else:
        return not isinstance(value, float) or math.isfinite(value)
    return depth > 0 and all(_bounded_marker(child, depth - 1) for child in children)


def _divergence_markers(body):
    pos = 0
    while match := _DIVERGENCE.search(body, pos):
        pos = match.end()
        try:
            value, end = _JSON.raw_decode(body, pos)
        except (ValueError, RecursionError):
            continue
        if close := _MARKER_END.match(body, end):
            pos = close.end()
            if _bounded_marker(value):
                yield value


def _pr_churn(p, reviews, comments):
    rounds = max_finding = 0
    latest = None
    divergence = None
    # Use PR-scoped bodies. Commit checks can belong to another PR sharing the head.
    for source, rows in enumerate((reviews, comments)):
        for row in rows:
            body = row.get('body') or ''
            if source == 0:
                rounds += _REVIEW.search(body) is not None
                max_finding = max(max_finding, max(_manifest_numbers(body), default=0))
            else:
                max_finding = max(max_finding, max(_finding_numbers(body, _INLINE_FINDING), default=0))
            stamp = row.get('updated_at') or row.get('submitted_at') or row.get('created_at') or ''
            order = (stamp, source, row['id'])
            if latest is None or order >= latest:
                for marker in _divergence_markers(body):
                    latest, divergence = order, marker
    return {'commits': int(p.get('commits') or 0),
            'diff_lines': int(p.get('additions') or 0) + int(p.get('deletions') or 0),
            'review_rounds': rounds, 'max_finding': max_finding,
            **({'divergence': divergence} if divergence is not None else {})}


def _replacement_key(pr):
    head = pr['head']
    source = (head.get('repo') or {}).get('id')
    target = pr['base'].get('ref')
    if source and head.get('ref') and target:
        return source, head['ref'], target
    return None


def _replacement_size(c, session, repo_id, prior, head):
    if prior == head:
        return 0, 0
    key = (repo_id, prior, head)
    if key not in _pr_churn_compare_cache:
        if not session.has_rest_headroom():
            return None
        size = None
        try:
            comparison = gh(c, 'api', f'repos/{c["repo"]}/compare/{prior}...{head}?per_page=1')
            files = comparison.get('files')
            commits = comparison.get('total_commits')
            # GitHub truncates the first page's file list at 300.
            if (comparison['merge_base_commit']['sha'] == prior
                    and type(commits) is int and commits >= 0
                    and isinstance(files, list) and len(files) < 300):
                size = commits, sum(f['additions'] + f['deletions'] for f in files)
        except (CommandError, github_api.CollectionDeadlineExpired, ValueError, KeyError, TypeError):
            pass
        # Keep attempted pairs for the process lifetime, including failures.
        _pr_churn_compare_cache[key] = size
    return _pr_churn_compare_cache[key]


def _enrich_replacement_churn(c, repo_id, discovered, prs, cutoff):
    session = github_api.active_session()
    if not session or session.blocked_until > time.time():
        return
    closed = {}
    for p in discovered.values():
        if (p['state'] == 'closed' and 'merged_at' in p and p['merged_at'] is None
                and p.get('closed_at') and _recent(p['closed_at'], cutoff)
                and (key := _replacement_key(p)) is not None):
            closed.setdefault(key, []).append(p)
    if not closed:
        return

    # Required GitHub reads are complete. Bound the entire advisory pass,
    # restore the original deadline, and let the next cycle honor any backoff.
    previous_deadline = session.deadline
    end = time.monotonic() + 5
    session.deadline = end if previous_deadline is None else min(end, previous_deadline)
    try:
        for pr in prs:
            if session.blocked_until > time.time() or time.monotonic() >= session.deadline:
                break
            if 'churn' not in pr:
                continue
            p = discovered[pr['number']]
            prior = max((candidate for candidate in closed.get(_replacement_key(p), ())
                         if candidate['number'] < pr['number']
                         and candidate['closed_at'] <= pr['created_at']),
                        key=lambda candidate: (candidate['closed_at'], candidate['number']),
                        default=None)
            if prior and (prior_head := prior['head'].get('sha')):
                if (size := _replacement_size(c, session, repo_id, prior_head, pr['head'])) is not None:
                    churn = pr['churn']
                    churn['commits'] = min(churn['commits'], size[0])
                    churn['diff_lines'] = min(churn['diff_lines'], size[1])
    finally:
        session.deadline = previous_deadline


def github_com_repo_id(metadata):
    # Stock gh can also collect from an Enterprise host; its numeric IDs
    # are not comparable with github.com's.
    if not isinstance(metadata, dict):
        return None
    repo_id = metadata.get('id')
    url = metadata.get('url')
    if (type(repo_id) is int and repo_id > 0 and isinstance(url, str)
            and url.startswith('https://api.github.com/')):
        return repo_id
    return None


def _require_pr_repo(pr, repo_id):
    source_id = ((pr.get('base') or {}).get('repo') or {}).get('id')
    if type(source_id) is not int or source_id != repo_id:
        raise CommandError('GitHub PR repository ID changed or is unavailable')


def collect(c, pr_number=None, *, idle_previous=None, idle_full=False, expected_repo_id=None,
            include_carrier=True, enrich_churn=False):
    repo = c['repo']
    unavailable = []
    cutoff = datetime.now(timezone.utc) - timedelta(days=1)
    since = cutoff.isoformat().replace('+00:00', 'Z')
    # Stable URLs within each hour let the REST session revalidate with ETags.
    # The broader fetched window is trimmed to the exact cutoff below.
    query_since = cutoff.replace(minute=0, second=0, microsecond=0).isoformat().replace('+00:00', 'Z')
    metadata = None
    repo_id = expected_repo_id
    if pr_number is not None:
        p = gh(c, 'api', f'repos/{repo}/pulls/{pr_number}')
        by_number = {pr_number: p}
    else:
        # Bind the collection before gathering PR evidence from the slug.
        metadata = gh(c, 'api', f'repos/{repo}')
        repo_id = github_com_repo_id(metadata)
        try:
            prs = []
            page = 1
            while True:
                rows = gh(c, 'api', f'repos/{repo}/pulls?state=all&sort=updated&direction=desc&per_page=100&page={page}')
                prs.extend(p for p in rows if p['state'] == 'open' or p['updated_at'] >= since)
                if len(rows) < 100 or all(p['updated_at'] < since for p in rows):
                    break
                page += 1
            # Old open PRs can be below the updated cutoff.
            open_prs = pages(c, f'repos/{repo}/pulls?state=open&per_page=100')
            by_number = {p['number']: p for p in prs}
            by_number.update({p['number']: p for p in open_prs})
        except (CommandError, ValueError, KeyError, TypeError) as error:
            # Unknown discovery must not be used as proof of an empty queue.
            # Still attempt independent queue visibility, except during budget deferral.
            if idle_previous is not None and getattr(error, 'code', None) != 'github_budget_low':
                try:
                    _repository_queue(c, unavailable, metadata)
                except (CommandError, ValueError, KeyError, TypeError):
                    pass
            raise
    if repo_id is not None:
        for p in by_number.values():
            _require_pr_repo(p, repo_id)
    probe = None
    quiet = False
    idle_signature = None
    probe_runs = None
    if pr_number is None and idle_previous is not None:
        # REST discovery is ETag-gated by Session. Include recent terminal PRs:
        # open+queue alone would miss a PR opened and closed between observations.
        no_open = not any(p['state'] == 'open' for p in by_number.values())
        if no_open and not repo_move_error(c, metadata):
            branch = metadata['default_branch']
            tip = gh(c, 'api', f'repos/{repo}/git/ref/heads/{quote(branch, safe="")}')['object']['sha']
            try:
                probe_runs = gh(c, 'api', '--paginate', '--slurp',
                                f'repos/{repo}/actions/runs?event=merge_group&created=%3E{query_since}&per_page=100')
            except CommandError as error:
                if not _permission_unknown(error, unavailable):
                    raise
            idle_signature = {
                'branch': branch, 'tip': tip,
                'repository': [metadata.get('url'), metadata.get('id')],
                'prs': sorted((p['number'], p['state'], p['updated_at'], p['head']['sha'])
                              for p in by_number.values()),
                'runs': [[(r['id'], r['status'], r['conclusion'], r.get('run_attempt'),
                           r.get('updated_at'), r['head_sha'])
                          for r in page['workflow_runs']] for page in probe_runs or []]}
        unchanged = (idle_signature is not None
                     and idle_signature == idle_previous.get('_idle_signature')
                     and not unavailable and not idle_previous.get('unavailable')
                     and not idle_previous.get('merge_group_unknown')
                     and _idle_groups(idle_previous.get('merge_group_runs', [])))
        # Main-approved invariant: queue entries require an open PR. Reconfirm
        # via GraphQL on full refreshes or any changed/nonempty/unknown evidence.
        skip_queue = (not idle_full and unchanged and
                      idle_previous.get('merge_queue') == [] and
                      idle_previous.get('merge_queue_unknown') is False)
        probe = ((metadata, [], False) if skip_queue else
                 _repository_queue(c, unavailable, metadata))
        _, entries, queue_unknown = probe
        quiet = no_open and not entries and not queue_unknown and not repo_move_error(c, metadata)
        if skip_queue:
            return _idle_history(idle_previous, cutoff, since)
    result = []
    check_signatures = {}
    for p in by_number.values():
        number = p['number']
        checks = []
        comments = []
        reviews = []
        queue_entry = None
        queue_unknown = False
        churn = {}
        if p['state'] == 'open' and 'mergeable_state' not in p:
            p = gh(c, 'api', f'repos/{repo}/pulls/{number}')
            if repo_id is not None:
                _require_pr_repo(p, repo_id)
            if enrich_churn:
                by_number[number] = p
        if p['state'] == 'open':
            sha = p['head']['sha']
            check_pages = gh(c, 'api', '--paginate', '--slurp', f'repos/{repo}/commits/{sha}/check-runs?per_page=100')
            raw_checks = [r for page in check_pages for r in page['check_runs']]
            checks = [{'id': r['id'], 'name': r['name'], 'status': r['status'],
                       'conclusion': r['conclusion'], 'completed_at': r.get('completed_at'),
                       'app_id': (r.get('app') or {}).get('id'),
                       'app_slug': (r.get('app') or {}).get('slug'),
                       'check_suite_id': (r.get('check_suite') or {}).get('id')}
                      for r in _latest_checks(_workflow_checks(c, sha, raw_checks, unavailable))]
            statuses = pages(c, f'repos/{repo}/commits/{sha}/statuses?per_page=100')
            latest = {}
            for s in statuses:
                latest.setdefault(s['context'], s)
            checks += [{'id': s['id'], 'name': s['context'], 'status': s['state'],
                        'conclusion': s['state'], 'completed_at': s.get('updated_at')}
                       for s in latest.values()]
            check_signatures[number] = {'raw': raw_checks, 'statuses': latest}
            comments = pages(c, f'repos/{repo}/pulls/{number}/comments?per_page=100')
            comments += pages(c, f'repos/{repo}/issues/{number}/comments?per_page=100')
            reviews = pages(c, f'repos/{repo}/pulls/{number}/reviews?per_page=100')
            churn = {'churn': _pr_churn(p, reviews, comments)}
            try:
                _, queue_entry = _pr_queue(c, number)
            except (CommandError, ValueError, KeyError, TypeError) as error:
                unavailable.append(f'PR #{number} merge queue unavailable: {error}')
                queue_unknown = True
        merged = p.get('merged_at')
        head_repo = (p['head'].get('repo') or {}).get('full_name') or ''
        result.append({'number': number, 'title': p['title'], 'url': p['html_url'], 'branch': p['head']['ref'], 'head': p['head']['sha'],
                       'head_in_project': head_repo.lower() == repo.lower(),
                       **churn,
                       'state': 'merged' if merged else p['state'], 'created_at': p['created_at'],
                       'draft': p.get('draft', False), 'labels': [label['name'] for label in p.get('labels', [])],
                       'hold_label': c.get('publication', {}).get('hold_label', 'hold'),
                       'auto_merge': p.get('auto_merge'),
                       'auto_merge_unknown': 'auto_merge' not in p,
                       'merge_queue_entry': queue_entry, 'merge_queue_unknown': queue_unknown,
                       'updated_at': p['updated_at'], 'merge_state': (p.get('mergeable_state') or 'unknown').upper(),
                       'closed_at': p['closed_at'], 'merged_at': merged,
                       'time_to_merge_seconds': int((datetime.fromisoformat(merged.replace('Z', '+00:00')) - datetime.fromisoformat(p['created_at'].replace('Z', '+00:00'))).total_seconds()) if merged else None,
                       'checks': sorted(checks, key=lambda x: (x['name'], x['id'])),
                       'comments': sorted([{'id': x['id'], 'updated_at': x.get('updated_at', x.get('submitted_at')), 'url': x.get('html_url')} for x in comments], key=lambda x: (x['id'], x['url'] or '')),
                       'reviews': _review_snapshot(
                           c, reviews, p['head']['sha'],
                           _review_carrier(c, p, reviews, unavailable) if include_carrier else None)})
    cached = None
    signature = None
    merge_group_unknown = False
    if pr_number is not None:
        cache_key = (repo, pr_number, repo_id) if repo_id is not None else (repo, pr_number)
        signature = json.dumps({'prs': [
            {k: p[k] for k in ('head', 'state', 'updated_at', 'merge_state', 'checks')}
            for p in result], 'checks': check_signatures}, sort_keys=True)
        cached = _pr_group_cache.get(cache_key)
    # A cold read is necessary even for a healthy, nonqueued PR: a previous
    # same-head group may have failed after leaving the queue. Once discovered,
    # own-group evidence keeps history live for failure and supersession changes.
    refresh = (cached is None or cached[0] != signature or
               any(pr_number in r.get('prs', []) or
                   (not r.get('membership_complete') and
                    (r.get('status') != 'completed' or
                     r.get('conclusion') in ('failure', 'cancelled', 'timed_out', 'action_required')))
                   for r in cached[1]) or
               any(p.get('merge_queue_unknown') or p.get('merge_queue_entry') is not None
                   for p in result))
    if refresh:
        try:
            run_pages = (probe_runs if probe_runs is not None else
                         gh(c, 'api', '--paginate', '--slurp', f'repos/{repo}/actions/runs?event=merge_group&created=%3E{query_since}&per_page=100'))
            runs = [{'id': r['id'], 'branch': r['head_branch'], 'head_sha': r['head_sha'],
                     'associated_prs': [p['number'] for p in r.get('pull_requests', [])],
                     'created_at': r.get('created_at'),
                     'status': r['status'], 'conclusion': r['conclusion'], 'url': r['html_url']}
                    for page in run_pages for r in page['workflow_runs']
                    if _recent(r.get('created_at'), cutoff)]
            if pr_number is not None:
                runs = groups.resolve(c, runs, pr_number=pr_number, queued_heads={
                    (p['merge_queue_entry'].get('headCommit') or {}).get('oid')
                    for p in result if p.get('merge_queue_entry')})
        except CommandError as error:
            if not _permission_unknown(error, unavailable):
                raise
            runs = cached[1] if cached else []
            merge_group_unknown = True
    else:
        runs = [r for r in cached[1] if _recent(r.get('created_at'), cutoff)]
    if pr_number is not None and not unavailable:
        _pr_group_cache.pop(cache_key, None)
        if len(_pr_group_cache) >= 512:
            _pr_group_cache.pop(next(iter(_pr_group_cache)))
        _pr_group_cache[cache_key] = (signature, runs)
    if pr_number is not None:
        return {'prs': result, 'merge_group_runs': runs, 'unavailable': unavailable,
                'merge_group_unknown': merge_group_unknown}
    repo_metadata, entries, queue_unknown = probe or _repository_queue(c, unavailable, metadata)
    default_branch = repo_metadata['default_branch']
    _queue_progress(c, entries, unavailable)
    runs = groups.resolve(c, runs, queued_heads={
        (entry.get('headCommit') or {}).get('oid') for entry in entries
        if (entry.get('headCommit') or {}).get('oid')})
    commits = pages(c, f'repos/{repo}/commits?sha={default_branch}&since={query_since}&per_page=100')
    commits = [x for x in commits if _recent(x['commit']['committer']['date'], cutoff)]
    if enrich_churn and repo_id is not None:
        _enrich_replacement_churn(c, repo_id, by_number, result, cutoff)
    return {'prs': sorted(result, key=lambda x: x['number']), 'merge_queue': entries,
            'merge_queue_unknown': queue_unknown,
            'merge_group_runs': runs, 'merge_group_unknown': merge_group_unknown,
            'default_branch': default_branch, 'unavailable': unavailable,
            'repo_id': repo_id,
            'repo_move_error': repo_move_error(c, repo_metadata),
            'commits': [{'sha': x['sha'], 'url': x['html_url'], 'date': x['commit']['committer']['date']} for x in commits], 'since': since,
            **({'idle': quiet and not unavailable and _idle_groups(runs)
                       and (not idle_previous or idle_signature == idle_previous.get('_idle_signature')),
                'full_collection': True,
                '_idle_signature': idle_signature} if idle_previous is not None else {})}


_FAILED_CONCLUSIONS = frozenset((
    'failure', 'error', 'timed_out', 'cancelled', 'action_required', 'startup_failure', 'stale'))


def _failing_checks(p):
    return sorted({x['name'] for x in _latest_checks(p.get('checks', []))
                   if x.get('conclusion') in _FAILED_CONCLUSIONS})


def checks_conclusion(p):
    """Return the overall pending/success/failure state of effective PR checks."""
    checks = _latest_checks(p.get('checks', []))
    if any(x.get('conclusion') in _FAILED_CONCLUSIONS for x in checks):
        return 'failure'
    if not checks or any(
            x.get('status') not in ('completed', 'success') or
            x.get('conclusion') not in ('success', 'neutral', 'skipped')
            for x in checks):
        return 'pending'
    return 'success'


def _publication_state(p):
    hold_label = p.get('hold_label', 'hold').casefold()
    return {
        'hold': (any(label.casefold() == hold_label for label in p['labels'])
                 if 'labels' in p else None),
        'draft': p.get('draft'),
        'auto_merge': (p['auto_merge'] is not None
                       if 'auto_merge' in p and not p.get('auto_merge_unknown') else None),
        'merge_queue': (p['merge_queue_entry'] is not None
                        if 'merge_queue_entry' in p and not p.get('merge_queue_unknown') else None),
    }


def initial_event(p):
    reasons = []
    if p['state'] in ('merged', 'closed'):
        reasons.append(p['state'])
    else:
        if p.get('merge_state') == 'DIRTY':
            reasons.append('DIRTY')
        failed = _failing_checks(p)
        if failed:
            reasons.append('failing checks: ' + ', '.join(failed))
        publication = _publication_state(p)
        reasons.extend(detail for field, detail in (
            ('hold', 'hold active'), ('draft', 'draft'))
            if publication[field] is True)
    if not reasons:
        return None
    detail = '; '.join(reasons)
    failures = sorted(
        ((x.get('id'), x['name'], x.get('conclusion'), x.get('completed_at'))
         for x in _latest_checks(p.get('checks', [])) if x.get('conclusion') in _FAILED_CONCLUSIONS),
        key=lambda x: (x[1], str(x[0]), x[2] or '', x[3] or ''))
    evidence = json.dumps(failures, separators=(',', ':'))
    return {'key': f'pr:{p["number"]}:initial:{p.get("updated_at", p["head"])}:{p["head"]}:{detail}:failing={evidence}',
            'subject': f'PR #{p["number"]} initial state: {detail}', 'pr': p['number'],
            'branch': p['branch'], 'body': p['url'] + '\n' + detail}


def _reviews_without_carrier(reviews):
    return [
        {key: ('stale' if key == 'classification' and value == 'carrier_of_reviewed_head' else value)
         for key, value in review.items() if key not in ('carrier', 'head_display')}
        for review in reviews] if reviews is not None else None


def events(previous, current, *, aggregate_checks=False, compare_auto_merge=True,
           compare_carrier_display=True):
    old = {p['number']: p for p in previous.get('prs', [])}
    events = []
    for p in current['prs']:
        before = old.get(p['number'])
        if before is None:
            initial = initial_event(p)
            if initial:
                events.append(initial)
            elif previous:
                events.append({'key': f'pr:{p["number"]}:opened:{p["head"]}', 'subject': f'PR #{p["number"]} {p["state"]}', 'pr': p['number'], 'branch': p['branch'], 'body': p['url']})
            continue
        old_publication = _publication_state(before)
        if not compare_auto_merge:
            old_publication['auto_merge'] = None
        publication = _publication_state(p)
        auto_merge_cleared = (old_publication['auto_merge'] is True and
                              publication['auto_merge'] is False)
        for field, descriptions in (
                ('hold', ('hold removed', 'hold added')),
                ('draft', ('draft ready', 'draft converted')),
                ('auto_merge', ('auto_merge disarmed', 'auto_merge armed')),
                ('merge_queue', ('merge_queue exited', 'merge_queue entered'))):
            value = publication[field]
            # GitHub consumes the auto-merge request on enqueue or merge.
            if p['state'] == 'merged' and field in ('auto_merge', 'merge_queue'):
                continue
            if field == 'auto_merge' and auto_merge_cleared and publication['merge_queue'] is True:
                continue
            if (value is not None and old_publication[field] is not None and
                    value != old_publication[field]):
                detail = descriptions[int(value)]
                if field == 'auto_merge' and auto_merge_cleared and publication['merge_queue'] is None:
                    detail = 'auto_merge cleared; queue state unknown'
                elif field == 'merge_queue' and value and auto_merge_cleared:
                    detail = 'merge_queue entered (auto-merge consumed)'
                occurrence = p.get('updated_at', p['head'])
                evidence_field = {'auto_merge': 'auto_merge',
                                  'merge_queue': 'merge_queue_entry'}.get(field)
                evidence = json.dumps(
                    (p if value else before).get(evidence_field)
                    if evidence_field else value, sort_keys=True)
                events.append({
                    'key': f'pr:{p["number"]}:{field}:{occurrence}:{value}:{evidence}',
                    'subject': f'PR #{p["number"]} {detail}', 'pr': p['number'],
                    'branch': p['branch'], 'body': p['url'] + '\n' + detail})
        if p['state'] == 'open':
            # Hold has its own event; ignore label ordering and hold spelling.
            if 'labels' in before and 'labels' in p:
                hold_label = p.get('hold_label', 'hold').casefold()
                old_labels = set(before['labels'])
                labels = set(p['labels'])
                added = sorted(label for label in labels - old_labels
                               if label.casefold() != hold_label)
                removed = sorted(label for label in old_labels - labels
                                 if label.casefold() != hold_label)
                if added or removed:
                    value = json.dumps({'added': added, 'removed': removed}, sort_keys=True)
                    occurrence = p.get('updated_at', p['head'])
                    events.append({
                        'key': f'pr:{p["number"]}:labels:{occurrence}:{value}',
                        'subject': f'PR #{p["number"]} labels changed', 'pr': p['number'],
                        'branch': p['branch'], 'body': p['url'] + '\nlabels: ' + value})
        fields = ('state', 'head', 'merge_state', 'checks', 'comments', 'reviews') if p['state'] == 'open' else ('state',)
        for field in fields:
            if field not in before and field == 'merge_state' and p.get(field) != 'DIRTY':
                continue
            changed = before.get(field) != p.get(field)
            if changed and field == 'reviews' and not compare_carrier_display:
                changed = _reviews_without_carrier(before.get(field)) != _reviews_without_carrier(p.get(field))
            if field == 'checks' and aggregate_checks:
                conclusion = checks_conclusion(p)
                changed = (before['head'], checks_conclusion(before)) != (p['head'], conclusion)
                value = json.dumps({'head': p['head'], 'conclusion': conclusion}, sort_keys=True)
            else:
                value = json.dumps(p.get(field), sort_keys=True)
            if changed:
                occurrence = p.get('updated_at', p['head'])
                detail = (f'checks changed: {conclusion}' if field == 'checks' and aggregate_checks
                          else f'{field} changed: {p["state"]}')
                if field == 'checks':
                    failed = _failing_checks(p)
                    if failed:
                        detail += '; failing checks: ' + ', '.join(failed)
                events.append({'key': f'pr:{p["number"]}:{field}:{occurrence}:{value}', 'subject': f'PR #{p["number"]} {detail}', 'pr': p['number'], 'branch': p['branch'], 'body': p['url'] + '\n' + field + ': ' + value})
    old_runs = {(r['id'], r['conclusion']): set(r.get('prs', []) or [None]) for r in previous.get('merge_group_runs', [])}
    for r in current['merge_group_runs']:
        if r['conclusion'] in ('failure', 'cancelled', 'timed_out', 'action_required'):
            already = old_runs.get((r['id'], r['conclusion']), set())
            for number in r.get('prs', []) or [None]:
                if number in already:
                    continue
                p = next((p for p in current['prs'] if p['number'] == number), None)
                detail = r['url'] + ('\nGroup membership unresolved; notify coordinator for reconciliation.' if not r.get('membership_complete') else '')
                events.append({'key': f'group:{r["id"]}:{r["conclusion"]}:{number}', 'subject': f'Merge group {r["id"]} {r["conclusion"]}', 'pr': number, 'branch': p['branch'] if p else None, 'body': detail})
    return events
