"""Read the Review Bot's required inputs from one trusted main commit."""
import base64
import json
import re

from .review_bot_api import APIError


POLICY = '.github/review-policy.md'
CONFIG = '.omp/config.yml'
OVERLAY = '.omp/unadvised-review.yml'
THRESHOLDS = 'bot/verdict-thresholds.json'
_INPUTS = (POLICY, CONFIG, OVERLAY, THRESHOLDS)
_SHA = re.compile(r'[0-9a-f]{40}')
_BOOTSTRAP = 'land the trusted inputs on main before applying protection or activating publication'
# ECMAScript \s/trim and multiline anchors used by policyReceipt.
_JS_SPACE = '\t\n\v\f\r \xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff'
_JS_BOL = r'(?<![^\n\r\u2028\u2029])'
_ROLE_BLOCK = re.compile(rf'{_JS_BOL}modelRoles:[{_JS_SPACE}]*\n((?:[ \t][^\n\r\u2028\u2029]*(?:\n|\Z|(?=[\n\r\u2028\u2029])))*)')
_REVIEW_ROLE = re.compile(rf'{_JS_BOL}[{_JS_SPACE}]+review:[{_JS_SPACE}]*([^\n\r\u2028\u2029]+)(?=\Z|[\n\r\u2028\u2029])')


def _has_review_role(text):
    block = _ROLE_BLOCK.search(text)
    role = _REVIEW_ROLE.search(block[1]) if block else None
    return bool(role and role[1].strip(_JS_SPACE))


def _reject_constant(_):
    raise ValueError('invalid JSON constant')


def _valid_thresholds(text):
    # fleet-review-bot v0.2.5 bot/mirror.mjs loadThresholds; JSON numbers are JS doubles.
    value = json.loads(text, parse_int=float, parse_constant=_reject_constant)
    if not isinstance(value, dict):
        return False
    model = value.get('model')
    if (not isinstance(model, str) or not re.fullmatch(r'jev-[0-9]+\.[0-9]+\.[0-9]+', model)
            or value.get('calibratedModel') != model):
        return False

    def probability(key, *, positive=False):
        number = value.get(key)
        return type(number) is float and 0 <= number <= 1 and (not positive or number > 0)

    return (all(probability(key) for key in ('block', 'approveBlockingMax', 'approveSevereMax', 'priorResolvedMin'))
            and ('baselineUnchangedMin' not in value or probability('baselineUnchangedMin', positive=True)))


def _read_file(github, root, entries, name):
    entry = next((row for row in entries if isinstance(row, dict) and row.get('name') == name), None)
    if entry is None:
        raise APIError(404)
    oid = entry.get('sha')
    if entry.get('type') not in ('file', 'symlink') or not isinstance(oid, str) or not _SHA.fullmatch(oid):
        raise ValueError('not a blob')
    # Read the actual blob, not a dereferenced symlink's Contents response.
    blob = github.request('GET', f'{root}/git/blobs/{oid}')
    if (not isinstance(blob, dict) or blob.get('encoding') != 'base64'
            or blob.get('sha') != oid or not isinstance(blob.get('content'), str)):
        raise ValueError('invalid blob')
    return base64.b64decode(''.join(blob['content'].splitlines()), validate=True).decode('utf-8', errors='replace')


def trusted_input_blockers(c, github):
    root = f'/repos/{c["repo"]}'
    try:
        ref = github.request('GET', f'{root}/git/ref/heads/main')
    except APIError:
        ref = None
    target = ref.get('object') if isinstance(ref, dict) and ref.get('ref') == 'refs/heads/main' else None
    revision = target.get('sha') if isinstance(target, dict) and target.get('type') == 'commit' else None
    if not isinstance(revision, str) or not _SHA.fullmatch(revision):
        return [f'Cannot verify trusted main for {", ".join(_INPUTS)}; {_BOOTSTRAP}']

    blockers = []
    directories = {}
    for path in _INPUTS:
        directory, name = path.split('/')
        if directory not in directories:
            try:
                directories[directory] = github.request('GET', f'{root}/contents/{directory}?ref={revision}')
            except APIError as exc:
                directories[directory] = exc
        try:
            entries = directories[directory]
            if isinstance(entries, APIError):
                raise entries
            if not isinstance(entries, list):
                raise ValueError('not a directory')
            text = _read_file(github, root, entries, name)
            if (not text.strip(_JS_SPACE)
                    or (path == CONFIG and not _has_review_role(text))
                    or (path == THRESHOLDS and not _valid_thresholds(text))):
                raise ValueError('invalid trusted input')
        except APIError as exc:
            problem = 'missing' if exc.status == 404 else 'unverifiable'
        except (ValueError, RecursionError):
            problem = 'invalid'
        else:
            continue
        blockers.append(f'{path} is {problem} on trusted main; {_BOOTSTRAP}')
    return blockers
