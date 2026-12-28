"""Server-derived empty final choices; absence is never a manufacturer fact."""
from copy import deepcopy
import hashlib
import re

from product_mvp.operator.source_review import binding, digest

VERSION = 'EMPTY_NO_ACCEPTED_SOURCE_V3'
KIND = 'EMPTY_NO_ACCEPTED_SOURCE'
FIELDS = frozenset({'Unit of Measure', 'Weight', 'Length', 'Width', 'Height', 'Image', 'Images', 'Datasheets'})
MEDIA = {'Image', 'Images', 'Datasheets'}
DIMENSIONS = {'Length', 'Width', 'Height'}
MATERIAL_POLICY_VERSION = 'FIELD_MATERIAL_DEPENDENCIES_V2'
FIELD_MATERIALS = {
    'Unit of Measure': ('HTML', 'DOCUMENT'), 'Weight': ('HTML', 'DOCUMENT'),
    'Length': ('HTML', 'DOCUMENT'), 'Width': ('HTML', 'DOCUMENT'), 'Height': ('HTML', 'DOCUMENT'),
    'Image': ('HTML', 'IMAGE'), 'Images': ('HTML', 'IMAGE'), 'Datasheets': ('HTML', 'DOCUMENT'),
}


def notice_label(notice):
    if notice.get('noticeCode') == 'SINGLE_DIMENSION_RETAINED_IN_SPECIFICATION':
        return 'Знайдено лише один габарит виробу; він лишається у Specification.'
    if notice.get('noticeCode') == 'REJECTED_SINGLE_PRODUCT_INFERENCE':
        return 'Було лише припущення про одиницю продажу; джерело її не підтвердило.'
    if notice.get('noticeCode') == 'NON_TEXT_RESOURCE_NOT_READ':
        return 'Нетекстовий ресурс не прочитано через обмеження доступу.'
    if notice.get('noticeCode') == 'DOCUMENT_NOT_READ_ROW_LIMIT':
        if 'unreadDocumentCount' not in notice:
            return 'Частину посилань на документи не опрацьовано через ліміт документів.'
        count = notice['unreadDocumentCount']
        word = 'документ не прочитано' if count % 10 == 1 and count % 100 != 11 else (
            'документи не прочитано' if count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14) else 'документів не прочитано')
        return f'{count} {word} через ліміт документів.'
    return ''


def reason_label(code):
    return {'SINGLE_DIMENSION_INSUFFICIENT': 'Недостатньо габаритів виробу',
        'SOLD_UNIT_SOURCE_REQUIRED': 'Одиницю продажу не підтверджено',
        'PHYSICAL_INPUT_OR_APPLICABILITY_REVIEW': 'Недостатньо підтверджених фізичних параметрів',
        'NO_RETAINED_MEDIA_BYTES': 'Немає збереженого файлу для підтвердження'}.get(code, 'Причина потребує перевірки.')


def policy_sha256(policies, field, row):
    from product_mvp.fields.automatic import effective_fields, VERSION as AUTOMATION_VERSION
    from product_mvp.fields.unit_of_measure import build_unit_of_measure_preview
    from product_mvp.fields.measurements.physical import build_measurement_bundle
    from product_mvp.evidence.images import POLICY as IMAGE_POLICY
    policy = effective_fields(policies).get(field, {})
    return digest({'version': VERSION, 'automationVersion': AUTOMATION_VERSION, 'field': field,
        # Canonical identities already bind sale-form inference, number parsing,
        # shape/axis selection, weight fallback and their complete source inputs.
        'materialPolicyVersion': MATERIAL_POLICY_VERSION, 'materials': FIELD_MATERIALS[field],
        'resolver': build_unit_of_measure_preview(row)['sha256'] if field == 'Unit of Measure' else
                    build_measurement_bundle(row)['sha256'] if field in DIMENSIONS | {'Weight'} else IMAGE_POLICY,
        'policy': {key: policy.get(key) for key in ('requirement', 'automation')}
                  | {'immutableInput': bool(policy.get('immutableInput'))}})


def _bad_access(value):
    if isinstance(value, dict):
        if any(value.get(key) in (401, 403, 408, 429) or isinstance(value.get(key), int) and value[key] >= 500
               for key in ('status', 'httpStatus', 'statusCode')):
            return True
        return any(_bad_access(item) for item in value.values())
    if isinstance(value, list):
        return any(_bad_access(item) for item in value)
    return isinstance(value, str) and any(token in value.upper() for token in
        ('ACCESS_REVOKED', 'ACCESS_DENIED', 'ROBOTS_DENIED', 'CAPTCHA', 'CHALLENGE', 'TIMEOUT', 'TRUNCAT', 'LIMIT_EXCEEDED'))


