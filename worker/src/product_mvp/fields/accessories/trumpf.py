"""Source-grounded TRUMPF model/card observations, not blanket applicability.

Mixed Accessories/Consumables cards supply discovery tokens, not labelled MPN
identity. Model equality does not prove kit contents or NOT_INCLUDED. All raw
observations remain in the existing capture and canonical proof fingerprint.
"""
import re
from urllib.parse import urlsplit

from product_mvp.fields.accessories.html import _DOM, _Node, _identity_text, _sound
from product_mvp.fields.box_qty import digest

VERSION = 'TRUMPF_CATALOG_OBSERVATIONS_V4'
MODEL_BINDING_VERSION = 'EXACT_ORDER_MODEL_OBSERVATION_V1'
CANDIDATE_BINDING_VERSION = 'EXACT_ORDER_CANDIDATE_IDENTITY_V1'
_HTML_MODEL = re.compile(r'TruTool ([A-Z]+ [0-9]+) (12V|18V) LiHD rechargeable battery')
_PDF_MODEL = re.compile(r'TruTool ([A-Z]+ [0-9]+) LiHD battery (12V|18V)')
_SECTIONS = {'Accessories': ('tab-tabAccessories', 'MIXED_ACCESSORIES_CONSUMABLES'),
             'Scope of delivery': ('tab-tabDeliveryscope', 'MODEL_INCLUDED_UNVERIFIED_SOLD_UNIT')}
_QUANTITY = re.compile(r'(?:[0-9]+ (?:units?|pieces?|sets?)|set of [0-9]+|[0-9]+ ml)'
                       r'(?: \((DE/CH|DE|GB|USA)\))?', re.I)
_INTRO = {'Find the right consumables and accessories for your machine here.',
          'The following consumables and the corresponding accessories are included in the scope of delivery.'}


def _classes(n):
    return set(n.attrs.get('class', '').split())


def _editable(n):
    return 'contenteditable' in n.attrs and n.attrs['contenteditable'].strip().casefold() != 'false'


def _ancestors(n):
    while n.parent is not None:
        n = n.parent
        yield n


def _text_atoms(node):
    for n in [node, *node.descendants()]:
        for c in n.children:
            if isinstance(c, str) and c.strip():
                yield {'locator': n.locator(), 'text': ' '.join(c.split()), 'hidden': n.hidden}


