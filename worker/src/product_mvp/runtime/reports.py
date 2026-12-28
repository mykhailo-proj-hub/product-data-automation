"""Build immutable runtime progress reports from persisted evidence."""
from __future__ import annotations
from datetime import datetime
import re
from typing import Any
from product_mvp.runtime.contracts import RuntimeExecutionError
from product_mvp.runtime.report_store import JsonReportStore, ReportConflictError


def _bridge_projection(connection, *, project_id, run_id, product_id, m01_row_id, frozen_scope, output, has_exact):
    """Only the exact bridge runtime's retained job and binding prove its state."""
    from product_mvp.collection.bridge_bindings import load_binding
    bridge = output.get('bridge', {})
    if (output.get('proofVersion') != 'M02_PACKAGE_BRIDGE_V1'
            or bridge.get('format') != 'M02_BRIDGE_ROW_RESULT_V1'
            or bridge.get('preparedTaskRef') != frozen_scope.get('preparedTaskRef')
            or bridge.get('packageRef') != frozen_scope.get('packageRef')
            or bridge.get('inputBindingsRef') != frozen_scope.get('inputBindingsRef')
            or bridge.get('outcome') not in {'FOUND', 'RUNNING', 'INCOMPLETE', 'NOT_FOUND_WITHOUT_FALLBACK'}
            or bridge.get('status') not in {'HOLD', 'REVIEW', 'COLLECTING', 'NEEDS_OPERATOR'}
            or bridge.get('rowId') != m01_row_id
            or bridge.get('identityStatus') not in {'EXACT', 'REVIEW'}
            or (not has_exact and not isinstance(bridge.get('reasonCode'), str))
            or (bridge.get('reasonCode') is not None and not re.fullmatch(r'[A-Z0-9_]{1,128}', bridge['reasonCode']))):
        raise RuntimeExecutionError('BRIDGE_RETAINED_ROW_RESULT_INVALID')
    if bridge.get('identityStatus') == 'EXACT':
        binding = load_binding(connection, project_id, product_id, runtime_run_id=run_id)
        if (not has_exact or not binding or binding['m01RowId'] != bridge['rowId']
                or binding['packageRef'] != bridge['packageRef']
                or binding['preparedTaskRef'] != bridge['preparedTaskRef']
                or binding['inputBindingsRef']['sha256'] != bridge['inputBindingsRef']['sha256']):
            raise RuntimeExecutionError('BRIDGE_EXACT_DURABLE_BINDING_REQUIRED')
    elif has_exact:
        raise RuntimeExecutionError('BRIDGE_IDENTITY_RESULT_MISMATCH')
    return dict(bridge)

def _report_value(value: object) -> object:
    return value


def _write_runtime_report(storage_root, report):
    """Keep the discovery index immutable; return this exact progress revision.

The PostgreSQL operator reconstructs current rows from DB. A later bounded
worker invocation must not overwrite the earlier audit snapshot or fail merely
because more rows have completed within the same authorized run.
"""
    index = JsonReportStore(storage_root)
    try:
        index.write_run_report(report)
    except ReportConflictError:
        previous = index.read_run(report['runId'])
        if any(previous.get(k) != report.get(k) for k in ('runId', 'projectId', 'adapterRunId', 'inputSnapshotId', 'context')):
            raise
    from product_mvp.fields.box_qty import digest
    return JsonReportStore(storage_root / 'runtime_revisions' / digest(report)).write_run_report(report)


