"""Stable retained-byte checks shared by BASE packet export and carry-forward."""
import html
import re
import unicodedata
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

VERSION = "product-approver-checks/1"
HOLD_METHOD_MARKERS = ("HOLD", "TRUNCATED", "MIXED_VARIANT")

def norm(text: str) -> str:
    text = unicodedata.normalize("NFKC", html.unescape(text or ""))
    return re.sub(r"\s+", " ", text).strip()


def references_filename(refs: list[str], filename: str) -> bool:
    if not filename:
        return False
    for ref in refs:
        try:
            address = urlsplit(ref)
        except ValueError:
            continue
        if address.scheme in ("", "https", "http") and unquote(address.path.rsplit("/", 1)[-1]) == filename:
            return True
    return False


class VisibleText(HTMLParser):
    SKIP = {"script", "style", "noscript", "template", "svg"}
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
    NAV = {"nav", "header", "footer"}
    TEXT_BREAK = SKIP | NAV | {
        "address", "article", "aside", "blockquote", "body", "br", "caption", "dd",
        "div", "dl", "dt", "fieldset", "figcaption", "figure", "form", "h1", "h2",
        "h3", "h4", "h5", "h6", "head", "hr", "li", "main", "ol", "p", "pre",
        "section", "table", "tbody", "td", "tfoot", "th", "thead", "title", "tr", "ul",
    }

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip = 0
        self.nav = 0
        self.main: list[str] = []
        self.chrome: list[str] = []
        self.title: list[str] = []
        self.in_title = False
        self.refs: list[str] = []
        self.hidden: list[str] = []

    def _text_break(self, tag):
        if tag in self.TEXT_BREAK and not self.skip:
            (self.chrome if self.nav else self.main).append(" ")

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if (self.hidden or 'hidden' in attributes or (attributes.get('aria-hidden') or '').lower() == 'true'
                or re.search(r'(display\s*:\s*none|visibility\s*:\s*hidden)', attributes.get('style') or '', re.I)):
            if not self.hidden:
                self._text_break(tag)
            if tag not in self.VOID:
                self.hidden.append(tag)
            return
        self._text_break(tag)
        if tag in self.SKIP:
            self.skip += 1
        if tag in self.NAV:
            self.nav += 1
        if tag == "title":
            self.in_title = True
        for k, v in attrs:
            if k in ("src", "href", "data-src") and v:
                self.refs.append(v)

    def handle_endtag(self, tag):
        if self.hidden:
            if tag in self.hidden:
                while self.hidden.pop() != tag:
                    pass
                if not self.hidden:
                    self._text_break(tag)
            return
        if tag in self.SKIP and self.skip:
            self.skip -= 1
        if tag in self.NAV and self.nav:
            self.chrome.append(" ")
            self.nav -= 1
        if tag == "title":
            self.in_title = False
        self._text_break(tag)

    def handle_data(self, data):
        if self.hidden:
            return
        if self.in_title:
            self.title.append(data)
        if self.skip:
            return
        (self.chrome if self.nav else self.main).append(data)


def page_view(raw: bytes) -> dict:
    p = VisibleText()
    p.feed(raw.decode("utf-8", errors="replace"))
    return {
        "main": norm("".join(p.main)),
        "chrome": norm("".join(p.chrome)),
        "title": norm(" ".join(p.title)),
        "refs": p.refs,
    }


def token_in(part: str, text: str) -> bool:
    return bool(part) and re.search(r"(?<![A-Za-z0-9])" + re.escape(part) + r"(?![A-Za-z0-9])", text, re.I) is not None


def jpeg_dimensions(data: bytes):
    if data[:2] != b"\xff\xd8":
        return None
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            h = int.from_bytes(data[i + 5:i + 7], "big")
            w = int.from_bytes(data[i + 7:i + 9], "big")
            return w, h
        seg = int.from_bytes(data[i + 2:i + 4], "big")
        i += 2 + seg
    return None


