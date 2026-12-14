"""Pad identity for legacy launch evidence; never infer it from a ref."""


def item_ids(item):
    return item.get('workspace_id'), item.get('id')


def _present(ids):
    return all(isinstance(value, str) and value.strip() for value in ids)


def capture(c, item):
    ids = item_ids(item)
    if not _present(ids):
        raise ValueError('launch withheld: Pad workspace or item identity unavailable')
    return dict(pad_workspace=c['pad_workspace'], pad_workspace_id=ids[0], pad_item_id=ids[1])


def binding(c, launch):
    ids = launch.get('pad_workspace_id'), launch.get('pad_item_id')
    if launch.get('pad_workspace') is None or not _present(ids):
        raise ValueError('legacy launch has no Pad identity; ask Main to reconcile without this Pad note')
    if launch['pad_workspace'] != c['pad_workspace']:
        raise ValueError('configured Pad workspace does not match the legacy launch; use its launch config')
    return ids


def check_primary(c, launch, item):
    if item_ids(item) != binding(c, launch):
        raise ValueError('current Pad item does not match the legacy launch workspace and item')


def note_matches(note, ids):
    return (note.get('workspace_id'), note.get('item_id')) == ids
