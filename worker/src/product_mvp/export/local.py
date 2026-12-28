"""Read-only, revision-bound local CSV/ZIP export. Never promotes row state.

The CLI trusts PostgreSQL projections, not user-authored approval JSON. A plan
token is an explicit release confirmation, not a replacement for field review.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
import csv
import hashlib
import io
import json
import os
import re
import tempfile
import zipfile
import unicodedata
from decimal import Decimal, InvalidOperation
from pathlib import Path, PurePath

from product_mvp.adapter_contract import AssetKind
from product_mvp.evidence.validation import validate_asset_bytes
from product_mvp.operator.review import digest, decorate
from product_mvp.operator import name_only_description
from product_mvp.fields.text.policy import VERSION as TEXT_POLICY_VERSION
from product_mvp.fields.product_html import validate_content
from product_mvp.evidence.images import POLICY as IMAGE_POLICY, prepare_image, ImageProcessingError
from product_mvp.fields.measurements.policy import POLICY as MEASUREMENT_POLICY, FIELDS as PHYSICAL, precision_issue
from product_mvp.fields.automatic import decisions as automatic_decisions, VERSION as AUTOMATION_VERSION
from product_mvp.fields.box_qty import blank_input, effective_scope as box_qty_scope, inspect_customer_input
from product_mvp.fields.unit_of_measure import build_unit_of_measure_preview

from product_mvp.fields.value_format import CsvCellBlocked, ExportBlocked, MEDIA_NAMES, MEDIA_NAMES_V2, SHA, cell_text, csv_cell_text, media_references, safe_filename, media_output_name
from product_mvp.evidence.media import asset_body, MAX_ASSET

VERSION = 'LOCAL_EXPORT_V9_ARCHIVE_FIELDS'
MAX_PACKAGE = 500 * 1024 * 1024
MEDIA_FIELDS = {'Image', 'Images', 'Datasheets'}


def _m01_preserved_positions(schema, contract, variant_columns):
    """Only verified M01 unmapped preserve bindings bypass legacy name keys."""
    positions = set()
    for column in schema['columns']:
        if column.get('canonicalField') is not None or column['columnIndex'] in variant_columns:
            continue
        try:
            owner = schema['m01']; ref = owner['preparedTaskRef']
            index = column['columnIndex']
            bound = owner['columnPolicy']['bindings'][index-1]
            policy_column = contract['columns'][index-1]
            policy = policy_column['fieldPolicy']
            if (owner.get('cellScopeFormat') != 'M01_CELL_SCOPE_V1'
                    or not ref['taskId'] or not ref['snapshotId']
                    or not SHA.fullmatch(ref['manifestSha256']) or not SHA.fullmatch(ref['snapshotHash'])
                    or not SHA.fullmatch(owner['columnPolicy']['hash'])
                    or len(owner['columnPolicy']['bindings']) != len(schema['columns'])
                    or any(column[key] != bound[key] or column[key] != policy_column[key]
                           for key in ('columnIndex', 'rawHeader', 'canonicalField'))
                    or bound['effectiveRole'] != 'PRESERVE_ONLY'
                    or column['selectionMode'] != 'service' or column['automationMode'] != 'PRESERVE'
                    or column['immutable'] is not True
                    or any(column.get(key) is not False for key in ('canPropose', 'aiWriteAllowed', 'humanWriteAllowed'))
                    or any(column.get(key, False) is not False for key in ('writable', 'canWriteAfterApproval'))
                    or policy_column['selected'] != 'service'
                    or policy.get('evidenceRequired') is not False
                    or any(policy.get(key) != value for key, value in {
                        'automation': 'PRESERVE', 'requirement': 'PRESERVE',
                        'missingValueAction': 'PRESERVE', 'generator': 'NONE'}.items())):
                raise ValueError('Unverified preserve binding')
            positions.add(index)
        except (KeyError, TypeError, ValueError, IndexError):
            raise ExportBlocked('UNKNOWN_OR_DUPLICATE_COLUMN') from None
    return positions


def _lost_cell_error(frozen, index):
    """A mapped cell the system does not fill: an error or unreadable content is stored as a plain empty value."""
    from product_mvp.inputs.intake.cells import CellSnapshot, classify_cell
    try:
        cell = classify_cell(CellSnapshot.from_google(frozen['cellRefs'][index-1]['cell'], frozen['sourceRow'], index))
        return cell.value is None and cell.occupied
    except (KeyError, TypeError, ValueError, IndexError):
        return False  # Inputs frozen without raw cells keep their earlier behaviour.


def _shown_number(value, captured):
    """Keep the customer's look of a date, or of a number when that look loses nothing: 00123, $5.00, 50%."""
    shown = captured.formatted_value
    if type(value) not in (int, float) or not isinstance(shown, str) or not shown.strip():
        return value
    if (captured.effective_number_format or captured.user_number_format or {}).get('type') in {'DATE', 'TIME', 'DATE_TIME'}:
        return shown  # The stored number is only a count of days.
    if shown.lstrip().startswith(('=', '+', '-', '@')):
        return value  # The look alone would close the CSV.
    if type(value) is int and value >= 0 and re.fullmatch(r'[0-9][0-9 ()-]*-[0-9 ()-]*[0-9]', shown.strip()):
        return shown if re.sub(r'[^0-9]', '', shown).lstrip('0') == str(value) else value  # 0-12345-67890-5
    digits = re.findall(r'[0-9](?:[0-9., \u00a0\u202f]*[0-9])?', shown)
    if value < 0 or len(digits) != 1 or re.fullmatch(r'(?:0|[1-9][0-9]*)(?:[., \u00a0\u202f][0-9]+)*', shown.strip()):
        return value
    plain, scale = re.sub(r'[ \u00a0\u202f]', '', digits[0]), 100 if '%' in shown else 1
    if re.fullmatch(r'[0-9]{1,3}(?:[.,][0-9]{3})+', plain):
        return value  # 1,234 is a thousand in one country and a fraction in another; the CSV cannot say which.
    # Either separator may be the decimal one; an exact match is required in any case.
    readings = {plain.replace(',', ''), plain.replace('.', '').replace(',', '.')}
    exact = any(re.fullmatch(r'[0-9]+(?:\.[0-9]+)?', text) and Decimal(text) == Decimal(str(value)) * scale for text in readings)
    return shown if exact else value


def _preserved_number(frozen, index, value):
    from product_mvp.inputs.intake.cells import CellSnapshot
    try:
        return _shown_number(value, CellSnapshot.from_google(frozen['cellRefs'][index-1]['cell'], frozen['sourceRow'], index))
    except (KeyError, TypeError, ValueError, IndexError):
        return value  # Inputs frozen without raw cells keep their earlier behaviour.


def _m01_preserved_cell(schema, frozen, scope, row, column, cell):
    from product_mvp.inputs.intake.cells import CellSnapshot, classify_cell
    try:
        index = column['columnIndex']; owner = schema['m01']
        if (scope is None or scope['preparedTaskRef'] != owner['preparedTaskRef']
                or frozen['sourceRow'] != row['sourceRow'] or frozen['partText'] != row['partNumber']
                or frozen['source'] != {key: owner['source'][key] for key in ('spreadsheetId', 'sheetId')}
                or any(goal['columnIndex'] == index for goal in scope['goals'])
                or len(frozen['cellRefs']) != len(schema['columns'])):
            raise ValueError('Preserved scope changed')
        ref = frozen['cellRefs'][index-1]
        captured = CellSnapshot.from_google(ref['cell'], row['sourceRow'], index)
        assessment = classify_cell(captured)
        value = assessment.value
        kind = ('formula' if captured.formula is not None else 'boolean' if type(value) is bool
                else 'number' if type(value) in (int, float) else 'blank' if value is None
                else 'text' if isinstance(value, str) else 'unavailable')
        if (captured.to_payload() != ref or digest(cell) != digest({'columnIndex': index, 'rawHeader': column['rawHeader'],
                'value': value, 'valueType': kind}) or captured.formula is not None
                or captured.error is not None or assessment.issues):
            raise ValueError('Preserved input changed or unavailable')
    except (KeyError, TypeError, ValueError, IndexError):
        raise ExportBlocked('M01_CELL_SCOPE_BINDING_FAILED') from None
    return cell_text(_shown_number(value, captured))


def prepare(report,schema,inputs,contract,final=None,*,storage_root=None,variant_object_proof=None,spec_pair_authority=None,photo_work=None):
    from contextlib import ExitStack
    from product_mvp.operator.html_boundary import VERSION,verified_context
    from product_mvp.operator.store import OperatorStoreError
    from product_mvp.operator.source_review import binding
    from product_mvp.operator.source_binding import _BindingScope
    binding_scope = _BindingScope(report)
    from product_mvp.operator.final_values import RELEASE
    boundary=None;invalid=False
    with ExitStack() as operation:
        from product_mvp.operator.variant_object_proof import context_for, final_context
        variant_guard=final_context(report,final.get('proposal',{}),variant_object_proof) if final is not None else None
        variant=(variant_guard.get('verified') if variant_guard is not None else context_for(report,variant_object_proof))
        if variant is not None:operation.callback(variant.close)
        if final is not None and ('htmlBoundaryPolicyVersion' in final.get('proposal',{})
                or 'htmlBoundaryProof' in final.get('proposal',{})):
            try:
                release=RELEASE.fullmatch(str(final.get('runId','')))
                if (release is None or release[2]!=digest(final['proposal'])
                        or final.get('htmlBoundaryPolicyVersion')!=VERSION
                        or final['proposal'].get('htmlBoundaryPolicyVersion')!=VERSION
                        or final.get('htmlBoundaryProof')!=final['proposal'].get('htmlBoundaryProof')):
                    raise ValueError('HTML_BOUNDARY_PROOF_INVALID')
                current=final['proposal'].get('source')==binding_scope.get(report, binding)
                checked=operation.enter_context(verified_context(report,final['htmlBoundaryProof'],
                    source_binding=final['proposal'].get('source'),require_current_facts=current))
                if current:boundary=checked
            except (KeyError,TypeError,ValueError,OperatorStoreError):invalid=True
        return _prepare(report,schema,inputs,contract,final,storage_root=storage_root,
            boundary=boundary,boundary_invalid=invalid,_binding_scope=binding_scope,variant=variant,
            spec_pair_authority=spec_pair_authority,photo_work=photo_work)


