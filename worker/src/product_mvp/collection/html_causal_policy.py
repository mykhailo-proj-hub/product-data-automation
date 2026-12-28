"""Capture-only closed causal profile; this is not HTML5 tree construction.

assess runs once while the lexical DOM and exact decoded source still exist.
Consumers read the resulting decision; they never reconstruct a repair proof.
"""
import re
from .microdata_owner import binding, selected, nonmaterial, value_hold, eligible_final_url, _CAUSAL_REPAIRS as REPAIRS, _CAUSAL_HOSTS

VERSION = 'AMERICANLUBE_HTML_CAUSAL_GAP_POLICY_V1'
FINAL_HOSTS = _CAUSAL_HOSTS
ENDS = {'EXPLICIT_END_TAG', 'VOID_ELEMENT_END'}
FORMATTING = set('a b big code em font i nobr s small strike strong tt u'.split())
SPECIAL = set('select template svg math frameset xmp plaintext listing noembed noframes textarea title'.split())
ZONES = {'div', 'td', 'th', 'section', 'article', 'p'}
IDENTIFIERS = {'sku', 'mpn', 'productID'}
KNOWN = set(('html head body base link meta style script noscript main div span section article '
    'aside header footer nav form input button label fieldset legend h1 h2 h3 h4 h5 h6 '
    'p br hr address blockquote pre ol ul li dl dt dd figure figcaption img picture source '
    'video audio track canvas iframe embed object param table thead tbody tfoot tr td th '
    'caption col colgroup details summary dialog time mark sub sup abbr cite q wbr ins del '
    'map area output progress meter datalist option optgroup').split()) | FORMATTING | SPECIAL


