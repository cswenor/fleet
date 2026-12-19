"""Reviewable, additive repository rules; never infer replacement or bypass."""
import base64
import copy
import difflib
import hashlib
import json
from urllib.parse import quote

import yaml

from . import state
from .config import PUBLICATION_DEFAULTS
from .review_bot_api import APIError, GitHub, app_client, verify_pin
from .review_bot_apps import prerequisites, verify_app, verify_installation
from .review_bot_files import read_config, reviewed_plan, save_config, save_plan
from .review_bot_config import queue_parameters
from .review_bot_inputs import inspect_trusted_inputs, trusted_input_blockers, trusted_main_revision


class RepositoryMergeMethodUnavailable(ValueError):
    """The repository has not explicitly enabled the configured merge method."""


class RulesetMergeMethodUnavailable(ValueError):
    """The live pull request rule does not allow the configured merge method."""


def _json(value):
    return json.dumps(value, sort_keys=True, indent=2) + '\n'


def _pages(github, path):
    rows = []
    seen = set()
    for page in range(1, 101):
        values = github.request('GET', path + ('&' if '?' in path else '?') + f'per_page=100&page={page}')
        if not isinstance(values, list) or len(values) > 100:
            raise ValueError('incomplete repository ruleset discovery')
        for value in values:
            if not isinstance(value, dict) or type(value.get('id')) is not int or value['id'] in seen:
                raise ValueError('unstable repository ruleset discovery')
            seen.add(value['id'])
        rows.extend(values)
        if len(values) < 100:
            return rows
    raise ValueError('repository ruleset discovery exceeded its bounded pagination')


def _body(value):
    return {key: copy.deepcopy(value[key]) for key in
            ('name', 'target', 'enforcement', 'bypass_actors', 'conditions', 'rules') if key in value}


def _required_checks(c):
    bot = c.get('review_bot', {})
    app_id = bot.get('apps', {}).get('review', {}).get('id')
    checks = list(bot.get('ruleset', {}).get('required_checks', []))
    if queue_parameters(c) is None:
        checks.append({'context': 'codex-review', 'integration_id': app_id})
    checks.append({'context': 'app-approval', 'integration_id': app_id})
    return checks


def _strict_required_checks(c):
    return c.get('publication', {}).get('strict_required_checks', PUBLICATION_DEFAULTS['strict_required_checks'])


