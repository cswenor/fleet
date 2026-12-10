"""Fail-closed publication admission and Builder-App-only native arming."""
from datetime import datetime
import os
import re
import subprocess
from pathlib import Path

from . import config, dispatcher, state, threads
from .review_bot_api import APIError, GitHub, app_client
from .review_bot_apps import verify_app, verify_installation
from .review_bot_ruleset import RepositoryMergeMethodUnavailable, verify_live_ruleset
from .github import _queued
from .commands import CommandError


# Match the Review App's merge-gate semantics, including quoted/nested items,
# continuation lines and gates hidden in Markdown comments or code blocks.
_GATE = re.compile(
    r'^[ \t]*(?:(?:>|[-*+][ \t]|\d{1,9}[.)][ \t])[ \t]*)*'
    r'(?:[-*+]|\d{1,9}[.)])[ \t]+\[([ xX])\]'
    r'(?:[ \t]+|[ \t]*\r?\n[ \t>]*)gate:([^\r\n]*)', re.I | re.M)


def guard(c):
    """Obtain fresh operator-visible protection, never a cached authorization."""
    if c.get('publication', {}).get('mode') != 'auto_merge':
        return {'required': False, 'verified': True}
    try:
        receipt = verify_live_ruleset(c, require_publication=True)
        if not isinstance(receipt, dict) or receipt.get('verified') is not True:
            raise ValueError('unverified protection')
        return {**receipt, 'required': True}
    except RepositoryMergeMethodUnavailable as exc:
        return {'required': True, 'verified': False, 'reason': str(exc)}
    except ValueError:
        return {'required': True, 'verified': False,
                'reason': 'auto-merge blocked: live ruleset is unverified; run review-bot ruleset --dry-run with operator auth and bypass visibility'}


def _pull(client, c, pr):
    pull = client.request('GET', f'/repos/{c["repo"]}/pulls/{pr}')
    if (not isinstance(pull, dict) or pull.get('number') != pr
            or pull.get('base', {}).get('repo', {}).get('full_name', '').lower() != c['repo'].lower()
            or pull.get('head', {}).get('repo', {}).get('full_name', '').lower() != c['repo'].lower()
            or pull.get('base', {}).get('ref') != 'main'):
        raise ValueError('arming withheld: live PR repository or main base is unavailable or mismatched')
    return pull


def _eligible(client, c, pr, head):
    pull = _pull(client, c, pr)
    if (pull.get('state') != 'open' or pull.get('merged') is not False
            or pull.get('draft') is not False or pull.get('head', {}).get('sha') != head):
        raise ValueError('arming withheld: PR must be open, non-draft and at the exact requested head')
    labels = pull.get('labels')
    if (not isinstance(labels, list)
            or any(not isinstance(label, dict) or not isinstance(label.get('name'), str) for label in labels)
            or any(label['name'].lower() == 'hold' for label in labels)):
        raise ValueError('arming withheld: hold label present or label visibility unavailable')
    body = pull.get('body')
    if 'body' not in pull or (body is not None and not isinstance(body, str)):
        raise ValueError('arming withheld: PR Gate visibility unavailable')
    if any(match[1] == ' ' for match in _GATE.finditer(body or '')):
        raise ValueError('arming withheld: PR has an unchecked Gate')
    # Per-author effective human review, not the globally latest review. Comments
    # and pending reviews do not withdraw an earlier request for changes.
    effective = {}
    for page in range(1, 101):
        reviews = client.request('GET', f'/repos/{c["repo"]}/pulls/{pr}/reviews?per_page=100&page={page}')
        if not isinstance(reviews, list):
            raise ValueError('arming withheld: human review visibility unavailable')
        for review in reviews:
            if not isinstance(review, dict) or not isinstance(review.get('user'), dict):
                raise ValueError('arming withheld: human review visibility unavailable')
            user = review['user']
            if user.get('type') == 'Bot':
                continue
            if user.get('type') != 'User' or type(user.get('id')) is not int:
                raise ValueError('arming withheld: human review identity unavailable')
            status = review.get('state')
            if status not in ('APPROVED', 'DISMISSED', 'CHANGES_REQUESTED', 'COMMENTED', 'PENDING'):
                raise ValueError('arming withheld: human review state unavailable')
            if status in ('APPROVED', 'DISMISSED', 'CHANGES_REQUESTED'):
                try:
                    submitted = datetime.fromisoformat(review['submitted_at'].replace('Z', '+00:00')).timestamp()
                    review_id = review['id']
                    if type(review_id) is not int:
                        raise ValueError()
                except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
                    raise ValueError('arming withheld: human review ordering unavailable') from None
                order = (submitted, review_id)
                prior = effective.get(user['id'])
                if prior is None or order > prior[0]:
                    effective[user['id']] = (order, status)
        if len(reviews) < 100:
            break
    else:
        raise ValueError('arming withheld: human review visibility incomplete')
    if any(status == 'CHANGES_REQUESTED' for _, status in effective.values()):
        raise ValueError('arming withheld: human changes-requested veto is active')

