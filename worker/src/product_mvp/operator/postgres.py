from __future__ import annotations

import re
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable

import psycopg
from product_mvp.operator.actor import ReviewActor
from psycopg.types.json import Jsonb

from product_mvp.operator.store import JsonOperatorStore, OperatorConflictError, OperatorStoreError, _safe_id, _review_run_id
from product_mvp.operator.review import decorate, digest, require_retained_approval, review_envelope, validate_request
from product_mvp.inputs.context import load_project_context, effective_box_qty_policy


_OMIT_MEDIA_PROPOSALS = ContextVar('omit_operator_media_proposals', default=False)


@contextmanager
def omit_media_proposals():
    """Skip a report detail that the cabinet table does not consume."""
    token = _OMIT_MEDIA_PROPOSALS.set(True)
    try:
        yield
    finally:
        _OMIT_MEDIA_PROPOSALS.reset(token)


class _FinalBaseGuard:
    """One synchronous no-write scope, created only after an explicit RR/SERIALIZABLE SET.

    Callers must consume before any write, commit, rollback or savepoint boundary.
    This is a private capability, never store state or part of a public envelope.
    """

    def __init__(self, connection, run_id):
        self.connection = connection
        self.run_id = run_id
        self.envelope_id = None
        self.proof = None

    def capture(self, connection, base_run_id, envelope):
        from product_mvp.operator.final_values import RELEASE, is_m01_report
        release = RELEASE.fullmatch(self.run_id)
        if connection is not self.connection or release is None or release[1] != base_run_id:
            return
        try:
            base = envelope.get('report', envelope)
            rows = base.get('rows', [])
            if not isinstance(rows, (list, tuple)):
                return
            row_ids = tuple(row.get('rowId') for row in rows)
            # Force the same hashability requirement, without raising earlier.
            frozenset(row_ids)
            authority = envelope.get('_rowNotFoundAuthority')
            authority_keys = frozenset(authority) if isinstance(authority, dict) else None
            authority_current = (isinstance(authority, dict) and all(
                isinstance(a, dict) and a.get('authorityCurrent') is True for a in authority.values()))
            self.proof = (base.get('runId'), base.get('projectId'), base.get('adapterRunId'),
                is_m01_report(base), row_ids, authority_keys, authority_current)
        except (AttributeError, TypeError, ValueError):
            # Incomplete/malformed capture keeps the original validation/error path.
            self.proof = None

    def consume(self, connection, run_id, envelope):
        proof, self.proof = self.proof, None
        if (connection is self.connection and run_id == self.run_id
                and id(envelope) == self.envelope_id):
            return proof
        return None


