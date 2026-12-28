"""Allowed targets for the local product approver under decisions 579/582."""

import re
from collections.abc import Mapping


TEXT_FIELDS = frozenset(('Name', 'Description'))
FINAL_METHODS = {
    'Name': 'FINAL_AI_TEXT',
    'Description': 'FINAL_AI_TEXT',
    'Image': 'FINAL_MEDIA',
    'Manuf Link': 'FINAL_SOURCE',
}
SHA256 = re.compile(r'[0-9a-f]{64}')
PHYSICAL_FIELDS = frozenset({'Weight','Length','Width','Height','Unit of Measure'})


def _al30_proof_scope(project_id, proof, authority):
    from product_mvp.inputs.al30_scope import PROJECT, RUN

    bound = proof.get('sourceBinding') if isinstance(proof, Mapping) else None
    if not isinstance(bound, Mapping):
        return False
    return ((project_id, bound.get('runId')) == (PROJECT, RUN)
            or (authority is not None and authority['projectId'] == project_id
                and authority['sourceBinding'] == bound))


def permits_al30_physical(project_id, field, proof, authority=None):
    if not _al30_proof_scope(project_id, proof, authority):
        return False
    if field == 'Unit of Measure':
        unit = proof.get('ownerUnit')
        return (proof.get('method') == 'FINAL_OWNER_DEFAULT_UOM' and isinstance(unit, Mapping)
                and unit.get('reason') == 'OWNER_DEFAULT_UOM_0512'
                and unit.get('value') in {'Each','Kit'} and unit.get('sourceVerified') is False
                and (unit['value'] == 'Each' or bool(SHA256.fullmatch(str(unit.get('kitTitleSha256',''))))))
    if proof.get('method') == 'FINAL_ESTIMATE':
        from product_mvp.fields.measurements.estimate_proof import validate_estimate
        try:
            validate_estimate(field, proof.get('unroundedValue'), proof.get('estimate'))
        except ValueError:
            return False
        return True
    if proof.get('method') == 'FINAL_SOURCE_AL':
        source = proof.get('sourceAL')
        return (isinstance(source, Mapping) and source.get('kind') == 'SOURCE_AL' and source.get('field') == field
                and source.get('measurementSourceVerified') is True
                and bool(SHA256.fullmatch(str(source.get('sourceSha256','')))))
    return False