def _baseline_launch(c, slot, launch_id, caller):
    policy = c['publication']
    if policy['mode'] != 'auto_merge' or policy['baseline_only'] is not True:
        raise ValueError('BASELINE-ONLY withheld: live auto_merge policy has not opted in')
    if slot not in c['builder']['slots']:
        raise ValueError('BASELINE-ONLY preflight must run in the current builder slot')
    launch = state.read(c, 'launches', {}).get(slot, {})
    if (launch.get('id') != launch_id or launch.get('terminal') != caller
            or launch.get('publication_baseline_only') is not True
            or launch.get('publication_release') != policy['release']
            or launch.get('publication_repo') != c['repo']
            or launch.get('publication_config') != c['_path']
            or launch.get('pad_workspace') != c['pad_workspace']
            or not launch.get('branch') or not launch.get('ref')
            or state.read(c, 'reconciliations', {}).get(launch_id, {}).get('launch_id') == launch_id
            or state.read(c, 'retirements', {}).get(slot, {}).get('launch_id') == launch_id):
        raise ValueError('BASELINE-ONLY withheld: current launch has no matching publication allowance')
    return launch


def _baseline_head(client, c, pr, head, branch):
    try:
        pull = _pull(client, c, pr)
        if (pull.get('state') == 'open' and pull.get('merged') is False
                and pull['head'].get('sha') == head and pull['head'].get('ref') == branch):
            return
    except (AttributeError, KeyError, TypeError):
        pass
    raise ValueError('BASELINE-ONLY withheld: open PR head or launch branch mismatched or unavailable')


def _baseline_comment(client, root, pr, comment_id, actor_id):
    comment = client.request('GET', f'{root}/issues/comments/{comment_id}')
    author = comment.get('user') if isinstance(comment, dict) else None
    if (not isinstance(author, dict) or author.get('type') != 'User'
            or type(author.get('id')) is not int or author['id'] != actor_id
            or comment.get('id') != comment_id
            or not isinstance(comment.get('issue_url'), str)
            or comment['issue_url'].lower() != f'https://api.github.com{root}/issues/{pr}'.lower()
            or not isinstance(comment.get('body'), str)):
        raise ValueError('BASELINE-ONLY withheld: evidence must be your comment on this PR')
    return comment['body']


