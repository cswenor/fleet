"""Project-local PR notice rows, producer checkpoint and Main acknowledgments."""
import sys

from . import state


JOURNAL = 'local-notices'
PROGRESS = 'local-notice-progress'
ACKS = 'local-notice-acks'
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
            for row in rows.values()):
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


def _acknowledged(c):
    ids = _read(c, ACKS, [])
    if not isinstance(ids, list) or not all(isinstance(key, str) and key for key in ids):
        raise Unavailable(ACKS)
    return set(ids)


def pending(c, classes):
    rows = journal(c).get('notices', [])
    acknowledged = _acknowledged(c)
    return [row for row in rows if row['classification'] in classes and row['id'] not in acknowledged]


def acknowledge(c, rows):
    """Update acknowledgments while holding the project-local notice delivery lock."""
    acknowledged = _acknowledged(c)
    state.write(c, ACKS, sorted(acknowledged.union(row['id'] for row in rows)))
