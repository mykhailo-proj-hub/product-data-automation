"""Pure interpretation of retained domain captures; never fetches a URL."""
import base64
import hashlib
import json
import math
import re
from html.parser import HTMLParser
from urllib.parse import urlencode, urljoin, urlsplit
from xml.etree import ElementTree

from ..robots import robots_response
from .confirmation import confirm_product

USER_AGENT = 'ProductMVPCollector'
PART = re.compile(r'[A-Za-z0-9][A-Za-z0-9-]*\Z', re.ASCII)


def same_origin(origin, url):
    a, b = urlsplit(origin), urlsplit(url)
    return b.scheme == a.scheme and b.netloc == a.netloc and not b.username


def _robots(capture, user_agent):
    result = {'state': 'BLOCKED', 'rules': [], 'crawlDelayMilliseconds': None, 'sitemaps': [], 'response': None}
    if not capture:
        return result
    response = robots_response(capture['status'], capture['body'], user_agent,
                               complete=capture.get('bodyComplete', True))
    result['response'] = {'status': capture['status'], 'bodyBase64': base64.b64encode(capture['body']).decode('ascii'),
                          'complete': capture.get('bodyComplete', True)}
    result['reason'] = response.reason
    if response.state == 'NO_RULES':
        result['state'] = 'NO_RULES'
        return result
    if response.state != 'RULES':
        return result
    result['rules'] = [{'allow': rule.allow, 'path': rule.pattern} for rule in response.policy.rules]
    # These extension records are metadata only. Permission always comes from
    # the existing RFC parser below, including its normalization and limits.
    groups, agents, delays, seen_rule = [], [], [], False
    for line in capture['body'].decode('utf-8-sig', errors='replace').splitlines():
        key, sep, value = line.split('#', 1)[0].partition(':')
        if not sep:
            continue
        key, value = key.strip().lower(), value.strip()
        if key == 'sitemap':
            result['sitemaps'].append(value)
        elif key == 'user-agent':
            if seen_rule:
                groups.append((agents, delays)); agents, delays, seen_rule = [], [], False
            if value == '*' or re.fullmatch(r'[A-Za-z_-]+', value):
                agents.append(value.lower())
        elif key in ('allow', 'disallow') and agents:
            seen_rule = True
        elif key == 'crawl-delay' and agents:
            try:
                delay = float(value)
                if math.isfinite(delay) and delay >= 0:
                    delays.append(math.ceil(delay * 1000))
            except ValueError:
                pass
    groups.append((agents, delays))
    selected = [values for names, values in groups if user_agent.lower() in names]
    if not selected:
        selected = [values for names, values in groups if '*' in names]
    result['crawlDelayMilliseconds'] = max((v for values in selected for v in values), default=None)
    result['state'] = 'ALLOW'
    if any(rule.pattern == '/' and not rule.allow for rule in response.policy.rules):
        result['state'] = 'DENY'
    return result


def robots_allows(passport, url):
    if not same_origin(passport['origin'], url):
        return False
    try:
        from .compact_robots import FORMAT as COMPACT_ROBOTS, decode as compact_robots
        if passport['robots'].get('format') == COMPACT_ROBOTS:
            return compact_robots(passport['robots'], passport['userAgent']).allowed(url)
        evidence = passport['robots']['response']
        if evidence is None:
            return False
        body = base64.b64decode(evidence['bodyBase64'], validate=True)
        return robots_response(evidence['status'], body, passport['userAgent'],
                               complete=evidence['complete']).allowed(url)
    except (KeyError, ValueError, TypeError):
        return False


