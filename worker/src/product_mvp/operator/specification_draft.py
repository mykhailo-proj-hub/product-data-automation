"""Complete deterministic specification composition, preserving every baseline row."""
from copy import deepcopy
from html import escape

from product_mvp.operator.source_review import digest
from product_mvp.operator.store import OperatorStoreError, OperatorConflictError
from product_mvp.fields.specification import ALIASES

VERSION = 'SPECIFICATION_COMPOSITION_V1'


def parameter_key(value):
    key = ' '.join(str(value).casefold().split())
    return ALIASES.get(key, key)


def render(items, *, escape_quotes=True):
    return '<table><tbody>' + ''.join(
        '<tr><td>' + escape(str(item['parameter']), quote=escape_quotes) + '</td><td>'
        + escape(str(item['value']), quote=escape_quotes) + '</td></tr>'
        for item in items
    ) + '</tbody></table>'


def build(report, row, facts):
    groups = {}
    issues = []
    for index, field in enumerate(row.get('fields', [])):
        if field.get('name') != 'Specification':
            continue
        raw = field.get('value')
        if not isinstance(raw, dict) or not isinstance(raw.get('parameter'), str) or 'value' not in raw:
            key = 'unstructured-' + str(index)
            groups[key] = [{'parameter': 'Unstructured specification', 'value': str(raw or ''), 'field': field}]
            continue
        key = parameter_key(raw['parameter'])
        groups.setdefault(key, []).append({'parameter': raw['parameter'], 'value': raw['value'], 'field': field})
    items = []
    for key, entries in groups.items():
        values = {digest(e['value']) for e in entries}
        refs = [ref for ref, fact in facts.items() if fact.get('name') == 'Specification'
                and fact.get('method') != 'OPERATOR_CORRECTION_V1'
                and isinstance(fact.get('value'), dict) and parameter_key(fact['value'].get('parameter')) == key
                and any(fact['value'] == e['field'].get('value') and fact.get('sourceSha256') == e['field'].get('sourceSha256')
                        and fact.get('sourceUrl') == e['field'].get('sourceUrl') for e in entries)]
        reasons = []
        if len(values) != 1 or any(e['field'].get('claimStatus') == 'CONFLICT' for e in entries):
            reasons.append('SPECIFICATION_CONFLICT')
        if key.startswith('unstructured-'):
            reasons.append('UNSTRUCTURED_SPECIFICATION')
        if not refs:
            reasons.append('SPECIFICATION_PARAMETER_REVIEW_REQUIRED')
        item = {'parameterKey': key, 'parameter': entries[0]['parameter'], 'value': deepcopy(entries[0]['value']),
                'refs': refs, 'status': 'UNRESOLVED' if reasons else 'READY', 'issues': reasons}
        if len(values) > 1:
            item['alternatives'] = [deepcopy(e['value']) for e in entries]
        items.append(item)
        issues.extend({'parameterKey': key, 'reason': reason} for reason in reasons)
    baseline = {'version': VERSION, 'rowId': row['rowId'], 'reviewRevision': report['reviewRevision'],
                'items': items, 'raw': [f for f in row.get('fields', []) if f.get('name') == 'Specification'],
                'sources': {ref: facts[ref] for item in items for ref in item['refs']}, 'policy': {'exclude': []}}  # Kept so stored baselines keep their hashes.
    return {'baseSha256': digest(baseline), 'items': items, 'html': render(items), 'issues': issues}


def compose(report, row, choice, facts, corrections, *, reviewed_pairs=None, spec_pair_authority=None):
    draft = build(report, row, facts)
    if choice.get('base_sha256') != draft['baseSha256']:
        raise OperatorConflictError('Complete specification baseline changed; reload before editing')
    replacements = choice.get('replacements', [])
    reference = choice.get('specPairsRequestId')
    owner = getattr(spec_pair_authority, 'is_owner_reference', lambda _: False)(reference)
    if reference is not None and spec_pair_authority is not None:
        reviewed_pairs = spec_pair_authority.reviewed_pairs(report, row, choice)
    if reference is not None and reviewed_pairs is None:
        raise OperatorStoreError('Reviewed Specification authority required')
    if reviewed_pairs is not None:
        from product_mvp.inputs.al30_scope import in_al30_scope
        if (not reviewed_pairs or not owner and (not in_al30_scope(report, row) or draft['items'] or replacements)
                or owner and spec_pair_authority is None):
            raise OperatorStoreError('Reviewed AL30 pairs require a current empty specification baseline')
        items = [{'parameterKey': parameter_key(p['label']), 'parameter': p['label'], 'value': p['value'],
                  'refs': [p['factId']], 'status': 'READY', 'issues': []} for p in reviewed_pairs]
        if len({p['parameterKey'] for p in items}) != len(items):
            raise OperatorStoreError('Reviewed AL30 pairs duplicate a specification parameter')
        sources = deepcopy(reviewed_pairs)
        if owner:
            covered = {item['parameterKey'] for item in items}
            if replacements:
                raise OperatorStoreError('Owner Specification pair overlaps a prohibited parameter')
            for item in draft['items']:
                if item['parameterKey'] in covered:
                    continue
                if item['issues']:
                    raise OperatorStoreError('Complete specification still contains unresolved parameters')
                items.append(deepcopy(item))
                sources.extend(facts[ref] for ref in item['refs'])
        escape_quotes = owner and not spec_pair_authority.is_v2(reference)
        return render(items, escape_quotes=escape_quotes), {'method': 'FINAL_SPECIFICATION', 'version': VERSION,
            'baseSha256': draft['baseSha256'], 'items': items, 'sources': sources,
            'specificationChoice': deepcopy(choice), 'semanticReviewRequired': True}
    if not isinstance(replacements, list) or len(replacements) > 5000:
        raise OperatorStoreError('Invalid specification replacements')
    selected = {}
    for replacement in replacements:
        if not isinstance(replacement, dict) or set(replacement) != {'parameter_key', 'correction_ref'}:
            raise OperatorStoreError('Specification replacement needs parameter key and correction ref')
        key = replacement['parameter_key']
        if key in selected:
            raise OperatorStoreError('Duplicate specification replacement')
        fact = corrections.get(replacement['correction_ref'])
        if (not fact or fact['name'] != 'Specification' or not isinstance(fact['value'], dict)
                or parameter_key(fact['value']['parameter']) != key):
            raise OperatorStoreError('Specification correction is unavailable or renames an ambiguous parameter')
        selected[key] = fact
    keys = {i['parameterKey'] for i in draft['items']}
    if not set(selected) <= keys or not keys:
        raise OperatorStoreError('Specification replacements must resolve existing complete baseline rows')
    items, sources = [], []
    for item in draft['items']:
        key = item['parameterKey']
        if key in selected:
            f = selected[key]
            items.append({**item, 'parameter': f['value']['parameter'], 'value': f['value']['value'],
                          'refs': [next(r['correction_ref'] for r in replacements if r['parameter_key'] == key)],
                          'status': 'READY', 'issues': []})
            sources.append(f)
        else:
            if item['issues']:
                raise OperatorStoreError('Complete specification still contains unresolved parameters')
            items.append(deepcopy(item))
            sources.extend(facts[ref] for ref in item['refs'])
    return render(items), {'method': 'FINAL_SPECIFICATION', 'version': VERSION, 'baseSha256': draft['baseSha256'],
        'items': items, 'sources': sources, 'specificationChoice': deepcopy(choice), 'semanticReviewRequired': True}
