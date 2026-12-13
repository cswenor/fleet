"""Local supervisor observations and acknowledgments, independent of Run mail."""
from . import state


JOURNAL = 'local-notices'
ACKS = 'local-notice-acks'
CLASSES = ('supervisor_urgent', 'supervisor_relay')


def _valid_notice(row):
    return (isinstance(row, dict)
            and all(isinstance(row.get(key), str) and row[key]
                    for key in ('id', 'head', 'subject', 'body', 'type'))
            and row.get('classification') in CLASSES
            and row.get('kind') in ('pr_stuck', 'pr_churn')
            and type(row.get('repoId')) is int and type(row.get('pr')) is int
            and type(row.get('occurrence')) in (int, float))


def read(c):
    journal = state.read(c, JOURNAL, {})
    if not isinstance(journal, dict):
        raise ValueError('invalid local notice journal')
    rows = journal.get('notices', [])
    if not isinstance(rows, list) or not all(_valid_notice(row) for row in rows):
        raise ValueError('invalid local notices')
    progress = journal.get('pr_progress', {})
    churn = journal.get('churn', {})
    if not isinstance(progress, dict) or not all(
            key.isdecimal() and isinstance(row, dict) and type(row.get('repo_id')) is int
            and type(row.get('since')) in (int, float) and isinstance(row.get('signature'), str)
            for key, row in progress.items()):
        raise ValueError('invalid local notice progress')
    if not isinstance(churn, dict) or not all(
            key.isdecimal() and isinstance(row, list) and len(row) == 3 and type(row[0]) is int
            and isinstance(row[1], str) and type(row[2]) in (int, float)
            for key, row in churn.items()):
        raise ValueError('invalid local notice churn state')
    return journal


def _acknowledged(c):
    ids = state.read(c, ACKS, [])
    if not isinstance(ids, list) or not all(isinstance(key, str) and key for key in ids):
        raise ValueError('invalid local notice acknowledgments')
    return set(ids)


def pending(c, classes):
    rows = read(c).get('notices', [])
    acknowledged = _acknowledged(c)
    return [row for row in rows if row['classification'] in classes and row['id'] not in acknowledged]


def acknowledge(c, ids):
    with state.lock(c, ACKS, wait_seconds=5, track_holder=False):
        acknowledged = _acknowledged(c)
        state.write(c, ACKS, sorted(acknowledged.union(ids)))
