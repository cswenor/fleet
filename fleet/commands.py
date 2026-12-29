"""Bounded subprocess calls with credential-sanitized Git/GitHub diagnostics."""
import json
import os
import re
import subprocess
import shlex
import time
from urllib.parse import urlsplit


class CommandError(RuntimeError):
    def __init__(self, message, *, code='command_failed', ambiguous_request_id=None):
        super().__init__(message)
        self.code = code
        self.ambiguous_request_id = ambiguous_request_id


def send_request_id(error, *, terminal=False):
    """Retain only Orca's recovery ID, never its original command or body."""
    details = error.get('data')
    if not isinstance(details, dict) or details.get('provider') == 'old-host':
        return None
    if not terminal:
        recovery = details.get('recovery')
        if (not isinstance(recovery, dict)
                or recovery.get('disposition') not in ('outcome_unknown', 'in_progress')):
            return None
    # Orca's terminal prompt CLI attaches the ID without a disposition, and
    # withholds it for old hosts, unverified runtimes and no-effects refusals.
    request_id = details.get('orchestrationRequestId')
    if isinstance(request_id, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]*', request_id):
        return request_id
    return None


def _gh_reason(text):
    """Bound diagnostics without exposing credentials, auth headers, or URL queries."""
    text = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', text or '')
    for name in ('GH_TOKEN', 'GITHUB_TOKEN', 'GH_ENTERPRISE_TOKEN', 'GITHUB_ENTERPRISE_TOKEN'):
        token = os.environ.get(name)
        if token:
            text = text.replace(token, '[redacted]')
    text = re.sub(r'(?i)(?:proxy-authorization|authorization|x-auth-token|x-github-token)\s*[:=][^\r\n]*',
                  '[redacted auth header]', text)
    text = re.sub(r'\b(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+)\b', '[redacted]', text)
    text = re.sub(r'\b[0-9a-fA-F]{40}\b', '[redacted]', text)
    text = re.sub(r'(?i)\b(?:bearer|token|basic)\s+[A-Za-z0-9_./+=-]+', '[redacted credential]', text)
    text = re.sub(r'https?://[^\s<>]+', lambda m:
                  '/' + m[0].split('://', 1)[1].partition('/')[2].split('?', 1)[0].split('#', 1)[0], text)
    return ' '.join(text.split())[:300]


def _gh_endpoint(endpoint):
    path = urlsplit(endpoint).path
    return re.sub(r'[^A-Za-z0-9/._\[\]-]', '_', _gh_reason(path))[:180] or 'GitHub'


def _gh_target(args):
    skip = False
    for arg in args[1:]:
        if skip:
            skip = False
        elif arg in ('-X', '--method', '-H', '--header', '-f', '--field', '-F', '--raw-field',
                     '--hostname', '--jq', '-q', '--template', '-t', '--input', '--cache'):
            skip = True
        elif not arg.startswith('-'):
            return arg
    return 'GitHub'


class GhError(CommandError):
    def __init__(self, endpoint, status=None, stderr=''):
        if status is None:
            match = re.search(r'\bHTTP (\d{3})\b', stderr or '')
            status = int(match[1]) if match else None
        self.endpoint = _gh_endpoint(endpoint)
        self.status = status
        reason = _gh_reason(stderr)
        detail = f'HTTP {status}' if status is not None else 'request failed'
        super().__init__(f'GitHub {self.endpoint}: {detail}' + (f': {reason}' if reason else ''),
                         code='github_request_failed')

def _execute(argv, cwd=None, timeout=60, *, text=True, env=None, github_identity='stock'):
    from . import github_usage
    traced = (argv[0] == 'gh' or github_identity != 'stock') and github_usage.enabled()
    kwargs = {'env': env} if env is not None else {}
    if traced:
        kwargs['env'] = {**(env if env is not None else os.environ), 'GH_DEBUG': 'api'}
    try:
        p = subprocess.run(argv, cwd=cwd, capture_output=True, text=text, timeout=timeout, **kwargs)
    except (OSError, subprocess.TimeoutExpired) as e:
        if traced and isinstance(e, subprocess.TimeoutExpired):
            github_usage.trace(e.stderr, identity=github_identity)
        raise CommandError(f'{argv[0].split("/")[-1]} unavailable or timed out') from e
    if traced:
        github_usage.trace(p.stderr, identity=github_identity)
        diagnostic = p.stderr.decode(errors='replace') if isinstance(p.stderr, bytes) else p.stderr
        statuses = re.findall(r'^< HTTP/\S+ (\d{3})', diagnostic or '', re.M)
        # Do not let captured HTTP bodies/headers escape via existing diagnostics.
        diagnostic = 'GitHub command failed' + (f' (HTTP {statuses[-1]})' if statuses else '')
        reasons = re.findall(r'^(?:gh:|GraphQL:) .+', p.stderr.decode(errors='replace')
                             if isinstance(p.stderr, bytes) else p.stderr or '', re.M)
        if reasons:
            diagnostic += ': ' + _gh_reason(reasons[-1])
        p.stderr = diagnostic if text else diagnostic.encode()
    return p


