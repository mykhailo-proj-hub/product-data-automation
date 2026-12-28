"""V03 pure, run-scoped group proposals. No DB, network, writes or acceptance.

V02 facts and positional mapping are inputs, not independently issued approvals.
V04 must rebuild these inputs from trusted current state before any runtime use.
"""
from itertools import combinations
import re
from urllib.parse import urlsplit

from product_mvp.adapter_contract import normalize_part_number, part_numbers_match
from product_mvp.fields.unit_of_measure import digest as uom_digest
from product_mvp.fields.variants.facts import VERSION as FACT_VERSION, PROFILE as FACT_PROFILE, digest, _normalized
from product_mvp.fields.variants.policy import VariantPolicy, column_identity
from product_mvp.fields.variants.pdf import PROFILE as PDF_PROFILE

VERSION = 'VARIANT_GROUPS_V2'
INVARIANTS = ('manufacturer', 'family', 'construction', 'completeness')
# The original automatic route requires supported, equal sale contents. The
# user's 2026-09-26 override also permits genuinely absent contents claims when
# exact manufacturer-group, construction and canonical sale-unit proofs agree.
# This is a grouping business rule, never an invented full-delivery source fact.
COMPLETENESS_BASELINE_RULE = 'SUPPORTED_EQUAL_CONTENTS_V1'
COMPLETENESS_BUSINESS_RULE = 'USER_APPROVED_2026_09_26_SAME_GROUP_CONSTRUCTION_UOM_V1'
TABLE_DEPENDENCY_RULE = 'USER_APPROVED_2026_09_26_BURY_DEPTH_TABLE_V1'


def _provenance(o, row):
    url = urlsplit(str(o.get('sourceUrl') or ''))
    return bool(url.scheme == 'https' and url.hostname and not url.username and not url.password
                and re.fullmatch('[0-9a-f]{64}', str(o.get('sourceSha256') or ''))
                and isinstance(o.get('excerpt'), str) and o['excerpt'].strip()
                and isinstance(o.get('locator'), str) and o['locator'].strip()
                and any(c.get('url') == o['sourceUrl'] and c.get('sha256') == o['sourceSha256']
                        for c in row.get('sourceCaptures', [])))


def _supported(decision, row):
    if (not isinstance(decision, dict) or decision.get('status') != 'SUPPORTED'
            or decision.get('value') is None or decision.get('value') == ''
            or not decision.get('observations')):
        return False
    observations = decision['observations']
    return (set(decision.get('evidenceIds', [])) == {o.get('evidenceId') for o in observations}
            and all(o.get('evidenceId') and o.get('eligible') is True
                    and o.get('claimStatus') == 'SUPPORTED_CURRENT' and o.get('claimScope') == 'EXACT_VARIANT'
                    and o.get('normalizedValue') == decision['value'] and _provenance(o, row)
                    for o in observations))


def _missing_contents(row):
    decision = row.get('claims', {}).get('completeness')
    return (isinstance(decision, dict) and decision.get('status') == 'MISSING'
            and decision.get('value') is None and decision.get('observations') == []
            and decision.get('evidenceIds') == [])