def permits_agent_approval(
    project_id: str,
    authorized_project_id: str | None,
    action: str,
    target: Mapping,
    *,
    final_proof: Mapping | None = None,
    verified_specification_receipt: bool = False,
    primary_image_sha256: str | None = None,
    selected_image_sha256: str | None = None,
    verified_gallery_refs: tuple[str, ...] = (),
    verified_datasheets: bool = False,
    verified_field_empty: bool = False,
    verified_name_only_description: bool = False,
    verified_measurement: bool = False,
    source_report: Mapping | None = None,
    actor_id: str | None = None,
    al30_handoff_authority: Mapping | None = None,
) -> bool:
    """Apply the agent allowlist to an authoritative, resolved review target.

    The authorized project and primary image come from the server-side import
    scope. The selected image comes from resolving the single selected FINAL
    reference, not from all sources of a prepared image. Normal evidence and
    revision checks still apply.
    """
    if not authorized_project_id or project_id != authorized_project_id:
        return False
    if action not in ('APPROVE', 'REJECT'):
        return False

    kind, label = target.get('kind'), target.get('label')
    if kind == 'SOURCE_APPLICABILITY' and target.get('sourceKind') == 'ITEM_DATA':
        return False  # ADR 0060: a person confirms this source.
    if kind in ('IDENTITY', 'SOURCE_APPLICABILITY'):
        return True
    if not isinstance(label, str):
        return False
    if kind == 'SOURCE_FACT_SPAN':
        return (action == 'APPROVE' and label == 'Description' and target.get('canApprove') is True
                and bool(re.fullmatch(r'product-approver@[^/\s]+/[^/\s]+', str(actor_id or ''))))
    if kind in {'SOURCE_FACT','FIELD'}:
        if label in TEXT_FIELDS and kind == 'SOURCE_FACT' or kind == 'FIELD' and label == 'Manuf Link':
            return True
        if action != 'APPROVE' or (source_report is not None and source_report.get('projectId') != project_id):
            return False
        from .agent_measurement_source import source_eligible
        return source_eligible(source_report, target, actor_id)
    if kind == 'FINAL_FIELD':
        if label == 'Description' and verified_name_only_description is True:
            from .name_only_description import METHOD
            return (action == 'APPROVE' and target.get('canApprove') is True
                    and isinstance(final_proof, Mapping) and final_proof.get('method') == METHOD
                    and bool(re.fullmatch(r'product-approver@3\.6/[^/\s]+', str(actor_id or ''))))
        if label == 'Image' and verified_field_empty is True:
            return (action == 'APPROVE' and target.get('canApprove') is True and target.get('value') == ''
                    and isinstance(final_proof, Mapping) and final_proof.get('method') == 'FINAL_EMPTY'
                    and bool(re.fullmatch(r'product-approver@3\.6/[^/\s]+', str(actor_id or ''))))
        if label == 'Datasheets' and verified_datasheets is True:
            return (action == 'APPROVE' and target.get('canApprove') is True
                    and bool(re.fullmatch(r'product-approver@3\.6/[^/\s]+', str(actor_id or ''))))
        if (label == 'Images' and isinstance(final_proof, Mapping)
                and final_proof.get('method') == 'FINAL_MEDIA'):
            return (action == 'APPROVE' and target.get('canApprove') is True and bool(verified_gallery_refs)
                    and bool(re.fullmatch(r'product-approver@[^/\s]+/[^/\s]+', str(actor_id or ''))))
        if label in ('Images', 'Datasheets'):
            from product_mvp.operator.al30_retained_media import LETTER, METHOD
            choice = final_proof.get('retainedMediaChoice') if isinstance(final_proof, Mapping) else None
            return (_al30_proof_scope(project_id, final_proof, al30_handoff_authority)
                    and final_proof.get('method') == METHOD and final_proof.get('ownerAuthorization') == LETTER
                    and bool(final_proof.get('sources'))
                    and isinstance(choice, Mapping) and choice.get('field') == label)
        if label == 'Specification':
            return (verified_specification_receipt is True
                    and _al30_proof_scope(project_id, final_proof, al30_handoff_authority)
                    and final_proof.get('method') == 'FINAL_SPECIFICATION')
        if label in PHYSICAL_FIELDS:
            if verified_measurement and target.get('canApprove') is True and action == 'APPROVE':
                from product_mvp.operator.agent_measurements import ACTOR
                return bool(ACTOR.fullmatch(str(actor_id)))
            return permits_al30_physical(project_id, label, final_proof, al30_handoff_authority)
        if label == 'Image' and isinstance(final_proof, Mapping) and final_proof.get('method') == 'FINAL_OWNER_MISSING_PHOTO':
            from product_mvp.operator.al30_owner_photo import AUTHORIZATION, REASONS
            proof = final_proof.get('exception')
            return (_al30_proof_scope(project_id, final_proof, al30_handoff_authority)
                    and isinstance(proof, Mapping) and proof.get('kind') == 'CUSTOMER_OWNED_PLACEHOLDER'
                    and proof.get('authorization') == AUTHORIZATION and proof.get('partNumber') in REASONS
                    and REASONS[proof['partNumber']] == proof.get('reasonCode'))
        method = FINAL_METHODS.get(label)
        if method is None or not isinstance(final_proof, Mapping) or final_proof.get('method') != method:
            return False
        if label in TEXT_FIELDS:
            agent_text = final_proof.get('agentText')
            attribution = agent_text.get('attribution') if isinstance(agent_text, Mapping) else None
            return (
                isinstance(attribution, Mapping) and attribution.get('agent') == 'product-approver'
                and isinstance(attribution.get('skillVersion'), str) and bool(attribution['skillVersion'])
                and isinstance(attribution.get('model'), str) and bool(attribution['model'])
                and actor_id == f"product-approver@{attribution['skillVersion']}/{attribution['model']}"
            )
        return label != 'Image' or _same_primary_image(primary_image_sha256, selected_image_sha256)
    if kind == 'ASSET':
        asset = target.get('value')
        if not isinstance(asset, Mapping):
            return False
        mime = asset.get('mimeType')
        if asset.get('role') == 'GALLERY_IMAGE':
            return (action == 'APPROVE' and target.get('canApprove') is True
                    and bool(re.fullmatch(r'product-approver@[^/\s]+/[^/\s]+', str(actor_id or '')))
                    and asset.get('validationStatus') == 'VALID'
                    and isinstance(mime, str) and mime.startswith('image/')
                    and isinstance(asset.get('sourceUrl'), str) and bool(asset['sourceUrl'].strip())
                    and isinstance(primary_image_sha256, str) and bool(SHA256.fullmatch(primary_image_sha256))
                    and primary_image_sha256 != selected_image_sha256
                    and _same_primary_image(selected_image_sha256, asset.get('sha256')))
        if mime == 'application/pdf':
            actor = re.fullmatch(r'product-approver@([^/]+)/(.+)', actor_id) if isinstance(actor_id, str) else None
            return (action == 'APPROVE' and actor is not None
                    and all(part == part.strip() and part.isprintable() for part in actor.groups())
                    and target.get('canApprove') is True and asset.get('validationStatus') == 'VALID'
                    and isinstance(asset.get('sourceUrl'), str) and bool(asset['sourceUrl'].strip()))
        return (
            asset.get('role', 'PRIMARY_IMAGE') == 'PRIMARY_IMAGE'
            and _same_primary_image(primary_image_sha256, asset.get('sha256'))
            and asset.get('validationStatus') == 'VALID'
            and isinstance(mime, str)
            and mime.startswith('image/')
        )
    return False


