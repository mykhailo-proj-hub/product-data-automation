"""Bounded power-equipment relations from exact model and catalogue proofs.

This derives supported battery/recharger/closed-kit cards, not every item in the mixed
Accessories/Consumables tab. Capture completeness and market remain separate.
"""
import re

from product_mvp.fields.box_qty import digest

VERSION = 'TRUMPF_POWER_RELATIONS_V4'
NAME = 'LG 12V-36V recharger'
COMPATIBILITY = 'For 12V and 18V LiHD rechargeable battery'
BATTERY_STATEMENTS = {
    '12V': ('Just right', 'Compact and practical 12V rechargeable battery. Compatible in its voltage class and with the 12V-36V recharger.'),
    '18V': ('Cordless Alliance System', 'Cross-manufacturer rechargeable battery system for leading power tool brands. 100% compatibility in the 18-volt class.'),
}
CORROBORATING_STATEMENTS = {
    '12V': ('Leading', "The world's most powerful battery technology with 30 years of battery expertise from Metabo. Full compatibility within the 12V class – also with CAS partner machines. Universal recharger, regardless of whether you use 12V, 18V or 36V CAS rechargeable batteries."),
    '18V': ('Cordless Alliance System', "This product is part of the Cordless Alliance System. CAS means one battery for everything, 100% compatibility for machines, rechargeable battery packs and rechargers – regardless of manufacturer. The world's most powerful battery system with 30 years of battery expertise from Metabo. Maximum reliability, clear cost benefits and a sound investment."),
}


def observe_compatibility(dom, model):
    from product_mvp.fields.accessories.html import _Node, _sound
    from product_mvp.fields.accessories.trumpf_forms import _scope_signal
    result = {'version': VERSION, 'statements': [], 'corroborating': [], 'issues': []}
    if not model or model['voltage'] not in BATTERY_STATEMENTS:
        return result
    tabs = [n for n in dom.nodes if n.tag == 'ux-tab' and n.attrs.get('name') == 'Overview']
    if len(tabs) != 1:
        return result
    tab = tabs[0]
    if tab.attrs.get('tab-id') != 'tab-tabOverview':
        result['issues'].append('POWER_OVERVIEW_SCOPE_UNVERIFIED')
        return result
    def clean(node):
        attrs = dict(node.attrs)
        if attrs.get('data-same-height') == 'item':
            attrs.pop('data-same-height')  # Exact known presentation marker.
        return not _scope_signal(_Node(node.tag, attrs, None, node.order, node.line)) and _sound(node)
    covered = set()
    for node in [tab, *tab.descendants()]:
        if node.tag != 'p' or not re.search(r'compatib', node.text(), re.I):
            continue
        covered.update(n.order for n in [node, *node.descendants()])
        owner = node.parent
        primary = node.text() == BATTERY_STATEMENTS[model['voltage']][1]
        heading, quote = (BATTERY_STATEMENTS if primary else CORROBORATING_STATEMENTS)[model['voltage']]
        # A second captured editorial spelling, not arbitrary prose normalization.
        if not primary and model['voltage'] == '12V' and node.text() == quote.replace("The world's", "World's", 1):
            quote = node.text()
        parents = []; p = node
        while p is not None:
            parents.append(p); p = p.parent
        if (node.text() != quote or owner is None or owner.tag != 'div'
                or owner.text() != heading + ' ' + quote
                or any(not clean(p) for p in parents)
                or any(n.tag not in {'div','span','p','strong','b','em','i','br'} or not clean(n)
                       for n in [owner, *owner.descendants()])):
            result['issues'].append('POWER_COMPATIBILITY_STATEMENT_UNRESOLVED')
            continue
        result['statements' if primary else 'corroborating'].append({'voltage': model['voltage'], 'quote': quote,
            'locator': node.locator(), 'ownerLocator': owner.locator(), 'ownerQuote': owner.text(),
            'rule': 'EXPLICIT_SAME_VOLTAGE_BATTERY_SYSTEM'})
    remaining = []
    for node in [tab, *tab.descendants()]:
        if node.order in covered:
            continue
        direct = ' '.join(c for c in node.children if isinstance(c, str))
        signals = ' '.join(v for k, v in node.attrs.items()
                           if k in {'title','aria-label','alt','aria-description'} or k.startswith('data-'))
        remaining.append(direct + ' ' + signals)
        if re.search(r'compatib', direct + ' ' + signals, re.I):
            result['issues'].append('POWER_COMPATIBILITY_UNPARSED_MENTION')
    # Qualifiers need not say "compatible" and may be split over inline nodes.
    # This is only an unresolved detector; it cannot create a positive relation.
    unparsed = ' '.join(remaining)
    if (re.search(r'batter(?:y|ies)|recharg|\bCAS\b|\b(?:12|18|36)\s*V\b', unparsed, re.I)
            and re.search(r'\bexcept(?:ion)?\b|\bcannot\b|\bonly\s+(?:with|for)\b|'
                          r'\bnot\s+(?:fit|suit|support|use|available)|\brequir\w*\b.{0,80}\badapter\b', unparsed, re.I)):
        result['issues'].append('POWER_QUALIFICATION_UNRESOLVED')
    if len(result['statements']) != 1:
        result['issues'].append('POWER_COMPATIBILITY_NOT_UNIQUE')
    if len(result['corroborating']) > 1:
        result['issues'].append('POWER_CORROBORATION_NOT_UNIQUE')
    result['issues'] = sorted(set(result['issues']))
    return result


