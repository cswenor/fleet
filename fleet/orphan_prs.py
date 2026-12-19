"""Advisory inactivity signals from an already collected project snapshot."""
import json

from . import health, mailbox, state, watcher
from .commands import CommandError


def detect(c, github, owned_branches, now):
    repo_id = github.get('repo_id')
    if type(repo_id) is not int or repo_id < 1 or github.get('repo_move_error'):
        return []
    threshold = c.get('github', {}).get('orphan_pr_idle_seconds', 10800)
    results = []
    for pr in github.get('prs', []):
        if pr['state'] != 'open' or pr.get('draft') or not pr.get('head'):
            continue
        if pr.get('head_in_project') is True and pr.get('branch') in owned_branches:
            continue
        try:
            updated_at = health._event_time(pr['updated_at'])
        except (AttributeError, KeyError, ValueError):
            continue
        if now - updated_at < threshold or watcher.live_watch(c, repo_id, pr['number']):
            continue
        results.append({k: pr[k] for k in ('number', 'head', 'updated_at', 'url')})
    return results


def notify(c, repo_id, prs):
    """The supervisor lease is the only writer. Record intent before native send."""
    if not prs or c.get('_drill_usage_file'):
        return []
    name = 'orphan-pr-notifications'
    receipts = state.read(c, name, {})
    failures = []
    for pr in prs:
        number = pr['number']
        key = json.dumps([repo_id, number, pr['head'], pr['updated_at']])
        if key in receipts:
            continue
        record = {}

        def save():
            receipts[key] = record
            state.write(c, name, receipts)

        try:
            main = c['coordinator']
            receipt = mailbox.send_with_receipt(
                mailbox.request, c, record, save, '--from', main['terminal'], '--to', f"run:{main['run']}",
                '--type', 'status', '--subject', f"{c['repo']} #{number}: idle, unowned PR",
                '--body', f"[fleet {c['repo']}] {pr['url']}\nHead: {pr['head']}\n"
                          f"Last PR update: {pr['updated_at']}\n"
                          'No active Fleet lane or live watch-pr owns this PR. Check whether it needs an owner.',
                before_submit=save, timeout=15)
            message = receipt.get('message')
            message_id = message.get('id') if isinstance(message, dict) else None
            if not isinstance(message_id, str) or not message_id:
                raise CommandError('Orca message receipt unavailable')
            record['message_id'] = message_id
            save()
        except CommandError:
            # Never repeat a send that might already be in Main's inbox.
            failures.append(f'PR #{number} orphan notice not confirmed')
    return failures