class PostgresOperatorStore:
    """SQL is the only decision store. JSON reports are read-only input, never fallback writes."""

    def __init__(self, storage_root: Path, database_url: str, *,
                 context_root: Path = Path("/app/config/projects"),
                 connection_factory: Callable | None = None,
                 envelope_provider: Callable | None = None, settings=None):
        self.reports = JsonOperatorStore(storage_root)
        self.context_root = context_root
        self.connect = connection_factory or (lambda: psycopg.connect(database_url))
        self.envelope_provider = envelope_provider
        self.settings = settings

    @staticmethod
    def _final_base_guard(connection, run_id):
        return _FinalBaseGuard(connection, run_id)

    def _context(self, connection, project_id):
        from types import SimpleNamespace
        from product_mvp.inputs.context_resolver import resolve_project_context
        # Old constructors retain legacy-file behavior. M01 still requires an
        # explicit configured base; a project file cannot substitute for it.
        settings = self.settings or SimpleNamespace(project_config_root=self.context_root,
            m01_runtime_base_context='')
        return resolve_project_context(connection, settings, project_id)

    def list_runs(self):
        summaries = self.reports.list_runs()
        runtime = {int(m[2]): item for item in summaries
                   if (m := re.fullmatch(r'([A-Za-z0-9_-]+)-runtime-([1-9][0-9]*)', str(item.get('runId', ''))))}
        def age(item):
            return str(item.get('createdAt') or '').replace('T', ' ')

        # The files are only an index: a failed or skipped publication must not hide a stored run.
        with self.connect() as connection:
            for run_id, project, created in connection.execute('''SELECT id,project_id,created_at FROM adapter_runs
                    WHERE scope->>'orchestrator'='m02-bridge-v1' ORDER BY id''').fetchall():
                name = f'{project}-runtime-{run_id}'
                if runtime.get(run_id, {}).get('runId') == name:
                    continue
                runtime[run_id] = {'runId': name, 'projectId': project, 'gate': 'IDENTITY', 'createdAt': str(created)}
                position = next((i for i, item in enumerate(summaries) if age(item) < age(runtime[run_id])), len(summaries))
                summaries.insert(position, runtime[run_id])
            records = []
            if runtime:
                records = connection.execute('''SELECT run.id, run.project_id, run.status,
                    count(rr.id), count(rr.id) FILTER (WHERE rr.status='SUCCEEDED'),
                    count(rr.id) FILTER (WHERE rr.status='FAILED'),
                    (SELECT count(DISTINCT d.adapter_row_run_id) FROM candidate_identity_decisions d
                     JOIN adapter_row_runs dr ON dr.id=d.adapter_row_run_id
                     WHERE dr.adapter_run_id=run.id AND d.decision='APPROVED'),
                    (SELECT count(*) FROM assets a JOIN job_runs j ON j.id=a.created_by_job_run_id
                     WHERE j.adapter_run_id=run.id)
                    FROM adapter_runs run JOIN adapter_row_runs rr ON rr.adapter_run_id=run.id
                    WHERE run.id=ANY(%s) GROUP BY run.id, run.project_id, run.status''', (list(runtime),)).fetchall()
            for run_id, project, status, count, completed, failed, exact, assets in records:
                item = runtime[run_id]
                if item['runId'] != f'{project}-runtime-{run_id}':
                    continue
                item.update(rowCount=count, status='RUNNING' if status == 'RUNNING' else 'REVIEW',
                    adapterRunStatus=status, metrics={'rowCount': count, 'completedCount': completed,
                        'failedCount': failed, 'exactCount': exact, 'reviewCount': count, 'assetCount': assets})
        return summaries

    def _require_current_member(self, connection, run_id, envelope, *, head=False, _base_guard=None, _plan_scope=None):
        from product_mvp.operator.final_values import is_m01_report,current_final_version,RELEASE
        from product_mvp.runtime.bridge_part_scope import require_member,runtime_identity,BridgePartError
        report=envelope.get('report',envelope)
        try:
            # M05's presentation intentionally omits source-mode/bridge fields.
            # Classify a release by its trusted owning base in this transaction.
            final=RELEASE.fullmatch(run_id)
            # Presentation reports deliberately omit private live authority. They
            # cannot substitute for the raw source proof in this transaction.
            proof = _base_guard.consume(connection, run_id, envelope) if final and _base_guard is not None else None
            if proof is None:
                source=self._envelope(connection,final[1]) if final else (
                    envelope if 'report' in envelope else self._envelope(connection,run_id))
                base=source.get('report',source)
                base_run,base_project,base_runtime = base.get('runId'),base.get('projectId'),base.get('adapterRunId')
            else:
                base_run,base_project,base_runtime,base_m01,row_ids,authority_keys,authority_current = proof
            if final and (base_run!=final[1] or base_project!=report.get('projectId')):
                raise BridgePartError('BRIDGE_PART_NOT_CURRENT')
            if not (is_m01_report(base) if proof is None else base_m01):
                if final and is_m01_report(report):raise BridgePartError('BRIDGE_PART_NOT_CURRENT')
                return None
            project,runtime,release=runtime_identity(run_id)
            if (project!=report.get('projectId') or report.get('runId')!=run_id
                    or type(report.get('adapterRunId')) is not int or runtime!=report['adapterRunId']
                    or base_project!=project or base_run!=f'{project}-runtime-{runtime}'
                    or type(base_runtime) is not int or base_runtime!=runtime):
                raise BridgePartError('BRIDGE_PART_NOT_CURRENT')
            retained = (_plan_scope.retained_for(connection, self.settings, project, adapter_run_id=runtime)
                        if _plan_scope is not None and not final else None)
            member = (retained[0]['selected'] if retained is not None else
                      require_member(connection, self.settings, project, adapter_run_id=runtime))
            if proof is None:
                authority=source.get('_rowNotFoundAuthority')
                rows=base.get('rows',[])
                row_ids={row.get('rowId') for row in rows}
                if (not rows or None in row_ids or len(row_ids)!=len(rows)
                        or not isinstance(authority,dict) or set(authority)!=row_ids
                        or any(not isinstance(a,dict) or a.get('authorityCurrent') is not True for a in authority.values())):
                    raise BridgePartError('AUTHORITY_NOT_CURRENT')
            else:
                unique_ids=set(row_ids)
                if (not row_ids or None in unique_ids or len(unique_ids)!=len(row_ids)
                        or authority_keys!=unique_ids or not authority_current):
                    raise BridgePartError('AUTHORITY_NOT_CURRENT')
            if head and release and current_final_version(connection,project,runtime)!=run_id:
                raise BridgePartError('FINAL_VERSION_SUPERSEDED')
            return member
        except BridgePartError as error:raise OperatorConflictError(str(error)) from None

    def _command_review(self, connection, run_id, envelope):
        return decorate(envelope, self._events(connection, run_id))

    def _envelope(self, connection, run_id, *, _load_state_base=None, _authority_locked=None, _plan_scope=None, _base_guard=None):
        raw_options = {}
        if _load_state_base is not None: raw_options['_load_state_base'] = _load_state_base
        if _base_guard is not None: raw_options['_base_guard'] = _base_guard
        envelope = self._raw_envelope(connection, run_id, **raw_options)
        from product_mvp.operator.workflow import queue_events
        envelope['_photoSelectionEvents'] = queue_events(connection, run_id)
        envelope.pop('_sourceConflictNotes', None)
        report = envelope['report']
        # New tagged evidence requires the same immutable collection snapshot
        # before source/correction eligibility. This map is server-private;
        # clients cannot supply it through review request DTOs.
        from product_mvp.operator.variant_object_proof import required as variant_required
        if any(variant_required(report)) and report.get('reportKind') != 'FINAL_REVIEW':
            from product_mvp.operator.variant_object_proof import checked_proof, safe_facts, identity_fact
            proof = envelope.get('_variantObjectProof') or checked_proof(report)
            safe = safe_facts(proof)
            from product_mvp.collection.variant_object import tagged
            verified_identities={e['rowId'] for e in proof['checked'] if e['position']==-1 and e['state']=='SAFE'}
            correction_verified = {rid:set(values) for rid,values in envelope.get('correctionVerifiedEvidence',{}).items()}
            envelope['correctionVerifiedEvidence'] = {
                row['rowId']: [digest(f) for f in row.get('fields', [])
                    if digest(f) in correction_verified.get(row['rowId'],set())
                    and (identity_fact(row) is None or row['rowId'] in verified_identities)
                    and (not tagged(f.get('method')) or (row['rowId'],digest(f)) in safe)]
                for row in report.get('rows', [])}
        if report.get('adapterRunId') and report.get('reportKind') != 'FINAL_REVIEW':
            from product_mvp.operator.photo_selection import collection_completeness
            records = connection.execute('''SELECT id,adapter_row_run_id,stage_code,status,attempt,output
                FROM job_runs WHERE adapter_run_id=%s AND stage_code IN ('EXTRACTION','SOURCE_CAPTURE')
                ORDER BY adapter_row_run_id,stage_code,id''', (report['adapterRunId'],)).fetchall()
            jobs = [{'jobId': int(r[0]), 'rowId': 'runtime-row-' + str(r[1]), 'stage': r[2],
                     'status': r[3], 'attempt': r[4], 'output': r[5]} for r in records]
            public_jobs = [{**job, 'output': {k: v for k, v in job['output'].items() if k != 'candidateCorrespondence'}}
                if isinstance(job.get('output'), dict) else dict(job) for job in jobs]
            envelope['mediaCollectionCompleteness'] = collection_completeness(report.get('rows', []), public_jobs)
        if report.get('adapterRunId') and report.get('reportKind') != 'FINAL_REVIEW':
            from product_mvp.operator.row_not_found import _read_authority
            from product_mvp.operator.row_leave_empty import read_authority as read_empty_authority
            common = _read_authority(connection, envelope, family='FIELD_EMPTY', locked=_authority_locked, settings=self.settings,
                **({'_plan_scope':_plan_scope} if _plan_scope is not None else {}),
                _media_jobs={job['rowId']:job for job in jobs if job['stage']=='SOURCE_CAPTURE' and isinstance(job.get('output'),dict)
                    and job['output'].get('candidateCorrespondence',{}).get('format')=='BRIDGE_MEDIA_CANDIDATES_V2'})
            for row_id, authority in common.items():
                if authority.get('bridge', {}).get('outcome') != 'FOUND':
                    continue
                captures = [job for job in jobs if job['rowId'] == row_id and job['stage'] == 'SOURCE_CAPTURE']
                authority['sourceCaptureJob'] = captures[0] if len(captures) == 1 else None
                authority['currentAuthorityDigest'] = digest({'authority': authority['currentAuthorityDigest'],
                    'sourceCaptureJob': authority['sourceCaptureJob']})
            envelope['mediaCollectionCompleteness'] = collection_completeness(report.get('rows', []), public_jobs,
                media_authority={rid:a.get('mediaAliasAuthority') for rid,a in common.items()})
            retained_fields = {}
            for row_id, proof in common.items():
                historical = proof.pop('retainedFieldInputs', None)
                if historical is not None:
                    retained_fields[row_id] = {**proof, 'retainedFieldInputs': historical}
            envelope['_rowNotFoundAuthority'] = common
            from product_mvp.operator.agent_field_empty import raised_required_fields, unresolved_image_rows
            envelope['_unresolvedImageRows'] = unresolved_image_rows(connection, report)
            envelope['_raisedRequiredFields'] = raised_required_fields(connection, report)
            # Retained Description nodes and reviewed spans share a private archive root.
            envelope['_descriptionSpanRoot'] = self.reports.root.parent
            from product_mvp.inputs.al30_scope import authorize_729
            handoff = authorize_729(envelope, common)
            if handoff is not None:
                envelope['_al30Handoff'] = handoff
            envelope['_emptySourceAuthority'] = {**common, **retained_fields} if retained_fields else common
            envelope['_rowLeaveEmptyAuthority'] = read_empty_authority(connection, envelope, common=envelope['_emptySourceAuthority'])
            from product_mvp.operator.al30_prefix_records import load_prefix
            prefix = load_prefix(connection, envelope, self.reports.root.parent)
            if prefix is not None:
                envelope['_al30PrefixFact'] = prefix
            from product_mvp.operator.retained_document_coverage import read_coverage
            coverage = read_coverage(connection, common)
            if coverage:
                envelope['_retainedDocumentCoverage'] = coverage
        if connection is not None and envelope.get('reviewTargets'):
            from product_mvp.operator.source_conflicts import conflict_notes
            notes = conflict_notes(connection, report, envelope['revisionSha256'])
            if notes:
                envelope['_sourceConflictNotes'] = notes
        if connection is not None and report.get('reportKind') != 'FINAL_REVIEW':
            from product_mvp.operator.description_span_records import load_records
            span_records = load_records(connection, run_id)
            if span_records:
                envelope['_descriptionSpanRecords'] = span_records
                envelope['_descriptionSpanRoot'] = self.reports.root.parent
        if _base_guard is not None and run_id == _base_guard.run_id:
            _base_guard.envelope_id = id(envelope)
        return envelope

    def _raw_envelope(self, connection, run_id, *, _load_state_base=None, _base_guard=None, _carry_context=None):
        _review_run_id(run_id, "run_id")
        if self.envelope_provider:
            envelope = self.envelope_provider(connection, run_id)
            return self._brand_snapshot(envelope)
        from product_mvp.operator.final_values import RELEASE, read_proposal, build_final_envelope, binding
        release = RELEASE.fullmatch(run_id)
        if release:
            if _load_state_base is None:
                base_envelope = self._envelope(connection, release[1])
            else:
                base_connection, base_run_id, base_envelope = _load_state_base
                if base_connection is not connection or base_run_id != release[1]:
                    raise OperatorStoreError('Load-state BASE belongs to another connection or runtime')
                # Only load_state's fully enriched BASE in this same snapshot;
                # FINAL decoration/building must not mutate the other consumer.
                base_envelope = deepcopy(base_envelope)
            if _base_guard is not None:
                _base_guard.capture(connection, release[1], base_envelope)
            base = decorate(base_envelope, self._events(connection, release[1]))
            from product_mvp.operator.agent_import import project_review_annotations
            project_review_annotations(connection, base)
            context = self._context(connection, base['projectId'])
            drafts = [{'requestId': r[0], 'status': r[1], 'metadata': r[2], 'result': r[3]}
                      for r in connection.execute("SELECT id,status,metadata,result FROM ai_draft_requests WHERE metadata->'authorization'->>'runId'=%s ORDER BY id", (release[1],))]
            proposal = read_proposal(self.reports.root.parent, run_id)
            boundary = None
            if ('htmlBoundaryPolicyVersion' in proposal or 'htmlBoundaryProof' in proposal) and proposal.get('source') == binding(base):
                from product_mvp.operator.html_boundary import resolve_proof
                boundary = resolve_proof(connection, base, getattr(self.settings, 'collection_storage_root', None))
            variant = None
            if 'variantObjectPolicyVersion' in proposal:
                from product_mvp.operator.html_boundary import resolve_variant_proof as resolve_variant
                variant = resolve_variant(connection, base, getattr(self.settings, 'collection_storage_root', None))
            from product_mvp.operator.agent_text_records import load_text_authority
            imported_text = load_text_authority(connection, base, self.reports.root.parent, proposal.get('choices', ()))
            from product_mvp.operator.al30_estimate_records import load_estimate_authority
            estimates = load_estimate_authority(connection, base, proposal.get('choices', ()))
            from product_mvp.operator.agent_measurement_records import load as load_measurements
            delegated = (load_measurements(connection, base, self.reports.root.parent, proposal.get('choices', ()))
                         if proposal.get('source') == binding(base) else {})
            from product_mvp.operator.al30_source_records import load_source_authority
            measurements = load_source_authority(connection, base, proposal.get('choices', ()))
            from product_mvp.operator.specification_pairs import load_pair_authority
            spec_pairs = load_pair_authority(connection, base, self.reports.root.parent, proposal.get('choices', ()))
            payload = context.payload.model_dump(by_alias=True, mode='json')
            if any(c.get('field') == 'Google Product Category' and c.get('kind') == 'TAXONOMY'
                   for c in proposal.get('choices', ())):
                project = connection.execute(
                    'SELECT taxonomy_version FROM projects WHERE id=%s', (base['projectId'],)).fetchone()
                payload['taxonomyVersion'] = project[0] if project is not None else None
            envelope = build_final_envelope(base, proposal, run_id,
                payload, self.reports.root.parent, drafts,
                **({'imported_text_authority': imported_text} if imported_text is not None else {}),
                **({'estimate_authority': estimates} if estimates is not None else {}),
                **({'measurement_authority': delegated} if delegated else {}),
                **({'source_authority': measurements} if measurements is not None else {}),
                **({'spec_pair_authority': spec_pairs} if spec_pairs is not None else {}),
                **({'html_boundary_proof': boundary} if boundary is not None else {}),
                **({'variant_object_proof': variant} if variant is not None else {}))
            envelope['_retainedApprovalBase'] = base
            return self._brand_snapshot(envelope)
        match = re.fullmatch(r"([A-Za-z0-9_-]+)-runtime-([1-9][0-9]*)", run_id)
        if match:
            from product_mvp.runtime.reports import build_runtime_report
            report = build_runtime_report(connection, adapter_run_id=int(match[2]))
            if report["runId"] != run_id:
                raise OperatorStoreError("Run ID does not match its database project")
            # Hash complete evidence/source records, not just displayed excerpts.
            # Replacing PDF bytes with identical extracted text must invalidate review.
            with connection.cursor() as cursor:
                cursor.execute("""
                    SELECT evidence.id, to_jsonb(evidence), to_jsonb(source)
                    FROM evidence
                    JOIN job_runs AS job ON job.id = evidence.created_by_job_run_id
                    LEFT JOIN source_snapshots AS source ON source.id = evidence.source_snapshot_id
                    WHERE job.adapter_run_id = %s ORDER BY evidence.id
                """, (int(match[2]),))
                evidence = cursor.fetchall()
                cursor.execute("""
                    SELECT asset.id, to_jsonb(asset), to_jsonb(source)
                    FROM assets AS asset
                    JOIN job_runs AS job ON job.id = asset.created_by_job_run_id
                    LEFT JOIN source_snapshots AS source ON source.id = asset.source_snapshot_id
                    WHERE job.adapter_run_id = %s ORDER BY asset.id
                """, (int(match[2]),))
                assets = cursor.fetchall()
                cursor.execute("""
                    SELECT candidate.id, to_jsonb(candidate)
                    FROM field_candidates AS candidate
                    JOIN job_runs AS job ON job.id = candidate.created_by_job_run_id
                    WHERE job.adapter_run_id = %s ORDER BY candidate.id
                """, (int(match[2]),))
                report["evidenceStateSha256"] = digest([evidence, assets, cursor.fetchall()])
        else:
            report = self.reports.read_run(run_id)
        project_id = _safe_id(report["projectId"], "project_id")
        current_hash = None
        variant_policy = None
        fields = {}
        report['boxQtyPolicy'] = {"mode": "PRESERVE", "scopeSource": None, "needsClarification": True}
        report['sourcePolicy'] = None
        try:
            context = self._context(connection, project_id) if _carry_context is None else _carry_context
            if context.payload.project_id != project_id:
                raise ValueError('Historical review context project mismatch')
            current_hash = context.approval.context_sha256
            fields = {field.name: field.model_dump(by_alias=True, mode="json") for field in context.payload.fields}
            report['boxQtyPolicy'] = effective_box_qty_policy(context.payload)
            report['sourcePolicy'] = context.payload.source_policy.model_dump(by_alias=True, mode='json')
            if context.approval.approved_by.startswith('m01-applied:'):
                report['collectionMode'] = 'M01'
            if match and current_hash == report.get('context', {}).get('sha256'):
                variant_policy = context.payload.variants_policy
        except (OSError, ValueError):
            pass  # Missing/invalid approved context disables approval, not audit access.
        for row in report["rows"]:
            from product_mvp.fields.accessories.resolver import verify_captures
            row['accessoriesVerifiedCaptures'] = verify_captures(row, report['sourcePolicy'], self.reports.root.parent)
            if 'accessoriesCollection' in row:
                from product_mvp.fields.accessories.runtime import collection_gate
                row['accessoriesCollectionGate'] = collection_gate(report, row, self.reports.root.parent)
            if row.get("fallback"):
                from product_mvp.runtime.fallback import validate_capture
                row["fallbackGate"] = (validate_capture(report, row, context, self.reports.root.parent)
                                       if current_hash else {"eligible": False, "reason": "STALE_CONTEXT"})
        from product_mvp.operator.variant_handoff import prepare_inputs
        if variant_policy is not None:
            from product_mvp.inputs.store import _snapshot_integrity
            with connection.cursor() as cursor:
                verified = _snapshot_integrity(cursor, report['inputSnapshotId'])['verified']
            report['variantScope']['snapshotIntegrityVerified'] = verified
        report = prepare_inputs(report, variant_policy, self.reports.root.parent)
        # Editorial rules are loaded only AFTER raw source revision hashing.
        # A rule save invalidates drafts/finals, not factual source approvals.
        from product_mvp.operator.variant_object_proof import required as variant_required
        from product_mvp.operator.html_boundary import resolve_variant_proof as resolve_variant
        variant = (resolve_variant(connection,report,getattr(self.settings,'collection_storage_root',None))
            if any(variant_required(report)) else None)
        return self._brand_snapshot(review_envelope(report, current_hash, fields,
            **({'variant_object_proof':variant} if variant is not None else {})))

    def _brand_snapshot(self, envelope):
        from product_mvp.operator.text_brand_rules import TextBrandRulesStore
        envelope['textBrandRules'] = TextBrandRulesStore(self.reports.root.parent).load(
            envelope['report']['projectId'], envelope.get('currentContextSha256'))
        # Verified correction refs are a read projection, outside the raw source
        # hash, so enabling the workflow preserves existing source approvals.
        from product_mvp.operator.corrections import verify_evidence
        if 'correctionVerifiedEvidence' not in envelope:
            envelope['correctionVerifiedEvidence'] = {row['rowId']: verify_evidence(
                row, envelope['report'].get('sourcePolicy'), self.reports.root.parent)
                for row in envelope['report'].get('rows', [])}
        return envelope

    @staticmethod
    def _events(connection, run_id, *, event_id=None):
        from product_mvp.operator.revision_store import root_read_schema_available, _decode_root_row
        root_only = root_read_schema_available(connection)
        # Keep the existence join narrow: only CORRECT fetches a root by key.
        # OFFSET 0 prevents scalar pull-up from widening the outer hash join.
        payload_expression = (
            '(SELECT public.operator_review_root_payload(rr) FROM operator_review_revisions rr '
            'WHERE rr.run_id=e.run_id AND rr.revision_sha256=e.revision_sha256 OFFSET 0)'
            if root_only else
            '(SELECT rr.payload FROM operator_review_revisions rr '
            'WHERE rr.run_id=e.run_id AND rr.revision_sha256=e.revision_sha256 OFFSET 0)')
        # CORRECT consumes normalized report/targets only. No root bytes, SHA,
        # parsed mirror or Python canonical verification on consumer reads.
        root_columns = """,CASE WHEN e.action='CORRECT' THEN (SELECT rr.project_id FROM operator_review_revisions rr WHERE rr.run_id=e.run_id AND rr.revision_sha256=e.revision_sha256 OFFSET 0) END,
            CASE WHEN e.action='CORRECT' THEN (SELECT rr.storage_version FROM operator_review_revisions rr WHERE rr.run_id=e.run_id AND rr.revision_sha256=e.revision_sha256 OFFSET 0) END,
            CASE WHEN e.action='CORRECT' THEN (SELECT rr.storage_review_kind FROM operator_review_revisions rr WHERE rr.run_id=e.run_id AND rr.revision_sha256=e.revision_sha256 OFFSET 0) END""" if root_only else ''
        event_filter = '' if event_id is None else ' AND e.id = %s'
        event_params = (run_id,) if event_id is None else (run_id, event_id)
        with connection.cursor() as cursor:
            cursor.execute(f"""SELECT e.id, e.revision_sha256, e.target_key, e.request_payload, e.created_at,
                CASE WHEN e.action='CORRECT' THEN {payload_expression} ELSE NULL END{root_columns}
                FROM operator_review_events e JOIN operator_review_revisions r
                  ON r.run_id=e.run_id AND r.revision_sha256=e.revision_sha256
                WHERE e.run_id = %s{event_filter} ORDER BY e.id""", event_params)
            from product_mvp.operator.corrections import historical_snapshot
            rows = cursor.fetchall()
            if root_only:
                checked = set()
                for row in rows:
                    if row[5] is not None and row[1] not in checked:
                        _decode_root_row((row[6], row[5], *row[7:9]), run_id, row[1])
                        checked.add(row[1])
            marked = {int(row[0]): row[3] for row in rows if 'actor_kind' in row[3] or 'actor_id' in row[3]}
            actors = {}
            if marked:
                cursor.execute(
                    "SELECT id, actor_kind, actor_id FROM operator_review_events WHERE run_id = %s AND id = ANY(%s)",
                    (run_id, list(marked)),
                )
                typed = cursor.fetchall()
                if {int(row[0]) for row in typed} != marked.keys():
                    raise OperatorStoreError('Missing durable review principal')
                for event, kind, identity in typed:
                    request = marked[int(event)]
                    if kind == 'HUMAN' and identity == request['reviewer'].strip(' '):
                        continue
                    if (kind, identity) == (request.get('actor_kind'), request.get('actor_id')):
                        actors[int(event)] = {'actorKind': kind, 'actorId': identity}
                    elif kind == 'AI_AGENT':
                        raise OperatorStoreError('Agent review principal differs from the immutable request')
            return [{"decisionId": int(row[0]), "revisionSha256": row[1], "targetKey": row[2],
                     "runId": run_id, "action": row[3]["action"], "reviewer": row[3]["reviewer"],
                     **actors.get(int(row[0]), {'actorKind': 'HUMAN', 'actorId': row[3]['reviewer'].strip()}
                                  if 'carried_from' in row[3] else {}),
                     **({'agentApprovalProject': row[3].get('agent_approval_project'),
                         'agentPrimaryImageSha256': row[3].get('agent_primary_image_sha256')}
                        if actors.get(int(row[0]), {}).get('actorKind') == 'AI_AGENT' else {}),
                     "reason": row[3]["reason"], "idempotencyKey": row[3]["idempotency_key"],
                     "correctedValue": row[3].get("corrected_value"), "pdfMapping": row[3].get("pdf_mapping"),
                     **({'correctionProof': row[3]['correction_proof']} if row[3].get('correction_proof') is not None else {}),
                     **({'sourceApplicability': row[3]['source_applicability']} if row[3].get('source_applicability') is not None else {}),
                     **({'sourceVerification': row[3]['source_verification']} if row[3].get('source_verification') is not None else {}),
                     **({'carriedFrom': row[3]['carried_from'], 'carriedAt': row[4].isoformat()}
                        if 'carried_from' in row[3] else {}),
                     **({'correctionSnapshot': historical_snapshot(row[5], row[1], row[2], row[3].get('correction_proof'))}
                        if row[5] is not None else {}),
                     "createdAt": row[3].get('carried_from', {}).get('originalCreatedAt', row[4].isoformat())}
                    for row in rows]

    def read_run(self, run_id):
        from product_mvp.operator.final_values import RELEASE

        with self.connect() as connection, ExitStack() as evidence_memos:
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            if RELEASE.fullmatch(run_id):
                from product_mvp.evidence.pdf_read_scope import pdf_read_scope
                from product_mvp.evidence.retained import retained_archive_read_scope
                from product_mvp.operator.agent_text_evidence import retained_quote_read_scope

                evidence_memos.enter_context(pdf_read_scope())
                evidence_memos.enter_context(retained_archive_read_scope())
                evidence_memos.enter_context(retained_quote_read_scope())
            return self._read_run(connection, run_id, _repeatable=True)

    def _read_run(self, connection, run_id, *, _plan_scope=None, _repeatable=False):
        """Reuse the caller's selected runtime and repeatable-read snapshot."""
        base_guard = _FinalBaseGuard(connection, run_id) if _repeatable else None
        envelope = self._envelope(connection, run_id,
            **({'_plan_scope':_plan_scope} if _plan_scope is not None else {}),
            **({'_base_guard':base_guard} if base_guard is not None else {}))
        result = decorate(envelope, self._events(connection, run_id))
        from product_mvp.operator.workflow import queue_events
        from product_mvp.operator.review_queue import project as project_queue
        read_queue_events=queue_events(connection, run_id)
        result['reviewQueue'] = project_queue(result, read_queue_events)
        # Legacy JSONL is deliberately not imported or treated as approval.
        result["legacyDecisions"] = self.reports.list_decisions(run_id)
        # Draft history is not part of source revision hashing and never promotes fields.
        drafts=[]
        for request_id,state,metadata,payload,cost in connection.execute("""SELECT r.id,r.status,r.metadata,r.result,u.cost_usd
            FROM ai_draft_requests r LEFT JOIN api_usage u ON u.id=r.usage_id
            WHERE r.metadata->'authorization'->>'runId'=%s ORDER BY r.id""",(run_id,)):
            auth=metadata.get('authorization') or {}
            ids=sorted(e['decisionId'] for k,e in result['currentDecisions'].items()
                       if e['action']=='APPROVE' and result['reviewTargets'].get(k,{}).get('rowId')==auth.get('rowId')
                       and result['reviewTargets'][k].get('canApprove')
                       and e.get('revisionSha256') == result['reviewRevision'])
            from product_mvp.operator.text_brand_rules import authorization_current
            current=(auth.get('reviewRevision')==result['reviewRevision'] and ids==auth.get('decisionIds')
                     and authorization_current(result, auth))
            stopped=any(e['action'] in {'STOP','REJECT'} and result['reviewTargets'].get(k,{}).get('kind') in {'RUN','ROW'}
                        and result['reviewTargets'][k].get('rowId') in (None,auth.get('rowId')) for k,e in result['currentDecisions'].items())
            drafts.append({'requestId':request_id,'status':state if current and not stopped else 'STALE',
                           'storedStatus':state,'rowId':auth.get('rowId'),'result':payload,'costUsd':str(cost) if cost is not None else None,'readyForExport':False})
        result['aiDrafts']=drafts
        if not result.get('reportKind') == 'FINAL_REVIEW':
            from product_mvp.operator.final_values import binding, source_options, physical_value_allowed
            result['finalSourceBinding'] = binding(result)
            result['finalVersions'] = sorted(p.stem for p in (self.reports.root / 'final-values').glob(run_id + '-release-*.json'))
            result['finalSourceOptions'] = {row['rowId']: {'facts': source_options(result, row)[0], 'assets': source_options(result, row)[1]} for row in result['rows']}
            from product_mvp.operator.corrections import options as correction_options
            for row in result['rows']:
                result['finalSourceOptions'][row['rowId']]['corrections'] = correction_options(result, row)
                from product_mvp.operator.source_applicability import options as reviewed_options
                reviewed = reviewed_options(result, row)
                result['finalSourceOptions'][row['rowId']]['reviewedFacts'] = reviewed
                result['finalSourceOptions'][row['rowId']]['facts'].update(reviewed)
                from product_mvp.operator.specification_draft import build
                from product_mvp.operator.corrections import final_facts
                row['specificationDraft'] = build(result, row, final_facts(result, row))
            if not _OMIT_MEDIA_PROPOSALS.get():
                from product_mvp.operator.media_choices import media_proposals
                result['mediaProposals'] = media_proposals(result, self.reports.root.parent)
            from product_mvp.fields.specification import build_specification_preview
            from product_mvp.fields.measurements.physical import build_measurement_preview, build_reviewed_measurements
            result['physicalFinalChoices'] = []
            result['accessoriesFinalChoices'] = []
            allowed_physical = {c['fieldName'] for c in result.get('inputColumns', [])
                                if c.get('selection') == 'yes' and c.get('canPropose') is True
                                and c.get('automation') not in {'M', 'PRESERVE'} and not c.get('immutable')}
            for row in result['rows']:
                from product_mvp.fields.accessories.resolver import reviewed_resolution
                if 'Accessories' in allowed_physical:
                    try:
                        reviewed_resolution(result, row)
                        result['accessoriesFinalChoices'].append({'rowId': row['rowId'], 'field': 'Accessories', 'kind': 'ACCESSORIES'})
                    except ValueError:
                        pass
                row['specificationPreview'] = build_specification_preview(row, project_id=result.get('projectId', ''))
                row['physicalMeasurements'] = build_measurement_preview(row)
                row['unitOfMeasure'] = row['physicalMeasurements']['unitOfMeasure']
                facts, _, _, eligible = source_options(result, row)
                physical = build_reviewed_measurements(row, facts.values(), identity_approved=eligible)
                row['physicalFinalPreview'] = {k: physical[k] for k in ('status', 'values', 'blockingIssues', 'derivation', 'weightDecision')}
                row['physicalFinalPreview']['values'] = {name: value if physical_value_allowed(result, name, value) else None
                    for name, value in physical['values'].items()}
                if eligible:
                    result['physicalFinalChoices'].extend({'rowId': row['rowId'], 'field': name, 'kind': 'PHYSICAL'}
                        for name, value in physical['values'].items() if value is not None and name in allowed_physical
                        and physical_value_allowed(result, name, value))
        try:
            member = self._require_current_member(connection, run_id, envelope, head=True, _base_guard=base_guard,
                **({'_plan_scope': _plan_scope} if _plan_scope is not None else {}))
            if member is not None:
                result['selection']=member['selection'];result['currentAuthority']=True;result['currentActionsAvailable']=True
                if result.get('reportKind') != 'FINAL_REVIEW':
                    from product_mvp.operator.al30_estimate_records import PROJECT, RUN, estimate_options
                    result['physicalFinalChoices'].extend(estimate_options(connection, result, allowed_physical))
                    if (run_id == RUN and result.get('projectId') == PROJECT and 'Unit of Measure' in allowed_physical):
                        from product_mvp.inputs.cell_scope import allows, row_scope
                        from product_mvp.operator.al30_owner_unit import KIND, owner_unit
                        for row in result['rows']:
                            if not allows(row_scope(row), 'Unit of Measure') or row['unitOfMeasure']['status'] == 'HOLD':
                                continue
                            choice = {'rowId':row['rowId'],'field':'Unit of Measure','kind':KIND}
                            try:
                                _, proof = owner_unit(result, row, choice)
                            except ValueError:
                                continue
                            row['ownerUnitOption'] = proof
                            result['physicalFinalChoices'].append(choice)
        except OperatorConflictError as error:
            result['currentAuthority']=False;result['currentAuthorityReason']=str(error)
            result['historical']=True;result['currentActionsAvailable']=False
            for target in result.get('reviewTargets',{}).values():
                for key in ('canApprove','canCorrect','canApproveInGroup','canReject','canDefer','canResume','canExclude','canRestore'):target[key]=False
            for row in result.get('rows',[]):
                for name in ('rowNotFound','rowLeaveEmpty'):
                    if name in row:
                        row[name]=dict(row[name]);row[name]['canMarkNotFound' if name=='rowNotFound' else 'canLeaveEmpty']=False
            result['reviewQueue']=project_queue(result,read_queue_events)
        from product_mvp.operator.agent_import import project_review_annotations
        project_review_annotations(connection, result)
        from product_mvp.collection.search.examination import project as project_examination
        project_examination(result, envelope.get('_rowNotFoundAuthority', {}))
        from product_mvp.operator.origin_circuit_display import project as project_origin_circuit
        project_origin_circuit(connection, result, envelope.get('_rowNotFoundAuthority', {}))
        coverage = envelope.get('_retainedDocumentCoverage', {}) if result.get('currentAuthority') is True else {}
        for row in result.get('rows', []):
            row.pop('documentCoverageStatus', None)
            if (row['rowId'] in coverage and not row.get('rowLeaveEmpty', {}).get('valid')
                    and not row.get('rowNotFound', {}).get('valid')):
                row['documentCoverageStatus'] = coverage[row['rowId']]
            row.pop('pageFilesStatus', None)
            if result.get('reportKind') == 'FINAL_REVIEW':
                from product_mvp.operator.page_files import final_notice
                if label := final_notice(result, row):
                    row['pageFilesStatus'] = {'label': label}
        return result

    def create_final_version(self, run_id, expected, choices):
        from product_mvp.operator.final_values import save_proposal, RELEASE
        if RELEASE.fullmatch(run_id) or not re.fullmatch(r'.+-runtime-[1-9][0-9]*', run_id):
            raise OperatorStoreError('Final versions require a base runtime run')
        # No DB writes or network calls. A concurrent source change makes this
        # immutable proposal stale at read/approval/export, never silently current.
        from product_mvp.operator.revision_store import verify_run_revisions_full
        with self.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            report = self._read_run(connection, run_id, _repeatable=True)
            verify_run_revisions_full(connection, run_id, project_id=report['projectId'])
            from product_mvp.operator.al30_estimate_records import check_def54_final_selection, check_weight815_final_selection
            try:
                check_def54_final_selection(connection, report, choices)
                check_weight815_final_selection(connection, report, choices)
            except ValueError as error:
                raise OperatorStoreError(str(error)) from None
            from product_mvp.operator.html_boundary import resolve_proof
            boundary = resolve_proof(connection, report, getattr(self.settings, 'collection_storage_root', None))
            from product_mvp.operator.variant_object_proof import required as variant_required
            from product_mvp.operator.html_boundary import resolve_variant_proof as resolve_variant
            variant = (resolve_variant(connection, report, getattr(self.settings, 'collection_storage_root', None))
                if any(variant_required(report)) else None)
            from product_mvp.operator.specification_pairs import load_pair_authority
            spec_pairs = load_pair_authority(connection, report, self.reports.root.parent, choices)
            from product_mvp.operator.agent_measurement_records import load as load_measurements
            from product_mvp.operator.agent_measurements import CHOICE
            if any(isinstance(c, dict) and c.get('kind') == CHOICE for c in choices):
                try:
                    load_measurements(connection, report, self.reports.root.parent, choices)
                except (ValueError, KeyError, TypeError) as error:
                    raise OperatorStoreError(str(error)) from None
            from product_mvp.operator.photo_work import load as load_photo_work
            photo_work = load_photo_work(connection, report['projectId'])
        if report.get('currentAuthority') is False:
            raise OperatorConflictError(report.get('currentAuthorityReason','AUTHORITY_NOT_CURRENT'))
        final_id = save_proposal(self.reports.root.parent, report, expected, choices,
            html_boundary_proof=boundary, variant_object_proof=variant, photo_work=photo_work,
            **({'spec_pair_authority': spec_pairs} if spec_pairs is not None else {}))
        from product_mvp.operator.final_values import is_m01_report, register_final_version, binding
        if is_m01_report(report):
            with self.connect() as connection:
                connection.execute('SET TRANSACTION ISOLATION LEVEL SERIALIZABLE')
                connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,11))", (run_id,))
                envelope = self._envelope(connection, run_id)
                current = self._require_current_member(connection,run_id,envelope)
                live = decorate(envelope, self._events(connection, run_id))
                if binding(live) != expected:
                    raise OperatorConflictError('Source review changed during final preparation')
                register_final_version(connection, report['projectId'], current['adapterRunId'], final_id)
        return {'runId': final_id, 'readyForExport': False}

    def append_decision(self, *, run_id: str, actor: ReviewActor | None = None, **request: Any):
        from product_mvp.operator.actor import bind_actor
        if 'carried_from' in request:
            raise OperatorStoreError('Carry provenance is owned by the local successor command')
        request = bind_actor(request, actor)
        _review_run_id(run_id, "run_id")
        _safe_id(request["idempotency_key"], "idempotency_key")
        # The new optional HTTP field must not change the identity of an older
        # request on a retry after upgrade. Existing nullable fields stay exact.
        if request.get('correction_proof') is None:
            request.pop('correction_proof', None)
        if request.get('source_applicability') is None:
            request.pop('source_applicability', None)
        with self.connect() as connection:
            with connection.cursor() as cursor:
                repeatable = connection.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
                if repeatable:
                    cursor.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
                cursor.execute("SET LOCAL lock_timeout = '5s'")
                cursor.execute("SET LOCAL statement_timeout = '30s'")
                # All review requests for this run are serialized across processes.
                cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 11))", (run_id,))
            return self._append_decision_locked(connection, run_id, request, repeatable=repeatable, _explicit_actor=actor)

    def _append_decision_locked(self, connection, run_id, request, *, repeatable, _final_batch_envelope=None, _explicit_actor=None):
        from product_mvp.operator.actor import journal_request, same_request

        with connection.cursor() as cursor:
            cursor.execute("SELECT request_payload FROM operator_review_events WHERE run_id = %s AND idempotency_key = %s", (run_id, request["idempotency_key"]))
            replay = cursor.fetchone()
            if replay is not None:
                saved = replay[0]
                event = None
                if 'actor_kind' in saved or 'actor_id' in saved:
                    event = next(e for e in self._events(connection, run_id)
                                 if e["idempotencyKey"] == request["idempotency_key"])
                    if 'actorKind' not in event:
                        saved = {key: value for key, value in saved.items() if key not in ('actor_kind', 'actor_id')}
                if not same_request(saved, request):
                    raise OperatorConflictError("Idempotency key already used for different content")
                if event is None:
                    event = next(e for e in self._events(connection, run_id)
                                 if e["idempotencyKey"] == request["idempotency_key"])
                # A retry returns the original event, not a new current approval.
                return {"actorKind": request['actor_kind'], "actorId": request['actor_id'],
                        **event, "idempotentReplay": True}
            from product_mvp.operator.revision_store import RevisionWriter
            revision_writer = RevisionWriter(connection, run_id)
            if _final_batch_envelope is None:
                base_guard = _FinalBaseGuard(connection, run_id) if repeatable else None
                envelope = self._envelope(connection, run_id,
                    **({'_base_guard':base_guard} if base_guard is not None else {}))
                self._require_current_member(connection,run_id,envelope,head=True, _base_guard=base_guard)
            else:
                envelope = _final_batch_envelope
                if (not repeatable or envelope['report'].get('runId') != run_id
                        or envelope['report'].get('reportKind') != 'FINAL_REVIEW'
                        or envelope['reviewTargets'].get(request['target_key'], {}).get('kind') != 'FINAL_FIELD'
                        or request['action'] not in ('APPROVE', 'REJECT') or request['actor_kind'] != 'AI_AGENT'):
                    raise OperatorConflictError('Expected a locked FINAL_FIELD agent decision')
            from product_mvp.operator.corrections import project
            review_events = self._events(connection, run_id)
            targets, candidates = project(envelope, review_events)
            target = targets.get(request['target_key'], {})
            decision_envelope = candidates.get(request['target_key'], envelope)
            if target.get('kind') == 'CORRECTION' and not target.get('parentCurrent'):
                raise OperatorConflictError('Correction parent changed; reload before deciding')
            from product_mvp.operator.actor import require_owner_approval
            require_owner_approval(target, request['action'], request['reviewer'], _explicit_actor)
            from product_mvp.operator.description_spans import require_approval as require_span_approval
            try:
                require_span_approval(target, request)
            except ValueError as error:
                raise OperatorStoreError(str(error)) from error
            validate_request(decision_envelope, request, review_events=review_events)
            if target.get('kind') == 'SOURCE_APPLICABILITY' and request['action'] == 'APPROVE':
                from product_mvp.operator.source_applicability import validate_applicability
                validate_applicability(envelope, target, request.get('source_applicability'), self.reports.root.parent)
            cursor.execute("SELECT id, action, revision_sha256 FROM operator_review_events WHERE run_id = %s AND target_key = %s ORDER BY id DESC LIMIT 1", (run_id, request["target_key"]))
            previous = cursor.fetchone()
            latest_id = int(previous[0]) if previous else None
            if request.get("expected_decision_id") != latest_id:
                raise OperatorConflictError("Another decision changed this target; reload before deciding")
            if previous and previous[1] == "CORRECT" and previous[2] == envelope["revisionSha256"] and request["action"] == "APPROVE":
                raise OperatorConflictError("Correction needs a revised evidence-bound candidate; approving here would approve the old value")
            if request['action'] == 'APPROVE':
                require_retained_approval(target, self.reports.root.parent, envelope=decision_envelope,
                                          connection=connection)
            revision_writer.seal(decision_envelope, project_id=envelope["report"]["projectId"])
            payload = journal_request(request)
            if 'actor_kind' in payload:
                cursor.execute("INSERT INTO operator_review_events(run_id, revision_sha256, target_key, action, reviewer, reason, idempotency_key, request_payload, actor_kind, actor_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                               (run_id, decision_envelope["revisionSha256"], request["target_key"], request["action"], request["reviewer"], request["reason"], request["idempotency_key"], Jsonb(payload), request['actor_kind'], request['actor_id']))
            else:
                cursor.execute("INSERT INTO operator_review_events(run_id, revision_sha256, target_key, action, reviewer, reason, idempotency_key, request_payload) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                               (run_id, decision_envelope["revisionSha256"], request["target_key"], request["action"], request["reviewer"], request["reason"], request["idempotency_key"], Jsonb(payload)))
            event_id = int(cursor.fetchone()[0])
            event = next(e for e in self._events(connection, run_id, event_id=event_id) if e["decisionId"] == event_id)
            return {**event, "idempotentReplay": False}

    def append_review_group(self, *, run_id, actor: ReviewActor | None = None, **request):
        from product_mvp.operator.workflow import group
        from product_mvp.operator.actor import bind_actor
        return group(self, run_id, bind_actor(request, actor), explicit_actor=actor)

    def append_queue_event(self, *, run_id, **request):
        from product_mvp.operator.workflow import queue
        return queue(self, run_id, request)