def desired_ruleset(c, existing=None):
    bot = c.get('review_bot', {})
    config = bot.get('ruleset', {})
    app_id = bot.get('apps', {}).get('review', {}).get('id')
    before = _body(existing) if existing else None
    if before:
        if 'bypass_actors' not in before:
            raise ValueError('ruleset bypass visibility is unknown; operator authentication needs write access to the ruleset')
        if (existing.get('source_type') != 'Repository'
                or existing.get('source', '').lower() != c['repo'].lower()
                or before.get('target') != 'branch'
                or before.get('conditions') != {'ref_name': {'include': ['refs/heads/main'], 'exclude': []}}):
            raise ValueError('replacement requires a repository-owned ruleset protecting only literal refs/heads/main')
    rules = copy.deepcopy(before.get('rules', [])) if before else []
    indexed = {}
    for rule in rules:
        if not isinstance(rule, dict) or not isinstance(rule.get('type'), str) or rule['type'] in indexed:
            raise ValueError('existing ruleset contains unsupported or duplicate rules')
        indexed[rule['type']] = rule
    pull = indexed.get('pull_request', {'type': 'pull_request', 'parameters': {}})
    pull_parameters = pull.get('parameters', {})
    approval_count = pull_parameters.get('required_approving_review_count', 0)
    fleet_owned = (before is not None
                   and existing.get('id') == config.get('id')
                   and before.get('name') == config.get('name', 'fleet-review-bot')
                   and type(app_id) is int and app_id > 0)
    if approval_count and not (approval_count == 1 and fleet_owned):
        raise ValueError('refusing to reduce an existing approval count outside the selected Fleet-owned ruleset; choose a separate additive ruleset')
    pull_parameters.setdefault('require_code_owner_review', False)
    pull_parameters.setdefault('required_review_thread_resolution', False)
    pull_parameters.update(required_approving_review_count=0, dismiss_stale_reviews_on_push=True)
    if fleet_owned:
        pull_parameters['require_last_push_approval'] = False
    else:
        pull_parameters.setdefault('require_last_push_approval', False)
    pull['parameters'] = pull_parameters
    required = indexed.get('required_status_checks', {'type': 'required_status_checks', 'parameters': {}})
    parameters = required.get('parameters', {})
    checks = parameters.get('required_status_checks', [])
    if not isinstance(checks, list):
        raise ValueError('existing ruleset has invalid required status checks')
    desired = _required_checks(c)
    by_context = {}
    for check in checks:
        if not isinstance(check, dict) or not isinstance(check.get('context'), str) or check['context'] in by_context:
            raise ValueError('existing ruleset has ambiguous required status check producers')
        by_context[check['context']] = copy.deepcopy(check)
    if queue_parameters(c) is not None and 'codex-review' in by_context:
        if not fleet_owned or by_context['codex-review'].get('integration_id') != app_id:
            raise ValueError('refusing to remove codex-review outside the selected Fleet-owned App-bound ruleset')
        del by_context['codex-review']
    for check in desired:
        previous = by_context.get(check['context'])
        if previous and previous.get('integration_id') not in (None, check['integration_id']):
            raise ValueError('refusing to replace an existing required-check producer; use an additive ruleset')
        by_context[check['context']] = copy.deepcopy(check)
    parameters.update(
        required_status_checks=list(by_context.values()),
        strict_required_status_checks_policy=_strict_required_checks(c))
    required['parameters'] = parameters
    replacements = {'pull_request': pull, 'required_status_checks': required}
    queue = queue_parameters(c)
    if queue is not None:
        replacements['merge_queue'] = {'type': 'merge_queue', 'parameters': queue}
    elif 'merge_queue' in indexed:
        if not fleet_owned:
            raise ValueError('refusing to remove a merge queue outside the selected Fleet-owned ruleset')
        rules = [rule for rule in rules if rule['type'] != 'merge_queue']
    output = [replacements.pop(rule['type'], rule) for rule in rules]
    output.extend(replacements.values())
    return {'name': config.get('name', 'fleet-review-bot'), 'target': 'branch', 'enforcement': 'active',
            'bypass_actors': [], 'conditions': {'ref_name': {'include': ['refs/heads/main'], 'exclude': []}},
            'rules': output}


def verify_capability(c, github):
    try:
        return _pages(github, f'/repos/{c["repo"]}/rulesets?includes_parents=true')
    except APIError as exc:
        if exc.status == 403:
            raise ValueError('GitHub403: repository rulesets are unavailable or forbidden; resolve private-repository plan capability before creating Apps') from None
        raise


def _read_repository(github, repo):
    value = github.request('GET', f'/repos/{repo}')
    if (not isinstance(value, dict) or not isinstance(value.get('full_name'), str)
            or value['full_name'].lower() != repo.lower()
            or type(value.get('id')) is not int or value['id'] < 1):
        raise ValueError('repository identity unavailable')
    return value