def _git_diagnostic(text):
    if isinstance(text, bytes):
        text = text.decode('utf-8', errors='replace')
    for name, value in os.environ.items():
        if value and (len(value) >= 8 or re.search(
                r'(?i)token|secret|password|credential|auth|api_?key', name)):
            text = text.replace(value, '[redacted]')
    text = re.sub(r'(?i)(?:\b[\w.-]*(?:token|secret|password|credential|'
                  r'extraheader|sshcommand)[\w.-]*\s*[=:]\s*)(?:\'[^\']*\'|"[^"]*"|\S+)',
                  '[redacted assignment]', text)
    text = re.sub(r'(?i)(--?(?:token|password|secret|credential|api-key))\s+\S+',
                  r'\1 [redacted]', text)
    text = re.sub(r'\b[a-zA-Z][a-zA-Z0-9+.-]*://[^\s/]*@[^\s]*',
                  '[redacted URL]', text)
    return _gh_reason(text)


def run(argv, cwd=None, timeout=60, *, text=True, require_silent_stderr=False, env=None):
    p = _execute(argv, cwd, timeout, text=text, env=env)
    if p.returncode:
        error = CommandError(f'{argv[0].split("/")[-1]} exited {p.returncode}')
        if argv[0].split('/')[-1] == 'git':
            error.command = _git_diagnostic(shlex.join(argv))
            error.stderr = _git_diagnostic(p.stderr or '')
        raise error
    if require_silent_stderr and p.stderr:
        raise CommandError(f'{argv[0].split("/")[-1]} reported diagnostics on stderr')
    return p.stdout


def ordinary_git_env():
    return {key: value for key, value in os.environ.items()
            if not key.startswith('GIT_') and key != 'SSH_ASKPASS'}


def git_has_promisor_remote(cwd):
    legacy = _execute(['git', 'config', '--get', 'extensions.partialClone'], cwd)
    if legacy.returncode not in (0, 1) or legacy.stderr:
        raise CommandError('git could not determine partial clone configuration')
    if legacy.returncode == 0 and legacy.stdout.strip():
        return True
    # Git registers the remote from the filter even if promisor is unset or false.
    filters = _execute(['git', 'config', '--name-only', '--get-regexp',
                        r'^remote\..*\.partialclonefilter$'], cwd)
    if filters.returncode not in (0, 1) or filters.stderr:
        raise CommandError('git could not determine partial clone filter configuration')
    if filters.returncode == 0:
        return True
    remotes = _execute(['git', 'config', '--null', '--type=bool', '--get-regexp',
                        r'^remote\..*\.promisor$'], cwd)
    if remotes.returncode not in (0, 1) or remotes.stderr:
        raise CommandError('git could not determine promisor remote configuration')
    return any(entry.endswith('\ntrue') for entry in remotes.stdout.split('\0'))


def git_is_ancestor(commit, tip, cwd):
    """Distinguish a missing or unrelated commit from inconclusive ancestry."""
    # Only the preceding explicit fetch may use a transport, never these probes.
    local_env = {**os.environ, 'GIT_ALLOW_PROTOCOL': ''}
    # A merge discarded from main may not be in the fetched objects at all.
    resolved = _execute(['git', 'rev-parse', '--verify', '--quiet', f'{commit}^{{commit}}'],
                        cwd, env=local_env)
    if not resolved.stderr:
        if resolved.returncode == 1:
            return False
        if resolved.returncode == 0:
            result = _execute(['git', 'merge-base', '--is-ancestor', commit, tip], cwd, env=local_env)
            if result.returncode in (0, 1) and not result.stderr:
                return result.returncode == 0
    raise CommandError('git could not determine merge ancestry')


def json_run(argv, cwd=None, timeout=60):
    try:
        return json.loads(run(argv, cwd, timeout=timeout))
    except json.JSONDecodeError as e:
        raise CommandError('invalid command JSON') from e