def media_magic(data: bytes) -> str:
    head = data[:8]
    if head[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if head[:4] == b"%PDF":
        return "application/pdf"
    if head[:4] in (b"GIF8",):
        return "image/gif"
    if head[:4] == b"RIFF":
        return "image/webp?"
    return "unknown"


def stem_relation(filename: str, part: str) -> str:
    stem = Path(filename).stem.upper().replace(" ", "")
    p = part.upper()
    if stem == p:
        return "EXACT"
    if stem.startswith(p + "-") or stem.startswith(p + "_") or stem.startswith(p):
        return "PART_PREFIX_WITH_SUFFIX"
    if token_in(part, Path(filename).stem):
        return "CONTAINS_PART"
    return "OTHER"


def on_manufacturer_domain(url: str, source_policy) -> bool:
    """Match the current BASE's enabled OFFICIAL tier without making a request."""
    from product_mvp.collection.http_transport import TransportError, validate_url

    try:
        host = validate_url(url).host
    except TransportError:
        return False
    tiers = source_policy.get("tiers") if isinstance(source_policy, dict) else None
    if not isinstance(tiers, list):
        return False
    official = [t for t in tiers if isinstance(t, dict) and t.get("tier") == "OFFICIAL"]
    if len(official) != 1 or official[0].get("enabled") is not True:
        return False
    domains = official[0].get("domains")
    subdomains = official[0].get("includeSubdomains", False)
    if not isinstance(domains, list) or not isinstance(subdomains, bool):
        return False
    return any(
        isinstance(domain, str) and "." in domain
        and (host == domain or (subdomains and host.endswith("." + domain)))
        for domain in domains
    )


def base_checks(target, part, page, view, source_policy, *, name_candidates=(), alternatives=()):
    """Checks whose inputs are retained bytes, target evidence, or current Name context."""
    kind, label = target['kind'], target['label']
    if kind == 'SOURCE_FACT':
        fact = target.get('fact') or {}
        raw = str(target.get('value', ''))
        value = norm(raw)
        method = str(fact.get('method', ''))
        main = bool(view) and bool(value) and value.lower() in view['main'].lower()
        checks = {
            'factSourceShaMatchesPage': bool(page) and fact.get('sourceSha256') == page['sha256'],
            'factSourceUrlMatchesPage': bool(page) and fact.get('sourceUrl') == page['finalUrl'],
            'normalizedValue': value, 'normalizedLength': len(value),
            'whitespacePadded': raw != raw.strip() or bool(re.search(r'\s{2,}', raw)),
            'valueInMainText': main,
            'valueOnlyInChrome': bool(view) and bool(value) and not main and value.lower() in view['chrome'].lower(),
            'methodHoldMarker': [marker for marker in HOLD_METHOD_MARKERS if marker in method],
            'method': method, 'claimStatus': fact.get('claimStatus'), 'claimScope': fact.get('claimScope'),
            'endsLikeTruncation': bool(re.search(r'(\.\.\.|…|[,;:\-–(]|\b(and|or|the|of|with|for|to))$', value, re.I)),
            'containsHtmlTags': bool(re.search(r'<[a-zA-Z/][^>]*>', raw)),
            'sameFieldAlternatives': [other for other in alternatives if other != value],
        }
        if label == 'Description':
            checks['descriptionEqualsName'] = value in name_candidates
        if label == 'Name':
            checks.update(over150=len(value) > 150, containsPartNumber=token_in(part, value))
        return checks
    if kind == 'FIELD' and label == 'Manuf Link':
        value = str(target.get('value', ''))
        return {'linkEqualsPageFinalUrl': bool(page) and value == page['finalUrl'],
                'linkHttps': value.startswith('https://'),
                'linkOnManufacturerDomain': on_manufacturer_domain(value, source_policy)}
    if kind == 'SOURCE_APPLICABILITY':
        return {'sourceShaMatchesPage': bool(page) and target.get('sourceSha256') == page['sha256'],
                'sourceUrlMatchesPage': bool(page) and target.get('sourceUrl') == page['finalUrl'],
                'targetPartMatchesRow': str(target.get('partNumber', '')) == part}
    if kind == 'IDENTITY':
        return {'identityValueMatchesRow': str(target.get('value', '')) == part}
    return {}


def asset_checks(asset, part, view, blob_sha, data):
    checks = {'role': asset.get('role'), 'filenameRelationToPart': stem_relation(asset.get('filename', ''), part),
              'blobFound': data is not None, 'validationStatus': asset.get('validationStatus'),
              'referencedOnProductPage': bool(view) and references_filename(view['refs'], asset.get('filename', ''))}
    if data is not None:
        mime = media_magic(data)
        checks.update(blobShaVerified=blob_sha == asset.get('sha256'), magicMime=mime,
                      declaredMime=asset.get('mimeType'))
        if mime == 'image/jpeg':
            size = jpeg_dimensions(data)
            checks.update(pixelSize=list(size) if size else None,
                          pixelSizeMatchesDeclared=bool(size) and list(size) == [asset.get('width'), asset.get('height')])
    return checks
