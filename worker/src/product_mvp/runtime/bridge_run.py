"""Offline M01/M02 bridge with a connection-owned exact runtime entrypoint.

bridge_prepared_task resolves current stored authority and creates an isolated
bridge runtime. run_package_bridge consumes one already leased exact row. Both
preserve existing review gates; neither acquires sources, approves facts or calls
AI. Extraction and immutable source binding share the caller's transaction.
"""
from __future__ import annotations

import argparse
import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path

import psycopg

from product_mvp.adapter_contract import ExtractionStatus, part_numbers_match
from product_mvp.collection.bridge_bindings import BridgeBindingError, BridgePartMismatch, record_binding, validate_binding
from product_mvp.collection.contracts import digest
from product_mvp.collection.extraction_bridge import package_to_extraction
from product_mvp.fields.measurements.physical import build_measurement_preview
from product_mvp.fields.specification import build_specification_preview
from product_mvp.fields.text.preparation import build_prepared_texts
from product_mvp.runtime.contracts import RuntimePersistenceError
from product_mvp.runtime.persistence import persist_exact_extraction

SLICE_FIELDS = ('Manuf Link', 'Image', 'Images', 'Datasheets', 'Specification',
    'Name', 'Description', 'Unit of Measure', 'Weight', 'Length', 'Width', 'Height')

ORCHESTRATOR = 'm02-bridge-v1'
ADAPTER_VERSION = 'm02-html-bridge-v1'


@dataclass(frozen=True, slots=True)
class BridgeRunSummary:
    project_id: str
    prepared_task_id: str
    adapter_run_id: int
    input_snapshot_id: int
    adapter_run_status: str
    idempotent_replay: bool
    rows: tuple[dict, ...]
    ai_used: bool = False
    network_requests_made: bool = False
    original_google_sheet_modified: bool = False


def _bridge_extraction_output(persisted, source_capture_output=None):
    """Retain existing bridge fields and the actual post-alias capture count.

    Missing SOURCE_CAPTURE remains missing, including historical/context-only
    jobs. Literal/observed/alias counts are separate SOURCE_CAPTURE inventory.
    """
    result = {'evidenceCount':len(persisted.evidence_ids), 'aiUsed':False, 'bindingRecorded':True}
    if source_capture_output is not None:
        result['assetCandidateCount'] = source_capture_output['candidateCount']
    return result


def _discovery_outcome(plan, row_id):
    state = plan.get('productDiscovery', {}).get(row_id, {})
    outcome = state.get('outcome')
    if (state.get('format') != 'M02_PRODUCT_DISCOVERY_V1'
            or outcome not in {'FOUND', 'RUNNING', 'INCOMPLETE', 'NOT_FOUND_WITHOUT_FALLBACK'}):
        return 'INCOMPLETE'
    if outcome == 'FOUND':
        selected = state.get('selected')
        if not isinstance(selected, dict):
            return 'INCOMPLETE'
        accepted = [(stage.get('stage'),candidate) for stage in state.get('stages', [])
            for candidate in stage.get('candidates', []) if candidate.get('decision') == 'ACCEPTED']
        if (len(accepted) != 1 or selected != {'stage': accepted[0][0],
                'url': accepted[0][1].get('url'), 'addressRef': accepted[0][1].get('addressRef')}):
            return 'INCOMPLETE'
    return outcome


def _verify_production_input_binding(connection, project_id, request, expected, source_policy):
    """Prove the protected production projection against independent frozen M01.

    Private payloads are integrity/equality evidence only. Do not hydrate their
    values into the projected request used by publication or row fingerprints.
    Existing producer-read ACL/retention/currentness checks still run afterwards.
    """
    from product_mvp.collection.private_inputs import build_private_inputs
    from product_mvp.collection.search.profile_installation import frozen_snapshot, is_profile
    search_args = {}
    if is_profile(expected.get('collectionPolicyRef')) or is_profile(request.get('collectionPolicyRef')):
        if request.get('collectionPolicyRef') != expected.get('collectionPolicyRef'):
            raise ValueError('BRIDGE_COLLECTION_INPUT_BINDING_MISMATCH')
        # This read independently verifies the immutable SQL request and exact
        # installed revision/SHA; neither caller profile data nor private input
        # assertions can supply a registry to the frozen bridge reconstruction.
        passports, profile_ref = frozen_snapshot(connection, project_id, request,
            source_policy.get('officialDomains', []))
        from product_mvp.collection.catalog_profile import read_profile as read_catalog_profile
        search_args = {'search_passports': passports, 'search_profile_ref': profile_ref,
            'catalog_feeds': read_catalog_profile(connection, project_id, profile_ref,
                source_policy.get('officialDomains', []))}
    private = build_private_inputs(expected, source_policy, **search_args)
    ref = {'kind':'M02_PRIVATE_INPUTS','projectId':project_id,'requestId':request['requestId'],
        'requestVersion':request['requestVersion'],'sha256':digest(private)}
    if request.get('privateInputRef') != ref:
        raise ValueError('BRIDGE_COLLECTION_INPUT_BINDING_MISMATCH')
    saved = connection.execute('''SELECT body,body_sha256 FROM m02_http_private_inputs
        WHERE project_id=%s AND request_id=%s AND request_version=%s''',
        (project_id,request['requestId'],request['requestVersion'])).fetchone()
    if (not saved or saved[1] != ref['sha256'] or digest(saved[0]) != saved[1] or saved[0] != private):
        raise ValueError('BRIDGE_COLLECTION_INPUT_BINDING_MISMATCH')

    def reference(path,value):
        return {'privateInputRef':ref,'path':path,'sha256':digest(value)}

    bindings = {key:reference(['inputBindings',key],value) for key,value in expected['inputBindings'].items()}
    rows = [{**row,**{key:reference(['rows',row['rowId'],key],row[key])
        for key in ('cellRefs','protectedValues')}} for row in expected['rows']]
    if (request.get('preparedTaskRef') != expected['preparedTaskRef']
            or request.get('inputBindings') != bindings or request.get('rows') != rows
            or request.get('sourcePolicy') != reference(['sourcePolicy'],source_policy)):
        raise ValueError('BRIDGE_COLLECTION_INPUT_BINDING_MISMATCH')


