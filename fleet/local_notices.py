"""Project-local PR notice journal and producer checkpoint."""
import sys

from . import state


JOURNAL = 'local-notices'
PROGRESS = 'local-notice-progress'
URGENT = 'supervisor_urgent'
RELAY = 'supervisor_relay'


class Unavailable(ValueError):
    def __init__(self, name):
        super().__init__(name + '.json')


def _read(c, name, default):
    try:
        return state.read(c, name, default)
    except (OSError, ValueError, RecursionError) as error:
        raise Unavailable(name) from error


def _repo_id(value):
    return type(value) is int and value > 0


def progress(c):
    rows = _read(c, PROGRESS, {})
    if not isinstance(rows, dict) or not all(
            isinstance(row, dict) and _repo_id(row.get('repo_id'))
            and type(row.get('since')) in (int, float) and abs(row['since']) <= sys.float_info.max
            and isinstance(row.get('signature'), str)
            and isinstance(row.get('episode'), str) and row['episode']
            and isinstance(key, str) and key.isascii() and key.isdecimal()
            and not key.startswith('0') and len(key) <= 20
            for key, row in rows.items()):
        raise Unavailable(PROGRESS)
    return rows


def _valid_notice(row):
    return (isinstance(row, dict)
            and all(isinstance(row.get(key), str) and row[key]
                    for key in ('id', 'head', 'subject', 'body'))
            and row.get('classification') in (URGENT, RELAY)
            and row.get('kind') in ('pr_stuck', 'pr_churn')
            and type(row.get('pr')) is int and row['pr'] > 0)


def journal(c):
    data = _read(c, JOURNAL, {})
    if data == {}:
        return data
    if (not isinstance(data, dict) or not _repo_id(data.get('repo_id'))
            or not isinstance(data.get('notices'), list)
            or not all(_valid_notice(row) for row in data['notices'])):
        raise Unavailable(JOURNAL)
    return data
