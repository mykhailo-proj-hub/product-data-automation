"""Explicit standalone exclusions, joined to an exact body-only order proof.

This is a derived interpretation of a manufacturer sale-form statement, not an
inference from an incomplete packing list. It grants neither compatibility nor
source completeness or S approval. Body-only/standalone is a bounded vocabulary
normalization; no kit or different machine variant may cross that join.
"""
import re

from product_mvp.fields.accessories.html import _Node, _sound, _meaningful
from product_mvp.fields.box_qty import digest

VERSION = 'TRUMPF_STANDALONE_EXCLUSIONS_V1'
STATEMENT = ('All TRUMPF rechargeable battery tools are also available as stand-alone versions, '
             'i.e. without rechargeable batteries and recharger.')
SUFFIX = ' If you already have CAS batteries available, you then have the option to save on resources and cut costs.'
FORM_SIGNAL = re.compile(r'\b(?:stand[-\s]*alone|body[-\s]*only|bare\s+(?:tools?|machines?))\b', re.I)


def paragraph(voltage):
    return (f'The {voltage} rechargeable battery tool has a lightweight design enabling fatigue-free working. '
            'The soft grip ensures safe and low-vibration working. ' + STATEMENT + SUFFIX)


def _scope_signal(node):
    # Tracking describes UI navigation, not product conditions. Unknown data
    # and referenced descriptions are not silently treated as layout metadata.
    return (_meaningful(_Node(node.tag,node.attrs,None,node.order,node.line))
            or bool(node.attrs.get('aria-describedby'))
            or ('contenteditable' in node.attrs and node.attrs['contenteditable'].strip().casefold() != 'false')
            or any(v and k.startswith('data-') and k not in {'data-tracking-context','data-tracking-value'}
                   for k,v in node.attrs.items()))


def observe(dom, model):
    out = {'version': VERSION, 'statements': [], 'issues': [], 'excluded': [], 'unparsedMentions': []}
    if not model:
        return out
    mentions = [n for n in dom.nodes if n.tag == 'p' and FORM_SIGNAL.search(n.text())]
    covered=set()
    for node in mentions:
        ancestors=[]; parent=node.parent
        while parent is not None:
            ancestors.append(parent); parent=parent.parent
        if any(p.tag in {'nav','footer'} or p.attrs.get('role','').lower()=='navigation' for p in ancestors):
            out['excluded'].append({'locator':node.locator(),'reason':'NAVIGATION_NOT_PRODUCT_FORM','quote':node.text()})
            continue
        owner=next((p for p in ancestors if p.tag=='div' and 'block' in p.attrs.get('class','').split()),None)
        covered.update(n.order for n in [node,*node.descendants()])
        expected=paragraph(model['voltage'])
        if (owner is None or node.text()!=expected or owner.text() not in {
                heading+' '+expected for heading in ('Small and handy','Compact and powerful')}
                or any(_scope_signal(n) for n in ancestors)
                or any(not _sound(n) or n.tag not in {'div','p','h2','h3','h4','span','strong','b','em','i','br'}
                    or _scope_signal(n) for n in [owner,*owner.descendants()])):
            out['issues'].append('STANDALONE_STATEMENT_SCOPE_UNVERIFIED')
            out['unparsedMentions'].append({'locator':node.locator(),'quote':node.text(),
                'ownerQuote':owner.text() if owner is not None else None})
            continue
        out['statements'].append({'form':'STANDALONE','excludedKinds':['RECHARGEABLE_BATTERY','RECHARGER'],
            'voltage':model['voltage'],'quote':node.text(),'locator':node.locator(),
            'ownerLocator':owner.locator(),'ownerQuote':owner.text(),'scope':'ALL_TRUMPF_RECHARGEABLE_BATTERY_TOOLS'})
    if len(out['statements']) > 1:
        out['issues'].append('STANDALONE_STATEMENT_AMBIGUOUS')
    for node in dom.nodes:
        if node.order in covered:
            continue
        text=' '.join(c for c in node.children if isinstance(c,str))
        signals={k:v for k,v in node.attrs.items() if k in {'title','aria-label','alt'} and FORM_SIGNAL.search(v)}
        if not FORM_SIGNAL.search(text) and not signals:
            continue
        ancestors=[];parent=node
        while parent is not None:
            ancestors.append(parent);parent=parent.parent
        observation={'locator':node.locator(),'quote':text,'attributes':signals}
        if any(n.tag in {'nav','footer'} or n.attrs.get('role','').lower()=='navigation' for n in ancestors):
            out['excluded'].append({**observation,'reason':'NAVIGATION_NOT_PRODUCT_FORM'})
        else:
            out['issues'].append('STANDALONE_UNPARSED_FORM_MENTION')
            out['unparsedMentions'].append(observation)
    out['issues']=sorted(set(out['issues']))
    return out


