"""Shared strict source DOM parsing and read-only discovery URL guard."""
import re
from urllib.parse import parse_qsl, urlsplit, unquote

from product_mvp.fields.accessories.html import _DOM

def read_only_discovery_url(url):
    parsed = urlsplit(url)
    path = parsed.path
    for _ in range(3):
        path = unquote(path)
    return not (re.search(r'/(?:cart|checkout|account|login|logout)(?:/|$)', path, re.I)
        or any(k.casefold() in {'add', 'add-to-cart', 'action', 'token', 'password', 'email', 'session'}
               for k, _ in parse_qsl(parsed.query)))



class _SearchDOM(_DOM):
    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        names = [key for key, _ in attrs]
        if len(names) != len(set(names)):
            self.nodes[-1].malformed = True



def dom_for(document):
    dom = _SearchDOM()
    dom.feed(document.body.decode('utf-8-sig', errors='strict'))
    dom.close()
    return dom