def _media_accounting(row, authority, jobs):
    """Private canonical inventory plus independent SQL closure, never counts alone."""
    job = authority.get('sourceCaptureJob') or {}
    output = job.get('output') or {}; payload = output.get('candidateCorrespondence')
    if payload is None:
        return None  # Old jobs retain the conservative aggregate path.
    denied = {'sha256': digest(payload), 'fields': {field: False for field in sorted(MEDIA)}}
    try:
        public = [j for j in jobs if j.get('stage') == 'SOURCE_CAPTURE']
        if isinstance(payload,dict) and payload.get('format') == 'BRIDGE_MEDIA_CANDIDATES_V2':
            from product_mvp.collection.media_alias import VERSION as MEDIA_VERSION
            checked = authority.get('mediaAliasAuthority') or {}
            if (len(public)!=1 or job.get('rowId')!=row['rowId'] or job.get('status')!='SUCCEEDED'
                    or any(job.get(k)!=public[0].get(k) for k in ('jobId','rowId','stage','status','attempt'))
                    or {k:v for k,v in output.items() if k!='candidateCorrespondence'} != public[0].get('output')
                    or payload.get('mediaAliasPolicyVersion')!=MEDIA_VERSION or output.get('mediaAliasPolicyVersion')!=MEDIA_VERSION
                    or output.get('bridgeMediaBindingSha256')!=authority.get('mediaBindingSha256')
                    or payload.get('bridgeMediaBindingSha256')!=authority.get('mediaBindingSha256')
                    or checked.get('verified') is not True or checked.get('payloadSha256')!=digest(payload)
                    or any(output.get(k)!=v for k,v in checked.get('counts',{}).items())):
                return denied
            return {'sha256':payload['sha256'],'fields':checked['fields']}

        if (len(public) != 1 or job.get('rowId') != row['rowId'] or job.get('status') != 'SUCCEEDED'
                or any(job.get(k) != public[0].get(k) for k in ('jobId', 'rowId', 'stage', 'status', 'attempt'))
                or {k: v for k, v in output.items() if k != 'candidateCorrespondence'} != public[0].get('output')
                or not isinstance(payload, dict) or set(payload) != {'format', 'bridgeMediaBindingSha256', 'entries', 'sha256'}
                or payload['format'] != 'BRIDGE_MEDIA_CANDIDATES_V1'
                or digest({k: v for k, v in payload.items() if k != 'sha256'}) != payload['sha256']
                or not re.fullmatch('[0-9a-f]{64}', str(authority.get('mediaBindingSha256') or ''))
                or payload['bridgeMediaBindingSha256'] != authority['mediaBindingSha256']
                or output.get('bridgeMediaBindingSha256') != authority['mediaBindingSha256']):
            return denied
        entries = payload['entries']; assets = list(row.get('assets', [])); remaining = list(assets)
        if not isinstance(entries, list) or any(type(output.get(k)) is not int or output[k] < 0
                for k in ('candidateCount', 'capturedCount', 'invalidCount', 'skippedCount')):
            return denied
        if (len(entries) != output['candidateCount'] + output['skippedCount']
                or output['candidateCount'] != min(len(entries), 12)):
            return denied
        counts = {'CAPTURED': 0, 'REFUSED': 0, 'SKIPPED': 0}; reasons = set()
        allowed = {field: True for field in sorted(MEDIA)}; refused_entries = []
        independent = authority['materialClosure']['work']
        limits = authority['materialClosure'].get('documentLimits', [])
        allowed_keys = {'ordinal', 'kind', 'discoveryAddressSha256', 'httpAddressSha256', 'disposition',
            'reasonCode', 'assetSha256', 'workId', 'captureId', 'captureSha256', 'proposalRef'}
        for ordinal, entry in enumerate(entries):
            if (not isinstance(entry, dict) or set(entry) - allowed_keys or type(entry.get('ordinal')) is not int or entry['ordinal'] != ordinal
                    or entry.get('kind') not in {'IMAGE', 'DOCUMENT'} or entry.get('disposition') not in counts
                    or any(not re.fullmatch('[0-9a-f]{64}', str(entry.get(k, '')))
                           for k in ('discoveryAddressSha256', 'httpAddressSha256'))):
                return denied
            disposition = entry['disposition']; kind = entry['kind']; counts[disposition] += 1
            if (disposition == 'SKIPPED') != (ordinal >= output['candidateCount']):
                return denied
            if disposition == 'CAPTURED':
                matches = [asset for asset in remaining if asset.get('validationStatus') == 'VALID'
                    and asset.get('sha256') == entry.get('assetSha256') and isinstance(asset.get('sourceUrl'), str)
                    and digest(asset['sourceUrl']) == entry['discoveryAddressSha256']
                    and hashlib.sha256(asset['sourceUrl'].encode('utf-8')).hexdigest() == entry['httpAddressSha256']
                    and (asset.get('mimeType', '').startswith('image/') if kind == 'IMAGE' else asset.get('mimeType') == 'application/pdf')]
                if len(matches) != 1:
                    return denied
                remaining.remove(matches[0]); continue
            if not isinstance(entry.get('reasonCode'), str) or not entry['reasonCode']:
                return denied
            ref = entry.get('proposalRef') or {}
            limit_keys = ('proposalId', 'receiptSha256', 'edgeSha256', 'parentRef', 'extractionRef', 'locatorSha256')
            ref_shape = (isinstance(ref, dict) and set(ref) == set(limit_keys)
                and all(re.fullmatch('[0-9a-f]{64}', str(ref[k])) for k in ('proposalId', 'receiptSha256', 'edgeSha256', 'locatorSha256'))
                and isinstance(ref['parentRef'], dict) and bool(ref['parentRef'])
                and isinstance(ref['extractionRef'], dict) and bool(ref['extractionRef']))
            limit = kind == 'DOCUMENT' and ref_shape and any(
                all(ref.get(k) == item.get(k) for k in limit_keys)
                and item.get('resource') == 'rowDocuments' and item.get('code') == 'ROW_MATERIAL_LIMIT'
                and authority['m01RowId'] in item['rowIds'] for item in limits)
            if disposition == 'SKIPPED':
                if entry['reasonCode'] != 'MAX_ASSETS_PER_ROW' or not limit:
                    return denied
                continue
            reasons.add(entry['reasonCode']); refused_entries.append(entry)
            verified = independent.get(entry.get('workId'), {})
            matched = (verified.get('material') == kind
                and all(entry.get(k) is not None and entry[k] == verified.get(k) for k in
                        ('captureId', 'captureSha256', 'discoveryAddressSha256', 'httpAddressSha256')))
            if not matched and not limit:
                return denied
            permitted = limit or matched and verified.get('outcome') == 'MATERIAL_REFUSAL' and entry['reasonCode'] in {
                'BRIDGE_MEDIA_RETAINED_CAPTURE_REQUIRED', 'BRIDGE_MEDIA_RETAINED_BODY_REQUIRED',
                'BRIDGE_MEDIA_MIME_KIND_MISMATCH', 'MATERIAL_TYPE_MISMATCH', 'SVG_RENDERING_UNSUPPORTED'}
            if not permitted:
                for field in MEDIA:
                    if kind in FIELD_MATERIALS[field]: allowed[field] = False
        if (remaining or counts['CAPTURED'] != output['capturedCount'] or counts['REFUSED'] != output['invalidCount']
                or counts['SKIPPED'] != output['skippedCount'] or set(output.get('reasonCodes', [])) != reasons):
            return denied
        for issue in row.get('assetIssues', []):
            evidence = issue.get('evidence')
            url = next((evidence.get(k) for k in ('candidateUrl', 'sourceUrl', 'url') if isinstance(evidence.get(k), str)), None) if isinstance(evidence, dict) else None
            if not url or not any(entry['discoveryAddressSha256'] == digest(url)
                                  and entry['reasonCode'] == issue.get('code') for entry in refused_entries):
                return denied
        return {'sha256': payload['sha256'], 'fields': allowed}
    except (KeyError, TypeError, ValueError, IndexError):
        return denied