def _load_bridge_source(connection, project_id, prepared_task_id, blob_store, *, retained_read=None):
    """Verify current durable owners and sources without claiming a package.

    Keep the strict loader and poller on the same restore -> M01 -> M02 lock
    order, producer-read authority, capture validation and integrity fences.
    """
    from product_mvp.collection.admission import build_request
    from product_mvp.collection.package_store import PostgresPackageStore
    from product_mvp.collection.production_store import ProductionCollectionStore
    from product_mvp.collection.validation import validate_prepared

    collection = ProductionCollectionStore('')
    locked = collection._lock(connection, project_id)
    guard, producer, authority, head, now = locked
    resolved = collection.producer.resolve(connection, project_id, prepared_task_id, guard, producer)
    resolved['head'] = producer
    if validate_prepared(project_id, resolved):
        raise ValueError('BRIDGE_FROZEN_M01_BINDING_MISMATCH')
    if not head['requestId']:
        raise ValueError('BRIDGE_EXACT_COLLECTION_REQUEST_REQUIRED')
    request = collection._request(connection, project_id, head['requestId'], head['requestVersion'])
    if (request.get('projectId') != project_id or request.get('requestId') != head['requestId']
            or type(request.get('requestVersion')) is not int or request['requestVersion'] != head['requestVersion']):
        raise ValueError('BRIDGE_COLLECTION_INPUT_BINDING_MISMATCH')
    expected, _ = build_request(project_id, resolved, authority, now)
    _verify_production_input_binding(connection,project_id,request,expected,resolved['task']['manifest']['sourcePolicy'])
    scope_by_id = {r['rowId']: r for r in resolved['task']['rows']}
    if any(scope_by_id.get(r['rowId'], {}).get('operations', {}).get(op, {}).get('admissible') is not True
            for r in request['rows'] for op in ('identity', 'collection', 'facts', 'projection')):
        raise ValueError('BRIDGE_M01_OPERATION_SCOPE_CHANGED')
    publisher = PostgresPackageStore(collection, blob_store)
    snapshot = publisher._snapshot(connection, project_id, request['requestId'],
        request['requestVersion'], locked, purpose='PRODUCER_READ',
        **({'retained_read': retained_read} if retained_read is not None else {}))
    return resolved, request, snapshot, publisher


def _load_bridge_input(connection, project_id, prepared_task_id, blob_store, *, retained_read=None):
    """Resolve current stored owners under restore -> M01 -> M02 lock order."""
    from product_mvp.collection.integrity import require_no_blob_integrity_fence
    from product_mvp.collection.packages import blob_references

    resolved, request, snapshot, publisher = _load_bridge_source(
        connection, project_id, prepared_task_id, blob_store,
        **({'retained_read': retained_read} if retained_read is not None else {}))
    retained = publisher._head(connection, project_id, request['requestId'], request['requestVersion'])
    package = retained[2] if retained else None
    if package:
        content = package['content']
        if (content.get('sourceBindingSha256') != snapshot['semanticHash']
                or content.get('preparedTaskRef') != request['preparedTaskRef']
                or content.get('inputBindingsRef', {}).get('sha256') != digest(request['inputBindings'])
                or content.get('requestRef') != {k: request[k] for k in ('requestId', 'requestVersion', 'fingerprint')}):
            raise ValueError('BRIDGE_PUBLISHED_PACKAGE_NOT_CURRENT')
        require_no_blob_integrity_fence(connection, project_id, blob_references(content))
    return resolved, request, snapshot, package


def _row_result(*, row_id, outcome, status, reason, request, package, identity_status='REVIEW'):
    return {'format': 'M02_BRIDGE_ROW_RESULT_V1', 'rowId': row_id, 'outcome': outcome,
        'status': status, 'reasonCode': reason, 'identityStatus': identity_status,
        'packageRef': {k: package[k] for k in ('packageId', 'revision', 'fingerprint')} if package else None,
        'preparedTaskRef': request['preparedTaskRef'], 'inputBindingsRef': {'sha256': digest(request['inputBindings'])},
        'readyForExport': False, 'aiUsed': False}


def _row_access_domain(snapshot, package, row_id):
    rows = [r for r in package['content']['rows'] if r['rowId'] == row_id]
    if len(rows) != 1:
        raise ValueError('BRIDGE_EXACT_PACKAGE_ROW_REQUIRED')
    capture_ids = {m['captureId'] for m in package['content']['materials']
        if m['captureId'] in rows[0]['captureIds'] and m.get('materialClass') == 'HTML' and m.get('extraction')}
    if not capture_ids:
        return None  # no eligible bytes are opened; bridge returns a non-exact HOLD
    captures = [c for c in snapshot['captures'] if c['captureId'] in capture_ids]
    domains = {c['accessDomain'] for c in captures}
    if {c['captureId'] for c in captures} != capture_ids or len(domains) != 1:
        raise ValueError('BRIDGE_EXACT_ACCESS_DOMAIN_REQUIRED')
    return domains.pop()


