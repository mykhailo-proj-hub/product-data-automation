"""Immutable final-value proposals; only the PostgreSQL journal grants approval.

No network, AI dispatch, source mutation or automatic product approval here.
Every proposal names its complete source-review state. Edits create a new ID.
"""
from __future__ import annotations

import json
import re
from copy import deepcopy
from pathlib import Path

from product_mvp.operator.review import review_envelope
from product_mvp.operator.source_review import digest, binding, source_options
from product_mvp.operator.source_binding import _BindingScope
from product_mvp.operator import name_only_description
from product_mvp.operator.store import OperatorStoreError, OperatorConflictError, _safe_id
from product_mvp.evidence.archive import SourceArchive
from product_mvp.fields.value_format import MEDIA_NAMES, MEDIA_NAMES_V2
from product_mvp.fields.text.policy import text_issues, VERSION as TEXT_POLICY_VERSION
from product_mvp.evidence.images import POLICY as IMAGE_POLICY
from product_mvp.fields.measurements.policy import POLICY as MEASUREMENT_POLICY, FIELDS as PHYSICAL, rounded
from product_mvp.fields.automatic import decisions as automatic_decisions, effective_fields

# Existing import consumers (export/writeback) share the same bounded grammar.
from product_mvp.runtime.report_store import RELEASE_REFERENCE as RELEASE, _release_id
TEXT = {'Name', 'Description', 'Specification'}
MEDIA = {'Image', 'Images', 'Datasheets'}
TAXONOMY = {'Category', 'Google Product Category'}


def is_m01_report(report):
    return report.get('collectionMode') == 'M01' or any(
        row.get('bridge', {}).get('format') == 'M02_BRIDGE_ROW_RESULT_V1' for row in report.get('rows', []))


def physical_value_allowed(report, field, value):
    return not (is_m01_report(report) and field == 'Weight' and isinstance(value, dict)
        and value.get('method') in {'ENGINEERING_ESTIMATE', 'DERIVED_NET'})


def register_final_version(connection, project_id, runtime_id, final_id):
    match = RELEASE.fullmatch(final_id)
    if match is None or match[1] != f'{project_id}-runtime-{runtime_id}':
        raise OperatorStoreError('Final version belongs to another runtime')
    # Mandatory fresh integrity guard before mutations and exact registration
    # replay. It grants no approval and inherits the caller's transaction.
    from product_mvp.operator.revision_store import verify_run_revisions_full
    verify_run_revisions_full(connection, match[1], project_id=project_id)
    verify_run_revisions_full(connection, final_id, project_id=project_id)
    connection.execute('''INSERT INTO m01_final_version_heads(project_id,adapter_run_id)
        VALUES(%s,%s) ON CONFLICT DO NOTHING''', (project_id, runtime_id))
    head = connection.execute('''SELECT revision FROM m01_final_version_heads
        WHERE project_id=%s AND adapter_run_id=%s FOR UPDATE''', (project_id, runtime_id)).fetchone()
    old = connection.execute('''SELECT revision FROM m01_final_versions
        WHERE project_id=%s AND adapter_run_id=%s AND final_version_ref=%s''',
        (project_id, runtime_id, final_id)).fetchone()
    if old is not None:
        return old[0]  # Exact content replay never promotes an older version.
    revision = (head[0] or 0) + 1
    connection.execute('''INSERT INTO m01_final_versions(project_id,adapter_run_id,revision,final_version_ref,proposal_sha256)
        VALUES(%s,%s,%s,%s,%s)''', (project_id, runtime_id, revision, final_id, match[2]))
    connection.execute('''UPDATE m01_final_version_heads SET revision=%s
        WHERE project_id=%s AND adapter_run_id=%s''', (revision, project_id, runtime_id))
    return revision


def current_final_version(connection, project_id, runtime_id):
    rows = connection.execute('''SELECT v.final_version_ref FROM m01_final_version_heads h
        JOIN m01_final_versions v USING(project_id,adapter_run_id,revision)
        WHERE h.project_id=%s AND h.adapter_run_id=%s''', (project_id, runtime_id)).fetchall()
    if not rows:
        return None
    if len(rows) != 1:
        raise OperatorConflictError('FINAL_VERSION_AMBIGUOUS')
    return rows[0][0]


def proposal_path(root, run_id):
    _release_id(run_id)
    root = Path(root).resolve()
    path = root / 'operator' / 'final-values' / (run_id + '.json')
    if not path.resolve().is_relative_to(root) or any(p.is_symlink() for p in (path, path.parent, path.parent.parent)):
        raise OperatorStoreError('Unsafe final-value path')
    return path