def power_kind(identity):
    """Only explicit supported catalogue subjects; no component-name search."""
    name=identity['productName']
    catalog=identity.get('orderCatalog') or {}
    if catalog.get('section')=='Charger and batteries':
        if re.fullmatch(r'Battery (?:12|18)V LiHD [0-9]+(?:\.[0-9]+)? Ah',name):
            return 'RECHARGEABLE_BATTERY'
        if re.fullmatch(r'Charger LG 12V\s*[−–-]\s*36V',name):
            return 'RECHARGER'
    if catalog.get('section')=='Starter Kit':
        match=re.fullmatch(r'Starter-Kit (12|18)V',name)
        if match and catalog.get('description')==f'1x charger LG 12V-36V, 2x battery {match[1]}V LiHD':
            return 'CLOSED_BATTERY_RECHARGER_KIT'
    return None


def derive(captures, model_bindings, candidate_bindings):
    """After archive verification; exact model/order and independent identity required."""
    fields={digest(f):f for f,_ in captures}
    results=[]
    for binding in model_bindings:
        if (binding.get('status')!='OBSERVED_MODEL_IDENTITY_MATCH'
                or binding['orderMapping'].get('soldUnit')!='Body only machines'):
            continue
        field=fields.get(binding['html']['fieldSha256'])
        if field is None:
            continue
        observed=field['value'].get('manufacturerObservations') or {}
        forms=observed.get('saleFormStatements') or {}
        if forms.get('version')!=VERSION or forms.get('issues') or len(forms.get('statements',[]))!=1:
            continue
        statement=forms['statements'][0]
        if statement['voltage']!=binding['model']['voltage']:
            continue
        # A model-level delivery section containing power components is not a
        # proven body-only list; do not silently choose the favourable wording.
        if any(re.search(r'batter(?:y|ies)|recharger|charger',card['name'],re.I)
               for section in observed['sections'] if section['name']=='Scope of delivery' for card in section['cards']):
            continue
        for candidate in candidate_bindings:
            if candidate['fieldSha256']!=digest(field) or candidate['status']!='EXACT_ORDER_IDENTITY':
                continue
            kinds={power_kind(p) for p in candidate['identityProofs']}
            if len(kinds)!=1 or None in kinds:
                continue
            kind=next(iter(kinds))
            proof={'rule':VERSION,'proofKind':'DERIVED','base':binding['partNumber'],
                'candidate':candidate['partNumber'],'state':'NOT_INCLUDED','scope':'EXACT_VARIANT',
                'excludedKind':kind,'quote':statement['quote'],'locator':statement['locator'],
                'saleFormNormalization':{'sourceLabel':'Body only machines','canonical':'STANDALONE'},
                'parents':{'modelOrder':binding,'formStatement':statement,'candidateIdentity':candidate},
                'relationshipApplicability':'NOT_ESTABLISHED','marketApplicability':'NOT_ESTABLISHED',
                'canAuthorizeValue':False}
            results.append((proof,field))
    return list({digest(p):(p,f) for p,f in results}.values())
