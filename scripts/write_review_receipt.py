"""Run stock omp and write local evidence from the same Python process."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys


_VERDICTS = {'PASS', 'BASELINE-ONLY', 'WITHHOLD'}
_EVENT_FIELDS = {
    'model_change': ('model', 'role', 'resolvedModelIsFallback'),
    'thinking_level_change': ('thinkingLevel', 'configured'),
}


def _session_evidence(session_dir, exit_code, policy):
    evidence = dict(session_id=None, session_jsonl=None, observed_events=[],
                    verdict=None, policy_coverage_complete=False)
    logs = list(session_dir.glob('*.jsonl'))
    if len(logs) != 1:
        return evidence

    log = logs[0]
    evidence['session_jsonl'] = str(log)
    session_id = None
    events = []
    last_message = {}
    pending_reads = set()
    covered_lines = set()
    try:
        with policy.open('rb') as stream:
            policy_lines = sum(1 for _ in stream)
        with log.open(encoding='utf-8') as stream:
            for line in stream:
                event = json.loads(line)
                kind = event.get('type')
                if kind == 'session':
                    # Stock omp can write title metadata before the session header.
                    if session_id or not event.get('id'):
                        return evidence
                    session_id = event['id']
                elif kind in _EVENT_FIELDS:
                    fields = ('type', 'id', 'timestamp', *_EVENT_FIELDS[kind])
                    events.append({key: event[key] for key in fields if key in event})
                elif kind == 'message':
                    last_message = event['message']
                    if last_message.get('role') == 'assistant':
                        pending_reads.update(
                            part['id'] for part in last_message.get('content', [])
                            if part.get('type') == 'toolCall' and part.get('name') == 'read'
                            and part['arguments'].get('rev') is None
                        )
                    elif (last_message.get('role') == 'toolResult'
                          and last_message.get('toolName') == 'read'
                          and last_message.get('toolCallId') in pending_reads):
                        pending_reads.remove(last_message['toolCallId'])
                        covered_lines.update(_policy_read_lines(last_message, policy, policy_lines))
    except (OSError, ValueError):
        return evidence

    if not session_id:
        return evidence
    evidence.update(session_id=session_id, observed_events=events,
                    policy_coverage_complete=0 < policy_lines == len(covered_lines))
    if (exit_code == 0 and last_message.get('role') == 'assistant'
            and last_message.get('stopReason') == 'stop'):
        text = ''.join(part['text'] for part in last_message.get('content', [])
                       if part.get('type') == 'text')
        lines = text.strip().splitlines()
        verdicts = [line.strip() for line in lines if line.strip() in _VERDICTS]
        if len(verdicts) == 1 and verdicts[0] == lines[-1].strip():
            evidence['verdict'] = verdicts[0]
    return evidence


def _policy_read_lines(message, policy, policy_lines):
    if message.get('isError') is not False:
        return ()
    details = message.get('details') or {}
    meta = details.get('meta', {})
    if (details.get('raw') is True
            and meta.get('source') == {'type': 'path', 'value': str(policy)}
            and details.get('totalLines') == policy_lines
            and not meta.get('truncation', {}).get('partialLine')):
        # Stock read reports displayed line numbers, including a partial line
        # on byte truncation. Do not credit a result with an incomplete line.
        return (n for n in details.get('displayContent', {}).get('lineNumbers', [])
                if type(n) is int and 1 <= n <= policy_lines)
    return ()


def _live_pr_matches(repo, number, branch, head):
    try:
        result = subprocess.run(
            ['gh', 'pr', 'view', number, '--repo', f'github.com/{repo}',
             '--json', 'url,baseRefName,headRefOid'],
            check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env={**os.environ, 'GH_HOST': 'github.com'}, timeout=30,
        )
        pr = json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    return (isinstance(pr, dict) and isinstance(pr.get('url'), str)
            and pr['url'].lower() == f'https://github.com/{repo}/pull/{number}'.lower()
            and pr.get('baseRefName') == branch and pr.get('headRefOid') == head)


def _artifact(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(65536), b''):
            digest.update(chunk)
    return {'path': str(path), 'sha256': digest.hexdigest()}


def _main():
    args = sys.argv[1:]
    separator = args.index('--')
    repo, number, branch, target, base, head, count, *policy_paths = args[:separator]
    command = args[separator + 1:]
    directory = Path.cwd()
    count = int(count)
    json.dumps(_artifact(Path(__file__)))

    try:
        exit_code = subprocess.run(command).returncode
    except OSError as error:
        print(f'{command[0]}: {error}', file=sys.stderr)
        exit_code = 127 if isinstance(error, FileNotFoundError) else 126
    if exit_code < 0:
        exit_code = 128 - exit_code

    policy = directory / 'target-policy.md'
    evidence = _session_evidence(directory / 'session', exit_code, policy)
    coverage_complete = evidence.pop('policy_coverage_complete')
    receipt = {
        'target_repo': repo,
        'pr_number': int(number),
        'target_branch': branch,
        'target_sha': target,
        'base_sha': base,
        'head_sha': head,
        'policy': {**_artifact(policy), 'source_paths': policy_paths,
                   'coverage_complete': coverage_complete},
        'overlay': {**_artifact(directory / 'review.yml'), 'source_path': '.omp/unadvised-review.yml'},
        'diff_file_count': count,
        'reviewer_exit_code': exit_code,
        'live_pr_matches': None,
        **evidence,
    }
    if receipt['verdict'] in {'PASS', 'BASELINE-ONLY'}:
        if coverage_complete:
            receipt['live_pr_matches'] = _live_pr_matches(repo, number, branch, head)
        if not receipt['live_pr_matches']:
            receipt['verdict'] = None
    path = directory / 'review-receipt.json'
    path.write_text(json.dumps(receipt, indent=2) + '\n', encoding='utf-8')
    print(f'Review receipt: {path}')
    return exit_code


if __name__ == '__main__':
    sys.exit(_main())