def route_projection(report, row, authority):
    """Consume only the existing server-owned, integrity-checked authority read."""
    from product_mvp.collection.completion import classify_work_completion
    from product_mvp.runtime.bridge_run import _discovery_outcome
    a = authority
    if (not a or not all(a.get(key) is True for key in ('current', 'scopeVerified', 'authorityCurrent', 'terminal'))
            or a.get('integrityReason') or a.get('runtimeRowId') != row['rowId']
            or a.get('bridge') != row.get('bridge') or row.get('identityStatus') != 'EXACT'
            or row.get('rowRunStatus') != 'SUCCEEDED' or row.get('errorCode')
            or not re.fullmatch('[0-9a-f]{64}', str(row.get('sourceSha256') or ''))):
        return None
    bridge = a['bridge']
    if bridge.get('outcome') != 'FOUND' or bridge.get('identityStatus') != 'EXACT' or bridge.get('status') != 'REVIEW':
        return None
    from product_mvp.runtime.retained_successor import MODE as RETAINED_MODE
    retained = a['request'].get('executionMode') == RETAINED_MODE
    if retained:
        historical = a.get('retainedFieldInputs')
        if not historical:
            return None
        a = {**a, **historical, 'currentAuthorityDigest': digest({
            'successor': a['currentAuthorityDigest'], 'closure': historical['materialClosure']['sha256'],
            'candidateSources': historical['candidateSources'],
            'deniedDependencies': historical.get('deniedDependencies', [])})}
    try:
        completion = classify_work_completion(a['request'], a['plan'], a['work'], a['bindings'])
        rid = a['m01RowId']
        associated = {item['workId'] for item in a['bindings'] if item['rowId'] == rid}
        if (not completion.valid or retained and not completion.complete or not associated
                or _discovery_outcome(a['plan'], rid) != 'FOUND'):
            return None
        work = [item for item in a['work'] if item['workId'] in associated]
        events = [item for item in a['events'] if item.get('workId') in associated]
        # Rights/ledger integrity and unknown transport are global. Known
        # settled material/access outcomes are scoped by the explicit table.
        from product_mvp.operator.row_not_found import _revoked
        closure = a.get('materialClosure')
        if (not isinstance(closure, dict) or closure.get('format') != 'FIELD_EMPTY_MATERIAL_CLOSURE_V1'
                or closure.get('ledgerSettled') is not True or closure.get('integrityReason')
                or _revoked(work) or _revoked(events)
                or any(w['state'] == 'RECONCILIATION_REQUIRED' for w in work)):
            return None
        verified = closure['work']
        if any(w['body'].get('stage') == 'UNAVAILABLE' and w['workId'] not in completion.deferred_work_ids for w in work):
            return None  # Mutated/attempted canonical placeholders are not scoped evidence.
        def material(item):
            kind = item['body'].get('materialClass')
            return 'DOCUMENT' if kind in {'PDF', 'DOCUMENT'} else kind
        actual = [w for w in work if w['workId'] not in completion.deferred_work_ids]
        def has_robots_policy_proof(item):
            value = verified.get(item['workId'], {})
            proof = value.get('policyProof') or {}
            return (material(item) == item['body'].get('stage') == 'ROBOTS'
                and item['state'] == 'SUCCEEDED' and item['reason'] == 'ROBOTS_NOT_PRESENT'
                and proof.get('kind') == 'POLICY_ONLY_ROBOTS'
                and proof.get('workId') == item['workId']
                and proof.get('captureId') == value.get('captureId')
                and proof.get('captureSha256') == value.get('captureSha256'))
        denied_robots = set()
        if retained:
            actual_by_id = {item['workId']: item for item in actual}
            for record in a.get('deniedDependencies', []):
                proof = record['body']
                image = actual_by_id.get(proof.get('imageWorkId'))
                robots = actual_by_id.get(proof.get('robotsWorkId'))
                if (record['sha256'] == digest(proof) and proof.get('kind') == 'DENIED_NON_TEXT_DEPENDENCY'
                        and proof.get('rowId') == rid and image and robots
                        and material(image) == 'IMAGE' and material(robots) == 'ROBOTS'
                        and all(item['state'] == 'FAILED' and item['reason'] == 'SOURCE_ACCESS_DENIED'
                                and item['attemptCount'] == 0 and item['workId'] not in verified
                                for item in (image, robots))):
                    denied_robots.add(robots['workId'])
        if any(material(w) not in {'HTML', 'DOCUMENT', 'IMAGE', 'ITEM_JSON'} and
               (w['state'] != 'SUCCEEDED' or verified.get(w['workId'], {}).get('outcome') != 'ACQUIRED')
               and not has_robots_policy_proof(w) and w['workId'] not in denied_robots for w in actual):
            return None
        fields = {}
        limits = [entry for entry in closure.get('documentLimits', []) if rid in entry['rowIds']]
        for field, relevant in FIELD_MATERIALS.items():
            # Item specifications may state a measurement, never a photo or a document.
            needed = [w for w in actual if material(w) in relevant or material(w) == 'ITEM_JSON' and field not in MEDIA]
            valid = all(verified.get(w['workId'], {}).get('material') == material(w) and (
                w['state'] == 'SUCCEEDED' and verified[w['workId']]['outcome'] == 'ACQUIRED'
                or w['state'] == 'FAILED' and verified[w['workId']]['outcome'] == 'MATERIAL_REFUSAL') for w in needed)
            if retained and field in MEDIA:
                valid = False  # Retained materials do not establish media inventory closure.
            # Events without an explained, verified response remain fail closed.
            if any(_bad_access(e) and verified.get(e.get('workId'), {}).get('outcome') != 'MATERIAL_REFUSAL'
                   for e in events if e.get('workId') in {w['workId'] for w in needed}):
                valid = False
            notices = []
            if denied_robots and field not in MEDIA:
                notices.append({'noticeCode': 'NON_TEXT_RESOURCE_NOT_READ'})
            if 'DOCUMENT' in relevant and limits:
                if retained:
                    valid = False
                notices.append({'noticeCode': 'DOCUMENT_NOT_READ_ROW_LIMIT',
                    **({'unreadDocumentCount': 1} if len(limits) == 1 else {'unreadDocumentReferenceCount': len(limits)})})
            fields[field] = {'eligible': valid, 'notices': notices,
                'routeEvidenceSha256': digest({'version': MATERIAL_POLICY_VERSION, 'field': field,
                    'materials': relevant, 'work': needed,
                    'closure': {w['workId']: verified.get(w['workId']) for w in needed},
                    'limits': limits if 'DOCUMENT' in relevant else []})}
        media_complete = all(fields[field]['eligible'] for field in MEDIA)
        selected = a['plan']['productDiscovery'][rid]['selected']
        from product_mvp.operator.row_not_found import _candidate_bound
        candidates = [candidate for stage in a['plan']['productDiscovery'][rid]['stages']
            if stage['stage'] == selected['stage'] for candidate in stage['candidates']
            if candidate.get('decision') == 'ACCEPTED' and candidate.get('url') == selected['url']
            and candidate.get('addressRef') == selected['addressRef']]
        if len(candidates) != 1 or not _candidate_bound(a, selected['stage'], candidates[0], associated):
            return None
        responses = [item.get('response') for item in a.get('candidateSources', []) if item.get('workId') in associated]
        if (not responses or any(not isinstance(response, dict) or _bad_access(response)
                or response.get('bodyComplete') is not True or response.get('validationRequired') is not False
                or response.get('gaps') != [] for response in responses)
                or not any(response.get('status') == 200 for response in responses)):
            return None
        jobs = report.get('mediaCollectionCompleteness', {}).get('rows', {}).get(row['rowId'], {}).get('jobs', [])
        extraction = [job for job in jobs if job.get('stage') == 'EXTRACTION']
        if len(extraction) != 1 or extraction[0].get('status') != 'SUCCEEDED':
            return None
        output = extraction[0].get('output') or {}
        if output.get('bindingRecorded') is not True:
            return None
        accounting = _media_accounting(row, a, jobs)
        return {'policyVersion': VERSION, 'authoritySha256': a['currentAuthorityDigest'],
            'sourceSha256': row['sourceSha256'], 'bridgeSha256': digest(bridge),
            'routeEvidenceSha256': digest({'authority': a['currentAuthorityDigest'], 'bridge': bridge,
                'work': work, 'events': events, 'jobs': jobs, 'sourceSha256': row['sourceSha256'],
                'mediaCorrespondenceSha256': accounting['sha256'] if accounting else None}),
            'mediaComplete': media_complete, 'fields': fields, 'jobs': deepcopy(jobs),
            'mediaInventory': accounting['fields'] if accounting else None}
    except (KeyError, TypeError, ValueError, IndexError):
        return None


