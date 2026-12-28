"""Recomputable positional Variants proof, built at the trusted read boundary.

No decision writes or network. prepare_inputs is called by the store with the
current signed context and DB report, never with a client-provided group. Pure
consumers recheck the complete input binding; server reads reparse source bytes.
"""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re

from product_mvp.adapter_contract import SourceDocument
from product_mvp.fields.box_qty import _allowed_url
from product_mvp.fields.variants.facts import build_variant_facts, digest, verify_document
from product_mvp.fields.variants.groups import resolve_variant_groups
from product_mvp.fields.variants.policy import VariantPolicy, column_identity

VERSION = 'VARIANT_HANDOFF_V3'
ARCHIVE_STORES = frozenset({'raw/merrill-runtime', 'media/merrill-runtime'})
ROW_INPUTS = ('rowId', 'sourceRow', 'partNumber', 'identityStatus', 'rowRunStatus',
              'sourceSha256', 'fields', 'assets', 'errorCode', 'inputVariantCells')
REPORT_INPUTS = ('projectId', 'runId', 'inputSnapshotId', 'context', 'inputColumns',
                 'runtimeInputOnly', 'benchmarkRead', 'adapterRunStatus', 'variantScope',
                 'evidenceStateSha256', 'sourcePolicy', 'variantsPolicy')


def input_binding(report):
    return digest({**{k: report.get(k) for k in REPORT_INPUTS},
                   'version': VERSION,
                   'rows': [{k: r.get(k) for k in ROW_INPUTS} for r in report.get('rows', [])]})


def _read(path, root, limit):
    if (not path.resolve().is_relative_to(root) or path.stat().st_size > limit
            or any(p.is_symlink() for p in (path, *path.parents) if p != root.parent)):
        raise ValueError('UNSAFE_VARIANT_ARCHIVE')
    return path.read_bytes()


def documents_for(row, source_policy, storage_root):
    """Load only DB-referenced, hash-pinned official HTML/PDF; never scan archives."""
    root = Path(storage_root).resolve()
    result, seen = [], set()
    for field in row.get('fields', []):
        capture = field.get('sourceCapture') or {}
        mime = str(capture.get('mimeType', '')).lower().split(';', 1)[0].strip()
        if mime not in {'text/html', 'application/pdf'}:
            continue
        ref = capture.get('archiveManifest', '')
        url, sha = field.get('sourceUrl'), field.get('sourceSha256')
        if (not isinstance(ref, str) or not re.fullmatch(r'captures/[0-9a-f]{2}/[0-9a-f]{64}\.json', ref)
                or not isinstance(sha, str) or not re.fullmatch('[0-9a-f]{64}', sha)
                or not _allowed_url(url, source_policy) or capture.get('sourceTier') != 'OFFICIAL'
                or capture.get('httpStatus') != 200 or capture.get('sourceUrl') != url):
            raise ValueError('VARIANT_CAPTURE_SCOPE_INVALID')
        # SQL jsonb_build_object emits null for legacy snapshots lacking this
        # metadata key, so absent and null both use the bounded legacy path.
        store = capture.get('archiveStore')
        if store is not None:
            if not isinstance(store, str) or store not in ARCHIVE_STORES:
                raise ValueError('VARIANT_ARCHIVE_STORE_INVALID')
            if mime == 'text/html' and store != 'raw/merrill-runtime':
                raise ValueError('VARIANT_ARCHIVE_STORE_MIME_INVALID')
        else:
            # Old snapshots contain only a relative manifest. Locate that exact
            # hash-pinned reference in the two known runtime stores, not by a
            # directory scan or by trusting an arbitrary path from metadata.
            stores = ('raw/merrill-runtime',) if mime == 'text/html' else tuple(sorted(ARCHIVE_STORES))
            matches = [name for name in stores if (root / name / ref).exists()]
            if len(matches) != 1:
                raise ValueError('VARIANT_LEGACY_ARCHIVE_REFERENCE_NOT_UNIQUE')
            store = matches[0]
        archive = root / store
        key = (store, ref, url, sha, mime)
        # Validate every reference's scope before deduplicating equivalent ones.
        if key in seen:
            continue
        manifest_path = archive / ref
        body = _read(manifest_path, root, 65536)
        manifest = json.loads(body)
        expected_blob = f'blobs/{sha[:2]}/{sha}.bin'
        if (not isinstance(manifest, dict)
                or hashlib.sha256(body).hexdigest() != manifest_path.stem
                or manifest.get('source_sha256') != sha or manifest.get('final_url') != url
                or manifest.get('blob_path') != expected_blob):
            raise ValueError('VARIANT_MANIFEST_CHANGED')
        raw = _read(archive / expected_blob, root, 8 * 1024 * 1024)
        if manifest.get('size_bytes') != len(raw):
            raise ValueError('VARIANT_SOURCE_SIZE_CHANGED')
        if str(manifest.get('content_type', '')).lower().split(';', 1)[0].strip() != mime:
            raise ValueError('VARIANT_SOURCE_MIME_CHANGED')
        doc = SourceDocument.from_bytes(requested_url=manifest['requested_url'], final_url=url,
            status_code=manifest['status_code'], content_type=manifest['content_type'],
            body=raw, fetched_at=manifest['fetched_at'])
        if doc.sha256 != sha:
            raise ValueError('VARIANT_SOURCE_BYTES_CHANGED')
        verify_document(doc)
        if not _allowed_url(doc.requested_url, source_policy):
            raise ValueError('VARIANT_REQUEST_URL_NOT_ALLOWED')
        seen.add(key)
        result.append(doc)
    return result