def observe(body, source_url):
    url = urlsplit(source_url)
    if url.scheme != 'https' or url.hostname != 'www.trumpf.com' or url.username:
        return None
    if len(body) > 8*1024*1024:
        return None
    try:
        dom = _DOM(); dom.feed(body.decode('utf-8-sig', errors='strict')); dom.close()
    except (UnicodeDecodeError, ValueError):
        return None
    relevant = [n for n in dom.nodes if n.tag == 'ux-tab' and n.attrs.get('name') in _SECTIONS]
    if not relevant:
        return None
    out = {'version': VERSION, 'model': None, 'sections': [], 'downloads': [],
           'excludedDownloads': [], 'issues': [],
           'purpose': 'DISCOVERY_AND_MODEL_IDENTITY_ONLY_NOT_RELATION_APPROVAL'}
    headings = [n for n in dom.nodes if n.tag == 'h1']
    if len(headings) == 1 and _identity_text(headings[0]):
        h = headings[0]; match = _HTML_MODEL.fullmatch(h.text())
        if match:
            out['model'] = {'name': match[1], 'voltage': match[2], 'technology': 'LiHD',
                            'locator': h.locator(), 'quote': h.text()}
    if out['model'] is None:
        out['issues'].append('TRUMPF_MODEL_HEADING_UNVERIFIED')
    from product_mvp.fields.accessories.trumpf_forms import observe as observe_forms
    out['saleFormStatements'] = observe_forms(dom, out['model'])
    from product_mvp.fields.accessories.trumpf_relations import observe_compatibility
    out['powerCompatibilityStatements'] = observe_compatibility(dom, out['model'])
    for tab in relevant:
        expected, kind = _SECTIONS[tab.attrs['name']]
        section = {'locator': tab.locator(), 'name': tab.attrs['name'], 'kind': kind,
                   'cards': [], 'accounting': [], 'issues': [], 'status': 'OBSERVED'}
        if tab.attrs.get('tab-id') != expected or not _sound(tab) or tab.hidden:
            section['issues'].append('TRUMPF_TAB_STRUCTURE_UNVERIFIED')
        from product_mvp.fields.accessories.trumpf_forms import _scope_signal
        if any(_scope_signal(n) or _editable(n) for n in _ancestors(tab)):
            section['issues'].append('TRUMPF_UNPARSED_SECTION_ANCESTOR_ATTRIBUTES')
        nodes = [tab, *tab.descendants()]
        all_cards = [n for n in nodes if 'block' in _classes(n) and 'u-shadow' in _classes(n)]
        card_ids = {n.order for n in all_cards}
        cards = [n for n in all_cards if not any(a.order in card_ids for a in _ancestors(n))]
        if not cards:
            section['issues'].append('TRUMPF_NO_CARD_ENUMERATION')
        owned = set()
        for card in cards:
            descendants = [card, *card.descendants()]
            owned.update(n.order for n in descendants)
            item = {'locator': card.locator(), 'name': '', 'nameLocator': None,
                    'quote': card.text(), 'candidateTokens': [], 'issues': [],
                    'rawText': list(_text_atoms(card)), 'semanticClass': 'UNRESOLVED',
                    'identityStatus': 'UNVERIFIED', 'inclusionStatus': 'UNVERIFIED'}
            if any(not _sound(n) or n.hidden for n in descendants):
                item['issues'].append('TRUMPF_HIDDEN_OR_MALFORMED_CARD')
            nested = any(n is not card and n.order in card_ids for n in descendants)
            if nested:
                item['issues'].append('TRUMPF_NESTED_CARD_UNRESOLVED')
            names = [n for n in descendants if 'title-normal-bold' in _classes(n)
                     or {'text-tiny','u-uppercase','u-block'} <= _classes(n)]
            if len(names) == 1:
                item.update(name=names[0].text(), nameLocator=names[0].locator())
            else:
                item['issues'].append('TRUMPF_CARD_NAME_UNVERIFIED')
            for n in descendants:
                signals = {k:v for k,v in n.attrs.items() if v and (k in {'alt','title','aria-label','aria-describedby','data-sku','data-product-id'}
                           or k.startswith('data-') and k not in {'data-src','data-srcset','data-same-height'})}
                if signals:
                    item['issues'].append('TRUMPF_UNPARSED_CARD_ATTRIBUTES')
                    section['accounting'].append({'locator':n.locator(),'state':'UNRESOLVED','attributes':signals})
                if n.tag in {'a','button','input','select','textarea','iframe','object','embed','script','style'} or _editable(n):
                    item['issues'].append('TRUMPF_UNPARSED_CARD_CONTROL')
                if 'block-content-text' not in _classes(n) or 'u-color-gray-paragraph' not in _classes(n):
                    continue
                children = [c for c in n.children if isinstance(c, _Node)]
                # These physical spans are observed order-number slots. They
                # are not an independent manufacturer-labelled identity proof.
                if len(children) == 2 and all(c.tag == 'span' and not list(c.descendants()) for c in children):
                    quantity, token = (c.text() for c in children)
                    match = _QUANTITY.fullmatch(quantity)
                    direct_text = any(isinstance(c,str) and c.strip() for c in n.children)
                    if match and token and not direct_text and not nested:
                        item['candidateTokens'].append({'rawToken': token, 'quantityLabel': quantity,
                            'marketLabel': match[1] or '', 'locator': children[1].locator(),
                            'quantityLocator': children[0].locator(), 'identityProven': False})
                    else:
                        item['issues'].append('TRUMPF_ORDER_SLOT_UNPARSED')
            item['issues'] = sorted(set(item['issues']))
            section['cards'].append(item)
            section['accounting'].append({'locator':card.locator(),'state':'OBSERVED_NOT_SEMANTICALLY_RESOLVED',
                                          'rawTextSha256':digest(item['rawText'])})
        for n in nodes:
            if n.order in owned:
                continue
            for atom in _text_atoms_shallow(n):
                state = 'PARSED_SCOPE_LABEL' if atom['text'] in _INTRO else 'UNRESOLVED'
                section['accounting'].append({**atom, 'state':state})
                if state == 'UNRESOLVED':
                    section['issues'].append('TRUMPF_UNPARSED_SECTION_CONTENT')
            meaningful = {k:v for k,v in n.attrs.items() if v and (k in {'alt','title','aria-label','aria-describedby','data-sku','data-product-id'}
                          or k.startswith('data-') and k not in {'data-tracking-context','data-tracking-value'})}
            if meaningful or _editable(n):
                section['accounting'].append({'locator':n.locator(),'state':'UNRESOLVED','attributes':meaningful})
                section['issues'].append('TRUMPF_UNPARSED_SECTION_ATTRIBUTES')
        section['issues'] = sorted(set(section['issues']))
        out['sections'].append(section)
    if len({s['name'] for s in out['sections']}) != len(out['sections']):
        out['issues'].append('TRUMPF_DUPLICATE_MODEL_SECTION')
    for wrapper in [n for n in dom.nodes if 'block-marginal-download' in _classes(n)]:
        if any(n.tag in {'nav','footer'} or n.attrs.get('role','').casefold() == 'navigation'
               for n in _ancestors(wrapper)):
            out['excludedDownloads'].append({'locator':wrapper.locator(), 'quote':wrapper.text(),
                                             'reason':'NAVIGATION_NOT_MODEL_SUPPORT'})
            continue
        nodes = [wrapper, *wrapper.descendants()]
        links = [n for n in nodes if n.tag == 'a' and 'download' in n.attrs]
        if len(links) != 1:
            out['issues'].append('TRUMPF_DOWNLOAD_UNVERIFIED'); continue
        link = links[0]
        labels = [n for n in dom.nodes if n.attrs.get('id') and n.attrs.get('id') == link.attrs.get('aria-labelledby')]
        if (len(labels) != 1 or not any(labels[0] is n for n in nodes) or not _sound(link) or not _sound(labels[0])
                or not labels[0].text() or list(labels[0].descendants())
                or not urlsplit(link.attrs.get('href','')).path.lower().endswith('.pdf')):
            out['issues'].append('TRUMPF_DOWNLOAD_UNVERIFIED'); continue
        out['downloads'].append({'rawHref':link.attrs['href'], 'locator':link.locator(),
            'label':labels[0].text(),'labelLocator':labels[0].locator(), 'wrapperLocator':wrapper.locator()})
    out['issues'] = sorted(set(out['issues']))
    return out