def _prepare(report,schema,inputs,contract,final=None,*,storage_root=None,boundary=None,boundary_invalid=False,_binding_scope=None,variant=None,spec_pair_authority=None,photo_work=None):
    """Pure fail-closed planning. Inputs come from one DB snapshot in load_state."""
    from product_mvp.operator.source_binding import _BindingScope
    binding_scope = _binding_scope if _binding_scope is not None else _BindingScope(report)
    issues, output, provenance, files, external, box_qty_exceptions = [], [], [], {}, [], []
    allocated_names = {}
    retained_media_names = {}
    from product_mvp.operator.al30_retained_media import KIND as RETAINED_MEDIA_KIND, METHOD as RETAINED_MEDIA_METHOD
    inherited_replay = {}
    def issue(code, row=None, field=None):
        issues.append({'code': code, 'rowId': row, 'field': field})
    if report.get('decisionBackend') != 'POSTGRESQL' or not SHA.fullmatch(report.get('reviewRevision', '')):
        issue('CURRENT_DB_REVIEW_REQUIRED')
    if report.get('adapterRunStatus') not in {'SUCCEEDED', 'WAITING_FOR_APPROVAL'}:
        issue('ADAPTER_RUN_NOT_FINISHED')
    if contract.get('decision') != 'CONTRACT_VALID':
        issue('FIELD_CONTRACT_NOT_VALID')
    if contract.get('projectContextSha256') and contract['projectContextSha256'] != report.get('context', {}).get('sha256'):
        issue('PROJECT_CONTEXT_CHANGED')
    if contract.get('boxQtyPolicy', {'mode': 'PRESERVE'}) != report.get('boxQtyPolicy', {'mode': 'PRESERVE'}):
        issue('BOX_QTY_SCOPE_CHANGED')
    if contract.get('sourcePolicy') != report.get('sourcePolicy'):
        issue('SOURCE_POLICY_CHANGED')
    box_scope = box_qty_scope(contract.get('boxQtyPolicy'))
    if schema.get('mappingVersion') and schema['mappingVersion'] != contract.get('registryVersion'):
        issue('RULE_REGISTRY_CHANGED')
    columns = schema['columns']
    if not columns or [c['columnIndex'] for c in columns] != list(range(1, len(columns) + 1)):
        raise ExportBlocked('POSITIONAL_SCHEMA_INVALID')
    headers = [c['rawHeader'] for c in columns]
    from product_mvp.fields.variants.policy import VariantPolicy, column_identity
    variant_columns = {}
    if contract.get('variantsPolicy'):
        try:
            vp = VariantPolicy.model_validate(contract['variantsPolicy'])
            vp.validate_headers(headers, str(report.get('inputSnapshotId')))
            variant_columns = {p: column_identity(vp.snapshot_id, p, h) for p, h in
                [(vp.variants_column_index, vp.variants_raw_header), *[(a.column_index, a.raw_header) for a in vp.attributes]]}
            if any(c.get('columnId') != variant_columns[c['columnIndex']] for c in contract['columns']
                   if c['columnIndex'] in variant_columns):
                raise ValueError('Positional contract changed')
        except (ValueError, KeyError, TypeError):
            raise ExportBlocked('VARIANT_POSITIONAL_CONTRACT_INVALID') from None
    # Keep every mapped column physically distinct; all other collision guards
    # retain their previous behavior. A name alone never enables this exception.
    names = [variant_columns.get(c['columnIndex'], c.get('canonicalField')) for c in columns]
    header_keys = [variant_columns.get(c['columnIndex'], c['rawHeader']) for c in columns]
    preserved_positions = _m01_preserved_positions(schema, contract, variant_columns)
    mapped_names = [name for column, name in zip(columns, names, strict=True)
                    if column['columnIndex'] not in preserved_positions]
    header_groups = {}
    for column, key in zip(columns, header_keys, strict=True):
        header_groups.setdefault(key, set()).add(column['columnIndex'])
    if box_scope == 'FILL' and 'Box Qty' not in names:
        issue('BOX_QTY_COLUMN_ABSENT')
    if (any(len(group) > 1 and not group <= preserved_positions for group in header_groups.values())
            or None in mapped_names or len(set(mapped_names)) != len(mapped_names)
            or names.count('Part #') != 1 or len(contract['columns']) != len(columns)):
        raise ExportBlocked('UNKNOWN_OR_DUPLICATE_COLUMN')
    for old, new in zip(columns, contract['columns'], strict=True):
        if (old['columnIndex'], old['rawHeader'], old['canonicalField'], old['selectionMode']) != (
                new['columnIndex'], new['rawHeader'], new['canonicalField'], new['selected']):
            issue('SCHEMA_POLICY_CHANGED')
    for header in headers:
        cell_text(header)
    targets, decisions = report.get('reviewTargets', {}), report.get('currentDecisions', {})
    approved = {k: e for k, e in decisions.items() if e.get('action') == 'APPROVE'
                and targets.get(k, {}).get('canApprove')
                and e.get('revisionSha256') == report.get('reviewRevision')}
    from product_mvp.operator.source_review import binding
    final_ok = False
    if final is not None:
        final_ok = (final.get('decisionBackend') == 'POSTGRESQL' and final.get('reportKind') == 'FINAL_REVIEW'
                    and final.get('sourceCurrent') is True and final.get('sourceBinding') == binding_scope.get(report, binding)
                    and final.get('proposalSourceBinding') == binding_scope.get(report, binding))
        if not final_ok:
            issue('FINAL_SOURCE_REVIEW_CHANGED')
    from product_mvp.operator.agent_policy import improperly_attributed_decisions
    for target in improperly_attributed_decisions(report):
        issue('AGENT_APPROVAL_OUTSIDE_SCOPE', target.get('rowId'), target.get('label'))
    if final_ok:
        for target in improperly_attributed_decisions(final, base=report, spec_pair_authority=spec_pair_authority):
            issue('AGENT_APPROVAL_OUTSIDE_SCOPE', target.get('rowId'), target.get('label'))
    if not report.get('rows') or len(report['rows']) > 5000:
        issue('INVALID_EXPORT_ROW_COUNT')
    if len({r['rowId'] for r in report['rows']}) != len(report['rows']) or set(inputs) != {r['rowId'] for r in report['rows']}:
        raise ExportBlocked('RUN_INPUT_SCOPE_MISMATCH')
    from product_mvp.operator.variant_handoff import export_decisions
    variant_decisions, variant_issues = export_decisions(report, contract, inputs, final)
    for code in variant_issues:
        issue(code)
    agent_approvals_by_row = {}
    carried_decisions_by_row = {}
    decision_sets = ((targets, decisions),)
    if final_ok:
        decision_sets += ((final.get('reviewTargets', {}), final.get('currentDecisions', {})),)
    for targets_by_key, active in decision_sets:
        for key, event in active.items():
            target = targets_by_key.get(key, {})
            if event.get('carriedFrom') and target.get('rowId'):
                carried_decisions_by_row.setdefault(target['rowId'], []).append({
                    'decisionId': event['decisionId'], 'actorKind': event['actorKind'], 'actorId': event['actorId'],
                    'kind': target['kind'], 'label': target['label'], 'action': event['action'],
                    'carriedFrom': event['carriedFrom'],
                })
                continue
            if event.get('action') != 'APPROVE' or event.get('actorKind') != 'AI_AGENT':
                continue
            if target.get('rowId') and target.get('canApprove'):
                agent_approvals_by_row.setdefault(target['rowId'], []).append({
                    'decisionId': event['decisionId'], 'actorKind': 'AI_AGENT', 'actorId': event['actorId'],
                    'kind': target['kind'], 'label': target['label'],
                })
    from product_mvp.operator import unconfirmed
    selected_policies = {c['canonicalField']: c['fieldPolicy'] for c in contract['columns'] if c['selected'] == 'yes'}
    watched = unconfirmed.replay(report, (final or {}).get('proposal', {}), selected_policies)
    if watched is None:
        issue('EMPTY_SOURCE_PROOF_STALE_OR_REJECTED')
        watched = {}
    unconfirmed_cells = []
    not_found_rows, row_notes, left_empty_rows, stale_resolved, empty_source_cells = [], [], [], [], []
    for row in report['rows']:
        rid = row['rowId']
        from product_mvp.inputs.cell_scope import scope_for_row, row_scope, allows
        scope = scope_for_row(schema, inputs[rid]['inputSnapshot']['m01']) if 'm01' in schema else None
        if (row_scope(row) != scope or inputs[rid]['inputSnapshot'].get('m01CellScope') != scope):
            raise ExportBlocked('M01_CELL_SCOPE_BINDING_FAILED')
        for key, event in decisions.items():
            target = targets.get(key, {})
            if target.get('rowId') in (None, rid) and target.get('kind') in {'RUN', 'ROW'} and event.get('action') in {'STOP', 'REJECT'}:
                issue('OPERATOR_STOP_OR_REJECTION', rid)
        verified_retained_media = set()
        if final is not None:
            for key, event in final.get('currentDecisions', {}).items():
                target = final.get('reviewTargets', {}).get(key, {})
                if target.get('rowId') in (None, rid) and target.get('kind') in {'RUN', 'ROW'} and event.get('action') in {'STOP', 'REJECT'}:
                    issue('FINAL_OPERATOR_STOP_OR_REJECTION', rid)
        from product_mvp.operator.row_leave_empty import current_value_transition, human_reason
        if 'm01' in schema and final is not None and final.get('_currentFinalHeadVerified') is False:
            issue('FINAL_VERSION_SUPERSEDED',rid)
        empty_resolution = row.get('rowLeaveEmpty', {})
        resolution = row.get('rowNotFound', {})
        if empty_resolution.get('valid') is True and resolution.get('valid') is True:
            raise ExportBlocked('ROW_RESOLUTION_PARTITION_INVALID')
        if empty_resolution.get('stalePending') is True:
            if resolution.get('valid') is True or current_value_transition(report, row, final):
                stale_resolved.append(rid)
            else:
                issue('ROW_LEAVE_EMPTY_STALE', rid)
        if empty_resolution.get('valid') is True:
            final_rows = [r for r in (final or {}).get('rows', []) if r.get('rowId') == rid]
            if (not final_ok or len(final_rows) != 1 or final_rows[0].get('fields') != []
                    or final_rows[0].get('assets') != [] or final_rows[0].get('inheritedMediaFields')
                    or final_rows[0].get('rowResolutionProof') != empty_resolution['resolution']):
                issue('ROW_LEAVE_EMPTY_FINAL_REQUIRED', rid)
            if any(n.get('sourceRow') == row['sourceRow'] for n in report.get('_frozenRowNotes', [])):
                issue('ROW_LEAVE_EMPTY_NOTE_FORBIDDEN', rid)
            code=empty_resolution['resolution']['reasonCode']
            left_empty_rows.append({'rowId':rid,'partNumber':row['partNumber'],'sourceRow':row['sourceRow'],
                'reasonCode':code,'reason':human_reason(code,empty_resolution.get('actorKind')),'rowResolutionProof':empty_resolution['resolution']})
            continue
        if resolution.get('events') and resolution.get('valid') is not True:
            issue('ROW_NOT_FOUND_STALE', rid)
        if resolution.get('valid') is True:
            final_rows = [r for r in (final or {}).get('rows', []) if r.get('rowId') == rid]
            if (not final_ok or len(final_rows) != 1 or final_rows[0].get('fields') != []
                    or final_rows[0].get('assets') != [] or final_rows[0].get('inheritedMediaFields')
                    or final_rows[0].get('rowResolutionProof') != resolution['resolution']):
                issue('ROW_NOT_FOUND_FINAL_REQUIRED', rid)
            not_found_rows.append(rid)
            matching_notes = [n for n in report.get('_frozenRowNotes', [])
                if n.get('kind') == 'ROW_NOT_FOUND' and n.get('runtimeRowId') == rid
                and n.get('resolution') == resolution['resolution']]
            if len(matching_notes) != 1:
                issue('ROW_NOT_FOUND_NOTE_PROOF_REQUIRED', rid)
            continue
        auto_policies = {c['canonicalField']: c['fieldPolicy'] for c in contract['columns']
                         if c.get('selected') == 'yes' and allows(scope, c['canonicalField'], c['columnIndex'])}
        if boundary_invalid:issue('HTML_BOUNDARY_PROOF_INVALID',rid)
        automatic = automatic_decisions(report, row, auto_policies,
            **({'html_boundary_context': boundary} if boundary is not None else {}),
            **({'variant_object_context':variant} if variant is not None else {}))
        from product_mvp.fields.optional_absence import decisions as optional_absences
        omission_columns = [{'fieldName': c['canonicalField'], 'columnIndex': c['columnIndex'],
                             'rawHeader': c['rawHeader'], 'selection': c['selected'],
                             'immutable': c['fieldPolicy'].get('immutableInput', False)} for c in contract['columns']]
        # Re-evaluate the actual frozen export cells, not the read-model marker.
        omissions = optional_absences(report, row, auto_policies,
            input_cells=inputs[rid]['inputSnapshot']['cells'], input_columns=omission_columns)
        omissions = {name: value for name, value in omissions.items() if allows(scope, name)}
        from product_mvp.operator.photo_selection import images_omission, OMISSION_METHOD, excluded
        gallery_choices = []
        if final is not None:
            for final_row in final.get('rows', []):
                if final_row.get('rowId') == rid:
                    for f in final_row.get('fields', []):
                        p = f.get('finalProof', {})
                        if f.get('name') == 'Images' and p.get('method') == OMISSION_METHOD and p.get('primaryChoice'):
                            gallery_choices.append(p['primaryChoice'])
        gallery = images_omission(report, row, auto_policies, choices=gallery_choices, root=storage_root,
            input_cells=inputs[rid]['inputSnapshot']['cells'], input_columns=omission_columns)
        if gallery and allows(scope, 'Images'):
            omissions['Images'] = gallery
        managed_physical = set()
        alternatives = {}
        for fact in row.get('fields', []):
            if fact.get('name') == 'Accessories':
                continue
            if fact.get('name') == 'Box Qty' and box_scope == 'PRESERVE':
                continue
            if fact.get('claimScope') == 'EXACT_VARIANT' and fact.get('claimStatus') == 'SUPPORTED_CURRENT':
                value = fact.get('value')
                parameter = str(value.get('parameter', '')).strip().casefold() if isinstance(value, dict) and fact['name'] == 'Specification' else ''
                alternatives.setdefault((fact['name'], parameter), set()).add(digest(value.get('value') if parameter else value))
        if any(len(values) > 1 for values in alternatives.values()):
            issue('MULTIPLE_EXACT_SOURCE_VALUES', rid)
        if row.get('status') == 'HOLD' or any(f.get('claimStatus') == 'CONFLICT'
                and not (f.get('name') == 'Box Qty' and box_scope == 'PRESERVE') for f in row.get('fields', [])):
            issue('UNRESOLVED_CONFLICT_OR_HOLD', rid)
        if row.get('rowRunStatus') != 'SUCCEEDED':
            issue('ROW_RUN_NOT_SUCCEEDED', rid)
        row_approved = {k: e for k, e in approved.items() if targets[k]['rowId'] == rid}
        identity = any(targets[k]['kind'] == 'IDENTITY' for k in row_approved) and row.get('identityStatus') == 'EXACT'
        pdf_identity = any(targets[k]['kind'] == 'PDF_SOURCE' for k in row_approved) and row.get('fallbackGate', {}).get('eligible')
        auto_identity = any(d['status'] == 'ACCEPTED' for d in automatic.values())
        if not (identity or pdf_identity or auto_identity):
            issue('EXACT_IDENTITY_NOT_APPROVED', rid)
        candidates = {}
        empty_source_proofs = {}
        unconfirmed_proofs = {}
        reviewed_empty_fields = set()
        for key, event in row_approved.items():
            t = targets[key]
            if t['kind'] != 'FIELD':
                continue
            f = row['fields'][t['position']]
            if f.get('name') == 'Accessories':
                continue
            if f.get('claimStatus') != 'SUPPORTED_CURRENT' or f.get('claimScope') != 'EXACT_VARIANT' or f.get('reviewRequired', True):
                continue
            proof = {'decisionIds': [event['decisionId']], 'sourceUrl': f.get('sourceUrl'),
                     'sourceSha256': f.get('sourceSha256'), 'excerpt': f.get('excerpt'), 'method': f.get('method')}
            candidates.setdefault(f['name'], []).append((f.get('value'), proof))
        # Approved PDF cells are facts, not approved rendered text or media choices.
        for f in row.get('fallbackResolution', {}).get('approvedClaims', []):
            p = f['provenance']
            ids = {e['decisionId'] for e in row_approved.values()}
            if p['sourceDecisionId'] in ids and p['cellDecisionId'] in ids and f['name'] not in {'Name', 'Description', 'Specification', 'Accessories', *MEDIA_FIELDS}:
                candidates.setdefault(f['name'], []).append((f['value'], {**p, 'decisionIds': [p['sourceDecisionId'], p['cellDecisionId']]}))
        automatic_holds, reviewed_correction_fields = {}, set()
        delegated_coverage = set()
        for name, decision in automatic.items():
            # A-field exceptions cannot silently fall back to a raw approval.
            if decision['status'] == 'ACCEPTED':
                candidates[name] = [(decision['value'], decision['proof'])]
            elif decision['status'] == 'HOLD' or name == 'Box Qty':
                candidates[name] = []
                automatic_holds[name] = decision['reason']
        for name, omission in omissions.items():
            candidates[name] = [('', {**omission['proof'], 'sourceBinding': binding_scope.get(report, binding)})]
        if final is not None:
            final_rows = [r for r in final.get('rows', []) if r.get('rowId') == rid]
            if len(final_rows) != 1:
                issue('FINAL_ROW_MISSING', rid)
            else:
                from product_mvp.operator.agent_measurement_final import replay_projection, covered_fields, requires_replay
                proposal_choices = final.get('proposal', {}).get('choices', [])
                if final_ok and requires_replay(final_rows[0], proposal_choices):
                    try:
                        if storage_root is None:
                            raise ValueError('MEASUREMENT_STORAGE_REQUIRED')
                        reviewed = replay_projection(report, row, final_rows[0], proposal_choices,
                                                     storage_root=storage_root)
                        delegated_coverage = covered_fields(report, final_rows[0], reviewed)
                        if reviewed['omission']:
                            watched[(rid, 'Specification')] = reviewed['omission']
                        for name in delegated_coverage:
                            if automatic_holds.get(name) in {'SOURCE_CONFLICT', 'PHYSICAL_SOURCE_CONFLICT'}:
                                del automatic_holds[name]
                    except (KeyError, ValueError, TypeError, IndexError, OSError, AttributeError):
                        issue('MEASUREMENT_RECEIPT_CHANGED', rid)
                for f in [*final_rows[0].get('fields', []),*final_rows[0].get('inheritedMediaFields',[])]:
                    if f.get('columnId'):
                        continue  # Revalidated atomically by export_decisions, not a name-keyed field.
                    if boundary is not None:
                        from product_mvp.operator.html_boundary import sources_affected, REASON as HTML_BOUNDARY_REASON
                        if sources_affected(boundary, rid, f.get('finalProof', {}).get('sources', [])):
                            issue(HTML_BOUNDARY_REASON, rid, f['name'])
                            candidates[f['name']] = []
                            continue
                    from product_mvp.operator.variant_object_proof import has_dependencies, dependencies_permitted
                    source_dependencies=f.get('finalProof',{}).get('sources',[])
                    if has_dependencies(source_dependencies) and not dependencies_permitted(variant,report,row,source_dependencies):
                        issue('EXACT_VARIANT_OBJECT_PROOF_REQUIRED',rid,f['name'])
                        candidates[f['name']]=[]
                        continue
                    if not allows(scope, f['name']):
                        issue('M01_CELL_OUTSIDE_SCOPE', rid, f['name'])
                        continue
                    # An explicitly selected final value never falls back silently
                    # to the raw candidate when its approval is missing or stale.
                    if (f.get('valueNotConfirmed') or f.get('finalProof', {}).get('method') == unconfirmed.METHOD
                            or (rid, f['name']) in watched):
                        name = f['name']
                        record = watched.get((rid, name))
                        expected = {**(record or {}), 'sourceBinding': binding_scope.get(report, binding),
                                    'finalRunId': final['runId']}
                        index = expected.get('columnIndex', 0)
                        frozen = inputs[rid]['inputSnapshot']['cells']
                        decision = any(t.get('rowId') == rid and t.get('label') == name
                            and k in final.get('currentDecisions', {}) for k, t in final.get('reviewTargets', {}).items())
                        if (not final_ok or not record or decision or name not in auto_policies
                                or not f.get('finalEligible') or f.get('valueNotConfirmed') is not True
                                or f.get('value') != '' or f.get('status') != 'OMITTED'
                                or f.get('automaticAccepted') or f.get('requiresOperatorApproval')
                                or f.get('reviewReason') != expected['reason'] or f.get('finalProof') != expected
                                or candidates.get(name) or name in automatic_holds or name in unconfirmed_proofs
                                or not 1 <= index <= len(frozen) or frozen[index - 1] != row['inputVariantCells'][index - 1]
                                or columns[index - 1]['canonicalField'] != name):
                            issue('EMPTY_SOURCE_PROOF_STALE_OR_REJECTED', rid, name)
                        else:
                            candidates[name] = [('', expected)]
                            unconfirmed_proofs[name] = expected
                        continue
                    candidates[f['name']] = []
                    if not f.get('finalEligible') or f['name'] not in names:
                        issue('INVALID_FINAL_CHOICE', rid, f['name'])
                    if f['name'] == 'Box Qty' and box_scope == 'FILL' and not f.get('automaticAccepted'):
                        issue('BOX_QTY_CANONICAL_PROOF_REQUIRED', rid, 'Box Qty')
                    media_choice = f.get('finalProof', {}).get('retainedMediaChoice')
                    if isinstance(media_choice, dict) and media_choice.get('kind') == RETAINED_MEDIA_KIND:
                        from product_mvp.operator.al30_retained_media import resolve_choice
                        try:
                            proposal_choices = final.get('proposal', {}).get('choices', [])
                            selected = [c for c in proposal_choices if c.get('rowId') == rid and c.get('field') == f['name']]
                            if not final_ok or not f.get('finalEligible') or selected != [media_choice]:
                                raise ValueError('Retained media choice changed')
                            value, proof = resolve_choice(report, row, media_choice, storage_root, proposal_choices,
                                allocated=retained_media_names, input_cells=inputs[rid]['inputSnapshot']['cells'],
                                naming=final['proposal'].get('mediaNames', MEDIA_NAMES_V2))
                            proof['textPolicyVersion'] = TEXT_POLICY_VERSION
                            if value != f['value'] or proof != f['finalProof']:
                                raise ValueError('Retained media proof changed')
                            verified_retained_media.add(f['name'])
                            if f.get('optionalOmission'):
                                veto = any(t.get('rowId') in (None, rid)
                                           and (t.get('label') == f['name'] or t.get('kind') in {'RUN','ROW'})
                                           and final.get('currentDecisions', {}).get(k, {}).get('action') in {'REJECT','STOP','CORRECT','FAMILY_ONLY'}
                                           for k,t in final.get('reviewTargets', {}).items())
                                if value or proof['method'] != 'OPTIONAL_NO_DATA' or veto:
                                    raise ValueError('Retained media omission changed')
                                candidates[f['name']] = [('', proof)]
                        except (KeyError, ValueError, TypeError, OSError):
                            issue('AL30_RETAINED_MEDIA_PROOF_CHANGED', rid, f['name'])
                    elif f.get('emptySource'):
                        from product_mvp.operator.empty_source import proof as empty_proof, KIND as EMPTY_KIND
                        try:
                            choice = next(c for c in final.get('proposal', {}).get('choices', [])
                                if c.get('rowId') == rid and c.get('field') == f['name'] and c.get('kind') == EMPTY_KIND)
                            expected = empty_proof(report, row, choice, auto_policies, final['runId'],
                                siblings=final.get('proposal', {}).get('choices', []), final_fields=final_rows[0].get('fields', []))
                            veto = any(t.get('rowId') in (None, rid)
                                and (t.get('label') == f['name'] or t.get('kind') in {'RUN', 'ROW'})
                                and final.get('currentDecisions', {}).get(k, {}).get('action') in {'STOP', 'REJECT', 'CORRECT', 'FAMILY_ONLY'}
                                for k, t in final.get('reviewTargets', {}).items())
                            if not final_ok or veto or not f.get('finalEligible') or f.get('value') != '' or f.get('finalProof') != expected:
                                raise ValueError('Empty-source proof changed')
                            candidates[f['name']] = [('', expected)]
                            empty_source_proofs[f['name']] = expected
                        except (KeyError, ValueError, TypeError, StopIteration):
                            issue('EMPTY_SOURCE_PROOF_STALE_OR_REJECTED', rid, f['name'])
                    elif f.get('optionalOmission') or f.get('finalProof', {}).get('method') == 'OPTIONAL_NO_DATA':
                        omission = omissions.get(f['name'], {})
                        expected = {**omission.get('proof', {}), 'sourceBinding': binding_scope.get(report, binding)}
                        veto = any(t.get('rowId') in (None, rid)
                                   and (t.get('label') == f['name'] or t.get('kind') in {'RUN', 'ROW'})
                                   and final.get('currentDecisions', {}).get(k, {}).get('action') in {'REJECT', 'STOP', 'CORRECT', 'FAMILY_ONLY'}
                                   for k, t in final.get('reviewTargets', {}).items())
                        if (final_ok and f.get('finalEligible') and f.get('optionalOmission') is True
                                and not veto and omission and f.get('value') == ''
                                and f.get('finalProof') == expected):
                            candidates[f['name']] = [('', expected)]
                        else:
                            issue('OPTIONAL_ABSENCE_PROOF_STALE_OR_REJECTED', rid, f['name'])
                    if f.get('automaticAccepted') and f.get('finalProof',{}).get('sourceMediaProjection'):
                        from product_mvp.operator.media_choices import inherited_media_proof, SOURCE_MEDIA_VERSION
                        try:
                            proposal = final['proposal']
                            inherited = proposal['inheritedMediaChoices']
                            choice = next(c for c in inherited if c['rowId'] == rid and c['field'] == f['name'])
                            expected_value,expected_proof = inherited_media_proof(report,choice,proposal['choices'],inherited,inherited_replay,copies=proposal.get('photoCopies'),_binding_scope=binding_scope)
                            veto = any(t.get('rowId') == rid and t.get('label') == f['name']
                                and final.get('currentDecisions',{}).get(k,{}).get('action') in {'REJECT','STOP','CORRECT'}
                                for k,t in final.get('reviewTargets',{}).items())
                            if (not final_ok or veto or not f.get('finalEligible')
                                    or proposal.get('sourceMediaNamingPolicyVersion') != SOURCE_MEDIA_VERSION
                                    or f.get('value') != expected_value or f.get('finalProof') != expected_proof):
                                raise ValueError('Inherited media proof changed')
                            candidates[f['name']] = [(expected_value,expected_proof)]
                        except (KeyError, ValueError, TypeError, StopIteration):
                            issue('SOURCE_MEDIA_PROOF_STALE_OR_REJECTED',rid,f['name'])
                    elif f.get('automaticAccepted'):
                        decision = automatic.get(f['name'], {})
                        expected = {**decision.get('proof', {}), 'sourceBinding': binding_scope.get(report, binding)}
                        veto = any(t.get('rowId') == rid and t.get('label') == f['name']
                                   and final.get('currentDecisions', {}).get(k, {}).get('action') in {'REJECT', 'STOP', 'CORRECT'}
                                   for k,t in final.get('reviewTargets', {}).items())
                        if (final_ok and not veto and decision.get('status') == 'ACCEPTED'
                                and str(decision['value']) == f['value'] and f.get('finalProof') == expected):
                            candidates[f['name']] = [(decision['value'], decision['proof'])]
                        else:
                            issue('AUTOMATIC_PROOF_STALE_OR_REJECTED', rid, f['name'])
                for k, e in final.get('currentDecisions', {}).items():
                    t = final.get('reviewTargets', {}).get(k, {})
                    if (not final_ok or t.get('rowId') != rid or t.get('kind') != 'FINAL_FIELD' or not t.get('canApprove')
                            or e.get('action') != 'APPROVE' or e.get('revisionSha256') != final.get('reviewRevision')):
                        continue
                    f = final_rows[0]['fields'][t['position']]
                    if f.get('columnId'):
                        continue
                    if f.get('automaticAccepted') or f.get('optionalOmission') or f.get('emptySource') or f.get('valueNotConfirmed'):
                        continue
                    if not f.get('finalEligible'):
                        continue
                    if (f.get('finalProof', {}).get('method') == RETAINED_MEDIA_METHOD
                            and f['name'] not in verified_retained_media):
                        issue('AL30_RETAINED_MEDIA_PROOF_CHANGED', rid, f['name'])
                        continue
                    if f['name'] == 'Accessories':
                        from product_mvp.fields.accessories.resolver import reviewed_output
                        try:
                            expected_value, expected_proof = reviewed_output(report, row)
                            expected_proof.update(sourceBinding=binding_scope.get(report, binding), textPolicyVersion=TEXT_POLICY_VERSION)
                            if f['value'] != expected_value or f['finalProof'] != expected_proof:
                                raise ValueError('Stale accessories proof')
                        except (ValueError, KeyError, TypeError):
                            issue('ACCESSORIES_PROOF_STALE_OR_REJECTED', rid, 'Accessories')
                            continue
                    from product_mvp.operator.corrections import validate_final_proof
                    if not validate_final_proof(report, row, f, variant_object_context=variant,
                                                spec_pair_authority=spec_pair_authority):
                        issue('CORRECTION_PROOF_STALE_OR_REJECTED', rid, f['name'])
                        continue
                    from product_mvp.operator.corrections import resolves_parent_veto
                    if resolves_parent_veto(report, row, f, auto_policies):
                        reviewed_correction_fields.add(f['name'])
                    name_provenance = {}
                    if f['finalProof'].get('method') == name_only_description.METHOD:
                        name_decision = name_only_description.approved_name(final, t, f, report)
                        if not name_decision:
                            issue('DESCRIPTION_NAME_REVIEW_REQUIRED', rid, f['name'])
                            continue
                        name_provenance['nameFinalDecisionId'] = name_decision
                    if f['name'] in {'Description', 'Image'} and f['finalProof'].get('method') == 'FINAL_EMPTY':
                        from product_mvp.operator.agent_field_empty import eligible
                        from product_mvp.operator.page_files import agent_may_leave_empty
                        if eligible(final, t, f, report) and (
                                e.get('actorKind') != 'AI_AGENT' or agent_may_leave_empty(report, rid, f['name'])):
                            reviewed_empty_fields.add(f['name'])
                        elif e.get('actorKind') == 'AI_AGENT':
                            issue('EMPTY_SOURCE_PROOF_STALE_OR_REJECTED', rid, f['name'])
                            continue
                    candidates.setdefault(f['name'], []).append((f['value'], {**f['finalProof'], **name_provenance, 'finalDecisionId': e['decisionId'],
                        'finalRunId': final['runId'], 'finalReviewRevision': final['reviewRevision']}))
        from product_mvp.fields.automatic import conflict_fields
        # A delegated value still needs a current approval. Final-cycle
        # conflicts are added afterwards, so the earlier order cannot lift them.
        held = conflict_fields(report, row) - delegated_coverage
        if final:
            held.update(conflict_fields(final, row))
        for name in sorted(held.intersection(auto_policies)):
            candidates[name] = []
            automatic_holds[name] = 'SOURCE_CONFLICT'
        for name, reason in automatic_holds.items():
            if reason != 'CONFLICT_IDENTITY_OR_OPERATOR_VETO' or name not in reviewed_correction_fields:
                issue(reason, rid, name)
        inp = inputs[rid]
        cells = inp['inputSnapshot']['cells']
        if len(cells) != len(columns) or inp['sourceRow'] != row['sourceRow'] or inp['partNumber'] != row['partNumber']:
            raise ExportBlocked('INPUT_ROW_MISMATCH')
        values, preserved_values, row_proof = {}, {}, []
        for col, policy_col, cell in zip(columns, contract['columns'], cells, strict=True):
            name = col['canonicalField']; policy = policy_col['fieldPolicy']
            from product_mvp.fields.accessories.resolver import preserve_input, resolve as resolve_accessories
            if cell['columnIndex'] != col['columnIndex'] or cell['rawHeader'] != col['rawHeader']:
                raise ExportBlocked('INPUT_CELL_POSITION_MISMATCH')
            if col['columnIndex'] in preserved_positions:
                value = _m01_preserved_cell(schema, inp['inputSnapshot'].get('m01'), scope, row, col, cell)
                preserved_values[col['columnIndex']] = value
                row_proof.append({'columnIndex': col['columnIndex'], 'rawHeader': col['rawHeader'],
                    'field': None, 'value': value, 'provenance': {'method': 'PRESERVE_INPUT',
                        'inputSnapshotSha256': digest(inp['inputSnapshot']),
                        'm01CellScopeSha256': scope['sha256'], 'preparedTaskRef': scope['preparedTaskRef']}})
                continue
            cid = variant_columns.get(col['columnIndex'])
            if cid:
                d = variant_decisions.get(rid, {}).get(cid)
                proof = {'method': 'PRESERVE_INPUT', 'inputSnapshotSha256': digest(inp['inputSnapshot'])}
                value = cell.get('value')
                if d:
                    if (cell.get('value') != '' or cell.get('valueType') != 'blank' or cell.get('formula') is not None
                            or d['expectedInputSha256'] != digest(cell)):
                        issue('VARIANT_CELL_NOT_BLANK_OR_CHANGED', rid, col['rawHeader'])
                    else:
                        value, proof = d['value'], d['proof']
                try:
                    values[cid] = cell_text(value)
                except ExportBlocked as exc:
                    issue(str(exc), rid, col['rawHeader'])
                    values[cid] = str(value)  # Audit only; blocked plans cannot publish.
                row_proof.append({'columnIndex': col['columnIndex'], 'columnId': cid, 'field': col['rawHeader'],
                                  'value': values[cid], 'provenance': proof})
                continue
            preserve = (name in {'Part #', 'Keywords'} or col['selectionMode'] == 'service'
                        or policy['automation'] in {'M', 'PRESERVE'}
                        or not allows(scope, name, col['columnIndex'])
                        or name == 'Accessories' and preserve_input(cell)
                        or name == 'Box Qty' and (box_scope == 'PRESERVE' or not blank_input(row, cell)))
            proof = {'inputSnapshotSha256': digest(inp['inputSnapshot']), 'method': 'PRESERVE_INPUT'}
            if scope is not None:
                proof.update(m01CellScopeSha256=scope['sha256'], preparedTaskRef=scope['preparedTaskRef'])
            if name == 'Accessories':
                if row.get('inputAccessories') != cell:
                    issue('ACCESSORIES_INPUT_SNAPSHOT_CHANGED', rid, name)
                diagnostic = resolve_accessories(row, report.get('sourcePolicy'))
                if diagnostic['status'] == 'HOLD':
                    issue('ACCESSORIES_UNRESOLVED_CONFLICT', rid, name)
                proof['accessoriesInputReview'] = {
                    'inputValue': cell.get('value'), 'proposedValue': diagnostic['value'],
                    'discrepancy': diagnostic['discrepancy'], 'status': diagnostic['status'],
                    'reason': diagnostic['reason'], 'proofSha256': diagnostic['proofSha256'],
                    'outputAction': 'PRESERVE_INPUT' if preserve else 'FILL_BLANK'}
            if name == 'Box Qty' and box_scope == 'FILL':
                if row.get('inputBoxQty') != cell:
                    issue('BOX_QTY_INPUT_SNAPSHOT_CHANGED', rid, name)
                if preserve:
                    diagnostic = inspect_customer_input(row, build_unit_of_measure_preview(row),
                                                        contract['boxQtyPolicy'], contract.get('sourcePolicy'))
                    if diagnostic and diagnostic['status'] in {'HOLD', 'REVIEW'}:
                        issue(diagnostic['reason'], rid, name)
                        box_qty_exceptions.append({'rowId': rid, 'partNumber': row['partNumber'],
                                                   **diagnostic, 'source': 'INPUT_SNAPSHOT',
                                                   'checkedAt': report.get('createdAt')})
            if preserve:
                value = cell['value']
                if name == 'Part #' and value != row['partNumber']:
                    raise ExportBlocked('PART_NUMBER_CHANGED')
                if value is None and _lost_cell_error(inp['inputSnapshot'].get('m01'), col['columnIndex']):
                    issue('PRESERVED_CELL_ERROR', rid, name)
                if name not in {'Part #', 'Weight', 'Length', 'Width', 'Height', 'Box Qty'}:  # Those are checked as numbers.
                    value = _preserved_number(inp['inputSnapshot'].get('m01'), col['columnIndex'], value)
            else:
                choices = candidates.get(name, [])
                if name == 'Box Qty' and box_scope == 'FILL':
                    choices = [choice for choice in choices if choice[1].get('method') == 'AUTOMATIC_FIELD']
                if name == 'Accessories':
                    choices = [choice for choice in choices if choice[1].get('method') == 'FINAL_ACCESSORIES'
                               and choice[1].get('finalDecisionId') or choice[1].get('method') == 'OPTIONAL_NO_DATA']
                if name in PHYSICAL:
                    managed_physical.add(name)
                if (name == 'Images' and final_ok and not choices and name not in automatic_holds
                        and (rid, name) not in watched):
                    from product_mvp.operator.owner_registry import omission
                    disposition = omission(storage_root, report, final, row, unconfirmed._blank(report, row, name), digest)
                    if disposition:
                        watched[(rid, name)] = unconfirmed_proofs[name] = disposition
                        choices = [('', disposition)]
                if len(choices) != 1:
                    issue('NO_UNIQUE_APPROVED_VALUE', rid, name)
                    value = ''
                else:
                    value, proof = choices[0]
                    gallery_omitted = (name == 'Images' and omissions.get(name)
                        and proof == {**omissions[name]['proof'], 'sourceBinding': binding_scope.get(report, binding)})
                    if (not gallery_omitted and unconfirmed_proofs.get(name) != proof
                            and not proof.get('finalDecisionId') and proof.get('method') not in {'AUTOMATIC_FIELD', 'OPTIONAL_NO_DATA', 'EMPTY_NO_ACCEPTED_SOURCE'}
                            and (not proof.get('sourceUrl') or not SHA.fullmatch(proof.get('sourceSha256') or ''))):
                        issue('FIELD_PROVENANCE_MISSING', rid, name)
                if name in {'Category', 'Google Product Category'} and proof.get('method') != 'OPTIONAL_NO_DATA':
                    # Manufacturer taxonomy is not an employer/Google mapping.
                    if not (proof.get('finalDecisionId') and proof.get('taxonomy', {}).get('path') == value):
                        issue('VERSIONED_TAXONOMY_MAPPING_REQUIRED', rid, name)
                    elif name == 'Google Product Category':
                        from product_mvp.operator.final_values import taxonomy
                        from product_mvp.operator.store import OperatorStoreError
                        try:
                            mapping = proof['taxonomy']
                            if taxonomy(storage_root, mapping['catalogId'], name, value) != mapping:
                                raise ValueError('Google taxonomy proof changed')
                        except (KeyError, ValueError, TypeError, OSError, OperatorStoreError):
                            issue('VERSIONED_TAXONOMY_MAPPING_REQUIRED', rid, name)
            try:
                if preserve and (cell.get('valueType') == 'formula' or cell.get('formula') is not None):
                    # Existing input formulas still require a verified values-only
                    # projection; accepting literal typed strings does not provide one.
                    raise ExportBlocked('UNSAFE_CSV_CELL')
                values[name] = cell_text(value)
            except ExportBlocked as exc:
                issue(str(exc), rid, name)
                # A blocked plan may display the original customer bytes for
                # audit, but write_plan refuses every plan with issues.
                values[name] = str(value) if name == 'Box Qty' and preserve and cell.get('value') == value else ''
            valid_empty = (not preserve and name in empty_source_proofs and proof == empty_source_proofs[name] and values[name] == '')
            if not preserve and name in unconfirmed_proofs and proof == unconfirmed_proofs[name] and values[name] == '':
                unconfirmed_cells.append({'rowId': rid, 'sourceRow': row['sourceRow'], 'partNumber': row['partNumber'],
                    'field': name, 'columnIndex': col['columnIndex'], 'actorKind': 'SYSTEM',
                    'reason': proof['reason'], 'proofSha256': digest(proof)})
            if valid_empty:
                empty_source_cells.append({'rowId': rid, 'sourceRow': row['sourceRow'], 'field': name,
                    'columnIndex': col['columnIndex'], 'reasonCode': proof['exception']['reasonCode'],
                    'notices': deepcopy(proof.get('notices', [])), 'proof': proof})
            reviewed_empty = not preserve and len(choices) == 1 and name in reviewed_empty_fields
            # An empty-cell proof or omission never satisfies a role the operator raised to REQUIRED.
            raised = policy_col.get('appliedRequirement') == 'REQUIRED'
            if (name != 'Keywords' and not values[name].strip()
                    and (raised or policy['requirement'] == 'REQUIRED' and not (valid_empty or reviewed_empty))):
                issue('REQUIRED_VALUE_MISSING', rid, name)
            row_proof.append({'columnIndex': col['columnIndex'], 'field': name, 'value': values[name], 'provenance': proof})
        numeric_fields = {'Weight', 'Length', 'Width', 'Height'}
        if box_scope == 'FILL':
            numeric_fields.add('Box Qty')
        for name in numeric_fields & values.keys():
            if values[name]:
                try:
                    n = Decimal(values[name])
                    if not re.fullmatch(r'[0-9]+(?:\.[0-9]+)?', values[name]) or not n.is_finite() or n <= 0 or (name == 'Box Qty' and n != n.to_integral_value()):
                        raise ValueError()
                except (ValueError, InvalidOperation):
                    issue('INVALID_NUMERIC_FORMAT', rid, name)
                if name in managed_physical:
                    problem = precision_issue(name, values[name])
                    if problem:
                        issue(problem, rid, name)
        managed_uom = [item for item in row_proof if item['field'] == 'Unit of Measure'
                       and item['provenance'].get('method') == 'FINAL_SOURCE']
        if managed_physical or managed_uom:
            from product_mvp.operator.final_values import source_options
            from product_mvp.fields.measurements.physical import build_reviewed_measurements
            options = source_options(report, row)
            physical = build_reviewed_measurements(row, options[0].values(), identity_approved=options[3])
            from product_mvp.fields.unit_of_measure import VERSION as UOM_VERSION
            for item in managed_uom:
                proof = item['provenance']
                if (proof.get('unitOfMeasurePolicy') != UOM_VERSION
                        or proof.get('unitOfMeasureContextSha256') != physical['sourceContextSha256']
                        or item['value'] != physical['unitOfMeasure']['value']):
                    issue('SOLD_UNIT_REQUIRES_FINAL_REVIEW', rid, 'Unit of Measure')
            if physical['status'] == 'HOLD':
                from product_mvp.operator.agent_measurement_review import physical_conflicts
                try:
                    unresolved = physical_conflicts(row)
                except (ValueError, AttributeError, TypeError):
                    unresolved = set()
                if not unresolved or not unresolved <= delegated_coverage:
                    issue('PHYSICAL_SOURCE_CONFLICT', rid)
            for item in row_proof:
                proof = item['provenance']
                if item['field'] in managed_physical and proof.get('method') == 'FINAL_PHYSICAL':
                    expected = physical['values'][item['field']]
                    if (not expected or proof.get('physicalSourceContextSha256') != physical['sourceContextSha256']
                            or expected['value'] != item['value']
                            or proof.get('physicalMeasurement') != expected
                            or expected.get('method') in {'ENGINEERING_ESTIMATE', 'DERIVED_NET'}
                            and proof.get('weightDecision') != physical['weightDecision']):
                        issue('PHYSICAL_EVIDENCE_REQUIRES_FINAL_REVIEW', rid, item['field'])
            weight_proofs = [p for p in row_proof if p['field'] == 'Weight'
                             and p['provenance'].get('method') == 'FINAL_PHYSICAL']
            for w in weight_proofs:
                d = w['provenance'].get('weightDecision', {})
                if not d.get('calculation', {}).get('commentRequired'):
                    continue
                from product_mvp.fields.measurements.packaging import comment, merge_comment
                note = comment(physical['weightDecision'])
                if not note or d.get('comment') != note:
                    issue('WEIGHT_COMMENT_REQUIRES_FINAL_REVIEW', rid, 'Weight')
                    continue
                if 'Comment' not in names:
                    issue('WEIGHT_COMMENT_COLUMN_REQUIRED', rid, 'Comment')
                    continue
                # User-authorized exception: append only our annotation to the
                # existing Comment, even if it is otherwise a preserved column.
                index = names.index('Comment')
                try:
                    previous = values['Comment']
                    updated = cell_text(merge_comment(previous, note))
                    values['Comment'] = updated
                    old_proof = row_proof[index]['provenance']
                    row_proof[index].update(value=updated, provenance={
                        'method': 'PRESERVE_COMMENT_APPEND_WEIGHT_ESTIMATE',
                        'previousCommentProof': old_proof,
                        'weightDecisionSha256': d['decisionSha256'],
                        'finalDecisionId': w['provenance'].get('finalDecisionId'),
                        'note': note})
                except (ValueError, ExportBlocked):
                    issue('WEIGHT_COMMENT_CANNOT_BE_SAFELY_MERGED', rid, 'Comment')
        dims = [values.get(n, '') for n in ('Length', 'Width', 'Height')]
        if any(dims):
            try:
                missing_unproved = any(not value and name not in empty_source_proofs
                                      for name, value in zip(('Length', 'Width', 'Height'), dims))
                populated = [Decimal(value) for value in dims if value]
                if missing_unproved or any(value <= 0 for value in populated) or populated != sorted(populated, reverse=True):
                    raise ValueError()
            except (ValueError, InvalidOperation):
                issue('THREE_SORTED_PRODUCT_DIMENSIONS_REQUIRED', rid)
        if values.get('Unit of Measure') and values['Unit of Measure'] not in {'Each', 'Kit', 'Roll', 'Set', 'Pack', 'Case', 'Pair'}:
            issue('INVALID_UOM', rid)
        try:
            # A frozen customer Description is retained as input, not approved
            # as freshly authored copy headed by the new Name. All existing
            # text/HTML safety, numeric, required and row gates still run.
            description_proof = next((p['provenance'] for p in row_proof if p['field'] == 'Description'), {})
            kept = frozenset(col['canonicalField'] for col in columns if col['selectionMode'] == 'service')
            validate_content(values, preserved_fields=kept, preserved_description=scope is not None and not allows(scope, 'Description'),
                approved_name_only_description=description_proof.get('method') == name_only_description.METHOD
                and bool(description_proof.get('nameFinalDecisionId')))
        except ExportBlocked as exc:
            issue(str(exc), rid)
        try:
            image_proof = next((p['provenance'] for p in row_proof if p['field'] == 'Image'), {})
            placeholder = bool(image_proof.get('finalDecisionId') and image_proof.get('exception', {}).get('kind') == 'CUSTOMER_OWNED_PLACEHOLDER')
            if placeholder and image_proof.get('method') == 'FINAL_MISSING_PHOTO':
                from product_mvp.operator.empty_source import photo_search_evidence
                search = photo_search_evidence(report, row)
                if not search or image_proof['exception'].get('searchEvidenceSha256') != search:
                    raise ExportBlocked('PHOTO_SEARCH_NOT_VERIFIED')
            refs = [(field, filename, kind) for field in ('Image', 'Images', 'Datasheets')
                    for filename, kind in media_references({field: values.get(field, '')}, placeholder_approved=placeholder).items()]
            if placeholder:
                external.append({'rowId': rid, 'filename': 'Photo_Coming_Soon.png', 'owner': 'CUSTOMER', 'includedInZip': False,
                                 'finalDecisionId': image_proof['finalDecisionId']})
            gallery_index = 0
            from product_mvp.operator.photo_work import naming_sha, outdated
            for field, filename, kind in refs:
                if field == 'Images':
                    gallery_index += 1
                field_proof = next((p['provenance'] for p in row_proof if p.get('field') == field), {})
                preparation = field_proof.get('mediaPreparation', {})
                named = [n for n in preparation.get('outputNames', []) if n.get('basename') == filename]
                naming = preparation.get('namingPolicyVersion', MEDIA_NAMES_V2)
                if 'namingPolicyVersion' in preparation and len(named) != 1:
                    issue('MEDIA_OUTPUT_BINDING_INVALID', rid, field); continue
                name_binding = named[0] if len(named) == 1 else {}
                source_name = name_binding.get('sourceFilename', filename)
                source_ref = name_binding.get('sourceRef')
                matches = [(row['assets'][targets[k]['position']], e) for k, e in row_approved.items()
                           if targets[k]['kind'] == 'ASSET' and not excluded(report, k)
                           and (source_ref is None or k == source_ref)
                           and row['assets'][targets[k]['position']]['filename'] == source_name]
                if kind == 'pdf' and row.get('fallbackGate', {}).get('eligible'):
                    matches += [(a, e) for k, e in row_approved.items() if targets[k]['kind'] == 'PDF_SOURCE'
                                for a in row.get('assets', []) if a.get('sha256') == row.get('fallback', {}).get('sourceSha256')
                                and (source_ref is None or k == source_ref) and a.get('filename') == source_name]
                if field_proof.get('method') == RETAINED_MEDIA_METHOD and field_proof.get('finalDecisionId'):
                    matches = [(asset, {'decisionId': field_proof['finalDecisionId']})
                               for asset in field_proof['sources'] if asset['sha256'] == name_binding.get('sha256')
                               and asset['filename'] == source_name and source_ref in field_proof['retainedMediaChoice']['refs']]
                if len(matches) != 1:
                    issue('MEDIA_NOT_UNIQUELY_APPROVED', rid, filename); continue
                asset, event = matches[0]
                if name_binding and name_binding.get('sha256') != asset.get('sha256'):
                    issue('MEDIA_OUTPUT_BINDING_INVALID', rid, field); continue
                if asset.get('validationStatus') != 'VALID' or not SHA.fullmatch(asset.get('sha256', '')):
                    issue('MEDIA_NOT_VALID', rid, filename); continue
                copy = field_proof.get('photoCopies', {}).get(asset['sha256']) if kind == 'image' else None
                if copy and naming != MEDIA_NAMES:
                    issue('PHOTO_COPY_BINDING_INVALID', rid, field); continue
                picture = naming_sha({rid: field_proof.get('photoCopies', {})}, rid, asset)
                if kind == 'image' and photo_work and outdated(photo_work, (final or {}).get('proposal', {}),
                                                               rid, row['partNumber'], asset['sha256']):
                    issue('PHOTO_WORK_CHANGED_AFTER_FINAL' if final else 'PHOTO_WITH_FLAWS_NEEDS_A_FINAL', rid, field)
                if final is not None:
                    expected_name = media_output_name(row['partNumber'], asset['filename'],
                        field, picture, allocated_names, index=gallery_index if field == 'Images' else 1, mime_type=asset['mimeType'],
                        policy=naming)
                    if filename != expected_name:
                        issue('MEDIA_OUTPUT_NAME_V2_MISMATCH', rid, field)
                key = (field, unicodedata.normalize('NFC', filename).casefold())
                record = {'filename': filename, 'field': field, 'kind': kind, 'sha256': asset['sha256'], 'mimeType': asset['mimeType'], 'byteSize': asset['byteSize']}
                if naming == MEDIA_NAMES and kind == 'image':
                    record['deliveredAs'] = 'JPEG'
                if copy:
                    record['copySha256'] = copy['copySha256']
                if key in files and files[key] != record:
                    issue('FILENAME_COLLISION', rid, filename)
                if any(f['field'] == field and (f['sha256'], f.get('copySha256')) == (record['sha256'], record.get('copySha256'))
                       and f['filename'] != filename for f in files.values()):
                    issue('NONCANONICAL_DUPLICATE_MEDIA_NAME', rid, filename)
                files[key] = record
                row_proof.append({'media': filename, 'sourceUrl': asset['sourceUrl'], 'sha256': asset['sha256'], 'decisionId': event['decisionId']})
        except ExportBlocked as exc:
            issue(str(exc), rid)
        output.append([preserved_values[column['columnIndex']] if column['columnIndex'] in preserved_positions
                       else values[name] for column, name in zip(columns, names, strict=True)])
        provenance.append({'rowId': rid, 'sourceRow': row['sourceRow'], 'partNumber': row['partNumber'], 'cells': row_proof})
        if rid in agent_approvals_by_row:
            provenance[-1]['agentApprovals'] = sorted(agent_approvals_by_row[rid], key=lambda item: item['decisionId'])
        if rid in carried_decisions_by_row:
            provenance[-1]['carriedDecisions'] = sorted(carried_decisions_by_row[rid], key=lambda item: item['decisionId'])
        if scope is not None:
            provenance[-1]['m01CellScope'] = scope
    from product_mvp.fields.accessories.resolver import VERSION as ACCESSORIES_VERSION, RELATION_VERSION
    material = {'version': VERSION, 'accessoriesPolicyVersion': [ACCESSORIES_VERSION, RELATION_VERSION], 'automationPolicyVersion': AUTOMATION_VERSION, 'imagePolicy': IMAGE_POLICY, 'measurementPolicy': MEASUREMENT_POLICY.copy(), 'textPolicyVersion': TEXT_POLICY_VERSION, 'runId': report['runId'], 'adapterRunStatus': report.get('adapterRunStatus'), 'reviewRevision': report.get('reviewRevision'),
                'decisionDigest': digest(decisions), 'contractSha256': contract['contractSha256'],
                'schemaSha256': digest(schema), 'headers': headers, 'rows': output,
                'provenance': provenance, 'files': sorted(files.values(), key=lambda f: (f['field'], f['filename'])),
                'boxQtyPolicy': contract.get('boxQtyPolicy'), 'boxQtyExceptions': box_qty_exceptions,
                'issues': issues}
    row_notes = report.get('_frozenRowNotes', [])
    if row_notes:
        material['rowNotes'] = row_notes
    if report.get('_ownerSpecificationSelections'):
        material['ownerSpecificationSelections'] = report['_ownerSpecificationSelections']
    if report.get('_ownerDescriptionSelections'):
        material['ownerDescriptionSelections'] = report['_ownerDescriptionSelections']
    selection=report.get('_verifiedBridgeSelection')
    if selection and selection['count']>1:material['selection']=deepcopy(selection)
    if report.get('rowResolutionDigest') or selection and selection['count']>1:
        value_ids = [p['rowId'] for p in provenance]
        selected_ids = [r['rowId'] for r in report['rows']]
        left_ids = [r['rowId'] for r in left_empty_rows]
        partition = value_ids + not_found_rows + left_ids
        if len(partition) != len(set(partition)) or set(partition) != set(selected_ids):
            raise ExportBlocked('ROW_RESOLUTION_PARTITION_INVALID')
        material.update(valueRowIds=value_ids, notFoundRowIds=not_found_rows, selectedRowIds=selected_ids,
            rowNotes=row_notes)
        if report.get('rowResolutionDigest'):material['rowResolutionDigest']=report['rowResolutionDigest']
    if left_empty_rows:
        material['leftEmptyRows'] = left_empty_rows
    if stale_resolved:
        material['staleResolvedRowIds'] = stale_resolved
    if len(unconfirmed_cells) != len(watched) or {(c['rowId'], c['field']) for c in unconfirmed_cells} != watched.keys():
        issue('EMPTY_SOURCE_PROOF_STALE_OR_REJECTED')
    if unconfirmed_cells:
        material['unconfirmedCells'] = unconfirmed_cells
    if empty_source_cells:
        from product_mvp.operator.empty_source import summary
        material['emptySourceSummary'] = summary(empty_source_cells)
    if report.get('photoSelection', {}).get('sha256'):
        material['photoSelectionSha256'] = report['photoSelection']['sha256']
    if final is not None:
        material['finalReview'] = {'runId': final['runId'], 'revision': final.get('reviewRevision'),
                                   'decisionDigest': digest(final.get('currentDecisions', {}))}
        if type(final.get('adapterRunId')) is int and final['adapterRunId'] > 0:
            material['finalReview']['adapterRunId'] = final['adapterRunId']
    if variant_columns:
        # Retain independently inspectable URLs/hashes/quotes and atomic IDs,
        # not merely opaque group hashes. The plan token binds this ledger too.
        material['variantEvidence'] = {'policy': report.get('variantsPolicy'),
            'scope': report.get('variantScope'), 'inputs': report.get('variantInputs'),
            'groupProofs': (final or {}).get('variantGroupProofs')}
    if external:
        material['externalAssets'] = external
    information = [dict(i) for i in contract.get('issues', [])
                   if i.get('code') == 'ABSENT_FROM_INPUT' and i.get('severity') == 'INFO']
    if information:
        material['information'] = information
    return {**material, 'planToken': digest(material),
            'status': 'BLOCKED' if issues else 'ELIGIBLE', 'readyForExport': not issues}


