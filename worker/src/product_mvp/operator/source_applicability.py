"""Explicit, final-only review of unchanged retained official source facts.

The raw claim is never promoted. Source approval and each fact have independent
journal entries; fact seals name the precise source approval they depend on.
"""
from copy import deepcopy

from product_mvp.collection.item_data import METHOD as ITEM_DATA, confirms_fact
from product_mvp.inputs.al30_scope import prefix_scope
from product_mvp.operator.source_review import digest
from product_mvp.operator.store import OperatorStoreError
from product_mvp.operator.specification_draft import parameter_key

VERSION = 'SOURCE_APPLICABILITY_V1'
FACT_VERSION = 'SOURCE_FACT_V1'
ORDINARY = {'Name', 'Description', 'Specification'}


def evidence_options(envelope, row):
    from product_mvp.collection.variant_object import tagged
    verified = set(envelope.get('correctionVerifiedEvidence', {}).get(row['rowId'], []))
    return [{'ref': digest(['OPERATOR_CORRECTION_V1', envelope['revisionSha256'], row['rowId'], i, f]),
             **deepcopy(f)} for i, f in enumerate(row.get('fields', [])) if digest(f) in verified or tagged(f.get('method')) or tagged(f.get('sourceMethod'))]


def project(envelope, events):
    targets, candidates = {}, {}
    latest = {e['targetKey']: e for e in events}
    context_current = (bool(envelope.get('currentContextSha256')) and
                       envelope['currentContextSha256'] == envelope['report'].get('context', {}).get('sha256'))
    if envelope['report'].get('reportKind') == 'FINAL_REVIEW':
        return targets, candidates
    from product_mvp.operator.variant_object_proof import checked_proof, validate, safe_facts, fact_key, identity_fact, REASON as VARIANT_REASON
    from product_mvp.collection.variant_object import tagged
    variant = validate(envelope['report'], envelope.get('_variantObjectProof') or checked_proof(envelope['report']))
    variant_safe = safe_facts(variant)
    report = envelope['report']
    prefix_fact = envelope.get('_al30PrefixFact')
    if prefix_fact is not None and prefix_scope(envelope) is None:
        prefix_fact = None
    for row in report['rows']:
        groups = {}
        prefix = prefix_fact if (row['rowId'], row.get('partNumber')) == ('runtime-row-31', '2003') else None
        for fact in evidence_options(envelope, row):
            if fact['name'] in ORDINARY:
                groups.setdefault(fact['sourceSha256'], []).append(fact)
        stopped = any(e.get('action') in {'REJECT', 'STOP'} and
                      envelope['reviewTargets'].get(k, {}).get('kind') in {'RUN', 'ROW'} and
                      envelope['reviewTargets'][k].get('rowId') in (None, row['rowId']) and
                      e['revisionSha256'] == envelope['revisionSha256'] for k, e in latest.items())
        for sha, facts in groups.items():
            source_key = digest([VERSION, row['rowId'], sha])
            permitted = context_current and row.get('rowRunStatus') == 'SUCCEEDED' and row.get('identityStatus') == 'EXACT' and row.get('status') != 'HOLD' and not stopped
            tagged_facts = [f for f in facts if tagged(f.get('method')) or tagged(f.get('sourceMethod'))]
            row_identity=identity_fact(row)
            variant_ok = ((row_identity is None or fact_key(row['rowId'],row_identity) in variant_safe)
                and all(fact_key(row['rowId'], f) in variant_safe for f in tagged_facts))
            permitted = permitted and variant_ok
            source = {'kind': 'SOURCE_APPLICABILITY', 'rowId': row['rowId'], 'position': 0,
                      'label': 'Official source applies to this exact item', 'value': facts[0]['sourceUrl'],
                      'sourceSha256': sha, 'sourceUrl': facts[0]['sourceUrl'], 'evidenceRef': facts[0]['ref'],
                      'partNumber': row['partNumber'],
                      'canApprove': permitted, 'canCorrect': False,
                      'approvalBlockReason': None if permitted else 'SOURCE_APPLICABILITY_BLOCKED',
                      'revisionSha256': digest([VERSION, envelope['revisionSha256'], source_key]), 'automaticAccepted': False,
                      'requiresOperatorApproval': True}
            if any(str(f.get('method', '')).startswith(ITEM_DATA + ':') for f in facts):
                source['sourceKind'] = 'ITEM_DATA'
            if tagged_facts or row_identity is not None:
                from product_mvp.operator.variant_object_proof import VERSION as VARIANT_VERSION
                source.update(variantObjectPolicyVersion=VARIANT_VERSION,
                    variantObjectProofSha256=variant['sha256'],
                    revisionSha256=digest([VERSION,envelope['revisionSha256'],source_key,variant['sha256']]))
                if not variant_ok:
                    source['approvalBlockReason'] = VARIANT_REASON
            targets[source_key] = source
            candidates[source_key] = {**envelope, 'revisionSha256': source['revisionSha256'], 'reviewTargets': {source_key: source}}
            event = latest.get(source_key)
            dependency = event['decisionId'] if (event and event['action'] == 'APPROVE' and
                event['revisionSha256'] == source['revisionSha256'] and permitted) else None
            items = []
            for fact in facts:
                index, raw = next((i, f) for i, f in enumerate(row['fields']) if digest([
                    'OPERATOR_CORRECTION_V1', envelope['revisionSha256'], row['rowId'], i, f]) == fact['ref'])
                items.append((index, raw, fact))
                if (prefix and prefix['sourceSha256'] == sha
                        and raw.get('method') == 'm02_html_extract_v2; review=HOLD:CAUSAL_LOCAL_REPAIR'
                        and raw['name'] == 'Description'):
                    items.append((index, prefix, {'ref': digest(prefix), **prefix}))
            if dependency:
                from product_mvp.operator.description_nodes import node_facts
                items.extend(node_facts(envelope, row, latest, items, sha))
            for index, raw, fact in items:
                key = digest([FACT_VERSION, row['rowId'], sha, digest(raw)])
                allowed = (permitted and fact.get('claimStatus') in {'MISSING', 'SUPPORTED_CURRENT'}
                           and fact.get('claimScope') in {'EXACT_VARIANT', 'FAMILY_SERIES'} and fact.get('value') is not None
                           and not any(marker in str(fact.get('method', '')) for marker in ('TRUNCATED', 'MIXED_VARIANT')))
                selected = [c for c in envelope['report'].get('inputColumns', []) if c.get('fieldName') == fact['name']]
                policy = (envelope.get('contextFields') or {}).get(fact['name'])
                allowed = allowed and (envelope.get('contextFields') is None or policy is not None) and (policy is None or policy.get('automation') not in {'M', 'PRESERVE'} and not policy.get('immutableInput')) and not any(
                    c.get('selection') != 'yes' or c.get('immutable') or c.get('canPropose') is False for c in selected)
                if envelope['report'].get('inputColumns'):
                    allowed = allowed and len(selected) == 1
                target = {'kind': 'SOURCE_FACT', 'rowId': row['rowId'], 'position': index,
                    'label': fact['name'], 'value': deepcopy(fact['value']), 'fact': deepcopy(fact),
                    'sourceTargetKey': source_key, 'sourceSha256': sha, 'sourceApprovalId': dependency,
                    'baseRevisionSha256': envelope['revisionSha256'], 'parentTargetKey': digest([row['rowId'], 'FIELD', index]),
                    'sourceRevisionSha256': source['revisionSha256'],
                    'evidenceRef': fact['ref'], 'canApproveInGroup': bool(allowed),
                    'compositionExcluded': False,
                    'canApprove': bool(allowed and dependency), 'canCorrect': False,
                    'automaticAccepted': False, 'requiresOperatorApproval': True,
                    'approvalBlockReason': None if allowed and dependency else 'SOURCE_APPROVAL_REQUIRED' if allowed else VARIANT_REASON if not variant_ok else 'SOURCE_FACT_BLOCKED'}
                revision = digest([FACT_VERSION, envelope['revisionSha256'], key, dependency])
                target['revisionSha256'] = revision
                targets[key] = target
                candidates[key] = {**envelope, 'revisionSha256': revision, 'reviewTargets': {key: target}}
    return targets, candidates


