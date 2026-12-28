"""Derived absence of observed data, never an assertion that a product has none.

This pure projection grants no approval and is rebuilt at every boundary.
Unknown payloads, inputs and candidate structures deliberately fail closed.
"""
import re

from product_mvp.fields.automatic import conflict_fields, digest, vetoes, effective_fields

VERSION = 'OPTIONAL_ABSENCE_V1'
EXCLUDED = {'Part #', 'Keywords', 'Image', 'Images', 'Datasheets', 'Weight',
            'Length', 'Width', 'Height', 'Unit of Measure', 'Box Qty', 'Variants', 'Attributes'}
EMPTY_CAPTURE_ARRAYS = {'records', 'identities', 'inclusions', 'ownerships',
                        'seriesMemberships', 'fragments', 'sectionCoverage', 'contentAccounting'}
CAPTURE_KEYS = EMPTY_CAPTURE_ARRAYS | {'version', 'partNumber', 'profile', 'captureRole',
                                      'explicitRelationTable', 'issues', 'status'}


def empty_scalar(value):
    return value is None or isinstance(value, str) and value == ''


def metadata_capture(field, row, report):
    """Only the verified, known parser's metadata-only abstention is empty."""
    from product_mvp.fields.accessories.capture_contracts import VERSION as CAPTURE_VERSION, METHOD
    from product_mvp.fields.box_qty import _allowed_url
    value = field.get('value')
    if (field.get('method') != METHOD or field.get('claimScope') != 'EXACT_VARIANT'
            or field.get('claimStatus') != 'MISSING'
            or not re.fullmatch('[0-9a-f]{64}', str(field.get('sourceSha256') or ''))
            or not isinstance(value, dict)
            or set(value) - CAPTURE_KEYS or value.get('version') != CAPTURE_VERSION
            or value.get('partNumber') != row.get('partNumber')
            or value.get('profile') != 'EXPLICIT_TABLE_V1' or value.get('captureRole') != 'UNKNOWN'
            or value.get('status') != 'INCOMPLETE' or value.get('explicitRelationTable') is not False
            or value.get('issues') != ['NO_COMPLETE_EXACT_RELATION_TABLE']
            or any(value.get(k) != [] for k in EMPTY_CAPTURE_ARRAYS)
            or not _allowed_url(field.get('sourceUrl'), report.get('sourcePolicy'))):
        return False
    return any(check.get('verified') is True and check.get('fieldSha256') == digest(field)
               and check.get('capture') == value for check in row.get('accessoriesVerifiedCaptures', []))


def empty_collection(report, row, fields):
    if 'accessoriesCollection' not in row:
        return True
    collection = row['accessoriesCollection']
    if not isinstance(collection, dict) or set(collection) != {'payload', 'sha256'}:
        return False
    payload = collection.get('payload')
    if not isinstance(payload, dict) or collection.get('sha256') != digest(payload):
        return False
    allowed = {'scope', 'fields', 'seedUrl', 'version', 'manifest', 'seedSha256', 'sourcePolicy', 'inputSnapshotId'}
    from product_mvp.fields.accessories.runtime import _policy_material
    if (set(payload) - allowed or payload.get('fields') != fields
            or _policy_material(payload.get('sourcePolicy')) != _policy_material(report.get('sourcePolicy'))
            or payload.get('version') != 'ACCESSORIES_RUNTIME_V1'
            or payload.get('seedSha256') != row.get('sourceSha256')
            or payload.get('inputSnapshotId') != report.get('inputSnapshotId')):
        return False
    scope = payload.get('scope', {})
    expected = {'action': 'FILL_BLANK', 'row_id': row.get('rowId'), 'run_id': report.get('runId'),
                'selected': True, 'input_value': '', 'part_number': row.get('partNumber'),
                'context_sha256': report.get('context', {}).get('sha256'), 'identity_status': 'EXACT'}
    if scope != expected:
        return False
    manifest = payload.get('manifest', {})
    arrays = {'plans', 'trace', 'pdfAdmissions', 'renderCaptures', 'discoveryCaptures',
              'durableReuseTrace', 'recoveryResolutions', 'unusedDiscoveryHints'}
    known = arrays | {'bytes', 'policy', 'rounds', 'status', 'binding', 'pending', 'version', 'attempts',
                      'bindingSha256', 'idempotencyKey', 'manifestSha256', 'evidenceFingerprint'}
    pending = [{'reason': 'COMPLETE_PRIMARY_RELATION_CAPTURE_REQUIRED,NO_COMPLETE_EXACT_RELATION_TABLE',
                'obligation': 'CANONICAL_PROOF'}]
    return (isinstance(manifest, dict) and not set(manifest) - known
            and manifest.get('status') == 'INCOMPLETE' and manifest.get('attempts') == 0
            and manifest.get('rounds') == 0 and manifest.get('pending') == pending
            and all(manifest.get(k) == [] for k in arrays)
            and manifest.get('version') == 'ACCESSORIES_COLLECTION_V8'
            and manifest.get('evidenceFingerprint') == digest(fields)
            and manifest.get('binding', {}).get('scope') == expected
            and manifest.get('binding', {}).get('sourcePolicy') == payload.get('sourcePolicy')
            and manifest.get('binding', {}).get('seedSha256') == payload.get('seedSha256')
            and manifest.get('binding', {}).get('seedUrl') == payload.get('seedUrl')
            and manifest.get('bindingSha256') == digest(manifest.get('binding'))
            and manifest.get('manifestSha256') == digest({k: v for k, v in manifest.items() if k != 'manifestSha256'}))