def _row_issues(row, policy, *, allow_missing_contents=False):
    issues = []
    decisions = [*row.get('claims', {}).values(), *row.get('sourceFacts', {}).values(), *row.get('attributes', [])]
    if row.get('status') == 'HOLD' or any(d.get('status') == 'HOLD' or any(
        o.get('claimStatus') == 'CONFLICT' for o in d.get('observations', [])) for d in decisions):
        issues.append(('HOLD', 'SOURCE_CONFLICT'))
    identity = row.get('identity', {})
    if (identity.get('status') != 'EXACT' or not identity.get('sources') or any(
        not part_numbers_match(str(o.get('partNumber') or ''), row['partNumber']) or not _provenance(o, row)
        for o in identity.get('sources', []))):
        issues.append(('HOLD' if identity.get('status') == 'HOLD' else 'REVIEW', 'EXACT_IDENTITY_REQUIRED'))
    for name in INVARIANTS:
        if name == 'completeness' and allow_missing_contents and _missing_contents(row):
            continue
        if not _supported(row.get('claims', {}).get(name), row):
            issues.append(('REVIEW', 'SUPPORTED_' + name.upper() + '_REQUIRED'))
    for name in ('manufacturer', 'family'):
        value = row.get('claims', {}).get(name, {}).get('value')
        if not isinstance(value, str) or not value.strip():
            issues.append(('REVIEW', 'SINGLE_' + name.upper() + '_REQUIRED'))
    uom, binding = row.get('unitOfMeasure', {}), row.get('unitOfMeasureSourceBinding', {})
    ids = uom.get('inputEvidenceIds', [])
    sources = {s.get('evidenceId'): s for s in uom.get('sources', [])}
    if uom.get('status') == 'HOLD':
        issues.append(('HOLD', 'UOM_CONFLICT'))
    elif (uom.get('status') != 'ACCEPTED' or uom.get('allSourcesApproved') is not True
          or not uom.get('value') or binding.get('eligible') is not True
          or binding.get('status') != 'VERIFIED' or binding.get('canonicalDecisionSha256') != uom.get('sha256')
          or uom.get('sha256') != uom_digest({k: v for k, v in uom.items() if k != 'sha256'})
          or not ids or any(i not in sources or not _provenance({**sources[i], 'locator': sources[i].get('method')}, row) for i in ids)):
        issues.append(('REVIEW', 'CANONICAL_UOM_PROOF_REQUIRED'))
    for key, fact in row.get('sourceFacts', {}).items():
        if not _supported(fact, row):
            issues.append(('REVIEW', 'UNRESOLVED_FACT:' + key))
    if not row.get('sourceFacts'):
        issues.append(('REVIEW', 'FACT_INVENTORY_REQUIRED'))
    expected = {m.column_index: m for m in policy.attributes}
    actual = row.get('attributes', [])
    if len(actual) != len(expected) or len({a.get('columnIndex') for a in actual}) != len(actual):
        issues.append(('REVIEW', 'ATTRIBUTE_MAPPING_MISMATCH'))
    for attr in actual:
        mapping = expected.get(attr.get('columnIndex'))
        if mapping is None or any(attr.get(k) != v for k, v in mapping.model_dump(by_alias=True).items()):
            issues.append(('REVIEW', 'ATTRIBUTE_MAPPING_MISMATCH'))
            continue
        if attr.get('columnId') != column_identity(str(row['snapshotId']), mapping.column_index, mapping.raw_header):
            issues.append(('HOLD', 'ATTRIBUTE_POSITION_ID_MISMATCH'))
        if not _supported(attr, row):
            issues.append(('REVIEW', 'ATTRIBUTE_FACT_REQUIRED:' + mapping.semantic_key))
        source = row.get('sourceFacts', {}).get(mapping.semantic_key, {})
        value = source.get('value')
        if source.get('unit') != mapping.unit:
            value = _normalized(f"{value} {source.get('unit')}", mapping.semantic_key, mapping.unit, mapping.value_format)
        if value is None or attr.get('value') is None:
            issues.append(('REVIEW', 'ATTRIBUTE_SOURCE_VALUE_UNRESOLVED:' + mapping.semantic_key))
        elif value != attr.get('value'):
            issues.append(('HOLD', 'ATTRIBUTE_SOURCE_VALUE_MISMATCH:' + mapping.semantic_key))
    if ',' in row['partNumber']:
        issues.append(('REVIEW', 'COMMA_IN_PART_NUMBER'))
    return issues