def _baseline_evidence(c, client, pr, head, launch_id, comment_id):
    """Resolve follow-ups, then provide a fresh evidence check for the arm boundary."""
    if pr < 1 or comment_id < 1 or not re.fullmatch(r'[0-9a-f]{40}', head):
        raise ValueError('BASELINE-ONLY requires a positive PR/comment ID and a full lowercase head SHA')
    if not re.fullmatch(r'[1-9][0-9]*', launch_id):
        raise ValueError('BASELINE-ONLY requires the exact launch ID from the launch prompt')
    slot = str(Path.cwd().resolve())
    caller = threads.identity(c)
    launch = _baseline_launch(c, slot, launch_id, caller)
    root = f'/repos/{c["repo"]}'
    who = client.request('GET', '/user')
    if not isinstance(who, dict) or type(who.get('id')) is not int:
        raise ValueError('BASELINE-ONLY withheld: GitHub commenter identity unavailable')
    body = _baseline_comment(client, root, pr, comment_id, who['id'])
    lines = body.strip().splitlines()
    if len(lines) < 3 or lines[:2] != ['BASELINE-ONLY', f'Head: {head}']:
        raise ValueError('BASELINE-ONLY withheld: missing exact-head BASELINE-ONLY verdict or findings')
    refs = set()
    for line in lines[2:]:
        finding = re.fullmatch(r'PRE-EXISTING ((?:TASK|BUG)-[1-9][0-9]*): \S.*', line)
        if not finding or finding[1] == launch['ref']:
            raise ValueError('BASELINE-ONLY withheld: each finding needs a project Pad follow-up ref')
        refs.add(finding[1])
    for ref in sorted(refs):
        item = dispatcher.pad(c, 'item', 'show', ref)
        if not isinstance(item, dict) or item.get('ref') != ref:
            raise ValueError(f'BASELINE-ONLY withheld: project Pad follow-up {ref} could not be verified')

    def confirm():
        threads._ownership(c, launch, slot, caller)
        _baseline_head(client, c, pr, head, launch['branch'])
        if _baseline_comment(client, root, pr, comment_id, who['id']) != body:
            raise ValueError('BASELINE-ONLY withheld: evidence comment changed during verification')
        live = config.load(c['_path'])
        if (live['repo'] != c['repo'] or live['publication'] != c['publication']
                or _baseline_launch(live, slot, launch_id, caller) != launch):
            raise ValueError('BASELINE-ONLY withheld: publication context changed during verification')
        return {'verdict': 'BASELINE-ONLY', 'repository': c['repo'], 'pr': pr, 'head': head,
                'launch': launch_id, 'comment': comment_id, 'pad_followups': sorted(refs)}

    return confirm


def baseline_preflight(c, pr, head, launch_id, comment_id):
    """Diagnose posted evidence without arming, minting a token, or writing to Pad."""
    return _baseline_evidence(c, GitHub.owner(), pr, head, launch_id, comment_id)()


def _observed(c, pr, head, pull):
    queue = None
    entry = None
    if pull.get('state') == 'open' and pull.get('merged') is not True:
        try:
            entry = _queued(c, pr, details=True)
            if entry is not None and (not isinstance(entry, dict) or not isinstance(entry.get('id'), str) or not entry['id']):
                raise ValueError('invalid queue entry')
            queue = entry is not None
        except (CommandError, ValueError, KeyError, TypeError):
            pass
    auto = pull.get('auto_merge')
    enabled_by = auto.get('enabled_by') if isinstance(auto, dict) else None
    actor = enabled_by.get('login') if isinstance(enabled_by, dict) else None
    if actor is not None and (not isinstance(actor, str) or not re.fullmatch(r'[A-Za-z0-9_\[\]-]+', actor)):
        actor = None
    state = ('merged' if pull.get('merged') is True else
             'closed' if pull.get('state') == 'closed' else
             'queued' if queue is True else 'armed' if isinstance(auto, dict) else
             'not_armed' if queue is False and auto is None and 'auto_merge' in pull else 'unknown')
    return {'operation': 'arm', 'repository': c['repo'], 'pr': pr, 'head': head,
            'observed_head': pull.get('head', {}).get('sha'),
            'state': state, 'arming_actor': actor, 'merge_queue': queue,
            'merge_queue_entry': entry if queue is True else None}