def validate_applicability(envelope, target, proof, storage_root):
    from product_mvp.evidence.retained import resolve_retained_document
    from product_mvp.evidence.archive import ArchiveIntegrityError
    from product_mvp.evidence.pdf import find_part_number_in_pdf
    if not isinstance(proof, dict) or proof.get('exact_item_confirmed') is not True:
        raise OperatorStoreError('Explicit exact-item applicability confirmation is required')
    if any(not isinstance(proof.get(k), str) or not 8 <= len(proof[k].strip()) <= 2000 for k in ('locator', 'explanation')):
        raise OperatorStoreError('Meaningful source locator and applicability explanation are required')
    row = next(r for r in envelope['report']['rows'] if r['rowId'] == target['rowId'])
    options = [f for f in evidence_options(envelope, row) if f['sourceSha256'] == target['sourceSha256']]
    if not options:
        raise OperatorStoreError('Retained source is no longer available')
    from product_mvp.collection.variant_object import tagged
    from product_mvp.operator.variant_object_proof import checked_proof, validate, safe_facts, fact_key, REASON
    variant = validate(envelope['report'], envelope.get('_variantObjectProof') or checked_proof(envelope['report']))
    verified = safe_facts(variant)
    if any((tagged(f.get('method')) or tagged(f.get('sourceMethod')))
            and fact_key(row['rowId'],f) not in verified for f in options):
        raise OperatorStoreError(REASON)
    try:
        document = resolve_retained_document(storage_root, options[0])
    except (ArchiveIntegrityError, OSError, ValueError) as exc:
        raise OperatorStoreError('Retained source failed integrity verification') from exc
    locator = ' '.join(proof['locator'].split()).casefold()
    if not any(locator in ' '.join(str(f.get(k) or '').split()).casefold() for f in options for k in ('method', 'excerpt')):
        raise OperatorStoreError('Source locator does not resolve to retained row evidence')
    if document.body.startswith(b'%PDF-'):
        match = find_part_number_in_pdf(document, row['partNumber'])
        if match.status != 'EXACT_TEXT_FOUND':
            raise OperatorStoreError('Exact SKU must be present in the same retained PDF bytes')
        return {'sourceSha256': document.sha256, 'partNumber': row['partNumber'],
                'exactSkuStatus': str(match.status), 'pages': list(match.pages), 'excerpts': list(match.excerpts)}
    if row.get('identityStatus') == 'EXACT' and all(str(f.get('method', '')).startswith(ITEM_DATA + ':') for f in options):
        # The answer names the item itself; the retained bytes are read again here.
        if any(f['name'] != 'Specification' or not confirms_fact(document.body, f['method'], f['value'], row['partNumber'])
               for f in options):
            raise OperatorStoreError('Item data does not confirm this exact item')
        return {'sourceSha256': document.sha256, 'partNumber': row['partNumber'], 'exactSkuStatus': 'EXACT_ITEM_DATA'}
    if row.get('identityStatus') != 'EXACT' or row.get('sourceSha256') != target['sourceSha256']:
        raise OperatorStoreError('Non-PDF source requires the current exact product identity')
    return {'sourceSha256': document.sha256, 'partNumber': row['partNumber'], 'exactSkuStatus': 'EXACT_PRIMARY_IDENTITY'}


