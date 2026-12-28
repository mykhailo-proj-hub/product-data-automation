"""Human correction proposals, independent review targets and final-only facts.

Source fields and their claim status are immutable. A correction is a distinct
proposal whose approval never enters the generic AI/source evidence namespace.
"""
from __future__ import annotations

from copy import deepcopy
from html import escape
from pathlib import Path
import re

from product_mvp.operator.source_review import digest
from product_mvp.operator.store import OperatorStoreError

VERSION = 'OPERATOR_CORRECTION_V1'
TEXT_FIELDS = {'Name', 'Description', 'Specification'}
SHA = re.compile(r'^[0-9a-f]{64}$')


def verify_evidence(row, source_policy, storage_root):
    """Re-read archived bytes; client URLs/hashes and unarchived claims do not count."""
    from product_mvp.evidence.archive import SourceArchive, ArchiveIntegrityError
    from product_mvp.fields.box_qty import _allowed_url
    verified = []
    documents = {}
    for field in row.get('fields', []):
        capture = field.get('sourceCapture') or {}
        try:
            if (capture.get('sourceTier') != 'OFFICIAL' or capture.get('httpStatus') != 200
                    or capture.get('sourceUrl') != field.get('sourceUrl')
                    or not _allowed_url(field.get('sourceUrl'), source_policy)
                    or not SHA.fullmatch(str(field.get('sourceSha256') or ''))
                    or not isinstance(field.get('excerpt'), str) or not field['excerpt'].strip()):
                continue
            # Archive roots are server-owned. Never resolve archiveStore from a
            # request or from snapshot metadata as an arbitrary filesystem path.
            manifest = capture.get('archiveManifest', '')
            document = None
            for archive_store in ('raw/merrill-runtime', 'raw/merrill', 'raw/merrill-discovery',
                                  'media/merrill-runtime'):
                cache_key = (archive_store, manifest)
                if cache_key not in documents:
                    try:
                        documents[cache_key] = SourceArchive(Path(storage_root) / archive_store).read(manifest, max_bytes=32 * 1024 * 1024)
                    except (OSError, ValueError, ArchiveIntegrityError):
                        documents[cache_key] = None
                document = documents[cache_key]
                if document is not None:
                    break
            if (document is not None and document.sha256 == field['sourceSha256']
                    and document.final_url == field['sourceUrl'] and document.status_code == 200
                    and document.content_type.split(';')[0] == capture.get('mimeType', '').split(';')[0]):
                verified.append(digest(field))
        except (TypeError, ValueError, AttributeError):
            continue
    return verified


def evidence_options(envelope, row):
    verified = set(envelope.get('correctionVerifiedEvidence', {}).get(row['rowId'], []))
    result = []
    for i, field in enumerate(row.get('fields', [])):
        if digest(field) not in verified:
            continue
        ref = digest([VERSION, envelope['revisionSha256'], row['rowId'], i, field])
        result.append({'ref': ref, **{k: deepcopy(field.get(k)) for k in
                      ('name', 'value', 'sourceUrl', 'sourceSha256', 'excerpt', 'method', 'sourceCapture',
                       'claimStatus', 'claimScope', 'reviewRequired')}})
    return result


def validate_value(name, value):
    if name == 'Specification':
        if (not isinstance(value, dict) or set(value) != {'parameter', 'value'}
                or any(not isinstance(value[k], str) or not value[k].strip() for k in ('parameter', 'value'))
                or len(value['parameter']) > 200 or len(value['value']) > 4000):
            raise OperatorStoreError('Specification correction requires one parameter/value string pair')
        if any(re.search(r'[<>\x00-\x08]', value[k]) for k in value):
            raise OperatorStoreError('Specification correction must contain plain text')
    elif name in TEXT_FIELDS:
        if not isinstance(value, str) or not value.strip() or len(value) > 100000:
            raise OperatorStoreError('Text correction requires a nonempty bounded string')
    # Other existing CORRECT operations can still be recorded, but their
    # canonical proof cannot be supplied through this bounded text workflow.