def _table_proofs(row):
    """Only exact values in the same official table can support this rule.

    The upstream producer reparses hashed PDF bytes. This boundary rechecks
    applicability/value/source bindings, not just a supplied `approved` flag.
    """
    output = {}
    for table in row.get('officialVariantTables', []):
        if (not isinstance(table, dict) or table.get('profile') != PDF_PROFILE
                or table.get('constructionSignature') != row['claims']['construction'].get('value')
                or table.get('constructionClaimId') not in row['claims']['construction'].get('evidenceIds', [])
                or not _provenance({**table, 'excerpt': str(table.get('headers')), 'locator': table.get('locator')}, row)):
            continue
        entries = table.get('rows')
        if not isinstance(entries, list) or any(not isinstance(v, dict) for v in entries):
            continue
        parts = [v.get('partNumber') for v in entries]
        if (any(not isinstance(p, str) or not p.strip() for p in parts)
                or len({normalize_part_number(p) for p in parts}) != len(parts)
                or table.get('partNumbers') != parts):
            continue
        exact = [v for v in entries if part_numbers_match(v['partNumber'], row['partNumber'])]
        if len(exact) != 1 or table.get('rowIndex') != exact[0].get('rowIndex'):
            continue
        valid = True
        for key, unit in (('bury_depth', 'ft'), ('overall_length', 'in'),
                          ('manufacturer_width', 'in'), ('weight', 'lb')):
            value, fact = exact[0].get(key), row['sourceFacts'].get(key, {})
            if (not isinstance(value, dict) or value.get('unit') != unit or fact.get('unit') != unit
                    or not _supported(fact, row)
                    or _normalized(str(value.get('value')) + ' ' + unit, key, unit, 'NUMBER') != fact.get('value')
                    or not any(o['sourceSha256'] == table['sourceSha256'] and o['sourceUrl'] == table['sourceUrl']
                               and o['locator'].startswith(PDF_PROFILE + ':') for o in fact['observations'])):
                valid = False
                break
        if valid:
            table_id = digest({k: table.get(k) for k in ('sourceSha256', 'page', 'tableIndex', 'headers',
                                                        'rows', 'constructionSignature', 'profile')})
            output[table_id] = table
    return output


def _dependent(row, key, selected, shared_tables=()):
    if shared_tables and key in {'weight', 'overall_length'} and 'bury_depth' in selected:
        return True  # Exact common-table bindings already checked for every member.
    proof = row.get('claims', {}).get('dependencies')
    if not _supported(proof, row) or not isinstance(proof['value'], dict):
        return False
    rules = proof['value'].get('rules', [])
    if not isinstance(rules, list):
        return False
    return any(isinstance(rule, dict) and rule.get('dependent') == key
               and isinstance(rule.get('axes'), list) and rule['axes']
               and all(isinstance(a, str) for a in rule['axes'])
               and set(rule['axes']) <= selected and key not in rule['axes']
               for rule in rules)