_EXPORT_NO_SOURCE_METHODS = frozenset({
    'PRESERVE_INPUT', 'VALUE_NOT_CONFIRMED', 'OPTIONAL_NO_DATA',
    'FINAL_EMPTY', 'EMPTY_NO_ACCEPTED_SOURCE',
})


def _require_retained_variant_members(report, proof, rows, storage_root, checked):
    from product_mvp.operator.variant_handoff import documents_for, input_binding

    members = proof['memberRowIds']
    inputs = report['variantInputs']
    if not members or proof['inputBinding'] != inputs['inputBinding'] or proof['inputBinding'] != input_binding(report):
        raise ValueError('Variant input binding changed')
    captures = {fact['rowId']: fact['sourceCaptures'] for fact in inputs['facts']}
    for member in members:
        if member in checked:
            continue
        expected = {(capture['url'], capture['sha256']) for capture in captures[member]}
        row = rows[member]
        fields = [field for field in row['fields'] if (field.get('sourceUrl'), field.get('sourceSha256')) in expected]
        documents = documents_for({**row, 'fields': fields}, report['sourcePolicy'], storage_root)
        if not expected or {(doc.final_url, doc.sha256) for doc in documents} != expected:
            raise ValueError('Variant retained capture is missing or changed')
        checked.add(member)