def _catalog_primary_binding(snapshot, package, row_id, selected):
    """Close a late/cross-stage selection over server admission and own M01 row.

    Called only after the original physical-row/stage predicate did not match.
    The caller has loaded the current canonical producer/package snapshot.
    A JSON marker alone is insufficient: require its immutable admission receipt,
    plan revision, paid binding and exact retained capture identity as well.
    """
    from product_mvp.collection.discovery import PRODUCT_STAGES
    if selected.get('stage') != 'CATALOG':
        return None
    plan = snapshot['plans'][-1]
    request = snapshot.get('request', {})
    rows = [row for row in request.get('rows', []) if row.get('rowId') == row_id]
    public_rows = [row for row in package['content']['rows'] if row.get('rowId') == row_id]
    state = plan.get('productDiscovery', {}).get(row_id, {})
    stages = state.get('stages', [])
    if (len(rows) != 1 or len(public_rows) != 1 or public_rows[0].get('partText') != rows[0].get('partText')
            or not isinstance(rows[0].get('partText'), str)
            or package['content'].get('requestRef') != {key: request.get(key) for key in ('requestId','requestVersion','fingerprint')}
            or request.get('projectId') != package.get('projectId')
            or _discovery_outcome(plan, row_id) != 'FOUND' or state.get('selected') != selected
            or tuple(item.get('stage') for item in stages) != PRODUCT_STAGES
            or stages[0].get('status') not in {'COMPLETED','SKIPPED'} or stages[1].get('status') != 'COMPLETED'
            or any(item.get('status') != 'SKIPPED' or item.get('reason') != 'EARLIER_STAGE_ACCEPTED' for item in stages[2:])):
        return None

    def admitted(work, version):
        charge = work.get('logicalChargeKey')
        return (charge and charge in version.get('chargedKeysByRow', {}).get(row_id, [])
            and any(binding.get('workId') == work['workId'] and binding.get('rowId') == row_id for binding in snapshot.get('bindings', []))
            and work['workId'] in public_rows[0].get('workIds', [])
            and any(value.get('workRef', {}).get('workId') == work['workId'] and row_id in value.get('rowIds', [])
                and value.get('logicalChargeKey') == charge for value in version.get('bindingsByProposalId', {}).values()))

    matches = []
    for work in plan['work']:
        if work.get('stage') != 'HTML' or work.get('materialClass') != 'HTML' or work.get('addressRef') != selected.get('addressRef'):
            continue
        if (work.get('productDiscoveryStage') == 'CATALOG' and work.get('productCandidate') is True
                and not work.get('genericAcquisition') and admitted(work, plan)):
            matches.append((work, None))
            continue
        for marker_id, marker in plan.get('catalogReconsumptionsById', {}).items():
            if not isinstance(marker, dict) or not isinstance(marker.get('decision'), dict) or not isinstance(marker.get('consumptionRef'), dict):
                continue
            identity = {'requestFingerprint': request['fingerprint'], 'rowId': row_id, 'stage': 'CATALOG',
                'partSha256': digest(rows[0]['partText']), 'workId': work['workId'], 'captureRef': marker.get('captureRef')}
            decision = marker.get('decision', {})
            reference = marker.get('consumptionRef', {})
            if (not isinstance(marker.get('captureRef'), dict) or set(marker['captureRef']) != {'captureId','sha256'}
                    or set(decision) != {'url','addressRef','decision','reason'}
                    or marker_id != digest(identity) or marker.get('replayId') != marker_id
                    or any(marker.get(key) != value for key, value in identity.items())
                    or marker.get('addressSha256') != work['addressRef'].get('exactSha256')
                    or decision.get('decision') != 'ACCEPTED' or not str(decision.get('reason','')).startswith('EXACT_PART_')
                    or {key: decision.get(key) for key in ('url','addressRef')} != {key: selected.get(key) for key in ('url','addressRef')}
                    or decision not in stages[1].get('candidates', [])):
                continue
            versions = [version for version in snapshot['plans'] if version.get('planRevision') == reference.get('planRevision')
                and version.get('catalogReconsumptionsById', {}).get(marker_id) == marker]
            receipts = [record for record in snapshot.get('discovery', {}).get('consumptions', [])
                if record.get('identity') == reference.get('captureId') and record.get('captureId') == reference.get('captureId')
                and isinstance(record.get('body'), dict) and digest(record['body']) == record.get('sha256')]
            if len(versions) != 1 or len(receipts) != 1 or not admitted(work, versions[0]):
                continue
            receipt = receipts[0]['body']
            no_expansion = receipt.get('format') == 'M02_DISCOVERY_NO_EXPANSION_V1'
            from product_mvp.collection.discovery_input import VERSION as INPUT_VERSION, receipt_input_format, DiscoveryInputError
            try:
                receipt_input_format(receipt)
                from product_mvp.collection.link_admission import validate_receipt as validate_html_admission
                validate_html_admission(receipt,row_ids={r['rowId'] for r in request['rows']})
            except (DiscoveryInputError,ValueError):
                continue
            if (receipt.get('inputFormat', INPUT_VERSION) != INPUT_VERSION
                    or receipt.get('format') != ('M02_DISCOVERY_NO_EXPANSION_V1' if no_expansion else 'M02_DISCOVERY_CONSUMPTION_V1')
                    or receipt.get('captureId') != reference.get('captureId')
                    or receipt.get('inputDigest') != reference.get('inputDigest') or receipt.get('planRevision') != reference.get('planRevision')):
                continue
            disposition = receipt
            if no_expansion:
                # This receipt belongs to the stage-transition trigger, not to
                # the separately verified extracted HTML selected by the replay.
                from product_mvp.collection.contracts import CollectionError
                from product_mvp.collection.packages import no_expansion_continuation
                bases = [version for version in snapshot['plans']
                    if version.get('planRevision') == versions[0]['planRevision']-1]
                triggers = [capture for capture in snapshot['captures']
                    if capture.get('captureId') == receipt['captureId']
                    and capture.get('workId') == receipts[0].get('workId')]
                trigger_work = [item['body'] for item in snapshot['work']
                    if triggers and item['workId'] == triggers[0]['workId']]
                if len(bases) != 1 or len(triggers) != 1 or len(trigger_work) != 1:
                    continue
                try:
                    disposition = no_expansion_continuation(request, trigger_work[0], triggers[0]['body'],
                        receipt, bases[0], versions[0], receipts[0]['sha256'])
                except CollectionError:
                    continue
            bindings = versions[0].get('bindingsByProposalId', {})
            proposals = disposition.get('proposals', []) + disposition.get('bindingProposals', [])
            if not any(row_id in proposal.get('rowIds', []) and proposal.get('logicalChargeKey') == work['logicalChargeKey']
                    and (bindings.get(proposal.get('proposalId'), {}).get('workRef', {}).get('workId') == work['workId']
                         or proposal.get('targetProposalRef', {}).get('workId') == work['workId']) for proposal in proposals):
                continue
            matches.append((work, marker['captureRef']))
    return matches[0] if len(matches) == 1 else None


