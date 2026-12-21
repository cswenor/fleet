"""Validated, project-local configuration. No provider credentials belong here."""
from pathlib import Path
import locale
import os
import math
import re
import shutil
import sys
from sys import flags
import yaml

from .state import project_path

STATUS_DEFAULTS = {'not_started': ['open'], 'in_progress': ['in-progress'],
                   'terminal': ['done', 'cancelled']}

PUBLICATION_DEFAULTS = {'mode': 'manual', 'release': 'main', 'review_app': '',
                        'hold_label': 'hold', 'merge_method': 'squash', 'strict_required_checks': True}

URGENT_EVENTS = ('stray_worktree', 'builder_turn_limit')

THINKING_LEVELS = ('off', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'auto')

_OMP_LSP_TOGGLES = ('enabled', 'diagnosticsOnWrite', 'diagnosticsOnEdit')


class LegacyLaneConfigError(ValueError):
    """Fixed diagnostic safe for callers that redact other config errors."""

    def __init__(self):
        super().__init__('lane_log: legacy is not supported by this Fleet revision; '
                         'run cutover on a pinned prior revision (docs/main/lane-cutover.md)')


class ProjectYamlError(Exception):
    """Redacted project config parse failure, not a schema or preflight blocker."""


class _FleetYamlPolicyError(ValueError):
    """Fleet schema validation performed during YAML composition."""


class _FleetYamlLoader(yaml.SafeLoader):
    _path = ()

    def compose_node(self, parent, index):
        # Check syntax prior to alias resolution and mapping construction.
        path = self._path
        if isinstance(index, yaml.ScalarNode):
            self._path = path + (index.value,)
        try:
            scoped = self._path[:2] == ('builder', 'omp_settings')
            if scoped or self._path == ('builder',) and index is None:
                event = self.peek_event()
                settings_key = isinstance(event, yaml.ScalarEvent) and event.value == 'omp_settings'
                if (scoped or settings_key) and (
                        getattr(event, 'anchor', None) is not None
                        or getattr(event, 'tag', None) is not None
                        or isinstance(event, yaml.ScalarEvent) and event.value == '<<'):
                    raise _FleetYamlPolicyError(
                        'builder.omp_settings does not allow YAML anchors, aliases, merge keys or tags')
            node = super().compose_node(parent, index)
            if isinstance(node, yaml.MappingNode) and (scoped or self._path == ('builder',)):
                seen = set()
                for key, _ in node.value:
                    if not isinstance(key, yaml.ScalarNode) or (not scoped and key.value != 'omp_settings'):
                        continue
                    if key.value in seen:
                        raise _FleetYamlPolicyError(f'duplicate YAML key: {".".join((*self._path, key.value))}')
                    seen.add(key.value)
            return node
        finally:
            self._path = path


def _validate_builder_omp_settings(settings):
    if not isinstance(settings, dict):
        raise ValueError('builder.omp_settings must be a mapping')
    lsp = settings.get('lsp', {})
    if (settings.keys() - {'lsp'} or not isinstance(lsp, dict)
            or any(key not in _OMP_LSP_TOGGLES or type(value) is not bool
                   for key, value in lsp.items())):
        allowed = ', '.join(f'lsp.{key}' for key in _OMP_LSP_TOGGLES)
        raise ValueError(f'builder.omp_settings allows only nested boolean settings: {allowed}')
    return {'lsp': dict(lsp)} if 'lsp' in settings else {}


def validate_model_policy(builder):
    allowed = builder.setdefault('allowed_models', {})
    if not isinstance(allowed, dict):
        raise ValueError('builder.allowed_models must map provider/model IDs to thinking levels')
    for model, levels in allowed.items():
        if (not isinstance(model, str) or not re.fullmatch(r'[^\s/]+/[^\s/]+', model)
                or not isinstance(levels, list) or not levels
                or any(not isinstance(level, str) or level not in THINKING_LEVELS for level in levels)
                or len(set(levels)) != len(levels)):
            raise ValueError('invalid builder.allowed_models model or thinking levels')
    plans = builder.setdefault('plan_models', {})
    if not isinstance(plans, dict):
        raise ValueError('builder.plan_models must be a mapping')
    for ref, selection in plans.items():
        if not isinstance(ref, str) or not re.fullmatch(r'PLAN-\d+', ref):
            raise ValueError('builder.plan_models keys must be PLAN refs')
        if (not isinstance(selection, dict) or set(selection) != {'model', 'thinking'}
                or not isinstance(selection['model'], str)
                or not isinstance(selection['thinking'], str)
                or not model_allowed(builder, selection['model'], selection['thinking'])):
            raise ValueError(f'invalid or nonallowlisted builder.plan_models entry for {ref}')


