"""Extract the reviewed AL30 description prefix from the exact retained page."""
from hashlib import sha256

from .html_causal_policy import FORMATTING, VERSION, prefix_before_repair
from .html_extract import HtmlExtractionOptions, _DOM, _Limit, _decode, html_extract


_REVIEWED_DESCRIPTION_CAPTURE = 'dc9953fdee004ceab5dcb776ac99496e85ab53977281836af123d28602cc880a'
_REVIEWED_PREFIX = (32132, 32966)
_REVIEWED_CUTOFF = 33021


def reviewed_description_prefix(body, source, decision):
    """Derive the reviewed 2003 prefix without altering persisted observations."""
    if (not decision or source['bodySha256'] != _REVIEWED_DESCRIPTION_CAPTURE
            or source['captureOriginalSha256'] != _REVIEWED_DESCRIPTION_CAPTURE
            or source['captureRef'].get('sourceUrl') != 'https://www.americanlube.com/item/2003/'
            or decision.get('identitySafe') is not True):
        return None
    if sha256(body).hexdigest() != _REVIEWED_DESCRIPTION_CAPTURE:
        return None
    text, _ = _decode(body, source['captureRef'].get('declaredEncoding'))
    nodes = source['dom']['nodes']
    product = nodes[decision['productNodeId']]['locator']
    start, end = _REVIEWED_PREFIX
    zones = [span for span in decision['valueHoldSpans'] if span['start'] < end and start < span['end']]
    if len(zones) != 1 or zones[0]['reason'] != 'CAUSAL_LOCAL_REPAIR':
        return None
    zone = zones[0]
    if product['endStatus'] != 'EXPLICIT_END_TAG' or not product['start'] <= zone['start'] < zone['end'] <= product['end']:
        return None
    nonmaterial_boundaries = {item['gapIndex'] for item in decision['gapDecisions']
        if item['decision'] == 'NONMATERIAL' and item['reason'] == 'CAUSAL_SYNTHETIC_TEXT_BOUNDARY'}
    malformed = text.find('<a href"=/item/tim-2000-2/', zone['start'], zone['end'])
    anomalies = [gap['offset'] for index, gap in enumerate(source['gaps'])
                 if index not in nonmaterial_boundaries and type(gap.get('offset')) is int
                 and zone['start'] <= gap['offset'] < zone['end']]
    anomalies.extend(node['locator']['start'] for node in nodes if node['tag'] in FORMATTING
                     and node['locator']['endStatus'] == 'IMPLICIT_END_REPAIR'
                     and zone['start'] <= node['locator']['start'] < node['locator']['end'] <= zone['end'])
    cutoff = min([malformed, *anomalies])
    if cutoff != _REVIEWED_CUTOFF or not prefix_before_repair(start, end, zone['start'], zone['end'], cutoff):
        return None
    descriptions = [item for item in source['observations']
                    if item.get('channel') == 'microdata' and item.get('rawLabel') == 'description'
                    and item.get('locator', {}).get('nodeId') == zone['node']
                    and item.get('contentRole') == 'CANDIDATE_SOURCE_CONTENT' and not item.get('hiddenSignals')]
    if len(descriptions) != 1:
        return None
    source_slice = text[start:end]
    section = _DOM(source_slice, HtmlExtractionOptions.from_value(source['options']),
                   boundary_text=True, causal_policy=VERSION)
    try:
        section.feed(source_slice)
        section.close()
        section.finish()
    except (_Limit, ValueError, AssertionError, RecursionError):
        return None
    raw = section.text(0).strip()
    original = descriptions[0].get('rawValue')
    if section.losses or not raw or not isinstance(original, str) or raw not in original:
        return None
    return {'start': start, 'end': end, 'cutoff': cutoff, 'nodeId': zone['node'], 'rawText': raw}


def replay_reviewed_description(document):
    capture = {'sha256': document.sha256, 'sourceUrl': document.final_url,
               'mediaType': document.content_type}
    extraction = html_extract(document.body, capture, 'AL30 reviewed description prefix', causal_policy=VERSION)
    return reviewed_description_prefix(document.body, extraction, extraction.get('htmlCausalPolicy'))