def _selected_primary_capture(snapshot, package, row_id, selected):
    """Bind discovery's original address to verified work and retained bytes.

    Redirects keep the original work identity. A validated prior representation
    enters only through the current work's retained, network-validated use.
    Empty proof means HOLD; package row membership alone is never selection.
    """
    works = [w for w in snapshot['plans'][-1]['work']
        if w.get('addressRef') == selected.get('addressRef')
        and row_id in w.get('rowIds', []) and w.get('stage') == 'HTML'
        and w.get('productDiscoveryStage') == selected.get('stage')
        and w.get('productCandidate') is True and not w.get('genericAcquisition')]
    replay_ref = None
    strict = False
    if not works:
        replay = _catalog_primary_binding(snapshot, package, row_id, selected)
        if replay is not None:
            works, replay_ref, strict = [replay[0]], replay[1], True
    if len(works) != 1:
        return {}
    work_id = works[0]['workId']
    row = next((r for r in package['content']['rows'] if r['rowId'] == row_id), {})
    materials = {m['captureId']:m for m in package['content']['materials']
        if m['captureId'] in row.get('captureIds', []) and m.get('materialClass') == 'HTML'}
    discovery = snapshot.get('discovery') or {}
    current = [c for c in snapshot['captures'] if c.get('workId') == work_id
        and c['body'].get('status') == 200 and c['captureId'] in materials]
    # The last retained logical decision identifies the successful redirect hop
    # or retry. Never choose a capture by list order, URL, or matching Part #.
    events = [r for r in discovery.get('acquisitionEvents', []) if r['workId'] == work_id]
    if strict and not events:
        return {}
    if events:
        terminal = events[-1]['body']
        current = [c for c in current if terminal.get('state') == 'VERIFY_NEW_CAPTURE'
            and terminal.get('lastCaptureId') == c['captureId']]
    if strict:
        request = snapshot['request']
        current = [capture for capture in current if all(capture['body'].get(key) == request.get(key)
            for key in ('projectId','requestId','requestVersion')) and capture['body'].get('requestFingerprint') == request['fingerprint']
            and (replay_ref is None or replay_ref == {'captureId': capture['captureId'], 'sha256': digest(capture['body'])})]
    candidates = [(c, False) for c in current]
    uses = package['content'].get('materialUses', [])
    for use in uses:
        if strict:
            continue  # a semantic replay never invents validated-prior provenance
        if use.get('workId') != work_id or use.get('freshness') != 'NETWORK_VALIDATED':
            continue
        prior = next((c for c in discovery.get('priorCaptures', [])
            if c['captureId'] == use.get('priorCaptureId')), None)
        # Publication already verified the complete restriction, validation and
        # material-use closure. Require that exact current retained use again.
        record = next((r for r in discovery.get('materialUses', [])
            if r['workId'] == work_id and r['identity'] == use.get('identity')
            and r['sha256'] == use.get('restrictedRef', {}).get('sha256')), None)
        decision = (record or {}).get('body', {}).get('decision', (record or {}).get('body', {}))
        if (prior and prior['captureId'] in materials and record
                and decision.get('disposition') == 'USE_VALIDATED_PRIOR'
                and decision.get('priorCaptureRef', {}).get('captureId') == prior['captureId']):
            candidates.append((prior, True))
    if len(candidates) != 1:
        return {}
    capture, prior = candidates[0]
    material = materials[capture['captureId']]
    if (material.get('responseRef') != capture.get('responseRef')
            or material.get('workId') != capture.get('workId')
            or capture['body'].get('projectId') != package['projectId']):
        return {}
    return {'captureId':capture['captureId'], 'response':capture['body'],
        'accessDomain':capture['accessDomain'], 'validatedPrior':prior,
        **({'retainedUseRef': material['retainedUseRef']} if capture.get('retainedUse') else {})}


@dataclass(frozen=True, slots=True)
class BridgeBatchSummary:
    project_id: str
    prepared_task_id: str
    parts: tuple[BridgeRunSummary, ...]



def bridge_prepared_task(connection, *, project_id, prepared_task_id,
        registry, blob_store, archive, settings=None, context=None, storage_root=None):
    """Legacy singleton API: never return a first/last part of a larger scope."""
    return _bridge_prepared_task_parts(connection, singleton=True, project_id=project_id,
        prepared_task_id=prepared_task_id, registry=registry, blob_store=blob_store,
        archive=archive, settings=settings, context=context, storage_root=storage_root).parts[0]



def bridge_prepared_task_parts(connection, *, project_id, prepared_task_id,
        registry, blob_store, archive, settings=None, context=None, storage_root=None):
    """Create/replay every deterministic part atomically in the caller's TX.

    Production caller owns SERIALIZABLE and whole-transaction retries. Direct
    multipart callers must also use SERIALIZABLE; no per-part recovery exists.
    """
    return _bridge_prepared_task_parts(connection, singleton=False, project_id=project_id,
        prepared_task_id=prepared_task_id, registry=registry, blob_store=blob_store,
        archive=archive, settings=settings, context=context, storage_root=storage_root)