def _require_retained_export(plan, connection, envelope, report, final, storage_root):
    from product_mvp.evidence.archive import ArchiveIntegrityError
    from product_mvp.operator.approval_evidence import explicit_references, identity_source, read_final, read_reference
    from product_mvp.operator.review import require_retained_approval
    from product_mvp.operator.store import OperatorConflictError

    base_decisions = {event['decisionId']: report['reviewTargets'][key]
                      for key, event in report['currentDecisions'].items()
                      if event['action'] == 'APPROVE'}
    final_decisions = {event['decisionId']: final['reviewTargets'][key]
                       for key, event in final['currentDecisions'].items()
                       if event['action'] == 'APPROVE'} if final else {}
    final_envelope = {'report': final, '_retainedApprovalBase': report}
    rows = {row['rowId']: row for row in report['rows']}
    variant_members_checked = set()
    files = {(asset['filename'], asset['sha256']) for asset in plan['files']}
    try:
        if len({output['rowId'] for output in plan['provenance']}) != len(plan['rows']):
            raise ValueError('Export row coverage does not match the plan')
        positions = list(range(1, len(plan['headers']) + 1))
        for output in plan['provenance']:
            row = rows[output['rowId']]
            if row.get('identityStatus') == 'EXACT' and row.get('sourceSha256'):
                require_retained_approval({'kind': 'IDENTITY', 'rowId': row['rowId']},
                                          storage_root, envelope=envelope, connection=connection)
            cells = output['cells']
            if sorted(cell['columnIndex'] for cell in cells if 'columnIndex' in cell) != positions:
                raise ValueError('Export output coverage does not match the plan')
            for cell in cells:
                if 'media' in cell and 'columnIndex' not in cell:
                    decision = base_decisions.get(cell['decisionId']) or final_decisions[cell['decisionId']]
                    if ((cell['media'], cell['sha256']) not in files or decision['rowId'] != row['rowId']
                            or decision['kind'] not in {'ASSET', 'PDF_SOURCE', 'FINAL_FIELD'}):
                        raise ValueError('Export attachment provenance has no matching current approval')
                    continue
                proof = cell['provenance']
                method = proof.get('method')
                if 'finalDecisionId' in proof:
                    decision = final_decisions[proof['finalDecisionId']]
                    label = 'Weight' if method == 'PRESERVE_COMMENT_APPEND_WEIGHT_ESTIMATE' else cell['field']
                    if (decision['kind'], decision['rowId'], decision['label']) != ('FINAL_FIELD', row['rowId'], label):
                        raise ValueError('Export approval does not match its row and field')
                    require_retained_approval(decision, storage_root, envelope=final_envelope,
                                              connection=connection)
                if 'decisionIds' in proof:
                    if not isinstance(proof['decisionIds'], list) or not proof['decisionIds']:
                        raise ValueError('Export source decisions are missing')
                    for decision_id in proof['decisionIds']:
                        decision = base_decisions[decision_id]
                        if decision['rowId'] != row['rowId'] or decision['kind'] not in {'FIELD', 'PDF_CELL', 'PDF_SOURCE'}:
                            raise ValueError('Export source decision does not match its row')
                        require_retained_approval(decision, storage_root, envelope=envelope,
                                                  connection=connection)
                if method in _EXPORT_NO_SOURCE_METHODS:
                    for reference in explicit_references(proof):
                        read_reference(storage_root, reference, row)
                elif 'finalDecisionId' in proof or proof.get('decisionIds'):
                    continue
                elif method == 'AUTOMATIC_VARIANT_GROUP':
                    _require_retained_variant_members(report, proof, rows, storage_root, variant_members_checked)
                elif method == 'AUTOMATIC_FIELD' or method == 'FINAL_MEDIA' and proof.get('sourceMediaProjection'):
                    read_final(storage_root, row, {'name': cell['field'], 'finalProof': proof},
                               identity=lambda: identity_source(connection, report, row))
                else:
                    raise ValueError('Export cell has no recognised retained proof')
        for asset in plan['files']:
            asset_body(storage_root, _original(asset))
            if 'copySha256' in asset:
                from product_mvp.evidence.photo_copy import copy_body
                copy_body(storage_root, asset['copySha256'])
    except (OperatorConflictError, ArchiveIntegrityError, OSError, KeyError, TypeError, ValueError, IndexError) as error:
        raise ExportBlocked('RETAINED_APPROVAL_EVIDENCE_CHANGED') from error