def save_proposal(root, report, expected, choices, *, html_boundary_proof=None, variant_object_proof=None,
                  spec_pair_authority=None, photo_work=None):
    if binding(report) != expected:
        raise OperatorConflictError('Source review changed; reload before creating a version')
    if not isinstance(choices, list) or len(choices) > 125000:
        raise OperatorStoreError('Invalid final choices')
    from product_mvp.operator import unconfirmed
    if any(isinstance(c, dict) and c.get('kind') == unconfirmed.METHOD for c in choices):
        raise OperatorStoreError('Unconfirmed fields are server-projected')
    from product_mvp.operator.empty_source import frozen_choices
    try:
        choices = frozen_choices(report, choices)
    except ValueError as error:
        raise OperatorStoreError(str(error)) from None
    not_found = {r['rowId'] for r in report['rows'] if r.get('rowNotFound', {}).get('valid') is True}
    if any(isinstance(c, dict) and c.get('rowId') in not_found for c in choices):
        raise OperatorStoreError('ROW_NOT_FOUND_VALUES_FORBIDDEN')
    left_empty = {r['rowId'] for r in report['rows'] if r.get('rowLeaveEmpty', {}).get('valid') is True}
    if any(isinstance(c, dict) and c.get('rowId') in left_empty for c in choices):
        raise OperatorStoreError('ROW_LEAVE_EMPTY_VALUES_FORBIDDEN')
    rows = {r['rowId']: r for r in report['rows']}
    from product_mvp.inputs.cell_scope import allows, row_scope
    scopes = {r['rowId']: row_scope(r) for r in report['rows']}
    seen = set()
    for c in choices:
        if not isinstance(c, dict) or c.get('rowId') not in rows or not isinstance(c.get('field'), str):
            raise OperatorStoreError('Choice must name a current row and field')
        if c['field'] == 'Description' and c.get('kind') == 'EMPTY':
            from product_mvp.operator.agent_field_empty import available
            if available(report, rows[c['rowId']], 'Description'):
                raise OperatorStoreError('Use the reviewed Name-only Description choice when no Description is proven')
        if c.get('kind') == 'EMPTY' and c['field'] in report.get('raisedRequiredFields', ()):
            # Refused before a version exists: a later refusal would replace the approved FINAL.
            raise OperatorStoreError('The operator made this column required; it cannot be left empty')
        if not allows(scopes[c['rowId']], c['field']):
            raise OperatorStoreError('M01_CELL_OUTSIDE_SCOPE')
        key = (c['rowId'], c['field'])
        if key in seen:
            raise OperatorStoreError('Duplicate final field')
        seen.add(key)
    from product_mvp.operator.photo_selection import reject_excluded_choices
    reject_excluded_choices(report, choices)
    from product_mvp.operator.draft_choices import prepare_text_choices, reproducible_description
    history_keys = None

    def verified_description_history(choice):
        nonlocal history_keys
        if history_keys is None:
            history_keys = set()
            # Read only immutable versions of this run, verifying their digest,
            # safe path and current source-review binding. No DB approvals or
            # client-supplied "generated" flags grant ownership of a prefix.
            directory = proposal_path(root, report['runId'] + '-release-' + '0' * 64).parent
            for path in directory.glob(report['runId'] + '-release-*.json'):
                try:
                    previous = read_proposal(root, path.stem)
                except (OSError, ValueError, OperatorStoreError):
                    continue
                if previous.get('source') != expected:
                    continue
                for item in previous.get('choices', []):
                    if (item.get('field') == 'Description' and item.get('kind') == 'TEXT'
                            and reproducible_description(report, previous['choices'], item)):
                        history_keys.add(digest([item.get('rowId'), item.get('refs'), item.get('draftTransformation')]))
        return digest([choice.get('rowId'), choice.get('refs'), choice.get('draftTransformation')]) in history_keys

    choices = prepare_text_choices(report, choices, verified_description_history=verified_description_history)
    from product_mvp.operator.media_choices import prepare_media_choices, inherited_media_choices, SOURCE_MEDIA_VERSION
    explicit_keys = {(c['rowId'],c['field']) for c in choices}
    inherited_choices = [c for c in inherited_media_choices(report,choices)
        if c['rowId'] not in not_found | left_empty and allows(scopes[c['rowId']], c['field'])]
    inherited_keys = {(c['rowId'],c['field']) for c in inherited_choices}
    from product_mvp.operator.photo_work import selected as photo_work_of
    photo_pins = photo_work_of(report, choices, inherited_choices, photo_work)
    combined = prepare_media_choices(report, root, [*choices,*inherited_choices],inherited_keys=inherited_keys,naming=MEDIA_NAMES,
                                     copies=photo_pins['photoCopies'])
    choices = [c for c in combined if (c['rowId'],c['field']) in explicit_keys]
    inherited = [c for c in combined if (c['rowId'],c['field']) not in explicit_keys]
    from product_mvp.operator.specification_draft import compose
    from product_mvp.operator.corrections import final_facts, options as correction_options
    for choice in choices:
        if choice.get('kind') == 'SPECIFICATION':
            row = next(r for r in report['rows'] if r['rowId'] == choice['rowId'])
            if choice.get('field') != 'Specification':
                raise OperatorStoreError('Complete specification choice belongs only to Specification')
            compose(report, row, choice, final_facts(report, row), correction_options(report, row),
                    spec_pair_authority=spec_pair_authority)
    from product_mvp.operator.photo_selection import VERSION as PHOTO_SELECTION_VERSION
    proposal = {'version': 1, 'source': expected, 'choices': choices,
                'photoSelectionPolicyVersion': PHOTO_SELECTION_VERSION,
                'sourceMediaNamingPolicyVersion':SOURCE_MEDIA_VERSION,'inheritedMediaChoices':inherited,
                # Not a *PolicyVersion key: photos are never carried over, so their names must not stop the other fields.
                'mediaNames':MEDIA_NAMES,
                # Flaws and retouched copies of the chosen photos as known now (ADR 0071); no key means there are none.
                **{key: value for key, value in photo_pins.items() if value}}
    from product_mvp.operator.html_boundary import VERSION as HTML_BOUNDARY_VERSION, checked_proof, validate as validate_html_boundary
    checked = checked_proof(report) if html_boundary_proof is None else html_boundary_proof
    proposal.update(htmlBoundaryPolicyVersion=HTML_BOUNDARY_VERSION, htmlBoundaryProof=validate_html_boundary(report, checked))
    from product_mvp.operator.variant_object_proof import required as variant_required
    if any(variant_required(report)):
        from product_mvp.operator.variant_object_proof import VERSION as VARIANT_VERSION, checked_proof as variant_checked, validate as variant_validate
        variant = variant_validate(report, variant_checked(report) if variant_object_proof is None else variant_object_proof)
        proposal.update(variantObjectPolicyVersion=VARIANT_VERSION, variantObjectProof=variant,
            variantObjectProofSha256=variant['sha256'])
    from product_mvp.operator.empty_source import KIND as EMPTY_KIND, VERSION as EMPTY_VERSION
    if any(c.get('kind') == EMPTY_KIND for c in choices):
        proposal['emptySourcePolicyVersion'] = EMPTY_VERSION
    records = unconfirmed.project(report, proposal, report.get('automaticFieldPolicies', {}))
    if records:
        proposal['unconfirmedValues'] = digest(list(records.values()))
    body = json.dumps(proposal, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
    if len(body) > 2 * 1024 * 1024:
        raise OperatorStoreError('Final proposal exceeds 2 MiB')
    run_id = report['runId'] + '-release-' + digest(proposal)
    SourceArchive._write_once(proposal_path(root, run_id), body)
    return run_id


def read_proposal(root, run_id):
    path = proposal_path(root, run_id)
    if path.stat().st_size > 2 * 1024 * 1024:
        raise OperatorStoreError('Final proposal exceeds size limit')
    result = json.loads(path.read_text(encoding='utf-8'))
    match = RELEASE.fullmatch(run_id)
    if digest(result) != match[2] or result.get('source', {}).get('runId') != match[1] or result.get('version') != 1:
        raise OperatorStoreError('Final proposal integrity mismatch')
    return result


def taxonomy(root, catalog_id, field, value):
    from product_mvp.inputs.google_taxonomy_snapshot import FIELD, MAX_SNAPSHOT_BYTES, installed_document
    _safe_id(catalog_id, 'taxonomy ID')
    root = Path(root).resolve()
    path = root / 'config' / 'taxonomies' / (catalog_id + '.json')
    if not path.resolve().is_relative_to(root) or any(p.is_symlink() for p in (path, *path.parents) if p != root.parent):
        raise ValueError('Unsafe taxonomy path')
    if path.stat().st_size > (MAX_SNAPSHOT_BYTES if field == FIELD else 5 * 1024 * 1024):
        raise ValueError('Taxonomy too large')
    doc = json.loads(path.read_text(encoding='utf-8'))
    if (doc.get('field') != field or not isinstance(doc.get('version'), str) or not doc['version'].strip()
            or not re.match(r'^https://[^/]+/', doc.get('sourceUrl', ''))
            or not isinstance(doc.get('paths'), list) or not isinstance(value, str) or not value.strip()
            or any(not isinstance(p, str) or not p.strip() for p in doc['paths']) or value not in doc['paths']):
        raise ValueError('Exact path in a versioned taxonomy is required')
    if field == FIELD:
        installed_document(doc, catalog_id)
    return {'catalogId': catalog_id, 'version': doc['version'], 'sourceUrl': doc['sourceUrl'],
            'sourceSha256': digest(doc), 'path': value}


def build_final_envelope(base,proposal,run_id,context,root,drafts=(),*,html_boundary_proof=None,variant_object_proof=None,imported_text_authority=None,estimate_authority=None,source_authority=None,spec_pair_authority=None,measurement_authority=None):
    from product_mvp.operator.html_boundary import VERSION,INVALID,verified_context,checked_proof
    binding_scope = _BindingScope(base)
    from product_mvp.operator.variant_object_proof import final_context
    variant = final_context(base, proposal, variant_object_proof)
    try:
        if 'htmlBoundaryPolicyVersion' not in proposal and 'htmlBoundaryProof' not in proposal:
            return _build_final_envelope(base,proposal,run_id,context,root,drafts,_binding_scope=binding_scope,variant=variant,imported_text_authority=imported_text_authority,estimate_authority=estimate_authority,source_authority=source_authority,spec_pair_authority=spec_pair_authority,measurement_authority=measurement_authority)
        if proposal.get('htmlBoundaryPolicyVersion')!=VERSION or not isinstance(proposal.get('source'),dict):
            raise OperatorStoreError(INVALID)
        current=proposal['source']==binding_scope.get(base, binding)
        with verified_context(base,proposal.get('htmlBoundaryProof'),source_binding=proposal['source'],
                require_current_facts=current) as boundary:
            if current:
                fresh=html_boundary_proof if html_boundary_proof is not None else checked_proof(base)
                # Equality with the fully validated stored proof also validates the
                # supplied fresh proof; a second whole-report validation adds no guard.
                if boundary.proof()!=fresh:raise OperatorStoreError(INVALID)
            return _build_final_envelope(base,proposal,run_id,context,root,drafts,boundary=boundary,_binding_scope=binding_scope,variant=variant,imported_text_authority=imported_text_authority,estimate_authority=estimate_authority,source_authority=source_authority,spec_pair_authority=spec_pair_authority,measurement_authority=measurement_authority)
    finally:
        if variant is not None and variant.get('verified') is not None:variant['verified'].close()


def _build_final_envelope(base,proposal,run_id,context,root,drafts=(),*,boundary=None,_binding_scope=None,variant=None,imported_text_authority=None,estimate_authority=None,source_authority=None,spec_pair_authority=None,measurement_authority=None):
    """Derive candidates, never accept approval flags or client provenance."""
    binding_scope = _binding_scope if _binding_scope is not None else _BindingScope(base)
    from product_mvp.fields.value_format import cell_text,media_references,SHA
    from product_mvp.operator.html_boundary import VERSION as HTML_BOUNDARY_VERSION,sources_affected,REASON as HTML_BOUNDARY_REASON
    from product_mvp.operator.variant_object_proof import VERSION as VARIANT_VERSION, has_dependencies
    fields = effective_fields({f['name']: f for f in context['fields']})
    from product_mvp.inputs.cell_scope import allows, row_scope
    scopes = {r['rowId']: row_scope(r) for r in base['rows']}
    not_found = {r['rowId'] for r in base['rows'] if r.get('rowNotFound', {}).get('valid') is True}
    left_empty = {r['rowId'] for r in base['rows'] if r.get('rowLeaveEmpty', {}).get('valid') is True}
    for choice in [*proposal['choices'], *proposal.get('inheritedMediaChoices', [])]:
        if choice.get('rowId') in left_empty:
            raise OperatorStoreError('ROW_LEAVE_EMPTY_VALUES_FORBIDDEN')
        if choice.get('rowId') in not_found:
            raise OperatorStoreError('ROW_NOT_FOUND_VALUES_FORBIDDEN')
        if choice.get('rowId') in scopes and not allows(scopes[choice['rowId']], choice.get('field')):
            raise OperatorStoreError('M01_CELL_OUTSIDE_SCOPE')
    from product_mvp.operator.unconfirmed import replay
    unconfirmed = replay(base, proposal, fields)
    current = proposal['source'] == binding_scope.get(base, binding) and unconfirmed is not None
    from product_mvp.operator.media_choices import SOURCE_MEDIA_VERSION, inherited_media_proof
    if 'version' not in proposal and 'sourceMediaNamingPolicyVersion' not in proposal:
        # Fresh in-memory builders have not frozen a proposal yet. Historical
        # persisted versioned proposals keep their original policy and layout.
        from product_mvp.operator.media_choices import inherited_media_choices, prepare_media_choices
        proposal = deepcopy(proposal)
        explicit_keys = {(c['rowId'],c['field']) for c in proposal['choices']}
        inherited_choices = [c for c in inherited_media_choices(base,proposal['choices'])
                             if c['rowId'] not in not_found and c['field'] in fields and fields[c['field']].get('automation') != 'M'
                             and allows(scopes[c['rowId']], c['field'])]
        combined = prepare_media_choices(base,root,[*proposal['choices'],*inherited_choices],
            inherited_keys={(c['rowId'],c['field']) for c in inherited_choices},_binding_scope=binding_scope)
        proposal['choices'] = [c for c in combined if (c['rowId'],c['field']) in explicit_keys]
        proposal['inheritedMediaChoices'] = [c for c in combined if (c['rowId'],c['field']) not in explicit_keys]
        proposal['sourceMediaNamingPolicyVersion'] = SOURCE_MEDIA_VERSION
    # An approved FINAL without this key was named by the older rule and stays exactly as approved.
    naming = proposal.get('mediaNames', MEDIA_NAMES_V2)
    inherited = proposal.get('inheritedMediaChoices',[]) if proposal.get('sourceMediaNamingPolicyVersion') == SOURCE_MEDIA_VERSION else []
    choices = [*proposal['choices'],*inherited]
    inherited_replay = {}
    # Two separate input sets, both bounded to this build. A failed complete
    # preparation remains a failure for this operation, never a usable result.
    gallery_preparation, media_preparation = {}, {}
    def prepared_once(selected_choices, state):
        if 'error' in state:
            raise state['error']
        if 'result' not in state:
            from product_mvp.operator.media_choices import prepare_media_choices
            try:
                inputs = deepcopy(selected_choices)
                for item in inputs:
                    previous = item.pop('mediaPreparation', None)
                    if previous:
                        item['refs'] = previous['inputRefs']
                        if item.get('field') == 'Datasheets': item['roles'] = previous['inputRoles']
                state['result'] = prepare_media_choices(base, root, inputs,
                    inherited_keys={(c['rowId'],c['field']) for c in inherited},naming=naming,
                    copies=proposal.get('photoCopies'),_binding_scope=binding_scope)
            except (KeyError, ValueError, TypeError, OSError, OperatorStoreError) as error:
                state['error'] = error
                raise
        return state['result']
    from product_mvp.operator.variant_handoff import resolve_current
    variant_resolution = resolve_current(base, context_current=bool(current
        and base.get('automaticContextCurrent') and context.get('variantsPolicy') == base.get('variantsPolicy')))
    from product_mvp.operator.agent_measurements import CHOICE as MEASUREMENT_CHOICE
    from product_mvp.operator.agent_measurement_final import covered_fields, covers_physical_hold
    rows, seen = [], set()
    retained_media_names = {}
    for source_row in base['rows']:
        row = {'rowId': source_row['rowId'], 'partNumber': source_row['partNumber'], 'status': 'REVIEW', 'fields': [], 'assets': []}
        scope = scopes[source_row['rowId']]
        if scope is not None:
            row['m01CellScope'] = deepcopy(scope)
        if source_row['rowId'] in left_empty:
            row['rowResolutionProof'] = deepcopy(source_row['rowLeaveEmpty']['resolution'])
            rows.append(row)
            continue
        if source_row['rowId'] in not_found:
            row['rowResolutionProof'] = deepcopy(source_row['rowNotFound']['resolution'])
            rows.append(row)
            continue
        reviewed_measurements = (measurement_authority or {}).get(row['rowId']) if current else None
        if reviewed_measurements:
            row['measurementRecord'] = deepcopy(reviewed_measurements['record'])
            if reviewed_measurements['omission']:
                unconfirmed[(row['rowId'], 'Specification')] = reviewed_measurements['omission']
        facts, assets, approved, row_ok = source_options(base, source_row)
        from product_mvp.operator.corrections import options as correction_options, final_value
        from product_mvp.operator.source_applicability import options as reviewed_options
        corrections = correction_options(base, source_row)
        reviewed = reviewed_options(base, source_row)
        final_facts = {**facts, **reviewed, **corrections}
        from product_mvp.fields.measurements.physical import build_reviewed_measurements
        physical = build_reviewed_measurements(source_row, facts.values(), identity_approved=row_ok)
        automatic = automatic_decisions(base, source_row, fields,
            **({'html_boundary_context': boundary} if boundary is not None and current else {}),
            **({'variant_object_context':variant['verified']} if variant is not None and variant.get('verified') is not None else {}))
        automatic = {name: d for name, d in automatic.items() if allows(scope, name)}
        from product_mvp.fields.optional_absence import decisions as optional_absences
        omissions = optional_absences(base, source_row, fields)
        omissions = {name: d for name, d in omissions.items() if allows(scope, name)}
        from product_mvp.operator.photo_selection import images_omission, VERSION as PHOTO_SELECTION_VERSION
        # Existing immutable proposals retain their original field/proof layout
        # until their source binding changes. Only new proposals opt into omission.
        gallery = (images_omission(base, source_row, fields, choices=choices, root=root)
                   if proposal.get('photoSelectionPolicyVersion') == PHOTO_SELECTION_VERSION and allows(scope, 'Images') else None)
        explicit_gallery = [c for c in choices if c.get('rowId') == source_row['rowId'] and c.get('field') == 'Images']
        if gallery and explicit_gallery:
            # A client flag cannot turn an explicitly selected empty field into
            # an omission. Reproduce the complete server media preparation first.
            try:
                c = explicit_gallery[0]
                if len(explicit_gallery) != 1 or c.get('kind') != 'MEDIA' or c.get('refs') != [] or not c.get('mediaPreparation'):
                    raise ValueError('Explicit gallery choice')
                reproduced = prepared_once(choices, gallery_preparation)
                if next(x for x in reproduced if x.get('rowId') == source_row['rowId'] and x.get('field') == 'Images') != c:
                    raise ValueError('Stale gallery preparation')
            except (KeyError, ValueError, TypeError, OSError, OperatorStoreError):
                gallery = None
        if gallery:
            omissions['Images'] = gallery
        explicit_names = {c.get('field') for c in choices if c.get('rowId') == source_row['rowId']}
        # This branch is server-generated. A caller cannot select its kind or
        # supply its proof, and an explicit final choice always takes priority.
        for name, omission in omissions.items():
            explicit = [c for c in choices if c.get('rowId') == source_row['rowId'] and c.get('field') == name]
            empty_prepared_gallery = (name == 'Images' and len(explicit) == 1
                and explicit[0].get('kind') == 'MEDIA' and explicit[0].get('refs') == []
                and explicit[0].get('mediaPreparation'))
            if name in explicit_names and not empty_prepared_gallery:
                continue
            if empty_prepared_gallery:
                choices.remove(explicit[0])
            proof = {**omission['proof'], 'sourceBinding': binding_scope.get(base, binding)}
            row['fields'].append({'name': name, 'value': '', 'status': 'OMITTED',
                'optionalOmission': True, 'automaticAccepted': False,
                'requiresOperatorApproval': False, 'reviewRequired': False,
                'finalEligible': bool(current), 'finalProof': proof,
                'reviewReason': omission['reason'], 'excerpt': json.dumps(proof, ensure_ascii=False)})
        for (rid, name), record in (unconfirmed or {}).items():
            if rid != row['rowId'] or name in omissions or name in explicit_names:
                continue
            proof = {**record, 'sourceBinding': binding_scope.get(base, binding), 'finalRunId': run_id}
            row['fields'].append({'name': name, 'value': '', 'status': 'OMITTED',
                'valueNotConfirmed': True, 'automaticAccepted': False,
                'requiresOperatorApproval': False, 'reviewRequired': False,
                'finalEligible': bool(current and row_ok), 'finalProof': proof,
                'reviewReason': record['reason'], 'excerpt': json.dumps(proof, ensure_ascii=False)})
            explicit_names.add(name)
        for name in automatic:
            if name not in explicit_names and name not in omissions:
                choices.append({'rowId': source_row['rowId'], 'field': name, 'kind': 'AUTOMATIC'})
        for c in choices:
            if c.get('rowId') != row['rowId']:
                continue
            name = c.get('field'); key = (row['rowId'], name)
            policy = fields.get(name, {})
            value, proof, error = '', {}, None
            inherited_valid = False
            kind = c.get('kind')
            try:
                selected = [col for col in base.get('inputColumns', []) if col.get('fieldName') == name]
                if (key in seen or not policy or name in {'Part #', 'Keywords'} or policy.get('automation') == 'M' or policy.get('immutableInput')
                        or selected and any(col.get('selection') == 'service' or col.get('immutable') for col in selected)):
                    raise ValueError('Unknown, duplicate, manual or immutable field')
                if name == 'Variants' or isinstance(name, str) and name.strip().casefold().startswith('attr:'):
                    raise ValueError('POSITIONAL_GROUP_PROOF_REQUIRED')
                if name == 'Accessories' and kind != 'ACCESSORIES':
                    raise ValueError('ACCESSORIES_CANONICAL_PROOF_REQUIRED')
                if name == 'Specification' and kind not in {'SPECIFICATION', 'AUTOMATIC'}:
                    raise ValueError('Specification requires the complete current baseline')
                if name == 'Box Qty' and base.get('boxQtyPolicy', {}).get('mode') != 'FILL':
                    raise ValueError('BOX_QTY_PRESERVE_SCOPE')
                if name == 'Box Qty' and base.get('boxQtyPolicy', {}).get('mode') == 'FILL' and kind != 'AUTOMATIC':
                    raise ValueError('BOX_QTY_CANONICAL_PROOF_REQUIRED')
                proof = {'method': 'FINAL_' + str(kind), 'sourceBinding': binding_scope.get(base, binding)}
                if kind == 'ACCESSORIES' and name == 'Accessories':
                    from product_mvp.fields.accessories.resolver import reviewed_output
                    value, proof = reviewed_output(base, source_row)
                    proof['sourceBinding'] = binding_scope.get(base, binding)
                elif kind == 'AL30_RETAINED_MEDIA':
                    from product_mvp.operator.al30_retained_media import resolve_choice
                    if not row_ok or policy.get('requirement') != 'CONDITIONAL':
                        raise ValueError('AL30_RETAINED_MEDIA_REVIEW_REQUIRED')
                    value, proof = resolve_choice(base, source_row, c, root, proposal['choices'],
                                                  allocated=retained_media_names, naming=naming)
                elif kind == 'AUTOMATIC':
                    decision = automatic[name]
                    if decision['status'] != 'ACCEPTED':
                        raise ValueError(decision['reason'])
                    value = decision['value']
                    proof = {**decision['proof'], 'sourceBinding': binding_scope.get(base, binding)}
                elif kind == 'CORRECTION':
                    f = corrections[c['ref']]
                    if f['name'] != name or name not in TEXT:
                        raise ValueError('Correction field mismatch or canonical proof required')
                    if name == 'Specification':
                        raise ValueError('Specification corrections require complete SPECIFICATION composition')
                    value = final_value(f)
                    proof.update(sources=[f], correction=f, semanticReviewRequired=True)
                elif kind == 'OWNER_PDF_DESCRIPTION' and name == 'Description':
                    if (spec_pair_authority is None or not any(
                            x.get('rowId') == c['rowId'] and x.get('field') == 'Specification'
                            and x.get('kind') == 'SPECIFICATION' and x.get('specPairsRequestId') == c.get('specPairsRequestId')
                            for x in proposal['choices'])):
                        raise ValueError('OWNER_DESCRIPTION_SPECIFICATION_REQUIRED')
                    value, proof = spec_pair_authority.reviewed_description(base, source_row, c)
                elif kind == 'SPECIFICATION' and name == 'Specification':
                    from product_mvp.operator.specification_draft import compose
                    value, composed = compose(base, source_row, c, final_facts, corrections,
                                              spec_pair_authority=spec_pair_authority)
                    proof.update(composed)
                elif kind == 'SOURCE':
                    f = ({**facts, **reviewed} if name in TEXT else facts)[c['ref']]
                    if f['name'] != name or name in TAXONOMY | MEDIA:
                        raise ValueError('Source field mismatch or explicit mapping required')
                    value = f['value']; proof['sources'] = [f]
                    if name == 'Unit of Measure':
                        from product_mvp.fields.unit_of_measure import normalize_explicit_unit, VERSION as UOM_VERSION
                        normalized = normalize_explicit_unit(value)
                        from product_mvp.fields.unit_of_measure import build_unit_of_measure_preview
                        full_unit = build_unit_of_measure_preview(source_row)
                        if (not normalized or full_unit['status'] == 'HOLD'
                                or physical['unitOfMeasure']['value'] != normalized):
                            raise ValueError('SOLD_UNIT_UNRESOLVED')
                        proof.update(unitOfMeasurePolicy=UOM_VERSION, rawValue=value,
                                     unitOfMeasureContextSha256=physical['sourceContextSha256'])
                        value = normalized
                elif kind == 'OWNER_DEFAULT_UOM' and name == 'Unit of Measure':
                    from product_mvp.operator.al30_owner_unit import owner_unit
                    if physical['unitOfMeasure']['status'] == 'HOLD':
                        raise ValueError('SOLD_UNIT_UNRESOLVED')
                    value, owner_proof = owner_unit(base, source_row, c)
                    proof.update(ownerUnit=owner_proof, semanticReviewRequired=True)
                elif kind == MEASUREMENT_CHOICE and name in PHYSICAL:
                    if not reviewed_measurements or reviewed_measurements['requestId'] != c.get('requestId'):
                        raise ValueError('MEASUREMENT_RECEIPT_MISSING')
                    reviewed_cell = reviewed_measurements['proofs'][name]
                    if physical['values'].get(name) and not reviewed_cell['conflictRetained']:
                        raise ValueError('MEASURED_PHYSICAL_VALUE_TAKES_PRECEDENCE')
                    value = reviewed_cell['unroundedValue']
                    proof.update(deepcopy(reviewed_cell))
                elif kind == 'ESTIMATE' and name in PHYSICAL:
                    from product_mvp.operator.al30_estimate_records import reviewed_estimate
                    measured = physical['values'].get(name)
                    if measured and measured.get('method') not in {'ENGINEERING_ESTIMATE','DERIVED_NET'}:
                        raise ValueError('MEASURED_PHYSICAL_VALUE_TAKES_PRECEDENCE')
                    value, estimate_proof = reviewed_estimate(base,source_row,c,estimate_authority)
                    proof.update(estimate_proof)
                elif kind == 'SOURCE_AL' and name in PHYSICAL:
                    from product_mvp.operator.al30_source_records import reviewed_source
                    value, source_proof = reviewed_source(base,source_row,c,source_authority,root)
                    measured = physical['values'].get(name)
                    if measured is not None:
                        if rounded(name,measured['value']) != rounded(name,value):
                            raise ValueError('PHYSICAL_SOURCE_CONFLICT')
                        raise ValueError('MEASURED_PHYSICAL_VALUE_TAKES_PRECEDENCE')
                    proof.update(source_proof)
                elif kind == 'PHYSICAL' and name in PHYSICAL:
                    if not physical_value_allowed(base, name, physical['values'].get(name)):
                        raise ValueError('ESTIMATE_OUTSIDE_SLICE')
                    if physical['status'] == 'HOLD' or physical['values'][name] is None:
                        raise ValueError('Physical evidence or applicable shape rule missing')
                    value = physical['values'][name]['value']
                    proof.update(sources=list(facts.values()), physicalMeasurement=physical['values'][name],
                                 derivation=physical['derivation'], physicalBundleSha256=physical['bundleSha256'],
                                 physicalSourceContextSha256=physical['sourceContextSha256'])
                    if name == 'Weight' and physical['values'][name].get('method') in {'SOURCE_DECLARED', 'ENGINEERING_ESTIMATE', 'DERIVED_NET'}:
                        proof['weightDecision'] = physical['weightDecision']
                        proof['estimateReviewRequired'] = physical['values'][name]['method'] == 'ENGINEERING_ESTIMATE'
                elif kind == 'TEXT' and name in TEXT:
                    refs = c.get('refs', [])
                    if not isinstance(refs, list) or not refs or len(set(refs)) != len(refs):
                        raise ValueError('Text needs approved atomic facts')
                    selected = [final_facts[r] for r in refs]
                    if any(f['name'] in TAXONOMY | MEDIA | {'Manuf Link', 'Keywords', 'Attributes'} for f in selected):
                        raise ValueError('Not atomic product facts')
                    value = c['value']; proof['sources'] = selected
                    if name == 'Description':
                        from product_mvp.fields.product_html import description_has_body
                        if not description_has_body(value):
                            raise ValueError('DESCRIPTION_BODY_REQUIRED')
                    proof['semanticReviewRequired'] = True
                    if c.get('draftTransformation'):
                        from product_mvp.fields.text.policy import DRAFT_TRANSFORM_VERSION, normalize_name_draft
                        transform = c['draftTransformation']
                        if transform.get('version') != DRAFT_TRANSFORM_VERSION or transform.get('output') != value:
                            raise ValueError('STALE_TEXT_TRANSFORMATION')
                        if name == 'Name':
                            identifiers = [source_row.get('partNumber')] + [f.get('value') for f in source_row.get('fields', []) if f.get('name') == 'Model #']
                            if (transform.get('protectedIdentifiers') != identifiers
                                    or normalize_name_draft(transform['input'], identifiers) != value):
                                raise ValueError('STALE_NAME_TRANSFORMATION')
                        proof['draftTransformation'] = deepcopy(c['draftTransformation'])
                        if name == 'Description' and c['draftTransformation'].get('kind') == 'DESCRIPTION_HEADER':
                            names = [x for x in choices if x.get('rowId') == row['rowId'] and x.get('field') == 'Name']
                            if len(names) != 1 or digest(names[0]) != c['draftTransformation'].get('nameChoiceSha256'):
                                raise ValueError('STALE_DESCRIPTION_NAME_DEPENDENCY')
                elif kind == 'AI_TEXT' and isinstance(c.get('requestId'), str) and c['requestId'].startswith('agent-text:'):
                    from product_mvp.operator.agent_final_text import build_imported_text
                    value, imported_proof = build_imported_text(base, source_row, c,
                        {**facts, **reviewed}, imported_text_authority)
                    proof.update(imported_proof)
                elif kind == 'AI_TEXT' and name in TEXT:
                    matches = [d for d in drafts if d['requestId'] == c.get('requestId')]
                    if len(matches) != 1:
                        raise ValueError('AI request not found')
                    d = matches[0]; auth = d['metadata'].get('authorization', {})
                    from product_mvp.operator.text_brand_rules import authorization_current
                    if (d['status'] != 'REVIEW' or auth.get('runId') != base['runId'] or auth.get('rowId') != row['rowId']
                            or auth.get('reviewRevision') != base['reviewRevision']
                            or auth.get('decisionIds') != sorted(e['decisionId'] for e in approved.values())
                            or not authorization_current(base, auth)):
                        raise ValueError('AI draft is not current')
                    # The stored runtime result remains REVIEW; this only exposes a final-review target.
                    payload = d['result']; draft = payload['draft'][name]
                    if payload.get('validationIssues') or not facts:
                        raise ValueError('Rejected AI output')
                    evidence = {}
                    for ref, f in facts.items():
                        # Partial PDF measurements are not part of the existing
                        # AI Draft evidence namespace; do not alias their source
                        # approval ID to an unrelated decision-* text claim.
                        if ref.startswith('pdf-physical:'): continue
                        if f['name'] in TAXONOMY | MEDIA | {'Manuf Link', 'Attributes', 'Keywords'}: continue
                        evidence_id = ('pdf-' + str(f['cellDecisionId']) + '-' + ref[4:] if ref.startswith('pdf:')
                                       else 'decision-' + str(f['decisionIds'][0]))
                        evidence[evidence_id] = f
                    ids = draft.get('evidence_ids')
                    if not isinstance(ids, list) or not ids or len(set(ids)) != len(ids) or any(i not in evidence for i in ids):
                        raise ValueError('AI field cites unapproved evidence')
                    value = draft['value']; proof.update(requestId=d['requestId'], draftSha256=digest(payload),
                        sources=[evidence[i] for i in ids], semanticReviewRequired=True)
                elif kind == 'BRAND' and name in {'Brand', 'Brand Name'}:
                    identity = context['identity']; value = identity['brandMapping'][identity['manufacturer']] if name == 'Brand' else identity['manufacturer']
                    proof['contextSha256'] = base['context']['sha256']
                elif kind == 'MEDIA' and name in MEDIA:
                    from product_mvp.operator.photo_selection import reject_excluded_choices
                    reject_excluded_choices(base, [c])
                    selected = [assets[r] for r in c['refs']]
                    empty_gallery = (name == 'Images' and policy.get('requirement') == 'CONDITIONAL'
                                     and c.get('mediaPreparation') and c['mediaPreparation'].get('inputRefs'))
                    if (not selected and not empty_gallery) or any(a.get('validationStatus') != 'VALID' for a in selected):
                        raise ValueError('Approved media required')
                    proof['sources'] = selected
                    if c.get('mediaPreparation'):
                        recalculated = prepared_once([*proposal['choices'],*inherited], media_preparation)
                        verified_choice = next(x for x in recalculated if x.get('rowId') == row['rowId'] and x.get('field') == name)
                        if verified_choice != c:
                            raise ValueError('STALE_MEDIA_PREPARATION')
                        proof['sources'] = [assets[r] for r in c['mediaPreparation']['allSourceRefs']]
                        proof['mediaPreparation'] = deepcopy(c['mediaPreparation'])
                    output_names = [a['filename'] for a in selected]
                    if c.get('mediaPreparation', {}).get('version') == 'MEDIA_PROPOSALS_V2_NAMES':
                        preparation = c['mediaPreparation']
                        if preparation.get('namingPolicyVersion') != naming or len(preparation.get('outputNames', [])) != len(selected):
                            raise ValueError('STALE_MEDIA_NAMING_POLICY')
                        output_names = [item['basename'] for item in preparation['outputNames']]
                    if name == 'Image':
                        if len(selected) != 1: raise ValueError('Exactly one primary image')
                        value = output_names[0]
                    elif name == 'Images':
                        value = ','.join(output_names)
                    else:
                        roles = c['roles']
                        if len(roles) != len(selected): raise ValueError('Document type required for every PDF')
                        grouped = {}
                        for basename, role in zip(output_names, roles, strict=True):
                            if role not in {'SpecificationSheet', 'ManualsTutorials'}: raise ValueError('Invalid document type')
                            grouped.setdefault(role, []).append(basename)
                        value = json.dumps(grouped, ensure_ascii=False)
                    media_references({name: value})
                    if any(not a.get('mimeType', '').startswith('image/') if name != 'Datasheets' else a.get('mimeType') != 'application/pdf' for a in selected):
                        raise ValueError('Wrong media type')
                    if name in {'Image', 'Images'}:
                        proof['imagePolicy'] = IMAGE_POLICY.copy()
                        from product_mvp.operator.photo_work import proof_of
                        proof.update(proof_of(proposal, row['rowId'], selected, root))
                    if c in inherited:
                        expected_value, expected_proof = inherited_media_proof(base,c,proposal['choices'],inherited,inherited_replay,copies=proposal.get('photoCopies'),_binding_scope=binding_scope)
                        if value != expected_value:
                            raise ValueError('Inherited media value changed')
                        proof = expected_proof
                        inherited_valid = True
                elif kind == 'TAXONOMY' and name in TAXONOMY:
                    value = c['value']; proof['taxonomy'] = taxonomy(root, c['catalogId'], name, value)
                    if name == 'Google Product Category' and (
                            not context.get('taxonomyVersion')
                            or proof['taxonomy']['version'] != context['taxonomyVersion']):
                        raise ValueError('Google taxonomy version is outside the project binding')
                elif kind == 'EMPTY_NO_ACCEPTED_SOURCE':
                    from product_mvp.operator.empty_source import proof as empty_proof, VERSION as EMPTY_VERSION
                    if proposal.get('emptySourcePolicyVersion') != EMPTY_VERSION:
                        raise ValueError('EMPTY_SOURCE_POLICY_CHANGED')
                    proof = empty_proof(base, source_row, c, fields, run_id, siblings=proposal['choices'])
                    value = ''
                elif kind == name_only_description.KIND:
                    # Guard marker: task 1053, owner «Назва як опис» (21.12). Claude review pending.
                    if not name_only_description.scope(base, source_row, c):
                        raise ValueError('Name-only Description is outside current evidence scope')
                    proof.update(reasonCode=name_only_description.REASON, reason=c['reason'])
                elif kind == 'EMPTY':
                    if policy.get('requirement') != 'CONDITIONAL':
                        from product_mvp.operator.agent_field_empty import available
                        if policy.get('requirement') != 'REQUIRED' or not available(base, source_row, name):
                            raise ValueError('Explicit omission is outside the current evidence scope')
                    if not isinstance(c.get('reason'), str) or not c['reason'].strip(): raise ValueError('Explicit missing-data reason required')
                    value = ''; proof['exception'] = {'kind': 'CONDITIONAL_EMPTY', 'reason': c['reason']}
                elif kind == 'OWNER_MISSING_PHOTO' and name == 'Image':
                    from product_mvp.operator.al30_owner_photo import owner_photo
                    value, proof['exception'] = owner_photo(base,source_row,c,assets)
                elif kind == 'MISSING_PHOTO' and name == 'Image':
                    from product_mvp.operator.empty_source import photo_search_evidence
                    search = photo_search_evidence(base, source_row)
                    if (c.get('searchComplete') is not True or not isinstance(c.get('reason'), str) or not c['reason'].strip()
                            or not search):
                        raise ValueError('Unresolved image candidates or incomplete search')
                    value = 'Photo_Coming_Soon.png'
                    proof['exception'] = {'kind': 'CUSTOMER_OWNED_PLACEHOLDER', 'reason': c['reason'],
                                          'searchComplete': True, 'searchEvidenceSha256': search}
                else:
                    raise ValueError('Unsupported final-value kind')
                if name in PHYSICAL and value != '' and kind != 'AUTOMATIC':
                    if physical['status'] == 'HOLD' and not (
                            kind == MEASUREMENT_CHOICE and covers_physical_hold(base, row['rowId'], name, proof)):
                        raise ValueError('PHYSICAL_SOURCE_CONFLICT')
                    proof['measurementPolicy'] = MEASUREMENT_POLICY.copy()
                    proof['unroundedValue'] = str(value)
                    value = rounded(name, value)
                value = cell_text(value)
                if name in TEXT and 'textBrandRules' in base and kind != name_only_description.KIND:
                    from product_mvp.fields.text.preparation import prepare_text, row_identifiers
                    from product_mvp.operator.text_brand_rules import policy_binding
                    prepared = prepare_text(name, value, project_id=base['projectId'],
                        identifiers=row_identifiers(source_row), brand_rules=base['textBrandRules'])
                    if prepared['preparationStatus'] == 'BLOCKED' or prepared['issues'] or prepared['value'] != value:
                        raise ValueError('Current project text policy requires review; final text is not silently rewritten')
                    proof['textBrandRules'] = policy_binding(base)
                problems = text_issues(name, value, (context.get('identity', {}).get('manufacturer', ''),))
                if problems:
                    raise ValueError(', '.join(problems))
                if kind != 'AUTOMATIC':
                    proof['textPolicyVersion'] = TEXT_POLICY_VERSION
                for f in proof.get('sources', []):
                    if not f.get('sourceUrl') or not SHA.fullmatch(f.get('sourceSha256', f.get('sha256', ''))):
                        raise ValueError('Source provenance missing')
            except (KeyError, ValueError, TypeError, OSError, OperatorStoreError) as unavailable:
                known_source_refusal = kind == 'SOURCE_AL' and isinstance(unavailable, ValueError) and str(unavailable) in {
                    'PHYSICAL_SOURCE_CONFLICT','MEASURED_PHYSICAL_VALUE_TAKES_PRECEDENCE'}
                error = str(unavailable) if known_source_refusal else 'INVALID_OR_UNAVAILABLE_FINAL_CHOICE'
                from product_mvp.operator.specification_pairs import is_owner_reference
                if kind == 'SPECIFICATION' and is_owner_reference(c.get('specPairsRequestId')):
                    error = 'OWNER_SPEC_PDF_HOLD'
                    value, proof = '', {}
                if kind == 'OWNER_PDF_DESCRIPTION':
                    error = 'OWNER_DESCRIPTION_PDF_HOLD'
                    value, proof = '', {}
                if kind == 'AI_TEXT':
                    from product_mvp.operator.agent_text import AgentTextError
                    if isinstance(unavailable, AgentTextError) and str(unavailable) == 'IMPORTED_NAME_SOURCE_CONFLICT':
                        error = 'IMPORTED_NAME_SOURCE_CONFLICT'
                        value, proof = '', {}
                if known_source_refusal:
                    value, proof = '', {}
                    if error == 'PHYSICAL_SOURCE_CONFLICT':
                        row['status'] = 'HOLD'
            seen.add(key)
            auto = automatic.get(name, {})
            # Guard marker: task 1068. Keep a resolver conflict on the selected automatic cell.
            if kind == 'AUTOMATIC' and auto.get('reason') == 'MULTIPLE_EXACT_SOURCE_VALUES':
                error = auto['reason']
            if boundary is not None and (sources_affected(boundary, source_row['rowId'], proof.get('sources', []))
                    or kind == 'AUTOMATIC' and auto.get('reason') == HTML_BOUNDARY_REASON):
                error = HTML_BOUNDARY_REASON
            from product_mvp.operator.variant_object_proof import sources_affected as variant_affected, has_dependencies, VERSION as VARIANT_VERSION
            if variant is not None:
                if has_dependencies(proof.get('sources',[])):
                    proof.update(variantObjectPolicyVersion=VARIANT_VERSION, variantObjectProofSha256=variant['sha256'])
                if (variant_affected(variant, source_row['rowId'], proof.get('sources', []))
                        or kind == 'AUTOMATIC' and auto.get('reason') == 'EXACT_VARIANT_OBJECT_PROOF_REQUIRED'):
                    error = variant['reason']
            correction_used = kind == 'CORRECTION' or any(f.get('method') == 'OPERATOR_CORRECTION_V1' for f in proof.get('sources', []))
            auto_valid = (not correction_used and error is None and auto.get('status') == 'ACCEPTED' and str(auto['value']) == value)
            if proof.get('agentText') or kind in {MEASUREMENT_CHOICE,'ESTIMATE','SOURCE_AL','OWNER_DEFAULT_UOM','OWNER_MISSING_PHOTO','AL30_RETAINED_MEDIA','OWNER_PDF_DESCRIPTION'}:
                auto_valid = False
            if auto_valid:
                proof = {**auto['proof'], 'sourceBinding': binding_scope.get(base, binding)}
            if inherited_valid and current and row_ok and error is None:
                auto_valid = True
            reviewed_identity = bool(name in TEXT and reviewed and source_row.get('status') != 'HOLD')
            eligible = current and (row_ok or reviewed_identity or auto_valid) and error is None
            sources = proof.get('sources', [])
            held = error in {HTML_BOUNDARY_REASON, 'PHYSICAL_SOURCE_CONFLICT', 'OWNER_SPEC_PDF_HOLD',
                             'OWNER_DESCRIPTION_PDF_HOLD', 'IMPORTED_NAME_SOURCE_CONFLICT',
                             'MULTIPLE_EXACT_SOURCE_VALUES'} or variant is not None and error == variant['reason']
            final_field = {'name': name, 'value': value, 'status': 'HOLD' if held else 'ACCEPTED' if eligible and auto_valid else 'REVIEW', 'reviewRequired': not (eligible and auto_valid),
                                  'automaticAccepted': bool(eligible and auto_valid),
                                  'finalEligible': eligible, 'finalProof': proof,
                                  'sourceUrl': sources[0].get('sourceUrl') if sources else None,
                                  'excerpt': json.dumps(proof, ensure_ascii=False),
                                  'reviewReason': error or ('STALE_SOURCE_APPROVALS' if not current else 'AUTOMATIC_VALIDATED_VALUE' if auto_valid else 'SOURCE_REVIEW_REQUIRED' if not row_ok else 'FINAL_HUMAN_REVIEW_REQUIRED')}
            if c in inherited:
                row.setdefault('inheritedMediaFields',[]).append(final_field)
            else:
                if kind == 'AL30_RETAINED_MEDIA' and eligible and proof.get('method') == 'OPTIONAL_NO_DATA':
                    final_field.update(status='OMITTED', optionalOmission=True, requiresOperatorApproval=False,
                                       reviewRequired=False, reviewReason=proof['reasonCode'])
                if kind == 'EMPTY_NO_ACCEPTED_SOURCE':
                    final_field.update(emptySource=True, requiresOperatorApproval=False,
                                       reviewRequired=False, reviewReason=error or c['reasonCode'])
                row['fields'].append(final_field)
        from product_mvp.operator.source_conflicts import veto_final_fields
        veto_final_fields(base, row, covered=covered_fields(base, row, reviewed_measurements))
        for f in row['fields']:
            if f['finalEligible'] and f['finalProof'].get('method') == name_only_description.METHOD:
                choice = next(c for c in choices if c.get('rowId') == row['rowId'] and c.get('field') == 'Description')
                derived = name_only_description.derive(row, choice)
                if derived is None:
                    f.update(finalEligible=False, reviewReason='DESCRIPTION_NAME_REVIEW_REQUIRED')
                else:
                    f['value'], dependency = derived
                    f['finalProof'].update(dependency)
                    f['excerpt'] = json.dumps(f['finalProof'], ensure_ascii=False)
            if f['name'] == 'Description' and f['finalProof'].get('draftTransformation', {}).get('kind') == 'DESCRIPTION_HEADER':
                if not any(n['name'] == 'Name' and n['finalEligible'] for n in row['fields']):
                    f.update(finalEligible=False, reviewReason='DESCRIPTION_NAME_REVIEW_REQUIRED')
        for f in row['fields']:
            if f['name'] == 'Description' and f['finalProof'].get('agentText'):
                expected_name = f['finalProof']['agentText']['payload']['values']['Name']
                names = [n for n in row['fields'] if n['name'] == 'Name']
                if len(names) != 1 or not names[0]['finalEligible'] or names[0]['value'] != expected_name:
                    f.update(finalEligible=False, reviewReason='DESCRIPTION_NAME_REVIEW_REQUIRED')
        # Positional group fields do not enter legacy name-keyed choices. The
        # complete group is rebuilt once above; callers cannot submit its values.
        for cid, decision in variant_resolution['fields'].get(row['rowId'], {}).items():
            if not allows(scope, decision['rawHeader'], decision['columnIndex']):
                continue
            row['fields'].append({'name': decision['rawHeader'], 'columnId': cid,
                'columnIndex': decision['columnIndex'], 'rawHeader': decision['rawHeader'],
                'value': decision['value'], 'status': 'ACCEPTED', 'reviewRequired': False,
                'automaticAccepted': True, 'finalEligible': True,
                'finalProof': {**decision['proof'], 'sourceBinding': binding_scope.get(base, binding)},
                'reviewReason': 'AUTOMATIC_VARIANT_GROUP',
                'excerpt': json.dumps(decision['proof'], ensure_ascii=False)})
        if boundary is not None:
            for field in [*row['fields'], *row.get('inheritedMediaFields', [])]:
                if sources_affected(boundary, source_row['rowId'], field.get('finalProof', {}).get('sources', [])):
                    field.update(status='HOLD', automaticAccepted=False, finalEligible=False,
                        reviewRequired=True, reviewReason=HTML_BOUNDARY_REASON)
        if variant is not None:
            from product_mvp.operator.variant_object_proof import sources_affected as variant_affected
            for field in [*row['fields'], *row.get('inheritedMediaFields', [])]:
                proof = field.get('finalProof', {})
                if variant_affected(variant, source_row['rowId'], proof.get('sources', [])):
                    field.update(status='HOLD', automaticAccepted=False, finalEligible=False,
                        reviewRequired=True, reviewReason=variant['reason'])
                if has_dependencies(proof.get('sources',[])):
                    proof.update(variantObjectPolicyVersion=VARIANT_VERSION, variantObjectProofSha256=variant['sha256'])
                field['excerpt'] = json.dumps(proof, ensure_ascii=False)
            if any(field.get('status') == 'HOLD' for field in row['fields']):
                row['status'] = 'HOLD'
        if boundary is not None and any(field.get('status') == 'HOLD' for field in row['fields']):
            row['status'] = 'HOLD'
        rows.append(row)
    report = {'runId': run_id, 'projectId': base['projectId'], 'reportKind': 'FINAL_REVIEW', 'gate': 'FINAL_VALUES',
              'status': 'REVIEW' if current else 'BLOCKED', 'context': deepcopy(base['context']),
              'sourceBinding': binding_scope.get(base, binding), 'proposalSourceBinding': proposal['source'], 'rows': rows,
              'proposal': proposal, 'sourceCurrent': current, 'textPolicyVersion': TEXT_POLICY_VERSION}
    if boundary is not None:
        report.update(htmlBoundaryPolicyVersion=HTML_BOUNDARY_VERSION, htmlBoundaryProof=boundary.proof())
    if type(base.get('adapterRunId')) is int and base['adapterRunId'] > 0:
        report['adapterRunId'] = base['adapterRunId']
    if base.get('variantsPolicy'):
        report['variantGroupProofs'] = variant_resolution
    envelope = review_envelope(report, base['context']['sha256'], fields)
    from product_mvp.operator.empty_source import summary
    envelope['emptySourceSummary'] = summary([{'rowId': row['rowId'], 'field': field['name'],
        'reasonCode': field['finalProof']['exception']['reasonCode'], 'notices': deepcopy(field['finalProof'].get('notices', []))}
        for row in rows for field in row['fields'] if field.get('emptySource') and field.get('finalEligible')])
    envelope['_rowNotFoundProjection'] = {r['rowId']: deepcopy(r['rowNotFound']) for r in base['rows']
        if 'rowNotFound' in r}
    envelope['_rowLeaveEmptyProjection'] = {r['rowId']: deepcopy(r['rowLeaveEmpty']) for r in base['rows']
        if 'rowLeaveEmpty' in r}
    # Shown to the person who confirms an empty photo (ADR 0069); the revision above does not depend on it.
    left = {rid: {k: deepcopy(r[k]) for k in ('pageFiles', 'offHostMedia') if k in r}
            for rid, r in base.get('mediaCollectionCompleteness', {}).get('rows', {}).items() if r.get('pageFiles')}
    if left:
        envelope['mediaCollectionCompleteness'] = {'version': 'PAGE_FILES_ONLY', 'rows': left}
    return envelope