def model_allowed(builder, model, thinking):
    return ((model, thinking) == (builder['resolved_model'], builder['thinking'])
            or thinking in builder.get('allowed_models', {}).get(model, []))


def validate_statuses(statuses, *, allow_no_progress=False):
    if not isinstance(statuses, dict) or set(statuses) != set(STATUS_DEFAULTS):
        raise ValueError('pad.statuses requires not_started, in_progress and terminal')
    seen = set()
    for category, names in statuses.items():
        if (not isinstance(names, list) or
                (not names and not (allow_no_progress and category == 'in_progress')) or
                any(not isinstance(n, str) or not n.strip() for n in names)):
            raise ValueError('pad.statuses categories must be non-empty lists of status names')
        if seen.intersection(names) or len(set(names)) != len(names):
            raise ValueError('pad.statuses categories must be disjoint without duplicates')
        seen.update(names)
    return statuses


def resolve_orca(c):
    executable = (c.get('orca') or os.environ.get('ORCA_CLI_COMMAND') or
                  shutil.which('orca' if sys.platform == 'darwin' else 'orca-ide'))
    if not executable:
        raise ValueError('set orca to the absolute Orca CLI path')
    return executable


def require_observation_hooks(c):
    if 'event' in c.get('hooks', {}):
        raise ValueError('hooks.event is retired; remove it from the supervisor config')


def _yaml_input_location(error, text):
    mark = getattr(error, 'problem_mark', None) or getattr(error, 'context_mark', None)
    if mark is not None:
        return mark.line + 1, mark.column + 1
    if not isinstance(error, yaml.reader.ReaderError):
        return None
    prefix = text[:error.position]
    # Match universal newlines and YAML's additional line breaks.
    line, end = 1, 0
    for match in re.finditer(r'\r\n|[\n\r\x85\u2028\u2029]', prefix):
        line += 1
        end = match.end()
    return line, len(prefix) - end - prefix.count('\ufeff', end) + 1