_RETAINED_EXPORT_CHECKS = ContextVar('retained_export_checks', default=False)


@contextmanager
def retained_export_checks():
    token = _RETAINED_EXPORT_CHECKS.set(True)
    try:
        yield
    finally:
        _RETAINED_EXPORT_CHECKS.reset(token)


_PACKAGE_CREATE_READBACK = ContextVar('package_create_readback', default=False)


@contextmanager
def _package_create_readbacks():
    # Only an opt-in flag. Each load_state owns a fresh snapshot and its own BASE.
    token = _PACKAGE_CREATE_READBACK.set(True)
    try:
        yield
    finally:
        _PACKAGE_CREATE_READBACK.reset(token)


def load_state(settings, run_id, *, connection=None, _reuse_base=False, _base=None):
    from product_mvp.evidence.pdf_read_scope import pdf_read_scope
    from product_mvp.evidence.retained import retained_archive_read_scope
    from product_mvp.operator.agent_text_evidence import retained_quote_read_scope
    with pdf_read_scope(), retained_archive_read_scope(), retained_quote_read_scope():
        return _load_state(settings, run_id, connection=connection, _reuse_base=_reuse_base, _base=_base)


def _load_state(settings, run_id, *, connection=None, _reuse_base=False, _base=None):
    from product_mvp.operator.postgres import PostgresOperatorStore
    from product_mvp.inputs.store import _snapshot_integrity
    from product_mvp.inputs.context import load_project_context
    from product_mvp.inputs.policy import build_registry, read_column_selection
    from product_mvp.inputs.contract import build_template_contract
    from product_mvp.operator.final_values import RELEASE
    release_id = run_id if RELEASE.fullmatch(run_id) else None
    if release_id:
        run_id = RELEASE.fullmatch(release_id)[1]
    if not re.fullmatch(r'[A-Za-z0-9_-]+-runtime-[1-9][0-9]*', run_id):
        raise ExportBlocked('RUNTIME_RUN_REQUIRED')
    if _base is not None and (connection is None or _base[0] is not connection or _base[1] != run_id
            or not _reuse_base or release_id is None):
        from product_mvp.operator.store import OperatorStoreError
        raise OperatorStoreError('Load-state BASE belongs to another connection or runtime')
    store = PostgresOperatorStore(settings.storage_root, settings.database_url.get_secret_value(), settings=settings)
    from contextlib import nullcontext
    with (store.connect() if connection is None else nullcontext(connection)) as c:
        if connection is None:c.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
        c.execute("SET LOCAL statement_timeout='30s'")
        # The caller's undecorated BASE of this very connection, snapshot and run.
        env = store._envelope(c, run_id) if _base is None else _base[2]
        # Report decoration has its own copy below; FINAL's borrowed-input
        # path keeps its existing private copy in this same connection.
        from copy import deepcopy
        reuse_base = _reuse_base or (connection is None and _PACKAGE_CREATE_READBACK.get())
        local_base = (c, run_id, env) if reuse_base and release_id else None
        report = decorate(deepcopy(env) if local_base else env, store._events(c, run_id))
        from product_mvp.operator.agent_import import project_review_annotations
        project_review_annotations(c, report)
        context = store._context(c, report['projectId'])
        from product_mvp.operator.final_values import is_m01_report
        if is_m01_report(report):
            from product_mvp.runtime.bridge_part_scope import require_member,BridgePartError
            try:member=require_member(c,settings,report['projectId'],adapter_run_id=report['adapterRunId'])
            except BridgePartError as error:raise ExportBlocked(str(error)) from None
            report['_verifiedBridgeSelection']=member['selection']
            if env.get('_rowNotFoundAuthority') and any(not a.get('authorityCurrent') for a in env['_rowNotFoundAuthority'].values()):
                raise ExportBlocked('AUTHORITY_NOT_CURRENT')
        if local_base is not None:
            final_env = store._envelope(c, release_id, _load_state_base=local_base)
            final = decorate(final_env, store._events(c, release_id))
        else:
            final = decorate(store._envelope(c, release_id), store._events(c, release_id)) if release_id else None
        spec_pairs = None
        if final is not None:
            from product_mvp.operator.final_values import current_final_version
            from product_mvp.operator.specification_pairs import load_pair_authority
            spec_pairs = load_pair_authority(c, report, settings.storage_root, final.get('proposal', {}).get('choices', ()))
            # A requested historical final cannot discharge stale row history.
            # This read-snapshot proof is derived after hashing source authority.
            final['_currentFinalHeadVerified'] = (current_final_version(c, report['projectId'],
                report['adapterRunId']) == release_id)
        snapshot_id, report['adapterRunStatus'] = c.execute('SELECT input_snapshot_id,status FROM adapter_runs WHERE id=%s', (report['adapterRunId'],)).fetchone()
        with c.cursor() as cursor:
            if not _snapshot_integrity(cursor, snapshot_id)['verified']:
                raise ExportBlocked('INPUT_SNAPSHOT_INTEGRITY_FAILED')
        stored_schema = c.execute('SELECT schema_payload,source_kind FROM input_snapshots WHERE id=%s', (snapshot_id,)).fetchone()
        schema = stored_schema[0]
        source_kind = stored_schema[1]
        from product_mvp.writeback.row_notes import load_notes
        specification_notes = description_notes = ()
        if final is not None:
            from product_mvp.operator.specification_pairs import conflict_selections, stored_conflict_notes
            selections = conflict_selections(final)
            if selections:
                verification = {'runId': final['runId'], 'revision': final['reviewRevision']}
                specification_notes = stored_conflict_notes(c, report['runId'], verification, selections)
                report['_ownerSpecificationSelections'] = selections
            description_selections = conflict_selections(final, description=True)
            if description_selections:
                verification = {'runId': final['runId'], 'revision': final['reviewRevision']}
                description_notes = stored_conflict_notes(c, report['runId'], verification,
                                                          description_selections, description=True)
                report['_ownerDescriptionSelections'] = description_selections
        from product_mvp.operator.photo_work import load as load_photo_work
        photo_work = load_photo_work(c, report['projectId'])
        report['_frozenRowNotes'] = load_notes(c, report['projectId'], report,
            specification_notes=specification_notes, description_notes=description_notes)
        records = c.execute('''SELECT rr.id,p.source_row_number,p.part_number,p.input_snapshot
            FROM adapter_row_runs rr JOIN product_rows p ON p.id=rr.product_row_id
            WHERE rr.adapter_run_id=%s ORDER BY p.source_row_number''', (report['adapterRunId'],)).fetchall()
        inputs = {f'runtime-row-{r[0]}': {'sourceRow': r[1], 'partNumber': r[2], 'inputSnapshot': r[3]} for r in records}
        registry = build_registry(settings.rules_xlsx_path, settings.column_selection_csv_path)
        if source_kind == 'GOOGLE_SHEETS':
            # _snapshot_integrity above independently rebuilds the GOOGLE_SHEETS
            # schema/roles from immutable M01 owners; current CSV selection cannot
            # replace those frozen positional bindings.
            from product_mvp.inputs.prepared import prepared_template_contract
            try:
                contract = prepared_template_contract(schema, registry, context=context)
            except (KeyError, ValueError, TypeError):
                raise ExportBlocked('SCHEMA_POLICY_CHANGED') from None
        else:
            contract = build_template_contract([c['rawHeader'] for c in schema['columns']], read_column_selection(settings.column_selection_csv_path), registry, context=context, snapshot_id=str(snapshot_id))
        plan = prepare(report, schema, inputs, contract, final, storage_root=settings.storage_root,
            variant_object_proof=env.get('_variantObjectProof'),
            **({'spec_pair_authority': spec_pairs} if spec_pairs is not None else {}),
            **({'photo_work': photo_work} if photo_work['flaws'] or photo_work['copies'] else {}))
        if _RETAINED_EXPORT_CHECKS.get() and plan['status'] == 'ELIGIBLE':
            _require_retained_export(plan, c, env, report, final, settings.storage_root)
        return plan