def _physical_dependency(target, field):
    """Classify a Specification fact using the existing physical semantics."""
    from product_mvp.fields.measurements.physical import build_measurement_bundle, normalize_label
    from product_mvp.fields.measurements.fallback import label, relevant
    value = target.get('value')
    if (not isinstance(value, dict) or not isinstance(value.get('parameter'), str)
            or not value['parameter'].strip() or 'value' not in value):
        return True  # Unknown/unmapped whole-parameter decisions fail closed.
    parameter = value['parameter']
    if field == 'Weight':
        return bool(relevant(label(parameter)))
    if normalize_label(parameter) == 'product envelope shape':
        return True
    bundle = build_measurement_bundle({'fields': [{'name': 'Specification', 'value': value}]})
    return any(c.get('axis') != 'weight' and c.get('objectKind') != 'COMPONENT_OR_INSTALLATION'
               for c in bundle['candidates'])


def _single_dimension(row):
    """One retained product observation; only the typed projection may alias it."""
    from product_mvp.fields.measurements.physical import build_measurement_preview, normalize_label
    preview = build_measurement_preview(row); bundle = preview['bundle']
    if (row.get('status') == 'HOLD' or preview['status'] == 'HOLD' or preview['conflicts']
            or preview['issues'] or preview.get('blockingIssues')
            or any(preview['values'][field] is not None for field in DIMENSIONS)
            or row.get('fallback') or row.get('fallbackGate')
            or any(isinstance(source.get('value'), dict) and normalize_label(str(source['value'].get('parameter', ''))) == 'product envelope shape'
                   for source in bundle['sources'])):
        return None
    sources = {source['evidenceId']: source for source in bundle['sources']}
    observations = [c for c in preview['candidates'] if c.get('axis') != 'weight'
                    and c.get('objectKind') != 'COMPONENT_OR_INSTALLATION']
    if not observations or len(observations) > 2:
        return None
    for c in observations:
        source = sources[c['evidenceId']]
        if (c.get('objectKind') != 'PRODUCT' or c.get('axis') not in {'length', 'width', 'height', 'depth', 'diameter', 'thickness'}
                or c.get('origin') != 'PARSER' or not c.get('quantity') or c['quantity'].get('unit') != 'in'
                or source.get('claimScope') != 'EXACT_VARIANT' or not source.get('sourceUrl')
                or not re.fullmatch('[0-9a-f]{64}', str(source.get('sourceSha256') or ''))
                or not source.get('excerpt') or not str(source.get('method', '')).startswith(('m02_html_extract_v1:', 'm02_html_extract_v2:'))):
            return None
    retained = [c for c in observations if sources[c['evidenceId']]['name'] == 'Specification'
                and sources[c['evidenceId']].get('claimStatus') == 'SUPPORTED_CURRENT'
                and sources[c['evidenceId']].get('reviewRequired') is False and not c['reasons']]
    if len(retained) != 1:
        return None
    spec = retained[0]; source = sources[spec['evidenceId']]
    projections = [c for c in observations if c is not spec]
    if projections:
        raw = projections[0]; projected = sources[raw['evidenceId']]
        if (normalize_label(spec['originalLabel']) != 'overall length' or spec['axis'] != 'length'
                or projected['name'] != 'Length' or projected.get('claimStatus') != 'MISSING'
                or projected.get('reviewRequired') is not True
                or 'explicit_overall_length; review=THREE_PRODUCT_DIMENSIONS_REQUIRED' not in projected.get('method', '')
                or raw['reasons'] != ['SOURCE_APPROVAL_REQUIRED']
                or any(raw.get(k) != spec.get(k) for k in ('axis', 'quantity', 'sourceUnit'))
                or any(projected.get(k) != source.get(k) for k in ('sourceUrl', 'sourceSha256', 'claimScope'))):
            return None
    # Keep source identities, including BOTH views of a recognized projection.
    ids = sorted(c['evidenceId'] for c in observations)
    fields = [i for i, field in enumerate(row.get('fields', []))
              if any(all(field.get(k) == sources[eid].get(k) for k in
                         ('name', 'value', 'sourceUrl', 'sourceSha256', 'excerpt', 'method', 'claimScope', 'claimStatus', 'reviewRequired'))
                     for eid in ids)]
    if len(fields) != len(observations):
        return None
    return {'bundleSha256': bundle['sha256'], 'evidenceIds': ids, 'positions': fields}