def _group(members, policy, cells, scope_fingerprint):
    result = {'memberRowIds': [r['rowId'] for r in members], 'partNumbers': [r['partNumber'] for r in members],
              'status': 'REVIEW', 'reason': None, 'patches': [], 'readyForExport': False}
    # Present, partial, malformed or conflicting observations are not absence.
    # A mixed absent/present group remains on the existing review path rather
    # than silently dropping the observed member's contents evidence.
    missing_contents = all(_missing_contents(r) for r in members)
    issues = [(r['rowId'], severity, reason) for r in members for severity, reason in
              _row_issues(r, policy, allow_missing_contents=missing_contents)]
    if issues:
        result.update(status='HOLD' if any(i[1] == 'HOLD' for i in issues) else 'REVIEW',
                      reason='MEMBER_EVIDENCE_UNRESOLVED', issues=issues)
        return result
    for name in INVARIANTS:
        if name == 'completeness' and missing_contents:
            continue
        if len({digest(r['claims'][name]['value']) for r in members}) != 1:
            result['reason'] = 'INVARIANT_DIFFERENCE:' + name
            return result
    if len({r['unitOfMeasure']['value'] for r in members}) != 1:
        result['reason'] = 'SALE_UNIT_DIFFERENCE'
        return result
    tables = {r['rowId']: _table_proofs(r) for r in members}
    shared_tables = set.intersection(*(set(t) for t in tables.values())) if tables else set()
    if len(members) == 1:
        result.update(status='NO_GROUP', reason='NO_PEERS_IN_COMPLETE_SCOPE')
        return result
    if missing_contents:
        result['completenessProof'] = {
            'method': 'USER_APPROVED_GROUPING_BUSINESS_RULE',
            'ruleVersion': COMPLETENESS_BUSINESS_RULE,
            'baselineRule': COMPLETENESS_BASELINE_RULE,
            'status': 'COMPATIBLE_FOR_GROUPING',
            'contentsClaimStatus': 'MISSING',
            'completeDeliveryListVerified': False,
            'memberProofs': {r['rowId']: {
                'invariants': {name: {'evidenceIds': r['claims'][name]['evidenceIds'],
                                      'decisionSha256': digest(r['claims'][name])}
                               for name in ('manufacturer', 'family', 'construction')},
                'canonicalUomSha256': r['unitOfMeasure']['sha256'],
                'uomSourceBindingSha256': digest(r['unitOfMeasureSourceBinding']),
                'contentsDecisionSha256': digest(r['claims']['completeness']),
            } for r in members},
        }
    maps = list(policy.attributes)
    if len({m.semantic_key for m in maps}) != len(maps):
        result['reason'] = 'DUPLICATE_SEMANTIC_AXES_REQUIRE_MAPPING_REVIEW'
        return result
    attrs = {r['rowId']: {a['semanticKey']: a for a in r['attributes']} for r in members}
    varying = [m for m in maps if len({digest(attrs[r['rowId']][m.semantic_key]['value']) for r in members}) > 1]
    keys = set().union(*(set(r['sourceFacts']) for r in members))
    differences = {m.semantic_key for m in varying}
    for key in keys:
        if any(key not in r['sourceFacts'] for r in members):
            result['reason'] = 'FACT_INVENTORY_MISMATCH'
            return result
        if len({r['sourceFacts'][key].get('unit') for r in members}) != 1:
            result['reason'] = 'SOURCE_FACT_UNIT_MISMATCH:' + key
            return result
        if len({digest(r['sourceFacts'][key]['value']) for r in members}) > 1:
            differences.add(key)
    choices = []
    for count in range(1, min(3, len(varying)) + 1):
        for axes in combinations(varying, count):
            selected = {m.semantic_key for m in axes}
            tuples = {tuple(digest(attrs[r['rowId']][m.semantic_key]['value']) for m in axes) for r in members}
            if len(tuples) != len(members):
                continue
            if all(all(_dependent(r, key, selected, shared_tables) for r in members) for key in differences - selected):
                choices.append(axes)
        if choices:
            break
    if len(choices) != 1:
        result['reason'] = 'AMBIGUOUS_AXIS_SELECTION' if choices else 'NO_COMPLETE_DISTINGUISHING_AXES_WITHIN_LIMIT'
        return result
    axes = choices[0]
    result.update(anchorRowId=members[0]['rowId'], axes=[m.model_dump(by_alias=True) for m in axes],
                  axisValues={r['rowId']: {m.semantic_key: attrs[r['rowId']][m.semantic_key]['value'] for m in axes}
                              for r in members},
                  dependencyProofs={r['rowId']: r['claims'].get('dependencies') for r in members},
                  intentionalBlankVariants=[r['rowId'] for r in members[1:]])
    if shared_tables and 'bury_depth' in {m.semantic_key for m in axes}:
        result['tableDependencyProof'] = {
            'ruleVersion': TABLE_DEPENDENCY_RULE, 'basis': 'USER_APPROVED_GROUPING_RULE',
            'manufacturerDependencyClaim': False, 'axis': 'bury_depth',
            'dependents': sorted((differences - {m.semantic_key for m in axes}) & {'weight', 'overall_length'}),
            'sharedTableIds': sorted(shared_tables),
            'memberTableProofs': {r['rowId']: {key: tables[r['rowId']][key] for key in sorted(shared_tables)}
                                 for r in members}}
    pending = []
    for index, row in enumerate(members):
        targets = [(policy.variants_column_index, policy.variants_raw_header,
                    ','.join(r['partNumber'] for r in members[1:]) if index == 0 else '')]
        # Also validate preserved mapped Attr outside selected axes: a constant
        # source fact cannot coexist with contradictory customer values in a new group.
        targets += [(m.column_index, m.raw_header, str(attrs[row['rowId']][m.semantic_key]['value'])) for m in maps]
        writable_positions = {policy.variants_column_index, *(m.column_index for m in axes)}
        for position, header, proposed in targets:
            matches = [c for c in cells.get(row['rowId'], []) if c.get('columnIndex') == position]
            if len(matches) != 1 or matches[0].get('rawHeader') != header:
                result['reason'] = 'ORIGINAL_INPUT_CELL_REQUIRED'
                return result
            cell = matches[0]
            blank = cell.get('value') == '' and cell.get('valueType') == 'blank' and cell.get('formula') is None
            if position == policy.variants_column_index and not blank:
                result['reason'] = 'EXISTING_GROUP_PRESERVED'
                return result
            if not blank:
                if cell.get('valueType') not in {'text', 'string', 'number'} or cell.get('formula') is not None:
                    result['reason'] = 'CUSTOMER_CELL_NOT_WRITABLE'
                    return result
                if str(cell.get('value')) != proposed:
                    result.update(status='HOLD', reason='CUSTOMER_ATTRIBUTE_CONFLICT')
                    return result
            elif proposed and position in writable_positions:
                pending.append({'rowId': row['rowId'], 'columnIndex': position, 'rawHeader': header,
                                'value': proposed, 'expectedInputSha256': digest(cell), 'proposalOnly': True})
    result.update(status='PROPOSED_GROUP', reason='EVIDENCE_BOUND_GROUP_PROPOSAL', patches=pending,
                  scopeFingerprint=scope_fingerprint,
                  memberFingerprints={r['rowId']: r['fingerprint'] for r in members})
    result['fingerprint'] = digest(result)
    return result