def _same_primary_image(authorized_sha256, selected_sha256):
    return (isinstance(authorized_sha256, str) and SHA256.fullmatch(authorized_sha256) is not None
            and selected_sha256 == authorized_sha256)


def primary_image_sha256(report, row_id):
    rows = [row for row in report.get('rows', ()) if row.get('rowId') == row_id]
    if len(rows) != 1:
        return None
    primary = [asset for asset in rows[0].get('assets', ()) if asset.get('role') == 'PRIMARY_IMAGE']
    return primary[0].get('sha256') if len(primary) == 1 else None


def final_decision_evidence(report, target, *, base=None, spec_pair_authority=None):
    """Resolve the current final field and the one selected primary photo."""
    rows = [row for row in report.get('rows', ()) if row.get('rowId') == target.get('rowId')]
    position = target.get('position')
    if len(rows) != 1 or type(position) is not int or position < 0:
        return {}
    fields = rows[0].get('fields', ())
    if position >= len(fields) or fields[position].get('name') != target.get('label'):
        return {}
    field = fields[position]
    proof = field.get('finalProof')
    from .photo_work import needs_a_person
    if needs_a_person(proof):
        return {}  # ADR 0071: a person sees the photo before and after, no agent approves it.
    from product_mvp.inputs.al30_scope import PROJECT, RUN, is_729_handoff
    from product_mvp.operator.source_binding import binding

    scoped = {}
    if (base is not None and is_729_handoff(base) and report.get('sourceCurrent') is True
            and report.get('projectId') == base.get('projectId') and field.get('finalEligible') is True):
        scoped['al30_handoff_authority'] = {'projectId': base['projectId'], 'sourceBinding': binding(base)}
    from .name_only_description import METHOD, approved_name
    if target.get('label') == 'Description' and isinstance(proof, Mapping) and proof.get('method') == METHOD:
        return {'final_proof': proof, 'verified_name_only_description': True} if approved_name(report, target, field, base) else {}
    if (target.get('label') == 'Image' and isinstance(proof, Mapping)
            and proof.get('method') == 'FINAL_EMPTY'):
        from product_mvp.operator.agent_field_empty import eligible
        from product_mvp.operator.page_files import agent_may_leave_empty
        return ({'final_proof': proof, 'verified_field_empty': True} if eligible(report, target, field, base)
                and agent_may_leave_empty(base, target['rowId'], 'Image') else {})
    if (target.get('label') == 'Images' and isinstance(proof, Mapping)
            and proof.get('method') == 'FINAL_MEDIA'):
        from product_mvp.operator.agent_gallery import final_gallery_refs
        refs = final_gallery_refs(report, target, field, base)
        return {'final_proof': proof, 'verified_gallery_refs': refs} if refs else {}
    if (target.get('label') == 'Datasheets' and isinstance(proof, Mapping)
            and proof.get('method') in ('FINAL_MEDIA', 'FINAL_EMPTY')):
        from product_mvp.operator.agent_datasheets import eligible
        return {'final_proof': proof, 'verified_datasheets': True} if eligible(report, target, field, base) else {}
    if target.get('label') in ('Images', 'Datasheets'):
        from product_mvp.operator.al30_retained_media import METHOD
        if (base is None or (not scoped and ((base.get('projectId'), base.get('runId')) != (PROJECT, RUN)
                                             or report.get('projectId') != PROJECT))
                or report.get('sourceCurrent') is not True
                or field.get('finalEligible') is not True or not field.get('value')
                or not isinstance(proof, Mapping) or proof.get('method') != METHOD):
            return {}
        choices = [c for c in report.get('proposal', {}).get('choices', ())
                   if c.get('rowId') == target.get('rowId') and c.get('field') == target['label']]
        return {'final_proof': proof, **scoped} if choices == [proof.get('retainedMediaChoice')] else {}
    if target.get('label') == 'Specification':
        if (spec_pair_authority is None or base is None
                or (not scoped and ((base.get('projectId'), base.get('runId')) != (PROJECT, RUN)
                                    or report.get('projectId') != PROJECT))
                or not isinstance(proof, Mapping)
                or proof.get('method') != 'FINAL_SPECIFICATION' or not field.get('value')):
            return {}
        choices = [choice for choice in report.get('proposal', {}).get('choices', ())
                   if choice.get('rowId') == target.get('rowId') and choice.get('field') == 'Specification']
        base_rows = [row for row in base.get('rows', ()) if row.get('rowId') == target.get('rowId')]
        if (len(base_rows) != 1 or len(choices) != 1 or choices[0].get('kind') != 'SPECIFICATION'
                or choices[0] != proof.get('specificationChoice')
                or not re.fullmatch(r'al30-spec:[0-9a-f]{64}', str(choices[0].get('specPairsRequestId', '')))):
            return {}
        from product_mvp.operator.corrections import validate_final_proof
        if validate_final_proof(base, base_rows[0], field, spec_pair_authority=spec_pair_authority):
            return {'final_proof': proof, 'verified_specification_receipt': True, **scoped}
        return {}
    if target.get('label') in PHYSICAL_FIELDS and base is not None and isinstance(proof, Mapping):
        from product_mvp.operator.agent_measurement_final import agent_eligible
        if agent_eligible(report, target, field, base):
            return {'final_proof': proof, 'verified_measurement': True}
    if target.get('label') != 'Image' or base is None:
        return {'final_proof': proof, **scoped}
    if isinstance(proof, Mapping) and proof.get('method') == 'FINAL_OWNER_MISSING_PHOTO':
        return {'final_proof': proof, **scoped}
    choices = [choice for choice in report.get('proposal', {}).get('choices', ())
               if choice.get('rowId') == target.get('rowId') and choice.get('field') == 'Image']
    if len(choices) != 1 or choices[0].get('kind') != 'MEDIA':
        return {}
    refs = choices[0].get('refs')
    if not isinstance(refs, list) or len(refs) != 1 or not isinstance(refs[0], str):
        return {}
    source_rows = [row for row in base.get('rows', ()) if row.get('rowId') == target.get('rowId')]
    if len(source_rows) != 1:
        return {}
    from product_mvp.operator.source_review import source_options

    _, assets, _, _ = source_options(base, source_rows[0])
    asset = assets.get(refs[0], {})
    return {'final_proof': proof, 'selected_image_sha256': asset.get('sha256')}


