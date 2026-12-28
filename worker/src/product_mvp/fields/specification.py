"""Deterministic, evidence-bound editorial preview. Never a release/approval path."""
from copy import deepcopy
from hashlib import sha256
from html import escape
import json
import re
from urllib.parse import urlsplit

from product_mvp.fields.text.policy import text_issues

VERSION = 'SPECIFICATION_PREVIEW_V1'
KNOWN_PARAMETERS = frozenset({
    'hydrant type', 'bury depth', 'overall length', 'maximum pressure', 'maximum temperature', 'outlet',
    'inner riser pipe material', 'stand pipe', 'plunger assembly material', 'inlet bushing material',
    'heating cable', 'head material', 'valve body material', 'width', 'weight', 'steel collar material',
    'cap screws material', 'insulation material', 'quad ring seals material', 'heating cable material'})
ALIASES = {
    'max pressure': 'maximum pressure', 'max temperature': 'maximum temperature',
    'riser pipe': 'inner riser pipe material', 'stand pipe material': 'stand pipe',
    'weight (lbs)': 'weight', 'width (manufacturer label)': 'width',
}


def prose_pairs(text):
    """Narrow DH75D prose patterns; quote-bound and deliberately not an LLM guess."""
    sentences = re.split(r'[•\n]+', text)
    # PDF wraps lines; bullets, rather than physical lines, delimit evidence.
    if '•' in text:
        sentences = text.split('•')
    for raw in sentences:
        line = ' '.join(raw.split())
        if not line:
            continue
        match = re.match(r'Outlet of hydrant is (\d+(?:/\d+)?)[”"]\s*pipe thread', line, re.I)
        if match:
            yield 'Outlet', match[1] + ' in pipe thread', raw.strip()
    # Cable clauses contain later "not immersed" but no negation of cable presence.
    flat = ' '.join(text.split())
    a = re.search(r'(?:^|•\s*)Self-regulating heating cable that provides\b[^•]*', flat, re.I)
    b = re.search(r'(?:^|•\s*)Heating cable is built into the hydrant\b[^•]*', flat, re.I)
    if a and b:
        yield 'Heating cable', 'Built-in, self-regulating', a[0] + '\n' + b[0]


def expand_prose(fields):
    result = list(fields)
    for field in fields:
        # Only exact-row-bound official PDF collector output, never arbitrary web text.
        if (field.get('name') != 'Description'
                or 'official_pdf_scoped_v1:page=' not in field.get('method', '')
                or ';section=SPECIFICATION' not in field.get('method', '')
                or urlsplit(field.get('sourceUrl', '')).hostname != 'merrillmfg.com'):
            continue
        for parameter, value, excerpt in prose_pairs(str(field.get('value', ''))):
            candidate = deepcopy(field)
            candidate.update(name='Specification', value={'parameter': parameter, 'value': value},
                             excerpt=excerpt, method=field['method'] + ';prose_rule=v1',
                             reviewRequired=True, status='REVIEW')
            result.append(candidate)
    return result


def _normalized(parameter, value):
    key = ' '.join(parameter.casefold().split())
    key = ALIASES.get(key, key)
    value = ' '.join(str(value).split())
    if key == 'inner riser pipe material':
        value = re.sub(r'\s+riser pipe$', '', value, flags=re.I)
    if key in {'bury depth', 'overall length', 'width'}:
        value = value.replace('’', ' ft').replace("'", ' ft').replace('”', ' in').replace('"', ' in')
    value = re.sub(r'\s*(?:°\s*)?F$', ' °F', value) if key == 'maximum temperature' else value
    return key, ' '.join(value.split())