def export_decisions(report, contract, inputs, final):
    """Atomic group gate shared by local planning; never trim omitted members."""
    from product_mvp.operator.source_review import binding
    issues = []
    if contract.get('variantsPolicy') != report.get('variantsPolicy'):
        return {}, ['VARIANT_POLICY_CHANGED']
    policy = report.get('variantsPolicy')
    if not policy or policy.get('mode') != 'FILL_BLANK':
        return {}, []
    resolution = resolve_current(report, context_current=bool(report.get('automaticContextCurrent')))
    if resolution['status'] not in {'PROPOSED_GROUPS', 'NO_GROUP'}:
        return {}, ['VARIANT_GROUP_UNRESOLVED:' + resolution['reason']]
    for row in report.get('rows', []):
        cells = inputs.get(row['rowId'], {}).get('inputSnapshot', {}).get('cells')
        if cells != row.get('inputVariantCells'):
            issues.append('VARIANT_TARGET_INPUT_CHANGED')
    decisions = resolution['fields']
    expected = {(rid, cid): d for rid, fields in decisions.items() for cid, d in fields.items()}
    if expected and (not final or final.get('sourceBinding') != binding(report)
                     or final.get('proposalSourceBinding') != binding(report)
                     or final.get('sourceCurrent') is not True):
        return {}, [*issues, 'VARIANT_FINAL_REVIEW_REQUIRED']
    actual = {}
    for row in (final or {}).get('rows', []):
        for field in row.get('fields', []):
            if field.get('columnId') is None:
                continue
            key = (row['rowId'], field['columnId'])
            if key in actual:
                issues.append('DUPLICATE_POSITIONAL_FINAL_FIELD')
            actual[key] = field
    if set(actual) != set(expected):
        issues.append('VARIANT_FINAL_GROUP_MEMBERS_CHANGED')
    for key, d in expected.items():
        f = actual.get(key, {})
        if (f.get('value') != d['value'] or not f.get('automaticAccepted') or not f.get('finalEligible')
                or f.get('columnIndex') != d['columnIndex'] or f.get('rawHeader') != d['rawHeader']
                or f.get('finalProof') != {**d['proof'], 'sourceBinding': binding(report)}):
            issues.append('VARIANT_FINAL_PROOF_CHANGED')
    members = {rid for g in resolution['groups'] if g.get('status') == 'PROPOSED_GROUP' for rid in g['memberRowIds']}
    for key, event in (final or {}).get('currentDecisions', {}).items():
        target = final.get('reviewTargets', {}).get(key, {})
        if event.get('action') in {'REJECT', 'STOP', 'CORRECT', 'FAMILY_ONLY'} and target.get('rowId') in (None, *members):
            issues.append('VARIANT_FINAL_GROUP_VETO')
    return ({} if issues else decisions), sorted(set(issues))


def prepare_inputs(report, policy, storage_root):
    """Replace cached client/disk projections using current trusted inputs."""
    report = deepcopy(report)
    for key in ('variantInputs', 'variantResolution', 'variantsPolicy'):
        report.pop(key, None)
    for row in report.get('rows', []):
        row.pop('variantFields', None)
    if policy is None:
        return report
    policy = VariantPolicy.model_validate(policy.model_dump(by_alias=True))
    report['variantsPolicy'] = policy.model_dump(by_alias=True, mode='json')
    inputs = {'version': VERSION, 'facts': [], 'issues': [], 'inputBinding': input_binding(report)}
    for row in report.get('rows', []):
        try:
            facts = build_variant_facts(report, row['rowId'], mappings=policy.attributes,
                documents=documents_for(row, report.get('sourcePolicy'), storage_root))
            inputs['facts'].append(facts)
        except (ValueError, OSError, KeyError, TypeError):
            inputs['issues'].append({'rowId': row.get('rowId'), 'reason': 'SOURCE_FACTS_UNVERIFIED'})
    report['variantInputs'] = inputs
    return report