def improperly_attributed_decisions(report, *, base=None, spec_pair_authority=None):
    """Check projected AI events again before relying on them downstream."""
    targets = report.get('reviewTargets', {})
    for key, event in report.get('currentDecisions', {}).items():
        if event.get('actorKind') != 'AI_AGENT':
            continue
        target = targets.get(key, {})
        evidence = final_decision_evidence(report, target, base=base,
            spec_pair_authority=spec_pair_authority) if target.get('kind') == 'FINAL_FIELD' else {}
        primary = None
        if target.get('kind') == 'ASSET' or (target.get('kind'), target.get('label')) == ('FINAL_FIELD', 'Image'):
            current = primary_image_sha256(base if base is not None else report, target.get('rowId'))
            if current == event.get('agentPrimaryImageSha256'):
                primary = current
        if target.get('kind') == 'ASSET' and (target.get('value') or {}).get('role') == 'GALLERY_IMAGE':
            from product_mvp.operator.agent_gallery import gallery_sha
            evidence['selected_image_sha256'] = gallery_sha(report, target)
        if not permits_agent_approval(report.get('projectId'), event.get('agentApprovalProject'),
                                      event.get('action'), target, **evidence, primary_image_sha256=primary,
                                      actor_id=event.get('actorId'), source_report=report):
            yield target
