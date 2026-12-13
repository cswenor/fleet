"""Run stock omp and write local evidence from the same Python process."""

import hashlib
import json
from pathlib import Path
import subprocess
import sys


_VERDICTS = {'PASS', 'BASELINE-ONLY', 'WITHHOLD'}
_EVENT_FIELDS = {
    'model_change': ('model', 'role', 'resolvedModelIsFallback'),
    'thinking_level_change': ('thinkingLevel', 'configured'),
}


def _session_evidence(session_dir, exit_code):
    evidence = dict(session_id=None, session_jsonl=None, observed_events=[], verdict=None)
    logs = list(session_dir.glob('*.jsonl'))
    if len(logs) != 1:
        return evidence

    log = logs[0]
    evidence['session_jsonl'] = str(log)
    session_id = None
    events = []
    last_message = {}
    try:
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
    except (OSError, ValueError):
        return evidence

    if not session_id:
        return evidence
    evidence.update(session_id=session_id, observed_events=events)
    if (exit_code == 0 and last_message.get('role') == 'assistant'
            and last_message.get('stopReason') == 'stop'):
        text = ''.join(part['text'] for part in last_message.get('content', [])
                       if part.get('type') == 'text')
        lines = text.strip().splitlines()
        verdicts = [line.strip() for line in lines if line.strip() in _VERDICTS]
        if len(verdicts) == 1 and verdicts[0] == lines[-1].strip():
            evidence['verdict'] = verdicts[0]
    return evidence


def _artifact(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(65536), b''):
            digest.update(chunk)
    return {'path': str(path), 'sha256': digest.hexdigest()}


def _main():
    args = sys.argv[1:]
    separator = args.index('--')
    repo, branch, target, base, head, count, *policy_paths = args[:separator]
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

    receipt = {
        'target_repo': repo,
        'target_branch': branch,
        'target_sha': target,
        'base_sha': base,
        'head_sha': head,
        'policy': {**_artifact(directory / 'target-policy.md'), 'source_paths': policy_paths},
        'overlay': {**_artifact(directory / 'review.yml'), 'source_path': '.omp/unadvised-review.yml'},
        'diff_file_count': count,
        'reviewer_exit_code': exit_code,
        **_session_evidence(directory / 'session', exit_code),
    }
    path = directory / 'review-receipt.json'
    path.write_text(json.dumps(receipt, indent=2) + '\n', encoding='utf-8')
    print(f'Review receipt: {path}')
    return exit_code


if __name__ == '__main__':
    sys.exit(_main())