def resolve_proof(envelope, parent, proof):
    if not isinstance(proof, dict) or set(proof) != {
            'version', 'evidence_refs', 'support_explanation', 'applicability_explanation',
            'applicability_locator', 'exact_item_confirmed'}:
        raise OperatorStoreError('Correction requires the complete human evidence/applicability proof')
    if proof['version'] != VERSION or proof['exact_item_confirmed'] is not True:
        raise OperatorStoreError('Correction requires explicit exact-item applicability confirmation')
    for key in ('support_explanation', 'applicability_explanation', 'applicability_locator'):
        minimum = 8 if key == 'applicability_locator' else 16
        if not isinstance(proof[key], str) or not minimum <= len(proof[key].strip()) <= 2000:
            raise OperatorStoreError('Correction requires a meaningful support explanation and exact-item locator')
    refs = proof['evidence_refs']
    if (not isinstance(refs, list) or not 1 <= len(refs) <= 20
            or any(not isinstance(ref, str) for ref in refs) or len(set(refs)) != len(refs)):
        raise OperatorStoreError('Correction requires distinct existing row evidence references')
    row = next(r for r in envelope['report']['rows'] if r['rowId'] == parent['rowId'])
    options = {f['ref']: f for f in evidence_options(envelope, row)}
    if any(ref not in options for ref in refs):
        raise OperatorStoreError('Correction evidence is unavailable or belongs to a different row/revision')
    locator = ' '.join(proof['applicability_locator'].split())
    if not any(locator in ' '.join(str(options[ref].get(k) or '').split())
               for ref in refs for k in ('excerpt', 'method')):
        raise OperatorStoreError('Applicability locator must resolve to selected retained evidence')
    return [options[ref] for ref in refs]


def validate_proposal(envelope, target, request):
    validate_value(target['label'], request['corrected_value'])
    if request.get('correction_proof') is not None:
        resolve_proof(envelope, target, request['correction_proof'])


def historical_snapshot(payload, revision, target_key, proof):
    """Resolve historical display from the already sealed original revision.

    This does not verify current archive availability or grant eligibility.
    The stored CORRECT request was validated before this immutable journal entry.
    """
    parent = payload.get('reviewTargets', {}).get(target_key)
    if not parent:
        return None
    original = {**payload, 'revisionSha256': revision}
    original['correctionVerifiedEvidence'] = {r['rowId']: [digest(f) for f in r.get('fields', [])]
                                            for r in payload.get('report', {}).get('rows', [])}
    sources = []
    if proof:
        try:
            sources = resolve_proof(original, parent, proof)
        except (OperatorStoreError, ValueError, TypeError, StopIteration):
            pass
    return {'parent': deepcopy(parent), 'sources': sources}


