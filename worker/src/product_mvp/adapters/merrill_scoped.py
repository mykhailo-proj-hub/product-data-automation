"""Scoped source extraction; raw evidence, never buyer-ready copy."""
import re
import json
from html.parser import HTMLParser
from product_mvp.fields.text.policy import visible_text


class DescriptionParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.depth = 0
        self.active = None
        self.parts = []
        self.descriptions = []
        self.hidden = 0
        self.json_parts = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'script' and self.active is not None and attrs.get('type') == 'application/json':
            self.json_parts = []
        if tag in {'script', 'style', 'template', 'noscript'}:
            self.hidden += 1
        if tag not in {'br', 'img', 'hr', 'input', 'meta', 'link', 'source', 'wbr'}:
            self.depth += 1
        classes = set(attrs.get('class', '').split())
        if self.active is None and not self.hidden and (classes & {'description-component', 'product__description', 'product-description'} or attrs.get('itemprop') == 'description'):
            self.active = self.depth
            self.parts = []
        if self.active is not None and tag in {'p', 'br', 'li'}:
            self.parts.append(' ')

    def handle_data(self, data):
        if self.json_parts is not None:
            self.json_parts.append(data)
            return
        if self.active is not None and not self.hidden:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == 'script' and self.json_parts is not None:
            try:
                decoded = json.loads(''.join(self.json_parts))
                if isinstance(decoded, str):
                    self.parts.append(visible_text(decoded))
            except ValueError:
                pass
            self.json_parts = None
        if self.active == self.depth:
            value = ' '.join(''.join(self.parts).split())
            if value:
                self.descriptions.append(value)
            self.active = None
        if tag in {'script', 'style', 'template', 'noscript'}:
            self.hidden = max(0, self.hidden - 1)
        if tag not in {'br', 'img', 'hr', 'input', 'meta', 'link', 'source', 'wbr'}:
            self.depth = max(0, self.depth - 1)


def full_descriptions(html):
    parser = DescriptionParser()
    parser.feed(html)
    parser.close()
    return tuple(dict.fromkeys(parser.descriptions))


def variant_pairs(data):
    """Recognize explicit option values, never infer meaning from option order."""
    result = []
    for key in ('option1', 'option2', 'option3'):
        value = data.get(key)
        if not isinstance(value, str):
            continue
        value = ' '.join(value.split())
        if re.fullmatch(r'(?:Copper|(?:1/2["″] )?Galvanized) Riser Pipe', value, re.I):
            result.append(('Riser pipe', value, key))
        elif value.casefold() in {'drain back', 'no drain back'}:
            result.append(('Hydrant type', value, key))
        else:
            match = re.fullmatch(r'([0-9]+(?:\.[0-9]+)?)[\'’] Bury\s*-\s*([0-9]+(?:\.[0-9]+)?)["″] Overall', value, re.I)
            if match:
                result.extend([('Bury depth', match[1] + ' ft', key), ('Overall length', match[2] + ' in', key)])
    return result