def _single_view(target, row, single):
    if not single or target.get('rowId') != row['rowId'] or target.get('kind') not in {'FIELD', 'SOURCE_FACT'}:
        return False
    position = target.get('position')
    if type(position) is not int or position not in single['positions']:
        return False
    field = row['fields'][position]
    if target.get('label') != field['name'] or target.get('value') != field['value']:
        return False
    if target['kind'] == 'SOURCE_FACT':
        return all(target.get('fact', {}).get(k) == field.get(k) for k in
                   ('name', 'value', 'sourceUrl', 'sourceSha256', 'excerpt', 'method', 'claimScope', 'claimStatus', 'reviewRequired'))
    return True


def _field_reason(report, row, field, single=None):
    raw = row.get('fields', [])
    if row.get('fallback') and not row.get('fallbackGate', {}).get('eligible'):
        return None  # A pending exact-PDF applicability decision is not absence.
    resolved = row.get('fallbackResolution', {})
    if any(item.get('name') == field and item.get('value') not in ('', None)
           for key in ('approvedClaims', 'approvedMeasurements') for item in resolved.get(key, [])):
        return None
    if any(item.get('name') == field and item.get('value') not in ('', None)
           and not (single and i in single['positions']) for i, item in enumerate(raw)):
        return None  # Even an unapproved or malformed candidate needs resolution.
    from product_mvp.fields.unit_of_measure import build_unit_of_measure_preview
    from product_mvp.fields.measurements.physical import build_measurement_preview
    dependencies = {field}
    if field == 'Unit of Measure':
        preview = build_unit_of_measure_preview(row)
        if preview['reason'] != 'SOLD_UNIT_SOURCE_REQUIRED' or preview['value'] is not None or preview['status'] == 'HOLD':
            return None
        dependencies.update(s['name'] for s in preview['sources'] if s.get('usable') is True and s.get('normalizedValue') or s.get('name') not in {'Name', 'Description'})
        reason = 'SOLD_UNIT_SOURCE_REQUIRED'
    elif field in DIMENSIONS | {'Weight'}:
        preview = build_measurement_preview(row)
        if preview['status'] == 'HOLD' or preview['values'][field] is not None:
            return None
        relevant = [candidate for candidate in preview['candidates'] if (
            candidate.get('axis') == 'weight' if field == 'Weight' else
            candidate.get('axis') != 'weight' and candidate.get('objectKind') != 'COMPONENT_OR_INSTALLATION')]
        if (relevant and not single) or preview.get('conflicts') or preview.get('blockingIssues'):
            return None
        dependencies.update({'Specification', 'Weight'} if field == 'Weight' else {'Specification', *DIMENSIONS})
        reason = 'SINGLE_DIMENSION_INSUFFICIENT' if single else 'PHYSICAL_INPUT_OR_APPLICABILITY_REVIEW'
    else:
        route = row['emptySourceRoute']
        captures = [j for j in route['jobs'] if j.get('stage') == 'SOURCE_CAPTURE']
        assets = row.get('assets', [])
        if not route.get('fields', {}).get(field, {}).get('eligible') or len(captures) != 1:
            return None
        capture = captures[0]; output = capture.get('output') or {}
        if any(m.get('kind') == ('DOCUMENT' if field == 'Datasheets' else 'IMAGE') for m in output.get('offHostMedia', [])):
            return None  # The page offers such files on another site; that is not absence.
        if field in (output.get('pageFiles') or {}).get('unexplained', ()):
            return None  # The page shows such files and the item got none: only a person may leave it empty (ADR 0069).
        accounted = route.get('mediaInventory')
        if accounted is not None and accounted.get(field) is not True:
            return None
        if accounted is None and (row.get('assetIssues') or capture.get('status') != 'SUCCEEDED' or not re.fullmatch('[0-9a-f]{64}', str(output.get('bridgeMediaBindingSha256') or ''))
                or output.get('reasonCodes') != [] or any(type(output.get(k)) is not int or output[k] < 0
                    for k in ('candidateCount', 'capturedCount', 'invalidCount', 'skippedCount'))
                or output['candidateCount'] != output['capturedCount'] or output['capturedCount'] != len(assets)
                or output['invalidCount'] or output['skippedCount']):
            return None
        if any(a.get('validationStatus') != 'VALID' or not isinstance(a.get('mimeType'), str)
               or not (a['mimeType'].startswith('image/') or a['mimeType'] == 'application/pdf') for a in assets):
            return None
        if any(a['mimeType'] == 'application/pdf' if field == 'Datasheets' else a['mimeType'].startswith('image/') for a in assets):
            return None  # Relevant pending/approved assets take priority.
        # A complete typed inventory proves only target-kind absence. Missing or
        # rejected bytes require separately demonstrated closure, never this case.
        reason = 'NO_RETAINED_MEDIA_BYTES'
    for key, target in report.get('reviewTargets', {}).items():
        if target.get('rowId') not in (None, row['rowId']):
            continue
        event = report.get('currentDecisions', {}).get(key, {})
        if field == 'Unit of Measure' and target.get('kind') == 'CORRECTION' and target.get('label') in {'Name', 'Description'}:
            return None  # A replacement title can change canonical sale-form inputs.
        global_target = target.get('kind') in {'RUN', 'ROW', 'IDENTITY'}
        dependency = target.get('label') in dependencies
        if field in DIMENSIONS | {'Weight'} and target.get('label') == 'Specification':
            dependency = _physical_dependency(target, field)
        whole_field_veto = target.get('kind') == 'FIELD' and target.get('label') == 'Specification' and field in DIMENSIONS | {'Weight'}
        if (global_target or dependency or whole_field_veto) and event.get('action') in {'STOP', 'REJECT', 'CORRECT', 'FAMILY_ONLY'}:
            return None
        if (target.get('rowId') == row['rowId'] and dependency and not _single_view(target, row, single)
                and target.get('kind') in {'CORRECTION', 'SOURCE_FACT', 'PDF_CELL', 'PDF_SOURCE'}):
            return None  # Includes pending, rejected and approved replacement candidates.
    return reason