def arm(c, pr, head, *, baseline_launch=None, baseline_comment=None):
    """Reverify protection and live PR, then arm using a separate Builder token.

    Independent PASS / exact-head Main RELEASE remain builder/Main governance,
    not fabricated receipts. Pending CI and App approval are enforced by GitHub.
    """
    if type(pr) is not int or pr < 1:
        raise ValueError('PR must be a positive integer')
    if not isinstance(head, str) or not re.fullmatch(r'[0-9a-fA-F]{40}', head):
        raise ValueError('head must be a full 40-hex commit SHA')
    head = head.lower()
    if (baseline_launch is None) != (baseline_comment is None):
        raise ValueError('arming requires both --baseline-launch and --baseline-comment, or neither')
    policy = c.get('publication', {})
    if policy.get('mode') != 'auto_merge':
        raise ValueError('arming requires explicit publication.mode=auto_merge')
    method = policy.get('merge_method', 'squash')
    if method not in ('merge', 'squash', 'rebase'):
        raise ValueError('invalid publication merge method')
    owner = GitHub.owner()
    protection = verify_live_ruleset(c, owner, require_publication=True)
    if not isinstance(protection, dict) or protection.get('verified') is not True:
        raise ValueError('arming withheld: live protection unverified')
    confirm_baseline = (_baseline_evidence(c, owner, pr, head, baseline_launch, baseline_comment)
                        if baseline_launch is not None else None)
    builder = app_client(c['review_bot']['apps']['builder'], 'builder')
    verify_app(c, 'builder', builder)
    installation = verify_installation(c, 'builder', builder)
    issued = builder.request('POST', f'/app/installations/{installation}/access_tokens',
                             {'repositories': [c['repo'].split('/')[1]],
                              'permissions': {'contents': 'write', 'pull_requests': 'write'}})
    token = issued.get('token') if isinstance(issued, dict) else None
    if not isinstance(token, str) or not token or any(char.isspace() for char in token):
        raise ValueError('Builder installation token unavailable')
    scoped = GitHub(token, identity=f'app_installation:{installation}')
    observed = None
    try:
        # Authentication/installation checks can take time; protection must still
        # be authoritative immediately before arming. GitHub's native rules
        # remain the merge authority; the gh head precondition is not a lock.
        _eligible(owner, c, pr, head)
        protection = verify_live_ruleset(c, owner, require_publication=True)
        if not isinstance(protection, dict) or protection.get('verified') is not True:
            raise ValueError('arming withheld: live protection unverified')
        env = {key: os.environ[key] for key in ('PATH', 'HOME', 'TMPDIR', 'SSL_CERT_FILE', 'SSL_CERT_DIR')
               if key in os.environ}
        env.update(GH_TOKEN=token, GH_HOST='github.com', GH_PROMPT_DISABLED='1')
        from . import github_usage
        if github_usage.enabled():
            env['GH_DEBUG'] = 'api'
        failed = False
        if confirm_baseline is not None:
            confirm_baseline()
        try:
            result = subprocess.run(
                ['gh', 'pr', 'merge', str(pr), '--repo', c['repo'], '--auto',
                 '--match-head-commit', head, '--' + method], cwd=c['root'], env=env,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE if github_usage.enabled() else subprocess.DEVNULL,
                timeout=60, check=False)
            if github_usage.enabled():
                github_usage.trace(result.stderr, identity=f'app_installation:{installation}')
            failed = result.returncode != 0
        except (OSError, subprocess.SubprocessError) as error:
            if github_usage.enabled() and isinstance(error, subprocess.TimeoutExpired):
                github_usage.trace(error.stderr, identity=f'app_installation:{installation}')
            failed = True
        observed = _observed(c, pr, head, _pull(owner, c, pr))
        observed['command_succeeded'] = not failed
        if observed['observed_head'] != head:
            observed['blockers'] = ['PR head changed during arming; inspect native auto-merge and queue state before any retry or push']
        elif failed and observed['state'] not in ('merged', 'closed'):
            observed['blockers'] = ['Builder auto-merge command failed or timed out; observed native state is not proof this command succeeded; inspect before retrying']
        elif observed['state'] not in ('armed', 'queued', 'merged', 'closed'):
            observed['blockers'] = ['GitHub did not confirm auto-merge arming; inspect native PR state before retrying']
        if observed['state'] not in ('merged', 'closed') and observed['merge_queue'] is None:
            observed.setdefault('blockers', []).append('Native queue visibility unavailable; inspect before retrying or pushing')
        return observed
    finally:
        try:
            scoped.request('DELETE', '/installation/token')
        except APIError:
            if observed is None:
                raise ValueError('Builder token revocation unconfirmed; inspect native PR state before retrying') from None
            observed.setdefault('blockers', []).append(
                'Builder token revocation unconfirmed; inspect native PR state and credential cleanup before retrying')
