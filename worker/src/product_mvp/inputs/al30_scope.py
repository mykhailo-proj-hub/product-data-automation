"""Exact AL30 scope shared by field and operator policy."""

PROJECT = 'intake-459388f8fb2c42f18914952e7cecb385'
RUN = PROJECT+'-runtime-2'


# тимчасовий борг одного запуску, specs/013 §4.2
_DESTINATION_PROJECT = 'al30-727-5d0d9abfe21e40a295ec2c304753af0d'
_DESTINATION_RUN = _DESTINATION_PROJECT + '-runtime-2'
_DESTINATION_BASE_REVISION = '7756a455abb389dee5061cc8f4cd73daea1ed5b915ea1f5c3f20f3a18155c201'
_DESTINATION_CONTEXT = '6afaf294c526e2a78511cd7799e6e24e4f942752c6f83b5b1d00131f680010f1'
_DESTINATION_REQUEST = ('c69b2d21-dc57-55ef-b753-abc81021467b', 1)
_DESTINATION_TASK_SHA = 'a8a035cbb026d9350c1e899982e430caf9be2f3078ace272e64d0e00bbeac83f'
_DESTINATION_PACKAGE = ('29888443-80d8-5f52-b01a-bfbbd9b73afc', 1,
                        '5045b2565c973b2192eee4053cac81bd1498baac0d9f1de3c5ba82d2f0911e80')
_DESTINATION_ROWS = '15b8f2f646684c02db7faf050d345e5a84aa862dff4166341aba0f6dd1e9a0bc'
_OWNER_LETTER = '20261207-214303-ddcca4'
_PREDECESSOR_FINAL_REVISION = 'd89f80274fb9ee079247b3b43d5671567fc7b313eacbbc4b32c71028a9a34e82'


def _row_pin(row):
    sha = row.get('sourceSha256')
    urls = {fact.get('sourceUrl') for fact in row.get('fields', ()) if fact.get('name') == 'Manuf Link'
            and fact.get('sourceSha256') == sha and fact.get('sourceUrl')
            and fact.get('sourceUrl') == fact.get('value')}
    bridge_row_id = (row.get('bridge') or {}).get('rowId')
    if len(urls) != 1 or not bridge_row_id:
        return None
    return (row.get('rowId'), row.get('sourceRow'), row.get('partNumber'), sha, urls.pop(), bridge_row_id)


def _claim():
    return {'ownerDecision': _OWNER_LETTER, 'predecessorRunId': RUN,
            'predecessorFinalRevision': _PREDECESSOR_FINAL_REVISION,
            'destinationRunId': _DESTINATION_RUN, 'destinationBaseRevision': _DESTINATION_BASE_REVISION,
            'destinationRowsSha256': _DESTINATION_ROWS}


def _destination_matches(report):
    return ((report.get('projectId'), report.get('runId'), report.get('adapterRunId'))
            == (_DESTINATION_PROJECT, _DESTINATION_RUN, 2)
            and (report.get('context') or {}).get('sha256') == _DESTINATION_CONTEXT)


def _authority_matches(row, authority):
    from product_mvp.operator.source_binding import digest

    request_ref = authority.get('requestRef') or {}
    package = (authority.get('frozenBridge') or {}).get('packageRef') or {}
    return (all(authority.get(flag) is True for flag in ('current', 'scopeVerified', 'authorityCurrent', 'terminal'))
            and not authority.get('integrityReason')
            and (authority.get('projectId'), authority.get('runtimeRunId'), authority.get('runtimeRowId'),
                 authority.get('sourceRow'), authority.get('m01RowId'))
            == (_DESTINATION_PROJECT, 2, row['rowId'], row['sourceRow'], row['bridge']['rowId'])
            and authority.get('sourceReviewRevision') == _DESTINATION_BASE_REVISION
            and (request_ref.get('requestId'), request_ref.get('requestVersion')) == _DESTINATION_REQUEST
            and digest(authority.get('preparedTaskRef')) == _DESTINATION_TASK_SHA
            and (package.get('packageId'), package.get('revision'), package.get('fingerprint')) == _DESTINATION_PACKAGE)


def authorize_729(envelope, authorities):
    """Confirm the fixed 729 destination from stock per-row DB authority."""
    from product_mvp.operator.source_binding import digest

    report = envelope['report']
    if not _destination_matches(report) or envelope.get('revisionSha256') != _DESTINATION_BASE_REVISION:
        return None
    rows = report.get('rows', ())
    if len(rows) != 30 or set(authorities) != {row.get('rowId') for row in rows}:
        return None
    pins = [_row_pin(row) for row in rows]
    if any(pin is None for pin in pins) or digest(sorted(pins)) != _DESTINATION_ROWS:
        return None
    if any(not _authority_matches(row, authorities[row['rowId']]) for row in rows):
        return None
    return _claim()


def is_729_handoff(base):
    return (_destination_matches(base) and base.get('reviewRevision') == _DESTINATION_BASE_REVISION
            and base.get('_al30Handoff') == _claim())


def prefix_scope(envelope):
    report = envelope['report']
    scope = report.get('projectId'), report.get('runId')
    if scope == (PROJECT, RUN) or is_729_handoff({
        **report, 'reviewRevision': envelope.get('revisionSha256'), '_al30Handoff': envelope.get('_al30Handoff'),
    }):
        return scope
    return None


def in_al30_scope(base, row):
    if (base.get('projectId'), base.get('runId')) == (PROJECT, RUN):
        return True
    if not is_729_handoff(base):
        return False
    current = [item for item in base.get('rows', ()) if item.get('rowId') == row.get('rowId')]
    pin = _row_pin(row)
    return pin is not None and len(current) == 1 and _row_pin(current[0]) == pin