def project(envelope, events):
    """Build independently sealed targets without changing the base revision."""
    targets = deepcopy(envelope['reviewTargets'])
    latest = {e['targetKey']: e for e in events}
    candidates = {}
    for event in events:
        if event['action'] != 'CORRECT':
            continue
        snapshot = event.get('correctionSnapshot') or {}
        parent = snapshot.get('parent') or envelope['reviewTargets'].get(event['targetKey'])
        if not parent or parent['kind'] != 'FIELD':
            continue
        key = digest([VERSION, event['targetKey'], event['decisionId']])
        current = (event['revisionSha256'] == envelope['revisionSha256']
                   and latest[event['targetKey']]['decisionId'] == event['decisionId'])
        reason, sources = None, deepcopy(snapshot.get('sources', []))
        proof = event.get('correctionProof')
        if not current:
            reason = 'CORRECTION_PARENT_STALE_OR_SUPERSEDED'
        elif parent['label'] not in TEXT_FIELDS:
            reason = 'CORRECTION_CANONICAL_PROOF_REQUIRED'
        elif not parent.get('canCorrect'):
            reason = 'CORRECTION_FIELD_NOT_SELECTED_OR_IMMUTABLE'
        elif not proof:
            reason = 'CORRECTION_EVIDENCE_PROOF_REQUIRED'
        else:
            try:
                validate_value(parent['label'], event.get('correctedValue'))
                current_sources = resolve_proof(envelope, parent, proof)
                if snapshot and current_sources != sources:
                    raise OperatorStoreError('Correction retained source proof changed')
                sources = current_sources
                selected = [c for c in envelope['report'].get('inputColumns', []) if c.get('fieldName') == parent['label']]
                if any(c.get('selection') != 'yes' or c.get('immutable') or c.get('canPropose') is False for c in selected):
                    raise OperatorStoreError('Correction field is not selected')
                from product_mvp.fields.text.policy import text_issues
                if text_issues(parent['label'], final_value({'name': parent['label'], 'value': event['correctedValue']})):
                    raise OperatorStoreError('Correction violates current text policy')
            except (OperatorStoreError, ValueError, TypeError):
                reason = 'CORRECTION_EVIDENCE_PROOF_INVALID'
        if reason is None and envelope.get('currentContextSha256') != envelope['report'].get('context', {}).get('sha256'):
            reason = 'STALE_CONTEXT'
        target = {'kind': 'CORRECTION', 'rowId': parent['rowId'], 'position': parent['position'],
                  'label': parent['label'], 'oldValue': deepcopy(parent['value']),
                  'value': deepcopy(event.get('correctedValue')), 'parentTargetKey': event['targetKey'],
                  'parentDecisionId': event['decisionId'], 'baseRevisionSha256': event['revisionSha256'],
                  'reviewer': event.get('reviewer'), 'reason': event.get('reason'),
                  'proof': deepcopy(proof), 'sources': sources, 'canCorrect': False,
                  'canApprove': reason is None, 'approvalBlockReason': reason,
                  'parentCurrent': current, 'state': 'REVIEW' if current else 'STALE_EVIDENCE',
                  'automaticAccepted': False, 'requiresOperatorApproval': True}
        # Eligibility/staleness is evaluated afresh, but the candidate seal is
        # immutable and bound to its original proposal, value and resolved proof.
        seal_target = {k: v for k, v in target.items() if k not in {'canApprove', 'approvalBlockReason', 'parentCurrent', 'state'}}
        revision = digest({'version': VERSION, 'targetKey': key, 'target': seal_target})
        target['revisionSha256'] = revision
        targets[key] = target
        candidates[key] = {'revisionSha256': revision, 'report': envelope['report'],
                           'reviewTargets': {key: target}, 'currentContextSha256': envelope.get('currentContextSha256'),
                           'contextFields': envelope.get('contextFields'), 'correctionVersion': VERSION}
    from product_mvp.operator.source_applicability import project as source_project
    source_targets, source_candidates = source_project(envelope, events)
    targets.update(source_targets)
    candidates.update(source_candidates)
    from product_mvp.operator.description_spans import project_envelope
    span_targets, span_candidates = project_envelope(envelope, events, targets)
    targets.update(span_targets)
    candidates.update(span_candidates)
    return targets, candidates


def options(report, row):
    result = {}
    for key, target in report.get('reviewTargets', {}).items():
        event = report.get('currentDecisions', {}).get(key)
        if (target['kind'] != 'CORRECTION' or target['rowId'] != row['rowId'] or not target.get('canApprove')
                or not event or event['action'] != 'APPROVE' or event['revisionSha256'] != target['revisionSha256']):
            continue
        first = target['sources'][0]
        result[key] = {'name': target['label'], 'value': deepcopy(target['value']),
                       'sourceUrl': first['sourceUrl'], 'sourceSha256': first['sourceSha256'], 'excerpt': first['excerpt'],
                       'method': VERSION, 'sources': deepcopy(target['sources']), 'correctionProof': deepcopy(target['proof']),
                       'parentDecisionId': target['parentDecisionId'], 'correctionDecisionId': event['decisionId'],
                       'parentTargetKey': target['parentTargetKey'], 'revisionSha256': target['revisionSha256'],
                       'decisionIds': [target['parentDecisionId'], event['decisionId']]}
    return result


def final_facts(report, row):
    from product_mvp.operator.source_review import source_options
    from product_mvp.operator.source_applicability import options as source_fact_options
    return {**source_options(report, row)[0], **source_fact_options(report, row), **options(report, row)}


def final_value(fact):
    if fact['name'] == 'Specification':
        pair = fact['value']
        return '<table><tbody><tr><td>' + escape(pair['parameter']) + '</td><td>' + escape(pair['value']) + '</td></tr></tbody></table>'
    return fact['value']