def build_specification_preview(row, *, project_id, policy=None):
    """Returns candidate HTML plus review reasons; no facts/approvals are modified.

    policy is an explicit override for field exclusions/order. Unknown parameters
    are kept in the review queue, never discarded or blended by fuzzy matching.
    """
    if policy is None:
        policy = {'exclude': [], 'order': []}
    binding = {'version': VERSION, 'rowId': row.get('rowId'), 'partNumber': row.get('partNumber'),
               'projectId': project_id, 'identityStatus': row.get('identityStatus'),
               'fields': row.get('fields', []), 'policy': policy}
    fingerprint = sha256(json.dumps(binding, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()
    issues, groups = [], {}
    if row.get('identityStatus') != 'EXACT':
        return {'version': VERSION, 'sha256': fingerprint, 'status': 'HOLD', 'items': [],
                'html': '', 'text': '', 'issues': [{'reason': 'EXACT_IDENTITY_REQUIRED'}], 'readyForExport': False}
    for f in expand_prose(row.get('fields', [])):
        if f.get('name') != 'Specification':
            continue
        raw = f.get('value')
        if not isinstance(raw, dict) or not isinstance(raw.get('parameter'), str) or raw.get('value') in (None, ''):
            issues.append({'reason': 'UNSTRUCTURED_SPECIFICATION', 'source': f})
            continue
        key, value = _normalized(raw['parameter'], raw['value'])
        proof = {k: f.get(k) for k in ('sourceUrl', 'sourceSha256', 'excerpt', 'method', 'claimScope', 'claimStatus')}
        proof['rawValue'] = raw
        group = groups.setdefault(key, [])
        group.append({'parameter': key, 'value': value, 'proof': proof, 'field': f})
    items = []
    hold = False
    for key, entries in groups.items():
        values = {e['value'].casefold() for e in entries}
        bad = any(e['field'].get('claimStatus') == 'CONFLICT' or any(t in e['field'].get('method', '') for t in ('TRUNCATED', 'MIXED_VARIANT')) for e in entries)
        if len(values) > 1 or bad:
            hold = True
            issues.append({'parameter': key, 'reason': 'SOURCE_CONFLICT', 'evidence': [e['proof'] for e in entries]})
            continue
        if key in policy.get('exclude', []):
            issues.append({'parameter': key, 'reason': 'PROJECT_FIELD_EXCLUDED', 'evidence': [e['proof'] for e in entries]})
            continue
        reason = None
        if key not in KNOWN_PARAMETERS or (policy.get('order') and key not in policy['order']):
            reason = 'PARAMETER_MAPPING_REVIEW'
        if any(text_issues('Specification', e['value'], brands=('DuPont', 'Chromalox')) for e in entries):
            reason = 'BRAND_FREE_MATERIAL_MAPPING_REQUIRED'
        if any(not e['proof']['sourceUrl'] or not re.fullmatch(r'[0-9a-f]{64}', str(e['proof']['sourceSha256'] or '')) or not e['proof']['excerpt'] for e in entries):
            reason = 'PROVENANCE_REQUIRED'
        if any(e['field'].get('claimStatus') not in {'SUPPORTED_CURRENT', 'MISSING'} for e in entries):
            reason = 'UNSUPPORTED_CLAIM_STATUS'
        if any(e['field'].get('claimStatus') == 'MISSING' and not e['field'].get('method', '').startswith('official_pdf_scoped_v1:') for e in entries):
            reason = 'APPLICABILITY_REVIEW'
        if reason:
            issues.append({'parameter': key, 'reason': reason, 'evidence': [e['proof'] for e in entries]})
            continue
        items.append({'parameter': key[:1].upper() + key[1:], 'value': entries[0]['value'],
                      'status': 'REVIEW', 'reviewRequired': True,
                      'reason': 'PDF_APPLICABILITY_AND_MAPPING_REVIEW' if any(e['field'].get('claimScope') != 'EXACT_VARIANT' or e['field'].get('reviewRequired') for e in entries) else 'FINAL_SPECIFICATION_APPROVAL_REQUIRED',
                      'evidence': [e['proof'] for e in entries]})
    order = policy.get('order', [])
    items.sort(key=lambda i: (order.index(i['parameter'].casefold()) if i['parameter'].casefold() in order else len(order), i['parameter']))
    text = '\n'.join(i['parameter'] + ': ' + i['value'] for i in items)
    html = '<table><tbody>' + ''.join('<tr><td>' + escape(i['parameter']) + '</td><td>' + escape(i['value']) + '</td></tr>' for i in items) + '</tbody></table>' if items else ''
    return {'version': VERSION, 'sha256': fingerprint, 'status': 'HOLD' if hold else 'REVIEW',
            'items': items, 'html': html, 'text': text, 'issues': issues, 'readyForExport': False}


def main():
    """Offline preview from runtime evidence, not teacher or final export."""
    import argparse
    from pathlib import Path
    parser = argparse.ArgumentParser()
    parser.add_argument('--runtime-report', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    report = json.loads(args.runtime_report.read_text(encoding='utf-8'))
    output = {'sourceRunId': report['runId'], 'version': VERSION, 'aiUsed': False,
              'readyForExport': False, 'rows': [dict(rowId=r['rowId'], partNumber=r['partNumber'],
              specificationPreview=build_specification_preview(r, project_id=report['projectId'])) for r in report['rows']]}
    # New evidence artifact only; do not overwrite immutable run inputs.
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(output, stream, ensure_ascii=False, indent=2)
    print(json.dumps({'rows': len(output['rows']), 'items': sum(len(r['specificationPreview']['items']) for r in output['rows']), 'aiUsed': False}))


if __name__ == '__main__':
    main()


OWNER_PDF_SPEC_PREFIX = 'owner-pdf-spec:'

def is_owner_pdf_reference(reference):
    return isinstance(reference, str) and re.fullmatch(OWNER_PDF_SPEC_PREFIX + r'[0-9a-f]{64}', reference) is not None