def _csv_rows(plan):
    result, cells = [], []
    numbers = [None, *[proof.get('sourceRow') for proof in plan.get('provenance') or [{}] * len(plan['rows'])]]
    for number, row in zip(numbers, [plan['headers'], *plan['rows']], strict=True):
        result.append([])
        for header, value in zip(plan['headers'], row, strict=True):
            try:
                result[-1].append(csv_cell_text(value))
            except CsvCellBlocked:
                cells.append({'sourceRow': number, 'field': header})
                result[-1].append('')
    for row in plan.get('leftEmptyRows') or ():  # Reported in a CSV of their own.
        try:
            csv_cell_text(row['partNumber'])
        except CsvCellBlocked:
            cells.append({'sourceRow': row['sourceRow'], 'field': 'Part #'})
    unsafe = CsvCellBlocked('UNSAFE_CSV_CELL') if cells else None
    if unsafe:
        unsafe.cells = tuple(cells)
    return result, unsafe


def _original(asset):
    """The approved source file of a delivered copy: a JPG copy may come from a PNG or WEBP original."""
    if 'deliveredAs' not in asset:
        return asset
    suffix = {'image/jpeg': '.jpg', 'image/png': '.png', 'image/webp': '.webp'}.get(asset['mimeType'], '')
    return {**asset, 'filename': str(PurePath(asset['filename']).with_suffix(suffix))}


