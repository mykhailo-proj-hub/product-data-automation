"""V02: offline, evidence-bound variant facts. No grouping or writable values.

Consumes the existing runtime report/SourceDocument boundary and emits atomic
claims using the existing ledger IDs. The bounded Merrill producer re-reads
unmerged SKU-owned JSON nodes: conflicting duplicate records cannot disappear.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict
from decimal import Decimal

from product_mvp.adapter_contract import (
    ClaimScope, ClaimStatus, ExtractionResult, ExtractionStatus, FieldEvidence,
    ProductCandidate, Provenance, SourceDocument, part_numbers_match,
)
from product_mvp.evidence.claims import atomic_claims
from product_mvp.fields.unit_of_measure import build_unit_of_measure_preview
from product_mvp.fields.variants.policy import AttributeColumnMapping, column_identity
from product_mvp.fields.variants.source import verify_document

VERSION = "VARIANT_FACTS_V6"
PROFILE = "MERRILL_EXACT_OPTIONS_METADATA_V6"
PARAMETERS = {'Bury depth': 'bury_depth', 'Overall length': 'overall_length',
              'Riser pipe': 'riser_pipe', 'Hydrant type': 'hydrant_type'}
METADATA = {'Brand Name': 'manufacturer', 'Variant family': 'family',
            'Product construction': 'construction', 'Included items': 'completeness',
            'Variant dependency': 'dependencies'}
LENGTH_UNITS = {'in': Decimal('25.4'), 'ft': Decimal('304.8'), 'mm': Decimal('1'), 'cm': Decimal('10')}
FACT_FORMATS = {'bury_depth': ('ft', 'NUMBER'), 'overall_length': ('in', 'NUMBER'),
                'riser_pipe': ('unitless', 'TEXT'), 'hydrant_type': ('unitless', 'TEXT')}


def _semantic(parameter):
    key = ' '.join(str(parameter).split()).casefold()
    return {**{k.casefold(): v for k, v in PARAMETERS.items()},
            **{k.casefold(): v for k, v in METADATA.items()}}.get(key)


def _technical_semantic(field_name, parameter):
    """Keep the rest of the technical inventory; unknown is not equal/absent.

    Opaque claims cannot select an axis until mapped by a supported producer,
    but they must still block a group when unresolved. Presentation/identity
    fields are not physical differences; canonical sale unit is checked apart.
    """
    known = _semantic(parameter)
    if known:
        return known
    key = ' '.join(str(parameter).split()).casefold()
    if key in {'unit of measure', 'uom', 'sold as', 'product mass sold unit'}:
        return None
    if field_name in {'Name', 'Description', 'Keywords', 'Category', 'Google Product Category',
                      'Image', 'Images', 'Datasheets', 'Manuf Link', 'Brand', 'Part #',
                      'Accessories', 'Variants', 'Attributes'} or str(field_name).startswith('Attr:'):
        return None
    return 'unmapped:' + key if key else 'unmapped:unknown_parameter'


def _usable_metadata(name, value):
    text = ' '.join(value.split())
    if (len(text) < 3 or text.endswith(('...', '…'))
            or re.search(r'(?i)\b(contact us|see (?:website|details|description)|unknown|tbd|not specified|to be determined)\b', text)
            or re.search(r'(?i)\b(warning|caution|disclaimer|notice|not|incomplete|partial)\b', text)
            or text.casefold() in {'n/a', 'none', 'na', '-', 'not available'}):
        return False
    # A list of examples/optional items is not proof of identical complete sale contents.
    if name == 'Included items' and (re.search(
            r'(?i)\b(?:may|optional|examples?|such as|use only|etc(?:etera)?|et cetera|'
            r'and (?:more|others|so on|so forth)|among others|including|'
            r'other items|other parts|additional items|additional parts)\b|'
            r'[&+]\s*(?:more|others)\b|\be\s*\.\s*g\s*\.|\.{3}|…', text)
            or not re.fullmatch(r'(?i)(?:.+\s+only\.?|(?:complete|full) (?:scope of delivery|list|contents)\s*:\s*\S.+)', text)):
        return False
    return True


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                    separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def _family_identifier(record):
    """Presence, not truthiness: malformed primary IDs never use a fallback.

    Shared by exact isVariantOf and parent hasVariant paths. The two ID kinds
    need not be equal; @id is considered only when productGroupID is absent.
    """
    return record['productGroupID'] if 'productGroupID' in record else record.get('@id')


def _parent_family_claims(document, part_number, parents, exact_nodes):
    """Bind only explicit direct membership, never inherit family prose.

    Unsupported membership shapes survive as unresolved evidence. Two valid
    parents remain two observations, so the canonical decision detects conflict.
    A parent ID by itself is not proof that the target belongs to that parent.
    """
    claims = []
    if not exact_nodes:
        return claims
    for parent, parent_path in parents:
        raw_members = parent.get('hasVariant')
        if 'hasVariant' not in parent:
            continue  # Exact-node isVariantOf metadata is handled separately.
        if isinstance(raw_members, dict):
            members = [(raw_members, parent_path + '.hasVariant')]
        elif isinstance(raw_members, list):
            members = [(member, parent_path + f'.hasVariant[{index}]')
                       for index, member in enumerate(raw_members)]
        else:
            members = [(raw_members, parent_path + '.hasVariant')]
        matching = [(member, path) for member, path in members if isinstance(member, dict)
                    and isinstance(member.get('sku'), str) and member['sku'].strip()
                    and part_numbers_match(member['sku'], part_number)]
        malformed = [(member, path) for member, path in members
                     if (not isinstance(member, dict) or member.get('@type') != 'Product'
                         or not isinstance(member.get('sku'), str) or not member['sku'].strip())
                     and not (isinstance(member, dict) and isinstance(member.get('sku'), str)
                              and member['sku'].strip() and not part_numbers_match(member['sku'], part_number))]
        if not matching and not malformed:
            continue  # A well-formed unrelated group does not bind this SKU.
        family_id = _family_identifier(parent)
        stable_id = isinstance(family_id, str) and _usable_metadata('Variant family', family_id)
        observations = [(member, path, member.get('@type') == 'Product' and stable_id)
                        for member, path in matching]
        # Do not let a valid member hide malformed siblings or unsupported refs.
        observations += [(member, path, False) for member, path in malformed
                         if not any(path == matching_path for _, matching_path in matching)]
        for member, member_path, supported in observations:
            exact_member = isinstance(member, dict) and isinstance(member.get('sku'), str) and bool(
                member['sku'].strip()) and part_numbers_match(member['sku'], part_number)
            excerpt = json.dumps({'parentLocator': parent_path,
                'parent': {key: parent[key] for key in ('@type', 'productGroupID', '@id') if key in parent},
                'memberLocator': member_path, 'member': member}, ensure_ascii=False)
            # Unbound/malformed IDs are raw diagnostics, not competing family facts.
            value = family_id.strip() if stable_id and exact_member else {
                'unresolvedParentMembership': {'parent': family_id, 'member': member}}
            proof = Provenance(document.final_url, excerpt, PROFILE + ':' + member_path,
                               document.fetched_at, document.sha256)
            evidence = FieldEvidence('Variant family', value, 'Variant family', proof,
                ClaimStatus.SUPPORTED_CURRENT if supported else ClaimStatus.MISSING,
                ClaimScope.EXACT_VARIANT, not supported,
                None if supported else 'UNRESOLVED_PARENT_MEMBERSHIP')
            identity_node, identity_path = (member, member_path) if exact_member else exact_nodes[0]
            identity = ProductCandidate(part_number, identity_node['sku'], document.final_url, '', 0,
                Provenance(document.final_url, json.dumps({'sku': identity_node['sku']}, ensure_ascii=False),
                           PROFILE + ':' + identity_path + '.sku', document.fetched_at, document.sha256))
            extraction = ExtractionResult(ExtractionStatus.EXACT, part_number, document.final_url,
                identity, (evidence,), (), 'OFFLINE_EXACT_PARENT_MEMBERSHIP', document)
            claims.extend(asdict(claim) for claim in atomic_claims(extraction))
    return claims


def merrill_option_claims(document, part_number):
    """Produce exact SKU facts and explicit parent membership, never parent prose."""
    from product_mvp.adapters.merrill import _page_from_document, _json_values
    from product_mvp.adapters.merrill_scoped import variant_pairs
    verify_document(document)
    if 'html' not in document.content_type.lower():
        return (), ()
    page = _page_from_document(document)
    nodes, parents = [], []

    def walk(value, path):
        if isinstance(value, dict):
            if value.get('@type') == 'ProductGroup':
                parents.append((value, path))
            sku = value.get('sku')
            if isinstance(sku, str) and sku.strip() and part_numbers_match(sku, part_number):
                nodes.append((value, path))
            for key, child in value.items():
                if isinstance(child, (dict, list)):
                    walk(child, path + '[' + json.dumps(key) + ']')
        elif isinstance(value, list):
            for index, child in enumerate(value):
                walk(child, path + f'[{index}]')

    for index, (_, script) in enumerate(page.scripts):
        for root_index, root in enumerate(_json_values(script)):
            walk(root, f'script[{index}].json[{root_index}]')
    claims, identities = [], []
    for data, locator in nodes:
        identity_proof = Provenance(document.final_url, json.dumps({'sku': data['sku']}, ensure_ascii=False),
                                    PROFILE + ':' + locator + '.sku', document.fetched_at, document.sha256)
        identity = ProductCandidate(part_number, data['sku'], document.final_url, '', 0, identity_proof)
        identities.append({'partNumber': data['sku'], 'variantId': data.get('id'),
                           'sourceUrl': document.final_url, 'sourceSha256': document.sha256,
                           'locator': locator + '.sku', 'excerpt': identity_proof.excerpt})
        evidence = []

        def unresolved(parameter, value, key, reason):
            # A present but unsupported input must survive as evidence. It is
            # not a missing observation and cannot silently prove equivalence.
            evidence.append(FieldEvidence('Specification', {'parameter': parameter, 'value': value}, parameter,
                Provenance(document.final_url, json.dumps({'sku': data['sku'], key: value}, ensure_ascii=False),
                           PROFILE + ':' + locator + '.' + key, document.fetched_at, document.sha256),
                ClaimStatus.MISSING, ClaimScope.EXACT_VARIANT, True, reason))

        pairs = variant_pairs(data)
        consumed_options = {key for _, _, key in pairs}
        for key in ('option1', 'option2', 'option3'):
            value = data.get(key)
            if (key not in consumed_options and value is not None
                    and not (isinstance(value, str) and not value.strip())):
                unresolved('Unrecognized variant ' + key, value, key, 'UNRECOGNIZED_VARIANT_OPTION')
        for parameter, value, key in pairs:
            evidence.append(FieldEvidence('Specification', {'parameter': parameter, 'value': value}, parameter,
                Provenance(document.final_url, json.dumps({'sku': data['sku'], key: data[key]}, ensure_ascii=False),
                           PROFILE + ':' + locator + '.' + key, document.fetched_at, document.sha256),
                ClaimStatus.SUPPORTED_CURRENT, ClaimScope.EXACT_VARIANT))
        raw_brand = data.get('brand')
        brand = raw_brand
        if isinstance(brand, dict):
            brand = brand.get('name')
        if isinstance(brand, str) and brand.strip():
            evidence.append(FieldEvidence('Brand Name', brand, 'brand',
                Provenance(document.final_url, json.dumps({'sku': data['sku'], 'brand': data['brand']}, ensure_ascii=False),
                           PROFILE + ':' + locator + '.brand', document.fetched_at, document.sha256),
                ClaimStatus.SUPPORTED_CURRENT, ClaimScope.EXACT_VARIANT))
        elif 'brand' in data:
            unresolved('Brand Name', raw_brand, 'brand', 'INVALID_KNOWN_METADATA_SHAPE')
        # Exact-node structured metadata only. No inheritance from a family page,
        # title similarity, SKU suffix, or historical group labels.
        metadata = []
        family = data.get('isVariantOf')
        if isinstance(family, dict) and family.get('@type') == 'ProductGroup':
            # A present malformed productGroupID must not be hidden by a valid
            # fallback @id, nor by a second valid record for this exact SKU.
            family_id = _family_identifier(family)
            if isinstance(family_id, str) and family_id.strip():
                metadata.append(('Variant family', family_id, 'isVariantOf', family))
            else:
                unresolved('Variant family', family, 'isVariantOf', 'INVALID_KNOWN_METADATA_SHAPE')
        elif 'isVariantOf' in data:
            unresolved('Variant family', family, 'isVariantOf', 'INVALID_KNOWN_METADATA_SHAPE')
        properties = data.get('additionalProperty', [])
        if isinstance(properties, dict):
            properties = [('additionalProperty', properties)]
        elif isinstance(properties, list):
            properties = [(f'additionalProperty[{index}]', prop) for index, prop in enumerate(properties)]
        else:
            unresolved('Malformed additionalProperty', properties, 'additionalProperty', 'INVALID_PROPERTY_SHAPE')
            properties = []
        for key, prop in properties:
            if (not isinstance(prop, dict) or prop.get('@type') != 'PropertyValue'
                    or not isinstance(prop.get('name'), str) or not prop['name'].strip()):
                unresolved('Malformed additionalProperty', prop, key, 'INVALID_PROPERTY_SHAPE')
                continue
            if prop['name'] in {'Product construction', 'Included items'}:
                value = prop.get('value')
                if isinstance(value, str) and value.strip():
                    metadata.append((prop['name'], value, key, prop))
                else:
                    unresolved('Malformed ' + prop['name'], prop, key, 'INVALID_METADATA_VALUE')
            else:
                # Keep singleton and list technical properties identically.
                evidence.append(FieldEvidence('Specification', {'parameter': prop['name'], 'value': prop.get('value')}, prop['name'],
                    Provenance(document.final_url, json.dumps({'sku': data['sku'], 'additionalProperty': prop}, ensure_ascii=False),
                               PROFILE + ':' + locator + '.' + key, document.fetched_at, document.sha256),
                    ClaimStatus.MISSING, ClaimScope.EXACT_VARIANT, True, 'UNRESOLVED_VARIANT_TECHNICAL_SEMANTICS'))
        for key in ('weight', 'grams', 'material', 'width', 'height', 'length', 'voltage', 'capacity'):
            if key in data and data[key] is not None:
                from product_mvp.adapters.merrill import _shopify_variant_weight_pounds
                encoding = (':shopify_variant_grams' if key in ('weight', 'grams')
                            and _shopify_variant_weight_pounds(data) is not None else '')
                evidence.append(FieldEvidence('Specification', {'parameter': key, 'value': data[key]}, key,
                    Provenance(document.final_url, json.dumps({'sku': data['sku'], key: data[key]}, ensure_ascii=False),
                               PROFILE + ':' + locator + '.' + key + encoding, document.fetched_at, document.sha256),
                    ClaimStatus.MISSING, ClaimScope.EXACT_VARIANT, True, 'UNRESOLVED_VARIANT_TECHNICAL_SEMANTICS'))
        for name, value, key, raw in metadata:
            valid = _usable_metadata(name, value)
            evidence.append(FieldEvidence(name, value, name,
                Provenance(document.final_url, json.dumps({'sku': data['sku'], key: raw}, ensure_ascii=False),
                           PROFILE + ':' + locator + '.' + key, document.fetched_at, document.sha256),
                ClaimStatus.SUPPORTED_CURRENT if valid else ClaimStatus.MISSING, ClaimScope.EXACT_VARIANT,
                not valid, None if valid else 'VARIANT_METADATA_INCOMPLETE'))
        result = ExtractionResult(ExtractionStatus.EXACT, part_number, document.final_url,
                                  identity, tuple(evidence), (), 'OFFLINE_EXACT_OPTION_REPLAY', document)
        claims.extend(asdict(claim) for claim in atomic_claims(result))
    claims.extend(_parent_family_claims(document, part_number, parents, nodes))
    return tuple(claims), tuple(identities)


def _normalized(value, semantic, unit, value_format):
    if value_format == 'TEXT':
        return str(value) if unit == 'unitless' and isinstance(value, str) and value.strip() else None
    # Dimensions are keyed by their meaning, never by a coincidental unit match.
    if semantic == 'weight' and unit == 'lb':
        match = re.fullmatch(r'([0-9]+(?:\.[0-9]+)?)\s*lb', str(value).strip())
        return format(Decimal(match[1]).normalize(), 'f') if match and Decimal(match[1]) > 0 else None
    if semantic not in {'bury_depth', 'overall_length', 'manufacturer_width'} or unit not in LENGTH_UNITS:
        return None
    match = re.fullmatch(r'([0-9]+(?:\.[0-9]+)?)\s*(in|ft|mm|cm)', str(value).strip())
    if not match or Decimal(match[1]) <= 0:
        return None
    number = Decimal(match[1]) * LENGTH_UNITS[match[2]] / LENGTH_UNITS[unit]
    return format(number.normalize(), 'f')


def _decision(observations):
    eligible = [o for o in observations if o.get('eligible')]
    # All exact candidate values participate, not just an approved subset.
    values = {digest(o['normalizedValue']) for o in observations
              if o.get('claimScope') == 'EXACT_VARIANT' and o.get('normalizedValue') is not None}
    conflict = any(o.get('claimStatus') == 'CONFLICT' for o in observations) or len(values) > 1
    unresolved = any(not o.get('eligible') for o in observations)
    value = eligible[0]['normalizedValue'] if eligible and not (conflict or unresolved) else None
    return {'status': 'HOLD' if conflict else 'SUPPORTED' if value is not None else 'REVIEW' if observations else 'MISSING',
            'value': value, 'evidenceIds': [o['evidenceId'] for o in observations],
            'observations': observations}


def build_variant_facts(report, row_id, *, mappings, documents):
    """Read-only diagnostic projection; mappings are NOT project authorizations.

    Runtime integration will supply the V01 approved mapping in V04. V02 cannot
    grant FILL, READY or group membership, even when a fact is supported.
    """
    if report.get('runtimeInputOnly') is not True or report.get('benchmarkRead') is not False:
        raise ValueError('Only runtime-input reports; no historical/blind labels')
    if any(not report.get(k) for k in ('projectId', 'runId', 'inputSnapshotId')):
        raise ValueError('Complete run/snapshot scope required')
    rows = [r for r in report.get('rows', []) if r.get('rowId') == row_id]
    if len(rows) != 1:
        raise ValueError('Unique row identity required')
    row = rows[0]
    part = row.get('partNumber')
    if not isinstance(part, str) or not part.strip() or type(row.get('sourceRow')) is not int or row['sourceRow'] < 1:
        raise ValueError('Exact textual Part # and positive sourceRow required')
    documents = tuple(documents)
    mappings = [AttributeColumnMapping.model_validate(m.model_dump(by_alias=True)) for m in mappings]
    if len({m.column_index for m in mappings}) != len(mappings):
        raise ValueError('Duplicate attribute target position')
    columns = report.get('inputColumns', [])
    for mapping in mappings:
        matches = [c for c in columns if c.get('columnIndex') == mapping.column_index]
        if len(matches) != 1 or matches[0].get('rawHeader', matches[0].get('fieldName')) != mapping.raw_header:
            raise ValueError('Attribute target missing or changed in input schema')
    from product_mvp.fields.variants.pdf import merrill_pdf_variant_evidence
    claims, identities, verified, pdf_tables = [], [], {}, []
    for document in documents:
        verify_document(document)
        verified[(document.sha256, document.final_url)] = document
        produced, found = merrill_option_claims(document, part)
        claims.extend(produced)
        identities.extend(found)
        if 'pdf' in document.content_type.lower():
            pdf_result = merrill_pdf_variant_evidence(document, part)
            claims.extend(pdf_result['claims'])
            if pdf_result.get('table') is not None:
                pdf_tables.append(pdf_result['table'])

    def semantic_for(field_name, parameter):
        key = ' '.join(str(parameter).split()).casefold()
        if pdf_tables and key in {'weight', 'weight (lbs)', 'grams', 'manufacturer width', 'width'}:
            return 'weight' if key in {'weight', 'weight (lbs)', 'grams'} else 'manufacturer_width'
        return _technical_semantic(field_name, parameter)
    input_ids = {str(i['variantId']) for i in identities if i.get('variantId') is not None}
    identity_ok = bool(identities) and row.get('identityStatus') == 'EXACT' and len(input_ids) <= 1
    issues = []
    if not identity_ok:
        issues.append('EXACT_IDENTITY_NOT_VERIFIED' if len(input_ids) <= 1 else 'MULTIPLE_VARIANT_IDS_FOR_SKU')
    # Existing report observations are retained alongside re-parsed claims.
    observations = []
    for field in row.get('fields', []):
        value = field.get('value')
        parameter = value.get('parameter') if field.get('name') == 'Specification' and isinstance(value, dict) else field.get('name')
        raw = value.get('value') if field.get('name') == 'Specification' and isinstance(value, dict) else value
        semantic = semantic_for(field.get('name'), parameter)
        if semantic is None:
            continue
        proof_ok = ((field.get('sourceSha256'), field.get('sourceUrl')) in verified
                    and bool(field.get('excerpt')) and bool(field.get('method')))
        # Option values require fresh bounded extraction corroboration, not a status flag alone.
        corroborated = any(c['field'] == field.get('name') and c['value'] == value
                           and c['source_sha256'] == field.get('sourceSha256')
                           and c['source_url'] == field.get('sourceUrl') for c in claims)
        eligible = (proof_ok and corroborated and identity_ok and field.get('claimScope') == 'EXACT_VARIANT'
                    and field.get('claimStatus') == 'SUPPORTED_CURRENT' and field.get('reviewRequired') is False)
        observations.append({'evidenceId': str(field.get('evidenceId') or digest(field)), 'semanticKey': semantic,
            'rawValue': raw, 'claimScope': field.get('claimScope'), 'claimStatus': field.get('claimStatus'),
            'eligible': eligible, 'sourceUrl': field.get('sourceUrl'), 'sourceSha256': field.get('sourceSha256'),
            'excerpt': field.get('excerpt'), 'locator': field.get('method'), 'origin': 'RUNTIME_REPORT',
            'capturedAt': verified[(field.get('sourceSha256'), field.get('sourceUrl'))].fetched_at if proof_ok else None})
    for claim in claims:
        val = claim['value']
        parameter = val.get('parameter') if claim['field'] == 'Specification' and isinstance(val, dict) else claim['field']
        semantic = semantic_for(claim['field'], parameter)
        if semantic is None:
            continue
        observations.append({'evidenceId': claim['claim_id'], 'semanticKey': semantic,
            'rawValue': val.get('value') if claim['field'] == 'Specification' and isinstance(val, dict) else val, 'claimScope': claim['claim_scope'],
            'claimStatus': claim['claim_status'], 'eligible': identity_ok and claim['claim_status'] == 'SUPPORTED_CURRENT',
            'sourceUrl': claim['source_url'], 'sourceSha256': claim['source_sha256'],
            'excerpt': claim['excerpt'], 'locator': claim['method'], 'origin': PROFILE,
            'reviewReason': claim['review_reason'],
            'capturedAt': verified[(claim['source_sha256'], claim['source_url'])].fetched_at})
    # The PDF table supplies explicit units. Raw Shopify grams are retained and
    # corroborated only at their native half-gram quantization; never read the
    # theme's display weight_unit as the encoding of its numeric weight field.
    formats = dict(FACT_FORMATS)
    if pdf_tables:
        formats.update(weight=('lb', 'NUMBER'), manufacturer_width=('in', 'NUMBER'))
        pdf_shas = {t['sourceSha256'] for t in pdf_tables}
        for o in observations:
            semantic = o['semanticKey']
            if (semantic not in formats or o.get('claimScope') != 'EXACT_VARIANT'
                    or o['claimStatus'] == 'CONFLICT'):
                continue
            unit, value_format = formats[semantic]
            original = o['rawValue']
            if semantic == 'weight' and o['origin'] == PROFILE and o['locator'].endswith(':shopify_variant_grams'):
                if not isinstance(original, (int, float)) or isinstance(original, bool) or original <= 0:
                    continue
                grams = Decimal(str(original))
                candidates = {str(row['weight']['value']) for t in pdf_tables for row in t['rows']
                              if part_numbers_match(row['partNumber'], part)}
                agreeing = [v for v in candidates if abs(Decimal(v) * Decimal('453.59237') - grams) <= Decimal('0.5')]
                o.update(originalRawValue=original, originalClaimStatus=o['claimStatus'],
                         normalizationRule='SHOPIFY_GRAM_PRECISION_TABLE_V1',
                         corroboratingTableHashes=sorted(pdf_shas))
                if len(agreeing) == 1 and len(candidates) == 1:
                    o.update(rawValue=agreeing[0] + ' lb', claimStatus=ClaimStatus.SUPPORTED_CURRENT,
                             eligible=identity_ok)
                else:
                    # Known gram encoding disagrees with exact table: do not
                    # hide that observation or round it into an apparent match.
                    o.update(rawValue=format(grams / Decimal('453.59237'), 'f') + ' lb',
                             claimStatus=ClaimStatus.CONFLICT, eligible=False)
            elif o['origin'] == 'RUNTIME_REPORT' and o['sourceSha256'] in pdf_shas:
                # Reparse, don't trust an old report's status or its unit label.
                # Corroboration requires an exact raw cell in the bounded table.
                for t in pdf_tables:
                    if t['sourceSha256'] != o['sourceSha256'] or t['sourceUrl'] != o['sourceUrl']:
                        continue
                    for row_value in t['rows']:
                        value = row_value.get(semantic)
                        if not value or not part_numbers_match(row_value['partNumber'], part):
                            continue
                        text = str(original).strip().replace('’', "'").replace('”', '"')
                        expected = str(value['value'])
                        if text in {expected, expected + ' ' + value['unit'],
                                    expected + ("'" if value['unit'] == 'ft' else '"' if value['unit'] == 'in' else '')}:
                            if o['claimStatus'] != 'CONFLICT':
                                o.update(originalRawValue=original, originalClaimStatus=o['claimStatus'],
                                    rawValue=expected + ' ' + value['unit'], eligible=identity_ok,
                                    claimStatus=ClaimStatus.SUPPORTED_CURRENT,
                                    normalizationRule='EXACT_PDF_TABLE_REPARSE_V1')
    facts = {}
    for semantic, (unit, value_format) in formats.items():
        selected = []
        for o in observations:
            if o['semanticKey'] == semantic:
                normalized = _normalized(o['rawValue'], semantic, unit, value_format)
                selected.append({**o, 'normalizedValue': normalized, 'eligible': o['eligible'] and normalized is not None})
        facts[semantic] = {'unit': unit, **_decision(selected)}
    # Never drop Weight, unknown Specification parameters, or other technical
    # inputs just because the narrow options profile cannot re-extract them.
    for semantic in sorted({o['semanticKey'] for o in observations if o['semanticKey'].startswith('unmapped:')}):
        selected = [{**o, 'normalizedValue': o['rawValue'], 'eligible': False}
                    for o in observations if o['semanticKey'] == semantic]
        decision = _decision(selected)
        # Raw unresolved representations can be 7 lb versus 3175 grams. Their
        # numeric inequality alone does not prove a conflict without unit/basis
        # normalization. Explicit source conflicts still remain HOLD.
        if not any(o.get('claimStatus') == 'CONFLICT' for o in selected):
            decision.update(status='REVIEW', value=None)
        facts[semantic] = {'unit': 'UNRESOLVED', **decision}
    attrs = []
    for mapping in mappings:
        selected = []
        for o in observations:
            if o['semanticKey'] != mapping.semantic_key:
                continue
            normalized = _normalized(o['rawValue'], mapping.semantic_key, mapping.unit, mapping.value_format)
            selected.append({**o, 'normalizedValue': normalized, 'eligible': o['eligible'] and normalized is not None})
        attrs.append({**mapping.model_dump(by_alias=True),
                      'columnId': column_identity(str(report['inputSnapshotId']), mapping.column_index, mapping.raw_header),
                      **_decision(selected)})
    # Malformed JSON remains an unresolved observation, not a second semantic
    # manufacturer/family value. Supported competing values still cause HOLD.
    metadata = {key: _decision([{**o, 'normalizedValue': None if (
                    o.get('origin') == PROFILE and o.get('reviewReason') == 'INVALID_KNOWN_METADATA_SHAPE')
                    or (key == 'family' and isinstance(o['rawValue'], dict)
                        and 'unresolvedParentMembership' in o['rawValue'])
                    else o['rawValue']} for o in observations if o['semanticKey'] == key])
                for key in METADATA.values()}
    uom = build_unit_of_measure_preview(row)
    uom_bound = identity_ok and bool(uom['inputEvidenceIds']) and all(
        (s.get('sourceSha256'), s.get('sourceUrl')) in verified and bool(s.get('method'))
        for s in uom['sources'] if s['evidenceId'] in uom['inputEvidenceIds'])
    # Preserve the canonical decision and its original fingerprint byte-for-byte.
    # Frozen-source eligibility is a separate gate, not a second UOM resolver.
    uom_binding = {'status': 'VERIFIED' if uom_bound else 'REVIEW',
                   'eligible': bool(uom_bound and uom['status'] == 'ACCEPTED' and uom['allSourcesApproved']),
                   'canonicalDecisionSha256': uom['sha256']}
    gaps = [key for key, value in metadata.items() if value['status'] != 'SUPPORTED']
    if not uom_binding['eligible']:
        gaps.append('unitOfMeasure')
    gaps += ['attribute:' + a['semanticKey'] for a in attrs if a['status'] != 'SUPPORTED']
    hold = row.get('status') == 'HOLD' or len(input_ids) > 1 or uom['status'] == 'HOLD' or any(
        d['status'] == 'HOLD' for d in [*attrs, *metadata.values(), *facts.values()])
    result = {'version': VERSION, 'profile': PROFILE, 'projectId': report['projectId'], 'runId': report['runId'],
        'snapshotId': report['inputSnapshotId'], 'rowId': row_id, 'sourceRow': row['sourceRow'], 'partNumber': part,
        'identity': {'status': 'EXACT' if identity_ok else 'HOLD' if len(input_ids) > 1 else 'REVIEW', 'sources': identities},
        'attributes': attrs, 'sourceFacts': facts, 'claims': metadata,
        'unitOfMeasure': uom, 'unitOfMeasureSourceBinding': uom_binding,
        'issues': issues, 'evidenceGaps': gaps, 'status': 'HOLD' if hold else 'REVIEW',
        'mappingAuthorization': 'DIAGNOSTIC_ONLY', 'groupingPerformed': False, 'readyForExport': False,
        'inputEvidenceSha256': digest(row), 'reportScopeSha256': digest({k: report.get(k) for k in (
            'projectId', 'runId', 'inputSnapshotId', 'context', 'inputColumns', 'runtimeInputOnly', 'benchmarkRead')}),
        'sourceCaptures': [{'url': d.final_url, 'sha256': d.sha256, 'capturedAt': d.fetched_at} for d in documents]}
    result['officialVariantTables'] = pdf_tables
    result['fingerprint'] = digest(result)
    return result