def verify_live_ruleset(c, github=None, *, require_publication=False):
    """Read authoritative protection, including visible empty bypass actors."""
    bot = c.get('review_bot', {})
    config = bot.get('ruleset', {})
    apps = bot.get('apps', {})
    if not bot.get('source') or not config.get('id') or not config.get('required_checks'):
        raise ValueError('auto-merge blocked: explicit Review Bot pin, ruleset.id and App-bound project CI are required')
    for role in ('review', 'builder'):
        if not all(apps.get(role, {}).get(key) for key in ('id', 'slug', 'installation_id')):
            raise ValueError(f'auto-merge blocked: verified {role} App receipts are required')
    publication = c.get('publication', {})
    if require_publication:
        if (publication.get('mode') != 'auto_merge'
                or publication.get('review_app') != apps['review']['slug']
                or publication.get('hold_label', 'hold') != 'hold'):
            raise ValueError('auto-merge blocked: publication must select the installed Review App and its hold label')
    github = github or GitHub.owner()
    root = f'/repos/{c["repo"]}'
    repository = github.request('GET', root)
    if (not isinstance(repository, dict)
            or repository.get('full_name', '').lower() != c['repo'].lower()
            or repository.get('default_branch') != 'main'
            or repository.get('allow_auto_merge') is not True):
        raise ValueError('auto-merge blocked: verify repository identity, main default branch and repository auto-merge enablement')
    if not any(row['id'] == config['id'] for row in verify_capability(c, github)):
        raise ValueError('auto-merge blocked: explicit ruleset is not attached to this repository')
    live = github.request('GET', root + f'/rulesets/{config["id"]}')
    if (not isinstance(live, dict) or live.get('id') != config['id']
            or live.get('source_type') != 'Repository'
            or live.get('source', '').lower() != c['repo'].lower()
            or live.get('target') != 'branch' or live.get('enforcement') != 'active'
            or live.get('conditions') != {'ref_name': {'include': ['refs/heads/main'], 'exclude': []}}
            or live.get('bypass_actors') != []):
        raise ValueError('auto-merge blocked: ruleset must be repository-owned, active, main-only and visibly have no bypass actors; missing bypass visibility is unknown')
    rules = {}
    remote_rules = live.get('rules')
    if not isinstance(remote_rules, list):
        raise ValueError('auto-merge blocked: live ruleset rules are unavailable')
    for rule in remote_rules:
        if not isinstance(rule, dict) or not isinstance(rule.get('type'), str) or rule['type'] in rules:
            raise ValueError('auto-merge blocked: live ruleset has invalid or ambiguous rules')
        parameters = rule.get('parameters', {})
        if not isinstance(parameters, dict):
            raise ValueError('auto-merge blocked: live rule parameters are unavailable')
        rules[rule['type']] = parameters
    pull = rules.get('pull_request', {})
    if (type(pull.get('required_approving_review_count')) is not int
            or pull['required_approving_review_count'] < 0):
        raise ValueError('auto-merge blocked: an explicit nonnegative human approval count is required')
    parameters = rules.get('required_status_checks', {})
    live_strict = parameters.get('strict_required_status_checks_policy')
    if live_strict is not True:
        if _strict_required_checks(c):
            raise ValueError('auto-merge blocked: strict required checks must be enforced')
        if live_strict is not False:
            raise ValueError('auto-merge blocked: live required-check strictness is unavailable')
    checks = {}
    required_checks = parameters.get('required_status_checks')
    if not isinstance(required_checks, list):
        raise ValueError('auto-merge blocked: required check producers are unavailable')
    for check in required_checks:
        if not isinstance(check, dict) or not isinstance(check.get('context'), str) or check['context'] in checks:
            raise ValueError('auto-merge blocked: required check producers are ambiguous')
        checks[check['context']] = check.get('integration_id')
    expected = _required_checks(c)
    if any(checks.get(check['context']) != check['integration_id'] for check in expected):
        raise ValueError('auto-merge blocked: project CI and required Review App checks must require their exact configured Apps')
    queue = queue_parameters(c)
    if queue is not None:
        live_queue = rules.get('merge_queue', {})
        if any(type(live_queue.get(key)) is not type(value) or live_queue[key] != value
               for key, value in queue.items()):
            raise ValueError('auto-merge blocked: configured native merge queue parameters must be enforced')
        if 'codex-review' in checks:
            raise ValueError('auto-merge blocked: codex-review is not published on native merge-group heads; reapply the queue-mode ruleset')
    elif 'merge_queue' in rules:
        raise ValueError('auto-merge blocked: live merge queue differs from configured non-queue mode')
    else:
        method = publication.get('merge_method', 'squash')
        setting = {'squash': 'allow_squash_merge', 'merge': 'allow_merge_commit',
                   'rebase': 'allow_rebase_merge'}[method]
        if repository.get(setting) is not True:
            raise RepositoryMergeMethodUnavailable(
                f'auto-merge blocked: publication.merge_method={method} requires repository {setting}=true')
        # GitHub's optional allowlist adds no restriction when omitted:
        # https://docs.github.com/en/rest/repos/rules#create-a-repository-ruleset
        if 'allowed_merge_methods' in pull:
            allowed = pull['allowed_merge_methods']
            if not isinstance(allowed, list) or method not in allowed:
                raise RulesetMergeMethodUnavailable(
                    f'auto-merge blocked: publication.merge_method={method} is not allowed by '
                    'the live pull_request rule (allowed_merge_methods); choose a method allowed '
                    'by both the repository and the ruleset')
    return {'verified': True, 'ruleset_id': config['id'], 'branch': 'main',
            'review_app_id': apps['review']['id'], 'required_checks': expected}