class _Page(HTMLParser):
    def __init__(self, text):
        super().__init__(convert_charrefs=True)
        self.canonicals, self.ids, self.forms, self.opens, self.ld = [], [], [], [], []
        self.links, self.anchor = [], None
        self.form, self.script, self.id_text = None, None, None
        self.owners = []
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        owner = self.owners[-1][1] if self.owners else False
        visible = (self.owners[-1][2] if self.owners else True) and tag not in ('script', 'style', 'template', 'noscript') and 'hidden' not in a and (a.get('aria-hidden') or '').lower() != 'true' and not re.search(r'display\s*:\s*none|visibility\s*:\s*hidden', (a.get('style') or ''), re.I)
        if 'itemscope' in a:
            owner = any(value.rstrip('/').endswith('/Product') for value in a.get('itemtype', '').split())
        if tag not in ('area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr'):
            self.owners.append((tag, owner, visible))
        if tag == 'a' and visible and a.get('href'):
            self.anchor = [a['href'], '']
        if tag == 'link' and 'canonical' in a.get('rel', '').lower().split():
            self.canonicals.append(a.get('href', ''))
        if owner and a.get('itemprop', '').lower() == 'productid' and a.get('content'):
            self.ids.append(a['content'].strip())
        if owner and a.get('itemprop', '').lower() == 'productid' and not a.get('content'):
            self.id_text = [tag, '']
        if tag == 'link' and a.get('type', '').lower() == 'application/opensearchdescription+xml':
            self.opens.append(a.get('href', ''))
        if tag == 'form':
            self.form = {'method': a.get('method', 'get').lower(), 'action': a.get('action', ''), 'inputs': []}
        if tag == 'input' and self.form is not None:
            self.form['inputs'].append(a)
        if tag == 'script' and a.get('type', '').lower() == 'application/ld+json':
            self.script = ''

    def handle_data(self, data):
        if self.anchor is not None and (not self.owners or self.owners[-1][2]):
            self.anchor[1] += data
        if self.script is not None:
            self.script += data
        if self.id_text is not None:
            self.id_text[1] += data

    def handle_endtag(self, tag):
        if tag == 'a' and self.anchor is not None:
            self.links.append((self.anchor[0], self.anchor[1].strip()))
            self.anchor = None
        for index in range(len(self.owners) - 1, -1, -1):
            if self.owners[index][0] == tag:
                del self.owners[index:]
                break
        if self.id_text is not None and tag == self.id_text[0]:
            self.ids.append(self.id_text[1].strip())
            self.id_text = None
        if tag == 'form' and self.form is not None:
            self.forms.append(self.form); self.form = None
        if tag == 'script' and self.script is not None:
            try:
                self.ld.append(json.loads(self.script))
            except (ValueError, TypeError):
                pass
            self.script = None