def photo_search_evidence(report, row):
    """Return the server-derived closure only for a clean photo/document search."""
    route = row.get('emptySourceRoute') or {}
    evidence = route.get('routeEvidenceSha256')
    if (route.get('policyVersion') != VERSION or route.get('sourceSha256') != row.get('sourceSha256')
            or not re.fullmatch('[0-9a-f]{64}', str(evidence or ''))
            or row.get('assetIssues') or row.get('fallback')):
        return None
    if all(route.get('fields', {}).get(field, {}).get('notices') == []
           and _field_reason(report, row, field) == 'NO_RETAINED_MEDIA_BYTES'
           for field in ('Image', 'Datasheets')):
        return evidence
    return None


def choices(report, row, policies):
    from product_mvp.inputs.cell_scope import allows, row_scope
    if not row.get('emptySourceRoute') or report.get('automaticContextCurrent') is not True:
        return []
    if row.get('rowNotFound', {}).get('valid') or row.get('rowLeaveEmpty', {}).get('valid'):
        return []
    identity = any(t.get('rowId') == row['rowId'] and t.get('kind') == 'IDENTITY'
        and t.get('canApprove') and report.get('currentDecisions', {}).get(key, {}).get('action') == 'APPROVE'
        and report['currentDecisions'][key].get('revisionSha256') == t.get('revisionSha256', report['reviewRevision'])
        for key, t in report.get('reviewTargets', {}).items())
    if not identity:
        return []
    result = []
    single = _single_dimension(row)
    for field in sorted(FIELDS):
        policy = policies.get(field, {})
        selected = [c for c in report.get('inputColumns', []) if c.get('fieldName') == field]
        if (not policy or policy.get('automation') in {'M', 'PRESERVE'} or policy.get('immutableInput')
                or not allows(row_scope(row), field) or len(selected) != 1
                or selected[0].get('selection') != 'yes' or selected[0].get('canPropose') is not True
                or selected[0].get('immutable')):
            continue
        scoped = row['emptySourceRoute'].get('fields', {}).get(field)
        if not scoped or scoped.get('eligible') is not True:
            continue
        reason = _field_reason(report, row, field, single if field in DIMENSIONS else None)
        if reason:
            result.append({'rowId': row['rowId'], 'field': field, 'kind': KIND, 'reasonCode': reason,
                'policyVersion': VERSION, 'policySha256': policy_sha256(policies, field, row),
                'routeEvidenceSha256': digest({'route': row['emptySourceRoute']['routeEvidenceSha256'],
                    'field': scoped['routeEvidenceSha256']}), 'notices': _notices(row, field, scoped)})
    trio = [c for c in result if c['reasonCode'] == 'SINGLE_DIMENSION_INSUFFICIENT']
    if trio:
        if {c['field'] for c in trio} != DIMENSIONS:
            result = [c for c in result if c not in trio]
        else:
            group = digest({'version': VERSION, 'rowId': row['rowId'], 'observation': single,
                'members': trio, 'scope': row_scope(row), 'sourceBinding': binding(report),
                'reviewRevision': report['reviewRevision']})
            for c in trio:
                c['dimensionGroupSha256'] = group
                c['notices'].append({'noticeCode': 'SINGLE_DIMENSION_RETAINED_IN_SPECIFICATION'})
    return result