def _matches_requested(actual, expected):
    """GitHub may add default parameters and reorder unordered rule arrays."""
    if isinstance(expected, dict):
        return (isinstance(actual, dict)
                and all(key in actual and _matches_requested(actual[key], value)
                        for key, value in expected.items()))
    if isinstance(expected, list):
        if not isinstance(actual, list) or len(actual) != len(expected):
            return False
        remaining = list(actual)
        for value in expected:
            match = next((index for index, candidate in enumerate(remaining)
                          if _matches_requested(candidate, value)), None)
            if match is None:
                return False
            remaining.pop(match)
        return True
    return type(actual) is type(expected) and actual == expected


def _queue_workflow_warnings(c, github):
    """Best-effort diagnostics only; unreadable workflows never block planning."""
    root = f'/repos/{c["repo"]}/contents/'
    try:
        rows = github.request('GET', root + '.github/workflows?ref=main')
        if not isinstance(rows, list):
            return []
    except ValueError:
        return []
    contexts = {check['context'] for check in c['review_bot']['ruleset'].get('required_checks', [])}
    warnings = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        path = row.get('path', '')
        if (row.get('type') != 'file' or not isinstance(path, str)
                or not path.startswith('.github/workflows/')
                or not path.endswith(('.yml', '.yaml'))):
            continue
        try:
            content = github.request('GET', root + quote(path, safe='/') + '?ref=main')
            if content.get('encoding') != 'base64':
                continue
            workflow = yaml.load(base64.b64decode(content['content']).decode('utf-8'), Loader=yaml.BaseLoader)
            if not isinstance(workflow, dict) or not isinstance(workflow.get('jobs'), dict):
                continue
            names = {job.get('name', key) for key, job in workflow['jobs'].items()
                     if isinstance(job, dict) and isinstance(job.get('name', key), str)}
            matched = contexts & names
            triggers = workflow.get('on', {})
            if isinstance(triggers, (str, list, dict)) and 'merge_group' not in (
                    [triggers] if isinstance(triggers, str) else triggers):
                if matched:
                    warnings.append(f'{path}: configured CI {", ".join(sorted(matched))} lacks a merge_group trigger; native queue checks will not run')
        except (ValueError, KeyError, TypeError, AttributeError, UnicodeError, yaml.YAMLError):
            continue
    return warnings


