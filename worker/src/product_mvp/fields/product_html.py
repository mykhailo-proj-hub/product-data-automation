"""Shared product text and HTML format validation."""
from html import escape
from html.parser import HTMLParser
import re

from product_mvp.fields.text.policy import text_issues, visible_text
from product_mvp.fields.value_format import ExportBlocked


class _ProductHTML(HTMLParser):
    def __init__(self, specification=False):
        super().__init__(convert_charrefs=True)
        self.allowed = {'p', 'strong', 'em', 'ul', 'ol', 'li', 'br'}
        if specification:
            self.allowed |= {'table', 'tbody', 'tr', 'th', 'td'}
        self.stack, self.cells, self.rows = [], 0, 0

    def handle_starttag(self, tag, attrs):
        if tag not in self.allowed or attrs:
            raise ExportBlocked('UNSAFE_PRODUCT_HTML')
        if tag == 'tr':
            self.cells = 0
        if tag in {'td', 'th'}:
            if not self.stack or self.stack[-1] != 'tr':
                raise ExportBlocked('INVALID_SPECIFICATION_TABLE')
            self.cells += 1
        if tag != 'br':
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if tag == 'br':
            return
        if not self.stack or self.stack.pop() != tag:
            raise ExportBlocked('UNBALANCED_PRODUCT_HTML')
        if tag == 'tr':
            if self.cells != 2:
                raise ExportBlocked('SPECIFICATION_REQUIRES_TWO_COLUMNS')
            self.rows += 1

    def handle_comment(self, data):
        raise ExportBlocked('UNSAFE_PRODUCT_HTML')

    def handle_decl(self, decl):
        raise ExportBlocked('UNSAFE_PRODUCT_HTML')


def description_header(name, *, legacy=False):
    return '<p><strong>' + escape(name, quote=legacy) + '</strong></p>'


def description_has_body(value):
    header = re.match(r'^\s*<p><strong>.*?</strong></p>', value, flags=re.DOTALL)
    return bool(visible_text(value[header.end():] if header else value))


def validate_content(values, *, preserved_description=False, approved_name_only_description=False, preserved_fields=frozenset()):
    """preserved_fields are PRESERVE_ONLY columns: their wording is the customer's, only markup safety is checked."""
    preserved_description = preserved_description or 'Description' in preserved_fields
    name_value = values.get('Name', '')
    header = description_header(name_value)
    headers = (header, description_header(name_value, legacy=True))
    name_only = approved_name_only_description and name_value and values.get('Description') == header
    for name, value in values.items():
        problems = [] if name in preserved_fields else text_issues(name, value, (values.get('Brand Name', ''),))
        if name_only and name == 'Description':
            problems = [issue for issue in problems if issue != 'DESCRIPTION_UNDER_16_VISIBLE_CHARACTERS']
        if problems:
            raise ExportBlocked(problems[0])
    if '<' in values.get('Name', '') or '>' in values.get('Name', ''):
        raise ExportBlocked('PLAIN_TEXT_REQUIRED')
    for name in ('Description', 'Specification'):
        value = values.get(name, '')
        if not value:
            continue
        if '<' in re.sub(r'</?[A-Za-z][^<>]*>', '', value):
            raise ExportBlocked('UNBALANCED_PRODUCT_HTML')
        parser = _ProductHTML(specification=name == 'Specification')
        parser.feed(value); parser.close()
        if parser.stack:
            raise ExportBlocked('UNBALANCED_PRODUCT_HTML')
        if name == 'Specification' and (not parser.rows or not value.startswith('<table>') or not value.endswith('</table>')):
            raise ExportBlocked('INVALID_SPECIFICATION_TABLE')
        if name == 'Description' and not preserved_description and (not name_value or not value.startswith(headers)):
            raise ExportBlocked('DESCRIPTION_APPROVED_NAME_REQUIRED')
        if name == 'Description' and not preserved_description and not name_only and not description_has_body(value):
            raise ExportBlocked('DESCRIPTION_BODY_REQUIRED')