def resolve_variant_groups(rows, *, project_id, run_id, snapshot_id, expected_row_ids,
                           scope_complete, policy=None, headers=(), input_cells=None):
    """Require an explicit complete scope; return diagnostic proposals only.

    Never silently remove a failed member, form overlapping subsets, or treat
    missing source/customer input as proof of absence or an empty cell.
    """
    rows = sorted(list(rows), key=lambda r: (r.get('sourceRow', 0), str(r.get('rowId', ''))))
    cells = input_cells or {}
    result = {'version': VERSION, 'status': 'REVIEW', 'groups': [], 'rowResults': [],
              'completenessPolicy': {'baselineRule': COMPLETENESS_BASELINE_RULE,
                                     'effectiveOverride': COMPLETENESS_BUSINESS_RULE},
              'tableDependencyPolicy': TABLE_DEPENDENCY_RULE,
              'issues': [], 'runtimeAcceptance': False, 'readyForExport': False,
              'inputFingerprint': digest({'rows': rows, 'inputCells': cells, 'headers': list(headers),
                  'policy': policy.model_dump(by_alias=True) if isinstance(policy, VariantPolicy) else None,
                  'projectId': project_id, 'runId': run_id, 'snapshotId': snapshot_id,
                  'expectedRows': sorted(expected_row_ids), 'scopeComplete': scope_complete})}
    def stop(status, reason):
        result.update(status=status, issues=[reason])
        result['fingerprint'] = digest(result)
        return result
    if scope_complete is not True:
        return stop('REVIEW', 'COMPLETE_RUN_SCOPE_REQUIRED')
    ids = [r.get('rowId') for r in rows]
    if len(ids) != len(set(ids)) or len(expected_row_ids) != len(set(expected_row_ids)):
        return stop('HOLD', 'DUPLICATE_ROW_ID')
    if set(ids) != set(expected_row_ids):
        return stop('REVIEW', 'MISSING_OR_EXTRA_SCOPE_MEMBERS')
    if not rows:
        return stop('NO_GROUP', 'EMPTY_SCOPE')
    if any((r.get('projectId'), r.get('runId'), r.get('snapshotId')) != (project_id, run_id, snapshot_id) for r in rows):
        return stop('HOLD', 'MIXED_RUN_SNAPSHOT_SCOPE')
    if any(r.get('version') != FACT_VERSION or r.get('profile') != FACT_PROFILE
            or r.get('fingerprint') != digest({k: v for k, v in r.items()
            if k not in {'fingerprint', 'replayEvidence'}}) for r in rows):
        return stop('HOLD', 'STALE_OR_INVALID_FACT_FINGERPRINT')
    if any(not isinstance(r.get('partNumber'), str) or not r['partNumber'].strip()
           or type(r.get('sourceRow')) is not int or r['sourceRow'] < 1 for r in rows):
        return stop('HOLD', 'INVALID_ROW_IDENTITY')
    if len({r['sourceRow'] for r in rows}) != len(rows):
        return stop('HOLD', 'DUPLICATE_SOURCE_ROW')
    if len({normalize_part_number(r['partNumber']) for r in rows}) != len(rows):
        return stop('HOLD', 'DUPLICATE_PART_NUMBER')
    if policy is None:
        return stop('REVIEW', 'POSITIONAL_POLICY_REQUIRED')
    try:
        policy = VariantPolicy.model_validate(policy.model_dump(by_alias=True))
        policy.validate_headers(list(headers), str(snapshot_id))
    except (ValueError, AttributeError):
        return stop('HOLD', 'POLICY_SCHEMA_SCOPE_MISMATCH')
    if policy.mode != 'FILL_BLANK':
        return stop('REVIEW', 'PRESERVE_SCOPE')
    result['scopeFingerprint'] = digest({'version': VERSION,
        'completenessPolicy': result['completenessPolicy'], 'tableDependencyPolicy': TABLE_DEPENDENCY_RULE,
        'rows': rows, 'inputCells': cells,
        'policy': policy.model_dump(by_alias=True), 'headers': list(headers), 'expectedRows': sorted(expected_row_ids),
        'projectId': project_id, 'runId': run_id, 'snapshotId': snapshot_id, 'scopeComplete': scope_complete})
    # Unknown classification may conceal a sibling; do not silently export a subset.
    if any(not _supported(r.get('claims', {}).get(k), r) for r in rows for k in ('manufacturer', 'family')):
        result['rowResults'] = [{'rowId': r['rowId'], 'issues': _row_issues(r, policy)} for r in rows]
        status = 'HOLD' if any(i[0] == 'HOLD' for r in result['rowResults'] for i in r['issues']) else 'REVIEW'
        return stop(status, 'UNCLASSIFIED_SCOPE_MEMBERS')
    buckets = {}
    for row in rows:
        key = tuple(digest(row['claims'][k]['value']) for k in ('manufacturer', 'family'))
        buckets.setdefault(key, []).append(row)
    for members in buckets.values():
        group = _group(members, policy, cells, result['scopeFingerprint'])
        result['groups'].append(group)
        result['rowResults'].extend({'rowId': r['rowId'], 'status': group['status'], 'reason': group['reason']} for r in members)
    statuses = {g['status'] for g in result['groups']}
    result['status'] = ('HOLD' if 'HOLD' in statuses else 'REVIEW' if 'REVIEW' in statuses
                        else 'PROPOSED_GROUPS' if 'PROPOSED_GROUP' in statuses else 'NO_GROUP')
    result['fingerprint'] = digest(result)
    return result