def resolve_current(report, *, context_current):
    """Recompute groups once for the complete scope. Cached decisions are ignored."""
    result = {'version': VERSION, 'status': 'REVIEW', 'reason': 'VARIANT_POLICY_ABSENT',
              'groups': [], 'fields': {}, 'readyForExport': False}
    raw_policy = report.get('variantsPolicy')
    if raw_policy is None:
        return result
    if report.get('status') == 'HOLD' or any(r.get('status') == 'HOLD' for r in report.get('rows', [])):
        result.update(status='HOLD', reason='UNRESOLVED_RUNTIME_HOLD')
        return result
    try:
        policy = VariantPolicy.model_validate(raw_policy)
        columns = report.get('inputColumns', [])
        if [c['columnIndex'] for c in columns] != list(range(1, len(columns) + 1)):
            raise ValueError('POSITIONAL_SCHEMA_INVALID')
        headers = [c['rawHeader'] for c in columns]
        policy.validate_headers(headers, str(report['inputSnapshotId']))
        inputs = report.get('variantInputs') or {}
        if not context_current:
            raise ValueError('STALE_CONTEXT')
        if inputs.get('version') != VERSION or inputs.get('inputBinding') != input_binding(report):
            raise ValueError('VARIANT_INPUT_BINDING_CHANGED')
        if inputs.get('issues'):
            raise ValueError('SOURCE_FACTS_UNVERIFIED')
        rows = report.get('rows', [])
        scope = report.get('variantScope') or {}
        complete = (scope.get('complete') is True
                    and scope.get('snapshotIntegrityVerified') is True
                    and report.get('adapterRunStatus') in {'SUCCEEDED', 'WAITING_FOR_APPROVAL'}
                    and all(r.get('rowRunStatus') == 'SUCCEEDED' for r in rows))
        proposal = resolve_variant_groups(inputs.get('facts', []), project_id=report['projectId'],
            run_id=report['runId'], snapshot_id=report['inputSnapshotId'],
            expected_row_ids=scope.get('expectedRowIds', []), scope_complete=complete,
            policy=policy, headers=headers,
            input_cells={r['rowId']: r.get('inputVariantCells', []) for r in rows})
        if {r['rowId'] for r in rows} != set(scope.get('expectedRowIds', [])):
            raise ValueError('SCOPE_MEMBERS_CHANGED')
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        result['reason'] = str(exc) or 'INVALID_VARIANT_INPUTS'
        return result
    result.update(status=proposal['status'], reason='RECOMPUTED_GROUP_PROOF', groups=proposal['groups'],
                  issues=proposal['issues'], proposalFingerprint=proposal['fingerprint'])
    # The source review revision and all current decisions participate in proof.
    # Any veto within a group invalidates the whole group, never just its anchor.
    reviews = report.get('currentDecisions', {})
    targets = report.get('reviewTargets', {})
    for group in result['groups']:
        if group['status'] != 'PROPOSED_GROUP':
            continue
        members = group['memberRowIds']
        veto = any(e.get('action') in {'REJECT', 'STOP', 'CORRECT', 'FAMILY_ONLY'}
                   and targets.get(k, {}).get('rowId') in (None, *members)
                   for k, e in reviews.items())
        if veto:
            group.update(status='HOLD', reason='OPERATOR_GROUP_VETO', patches=[])
            result['status'] = 'HOLD'
            continue
        proof = {'method': 'AUTOMATIC_VARIANT_GROUP', 'version': VERSION,
                 'inputBinding': input_binding(report), 'groupFingerprint': group['fingerprint'],
                 'scopeFingerprint': proposal['scopeFingerprint'], 'memberRowIds': members,
                 'axes': group['axes'], 'reviewRevision': report.get('reviewRevision'),
                 'decisionDigest': digest(reviews)}
        proof['sha256'] = digest(proof)
        group['automaticProof'] = proof
        for patch in group['patches']:
            rid, position, header = patch['rowId'], patch['columnIndex'], patch['rawHeader']
            cid = column_identity(str(report['inputSnapshotId']), position, header)
            result['fields'].setdefault(rid, {})[cid] = {
                'status': 'ACCEPTED', 'columnId': cid, 'columnIndex': position, 'rawHeader': header,
                'value': patch['value'], 'expectedInputSha256': patch['expectedInputSha256'],
                'proof': {**proof, 'columnId': cid, 'rowId': rid}, 'reason': 'EVIDENCE_BOUND_GROUP'}
    return result
