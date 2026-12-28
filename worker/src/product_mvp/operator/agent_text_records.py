"""Stage independently reviewed text locally for one current source revision."""
from product_mvp.operator.agent_final_text import (
    AgentTextAuthority, PREFIX, RECORD_VERSION, build_imported_text,
)
from product_mvp.operator.agent_text import AgentTextError, SHA, digest
from product_mvp.operator.source_binding import binding

TEXT_RECEIPT = 'LOCAL_PRODUCT_APPROVER_TEXT_V1'


def _facts(base, row):
    from product_mvp.operator.source_applicability import options
    from product_mvp.operator.source_review import source_options

    facts, _, _, eligible = source_options(base, row)
    if not eligible:
        raise AgentTextError('IMPORTED_TEXT_SOURCE_NOT_READY')
    return {**facts, **options(base, row)}


def load_text_authority(connection, base, storage_root, choices):
    requested = {choice['requestId'] for choice in choices
                 if isinstance(choice, dict) and choice.get('kind') == 'AI_TEXT'
                 and isinstance(choice.get('requestId'), str) and choice['requestId'].startswith(PREFIX)}
    if not requested:
        return None

    from product_mvp.operator.agent_text_evidence import claim_resolver, terminology_resolver

    records = [receipt['record'] for (receipt,) in connection.execute(
        """SELECT receipt FROM operator_review_groups
           WHERE run_id=%s AND request_payload->>'format'=%s
           AND receipt->'record'->>'requestId'=ANY(%s)""",
        (base['runId'], TEXT_RECEIPT, sorted(requested)),
    )]
    return AgentTextAuthority(records, resolve_claim=claim_resolver(base, storage_root),
                              resolve_terminology=terminology_resolver(storage_root))


def reviewed_text_attestation(*, run_id, project_id, review_revision, reviewed_sha256, skill_version, model):
    return digest({'version': 'PRODUCT_APPROVER_TEXT_REVIEW_V1', 'runId': run_id, 'projectId': project_id,
                   'reviewRevision': review_revision, 'payloadSha256': reviewed_sha256,
                   'agent': 'product-approver', 'skillVersion': skill_version, 'model': model})


def stage_reviewed_text(store, *, run_id, authorized_project, expected_revision, payload,
                        reviewed_sha256, attestation_sha256, skill_version, model):
    """Verify against current official bytes before appending an immutable receipt."""
    from psycopg.types.json import Jsonb

    from product_mvp.operator.agent_text_evidence import claim_resolver, terminology_resolver
    from product_mvp.operator.review import decorate
    from product_mvp.operator.store import OperatorConflictError, _review_run_id
    from product_mvp.operator.workflow import lock

    _review_run_id(run_id, 'run_id')
    if (not isinstance(payload, dict) or not isinstance(reviewed_sha256, str)
            or not SHA.fullmatch(reviewed_sha256) or digest(payload) != reviewed_sha256
            or not isinstance(expected_revision, str) or not SHA.fullmatch(expected_revision)
            or not all(isinstance(part, str) and part.strip() == part and 1 <= len(part) <= 90
                       for part in (skill_version, model))
            or '/' in skill_version or len(f'product-approver@{skill_version}/{model}') > 120):
        raise AgentTextError('IMPORTED_TEXT_INDEPENDENT_REVIEW_REQUIRED')
    expected_attestation = reviewed_text_attestation(
        run_id=run_id, project_id=authorized_project, review_revision=expected_revision,
        reviewed_sha256=reviewed_sha256, skill_version=skill_version, model=model,
    )
    if attestation_sha256 != expected_attestation:
        raise AgentTextError('IMPORTED_TEXT_INDEPENDENT_ATTESTATION_MISMATCH')
    with store.connect() as connection:
        repeatable = lock(connection, run_id)
        guard = store._final_base_guard(connection, run_id) if repeatable else None
        kwargs = {'_base_guard': guard} if guard is not None else {}
        envelope = store._envelope(connection, run_id, **kwargs)
        store._require_current_member(connection, run_id, envelope, head=True, _base_guard=guard)
        base = decorate(envelope, store._events(connection, run_id))
        if (base['projectId'] != authorized_project or base['reviewRevision'] != expected_revision
                or base.get('reportKind') == 'FINAL_REVIEW'):
            raise OperatorConflictError('Base project or revision changed before staging agent text')
        row = next((r for r in base['rows'] if r['rowId'] == payload.get('rowId')), None)
        if row is None:
            raise AgentTextError('IMPORTED_TEXT_ROW_NOT_CURRENT')
        record = {'version': RECORD_VERSION, 'projectId': base['projectId'], 'runId': run_id,
                  'rowId': row['rowId'], 'sourceBinding': binding(base), 'payload': payload,
                  'reviewedSha256': reviewed_sha256,
                  'attribution': {'agent': 'product-approver', 'skillVersion': skill_version, 'model': model}}
        key = digest(record)
        record['requestId'] = PREFIX + key
        record['recordSha256'] = digest(record)
        root = store.reports.root.parent
        authority = AgentTextAuthority([record], resolve_claim=claim_resolver(base, root),
                                       resolve_terminology=terminology_resolver(root))
        name_choice = {'rowId': row['rowId'], 'field': 'Name', 'requestId': record['requestId']}
        build_imported_text(base, row, name_choice, _facts(base, row), authority)

        identity = {'format': TEXT_RECEIPT, 'recordSha256': record['recordSha256'],
                    'attestationSha256': attestation_sha256}
        receipt = {'record': record}
        existing = connection.execute(
            'SELECT request_payload, receipt FROM operator_review_groups WHERE run_id=%s AND idempotency_key=%s',
            (run_id, key),
        ).fetchone()
        if existing:
            if existing[0] != identity or existing[1] != receipt:
                raise OperatorConflictError('Staged text differs from the recorded receipt')
            return {'requestId': record['requestId'], 'idempotentReplay': True}
        connection.execute(
            """INSERT INTO operator_review_groups(run_id,idempotency_key,request_payload,receipt)
               VALUES (%s,%s,%s,%s)""", (run_id, key, Jsonb(identity), Jsonb(receipt)),
        )
        return {'requestId': record['requestId'], 'idempotentReplay': False}