def _bridge_prepared_task_parts(connection, *, singleton, project_id, prepared_task_id,
        registry, blob_store, archive, settings=None, context=None, storage_root=None):
    """Materialize and consume the exact frozen M01/M02 scope without acquisition.

    The connection and outer transaction belong to the caller. All DB writes
    share this savepoint; failures cannot leave an unbound extraction or run.
    Same exact frozen package/scope replays its existing run without mutation.
    """
    from product_mvp.inputs.prepared import build_prepared_snapshot_plan
    from product_mvp.inputs.store import persist_snapshot
    from product_mvp.inputs.context import ProjectContextDocument
    from product_mvp.runtime.setup import prepare_runtime
    from product_mvp.runtime.bridge_parts import plan_bridge_parts, bridge_run_label
    from product_mvp.runtime.bridge_scope import load_bridge_parts

    if (not isinstance(project_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', project_id)
            or not isinstance(prepared_task_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', prepared_task_id)):
        raise ValueError('BRIDGE_EXACT_PROJECT_TASK_REQUIRED')
    # Public callers cannot bypass approval/hash validation with model_copy or
    # a loosely shaped object. This approval authorizes runtime policy only.
    if settings is not None:
        from product_mvp.inputs.context_resolver import resolve_project_context
        approved = resolve_project_context(connection, settings, project_id, prepared_task_id=prepared_task_id)
        if approved.approval.approved_by.startswith('m01-applied:'):
            if context is not None and context.approval.context_sha256 != approved.approval.context_sha256:
                raise ValueError('BRIDGE_M01_CONTEXT_OVERRIDE_NOT_ALLOWED')
            context = approved
        elif context is None:
            context = approved
    if context is None:
        raise ValueError('BRIDGE_APPROVED_PROJECT_CONTEXT_REQUIRED')
    # An explicit context without Settings is an internal fixture injection seam;
    # production entrypoints always supply Settings and resolve M01 authority.
    context = ProjectContextDocument.model_validate(context.model_dump(by_alias=True, mode='json'))
    with connection.transaction():
        resolved, request, snapshot, package = _load_bridge_input(connection,
            project_id, prepared_task_id, blob_store)
        if (context.payload.project_id != project_id
                or context.payload.identity.manufacturer != request.get('manufacturer')):
            raise ValueError('BRIDGE_APPROVED_PROJECT_CONTEXT_MISMATCH')
        plan = build_prepared_snapshot_plan(project_id, resolved, registry=registry)
        if not plan.rows or (singleton and len(plan.rows) > 30):
            raise ValueError('BRIDGE_EXACT_SCOPE_LIMIT_30')
        if len(plan.rows) > 30:
            isolation = connection.execute('SHOW transaction_isolation').fetchone()
            if not isolation or isolation[0] != 'serializable':
                raise ValueError('BRIDGE_SERIALIZABLE_TRANSACTION_REQUIRED')
        sealed = persist_snapshot('', plan, registry, archive_path=plan.source_locator,
            archive_byte_size=plan.source_byte_size, connection=connection)
        products = connection.execute('''SELECT id,source_row_number,part_number,input_snapshot
            FROM product_rows WHERE project_id=%s AND input_snapshot_id=%s ORDER BY source_row_number''',
            (project_id, sealed.snapshot_id)).fetchall()
        frozen = {r['rowId']: r for r in request['rows']}
        # Reject ambiguous IDs/coordinates before dictionary construction.
        manifest_rows = resolved['task']['manifest']['rows']
        proof_scope = {'preparedTaskRef': request['preparedTaskRef'], 'packageRef': None,
            'inputBindingsRef': {}, 'planRef': {}}
        plan_bridge_parts(request['rows'], proof_scope)
        plan_bridge_parts(manifest_rows, proof_scope)
        if sorted((r['rowId'], r['sourceRow']) for r in request['rows']) != sorted(
                (r['rowId'], r['sourceRow']) for r in manifest_rows):
            raise ValueError('BRIDGE_EXACT_PRODUCT_MEMBERSHIP_REQUIRED')
        product_map = {}
        for product_id, number, part, stored in products:
            row_id = stored.get('m01', {}).get('rowId')
            trusted = frozen.get(row_id)
            if (not trusted or trusted['sourceRow'] != number or trusted['partText'] != part
                    or row_id in product_map or stored['m01'] not in resolved['task']['manifest']['rows']):
                raise ValueError('BRIDGE_TRUSTED_PRODUCT_ROW_MISMATCH')
            product_map[row_id] = int(product_id)
        if set(product_map) != set(frozen):
            raise ValueError('BRIDGE_EXACT_PRODUCT_MEMBERSHIP_REQUIRED')
        current_plan = snapshot['plans'][-1]
        package_ref = {k: package[k] for k in ('packageId', 'revision', 'fingerprint')} if package else None
        frozen_scope = {'preparedTaskRef': request['preparedTaskRef'], 'packageRef': package_ref,
            'inputBindingsRef': {'sha256': digest(request['inputBindings'])},
            'planRef': {'planRevision': current_plan['planRevision'], 'sha256': digest(current_plan)}}
        parts = plan_bridge_parts(request['rows'], frozen_scope)
        # Stored parts must already form the entire expected set. A missing part
        # cannot be silently reconstructed, even if the others are terminal.
        existing = load_bridge_parts(connection, project_id, frozen_scope, request['rows'],
            manifest_rows=manifest_rows, context_sha256=context.approval.context_sha256)
        if existing is not None and existing['inputSnapshotId'] != sealed.snapshot_id:
            raise ValueError('BRIDGE_EXACT_REPLAY_SCOPE_REQUIRED')
        if existing is not None and any(part['completedRowCount'] != part['rowCount']
                for part in existing['parts']):
            raise ValueError('BRIDGE_EXACT_REPLAY_SCOPE_REQUIRED')
        summaries = []
        for part in parts:
            metadata = part if len(parts) > 1 else None
            part_row_ids = tuple(row['rowId'] for row in part['rows'])
            product_ids = tuple(product_map[row_id] for row_id in part_row_ids)
            extra = {'bridge_part': metadata} if metadata is not None else {}
            runtime = prepare_runtime('', context=context, adapter_version=ADAPTER_VERSION,
                row_limit=len(product_ids), run_label=(existing['parts'][part['number']-1]['runLabel']
                    if existing is not None else bridge_run_label(frozen_scope, metadata)), orchestrator=ORCHESTRATOR,
                connection=connection, input_snapshot_id=sealed.snapshot_id,
                product_row_ids=product_ids, frozen_scope=frozen_scope, **extra)
            if runtime.idempotent_replay != (existing is not None):
                raise ValueError('BRIDGE_EXACT_REPLAY_SCOPE_REQUIRED')
            summaries.append(_consume_bridge_runtime(connection, runtime=runtime,
                project_id=project_id, prepared_task_id=prepared_task_id, sealed=sealed,
                product_ids=product_ids, part_row_ids=part_row_ids, product_map=product_map,
                frozen=frozen, current_plan=current_plan, request=request, package=package,
                package_ref=package_ref, snapshot=snapshot, context=context, settings=settings,
                storage_root=storage_root, blob_store=blob_store, archive=archive))
        complete = load_bridge_parts(connection, project_id, frozen_scope, request['rows'],
            manifest_rows=manifest_rows, context_sha256=context.approval.context_sha256)
        if (complete is None or [part['adapterRunId'] for part in complete['parts']]
                != [summary.adapter_run_id for summary in summaries]
                or any(part['completedRowCount'] != part['rowCount'] for part in complete['parts'])):
            raise ValueError('BRIDGE_EXACT_REPLAY_SCOPE_REQUIRED')
        return BridgeBatchSummary(project_id, prepared_task_id, tuple(summaries))



def _consume_bridge_runtime(connection, *, runtime, project_id, prepared_task_id, sealed,
        product_ids, part_row_ids, product_map, frozen, current_plan, request, package,
        package_ref, snapshot, context, settings, storage_root, blob_store, archive, retained_read=None):
    from product_mvp.inputs.context import SourceTier
    source_package, source_snapshot = (package, snapshot) if retained_read is None else retained_read.source
    from product_mvp.runtime.execute import (_claim_next_row, _start_stage_job,
        _finish_job, _cancel_job, _finish_row, _finalize_run)
    from product_mvp.runtime.reports import build_runtime_report
    if runtime.idempotent_replay:
        saved = build_runtime_report(connection, adapter_run_id=runtime.adapter_run_id)
        rows = tuple(s['bridge'] for s in saved['rows'])
        if (len(rows) != len(product_ids) or {r['rowId'] for r in rows} != set(part_row_ids)
                or runtime.adapter_run_status in {'QUEUED','RUNNING'}):
            raise ValueError('BRIDGE_EXACT_REPLAY_SCOPE_REQUIRED')
        return BridgeRunSummary(project_id, prepared_task_id, runtime.adapter_run_id,
            sealed.snapshot_id, runtime.adapter_run_status, True, rows)
    domains = tuple(d for tier in context.payload.source_policy.tiers
        if tier.tier == SourceTier.OFFICIAL and tier.enabled for d in tier.domains)
    if not domains:
        raise ValueError('BRIDGE_OFFICIAL_DOMAINS_REQUIRED')
    summaries = []
    for _ in product_ids:
        claimed = _claim_next_row(connection, adapter_run_id=runtime.adapter_run_id,
            worker_name=ORCHESTRATOR, lease_seconds=900)
        if claimed is None:
            raise ValueError('BRIDGE_EXACT_RUNTIME_ROW_MISSING')
        row_id = next(rid for rid, pid in product_map.items() if pid == claimed.scope.product_row_id)
        if row_id not in part_row_ids:
            raise ValueError('BRIDGE_EXACT_RUNTIME_ROW_MISMATCH')
        outcome = _discovery_outcome(current_plan, row_id)
        status = 'COLLECTING' if outcome == 'RUNNING' else 'NEEDS_OPERATOR'
        reason = ('NOT_FOUND_WITHOUT_FALLBACK' if outcome == 'NOT_FOUND_WITHOUT_FALLBACK'
            else 'DISCOVERY_INCOMPLETE' if outcome == 'INCOMPLETE' else 'COLLECTION_RUNNING')
        identity_derivation = None
        result = _row_result(row_id=row_id, outcome=outcome, status=status, reason=reason,
            request=request, package=package)
        identity_job, _ = _start_stage_job(connection, row=claimed, stage_code='IDENTITY')
        extraction_job, _ = _start_stage_job(connection, row=claimed, stage_code='EXTRACTION')
        if outcome == 'FOUND' and package:
            trusted = frozen[row_id]
            primary = _selected_primary_capture(source_snapshot, source_package, row_id,
                current_plan['productDiscovery'][row_id]['selected'])
            # Exact CollectionRow sha/source coordinate and Part are checked
            # by run_package_bridge before extraction or durable mutation.
            row_binding = {'projectId': project_id, 'runtimeRunId': runtime.adapter_run_id,
                'productRowId': claimed.scope.product_row_id, 'packageRowId': row_id,
                'preparedTaskRef': package['content']['preparedTaskRef'],
                'inputBindingsRef': package['content']['inputBindingsRef'],
                'packageRef': package_ref, 'trustedCollectionRow': trusted}
            source_capture_output = None
            def capture_exact_media(extraction, persisted):
                nonlocal source_capture_output
                # Production always provides Settings. Old context-only
                # fixtures are explicit extraction-only injections; they
                # never certify media capture or archive completeness.
                root = settings.storage_root if settings is not None else storage_root
                if root is None:
                    return
                from product_mvp.collection.bridge_media import persist_bridge_media
                source_job, _ = _start_stage_job(connection, row=claimed, stage_code='SOURCE_CAPTURE')
                media = persist_bridge_media(connection, scope=claimed.scope,
                    candidate_id=persisted.candidate_id, source_capture_job_run_id=source_job,
                    lease_token=claimed.lease_token, extraction=extraction, package=source_package,
                    row_id=row_id, primary_capture=primary, snapshot=source_snapshot, blob_store=blob_store,
                    access_domain=primary.get('accessDomain'), official_domains=domains, storage_root=root)
                source_capture_output = media.job_output()
                from product_mvp.runtime.item_data import ItemDataError, persist_item_data
                try:
                    facts = persist_item_data(connection, scope=claimed.scope, candidate_id=persisted.candidate_id,
                        source_job_run_id=source_job, extraction_job_run_id=extraction_job, extraction=extraction,
                        package=source_package, row_id=row_id, primary_capture=primary, snapshot=source_snapshot,
                        blob_store=blob_store, official_domains=domains, archive=archive, rule_version=claimed.rule_version)
                except ItemDataError as error:
                    facts = 0  # Only this optional source stays unused; the row keeps its page.
                    source_capture_output['itemDataReason'] = str(error)
                if facts:
                    source_capture_output['itemDataFacts'] = facts
                _finish_job(connection, source_job, source_capture_output)
            row = run_package_bridge(connection, package=package, row_id=row_id,
                scope=claimed.scope, row_binding=row_binding, official_domains=domains,
                blob_store=blob_store, access_domain=primary.get('accessDomain'), primary_capture=primary, identity_job_run_id=identity_job,
                extraction_job_run_id=extraction_job, archive=archive, rule_version=claimed.rule_version,
                adapter_version=ADAPTER_VERSION, on_exact_extraction=capture_exact_media,
                **({'retained_read': retained_read} if retained_read is not None else {}))
            identity_derivation = row.get('identityDerivationVersion')
            exact = row['bindingPersistence'] == 'DURABLE'
            reason = (None if exact else 'BRIDGE_PART_BINDING_MISMATCH'
                if row['identityReason'] == 'BRIDGE_PART_BINDING_MISMATCH'
                else 'BRIDGE_'+row['identityReason'].split(';')[0].removeprefix('HOLD:')
                if row['identityReason'].startswith('HOLD:') else 'EXACT_IDENTITY_REQUIRED')
            result = _row_result(row_id=row_id, outcome=outcome,
                status='REVIEW' if exact else 'HOLD', reason=reason, request=request,
                package=package, identity_status='EXACT' if exact else 'REVIEW')
            if exact:
                _finish_job(connection, extraction_job,
                    _bridge_extraction_output(row['persistedExtraction'], source_capture_output))
        elif outcome == 'FOUND':
            result.update(status='NEEDS_OPERATOR', reasonCode='BRIDGE_PUBLISHED_PACKAGE_REQUIRED')
        if result['identityStatus'] != 'EXACT':
            _cancel_job(connection, extraction_job, result['reasonCode'] or 'BRIDGE_HOLD')
        _finish_job(connection, identity_job, {'proofVersion': 'M02_PACKAGE_BRIDGE_V1',
            'identityStatus': result['identityStatus'], 'uniqueExact': result['identityStatus'] == 'EXACT',
            'bridge': result, 'aiUsed': False,
            **({'identityDerivationVersion':identity_derivation} if identity_derivation is not None else {})})
        _finish_row(connection, claimed, final_status='SUCCEEDED')
        summaries.append(result)
    status = _finalize_run(connection, runtime.adapter_run_id)
    return BridgeRunSummary(project_id, prepared_task_id, runtime.adapter_run_id,
        sealed.snapshot_id, status, False, tuple(summaries))

def parser():
    command = argparse.ArgumentParser(description='Bridge one exact frozen M01 task and published M02 HTML package.')
    command.add_argument('--project', required=True)
    command.add_argument('--prepared-task', required=True)
    command.add_argument('--project-config', type=Path)
    return command


def main():
    from product_mvp.config import get_settings
    from product_mvp.collection.blobs import BlobStore
    from product_mvp.inputs.context import load_project_context
    from product_mvp.inputs.policy import build_registry
    from product_mvp.evidence.archive import SourceArchive

    args = parser().parse_args()
    if (not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',args.project)
            or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}',args.prepared_task)):
        raise SystemExit('BRIDGE_EXACT_PROJECT_TASK_REQUIRED')
    settings = get_settings()
    context = load_project_context(args.project_config) if args.project_config else None
    registry = build_registry(settings.rules_xlsx_path, settings.column_selection_csv_path, strict=True)
    from product_mvp.runtime.bridge_parts import serialization_failure
    for attempt in range(3):
        try:
            with psycopg.connect(settings.database_url.get_secret_value()) as connection:
                connection.execute('SET TRANSACTION ISOLATION LEVEL SERIALIZABLE')
                result = bridge_prepared_task_parts(connection, project_id=args.project, prepared_task_id=args.prepared_task,
                    settings=settings, context=context, registry=registry, blob_store=BlobStore(settings.collection_storage_root),
                    archive=SourceArchive(settings.storage_root / 'raw' / 'merrill-runtime'))
            break
        except Exception as error:
            if attempt==2 or not serialization_failure(error):raise
    # Only committed runtime IDs enter the filesystem discovery index. A caller
    # using bridge_prepared_task owns commit and may build its report afterwards.
    from product_mvp.runtime.reports import build_runtime_report, _write_runtime_report
    failed_publications = []
    for part in result.parts:
        try:
            # Isolate report reads as well as index writes: one failed read
            # cannot leave sibling publications in an aborted transaction.
            with psycopg.connect(settings.database_url.get_secret_value()) as connection:
                connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
                report = build_runtime_report(connection, adapter_run_id=part.adapter_run_id)
            _write_runtime_report(settings.storage_root, report)
        except Exception:
            failed_publications.append(part.adapter_run_id)
    print(json.dumps(asdict(result.parts[0] if len(result.parts) == 1 else result), ensure_ascii=False, indent=2))
    if failed_publications:
        print(json.dumps({'reasonCode': 'BRIDGE_REPORT_PUBLICATION_FAILED',
            'failedRuntimeRunIds': failed_publications}), file=sys.stderr)
        raise SystemExit(1)


def _binding(package, row_id, scope, row_binding):
    expected = {'projectId': scope.project_id, 'runtimeRunId': scope.adapter_run_id,
        'productRowId': scope.product_row_id, 'packageRowId': row_id,
        'preparedTaskRef': package['content'].get('preparedTaskRef'),
        'inputBindingsRef': package['content'].get('inputBindingsRef'),
        'packageRef': {k: package[k] for k in ('packageId', 'revision', 'fingerprint')}}
    if (scope.row_status != 'RUNNING' or package.get('projectId') != scope.project_id
            or not expected['preparedTaskRef'] or not expected['inputBindingsRef']
            or not isinstance(row_binding, dict)
            or set(row_binding) != set(expected) | {'trustedCollectionRow'}
            or any(row_binding.get(k) != v for k, v in expected.items())):
        raise RuntimePersistenceError('BRIDGE_TRUSTED_INPUT_BINDING_REQUIRED')
    trusted = row_binding['trustedCollectionRow']
    rows = [r for r in package['content'].get('rows', []) if r.get('rowId') == row_id]
    if not isinstance(trusted, dict) or len(rows) != 1:
        raise BridgeBindingError('BRIDGE_TRUSTED_COLLECTION_ROW_REQUIRED')
    part = trusted.get('partText')
    if (not isinstance(part, str) or not part_numbers_match(part, scope.part_number)
            or not part_numbers_match(part, rows[0].get('partText', ''))):
        raise BridgePartMismatch('BRIDGE_PART_BINDING_MISMATCH')
    if (trusted.get('rowId') != row_id
            or rows[0].get('inputRowRef', {}).get('sha256') != digest(trusted)
            or trusted.get('snapshotId') != expected['preparedTaskRef'].get('snapshotId')):
        raise BridgeBindingError('BRIDGE_TRUSTED_COLLECTION_ROW_MISMATCH')
    return validate_binding(expected | {'m01SnapshotId': trusted.get('snapshotId'),
        'm01RowId': trusted.get('rowId'), 'sourceRow': trusted.get('sourceRow'), 'part': part})


def run_package_bridge(connection, *, package, row_id, scope, row_binding,
        official_domains, blob_store, access_domain, identity_job_run_id,
        extraction_job_run_id, archive, rule_version, adapter_version, brand_rules=None, primary_capture=None,
        on_exact_extraction=None, retained_read=None):
    """Persist safe exact extraction and run the established deterministic handlers.

    Twelve output fields are the whole slice. Part # remains immutable input;
    text and assets remain proposals for the existing editorial/media flows.
    Non-exact or unsafe extraction never reaches persist_exact_extraction.
    """
    try:
        binding = _binding(package, row_id, scope, row_binding)
    except BridgePartMismatch as error:
        return {'rowId': row_id, 'partNumber': scope.part_number, 'status': 'HOLD',
            'identityStatus': 'REVIEW', 'identityReason': str(error), 'fields': [], 'assets': [],
            'sliceFields': list(SLICE_FIELDS), 'binding': None, 'bindingPersistence': 'NOT_RECORDED',
            'persistedExtraction': None, 'aiUsed': False, 'readyForExport': False}
    source_package = package
    if retained_read is not None:
        from product_mvp.runtime.retained_source import RetainedSource
        if type(retained_read) is not RetainedSource or retained_read.successor != package:
            raise ValueError('BRIDGE_RETAINED_LINEAGE_INVALID')
        source_package, _ = retained_read.source
    extraction = package_to_extraction(source_package, row_id=row_id,
        requested_part_number=scope.part_number, official_domains=official_domains,
        blob_store=blob_store, access_domain=access_domain, primary_capture=primary_capture)
    row = {'rowId': row_id, 'partNumber': scope.part_number,
        'status': 'HOLD' if 'HOLD:' in extraction.reason else 'REVIEW',
        'identityStatus': extraction.status.value, 'identityReason': extraction.reason,
        'fields': [{'name': item.field, 'value': item.value, 'sourceLabel': item.source_label,
            'sourceUrl': item.provenance.url, 'sourceSha256': item.provenance.source_sha256,
            'excerpt': item.provenance.excerpt, 'method': item.provenance.method,
            'capturedAt': item.provenance.captured_at, 'claimStatus': item.claim_status.value,
            'claimScope': item.claim_scope.value, 'reviewRequired': item.review_required,
            'reviewReason': item.review_reason,
            'status': 'REVIEW' if item.review_required else 'PROPOSED'}
            for item in extraction.evidence if item.field in SLICE_FIELDS],
        # An address candidate is not an acquired/validated/approved media file.
        'assets': [{'kind': item.kind.value, 'filename': item.filename, 'sourceUrl': item.url,
            'sourcePageUrl': item.provenance.url, 'sourceSha256': item.provenance.source_sha256,
            'excerpt': item.provenance.excerpt, 'method': item.provenance.method,
            'validationStatus': 'NOT_CAPTURED', 'reviewRequired': True,
            'reviewReason': item.review_reason or 'ASSET_NOT_CAPTURED',
            'status': 'CANDIDATE', 'readyForExport': False} for item in extraction.assets],
        'sliceFields': list(SLICE_FIELDS), 'binding': binding, 'bindingPersistence': 'NOT_RECORDED',
        'aiUsed': False, 'readyForExport': False, 'persistedExtraction': None}
    from product_mvp.collection.variant_object import METHOD as VARIANT_METHOD, VERSION as VARIANT_VERSION
    if extraction.identity is not None and extraction.identity.provenance.method == VARIANT_METHOD:
        row['identityDerivationVersion'] = VARIANT_VERSION
    # Pure handlers run before mutation, so a policy/configuration failure cannot
    # leave a partial write when the caller mishandles its transaction.
    row['specificationPreview'] = build_specification_preview(row, project_id=scope.project_id)
    row['physicalMeasurements'] = build_measurement_preview(row)
    row['unitOfMeasure'] = row['physicalMeasurements']['unitOfMeasure']
    row['preparedTextFields'] = build_prepared_texts(row, project_id=scope.project_id, brand_rules=brand_rules)
    if (extraction.identity is not None and extraction.identity.exact
            and 'HOLD:' not in extraction.reason
            and extraction.status in {ExtractionStatus.EXACT, ExtractionStatus.REVIEW}):
        # psycopg creates a transaction, or a savepoint inside the caller's active
        # transaction. Binding failures cannot leave persisted extraction alone.
        with connection.transaction():
            row['persistedExtraction'] = persist_exact_extraction(connection, scope=scope,
                extraction=extraction, identity_job_run_id=identity_job_run_id,
                extraction_job_run_id=extraction_job_run_id, archive=archive,
                rule_version=rule_version, adapter_version=adapter_version)
            row['binding'] = record_binding(connection, binding)
            if on_exact_extraction is not None:
                on_exact_extraction(extraction, row['persistedExtraction'])
        row['bindingPersistence'] = 'DURABLE'
    return row


if __name__ == '__main__':
    main()