def _objects(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _objects(child)
    elif isinstance(value, list):
        for child in value:
            yield from _objects(child)


def _platform(text):
    # Separate static signals, not repetitions of one token.
    rules = {'SHOPIFY': [r'cdn\.shopify\.com', r'Shopify\.shop\s*=', r'/cdn/shop/'],
             'WORDPRESS': [r'/wp-content/', r'/wp-includes/', r'name=[\"\']generator[\"\'][^>]+WordPress'],
             'WOOCOMMERCE': [r'woocommerce(?:-|\.min|/)', r'wp-json/wc/', r'wp-json/wp/v2/product'],
             'MAGENTO': [r'/static/version\d+', r'"Magento_', r'mage/cookies'],
             'TYPO3': [r'/typo3temp/', r'/typo3conf/', r'content="TYPO3'],
             'ODOO': [r'odoo\.__', r'/web/assets/', r'data-website-id='],
             'WIX': [r'static\.wixstatic\.com', r'"wixBiSession"', r'content="Wix\.com']}
    detected = [(name, [pattern for pattern in patterns if re.search(pattern, text, re.I)]) for name, patterns in rules.items()]
    detected = [(name, signals) for name, signals in detected if len(signals) >= 2]
    if len(detected) == 2 and {n for n, _ in detected} == {'WORDPRESS', 'WOOCOMMERCE'}:
        detected = [(n, s) for n, s in detected if n == 'WOOCOMMERCE']
    return {'name': detected[0][0], 'indicators': detected[0][1]} if len(detected) == 1 else {'name': 'UNKNOWN', 'indicators': []}


def _infer_pairs(origin, samples):
    options_by_sample = []
    for sample in samples:
        part, canonical = sample['productID'], sample['canonical']
        if not PART.fullmatch(part) or not same_origin(origin, canonical):
            return None
        address = urlsplit(canonical)
        if address.query or address.fragment:
            return None
        options = set()
        for case, token in [('exact', part), ('lower', part.lower()), ('upper', part.upper())]:
            # A whole path segment, in one observed position, prevents prefixes
            # such as 2003 from supplying evidence for 2003-BOX.
            segments = address.path.split('/')
            positions = [i for i, segment in enumerate(segments) if segment == token]
            if len(positions) == 1:
                segments[positions[0]] = '{part}'
                options.add((origin + '/'.join(segments), case))
        options_by_sample.append(options)
    if len({s['productID'] for s in samples}) < 2:
        return None
    common = set.intersection(*options_by_sample)
    if len({template for template, _ in common}) != 1:
        return None
    template = next(iter(common))[0]
    case = next(c for c in ('exact', 'lower', 'upper') if (template, c) in common)
    return {'template': template, 'case': case, 'samples': samples}


def _listing_form(origin, links):
    groups = {}
    for sample in links:
        address = urlsplit(sample['canonical'])
        if address.query or address.fragment:
            continue
        segments = address.path.split('/')
        position = len(segments) - 2 if segments[-1] == '' else len(segments) - 1
        if position < 1 or not segments[position]:
            continue
        segments[position] = '{part}'
        key = '/'.join(segments)
        group = groups.setdefault(key, [])
        if not any(s['productID'] == sample['productID'] and s['canonical'] == sample['canonical'] for s in group):
            group.append(sample)
    forms = [form for samples in groups.values() if (form := _infer_pairs(origin, samples))]
    if not forms:
        return None
    support = max(len({s['productID'] for s in form['samples']}) for form in forms)
    best = [form for form in forms if len({s['productID'] for s in form['samples']}) == support]
    return best[0] if len(best) == 1 else None


def _url_form(origin, pages):
    links = []
    for capture, page in pages:
        if capture.get('evidenceRole', 'DISCOVERY') != 'DISCOVERY':
            continue
        ref = capture.get('captureRef', capture['url'])
        for href, text in page.links:
            url = urljoin(capture['url'], href)
            if PART.fullmatch(text) and same_origin(origin, url):
                sample = {'productID': text, 'canonical': url, 'captureRef': ref, 'kind': 'VISIBLE_LINK'}
                if sample not in links:
                    links.append(sample)
    hypothesis = _listing_form(origin, links)
    if hypothesis is None:
        return None
    hypothesis.update(state='HYPOTHESIS', confirmations=[])
    selected = {sample['canonical']: sample for sample in hypothesis['samples']}
    confirmations = []
    for capture, page in pages:
        # Held-out pages never supply identity or confirmation, regardless of
        # how convincingly their bodies resemble the selected product.
        if capture.get('evidenceRole', 'DISCOVERY') not in ('DISCOVERY', 'CONFIRMATION'):
            continue
        sample = selected.get(capture['url'])
        if sample is None:
            continue
        if len(set(page.canonicals)) != 1 or urljoin(capture['url'], page.canonicals[0]) != sample['canonical']:
            return hypothesis
        part = sample['productID']
        token = part.lower() if hypothesis['case'] == 'lower' else part.upper() if hypothesis['case'] == 'upper' else part
        if hypothesis['template'].replace('{part}', token) != capture['url']:
            return hypothesis
        proof = confirm_product(capture, part, origin)
        if proof is None or proof['decision'] != 'ACCEPTED':
            return hypothesis
        confirmations.append({'productID': part, 'canonical': sample['canonical'],
            'captureRef': capture.get('captureRef', capture['url']), 'kind': 'EXACT_PRODUCT', **proof})
    if len({sample['productID'].casefold() for sample in confirmations}) >= 2:
        hypothesis.update(state='CONFIRMED', confirmations=confirmations)
    return hypothesis



class _NoDtdTreeBuilder(ElementTree.TreeBuilder):
    def doctype(self, name, pubid, system):
        # Reject the declaration itself, including UTF-16 and external DTDs,
        # before ElementTree can construct any entity-expanded sitemap tree.
        raise ValueError('Sitemap DTD or entity declaration is forbidden')


def build_passport(origin, captures, *, user_agent=USER_AGENT):
    origin = origin.rstrip('/')
    if urlsplit(origin).scheme not in ('https', 'http') or not urlsplit(origin).hostname or urlsplit(origin).path:
        raise ValueError('Expected an HTTP(S) origin')
    captures = [c for c in captures if same_origin(origin, c['url'])]
    robots_capture = next((c for c in captures if urlsplit(c['url']).path.endswith('/robots.txt')), None)
    robots = _robots(robots_capture, user_agent)
    p = {'format': 'M02_DOMAIN_PASSPORT_V1', 'origin': origin, 'userAgent': user_agent, 'robots': robots,
         'effectiveIntervalMilliseconds': max(5050, robots['crawlDelayMilliseconds'] or 0),
         'state': 'BLOCKED' if robots['state'] in ('BLOCKED', 'DENY') else 'PROPOSED',
         'platform': {'name': 'UNKNOWN', 'indicators': []}, 'urlForm': None, 'searchForms': [],
         'sitemap': {'state': 'UNCONFIRMED', 'probeUrls': [], 'verifiedUrls': [], 'urls': []},
         'derivedFromCaptures': [{'ref': c.get('captureRef', c['url']), 'sha256': hashlib.sha256(c['body']).hexdigest(), 'evidenceRole': c.get('evidenceRole', 'DISCOVERY')} for c in captures]}
    if any(c['status'] in (401, 403, 429) or c['status'] >= 500 for c in captures if c is not robots_capture):
        p['state'] = 'BLOCKED'
    if p['state'] == 'BLOCKED':
        return p
    texts, pages = [], []
    for c in captures:
        if c['status'] != 200 or not c.get('bodyComplete', True) or not robots_allows(p, c['url']):
            continue
        text = c['body'].decode('utf-8', errors='replace')
        if re.search(r'<(?:!doctype\s+html|html)\b', text, re.I):
            texts.append(text); pages.append((c, _Page(text)))
    combined = '\n'.join(texts)
    p['platform'] = _platform(combined)
    if robots_capture and re.search(r'agents\.md|agent instructions|UCP/MCP', robots_capture['body'].decode('utf-8', errors='replace'), re.I):
        p['state'] = 'POLICY_REVIEW'
    p['urlForm'] = _url_form(origin, pages)
    probes = list(dict.fromkeys(robots['sitemaps'] + [origin + '/sitemap.xml', origin + '/sitemap_index.xml']))
    p['sitemap']['probeUrls'] = [u for u in probes if robots_allows(p, u)]
    for c in captures:
        if c['url'] not in p['sitemap']['probeUrls'] or c['status'] != 200 or not c.get('bodyComplete', True):
            continue
        try:
            parser = ElementTree.XMLParser(target=_NoDtdTreeBuilder())
            root = ElementTree.fromstring(c['body'], parser=parser)
        except (ElementTree.ParseError, ValueError):
            continue
        namespace, _, local = root.tag.rpartition('}')
        if local not in ('urlset', 'sitemapindex') or namespace not in ('{http://www.sitemaps.org/schemas/sitemap/0.9', '{https://www.sitemaps.org/schemas/sitemap/0.9', ''):
            continue
        p['sitemap']['verifiedUrls'].append(c['url'])
        p['sitemap']['state'] = 'CONFIRMED'
        if local == 'urlset':
            prefix = namespace + '}' if namespace else ''
            for entry in root.findall(prefix + 'url'):
                for el in entry.findall(prefix + 'loc'):
                    if not len(el) and el.text and robots_allows(p, el.text.strip()):
                        p['sitemap']['urls'].append(el.text.strip())
    for c, page in pages:
        templates = []
        for value in page.ld:
            for obj in _objects(value):
                if obj.get('@type') == 'SearchAction':
                    target = obj.get('target', '')
                    method = target.get('httpMethod', 'GET') if isinstance(target, dict) else 'GET'
                    target = target.get('urlTemplate', '') if isinstance(target, dict) else target
                    if isinstance(target, str) and '{search_term_string}' in target and str(obj.get('httpMethod', method)).upper() == 'GET':
                        templates.append((target.replace('{search_term_string}', '{part}'), 'SEARCH_ACTION'))
        for form in page.forms:
            query = [a for a in form['inputs'] if a.get('name') and (a.get('type') == 'search' or a['name'] in ('q', 's', 'query', 'term', 'search'))]
            if form['method'] == 'get' and len(query) == 1:
                action = urljoin(c['url'], form['action'])
                if not urlsplit(action).query:
                    fixed = [(a['name'], a.get('value', '')) for a in form['inputs'] if a.get('type') == 'hidden' and a.get('name')]
                    query_string = urlencode([(query[0]['name'], '{part}')] + fixed).replace('%7Bpart%7D', '{part}')
                    templates.append((action + '?' + query_string, 'GET_FORM'))
        for link in page.opens:
            address = urljoin(c['url'], link)
            for oc in captures:
                if oc['url'] != address or oc['status'] != 200 or not oc.get('bodyComplete', True) or not robots_allows(p, address):
                    continue
                try:
                    root = ElementTree.fromstring(oc['body'])
                except ElementTree.ParseError:
                    continue
                if root.tag.rsplit('}', 1)[-1] != 'OpenSearchDescription':
                    continue
                for el in root.iter():
                    if el.tag.rsplit('}', 1)[-1] == 'Url' and el.get('method', 'GET').upper() == 'GET' and el.get('type') == 'text/html':
                        template = el.get('template', '')
                        if '{searchTerms}' in template:
                            templates.append((template.replace('{searchTerms}', '{part}'), 'OPENSEARCH'))
        for template, source in templates:
            template = urljoin(c['url'], template)
            if template.count('{part}') == 1 and '{' not in template.replace('{part}', '') and robots_allows(p, template.replace('{part}', 'probe')):
                # A form describes a query URL. A retained canary must prove its behavior.
                entry = {'state': 'HYPOTHESIS', 'template': template, 'source': source, 'captureRef': c.get('captureRef', c['url'])}
                if entry not in p['searchForms']:
                    p['searchForms'].append(entry)
    return p