def _card_body(card, description=''):
    return ' '.join(filter(None, [card['name'], description, ' '.join(
        t['quantityLabel'] + ' ' + t['rawToken'] for t in card['candidateTokens'])]))


def _type(card, identities, voltage):
    if not identities:
        return None
    if card['name'] == NAME and card['quote'] == _card_body(card, COMPATIBILITY) and all(
            re.fullmatch(r'Charger LG 12V [-−–] 36V', p['productName'])
            and p['orderCatalog']['section'] == 'Charger and batteries' for p in identities):
        return 'RECHARGER'
    battery = re.fullmatch(r'(12V|18V) LiHD ([0-9]+(?:\.[0-9]+)?)Ah rechargeable battery', card['name'])
    if battery and battery[1] == voltage and card['quote'] == _card_body(card) and all(
            p['productName'] == f'Battery {voltage} LiHD {battery[2]} Ah'
            and p['orderCatalog']['section'] == 'Charger and batteries' for p in identities):
        return 'RECHARGEABLE_BATTERY'
    description = f'1x LG 12V-36V recharger / 2x {voltage} LiHD 4.0 Ah rechargeable battery'
    if card['name'] == f'{voltage} starter kit' and card['quote'] == _card_body(card, description) and all(
            p['productName'] == f'Starter-Kit {voltage}'
            and p['orderCatalog']['section'] == 'Starter Kit'
            and p['orderCatalog']['description'] == f'1x charger LG 12V-36V, 2x battery {voltage} LiHD'
            for p in identities):
        return 'CLOSED_POWER_KIT'
    return None


def derive(captures, models, candidates):
    fields = {digest(f): f for f, _ in captures}
    results = []
    for model in models:
        if model.get('status') != 'OBSERVED_MODEL_IDENTITY_MATCH':
            continue
        field = fields.get(model['html']['fieldSha256'])
        if field is None or model['model'].get('technology') != 'LiHD' or model['model'].get('voltage') not in {'12V', '18V'}:
            continue
        observation = field['value'].get('manufacturerObservations') or {}
        power = observation.get('powerCompatibilityStatements') or {}
        statements = power.get('statements', [])
        battery_statement = (statements[0] if power.get('version') == VERSION and not power.get('issues')
                             and len(statements) == 1 and statements[0]['voltage'] == model['model']['voltage'] else None)
        typed = []
        for section in observation.get('sections', []):
            if section['name'] != 'Accessories' or section['issues']:
                continue
            for card in section['cards']:
                if card['issues'] or not card['candidateTokens']:
                    continue
                for candidate in candidates:
                    if (candidate['fieldSha256'] != digest(field)
                            or candidate['cardLocator'] != card['locator']
                            or candidate['sectionLocator'] != section['locator']
                            or candidate['status'] != 'EXACT_ORDER_IDENTITY'):
                        continue
                    identities = candidate['identityProofs']
                    kind = _type(card, identities, model['model']['voltage'])
                    if kind is None:
                        continue
                    typed.append((kind, card, candidate, section))
        chargers = [candidate for kind, card, candidate, section in typed if kind == 'RECHARGER']
        for kind, card, candidate, section in typed:
            if kind != 'RECHARGER' and (battery_statement is None or (kind == 'CLOSED_POWER_KIT' and not chargers)):
                continue
            proof = {'rule': VERSION, 'proofKind': 'DERIVED',
                'base': model['partNumber'], 'candidate': candidate['partNumber'],
                'relationship': 'ACCESSORY_FOR_BASE', 'compatible': True,
                'typeRule': 'EXPLICIT_' + kind + '_IN_MODEL_ACCESSORIES_SCOPE',
                'scope': 'EXACT_VARIANT', 'quote': card['quote'], 'locator': card['locator'],
                'parents': {'modelOrder': model, 'candidateIdentity': candidate,
                            'card': card, 'sectionLocator': section['locator']},
                'marketApplicability': 'NOT_ESTABLISHED', 'canAuthorizeValue': False}
            if kind != 'RECHARGER':
                proof['parents']['batterySystemCompatibility'] = battery_statement
                proof['parents']['batterySystemCorroboration'] = power.get('corroborating', [])
            if kind == 'CLOSED_POWER_KIT':
                proof['parents']['chargerCompatibilityIdentities'] = chargers
            # No base market from locale, URL or regional token. This record
            # still passes canonical market/inclusion and whole-scope gates.
            record = {'base': model['partNumber'], 'candidate': candidate['partNumber'],
                'relation': 'accessory', 'heading': 'accessories',
                'scope': 'EXACT_VARIANT', 'direction': 'ACCESSORY_FOR_BASE',
                'sourceRole': 'BASE_PRODUCT', 'included': '', 'hasInclusionEvidence': False,
                'baseMarket': '', 'candidateMarket': {'USA': 'US', 'GB': 'UK'}.get(
                    candidate['token']['marketLabel'], ''),
                # A known raw DE/CH label is not an explicit manufacturer
                # assertion of "unknown". Retain it without inventing EU.
                'candidateMarketLabels': [candidate['token']['marketLabel']] if candidate['token']['marketLabel'] else [],
                'productType': kind,
                'quote': card['quote'], 'locator': card['locator'],
                'conditions': [{'kind': 'COMPATIBILITY', 'base': model['partNumber'],
                                'compatible': True, 'locator': card['locator']}],
                'relationshipDerivation': proof}
            results.append((record, field))
    return list({digest(r): (r, f) for r, f in results}.values())