def ruleset(c, *, apply=False, plan_id=None, github=None):
    github = github or GitHub.owner()
    bot = c.get('review_bot', {})
    config = bot.get('ruleset', {})
    root = f'/repos/{c["repo"]}'

    def default_is_main():
        try:
            current = _read_repository(github, c['repo'])
            return current['id'] == repository['id'] and current.get('default_branch') == 'main'
        except ValueError:
            return False

    repository = _read_repository(github, c['repo'])
    result = {'operation': 'ruleset', 'apply': apply, 'repository': c['repo'],
              'repository_auto_merge_enabled': repository.get('allow_auto_merge') is True,
              'existing': None, 'desired': None, 'diff': '', 'blockers': []}
    if config.get('branch', 'main') != 'main' or repository.get('default_branch') != 'main':
        result['blockers'].append('The current bot requires the main default branch')
    else:
        result['blockers'].extend(trusted_input_blockers(c, github))
    existing = None
    try:
        live = _pages(github, root + '/rulesets?includes_parents=true')
        selected = config.get('id')
        if selected is not None:
            if not any(row['id'] == selected for row in live):
                raise ValueError('the explicit ruleset ID is not attached to this repository')
            existing = github.request('GET', root + f'/rulesets/{selected}')
            if not isinstance(existing, dict) or existing.get('id') != selected:
                raise ValueError('explicit repository ruleset could not be verified')
        elif any(row.get('name') == config.get('name', 'fleet-review-bot') for row in live):
            result['blockers'].append('An existing same-name ruleset requires an explicit ruleset.id; no replacement is inferred')
    except APIError as exc:
        if exc.status != 403:
            raise
        result['blockers'].append('GitHub403: repository rulesets are unavailable or forbidden; private-repository plan capability must be resolved, never treated as no rules')
    try:
        desired = desired_ruleset(c, existing)
    except ValueError as exc:
        result['blockers'].append(str(exc))
        desired = None
    result['existing'] = _body(existing) if existing else None
    result['desired'] = desired
    apps = bot.get('apps', {})
    app_id = apps.get('review', {}).get('id')
    result['approval authority'] = f'app-approval (Review App {app_id}), human approval count 0'
    if queue_parameters(c) is not None:
        result['queue approval authority'] = (
            'app-approval subsumes codex-review: every member requires a non-dismissed '
            'exact-head Review App APPROVE, issued only after passing review; '
            'codex-review is not published on synthetic merge-group heads')
        result['warnings'] = _queue_workflow_warnings(c, github)
    for role in ('review', 'builder'):
        if not all(apps.get(role, {}).get(key) for key in ('id', 'slug', 'installation_id')):
            result['blockers'].append(f'verified {role} App receipts required before ruleset --apply')
    if not config.get('required_checks'):
        result['blockers'].append('Configure at least one project CI context and its integration_id')
    if not bot.get('source'):
        result['blockers'].append('An explicit version/commit/image pin is required before --apply')
    if desired:
        result['diff'] = ''.join(difflib.unified_diff(_json(result['existing']).splitlines(True),
                              _json(desired).splitlines(True), fromfile='live', tofile='proposed'))
    digest = hashlib.sha256(_json({'repo': c['repo'], 'repository_id': repository['id'], 'id': config.get('id'),
                                  'before': result['existing'], 'after': desired,
                                  'source': bot.get('source'), 'apps': apps,
                                  'webhook_url': bot.get('webhook_url')}).encode()).hexdigest()
    result['plan_digest'] = digest
    if not apply:
        result['plan_id'] = save_plan(c, 'ruleset', digest, bootstrap_blockers=[],
                                      publication_blockers=result['blockers'])
        return result
    with state.lock(c, 'review-bot-install', operation='Review Bot ruleset application'):
        receipt = reviewed_plan(c, 'ruleset', plan_id)
        if receipt['publication_blockers']:
            raise ValueError('plan recorded publication blockers; re-run --dry-run after fixing them: '
                             + '; '.join(receipt['publication_blockers']))
        if result['blockers']:
            raise ValueError('; '.join(result['blockers']))
        if repository.get('permissions', {}).get('admin') is not True:
            raise ValueError('ruleset --apply requires repository administration authority')
        if receipt.get('digest') != digest:
            raise ValueError('run ruleset --dry-run and review its current diff before --apply; live/config changes invalidate the plan')
        prerequisites(c)
        verify_pin(bot['source'], github)
        for role in ('review', 'builder'):
            client = app_client(apps[role], role)
            verify_app(c, role, client)
            verify_installation(c, role, client)
        selected = config.get('id')
        # Preserve a durable create intent across an ambiguous POST response.
        pending = state.read(c, 'review-bot-ruleset-create')
        if selected is None and pending:
            raise ValueError('ruleset creation is unconfirmed; reconcile live rules and record the explicit ID, never retry blindly')
        # Remote verification can take time; never overwrite a newer protection
        # document observed after the reviewed plan was admitted under our lock.
        revision, blockers = inspect_trusted_inputs(c, github)
        if blockers:
            raise ValueError('; '.join(blockers))
        if not default_is_main():
            raise ValueError('repository identity or main default branch changed; review a fresh dry-run before applying')
        refreshed_inventory = _pages(github, root + '/rulesets?includes_parents=true')
        if trusted_main_revision(root, github) != revision:
            raise ValueError('trusted main changed before ruleset mutation; review a fresh dry-run before applying')
        if selected is not None:
            if not any(row['id'] == selected for row in refreshed_inventory):
                raise ValueError('ruleset attachment changed; review a fresh dry-run before apply')
            refreshed = github.request('GET', root + f'/rulesets/{selected}')
            if (not isinstance(refreshed, dict) or refreshed.get('id') != selected
                    or _body(refreshed) != result['existing']):
                raise ValueError('live protection changed during verification; review a fresh dry-run before apply')
        elif any(row.get('name') == desired['name'] for row in refreshed_inventory):
            raise ValueError('a same-name ruleset appeared during verification; reconcile its explicit ID before apply')
        document, encoded = read_config(c)
        if (document.get('review_bot') != bot
                or document.get('publication', {}).get('merge_method', 'squash')
                != c.get('publication', {}).get('merge_method', 'squash')
                or _strict_required_checks(document) is not _strict_required_checks(c)):
            raise ValueError('Review Bot configuration changed during verification; reload and review a fresh dry-run before apply')
        if selected is None:
            state.write(c, 'review-bot-ruleset-create', {'digest': digest})
        response = github.request('PUT' if selected else 'POST',
                                  root + (f'/rulesets/{selected}' if selected else '/rulesets'), desired)
        if (not isinstance(response, dict) or type(response.get('id')) is not int
                or response['id'] < 1 or (selected is not None and response['id'] != selected)):
            raise ValueError('ruleset mutation unconfirmed; inspect live protection before retrying')
        confirmed = github.request('GET', root + f'/rulesets/{response["id"]}')
        if not isinstance(confirmed, dict) or not _matches_requested(_body(confirmed), desired):
            raise ValueError('ruleset post-apply verification differs; inspect live protection, never assume enforcement')
        observed = trusted_main_revision(root, github)
        if observed != revision:
            current, blockers = inspect_trusted_inputs(c, github, revision=observed)
            if blockers or current is None or trusted_main_revision(root, github) != current:
                details = ': ' + '; '.join(blockers) if blockers else ''
                raise ValueError(f'GitHub applied ruleset {response["id"]} but trusted main changed; reconcile live protection before retrying{details}')
        if not default_is_main():
            raise ValueError(f'GitHub applied ruleset {response["id"]} but repository identity or default branch changed; reconcile live protection before retrying')
        document['review_bot'].setdefault('ruleset', {})['id'] = response['id']
        save_config(c, document, encoded)
        (state.directory(c) / 'review-bot-ruleset-create.json').unlink(missing_ok=True)
        result['ruleset_id'] = response['id']
    return result