def _notices(row, field, scoped):
    notices = deepcopy(scoped['notices'])
    if field == 'Unit of Measure':
        from product_mvp.fields.unit_of_measure import build_unit_of_measure_preview
        rejected = sorted(s['evidenceId'] for s in build_unit_of_measure_preview(row)['sources']
            if s.get('usable') is False and s.get('inferenceMethod') == 'INFERRED_SINGLE_PRODUCT')
        if rejected:
            notices.append({'noticeCode': 'REJECTED_SINGLE_PRODUCT_INFERENCE', 'rejectedInferenceCount': len(rejected)})
    return notices


def frozen_choices(report, supplied):
    explicit = {(c.get('rowId'), c.get('field')) for c in supplied}
    if any(c.get('kind') == KIND for c in supplied):
        raise ValueError('Empty-source choices are server-projected, not client proof')
    projected = [choice for row in report['rows'] for choice in choices(report, row, report.get('automaticFieldPolicies', {}))
                 if (choice['rowId'], choice['field']) not in explicit
                 and not (choice['reasonCode'] == 'SINGLE_DIMENSION_INSUFFICIENT'
                          and any((choice['rowId'], field) in explicit for field in DIMENSIONS))]
    return [*deepcopy(supplied), *projected]


def _validate_dimension_group(row, choice, expected, siblings, final_fields):
    if choice['reasonCode'] != 'SINGLE_DIMENSION_INSUFFICIENT':
        return
    members = [c for c in siblings or [] if c.get('rowId') == row['rowId'] and c.get('field') in DIMENSIONS]
    trio = [c for c in expected if c['reasonCode'] == 'SINGLE_DIMENSION_INSUFFICIENT']
    if len(members) != 3 or len(trio) != 3 or any(c not in trio for c in members) or {c['field'] for c in members} != DIMENSIONS:
        raise ValueError('EMPTY_SOURCE_DIMENSION_GROUP_REQUIRED')
    if final_fields is not None:
        fields = [f for f in final_fields if f.get('name') in DIMENSIONS]
        if (len(fields) != 3 or {f['name'] for f in fields} != DIMENSIONS
                or any(f.get('value') != '' or f.get('emptySource') is not True
                       or f.get('finalEligible') is not True
                       or f.get('finalProof', {}).get('dimensionGroupSha256') != choice['dimensionGroupSha256']
                       or f.get('finalProof', {}).get('exception') != {'kind': KIND, 'reasonCode': choice['reasonCode']}
                       for f in fields)):
            raise ValueError('EMPTY_SOURCE_DIMENSION_GROUP_REQUIRED')


