"""User-approved text gates. Never silently repair an approved value."""
import re
from html.parser import HTMLParser

VERSION = 'PRODUCT_TEXT_2026_09_12_V1'
TEXT_FIELDS = {'Name', 'Description', 'Specification'}
KNOWN_TRADE_NAMES = ('Merrill', 'Any Temp', 'Zytel', 'Delrin', 'Ethafoam')
DRAFT_TRANSFORM_VERSION = 'MECHANICAL_TEXT_DRAFT_V1'


def normalize_name_draft(value, identifiers=()):
    """Mechanical editing for new drafts only; protect exact identifier spans."""
    protected = sorted({s for s in identifiers if isinstance(s, str) and s}, key=len, reverse=True)
    pattern = '|'.join(r'(?<![\w-])' + re.escape(s) + r'(?![\w-])' for s in protected)
    parts = re.split('(' + pattern + ')', value) if pattern else [value]
    for i in range(0, len(parts), 2):
        parts[i] = re.sub(r'(?<![\w-])without(?![\w-])', 'w/o', parts[i], flags=re.I)
        parts[i] = re.sub(r'(?<![\w-])with(?![\w-])', 'w/', parts[i], flags=re.I)
        parts[i] = re.sub(r'\s+', ' ', parts[i])
    return ''.join(parts).strip()


class _Visible(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {'script', 'style'}:
            self.hidden += 1
        if tag in {'p', 'br', 'li', 'tr', 'td', 'th'}:
            self.parts.append(' ')

    def handle_endtag(self, tag):
        if tag in {'script', 'style'}:
            self.hidden = max(0, self.hidden - 1)
        if tag in {'p', 'li', 'tr', 'td', 'th'}:
            self.parts.append(' ')

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def visible_text(value):
    parser = _Visible()
    parser.feed(value)
    parser.close()
    return ' '.join(''.join(parser.parts).split())


def text_issues(field, value, brands=()):
    if field not in TEXT_FIELDS or not value:
        return []
    issues = []
    text = visible_text(value)
    if field == 'Name':
        if len(value) > 150:
            issues.append('NAME_OVER_150_CHARACTERS')
        if re.search(r'(?<![\w-])(?:with|without)(?![\w-])', value, re.I):
            issues.append('NAME_REQUIRES_W_ABBREVIATIONS')
    if field == 'Description' and len(text) < 16:
        issues.append('DESCRIPTION_UNDER_16_VISIBLE_CHARACTERS')
    if any(re.search(r'(?<!\w)' + re.escape(b) + r'(?!\w)', text, re.I)
           for b in (*KNOWN_TRADE_NAMES, *brands) if b):
        issues.append('BUYER_TEXT_CONTAINS_BRAND')
    if re.search(r'[®™℠]|https?://|www\.|[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}', text, re.I):
        issues.append('BUYER_TEXT_CONTAINS_TRADEMARK_OR_CONTACT')
    return issues