def _typed_specification_blank(report, row, inputs):
    project = report.get('projectId')
    run_project, _, ordinal = str(report.get('runId', '')).rpartition('-runtime-')
    if (report.get('currentAuthority') is False or not project or run_project != project
            or not re.fullmatch('[1-9][0-9]*', ordinal)
            or len(inputs) != 1):
        return False
    cell = inputs[0]
    frozen = [c for c in row.get('inputVariantCells', [])
              if c.get('columnIndex') == cell['columnIndex']]
    return (frozen == inputs and 'value' in cell and cell['value'] is None
            and cell.get('valueType') == 'blank' and cell.get('formula') is None)


def _specification_review_pending(report, row):
    targets = report.get('reviewTargets', {})
    latest = report.get('latestDecisionIds', {})
    for question in report.get('reviewQueue', {}).get('questions', ()):
        key = question.get('targetKey')
        target = targets.get(key, {})
        note = question.get('agentReview', {})
        revision = target.get('revisionSha256', report.get('reviewRevision'))
        if (question.get('rowId') != row['rowId'] or target.get('rowId') != row['rowId']
                or question.get('label') != target.get('label') or not revision
                or question.get('expectedRevision') != revision
                or question.get('expectedDecisionId') != latest.get(key)
                or note.get('verdict') not in {'HOLD', 'REVIEW'}):
            continue
        if (target.get('label') == 'Specification'
                and target.get('kind') in {'FIELD', 'FINAL_FIELD', 'SOURCE_FACT', 'CORRECTION', 'PDF_CELL'}):
            return True
        if (target.get('kind') == 'SOURCE_FACT'
                and (target.get('fact') or {}).get('claimScope') == 'EXACT_VARIANT'
                and (note.get('reasonCode') == 'PASSES_DISAGREE_SOURCE_DETAIL_UNVERIFIED'
                     or target.get('label') not in {'Name', 'Description', 'Manuf Link'})):
            return True
        # An unresolved conflict in an exact-row PDF cannot prove absence.
        asset = target.get('value')
        if (target.get('kind') == 'ASSET' and isinstance(asset, dict)
                and asset.get('mimeType') == 'application/pdf'
                and note.get('reasonCode') in {'SOURCE_CONFLICT', 'CHECKER_SOURCE_CONFLICT'}):
            return True
    return False


def decisions(report, row, policies, *, input_cells=None, input_columns=None):
    """Return omitted optional fields only when every observed channel is empty."""
    try:
        return _decisions(report, row, policies, input_cells=input_cells, input_columns=input_columns)
    except (TypeError, ValueError, KeyError, AttributeError):
        return {}  # Malformed/unknown evidence is never proof of absence.


