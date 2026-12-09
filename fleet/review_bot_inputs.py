"""Read the Review Bot's required inputs from one trusted main commit."""
import base64
import json
import re

import yaml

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


def _runner_yaml_shape_supported(text):
    # OMP treats a YAML mapping (or a null/empty document) as settings. Only
    # refuse a proven incompatible shape, not scanner differences between YAML
    # engines or unknown OMP settings.
    try:
        node = yaml.compose(text, Loader=yaml.SafeLoader)
    except (yaml.YAMLError, RecursionError):
        return True
    return node is None or node.tag == 'tag:yaml.org,2002:null' or isinstance(node, yaml.MappingNode)


def _reject_constant(_):
    raise ValueError('invalid JSON constant')


def _valid_thresholds(text, version):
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

    if not all(probability(key) for key in ('block', 'approveBlockingMax', 'approveSevereMax', 'priorResolvedMin')):
        return False
    # The field was introduced in v0.2.5. Unknown versions use current rules.
    if isinstance(version, str) and re.fullmatch(r'v0\.(?:[01]\.(?:0|[1-9][0-9]*)|2\.[0-4])', version):
        return True
    return 'baselineUnchangedMin' not in value or probability('baselineUnchangedMin', positive=True)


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


def trusted_main_revision(root, github):
    try:
        ref = github.request('GET', f'{root}/git/ref/heads/main')
    except APIError:
        ref = None
    target = ref.get('object') if isinstance(ref, dict) and ref.get('ref') == 'refs/heads/main' else None
    revision = target.get('sha') if isinstance(target, dict) and target.get('type') == 'commit' else None
    return revision if isinstance(revision, str) and _SHA.fullmatch(revision) else None


def inspect_trusted_inputs(c, github, *, revision=None):
    root = f'/repos/{c["repo"]}'
    revision = revision or trusted_main_revision(root, github)
    if revision is None:
        return None, [f'Cannot verify trusted main for {", ".join(_INPUTS)}; {_BOOTSTRAP}']
    version = c.get('review_bot', {}).get('source', {}).get('version')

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
                    or (path in (CONFIG, OVERLAY) and not _runner_yaml_shape_supported(text))
                    or (path == CONFIG and not _has_review_role(text))
                    or (path == THRESHOLDS and not _valid_thresholds(text, version))):
                raise ValueError('invalid trusted input')
        except APIError as exc:
            problem = 'missing' if exc.status == 404 else 'unverifiable'
        except (ValueError, RecursionError):
            problem = 'invalid'
        else:
            continue
        blockers.append(f'{path} is {problem} on trusted main; {_BOOTSTRAP}')
    return revision, blockers


def trusted_input_blockers(c, github):
    return inspect_trusted_inputs(c, github)[1]