def _require_omp_lease(cwd, session, refusal, *, timeout=60, retry_safe=False):
    """Retry only an explicit unknown for this session; return whether retried."""
    deadline = time.monotonic() + min(35, timeout)
    argv = ['omp', 'session', 'lease', '--json', '--', session]
    for attempt in range(3):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        lease = json_run(argv, cwd, timeout=remaining)
        if not isinstance(lease, dict):
            raise ValueError(refusal)
        held, unknown = lease.get('held'), lease.get('unknown')
        if held == [session] and unknown == []:
            if time.monotonic() <= deadline:
                return attempt > 0
            break
        if held != [] or unknown != [session]:
            raise ValueError(refusal)
        if attempt == 2 or deadline - time.monotonic() <= 1:
            break
        time.sleep(1)
    advice = 'rerun the command' if retry_safe else 'inspect the stop journal; do not retry blindly'
    raise ValueError(f'{refusal}: omp daemon did not answer the lease check in time; {advice}')


_ORCHESTRATION_CAPABILITIES = {}


def _orchestration_full(executable, verb, timeout=60):
    # Discover before sending any mutation: retrying after a concise response
    # could send twice. Older Orca rejects --full even with --json.
    key = (executable, verb)
    if key in _ORCHESTRATION_CAPABILITIES:
        return _ORCHESTRATION_CAPABILITIES[key]
    try:
        help_text = run([executable, 'orchestration', verb, '--help'], timeout=timeout)
    except CommandError as error:
        if isinstance(error.__cause__, subprocess.TimeoutExpired):
            raise CommandError('Orca capability discovery timed out',
                               code='orca_capability_timeout') from error
        raise
    _, separator, options = help_text.partition('\nOptions:\n')
    full = re.findall(r'(?m)^\s+--full(?:\s|$)', options)
    if (not separator or f'Usage: orca orchestration {verb}' not in help_text
            or len(full) > 1 or ('--full' in help_text and not full)):
        raise CommandError('ambiguous Orca orchestration capabilities')
    supported = bool(full)
    if len(_ORCHESTRATION_CAPABILITIES) >= 64:
        _ORCHESTRATION_CAPABILITIES.pop(next(iter(_ORCHESTRATION_CAPABILITIES)))
    _ORCHESTRATION_CAPABILITIES[key] = supported
    return supported


def orchestration_args(executable, args, timeout=60):
    if args and '--full' not in args and _orchestration_full(executable, args[0], timeout=timeout):
        return (*args, '--full')
    return args



def orca(c, *args, timeout=60):
    deadline = time.monotonic() + timeout
    if args[:1] == ('orchestration',):
        args = ('orchestration', *orchestration_args(c['orca'], args[1:], timeout=timeout))
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise CommandError('Orca command deadline expired')
    p = _execute([c['orca'], *args, '--json'], c['root'], timeout=remaining)
    try:
        data = json.loads(p.stdout)
    except (ValueError, TypeError) as e:
        raise CommandError('invalid Orca JSON') from e
    if not isinstance(data, dict):
        raise CommandError('invalid Orca response')
    if data.get('ok') is False:
        error = data.get('error')
        code = error.get('code') if isinstance(error, dict) else None
        code = code if isinstance(code, str) and re.fullmatch('[a-z][a-z0-9_]{0,79}', code) else 'orca_rejected'
        request_id = send_request_id(error, terminal=args[0] == 'terminal') if (
            isinstance(error, dict) and args[:2] in (
                ('terminal', 'send'), ('orchestration', 'send'))) else None
        raise CommandError(code, code=code, ambiguous_request_id=request_id)
    if p.returncode or data.get('ok') is not True or 'result' not in data:
        raise CommandError('invalid Orca response')
    return data['result']


def app_gh(c):
    """Executable for calls with a Fleet-issued GitHub token."""
    return c.get('github', {}).get('gh', 'gh')


def gh(c, *args):
    from .github_api import Session, active_session, is_read
    session = active_session()
    if session is None and c.get('github', {}).get('read_auth') and is_read(args):
        with Session(c):
            return gh(c, *args)
    if session is not None:
        if session.handles(c, args):
            return session.request(c, args)
        session.observe(c, args)
    env = session.read_environment(c, args) if session is not None else None
    options = ({'env': env, 'github_identity': f'app_installation:{session.auth["installation_id"]}'}
               if env is not None else {})
    execute = session.execute if session is not None and c == session.c else _execute
    process = execute([app_gh(c) if env is not None else 'gh', *args], c['root'], **options)
    if process.returncode:
        raise GhError(_gh_target(args), stderr=process.stderr)
    try:
        return json.loads(process.stdout)
    except (ValueError, TypeError) as error:
        raise CommandError('invalid command JSON') from error