def load(path, *, require_orca=True):
    path = Path(path).expanduser().resolve()
    raw = path.read_bytes()
    # Retain Path.read_text()'s default encoding and universal newlines.
    encoding = 'utf-8' if flags.utf8_mode else locale.getencoding()
    try:
        text = raw.decode(encoding)
    except UnicodeDecodeError:
        raise ProjectYamlError(f'invalid YAML in {str(path)!r}: invalid text encoding') from None
    del raw
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    try:
        c = yaml.load(text, Loader=_FleetYamlLoader)
    except _FleetYamlPolicyError:
        raise
    except (yaml.YAMLError, AttributeError, IndexError, KeyError, OverflowError,
            RecursionError, TypeError, ValueError) as error:
        # PyYAML conversions can raise built-ins without carrying a mark.
        coordinates = _yaml_input_location(error, text)
        location = f' at line {coordinates[0]}, column {coordinates[1]}' if coordinates else ''
        raise ProjectYamlError(f'invalid YAML in {str(path)!r}{location}') from None
    if not isinstance(c, dict) or c.get('version') != 1:
        raise ValueError('fleet.yml requires version: 1')
    lane_log = c.get('lane_log', 'legacy')
    if lane_log not in ('legacy', 'log'):
        raise ValueError('lane_log must be legacy or log')
    builder = c.get('builder')
    if isinstance(builder, dict) and builder.get('slots') and lane_log == 'legacy':
        raise LegacyLaneConfigError()
    for key in ('repo', 'root', 'orca_repo_id', 'pad_workspace', 'builder', 'coordinator'):
        if not c.get(key):
            raise ValueError(f'missing config: {key}')
    if not re.fullmatch(r'[\w.-]+/[\w.-]+', c['repo']):
        raise ValueError('repo must be owner/name')
    c['root'] = str(Path(c['root']).expanduser().resolve())
    if not Path(c['root']).is_dir():
        raise ValueError('root must be an existing checkout')
    pad = c.setdefault('pad', {})
    if not isinstance(pad, dict):
        raise ValueError('pad must be a mapping')
    if 'statuses' in pad:
        validate_statuses(pad['statuses'])
    b = c['builder']
    for key in ('model', 'resolved_model', 'rules_file', 'slots'):
        if not b.get(key):
            raise ValueError(f'missing builder.{key}')
    if '/' not in b['resolved_model']:
        raise ValueError('builder.resolved_model must include provider/model')
    b.setdefault('thinking', 'medium')
    b.setdefault('max', len(b['slots']))
    b.setdefault('orca_status_extension', os.environ.get('ORCA_OMP_STATUS_EXTENSION'))
    extension = b['orca_status_extension']
    if extension is not None and (not isinstance(extension, str) or not Path(extension).is_absolute()):
        raise ValueError('builder.orca_status_extension must be an absolute path or null')
    b.setdefault('footer',
        'Run anything that can exceed a few minutes (test suites, evals, profilers, CI waits) as a background job (for background jobs in the Bash tool on omp 19.4.10 or later, use `cmd &` instead of the removed `async` flag; on older omp, use `async`) with an explicit timeout sized to the expected runtime plus margin, and process its completion when it wakes you. Never block your turn in a single foreground wait longer than ~10 minutes. On a background timeout or no progress, inspect (output size, stack/py-spy, logs) before re-running; a timeout is evidence, not a retry signal. Use the explicit job timeout to detect background hangs. '
        'This session is already fresh for the assigned task. Do not signal FRESH-READY for an inherited handoff or boundary. Pick the next piece by plan priority, usually the same feature; the same ref is allowed. Never switch to an unrelated task just to get a different ref. Only after publishing your NEXT piece of work (merged after your launch) and writing its concrete next-piece handoff after that merge, settle the primary thread with fleet --config CONFIG thread result REF, then make fleet --config CONFIG thread ready NEXT [--body TEXT] your last lane action and stop. Same-ref readiness requires the newer merge and later concrete handoff on that ref; Pad done alone is insufficient. Never raw-send FRESH-READY. Ready sends a native question for Main to rule on launch in-thread; stop after sending without waiting for the reply. Never resend an existing ready receipt. Never resume context or silently switch provider/model. While you own an open PR, MUST keep fleet watch-pr PR armed as an async background command; process each event and re-arm after every completion (including timeout/error) until merged or closed. Never rely on retired pr-wait.sh scripts or single-workflow gh run watch alone; never poll with model turns. Decision requests use EXACTLY ONE channel: fleet thread question. It sends the native type question to run:<coordinator.run> itself; never also send a direct orca send/ask/question for the same decision. Follow-ups use reply/status in the same pending native subthread, not a new direct question. Ordinary progress/PARK reports may still use raw native send with --type status. If Main authorizes continuing after thread result, run fleet --config CONFIG thread reopen REF --authorized-by MSG_ID before any new question; never fall back to direct Run questions. Use the same config as thread open. '
        'Stop looping on watch-pr event merged or closed (exit 0), including already-terminal PRs. Event github_budget_deferred (exit 5) carries Unix until: wait until that reset in bounded async segments with steering checkpoints before re-arming. Fresh supervisor snapshots avoid extra GitHub calls; --debug shows source/fallback reason and counters. '
        'After reporting PARKED or successfully sending thread ready, end your turn with a final message and do nothing else: no further tool calls, no background jobs, and never a job that waits on your own terminal/idle state or sends input to your own terminal. Main (or the owner) retires the idle session via the documented retirement path (fleet restart for eligible finished work, or manual idle-proof /exit + fleet reconcile).')
    b.setdefault('idle_seconds', 2700)
    # Retain validation for existing configs; the turn-count notice is retired.
    max_turns = b.setdefault('max_turns', 300)
    if max_turns is not None and (type(max_turns) is not int or max_turns < 0):
        raise ValueError('builder.max_turns must be a positive integer, 0, or null')
    for key, default in (('stall_minutes', 60), ('stall_after_ci_minutes', 20)):
        b.setdefault(key, default)
        minutes = b[key]
        if type(minutes) not in (int, float) or not math.isfinite(minutes) or minutes <= 0:
            raise ValueError(f'builder.{key} must be a positive finite number')
    for key, default in (('stall_notify_seconds', 600), ('unavailable_notify_seconds', 900)):
        seconds = b.setdefault(key, default)
        if type(seconds) is not int or seconds < 1:
            raise ValueError(f'builder.{key} must be a positive integer')
    if b['thinking'] not in THINKING_LEVELS:
        raise ValueError('invalid builder.thinking')
    validate_model_policy(b)
    if 'omp_settings' in b:
        b['omp_settings'] = _validate_builder_omp_settings(b['omp_settings'])
    if not isinstance(b['max'], int) or b['max'] < 1:
        raise ValueError('builder.max must be positive')
    if not isinstance(b['slots'], list) or not all(isinstance(s, str) for s in b['slots']):
        raise ValueError('builder.slots must be paths')
    slots = [Path(s).expanduser() for s in b['slots']]
    b['slots'] = [str(s.resolve()) for s in slots]
    if c.get('lane_log') == 'log':
        if [str(s) for s in slots] != b['slots'] or len(set(b['slots'])) != len(slots):
            raise ValueError('log mode requires distinct canonical builder slot paths')
    q = c.setdefault('quota', {})
    q['provider'] = b['resolved_model'].split('/')[0]
    q.setdefault('reserve_percent', 10)
    q.setdefault('max_age_seconds', 900)
    max_age = q['max_age_seconds']
    if (not 0 <= q['reserve_percent'] <= 100
            or type(max_age) not in (int, float) or not 0 < max_age <= sys.float_info.max):
        raise ValueError('invalid quota thresholds')
    q.setdefault('refresh_seconds', min(180, max_age))
    refresh = q['refresh_seconds']
    if type(refresh) not in (int, float) or not 0 < refresh <= max_age:
        raise ValueError('quota.refresh_seconds must be positive and no greater than quota.max_age_seconds')
    if 'cache_scope' in q:
        scope = q['cache_scope']
        if not isinstance(scope, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}', scope):
            raise ValueError('quota.cache_scope must be a safe local slug')
    d = c.setdefault('disk', {})
    d.setdefault('path', c['root'])
    d.setdefault('min_free_gb', 10)
    if d['min_free_gb'] < 0:
        raise ValueError('disk.min_free_gb must be nonnegative')
    s = c.setdefault('status', {})
    s.setdefault('url', '')
    s.setdefault('token_env', '')
    s.setdefault('push_seconds', 300)
    c.setdefault('interval_seconds', 60)
    if c['interval_seconds'] < 1 or s['push_seconds'] < 1:
        raise ValueError('intervals must be positive')
    github = c.setdefault('github', {})
    if not isinstance(github, dict):
        raise ValueError('github must be a mapping')
    orphan_idle = github.get('orphan_pr_idle_seconds', 10800)
    if type(orphan_idle) is not int or orphan_idle < 1:
        raise ValueError('github.orphan_pr_idle_seconds must be a positive integer')
    if 'gh' in github:
        executable = github['gh']
        if not isinstance(executable, str) or '\0' in executable or not Path(executable).is_absolute():
            raise ValueError('github.gh must be an absolute path to the stock gh executable')
    if 'read_auth' in github:
        auth = github['read_auth']
        if (not isinstance(auth, dict) or auth.keys() - {'app_env_file', 'installation_id', 'external_repos'}
                or not isinstance(auth.get('app_env_file'), str)
                or not Path(auth['app_env_file']).is_absolute()
                or type(auth.get('installation_id')) is not int or auth['installation_id'] < 1):
            raise ValueError('github.read_auth requires an absolute app_env_file and positive installation_id')
        if 'external_repos' in auth:
            from .github import external_repo
            repos = auth['external_repos']
            if not isinstance(repos, list) or len(repos) > 99:
                raise ValueError('github.read_auth.external_repos must list at most 99 GitHub repositories')
            repos = [external_repo(c, repo) for repo in repos]
            if c['repo'] in repos or len(set(repos)) != len(repos):
                raise ValueError('github.read_auth.external_repos must list distinct repositories other than the project')
            auth['external_repos'] = repos
    review = c.setdefault('review', {})
    if not isinstance(review, dict) or set(review) - {'accepted_verdicts'}:
        raise ValueError('review must map accepted_verdicts')
    verdicts = review.get('accepted_verdicts', ['PASS'])
    if (not isinstance(verdicts, list) or not verdicts
            or any(v not in ('PASS', 'BASELINE-ONLY') for v in verdicts)
            or len(set(verdicts)) != len(verdicts)):
        raise ValueError('review.accepted_verdicts must be a nonempty list of distinct PASS or BASELINE-ONLY verdicts')
    publication = c.setdefault('publication', {})
    if not isinstance(publication, dict) or publication.keys() - PUBLICATION_DEFAULTS.keys():
        raise ValueError('publication must map mode, release, review_app, hold_label, '
                         'merge_method and strict_required_checks')
    for key, default in PUBLICATION_DEFAULTS.items():
        publication.setdefault(key, default)
    if type(publication['strict_required_checks']) is not bool:
        raise ValueError('publication.strict_required_checks must be a boolean')
    if publication['mode'] not in ('manual', 'auto_merge'):
        raise ValueError('publication.mode must be manual or auto_merge')
    if publication['release'] not in ('main', 'none'):
        raise ValueError('publication.release must be main or none')
    app = publication['review_app']
    if (not isinstance(app, str) or
            (app and not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]*[a-z0-9])?', app)) or
            (publication['mode'] == 'auto_merge' and not app)):
        raise ValueError('publication.review_app must be a GitHub App slug, required in auto_merge')
    label = publication['hold_label']
    if not isinstance(label, str) or not label.strip():
        raise ValueError('publication.hold_label must be a nonempty label name')
    if publication['merge_method'] not in ('merge', 'squash', 'rebase'):
        raise ValueError('publication.merge_method must be merge, squash or rebase')
    urgent = c.setdefault('urgent', {})
    if not isinstance(urgent, dict):
        raise ValueError('urgent must be a mapping')
    urgent.setdefault('events', list(URGENT_EVENTS))
    events = urgent['events']
    # Compatibility only: all built-in supervisor relay families are retired.
    if (not isinstance(events, list) or
            any(not isinstance(event, str) or
                (event not in URGENT_EVENTS and
                 event not in ('merge_group_failure', 'pr_churn', 'pr_stuck', 'main_down',
                               'provider_stalled', 'idle', 'wrong_model', 'stalled'))
                for event in events) or
            len(set(events)) != len(events)):
        raise ValueError('urgent.events must be a list of distinct supported event names')
    for key in ('terminal', 'run'):
        if not c['coordinator'].get(key):
            raise ValueError(f'missing coordinator.{key}')
    coordinator = c['coordinator']
    escalation_run = coordinator.get('escalation_run')
    if escalation_run is not None and (not isinstance(escalation_run, str)
                                       or not re.fullmatch(r'run_[A-Za-z0-9_-]+', escalation_run)):
        raise ValueError('coordinator.escalation_run must be a Run ID or null')
    if escalation_run == coordinator['run']:
        raise ValueError('coordinator.escalation_run must differ from coordinator.run')
    escalate_after = coordinator.setdefault('escalate_after_seconds', 1800)
    if type(escalate_after) is not int or escalate_after < 1:
        raise ValueError('coordinator.escalate_after_seconds must be a positive integer')
    coordinator.setdefault('expected_worktree_globs', [])
    patterns = coordinator['expected_worktree_globs']
    if (not isinstance(patterns, list) or
            any(not isinstance(pattern, str) or not pattern.strip() or
                not Path(pattern).is_absolute() for pattern in patterns)):
        raise ValueError('coordinator.expected_worktree_globs must be a list of nonempty absolute path globs')
    # Retired wake settings still parse for compatibility with existing configs.
    coordinator.setdefault('wake', True)
    coordinator.setdefault('builder_wake', True)
    coordinator.setdefault('wake_after_seconds', 120)
    coordinator.setdefault('wake_cooldown_seconds', 600)
    coordinator.setdefault('unwakeable_after_seconds', 900)
    if type(coordinator['wake']) is not bool:
        raise ValueError('coordinator.wake must be a boolean')
    if type(coordinator['builder_wake']) is not bool:
        raise ValueError('coordinator.builder_wake must be a boolean')
    for key in ('wake_after_seconds', 'wake_cooldown_seconds', 'unwakeable_after_seconds'):
        value = coordinator[key]
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise ValueError(f'coordinator.{key} must be a positive finite number')
    c.setdefault('hooks', {})
    # Historical configs remain readable by offline import and cutover.
    for name, argv in c['hooks'].items():
        if name not in ('before_launch', 'after_launch', 'event') or not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
            raise ValueError('hooks must be argv lists: before_launch, after_launch, event')
    if 'review_bot' in c:
        from .review_bot_config import validate
        validate(c)
    if require_orca:
        c['orca'] = resolve_orca(c)
    c['_path'] = str(path)
    c['_state'] = str(project_path(c['repo']))
    return c