def _text_atoms_shallow(n):
    return [{'locator':n.locator(),'text':' '.join(c.split()),'hidden':n.hidden}
            for c in n.children if isinstance(c,str) and c.strip()]


def model_bindings(captures, part_number, owner):
    """Bound exact order -> model observation, never all-model/kit inheritance.

    Called only after capture re-verification. Includes field hashes so changes
    to PDF conditions or HTML contents stale this read-model even at same label.
    """
    results = []
    for html_field, html_capture in captures:
        observed = html_capture.get('manufacturerObservations') or {}
        model = observed.get('model')
        if observed.get('version') != VERSION or not model or observed.get('issues'):
            continue
        mappings = []
        for pdf_field, pdf_capture in captures:
            if owner(pdf_field) != owner(html_field):
                continue
            for mapping in pdf_capture.get('orderMappings', []):
                if mapping.get('partNumber') != part_number:
                    continue
                mappings.append((mapping,pdf_field))
        # Do not select a convenient match while another current exact order
        # mapping contradicts it. Order mappings are not scoped by model first.
        if len(mappings) != 1:
            continue
        mapping, pdf_field = mappings[0]
        match = _PDF_MODEL.fullmatch(mapping.get('modelLabel',''))
        if (not match or match[1] != model['name'] or match[2] != model['voltage']
                or mapping.get('voltage') != model['voltage']
                or mapping.get('soldUnit') != 'Body only machines'):
            continue
        results.append({'rule':MODEL_BINDING_VERSION, 'status':'OBSERVED_MODEL_IDENTITY_MATCH',
            'partNumber':part_number, 'model':model, 'orderMapping':mapping,
            'html':{'sourceUrl':html_field['sourceUrl'],'sourceSha256':html_field['sourceSha256'],
                    'fieldSha256':digest(html_field)},
            'pdf':{'sourceUrl':pdf_field['sourceUrl'],'sourceSha256':pdf_field['sourceSha256'],
                   'fieldSha256':digest(pdf_field)},
            'relationshipApplicability':'NOT_ESTABLISHED', 'inclusionApplicability':'NOT_ESTABLISHED',
            'marketApplicability':'NOT_ESTABLISHED', 'canAuthorizeValue':False})
    return results


def candidate_identity_bindings(captures, owner):
    """Independent exact order identity, NOT product applicability or S approval.

Called only after the canonical resolver re-verifies every frozen field. Raw
tokens and names remain unchanged; conflicting names do not select a donor.
"""
    from product_mvp.fields.accessories.order_catalog import VERSION as CATALOG_VERSION
    results = []
    for field, capture in captures:
        observed = capture.get('manufacturerObservations') or {}
        if observed.get('version') != VERSION:
            continue
        for section in observed.get('sections', []):
            for card in section['cards']:
                for token in card['candidateTokens']:
                    proofs = [{**p, 'sourceUrl': f['sourceUrl'], 'sourceSha256': f['sourceSha256'],
                               'fieldSha256': digest(f)}
                              for f,c in captures if owner(f) == owner(field)
                              for p in c.get('identities', [])
                              if p['partNumber'] == token['rawToken']
                              and (p.get('orderCatalog') or {}).get('version') == CATALOG_VERSION]
                    names = {p['productName'] for p in proofs}
                    status = ('EXACT_ORDER_IDENTITY' if len(names) == 1 else
                              'AMBIGUOUS_ORDER_IDENTITY' if names else 'IDENTITY_UNVERIFIED')
                    if card.get('issues') or section.get('issues'):
                        status = 'RAW_TOKEN_SCOPE_UNVERIFIED'
                    results.append({'rule': CANDIDATE_BINDING_VERSION, 'status': status,
                        'partNumber': token['rawToken'], 'rawName': card['name'],
                        'sourceUrl': field['sourceUrl'], 'sourceSha256': field['sourceSha256'],
                        'fieldSha256': digest(field), 'sectionLocator': section['locator'],
                        'cardLocator': card['locator'], 'token': token, 'identityProofs': proofs,
                        'relationshipApplicability': 'NOT_ESTABLISHED',
                        'inclusionApplicability': 'NOT_ESTABLISHED', 'canAuthorizeValue': False})
    return results