def assess(dom, source, objects):
    """Bounded writer decision for exactly one literal microdata Product."""
    nodes, text = dom.nodes, dom.source
    result = {'version': VERSION, 'sourceBinding': binding(source), 'guards': [],
        'gapDecisions': [], 'identitySafe': False, 'reasons': [], 'productNodeId': None,
        'effectiveCompleteNodeIds': [], 'valueHoldSpans': []}
    guards, decisions, zones, reasons = result['guards'], result['gapDecisions'], [], result['reasons']
    def veto(code, nid=None):
        if code not in reasons: reasons.append(code)
        if len(guards) < 128 and not any(g == {'code': code, 'node': nid} for g in guards):
            guards.append({'code': code, 'node': nid})
    if not eligible_final_url(source.get('captureRef', {}).get('sourceUrl')):
        veto('CAUSAL_FINAL_PROFILE_INELIGIBLE')
        return result
    if sum(g.get('code') in REPAIRS for g in source.get('gaps', ())) > 64:
        veto('CAUSAL_EVENT_LIMIT')
        return result
    products = [o for o in objects if o.get('channel') == 'microdata'
        and set((o.get('rawAttributes', {}).get('itemtype') or '').split())
        & {'http://schema.org/Product', 'https://schema.org/Product'}]
    if len(products) != 1:
        veto('CAUSAL_SINGLE_PRODUCT_REQUIRED')
        return result
    product = nodes[products[0]['locator']['nodeId']]
    result['productNodeId'] = product.index
    if source.get('encoding', {}).get('losses'): veto('CAUSAL_ENCODING_UNCERTAIN')
    if product.end_kind != 'EXPLICIT_END_TAG': veto('CAUSAL_PRODUCT_NOT_EXPLICIT', product.index)
    if len(source.get('gaps', ())) > 2048 or len(nodes) > 50000:
        veto('CAUSAL_DECISION_LIMIT')
        return result
    ancestors, current = [], product
    while current.parent is not None:
        current = nodes[current.parent]
        ancestors.append(current.index)
    descendant, nearest_zone, table_zone = set(), {}, {}
    by_start, popped_by_end, zone_nodes, identity_starts = {}, {}, [], []
    for node in nodes[1:]:
        if node.index == product.index or node.parent in descendant: descendant.add(node.index)
        nearest_zone[node.index] = node.index if node.tag in ZONES and node.end_kind == 'EXPLICIT_END_TAG' else nearest_zone.get(node.parent)
        by_start[node.start] = node
        if node.end_kind == 'IMPLICIT_END_REPAIR': popped_by_end.setdefault(node.end, []).append(node)
        if node.tag in ZONES and node.end_kind == 'EXPLICIT_END_TAG': zone_nodes.append(node)
        if 'itemscope' in node.attrs or set((node.attrs.get('itemprop') or '').split()) & IDENTIFIERS:
            identity_starts.append(node.start)
        raw = text[node.start:node.start_end]
        if node.tag == 'frameset': veto('CAUSAL_FRAMESET', node.index)
        if node.tag not in KNOWN: veto('CAUSAL_UNKNOWN_TOKENIZER_CONTEXT', node.index)
        if node.end_kind == 'SELF_CLOSING_END': veto('CAUSAL_NONVOID_SELF_CLOSING', node.index)
        if node.tag in SPECIAL and not (node.tag == 'title' and nodes[node.parent].tag == 'head'
                and node.end_kind == 'EXPLICIT_END_TAG' and not node.children):
            veto('CAUSAL_SPECIAL_CONTEXT', node.index)
        if node.index in ancestors and node.tag in FORMATTING | {'table'} | SPECIAL:
            veto('CAUSAL_UNSAFE_PRODUCT_ANCESTOR', node.index)
        if node.start < product.start and node.tag in FORMATTING and node.end_kind != 'EXPLICIT_END_TAG':
            veto('CAUSAL_ACTIVE_FORMATTING_PREFIX', node.index)
        zone = node.index if node.tag == 'table' else table_zone.get(node.parent)
        if zone is not None and node.index in descendant:table_zone[node.index] = zone
        # Swallowed markup can hide a property, a close tag, or visible text.
        if '<' in raw[1:]:
            zid = nearest_zone.get(node.index)
            if zid is None: veto('CAUSAL_SWALLOWED_TOKEN_UNBOUNDED', node.index)
            else: zones.append((zid, 'CAUSAL_SWALLOWED_RAW_START'))
    for tag in ('html', 'body'):
        if sum(n.tag == tag for n in nodes) != 1: veto('CAUSAL_DOCUMENT_CONTEXT')
    # Record every repair exactly once by its ordinal in the original gap list.
    complete, formatting_zones = set(), []
    for ordinal, gap in enumerate(source.get('gaps', ())):
        code, offset = gap.get('code'), gap.get('offset')
        if code not in REPAIRS:
            if 'LIMIT' in code or 'TRUNCAT' in code or code in {'UNCLOSED_TAGS','HTML_PARSE_FAILURE','DECODING_REPLACEMENTS','INVALID_UNICODE_CHARACTER_REFERENCE_REPAIRED','CAUSAL_UNKNOWN_TOKENIZER_STATE'}:
                veto('CAUSAL_SOURCE_INCOMPLETE')
            continue
        outcome, why = 'MATERIAL', 'CAUSAL_REPAIR_UNPROVEN'
        if type(offset) is not int or not 0 <= offset < len(text):
            veto('CAUSAL_REPAIR_RANGE_INVALID')
        elif code == 'UNMATCHED_END_TAG' and gap.get('tag') not in KNOWN - SPECIAL - {'html','body','table','td','th'}:
            veto('CAUSAL_UNKNOWN_END_CONTEXT')
        elif code == 'DUPLICATE_HTML_ATTRIBUTE':
            node = by_start.get(offset)
            raw = gap.get('rawStartTag', '')
            proof = set(ancestors) | descendant
            if node and node.index not in proof and raw == text[node.start:node.start_end] and '<' not in raw[1:] and raw.find('>') == len(raw)-1:
                outcome, why = 'NONMATERIAL', 'CAUSAL_DUP_OUTSIDE_PROOF'
        elif offset >= product.end:
            affected = popped_by_end.get(text.find('>', offset)+1, ())
            if all(n.start >= product.end or n.index in ancestors for n in affected):
                outcome, why = 'NONMATERIAL', 'CAUSAL_AFTER_EXPLICIT_PRODUCT'
                complete.update(n.index for n in affected if n.index in ancestors)
        elif offset < product.start:
            # Only a no-open-name end token in ordinary fully closed prefix.
            if code == 'UNMATCHED_END_TAG' and gap.get('tag') in KNOWN - SPECIAL - FORMATTING - {'html','body','table','td','th'} and not any(n.tag == gap['tag'] and n.start < offset < n.end for n in nodes[1:]):
                outcome, why = 'NONMATERIAL', 'CAUSAL_UNMATCHED_OUTSIDE_PROOF'
        elif code == 'UNMATCHED_END_TAG' and gap.get('tag') in {'br','p'}:
            outcome, why = 'NONMATERIAL', 'CAUSAL_SYNTHETIC_TEXT_BOUNDARY'
        else:
            affected = popped_by_end.get(text.find('>', offset)+1, ())
            candidates = [n for n in zone_nodes
                if n.start <= offset < n.end and all(n.start <= a.start and a.end <= n.end for a in affected)]
            if candidates:
                zone = max(candidates, key=lambda n: n.start)
                # Formatting can reconstruct only before this nonformatting close.
                if (not any(n.index in table_zone for n in affected)
                        and not any(n.tag in {'td','th'} or n.tag in FORMATTING and
                            ((n.tag == 'a' or n.attrs) and '<' not in text[n.start+1:n.start_end]
                                or not zone.start <= n.start < n.end <= zone.end)
                            for n in affected)):
                    zones.append((zone.index, 'CAUSAL_LOCAL_REPAIR'))
                    if any(n.tag in FORMATTING for n in affected): formatting_zones.append(zone.end)
                    outcome, why = 'NONMATERIAL', 'CAUSAL_VALUE_ZONE_QUARANTINED'
        decisions.append({'gapIndex': ordinal, 'code': code, 'offset': offset, 'decision': outcome, 'reason': why})
        if outcome == 'MATERIAL': veto(why)
    for zid, reason in sorted(set(zones)):
        zone = nodes[zid]
        if zone.index not in descendant or not (product.start <= zone.start <= zone.end <= product.end):
            veto('CAUSAL_VALUE_ZONE_UNBOUNDED', zid)
        result['valueHoldSpans'].append({'start': zone.start, 'end': zone.end, 'node': zid, 'reason': reason})
        if (any(zone.start <= start < zone.end for start in identity_starts)
                or re.search(r'\b(?:itemscope|itemprop\s*=\s*[\x22\x27]?(?:sku|mpn|productID))\b', text[zone.start:zone.end], re.I)):
            veto('CAUSAL_IDENTITY_ZONE', zid)
    if len(result['valueHoldSpans']) > 128:
        veto('CAUSAL_DECISION_LIMIT')
        result['valueHoldSpans'] = result['valueHoldSpans'][:128]
    if any(end <= nodes[nid].start < product.end for end in formatting_zones
            for nid in table_zone if nodes[nid].tag == 'table'):
        veto('CAUSAL_FORMATTING_TABLE_CROSSING')
    from .microdata_owner import closed_grammar
    grammar = closed_grammar({n['nodeId']: n for n in source['dom']['nodes']}, product.index, causal=result)
    if grammar['issue']:veto(grammar['issue'], grammar['nodeId'])
    raw_complete, effective = {}, {}
    for node in reversed(nodes):
        if node.index not in descendant: continue
        raw_complete[node.index] = node.end_kind in ENDS and all(raw_complete.get(c, False) for c in node.children)
        quarantined = any(span['start'] <= node.start and node.end <= span['end'] for span in result['valueHoldSpans'])
        effective[node.index] = (quarantined or node.end_kind in ENDS | {'SYNTHETIC_TEXT_BOUNDARY'}
            and all(effective.get(c, False) for c in node.children))
        if effective[node.index] and not raw_complete[node.index]: complete.add(node.index)
    if len(complete) > 512:
        veto('CAUSAL_DECISION_LIMIT')
        complete = set()
    result['effectiveCompleteNodeIds'] = sorted(complete)
    result['identitySafe'] = not reasons
    return result


def prefix_before_repair(start, end, zone_start, zone_end, anomaly):
    return zone_start <= start < end < anomaly < zone_end