def options(report, row):
    result = {}
    for key, target in report.get('reviewTargets', {}).items():
        event = report.get('currentDecisions', {}).get(key)
        if (target['kind'] != 'SOURCE_FACT' or target['rowId'] != row['rowId'] or not target.get('canApprove')
                or not event or event['action'] != 'APPROVE' or event['revisionSha256'] != target['revisionSha256']):
            continue
        fact = deepcopy(target['fact'])
        fact.update(method=FACT_VERSION, sourceMethod=fact.get('method'), sourceTargetKey=target['sourceTargetKey'],
                    sourceApprovalId=target['sourceApprovalId'], factDecisionId=event['decisionId'],
                    revisionSha256=target['revisionSha256'], decisionIds=[target['sourceApprovalId'], event['decisionId']])
        result[key] = fact
    return result


def decorate(report):
    for row in report['rows']:
        sources = []
        for key, target in report['reviewTargets'].items():
            if target['kind'] != 'SOURCE_APPLICABILITY' or target['rowId'] != row['rowId']:
                continue
            event = report['currentDecisions'].get(key)
            item = {**target, 'targetKey': key, 'approved': bool(event and event['action'] == 'APPROVE'),
                    'decisionId': report['latestDecisionIds'].get(key), 'facts': []}
            for fk, ft in report['reviewTargets'].items():
                if ft['kind'] != 'SOURCE_FACT' or ft['sourceTargetKey'] != key:
                    continue
                if ft.get('automaticAccepted') or ft.get('compositionExcluded'):
                    continue
                fe = report['currentDecisions'].get(fk)
                item['facts'].append({'targetKey': fk, 'name': ft['label'], 'value': ft['value'],
                    'canApproveInGroup': ft['canApproveInGroup'], 'canApprove': ft['canApprove'],
                    'approved': bool(fe and fe['action'] == 'APPROVE'), 'decisionId': report['latestDecisionIds'].get(fk),
                    'expectedRevision': ft['revisionSha256'], 'evidenceRef': ft['evidenceRef']})
            if item['facts']:
                sources.append(item)
            else:
                target['automaticAccepted'] = True
                target['requiresOperatorApproval'] = False
        row['sourceReview'] = {'sources': sources}
    return report