def _photo_copy(storage_root, asset):
    if 'copySha256' in asset:  # ADR 0071: the approved retouched copy; its original must still be there unchanged.
        from product_mvp.evidence.photo_copy import MIME, copy_body
        asset_body(storage_root, _original(asset))
        body, proof = prepare_image(copy_body(storage_root, asset['copySha256']), filename=asset['filename'],
            expected_sha256=asset['copySha256'], applicability_approved=True, source_mime=MIME)
        return body, {**proof, 'retouchedFromSha256': asset['sha256']}
    return prepare_image(asset_body(storage_root, _original(asset)), filename=asset['filename'],
        expected_sha256=asset['sha256'], applicability_approved=True,
        source_mime=asset['mimeType'] if 'deliveredAs' in asset else None)


def package_entries(plan, storage_root):
    from product_mvp.fields.accessories.resolver import VERSION as ACCESSORIES_VERSION, RELATION_VERSION
    if plan['status'] != 'ELIGIBLE' or plan['issues']:
        raise ExportBlocked('UNRESOLVED_EXPORT_GATES')
    material = {k: v for k, v in plan.items() if k not in {'planToken', 'status', 'readyForExport'}}
    if digest(material) != plan['planToken']:
        raise ExportBlocked('PLAN_INTEGRITY_FAILED')
    if plan.get('version') != VERSION or plan.get('imagePolicy') != IMAGE_POLICY:
        raise ExportBlocked('IMAGE_POLICY_CHANGED_REPLAN_REQUIRED')
    if plan.get('measurementPolicy') != MEASUREMENT_POLICY:
        raise ExportBlocked('MEASUREMENT_POLICY_CHANGED_REPLAN_REQUIRED')
    if plan.get('automationPolicyVersion') != AUTOMATION_VERSION:
        raise ExportBlocked('AUTOMATION_POLICY_CHANGED_REPLAN_REQUIRED')
    if plan.get('accessoriesPolicyVersion') != [ACCESSORIES_VERSION, RELATION_VERSION]:
        raise ExportBlocked('ACCESSORIES_POLICY_CHANGED_REPLAN_REQUIRED')
    csv_rows, unsafe = _csv_rows(plan)
    side_text = cell_text if unsafe else csv_cell_text  # A closed package still finishes its other checks.
    stream = io.StringIO(newline='')
    csv.writer(stream, lineterminator='\r\n').writerows(csv_rows)
    text = stream.getvalue()
    if not unsafe and list(csv.reader(io.StringIO(text))) != [plan['headers'], *plan['rows']]:
        raise ExportBlocked('CSV_ROUNDTRIP_FAILED')
    entries = {'products.csv': text.encode('utf-8-sig')}
    from product_mvp.fields.measurements.estimate_proof import FINAL_METHOD, validate_estimate
    estimates = []
    for row in plan.get('provenance', ()):
        for cell in row.get('cells', ()):
            proof = cell.get('provenance', {})
            if proof.get('method') != FINAL_METHOD and 'estimate' not in proof:
                continue
            try:
                if proof.get('method') != FINAL_METHOD:
                    raise ValueError('ESTIMATE_PROVENANCE_INVALID')
                estimate = validate_estimate(cell['field'],cell['value'],proof.get('estimate'))
            except (KeyError,TypeError,ValueError) as error:
                raise ExportBlocked('ESTIMATE_PROVENANCE_INVALID') from error
            estimates.append([side_text(row['partNumber']),cell['field'],cell['value'],
                              '–'.join(estimate['interval']),estimate['confidence']])
    if estimates:
        estimate_stream = io.StringIO(newline='')
        csv.writer(estimate_stream,lineterminator='\r\n').writerows([
            ['Part #','field','value','interval','confidence'],*estimates])
        entries['estimates.csv'] = estimate_stream.getvalue().encode('utf-8-sig')
    if plan.get('leftEmptyRows'):
        report_stream = io.StringIO(newline='')
        csv.writer(report_stream, lineterminator='\r\n').writerows([['Part #','sourceRow','reason'], *[
            [side_text(r['partNumber']),r['sourceRow'],side_text(r['reason'])] for r in plan['leftEmptyRows']]])
        entries['left-empty-rows.csv'] = report_stream.getvalue().encode('utf-8-sig')
    size = sum(len(body) for body in entries.values())
    if size > MAX_PACKAGE:
        raise ExportBlocked('PACKAGE_SIZE_LIMIT')
    derivatives = []
    for asset in plan['files']:
        if asset['kind'] == 'image':
            try:
                body, proof = _photo_copy(storage_root, asset)
            except ImageProcessingError as exc:
                raise ExportBlocked(str(exc)) from exc
            derivatives.append(proof)
        else:
            body = asset_body(storage_root, asset)
        size += len(body)
        if size > MAX_PACKAGE:
            raise ExportBlocked('PACKAGE_SIZE_LIMIT')
        field = asset.get('field', 'Datasheets' if asset['kind'] == 'pdf' else 'Image')
        if field not in MEDIA_FIELDS or (field == 'Datasheets') != (asset['kind'] == 'pdf'):
            raise ExportBlocked('INVALID_MEDIA_FIELD')
        path = ('Images' if 'deliveredAs' in asset else field) + '/' + safe_filename(asset['filename'])
        if entries.get(path, body) != body:
            raise ExportBlocked('FILENAME_COLLISION')
        entries[path] = body
    if unsafe:  # Raised last: every other check of this package has passed.
        raise unsafe
    return entries