def build_runtime_report(
    connection: Any,
    *,
    adapter_run_id: int,
) -> dict[str, Any]:
    """Build the operator view from persisted records, not process memory."""

    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT run.project_id, run.status, run.created_at,
                   context.context_version, context.context_sha256,
                   run.input_snapshot_id, run.scope
            FROM adapter_runs AS run
            JOIN project_context_versions AS context
              ON context.id = run.project_context_version_id
            WHERE run.id = %s
            """,
            (adapter_run_id,),
        )
        run = cursor.fetchone()
        if run is None:
            raise RuntimeExecutionError("Adapter run does not exist")
        cursor.execute(
            """
            SELECT row_run.id, row.id, row.source_row_number, row.part_number,
                   row_run.status, row_run.error, row.input_snapshot
            FROM adapter_row_runs AS row_run
            JOIN product_rows AS row ON row.id = row_run.product_row_id
            WHERE row_run.adapter_run_id = %s
            ORDER BY row.source_row_number
            """,
            (adapter_run_id,),
        )
        row_records = cursor.fetchall()

        rows: list[dict[str, Any]] = []
        input_snapshots: dict[str, dict[str, Any]] = {}
        for row_run_id, product_row_id, source_row, part_number, status, error, input_snapshot in row_records:
            input_snapshots[f"runtime-row-{int(row_run_id)}"] = input_snapshot
            cursor.execute(
                """
                SELECT candidate.source_url, decision.observed_part,
                       snapshot.content_sha256
                FROM candidate_identity_decisions AS decision
                JOIN product_candidates AS candidate ON candidate.id = decision.candidate_id
                JOIN source_snapshots AS snapshot ON snapshot.id = decision.source_snapshot_id
                WHERE decision.adapter_row_run_id = %s
                  AND decision.decision = 'APPROVED'
                ORDER BY decision.id DESC
                LIMIT 1
                """,
                (int(row_run_id),),
            )
            identity = cursor.fetchone()
            cursor.execute("SELECT output FROM job_runs WHERE adapter_row_run_id=%s AND stage_code='IDENTITY' AND status='SUCCEEDED' ORDER BY id DESC LIMIT 1", (int(row_run_id),))
            discovery_record = cursor.fetchone()
            official_discovery = discovery_record[0] if discovery_record else {}
            cursor.execute(
                """
                    SELECT DISTINCT ON (
                           evidence.field_name, CASE WHEN evidence.field_name='Accessories' THEN evidence.id ELSE 0 END,
                           source.id,
                           evidence.normalized_value,
                           evidence.claim_status, evidence.claim_scope
                       )
                       evidence.field_name, evidence.normalized_value,
                       evidence.source_url_or_file, evidence.supporting_excerpt,
                       evidence.transformation, evidence.claim_status,
                       evidence.claim_scope, source.content_sha256,
                       jsonb_build_object(
                           'sourceId', source.id, 'sourceUrl', source.source_url,
                           'httpStatus', source.http_status, 'mimeType', source.mime_type,
                           'sourceTier', source.source_tier,
                           'archiveManifest', source.metadata->>'archiveManifest',
                           'archiveStore', source.metadata->>'archiveStore')
                FROM evidence
                JOIN job_runs AS job ON job.id = evidence.created_by_job_run_id
                LEFT JOIN source_snapshots AS source ON source.id=evidence.source_snapshot_id
                WHERE evidence.product_row_id = %s
                  AND job.adapter_run_id = %s
                ORDER BY evidence.field_name, CASE WHEN evidence.field_name='Accessories' THEN evidence.id ELSE 0 END,
                         source.id,
                         evidence.normalized_value,
                         evidence.claim_status, evidence.claim_scope, evidence.id
                """,
                (int(product_row_id), adapter_run_id),
            )
            fields = [
                {
                    "name": str(field_name),
                    "value": _report_value(value),
                    "sourceUrl": str(source_url),
                    "sourceSha256": source_hash,
                    "excerpt": str(excerpt or ""),
                    "method": str(transformation or ""),
                    "status": (
                        "PROPOSED"
                        if str(claim_status) == "SUPPORTED_CURRENT"
                        and str(claim_scope) == "EXACT_VARIANT"
                        else "REVIEW"
                    ),
                    "claimStatus": str(claim_status),
                    "claimScope": str(claim_scope),
                    "reviewRequired": str(claim_status) != "SUPPORTED_CURRENT",
                    **({"sourceCapture": capture} if capture else {}),
                }
                for (
                    field_name,
                    value,
                    source_url,
                    excerpt,
                    transformation,
                    claim_status,
                    claim_scope,
                    source_hash,
                    capture,
                ) in cursor.fetchall()
                if str(field_name) != "Part #"
            ]
            from product_mvp.collection.variant_object import tagged as variant_tagged
            # Missing own Offer URL must stay missing. Unknown derivation
            # markers are deliberately fenced too, never treated as legacy.
            if (identity is not None and 'identityDerivationVersion' not in official_discovery
                    and not any(variant_tagged(item.get('method')) for item in fields)
                    and not any(item["name"] == "Manuf Link" for item in fields)):
                fields.insert(
                    0,
                    {
                        "name": "Manuf Link",
                        "value": str(identity[0]),
                        "sourceUrl": str(identity[0]),
                        "excerpt": f"Exact Part # observed: {identity[1]}",
                        "method": "DETERMINISTIC_EXACT_IDENTITY",
                        "sourceSha256": str(identity[2]),
                        "status": "PROPOSED",
                        "claimStatus": "SUPPORTED_CURRENT",
                        "claimScope": "EXACT_VARIANT",
                        "reviewRequired": False,
                    },
                )
            cursor.execute(
                """
                SELECT asset.role, asset.filename, asset.source_url,
                       asset.mime_type, asset.sha256, asset.byte_size,
                       asset.width_px, asset.height_px, asset.page_count,
                       asset.visual_review_status, source.metadata
                FROM assets AS asset
                JOIN job_runs AS job ON job.id = asset.created_by_job_run_id
                JOIN source_snapshots AS source ON source.id = asset.source_snapshot_id
                WHERE asset.product_row_id = %s
                  AND job.adapter_run_id = %s
                ORDER BY asset.id
                """,
                (int(product_row_id), adapter_run_id),
            )
            assets = []
            for asset_record in cursor.fetchall():
                metadata = asset_record[10] if isinstance(asset_record[10], dict) else {}
                assets.append(
                    {
                        "role": str(asset_record[0]),
                        "filename": str(asset_record[1]),
                        "sourceUrl": str(asset_record[2]),
                        "mimeType": str(asset_record[3]),
                        "sha256": str(asset_record[4]),
                        "byteSize": int(asset_record[5]),
                        "width": int(asset_record[6]) if asset_record[6] else None,
                        "height": int(asset_record[7]) if asset_record[7] else None,
                        "pageCount": int(asset_record[8]) if asset_record[8] else None,
                        "status": str(asset_record[9]),
                        "validationStatus": "VALID",
                        "reviewRequired": True,
                        "reviewReason": metadata.get("candidateReviewReason"),
                    }
                )
            cursor.execute(
                """
                SELECT issue.code, issue.severity, issue.evidence
                FROM validation_issues AS issue
                JOIN job_runs AS job ON job.id = issue.created_by_job_run_id
                WHERE issue.product_row_id = %s
                  AND job.adapter_run_id = %s
                  AND issue.gate = 'MEDIA_DOCS'
                ORDER BY issue.id
                """,
                (int(product_row_id), adapter_run_id),
            )
            asset_issues = [
                {
                    "code": str(code),
                    "severity": str(severity),
                    "evidence": evidence,
                }
                for code, severity, evidence in cursor.fetchall()
            ]
            rows.append(
                {
                    "rowId": f"runtime-row-{int(row_run_id)}",
                    "sourceRow": int(source_row),
                    "partNumber": str(part_number),
                    "status": "REVIEW",
                    "rowRunStatus": str(status),
                    "identityStatus": "EXACT" if identity is not None else "NO_SOURCE" if official_discovery.get("identityStatus") == "NO_SOURCE" else "REVIEW",
                    "officialDiscovery": official_discovery,
                    "sourceSha256": str(identity[2]) if identity is not None else None,
                    "fields": fields,
                    "assets": assets,
                    "assetIssues": asset_issues,
                    "errorCode": (
                        str(error.get("code"))
                        if isinstance(error, dict) and error.get("code")
                        else None
                    ),
                }
            )
            if len(run) > 6 and run[6].get('orchestrator') == 'm02-bridge-v1':
                bridge = _bridge_projection(connection, project_id=str(run[0]), run_id=adapter_run_id,
                    product_id=int(product_row_id), m01_row_id=input_snapshot.get('m01', {}).get('rowId'),
                    frozen_scope=run[6].get('frozenBridge', {}),
                    output=official_discovery, has_exact=identity is not None)
                rows[-1]['bridge'] = bridge
                rows[-1]['status'] = bridge['status']
                rows[-1]['identityStatus'] = bridge['identityStatus']

        cursor.execute("SELECT column_index, canonical_field, selection_mode, automation_mode, can_propose, immutable, raw_header FROM project_fields WHERE input_snapshot_id=%s ORDER BY column_index", (int(run[5]),))
        input_columns = [{"columnIndex": int(c[0]), "fieldName": c[1], "selection": c[2], "automation": c[3], "canPropose": c[4], "immutable": c[5], "rawHeader": c[6]} for c in cursor.fetchall()]
        box_column = next((c['columnIndex'] for c in input_columns if c['fieldName'] == 'Box Qty'), None)
        accessory_column = next((c['columnIndex'] for c in input_columns if c['fieldName'] == 'Accessories'), None)
        for item in rows:
            item['inputVariantCells'] = input_snapshots[item['rowId']].get('cells', [])
            item['inputAccessories'] = next((cell for cell in input_snapshots[item['rowId']].get('cells', [])
                                             if cell.get('columnIndex') == accessory_column), None) if accessory_column else None
            item['inputBoxQty'] = next((cell for cell in input_snapshots[item['rowId']].get('cells', [])
                                        if cell.get('columnIndex') == box_column), None) if box_column else None
        if any('m01' in value for value in input_snapshots.values()):
            from product_mvp.inputs.prepared import verify_prepared_snapshot
            from product_mvp.inputs.cell_scope import scope_for_row
            cursor.execute('SELECT schema_payload FROM input_snapshots WHERE id=%s', (int(run[5]),))
            m01_schema = cursor.fetchone()[0]
            owner = m01_schema.get('m01', {})
            if 'cellScopeFormat' in owner or 'ownedCellScope' in owner:
                if not verify_prepared_snapshot(cursor, int(run[5]))['verified']:
                    raise RuntimeExecutionError('M01_CELL_SCOPE_INTEGRITY_FAILED')
                for item in rows:
                    expected_scope = scope_for_row(m01_schema, input_snapshots[item['rowId']]['m01'])
                    if expected_scope != input_snapshots[item['rowId']].get('m01CellScope'):
                        raise RuntimeExecutionError('M01_CELL_SCOPE_INTEGRITY_FAILED')
                    item['m01CellScope'] = expected_scope
        from product_mvp.fields.automatic import effective_mode, VERSION as AUTOMATION_VERSION
        for column in input_columns:
            column['sourceAutomation'] = column['automation']
            column['automation'] = effective_mode(column['fieldName'], column['automation'],
                preserve=column['selection'] != 'yes' or column['immutable'])
            column['automationPolicyVersion'] = AUTOMATION_VERSION
        cursor.execute("SELECT capture.adapter_row_run_id, capture.payload, capture.capture_sha256 FROM runtime_pdf_fallbacks capture JOIN adapter_row_runs rr ON rr.id=capture.adapter_row_run_id WHERE rr.adapter_run_id=%s ORDER BY rr.id", (adapter_run_id,))
        captures = {f"runtime-row-{c[0]}": {"payload": c[1], "sha256": c[2]} for c in cursor.fetchall()}
        for item in rows:
            if item["rowId"] in captures:
                capture = captures[item["rowId"]]
                item["fallbackCapture"] = capture
                item["fallback"] = capture["payload"]["row"]["fallback"]
                item["assets"].extend(capture["payload"]["row"]["assets"])

        cursor.execute('''SELECT capture.adapter_row_run_id, capture.payload, capture.payload_sha256
            FROM runtime_accessories_collections capture JOIN adapter_row_runs rr ON rr.id=capture.adapter_row_run_id
            WHERE rr.adapter_run_id=%s ORDER BY rr.id''', (adapter_run_id,))
        from product_mvp.fields.accessories.runtime import attach_collection
        collections = {f'runtime-row-{c[0]}': {'payload': c[1], 'sha256': c[2]} for c in cursor.fetchall()}
        for item in rows:
            if item['rowId'] in collections:
                attach_collection(item, collections[item['rowId']])

        cursor.execute("SELECT source_row_number FROM product_rows WHERE input_snapshot_id=%s ORDER BY source_row_number", (int(run[5]),))
        snapshot_rows = [int(r[0]) for r in cursor.fetchall()]

    from product_mvp.fields.specification import build_specification_preview
    from product_mvp.fields.measurements.physical import build_measurement_preview
    from product_mvp.fields.measurements.projection import recorded_version
    projection = recorded_version(run[6] if len(run) > 6 else {})
    for item in rows:
        item["specificationPreview"] = build_specification_preview(item, project_id=str(run[0]))
        item["physicalMeasurements"] = build_measurement_preview(item, version=projection)
        item["unitOfMeasure"] = item["physicalMeasurements"]["unitOfMeasure"]
    exact_count = sum(item["identityStatus"] == "EXACT" for item in rows)
    failed_count = sum(item["rowRunStatus"] == "FAILED" for item in rows)
    asset_count = sum(len(item["assets"]) for item in rows)
    created_at = run[2]
    if isinstance(created_at, datetime):
        created_at = created_at.isoformat()
    return {
        "reportVersion": "merrill-runtime-review-v1",
        "runId": f"{run[0]}-runtime-{adapter_run_id}",
        "adapterRunId": adapter_run_id,
        "adapterRunStatus": str(run[1]),
        "variantScope": {"expectedRowIds": [r['rowId'] for r in rows],
                         "snapshotSourceRows": snapshot_rows,
                         "complete": snapshot_rows == [r['sourceRow'] for r in rows]},
        "projectId": str(run[0]),
        "createdAt": str(created_at),
        "status": "REVIEW",
        "gate": "SOURCE",
        "metrics": {
            "rowCount": len(rows),
            "exactCount": exact_count,
            "reviewCount": len(rows),
            "failedCount": failed_count,
            "assetCount": asset_count,
        },
        "context": {"version": str(run[3]), "sha256": str(run[4])},
        "inputSnapshotId": int(run[5]),
        "inputColumns": input_columns,
        "runtimeInputOnly": True,
        "benchmarkRead": False,
        "aiUsed": False,
        "assetsCaptured": asset_count > 0,
        "originalGoogleSheetModified": False,
        "rows": rows,
    }