def _decisions(report, row, policies, *, input_cells=None, input_columns=None):
    from product_mvp.inputs.al30_scope import PROJECT, RUN

    blocked, stopped = vetoes(report, row)
    blocked.update(conflict_fields(report, row))
    raw = row.get('fields', [])
    if (report.get('automaticContextCurrent') is not True or stopped or row.get('status') == 'HOLD'
            or row.get('identityStatus') != 'EXACT' or row.get('rowRunStatus') != 'SUCCEEDED'
            or not re.fullmatch('[0-9a-f]{64}', str(row.get('sourceSha256') or ''))
            or any(f.get('claimStatus') == 'CONFLICT' for f in raw)):
        return {}
    columns = report.get('inputColumns') if input_columns is None else input_columns
    cells = row.get('inputVariantCells') if input_cells is None else input_cells
    if not isinstance(columns, list) or not isinstance(cells, list):
        return {}
    result = {}
    for name, policy in effective_fields(policies).items():
        al30_spec = name == 'Specification' and (report.get('projectId'), report.get('runId')) == (PROJECT, RUN)
        if (name in EXCLUDED or name.strip().casefold().startswith('attr:')
                or policy.get('requirement') != 'CONDITIONAL' or policy.get('automation') not in {'A', 'S'}
                or policy.get('immutableInput') or name in blocked):
            continue
        selected = [{k: c.get(k, False if k == 'immutable' else None)
                     for k in ('fieldName', 'columnIndex', 'rawHeader', 'selection', 'immutable')}
                    for c in columns if c.get('fieldName') == name]
        if not selected or any(c.get('selection') != 'yes' or c.get('immutable') for c in selected):
            continue
        if (any(type(c.get('columnIndex')) is not int or c['columnIndex'] < 1
                or not isinstance(c.get('rawHeader'), str) for c in selected)
                or len({c['columnIndex'] for c in selected}) != len(selected)):
            continue
        matched = [[c for c in cells if c.get('columnIndex') == col.get('columnIndex')
                    and c.get('rawHeader') == col.get('rawHeader')] for col in selected]
        if any(len(group) != 1 for group in matched):
            continue
        inputs = [group[0] for group in matched]
        typed_spec = (name == 'Specification' and not al30_spec
                      and any(c.get('value') is None for c in inputs))
        if typed_spec:
            if not _typed_specification_blank(report, row, inputs):
                continue
        elif any((c.get('value') != '' and not (
                    al30_spec and c.get('value') is None and c.get('valueType') == 'blank'))
               or c.get('valueType') not in (None, 'blank')
               or c.get('formula') is not None for c in inputs):
            continue
        # Reject positional aliases with missing/changed headers or duplicates.
        if any(sum(c.get('columnIndex') == col.get('columnIndex') for c in cells) != 1 for col in selected):
            continue
        direct = [f for f in raw if f.get('name') == name]
        if typed_spec and (direct or _specification_review_pending(report, row)):
            continue
        diagnostics = []
        if name == 'Accessories':
            if 'inputAccessories' in row and (len(inputs) != 1 or row['inputAccessories'] != inputs[0]):
                continue
            if any(not empty_scalar(f.get('value')) and not metadata_capture(f, row, report) for f in direct):
                continue
            captures = [f for f in direct if not empty_scalar(f.get('value'))]
            if not empty_collection(report, row, direct):
                continue
            if captures:
                diagnostics.append('NO_COMPLETE_EXACT_RELATION_TABLE')
            # A stale extra verification ledger is not an empty capture.
            if len(row.get('accessoriesVerifiedCaptures', [])) != len(captures):
                continue
        elif any(not empty_scalar(f.get('value')) for f in direct):
            continue
        fallback = row.get('fallbackResolution', {})
        observed = [*fallback.get('approvedClaims', []), *fallback.get('approvedMeasurements', [])]
        if any(f.get('name') == name and not empty_scalar(f.get('value')) for f in observed):
            continue
        # Include pending corrections and retained fallback candidates, regardless
        # of whether an operator has approved their suggested values.
        relevant = [t for t in report.get('reviewTargets', {}).values()
                    if t.get('rowId') == row.get('rowId') and t.get('label') == name
                    and t.get('kind') in {'CORRECTION', 'SOURCE_FACT', 'PDF_CELL'}]
        if any(not empty_scalar(t.get('value')) for t in relevant):
            continue
        fallback_cells = row.get('fallback', {}).get('scopedTableRow', {}).get('candidateCells', [])
        if any((c.get('fieldName') == name or c.get('header') in {name, *[x['rawHeader'] for x in selected]})
               and not empty_scalar(c.get('value')) for c in fallback_cells):
            continue
        veto = any(t.get('rowId') in (None, row.get('rowId'))
                   and (t.get('label') == name or t.get('kind') in {'RUN', 'ROW', 'IDENTITY', 'PDF_SOURCE'})
                   and report.get('currentDecisions', {}).get(k, {}).get('action') in {'STOP', 'REJECT', 'CORRECT', 'FAMILY_ONLY'}
                   for k, t in report.get('reviewTargets', {}).items())
        if veto:
            continue
        semantic = {k: row.get(k) for k in ('rowId', 'partNumber', 'identityStatus', 'sourceSha256',
                    'rowRunStatus', 'status', 'fields', 'fallback', 'fallbackResolution',
                    'accessoriesVerifiedCaptures', 'accessoriesCollection')}
        proof = {'method': 'OPTIONAL_NO_DATA', 'policyVersion': VERSION, 'requirement': 'CONDITIONAL',
                 'inputCellHashes': [digest(c) for c in inputs],
                 'evidenceContextSha256': digest({'row': semantic, 'context': report.get('context'),
                     'sourcePolicy': report.get('sourcePolicy'),
                     'policy': {k: policy.get(k, False if k == 'immutableInput' else None)
                                for k in ('requirement', 'automation', 'immutableInput')}, 'columns': selected,
                     'observed': [{k: t.get(k) for k in ('kind', 'label', 'value', 'fact', 'proof', 'parentDecisionId')}
                                  for t in relevant]}), 'diagnosticReasons': diagnostics}
        reason = 'NO_VERIFIED_ATOMIC_FACTS' if al30_spec else 'OPTIONAL_NO_OBSERVED_DATA'
        if al30_spec:
            proof['reasonCode'] = reason
        result[name] = {'status': 'OMITTED', 'value': '', 'reason': reason,
                        'requiresOperatorApproval': False, 'proof': proof, 'proofSha256': digest(proof)}
    return result