def validate_final_proof(report, row, field, *, variant_object_context=None, spec_pair_authority=None):
    """Export rechecks correction identities and immutable source proof explicitly."""
    proof = field.get('finalProof', {})
    sources = proof.get('sources', [])
    from product_mvp.operator.variant_object_proof import has_dependencies, dependencies_permitted, VERSION as VARIANT_VERSION
    if has_dependencies(sources):
        if (not dependencies_permitted(variant_object_context,report,row,sources)
                or proof.get('variantObjectPolicyVersion')!=VARIANT_VERSION
                or proof.get('variantObjectProofSha256')!=variant_object_context.sha256):
            return False
    reviewed_sources = [f for f in sources if f.get('method') == 'SOURCE_FACT_V1']
    if reviewed_sources:
        from product_mvp.operator.source_applicability import options as reviewed_options
        available_reviewed = {digest(f) for f in reviewed_options(report, row).values()}
        if field.get('name') not in TEXT_FIELDS or any(digest(f) not in available_reviewed for f in reviewed_sources):
            return False
        if proof.get('method') == 'FINAL_SOURCE' and (len(sources) != 1 or field.get('value') != reviewed_sources[0].get('value')):
            return False
    if proof.get('method') == 'FINAL_OWNER_PDF_DESCRIPTION':
        try:
            value, verified = spec_pair_authority.reviewed_description(report, row, proof['descriptionChoice'])
            return (field.get('name') == 'Description' and value == field.get('value')
                    and not field.get('automaticAccepted') and all(proof.get(k) == v for k, v in verified.items()))
        except (AttributeError, KeyError, ValueError, TypeError, OSError, OperatorStoreError):
            return False
    if proof.get('method') == 'FINAL_SPECIFICATION':
        from product_mvp.operator.specification_draft import compose
        try:
            choice = proof['specificationChoice']
            value, composed = compose(report, row, choice, final_facts(report, row), options(report, row),
                                      spec_pair_authority=spec_pair_authority)
            return value == field.get('value') and all(proof.get(k) == v for k, v in composed.items()) and not field.get('automaticAccepted')
        except (AttributeError, KeyError, ValueError, TypeError, OperatorStoreError):
            return False
    if proof.get('method') == 'FINAL_TEXT':
        allowed = {digest(f) for f in final_facts(report, row).values()}
        if not sources or any(digest(f) not in allowed for f in sources):
            return False
    corrections = [f for f in sources if f.get('method') == VERSION]
    if proof.get('method') == 'FINAL_CORRECTION' and not corrections:
        return False
    if not corrections:
        return True
    current = options(report, row)
    available = {digest(f): f for f in current.values()}
    if any(digest(f) not in available for f in corrections):
        return False
    if proof.get('method') == 'FINAL_CORRECTION':
        return (len(sources) == 1 and proof.get('correction') == corrections[0]
                and field['name'] == corrections[0]['name']
                and field['value'] == final_value(corrections[0])
                and not field.get('automaticAccepted'))
    return proof.get('method') == 'FINAL_TEXT' and not field.get('automaticAccepted')


def resolves_parent_veto(report, row, field, policies):
    """A manually approved final may replace only its own CORRECT parents.

    Called after final approval/provenance validation by export. The automatic
    resolver remains vetoed; this permits the separately reviewed final only.
    """
    from product_mvp.operator.source_review import source_options
    if (field.get('automaticAccepted') or field.get('name') not in TEXT_FIELDS
            or not source_options(report, row)[3] or not validate_final_proof(report, row, field)):
        return False
    parents = {(f.get('parentTargetKey'), f.get('parentDecisionId'))
               for f in field.get('finalProof', {}).get('sources', [])
               if f.get('method') == VERSION and f.get('name') == field['name']}
    if not parents:
        return False
    matched = False
    for key, event in report.get('currentDecisions', {}).items():
        target = report.get('reviewTargets', {}).get(key, {})
        if (target.get('rowId') != row['rowId'] or target.get('label') != field['name']
                or target.get('kind') not in {'FIELD', 'FINAL_FIELD'}
                or event.get('action') not in {'CORRECT', 'REJECT', 'STOP', 'FAMILY_ONLY'}):
            continue
        if event['action'] != 'CORRECT' or (key, event.get('decisionId')) not in parents:
            return False
        matched = True
    if not matched:
        return False
    # The combined automatic veto can mask another HOLD. Re-evaluate only as a
    # safety diagnostic, removing exactly the proven parents. Never consume or
    # expose this recomputation as an automatic value or automatic proof.
    from product_mvp.fields.automatic import decisions as automatic_decisions
    diagnostic = {**report, 'currentDecisions': {
        key: event for key, event in report.get('currentDecisions', {}).items()
        if not (event.get('action') == 'CORRECT' and (key, event.get('decisionId')) in parents)}}
    return automatic_decisions(diagnostic, row, policies).get(field['name'], {}).get('status') in {'REVIEW', 'ACCEPTED'}
