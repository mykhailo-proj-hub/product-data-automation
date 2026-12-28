"""Local worker only. The independently approved SHA is never an HTTP parameter."""
import os
from tempfile import NamedTemporaryFile

from .owner_registry import canonical, directory, records, recheck, require
from .source_binding import digest


def publish(root, base, row, item, *, authorized_project, expected_sha, final=None):
    require(authorized_project and authorized_project == base['projectId'] and digest(item) == expected_sha)
    checked = recheck(base, row, item, final)
    raw = canonical(checked)
    require(len(raw) <= 65536)
    folder = directory(root, authorized_project)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Serialize the logical ID check with publication. Never replace a decision.
    lock = folder / '.importing'
    lock.open('xb').close()
    try:
        for prior in records(folder):
            if prior['decisionId'] == checked['decisionId']:
                require(digest(prior) == expected_sha, 'OWNER_DECISION_ID_REUSED')
                return expected_sha
        with NamedTemporaryFile(dir=folder, delete=False) as file:
            file.write(raw)
            file.flush()
            os.fsync(file.fileno())
        try:
            os.link(file.name, folder / (expected_sha + '.json'))
        finally:
            os.unlink(file.name)
    finally:
        lock.unlink()
    return expected_sha


def leave_row(store, project, runtime, row_id, item):
    from .row_leave_empty import _append
    from uuid import UUID

    require(item['action'] == 'LEAVE_ROW_EMPTY' and item['binding']['projectId'] == project)
    key = digest(item)
    body = dict(requestId=str(UUID(key[:32])), runtimeRunId=runtime,
                expectedRevision=item['binding']['leaveEmptyRevision'])
    return _append(store, project, row_id, body, key, actor_kind='HUMAN', owner_sha=key)
