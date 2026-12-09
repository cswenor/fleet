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
_MAX_YAML_BYTES = 64 * 1024
_SHA = re.compile(r'[0-9a-f]{40}')
_BOOTSTRAP = 'land the trusted inputs on main before applying protection or activating publication'
# Upstream bot commits before v0.2.5 had no baselineUnchangedMin validator.
_LEGACY_THRESHOLD_COMMITS = frozenset({
    '33920d4b414509014ec77ed65d3b1e5b71a2cbc8',  # v0.1.0
    '31d8014b9a22ebba14b870a64a62b6bff862fc1c',  # v0.1.1
    '6d1fb52c621eff654425f3c6c393f288bbeebd6a',  # v0.1.2
    'baca9722115b4d963bd86cbc767ccc242c5cc48c',  # v0.1.3
    '02a16cacbb51cf514223d4624a645eecfb7c20c6',  # v0.2.0
    '4fbb28af03653c1ca128d5110335bdb442feeb38',  # v0.2.1
    'a87ba2f0be4decee296d0ec23dfb1b4c887f9627',  # v0.2.2
    '87790d2d3573e3b685937e4bdf77966266d69e4a',  # v0.2.3
    'c939afad6640db8fc2f1ed0da35418c859bf37fb',  # v0.2.4
})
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


class _UniqueKeyLoader(yaml.SafeLoader):
    def __init__(self, stream):
        super().__init__(stream)
        self._checked_mappings = set()

    def compose_node(self, parent, index):
        event = self.peek_event()
        if (isinstance(event, yaml.AliasEvent) or getattr(event, 'anchor', None) is not None
                or getattr(event, 'tag', None) is not None):
            raise yaml.YAMLError('anchors, aliases and explicit tags are not supported')
        return super().compose_node(parent, index)

    def flatten_mapping(self, node):
        # Check explicit keys before PyYAML expands merges; inherited values may be overridden.
        if node not in self._checked_mappings:
            self._checked_mappings.add(node)
            keys = set()
            for key_node, _ in node.value:
                key = (key_node.tag, key_node.value) if key_node.tag == 'tag:yaml.org,2002:merge' else (
                    key_node.value if key_node.tag == 'tag:yaml.org,2002:value' else self.construct_object(key_node))
                try:
                    if key in keys:
                        raise yaml.YAMLError('duplicate mapping key')
                    keys.add(key)
                except TypeError as exc:
                    raise yaml.YAMLError('unhashable mapping key') from exc
        super().flatten_mapping(node)


def _is_yaml_mapping(text, *, require_review=False):
    try:
        settings = yaml.load(text, Loader=_UniqueKeyLoader)
    except (AttributeError, IndexError, KeyError, OverflowError):
        # PyYAML's scalar constructors can raise built-in exceptions for malformed scalars.
        return False
    if not isinstance(settings, dict):
        return False
    if not require_review:
        return True
    roles = settings.get('modelRoles')
    review = roles.get('review') if isinstance(roles, dict) else None
    return isinstance(review, str) and bool(review.strip(_JS_SPACE)) and _has_review_role(text)


def _valid_thresholds(text, source):
    # fleet-review-bot v0.2.5 bot/mirror.mjs loadThresholds; JSON numbers are JS doubles.
    value = json.loads(text, parse_int=float, parse_constant=_reject_constant)
    if not isinstance(value, dict):
        return False
    dataset = value.get('dataset')
    if isinstance(dataset, str) and re.search(r'\bUNCALIBRATED\b', dataset):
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
    if (str(source.get('repository', '')).lower() == 'cswenor/fleet-review-bot'
            and source.get('commit') in _LEGACY_THRESHOLD_COMMITS):
        return True
    return 'baselineUnchangedMin' not in value or probability('baselineUnchangedMin', positive=True)


def _entry_oid(entries, name, kind):
    entry = next((row for row in entries if isinstance(row, dict) and row.get('path') == name), None)
    if entry is None:
        raise APIError(404)
    oid = entry.get('sha')
    if entry.get('type') != kind or not isinstance(oid, str) or not _SHA.fullmatch(oid):
        raise ValueError(f'not a Git {kind}')
    if kind == 'blob' and entry.get('mode') not in ('100644', '100755'):
        raise ValueError('not a regular Git file')
    return oid


def _read_tree(github, root, oid):
    # Nonrecursive Git trees avoid the directory Contents API's 1,000-entry cap.
    try:
        tree = github.request('GET', f'{root}/git/trees/{oid}')
    except APIError:
        raise APIError() from None
    if (not isinstance(tree, dict) or tree.get('sha') != oid
            or tree.get('truncated') is not False or not isinstance(tree.get('tree'), list)):
        raise APIError()
    return tree['tree']


def _read_file(github, root, entries, name, *, is_yaml):
    oid = _entry_oid(entries, name, 'blob')
    blob = github.request('GET', f'{root}/git/blobs/{oid}')
    if (not isinstance(blob, dict) or blob.get('encoding') != 'base64'
            or blob.get('sha') != oid or not isinstance(blob.get('content'), str)):
        raise ValueError('invalid blob')
    data = base64.b64decode(''.join(blob['content'].splitlines()), validate=True)
    if is_yaml and len(data) > _MAX_YAML_BYTES:
        raise ValueError('YAML exceeds the byte limit')
    return data.decode('utf-8')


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
    source = c.get('review_bot', {}).get('source') or {}
    try:
        commit = github.request('GET', f'{root}/git/commits/{revision}')
        tree = commit.get('tree') if isinstance(commit, dict) and commit.get('sha') == revision else None
        oid = tree.get('sha') if isinstance(tree, dict) else None
        if not isinstance(oid, str) or not _SHA.fullmatch(oid):
            raise APIError()
        root_entries = _read_tree(github, root, oid)
    except APIError:
        return revision, [f'Cannot verify trusted main tree for {", ".join(_INPUTS)}; {_BOOTSTRAP}']

    blockers = []
    directories = {}
    for path in _INPUTS:
        directory, name = path.split('/')
        is_yaml = path in (CONFIG, OVERLAY)
        if directory not in directories:
            try:
                oid = _entry_oid(root_entries, directory, 'tree')
                directories[directory] = _read_tree(github, root, oid)
            except ValueError as exc:
                directories[directory] = exc
        try:
            entries = directories[directory]
            if isinstance(entries, ValueError):
                raise entries
            text = _read_file(github, root, entries, name, is_yaml=is_yaml)
            if (not text.strip(_JS_SPACE)
                    or (is_yaml and not _is_yaml_mapping(text, require_review=path == CONFIG))
                    or (path == THRESHOLDS and not _valid_thresholds(text, source))):
                raise ValueError('invalid trusted input')
        except APIError as exc:
            problem = 'missing' if exc.status == 404 else 'unverifiable'
        except (ValueError, RecursionError, yaml.YAMLError):
            problem = 'invalid'
        else:
            continue
        repair = 'rewrite it as a plain YAML mapping, then ' if problem == 'invalid' and is_yaml else ''
        blockers.append(f'{path} is {problem} on trusted main; {repair}{_BOOTSTRAP}')
    return revision, blockers


def trusted_input_blockers(c, github):
    return inspect_trusted_inputs(c, github)[1]