def proof(report, row, choice, policies, final_id, *, siblings=None, final_fields=None):
    from product_mvp.fields.text.policy import VERSION as TEXT_POLICY_VERSION
    expected = choices(report, row, policies)
    if choice not in expected:
        raise ValueError('EMPTY_SOURCE_PROOF_STALE_OR_UNAVAILABLE')
    _validate_dimension_group(row, choice, expected, siblings, final_fields)
    return {**({'dimensionGroupSha256': choice['dimensionGroupSha256']} if choice['reasonCode'] == 'SINGLE_DIMENSION_INSUFFICIENT' else {}),
        'method': KIND, 'exception': {'kind': KIND, 'reasonCode': choice['reasonCode']},
        'policyVersion': VERSION, 'sourceBinding': binding(report), 'contextSha256': report['context']['sha256'],
        'policySha256': policy_sha256(policies, choice['field'], row), 'routeEvidenceSha256': choice['routeEvidenceSha256'],
        'sourceSha256': row['sourceSha256'], 'finalRunId': final_id, 'textPolicyVersion': TEXT_POLICY_VERSION,
        'notices': deepcopy(choice.get('notices', []))}


def summary(items):
    from collections import Counter
    return {'total': len(items), 'byField': dict(Counter(c['field'] for c in items)),
            'byReason': dict(Counter(c['reasonCode'] for c in items)), 'cells': items}


def project(report, authority):
    items = []
    for row in report['rows']:
        row.pop('emptySourceRoute', None)
        row.pop('emptySourceFields', None)
        route = route_projection(report, row, authority.get(row['rowId']))
        if route:
            row['emptySourceRoute'] = route
            row['emptySourceFields'] = choices(report, row, report.get('automaticFieldPolicies', {}))
            items.extend(row['emptySourceFields'])
    report['emptySourceSummary'] = summary(items)