def package_manifest(plan, storage_root, archive_body):
    from product_mvp.collection.http_transport import redact_url

    def public(value):
        if isinstance(value, dict):
            return {key: public(item) for key, item in value.items()}
        if isinstance(value, list):
            return [public(item) for item in value]
        if isinstance(value, str):
            return re.sub(r"""https?://[^\s<>"']+""",
                          lambda match: redact_url(match[0], hash_variant=False), value, flags=re.I)
        return value

    entries = package_entries(plan, storage_root)
    derivatives = []
    for asset in plan['files']:
        if asset['kind'] == 'image':
            _, proof = _photo_copy(storage_root, asset)
            derivatives.append(proof)
    return json.dumps({**public(plan), 'imageDerivatives': derivatives, 'status': 'EXPORTED_SNAPSHOT',
        'checksums': {k: hashlib.sha256(v).hexdigest() for k, v in entries.items()},
        'archiveSha256': hashlib.sha256(archive_body).hexdigest(),
        'originalUnchanged': True, 'revalidateBeforeDelivery': True,
        'csvImportNote': 'Import CSV as text to preserve leading zeroes and exact Part #. No formulas are evaluated.'},
        ensure_ascii=False, indent=2).encode('utf-8')


def publish(plan, storage_root, expected_token, recheck, *, return_body=False):
    if expected_token != plan['planToken']:
        raise ExportBlocked('PLAN_TOKEN_CHANGED')
    entries = package_entries(plan, storage_root)
    root = Path(storage_root).resolve()
    output = root / 'exports' / 'controlled'
    output.mkdir(parents=True, exist_ok=True)
    if not output.resolve().is_relative_to(root) or output.is_symlink():
        raise ExportBlocked('EXPORT_PATH_ESCAPE')
    target = output / (plan['planToken'] + '.zip')
    fd, temporary = tempfile.mkstemp(prefix='.pending-', suffix='.zip', dir=output)
    try:
        with os.fdopen(fd, 'w+b') as stream:
            with zipfile.ZipFile(stream, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
                for name, body in entries.items():
                    info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
                    info.compress_type = zipfile.ZIP_DEFLATED
                    archive.writestr(info, body)
            stream.flush(); os.fsync(stream.fileno())
        body = Path(temporary).read_bytes()
        manifest = package_manifest(plan, storage_root, body)
        with retained_export_checks():
            current = recheck()
        if current['planToken'] != expected_token or current['status'] != 'ELIGIBLE':
            raise ExportBlocked('APPROVAL_OR_EVIDENCE_CHANGED')
        from product_mvp.evidence.archive import SourceArchive
        sidecar = target.with_suffix('.manifest.json')
        if sidecar.is_symlink():
            raise ExportBlocked('EXPORT_PATH_ESCAPE')
        linked = False
        try:
            os.link(temporary, target)  # Atomic, no overwrite, safe concurrent replay.
            linked = True
        except FileExistsError:
            if target.is_symlink() or target.read_bytes() != body:
                raise ExportBlocked('EXISTING_PACKAGE_CHANGED') from None
        try:
            SourceArchive(output)._write_once(sidecar, manifest)
        except Exception as exc:
            if linked and os.path.samestat(os.lstat(target), os.stat(temporary)):
                target.unlink()
            raise ExportBlocked('PACKAGE_MANIFEST_CHANGED') from exc
        return body if return_body else target
    finally:
        Path(temporary).unlink(missing_ok=True)


def verify_package(plan, storage_root, path, *, manifest_path=None):
    import stat

    expected = package_entries(plan, storage_root)
    with zipfile.ZipFile(path) as archive:
        entries = archive.infolist()
        if (archive.namelist() != list(expected)
                or sum(i.file_size for i in entries) > MAX_PACKAGE + 50 * 1024 * 1024
                or any(i.external_attr & 0x10
                       or stat.S_IFMT(i.external_attr >> 16) not in (0, stat.S_IFREG) for i in entries)):
            raise ExportBlocked('PACKAGE_CONTENTS_CHANGED')
        for name, body in expected.items():
            if archive.read(name) != body:
                raise ExportBlocked('PACKAGE_CONTENTS_CHANGED')
    if isinstance(path, (str, Path)) or manifest_path is not None:
        target = Path(path) if isinstance(path, (str, Path)) else None
        sidecar = Path(manifest_path) if manifest_path is not None else target.with_suffix('.manifest.json')
        archive_body = target.read_bytes() if target is not None else path.getvalue()
        if sidecar.is_symlink() or not sidecar.is_file() or sidecar.read_bytes() != package_manifest(plan, storage_root, archive_body):
            raise ExportBlocked('PACKAGE_MANIFEST_CHANGED')
    return True


def require_delivery_authority(settings):
    from product_mvp.db import DatabaseRestoreGuardUnavailable, read_installation_guard
    from product_mvp.operator.postgres import PostgresOperatorStore

    store = PostgresOperatorStore(settings.storage_root, settings.database_url.get_secret_value(), settings=settings)
    try:
        with store.connect() as connection:
            if read_installation_guard(connection)['status'] != 'READY':
                raise ExportBlocked('RESTORE_NOT_READY')
    except DatabaseRestoreGuardUnavailable:
        raise ExportBlocked('RESTORE_NOT_READY') from None


def command_history(settings,run_id):
    """Explicit export-command barrier context; never used by load_state/GET."""
    from contextlib import contextmanager
    from product_mvp.operator.postgres import PostgresOperatorStore
    from product_mvp.operator.revision_store import verify_command_revisions_full
    @contextmanager
    def checked():
        store=PostgresOperatorStore(settings.storage_root,settings.database_url.get_secret_value(),settings=settings)
        with store.connect() as connection:
            connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            verify_command_revisions_full(connection,run_id,project_id=run_id.rsplit('-runtime-',1)[0])
            yield
    return checked()


def main():
    from product_mvp.config import get_settings
    parser = argparse.ArgumentParser(description='Local export; read-only check by default; no AI/Google calls')
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--publish-token')
    parser.add_argument('--verify', type=Path)
    parser.add_argument('--save-check', action='store_true')
    args = parser.parse_args()
    try:
        settings = get_settings()
        plan = load_state(settings, args.run_id)
        result = {k: plan[k] for k in ('runId', 'status', 'planToken', 'issues', 'boxQtyExceptions', 'readyForExport')}
        if args.save_check and (args.publish_token or args.verify):
            raise ExportBlocked('SAVE_CHECK_IS_A_SEPARATE_OPERATION')
        if args.publish_token and args.verify:
            raise ExportBlocked('CHOOSE_PUBLISH_OR_VERIFY')
        if args.publish_token:
            def current():
                require_delivery_authority(settings)
                return load_state(settings, args.run_id)

            require_delivery_authority(settings)
            with command_history(settings,args.run_id):
                path = publish(plan, settings.storage_root, args.publish_token, current)
            result.update(status='EXPORTED_SNAPSHOT', path=str(path))
        elif args.verify:
            require_delivery_authority(settings)
            verify_package(plan, settings.storage_root, args.verify)
            if load_state(settings, args.run_id)['planToken'] != plan['planToken']:
                raise ExportBlocked('APPROVAL_OR_EVIDENCE_CHANGED')
            require_delivery_authority(settings)
            result.update(status='PACKAGE_CURRENT')
        elif plan['status'] == 'ELIGIBLE':
            package_entries(plan, settings.storage_root)  # Check physical media before claiming eligibility.
        if args.save_check:
            from product_mvp.evidence.archive import SourceArchive
            with command_history(settings,args.run_id):
                archive = SourceArchive(settings.storage_root / 'exports' / 'checks')
                path = archive._inside_root(Path(plan['planToken'] + '.json'))
                archive._write_once(path, json.dumps(result, ensure_ascii=False, indent=2).encode('utf-8'))
            result['checkPath'] = str(path)
        print(json.dumps(result, ensure_ascii=False))
        if plan['status'] == 'BLOCKED':
            raise SystemExit(2)
    except Exception as exc:
        code = str(exc) if isinstance(exc, ExportBlocked) else type(exc).__name__
        print(json.dumps({'status': 'BLOCKED', 'code': code, 'readyForExport': False}))
        raise SystemExit(2)


if __name__ == '__main__':
    main()
