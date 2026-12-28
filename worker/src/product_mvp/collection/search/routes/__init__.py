"""Offline route contract. No route in this slice has complete absence power."""
import re
from urllib.parse import quote, unquote, urlsplit

from ...sitemap import NON_HTML_EXTENSIONS
from ..passport import robots_allows


class Route:
    absencePower = 'NONE'
    evidenceCeiling = 'CANDIDATE'

    def __init__(self, name, cost):
        self.name, self.cost = name, cost

    def applicable(self, passport):
        if self.name == 'url_form':
            return passport['urlForm'] is not None and passport['urlForm'].get('state') == 'CONFIRMED'
        if self.name in ('sitemap_part_path', 'sitemap_tokens'):
            return passport['sitemap'].get('state') == 'CONFIRMED' and bool(passport['sitemap']['verifiedUrls'])
        if self.name == 'site_search_get':
            return any(form.get('state') == 'CONFIRMED' for form in passport['searchForms'])
        return False

    def candidates(self, passport, part):
        if not self.applicable(passport):
            return []
        urls = []
        if self.name == 'url_form':
            form = passport['urlForm']
            token = part.lower() if form['case'] == 'lower' else part.upper() if form['case'] == 'upper' else part
            urls = [form['template'].replace('{part}', token)]
        elif self.name in ('sitemap_part_path', 'sitemap_tokens'):
            for url in passport['sitemap']['urls']:
                path = urlsplit(url).path
                if unquote(path).lower().endswith(NON_HTML_EXTENSIONS):
                    continue
                if self.name == 'sitemap_part_path':
                    segments = path.strip('/').split('/')
                    match = any(s.casefold() == part.casefold() for s in segments)
                else:
                    match = bool(re.search(r'(?<![A-Za-z0-9])' + re.escape(part) + r'(?![A-Za-z0-9-])', path, re.I))
                if match:
                    urls.append(url)
        elif self.name == 'site_search_get':
            urls = [form['template'].replace('{part}', quote(part, safe='')) for form in passport['searchForms'] if form.get('state') == 'CONFIRMED']
        return list(dict.fromkeys(u for u in urls if robots_allows(passport, u)))[:3]


ROUTES = tuple(Route(name, cost) for cost, name in enumerate(('url_form', 'sitemap_part_path', 'sitemap_tokens', 'site_search_get', 'catalog_feed', 'pdf_catalog_hint', 'nav'), 1))
