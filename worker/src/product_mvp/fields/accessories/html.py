"""Bounded Black Box semantic HTML observations, never a final field decision.

No URL-derived SKU, family expansion, missing-item inference, or repaired tokens.
This profile intentionally cannot certify a hidden/dynamic accessory capture.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from html.parser import HTMLParser
import re
from urllib.parse import urlsplit
from product_mvp.fields.accessories.grammar import PART_LABEL as _PART_LABEL, VERSION as GRAMMAR_VERSION, inclusion_statement, entry_condition, relation_heading


PROFILE = "BLACKBOX_SEMANTIC_HTML_V9"
GENERIC_PROFILE = 'GENERIC_SEMANTIC_HTML_V3'
_VOID = set("area base br col embed hr img input link meta param source track wbr".split())
_HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6", "b", "strong"}
_INCOMPLETE = re.compile(r"\betc\b|\.\.\.|…|\b(?:show|load|view)\s+more\b|\bnext page\b", re.I)


def _clean(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


@dataclass
class _Node:
    tag: str
    attrs: dict[str, str]
    parent: "_Node | None"
    order: int
    line: int
    children: list["_Node | str"] = field(default_factory=list)
    hidden: bool = False
    closed: bool = False
    malformed: bool = False

    def text(self) -> str:
        return _clean(" ".join(c.text() if isinstance(c, _Node) else c for c in self.children))

    def descendants(self):
        for child in self.children:
            if isinstance(child, _Node):
                yield child
                yield from child.descendants()

    def locator(self) -> str:
        return f"html:{self.tag}{'#' + self.attrs['id'] if self.attrs.get('id') else ''}:line={self.line}:node={self.order}"


def _hidden(tag: str, attrs: dict[str, str]) -> bool:
    classes = set(attrs.get("class", "").lower().split())
    style = re.sub(r"\s+", "", attrs.get("style", "").lower())
    return (tag in {"template", "noscript", "script", "style"} or "hidden" in attrs
            or ("aria-hidden" in attrs and attrs["aria-hidden"].lower() != "false")
            or bool(classes & {"hide", "hidden", "d-none"})
            or "display:none" in style or "visibility:hidden" in style
            or ("tab-pane" in classes and "active" not in classes)
            or ("collapse" in classes and not classes & {"in", "show"}))


class _DOM(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node("document", {}, None, 0, 1, closed=True)
        self.stack = [self.root]
        self.nodes: list[_Node] = []
        self.malformed = False

    def handle_starttag(self, tag, attrs):
        data = {key: value or "" for key, value in attrs}
        parent = self.stack[-1]
        node = _Node(tag, data, parent, len(self.nodes) + 1, self.getpos()[0],
                     hidden=parent.hidden or _hidden(tag, data), closed=tag in _VOID)
        parent.children.append(node)
        self.nodes.append(node)
        if tag not in _VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        indexes = [i for i, node in enumerate(self.stack) if node.tag == tag]
        if not indexes:
            if tag not in _VOID:
                self.malformed = True
            return
        index = indexes[-1]
        if index != len(self.stack) - 1:
            self.malformed = True
            for node in self.stack[index:]:
                node.malformed = True
        self.stack[index].closed = True
        del self.stack[index:]

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def _sound(node: _Node) -> bool:
    while node.parent is not None:
        if node.hidden or not node.closed or node.malformed:
            return False
        node = node.parent
    return True


def _semantic_sound(node: _Node) -> bool:
    return _sound(node) and all(_sound(child) for child in node.descendants())


def _siblings_after(node: _Node):
    if node.parent is None:
        return []
    children = node.parent.children
    return [c for c in children[children.index(node) + 1:] if isinstance(c, _Node)]


def _scoped_siblings_after(node):
    """Include text, not just elements; unknown content never ends a section."""
    if node.parent is None:
        return
    level = int(node.tag[1]) if re.fullmatch('h[1-6]', node.tag) else 6
    siblings = node.parent.children
    for sibling in siblings[siblings.index(node) + 1:]:
        if isinstance(sibling, _Node) and re.fullmatch('h[1-6]', sibling.tag) and int(sibling.tag[1]) <= level:
            break
        if isinstance(sibling, _Node) and sibling.tag in {'b','strong'} and (
                sibling.text().rstrip(':').casefold() in {
                    'product includes', "what's included", 'scope of delivery',
                    'works with', 'this product works with', 'product works with', 'compatible with'}
                or relation_heading(sibling.text().rstrip(':'))
                or re.fullmatch(r'compatible (?:hosts?|bases?)(?: products| devices)?(?: for .+)?',
                                sibling.text().rstrip(':'), re.I)):
            break  # Explicit supported peer section, parsed separately below.
        yield sibling


def _meaningful(node):
    if isinstance(node, str):
        return bool(node.strip())
    if node.tag in {'script','style'}:
        return False
    signals = {'a','button','input','select','img','picture','svg','object','embed','iframe','video','canvas'}
    return (node.tag in signals or any(node.attrs.get(k) for k in (
        'data-product-id','data-sku','data-product-url','alt','title','aria-label','role','data-src','srcset'))
        or bool(re.search(r'url\s*\(', node.attrs.get('style',''), re.I))
        or any(_meaningful(c) for c in node.children))


def _parts(text: str, *, explicit_only=False) -> list[str]:
    """Keep raw labelled/list tokens; never claim these establish identity."""
    match = _PART_LABEL.search(text)
    if match:
        # A labelled leaf is the supported native card contract. No prose repair.
        return [match.group(1).strip()]
    if explicit_only:
        return []
    groups = re.findall(r"\(([^()]*)\)", text)
    for group in reversed(groups):
        if any(ch.isalpha() for ch in group) and any(ch.isdigit() for ch in group):
            # Preserve open enumeration as one unresolved token, including "etc.".
            if _INCOMPLETE.search(group):
                return [group]
            return [part.strip() for part in re.split(r",\s*|\s+or\s+", group) if part.strip()]
    return [text] if text else []


def _leaf_labelled_parts(node: _Node) -> list[str]:
    matches = []
    for child in [node, *node.descendants()]:
        if _PART_LABEL.fullmatch(child.text()) and not any(
                _PART_LABEL.fullmatch(desc.text()) for desc in child.descendants()):
            matches.extend(_parts(child.text(), explicit_only=True))
    return list(dict.fromkeys(matches))


def _identity_text(node):
    """Visible text-only identity, not attributes, URLs or nested product cards."""
    allowed = {'h1', 'h2', 'h3', 'dt', 'dd', 'span', 'b', 'strong', 'em', 'i', 'small', 'code', 'br'}
    return (_semantic_sound(node) and all(n.tag in allowed
        and not _meaningful(_Node(n.tag, n.attrs, None, n.order, n.line))
        for n in [node, *node.descendants()]))


def _definition_identities(dom):
    proofs, observed, issues, owners = [], [], [], []
    for block in [n for n in dom.nodes if n.tag == 'dl']:
        children = [n for n in block.children if isinstance(n, _Node)]
        pairs = list(zip(children[::2], children[1::2]))
        labelled = [(label, value) for label, value in pairs
                    if label.tag == 'dt' and _PART_LABEL.fullmatch(label.text().rstrip(':') + ': VALUE')]
        if not labelled:
            continue
        owner = block.parent
        card = owner is not None and 'product-card' in owner.attrs.get('class', '').split()
        if not card:
            observed.extend(value.text() for _, value in labelled)
        names = [n for n in owner.children if isinstance(n, _Node) and n.tag in (
            {'h2', 'h3'} if card else {'h1'})] if owner else []
        sound = (len(children) % 2 == 0 and all(a.tag == 'dt' and b.tag == 'dd' for a, b in pairs)
                 and not any(isinstance(c, str) and c.strip() for c in block.children)
                 and _semantic_sound(block)
                 and not _meaningful(_Node(block.tag, block.attrs, None, block.order, block.line))
                 and owner is not None and not _meaningful(_Node(owner.tag, owner.attrs, None, owner.order, owner.line))
                 and len(names) == 1 and _identity_text(names[0]) and names[0].text()
                 and all(_identity_text(a) and _identity_text(b) for a, b in labelled))
        parts = {value.text() for _, value in labelled}
        if not sound or len(parts) != 1 or not next(iter(parts), ''):
            issues.append('UNVERIFIED_GENERIC_PRODUCT_IDENTITY')
            continue
        for label, value in labelled:
            proofs.append({'part': value.text(), 'productName': names[0].text(),
                'locator': value.locator(), 'labelLocator': label.locator(), 'nameLocator': names[0].locator(),
                'ownerLocator': owner.locator(), 'ownerKind': 'PRODUCT_CARD' if card else 'PAGE',
                'quote': f'{label.text()}: {value.text()} | {names[0].text()}',
                'rule': 'VISIBLE_DEFINITION_IDENTITY_V1'})
        if len(labelled) == len(pairs):
            owners.append(block.order)
    return proofs, observed, issues, owners


def parse_html(body: bytes, requested_part: str, source_url: str, *, table_fragments=(), series_memberships=(), pagination_fragments=()) -> dict | None:
    """Return provenance-carrying observations for this native layout only.

    pagePart is an *observation*, not accepted identity. Hidden identity never
    enters identities. scope is UNVERIFIED for hidden/malformed/family context.
    relationComplete means the bounded visible section was fully parsed; it
    does not establish candidate identity, market, or sold-separately status.
    """
    url = urlsplit(source_url)
    if not url.hostname or url.scheme != "https":
        return None
    if len(body) > 8 * 1024 * 1024:
        return None
    try:
        document = body.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError:
        return None
    dom = _DOM()
    dom.feed(document)
    dom.close()
    items = [n for n in dom.nodes if n.tag == "span" and n.attrs.get("id") == "ItemNumberSpan"
             and url.hostname in {'blackbox.com', 'www.blackbox.com'}]
    # Native label and local ItemLongNameSpan must coexist: URL/paragraph is not identity.
    items = [n for n in items if n.parent and any(
        c.tag in {"b", "strong"} and re.fullmatch(r"Item\s*#\s*:", c.text(), re.I)
        for c in n.parent.children if isinstance(c, _Node))]
    generic, generic_parts, generic_issues, generic_owners = _definition_identities(dom)
    if not items and not generic_parts and not generic and not series_memberships:
        return None
    profile = PROFILE if items else GENERIC_PROFILE
    issues: list[str] = list(generic_issues)
    identities, relations, inclusions = list(generic), [], []
    page_parts = list(dict.fromkeys([n.text() for n in items if n.text()] + generic_parts))
    page_part = page_parts[0] if len(page_parts) == 1 else ""
    if len(page_parts) > 1:
        issues.append("AMBIGUOUS_PRODUCT_IDENTITY")
    names = [n for n in dom.nodes if n.attrs.get("id") == "ItemLongNameSpan"]
    observed_name = names[0].text() if names else ""
    if not observed_name and generic:
        observed_name = generic[0]['productName']
    if len({p['productName'] for p in generic if p['ownerKind'] == 'PAGE'}) > 1:
        issues.append('AMBIGUOUS_PRODUCT_IDENTITY')
    if 'AMBIGUOUS_PRODUCT_IDENTITY' in issues:
        identities = []
    if len({n.text() for n in names if n.text()}) > 1:
        issues.append("AMBIGUOUS_PRODUCT_IDENTITY")
    for item in items:
        local_names = [n for n in item.parent.descendants() if n.attrs.get("id") == "ItemLongNameSpan"]
        if (len(local_names) == 1 and local_names[0].text() and _semantic_sound(item)
                and _semantic_sound(local_names[0]) and page_part and "AMBIGUOUS_PRODUCT_IDENTITY" not in issues):
            identities.append({"part": item.text(), "productName": local_names[0].text(),
                               "locator": item.parent.locator(), "quote": item.parent.text()})
        elif item.hidden:
            issues.append("HIDDEN_PRODUCT_IDENTITY")
        else:
            issues.append("UNVERIFIED_PRODUCT_IDENTITY")
    visible_identity = any(p['part'] == page_part and p.get('ownerKind', 'PAGE') == 'PAGE' for p in identities)
    is_base = page_part == requested_part
    family = (any(n.tag == "select" and re.search(r"variant|itemnumber|sku", n.attrs.get("id", "") + " " + n.attrs.get("name", ""), re.I)
                  and len([c for c in n.descendants() if c.tag == "option"]) > 1 for n in dom.nodes)
              or any("series" in n.text().lower() for n in dom.nodes if n.tag == "h1")
              or any(n.attrs.get("id") == "productNumber" and n.attrs.get("data-pn")
                     and n.attrs["data-pn"] != page_part for n in dom.nodes))
    base_scope = "EXACT_VARIANT" if visible_identity and is_base and not family else "UNVERIFIED"
    page_type_proofs = []
    page_owners = {p.get('ownerLocator', p['locator']) for p in identities
                   if p['part'] == page_part and p.get('ownerKind', 'PAGE') == 'PAGE'}
    for block in [n for n in dom.nodes if n.tag == 'dl' and n.parent and n.parent.locator() in page_owners]:
        children = [n for n in block.children if isinstance(n, _Node)]
        for label, value in zip(children[::2], children[1::2]):
            if label.tag != 'dt' or label.text().rstrip(':').casefold() != 'product type':
                continue
            sound = (value.tag == 'dd' and _identity_text(label) and _identity_text(value)
                     and _semantic_sound(block) and not _meaningful(_Node(block.tag, block.attrs, None, block.order, block.line))
                     and len(children) % 2 == 0 and not any(isinstance(n, str) and n.strip() for n in block.children)
                     and all(a.tag == 'dt' and b.tag == 'dd' and _identity_text(a) and _identity_text(b)
                             and (a.text().rstrip(':').casefold() == 'product type'
                                  or _PART_LABEL.fullmatch(a.text().rstrip(':') + ': VALUE'))
                             for a, b in zip(children[::2], children[1::2])))
            page_type_proofs.append({'part': page_part, 'value': value.text(),
                'status': 'VERIFIED' if sound and visible_identity and not family else 'UNVERIFIED',
                'locator': value.locator(), 'labelLocator': label.locator(),
                'quote': f'{label.text()}: {value.text()}', 'rule': 'EXPLICIT_PAGE_PRODUCT_TYPE_V1'})
    relation_present = False
    enumeration_present = False
    primary_enumeration_present = False
    relation_blocks = 0
    unbound_family_section = False
    has_requested_series_scope = False
    content_accounting = []
    table_owners = {f['startNode']: f for f in table_fragments}
    native_heading_nodes = []
    delegated_tables = []

    def handoff_table(node, account):
        pager = next((p for p in pagination_fragments if p['startNode'] == node.order), None)
        if pager is not None:
            account.update(state='EXCLUDED', reason='PAGINATION_PROFILE_HANDOFF', delegatedTo=pager['locator'])
            return True
        if node.order in generic_owners:
            account.update(state='PARSED', reason='VERIFIED_IDENTITY_FRAGMENT')
            return True
        fragment = table_owners.get(node.order)
        if node.tag != 'table' or fragment is None:
            return False
        account.update(state='EXCLUDED', reason='TABLE_PROFILE_HANDOFF',
                       delegatedTo=fragment['locator'])
        delegated_tables.append(node.order)
        return True

    def issue(value):
        if value not in issues:
            issues.append(value)

    def account_owner(node, heading, *, inclusion=False):
        # A supported container does not consume its own semantic attributes.
        # Inspect only the owner's payload here; child text is parsed separately.
        signal = _meaningful(_Node(node.tag, node.attrs, None, node.order, node.line))
        sound = _sound(node)
        unresolved = signal or not sound
        content_accounting.append({'locator': node.locator() + '/@owner',
            'sectionLocator': heading.locator(),
            'state': 'UNRESOLVED' if unresolved else 'EXCLUDED',
            'reason': 'UNCONSUMED_OWNER_PAYLOAD' if signal else (
                'HIDDEN_OR_MALFORMED_OWNER' if not sound else 'NEUTRAL_CONTAINER_PAYLOAD'),
            'attributes': dict(node.attrs)})
        if unresolved:
            issue('UNCONSUMED_NATIVE_INCLUSION_CONTENT' if inclusion else 'UNCONSUMED_NATIVE_RELATION_CONTENT')
        if not sound:
            issue('HIDDEN_OR_MALFORMED_SEMANTIC_CONTENT')
        return not unresolved

    def scope(node, explicit_base=""):
        if not _semantic_sound(node):
            issue("HIDDEN_OR_MALFORMED_SEMANTIC_CONTENT")
            return "UNVERIFIED"
        if explicit_base:
            return "EXACT_VARIANT" if visible_identity and explicit_base == requested_part else "UNVERIFIED"
        return base_scope

    def account_entry(entry, heading, *, inclusion=False):
        """Account atomic text, not an entire card merely containing a Part #.

        Inline formatting may carry one supported statement. Block descendants
        and non-text signals are visited separately; they cannot be swallowed by
        a greedy label match on their parent's concatenated text.
        """
        code = 'UNCONSUMED_NATIVE_INCLUSION_CONTENT' if inclusion else 'UNCONSUMED_NATIVE_RELATION_CONTENT'
        inline = {'b', 'strong', 'span', 'em', 'i', 'u', 'small', 'sub', 'sup', 'br', 'code', 'a'}
        signal_attrs = {'data-product-id', 'data-sku', 'data-product-url', 'alt', 'title',
                        'aria-label', 'role', 'data-src', 'srcset'}

        def visit(node):
            account = {'locator': node.locator() if isinstance(node, _Node) else entry.locator() + '/text',
                       'sectionLocator': heading.locator(), 'state': 'RAW'}
            content_accounting.append(account)
            if isinstance(node, _Node) and node.order in generic_owners:
                account.update(state='PARSED', reason='VERIFIED_DEFINITION_IDENTITY')
                return
            if isinstance(node, _Node) and any(p['nameLocator'] == node.locator()
                    and p['ownerLocator'] == entry.locator() for p in generic):
                account.update(state='PARSED', reason='VERIFIED_CARD_NAME')
                return
            if not _meaningful(node):
                account.update(state='EXCLUDED', reason='NON_RENDERED_OR_EMPTY')
                return
            text = _clean(node) if isinstance(node, str) else node.text()
            descendants = [] if isinstance(node, str) else list(node.descendants())
            sound = isinstance(node, str) or _semantic_sound(node)
            nodes = [] if isinstance(node, str) else [node, *descendants]
            signals = any(n.tag in {'img', 'picture', 'svg', 'object', 'embed', 'iframe', 'video',
                                    'canvas', 'button', 'input', 'select'}
                          or any(n.attrs.get(k) for k in signal_attrs)
                          or re.search(r'url\s*\(', n.attrs.get('style', ''), re.I)
                          or (n.tag == 'a' and not n.text()) for n in nodes)
            atomic = not signals and all(n.tag in inline for n in descendants)
            rule = None
            if atomic and sound:
                if _PART_LABEL.fullmatch(text):
                    rule = 'LABELLED_PART_OBSERVATION'
                elif not inclusion and entry_condition(text, requested_part):
                    rule = 'EXACT_ENTRY_CONDITION'
                elif not inclusion and re.fullmatch(
                        r'(?:Market|Market applicability)\s*:\s*(?:region[- ]neutral|all markets)(?:\s*\(all markets\))?\.?'
                        r'|(Base|Candidate) market\s*:\s*([A-Za-z][A-Za-z0-9 _-]{0,50})', text, re.I):
                    rule = 'EXPLICIT_MARKET_OBSERVATION'
                elif inclusion and not _leaf_labelled_parts(entry) and text:
                    rule = 'NAME_ONLY_INCLUSION_OBSERVATION'
            if rule:
                account.update(state='PARSED', reason=rule)
            elif isinstance(node, _Node) and node.children and not signals and sound:
                account.update(state='PARSED', reason='CHILDREN_ACCOUNTED_SEPARATELY')
                for child in node.children:
                    visit(child)
            else:
                issue(code)
                account.update(state='UNRESOLVED', reason='UNSUPPORTED_ENTRY_CONTENT')

        visit(entry)

    for heading in dom.nodes:
        text = heading.text().rstrip(":").strip()
        low = text.lower()
        if heading.tag not in _HEADINGS:
            continue
        if low in {"product includes", "what's included", "scope of delivery"}:
            native_heading_nodes.append(heading)
            account_owner(heading, heading, inclusion=True)
            variant = ""
            heading_sound = _semantic_sound(heading)
            variant_sound = True
            if not heading_sound:
                issue("HIDDEN_OR_MALFORMED_SEMANTIC_CONTENT")
            for sibling in _scoped_siblings_after(heading):
                account = {'locator': sibling.locator() if isinstance(sibling, _Node) else heading.locator() + '/following-text',
                           'sectionLocator': heading.locator(), 'state': 'RAW'}
                content_accounting.append(account)
                if not _meaningful(sibling):
                    account.update(state='EXCLUDED', reason='NON_RENDERED_OR_EMPTY')
                    continue
                if isinstance(sibling, str):
                    issue('UNCONSUMED_NATIVE_INCLUSION_CONTENT')
                    account.update(state='UNRESOLVED', reason='UNSUPPORTED_TEXT')
                    continue
                account_owner(sibling, heading, inclusion=True)
                if handoff_table(sibling, account):
                    continue
                if sibling.tag in {"br", "hr"}:
                    account.update(state='EXCLUDED', reason='LAYOUT_SEPARATOR')
                    continue
                strong = [n for n in sibling.descendants() if n.tag in {"strong", "b"}]
                if (sibling.tag == "p" and len(strong) == 1 and sibling.text() == strong[0].text()
                        and not _leaf_labelled_parts(sibling)):
                    # Bold markup alone is not evidence of a variant context.
                    # Retain unknown labels only as unverified scope, never as
                    # consumed content or as a binding to the current product.
                    variant = sibling.text()
                    context_nodes = [sibling, *sibling.descendants()]
                    text_only = all(n.tag in {'p', 'strong', 'b', 'span', 'em', 'i', 'u',
                                              'small', 'sub', 'sup', 'br', 'code'}
                                    and not _meaningful(_Node(n.tag, n.attrs, None, n.order, n.line))
                                    for n in context_nodes)
                    semantic_sound = _semantic_sound(sibling)
                    if not semantic_sound:
                        issue('HIDDEN_OR_MALFORMED_SEMANTIC_CONTENT')
                    variant_sound = (semantic_sound and text_only
                                     and visible_identity and variant in {requested_part, page_part})
                    if not variant_sound:
                        issue('UNCONSUMED_NATIVE_INCLUSION_CONTENT')
                    account.update(state='PARSED' if variant_sound else 'UNRESOLVED',
                                   reason='EXPLICIT_VARIANT_CONTEXT' if variant_sound else 'UNVERIFIED_VARIANT_CONTEXT')
                    continue
                if sibling.tag not in {"ul", "ol"}:
                    issue('UNCONSUMED_NATIVE_INCLUSION_CONTENT')
                    account.update(state='UNRESOLVED', reason='UNSUPPORTED_SIBLING')
                    continue
                account.update(state='PARSED', reason='NATIVE_INCLUSION_ENTRIES')
                if any(_meaningful(n) for n in sibling.children if not isinstance(n, _Node) or n.tag != 'li'):
                    issue('UNCONSUMED_NATIVE_INCLUSION_CONTENT')
                    account.update(state='UNRESOLVED', reason='UNSUPPORTED_LIST_CHILD')
                for entry in [n for n in sibling.children if isinstance(n, _Node) and n.tag == "li"]:
                    account_entry(entry, heading, inclusion=True)
                    raw = entry.text()
                    tokens = _leaf_labelled_parts(entry)
                    if not tokens:
                        issue("INCLUSION_WITHOUT_CANDIDATE_PART")
                    for candidate in tokens or [None]:
                        inclusions.append({"base": variant or page_part, "candidate": candidate,
                            "description": raw, "state": "INCLUDED",
                            "scope": scope(entry, variant) if heading_sound and variant_sound else "UNVERIFIED",
                            "locator": entry.locator(), "quote": f"{heading.text()} {variant} {raw}".strip()})
            continue
        accessory = re.fullmatch(r"(?:compatible )?accessories(?: for (.+))?", text, re.I)
        semantic_heading = relation_heading(text)
        series_heading = re.fullmatch(r'(?i:Accessories for all models in series)\s+(.+)', text)
        works = low in {"works with", "this product works with", "product works with", "compatible with"}
        hosts = re.fullmatch(r"compatible (?:hosts?|bases?)(?: products| devices)?(?: for (.+))?", text, re.I)
        if not (semantic_heading or works or hosts):
            continue
        enumeration_present |= bool((semantic_heading and semantic_heading['enumeration']) or works or hosts)
        primary_enumeration_present |= bool((semantic_heading and semantic_heading['enumeration']) or works)
        relation_present |= enumeration_present
        native_heading_nodes.append(heading)
        account_owner(heading, heading)
        relation_blocks += 1
        explicit_base = semantic_heading['base'] if semantic_heading else (hosts.group(1) if hosts else "")
        membership = None
        if series_heading:
            matches = [m for m in series_memberships if m['series'] == series_heading.group(1)
                       and m['part'] == requested_part]
            if matches and len({m['productName'] for m in matches}) == 1:
                membership = matches[0]
                explicit_base = requested_part
                has_requested_series_scope = True
            else:
                issue('SERIES_MEMBERSHIP_UNVERIFIED')
        if family and explicit_base != requested_part:
            unbound_family_section = True
        if explicit_base and explicit_base != (page_part if hosts else requested_part):
            issue("OTHER_VARIANT_RELATION_SECTION")
        heading_sound = _semantic_sound(heading)
        if not heading_sound:
            issue("HIDDEN_OR_MALFORMED_SEMANTIC_CONTENT")
        entries = []
        entry_conditions = {}
        pending_condition = None
        handed_relations = False
        for sibling in _scoped_siblings_after(heading):
            locator = sibling.locator() if isinstance(sibling, _Node) else heading.locator() + '/following-text'
            account = {'locator':locator, 'sectionLocator':heading.locator(), 'state':'RAW'}
            content_accounting.append(account)
            if pending_condition and isinstance(sibling, _Node) and sibling.tag == 'hr':
                pending_condition['account'].update(state='UNRESOLVED', reason='SHARED_CONDITION_CROSSES_SEPARATOR')
                issue('UNCONSUMED_NATIVE_RELATION_CONTENT')
                pending_condition = None
            if not _meaningful(sibling):
                account.update(state='EXCLUDED', reason='NON_RENDERED_OR_EMPTY')
                continue
            if isinstance(sibling, str):
                if pending_condition:
                    pending_condition['account'].update(state='UNRESOLVED', reason='SHARED_CONDITION_WITHOUT_CLOSED_LIST')
                    pending_condition = None
                issue('UNCONSUMED_NATIVE_RELATION_CONTENT')
                account.update(state='UNRESOLVED', reason='UNSUPPORTED_TEXT')
                continue
            account_owner(sibling, heading)
            if pending_condition and sibling.tag not in {'ul', 'ol'}:
                pending_condition['account'].update(state='UNRESOLVED', reason='SHARED_CONDITION_WITHOUT_CLOSED_LIST')
                issue('UNCONSUMED_NATIVE_RELATION_CONTENT')
                pending_condition = None
            shared = inclusion_statement(sibling.text(), requested_part, shared=True)
            text_only = all(n.tag in {'p', 'span', 'b', 'strong', 'em', 'i', 'u', 'small', 'code'}
                            and not _meaningful(_Node(n.tag, n.attrs, None, n.order, n.line))
                            for n in [sibling, *sibling.descendants()])
            if shared and sibling.tag == 'p' and text_only and _semantic_sound(sibling) and heading_sound:
                pending_condition = {'statement': {**shared, 'locator': sibling.locator()}, 'account': account}
                # RAW until a closed following list actually binds the assertion.
                account.update(reason='PENDING_NEXT_LIST_CONDITION')
                continue
            if handoff_table(sibling, account):
                handed_relations |= sibling.order in table_owners and table_owners[sibling.order]['kind'] == 'RELATION'
                continue
            if sibling.tag in {"br", "hr"}:
                account.update(state='EXCLUDED', reason='LAYOUT_SEPARATOR')
                continue
            if sibling.tag in {"ul", "ol"}:
                children = [n for n in sibling.children if isinstance(n, _Node) and n.tag == 'li']
                entries.extend(children)
                if pending_condition:
                    if children and _semantic_sound(sibling):
                        condition = {**pending_condition['statement'], 'listLocator': sibling.locator()}
                        for child in children:
                            entry_conditions[child.order] = condition
                        pending_condition['account'].update(state='PARSED', reason='SCOPED_NEXT_LIST_CONDITION',
                                                            listLocator=sibling.locator())
                    else:
                        pending_condition['account'].update(state='UNRESOLVED', reason='SHARED_CONDITION_WITHOUT_CLOSED_LIST')
                        issue('UNCONSUMED_NATIVE_RELATION_CONTENT')
                    pending_condition = None
                if any(_meaningful(n) for n in sibling.children if not isinstance(n, _Node) or n.tag != 'li'):
                    issue('UNCONSUMED_NATIVE_RELATION_CONTENT')
                    account.update(state='UNRESOLVED', reason='UNSUPPORTED_LIST_CHILD')
                    continue
            elif sibling.tag == "li":
                entries.append(sibling)
            elif "product-card" in sibling.attrs.get("class", "").split():
                entries.append(sibling)
            else:
                issue('UNCONSUMED_NATIVE_RELATION_CONTENT')
                account.update(state='UNRESOLVED', reason='UNSUPPORTED_SIBLING')
                continue
            account.update(state='PARSED', reason='NATIVE_RELATION_ENTRIES')
        if pending_condition:
            pending_condition['account'].update(state='UNRESOLVED', reason='SHARED_CONDITION_WITHOUT_CLOSED_LIST')
            issue('UNCONSUMED_NATIVE_RELATION_CONTENT')
        if not entries and not handed_relations:
            issue("EMPTY_OR_UNPARSED_RELATION_SECTION")
        for entry in entries:
            account_entry(entry, heading)
            raw = entry.text()
            explicit = _leaf_labelled_parts(entry)
            card_identities = [p for p in generic if p['ownerKind'] == 'PRODUCT_CARD'
                               and p['ownerLocator'] == entry.locator()]
            if card_identities:
                explicit = list(dict.fromkeys(explicit + [p['part'] for p in card_identities]))
            tokens = explicit or _parts(raw)
            entry_scope = scope(entry, explicit_base or "") if heading_sound else "UNVERIFIED"
            if hosts:
                entry_scope = ('EXACT_VARIANT' if heading_sound and _semantic_sound(entry)
                               and visible_identity and not family and (not explicit_base or explicit_base == page_part)
                               else 'UNVERIFIED')
            if membership and heading_sound and _semantic_sound(entry):
                entry_scope = 'EXACT_VARIANT'
            conditions = []
            for leaf in [entry, *entry.descendants()]:
                condition = entry_condition(leaf.text(), requested_part)
                if (condition and _semantic_sound(leaf) and not any(
                        entry_condition(d.text(), requested_part) for d in leaf.descendants())):
                    conditions.append({**condition, 'locator': leaf.locator()})
            declared_groups = {c['group'] for c in conditions if c['kind'] == 'PRODUCT_GROUP'}
            inherited_group = semantic_heading['group'] if semantic_heading else ('compatible host' if hosts else 'unknown')
            if len(declared_groups) > 1 or (declared_groups and inherited_group != 'unknown' and declared_groups != {inherited_group}):
                issue('CONFLICTING_EXACT_ROW_CONDITIONS')
            entry_group = next(iter(declared_groups)) if len(declared_groups) == 1 else inherited_group
            if _INCOMPLETE.search(raw):
                issue("OPEN_RELATION_ENUMERATION")
            if not explicit:
                issue("UNLABELLED_RELATION_TOKEN")
            for candidate in tokens:
                direction = "ACCESSORY_FOR_BASE" if semantic_heading and explicit else (
                    "BASE_FOR_ACCESSORY" if hosts else "UNKNOWN")
                group = entry_group
                included = "unknown"
                inherited = entry_conditions.get(entry.order)
                if inherited and entry_scope == 'EXACT_VARIANT':
                    inclusions.append({**inherited, 'candidate': candidate, 'scope': entry_scope,
                        'description': inherited['quote'], 'entryLocator': entry.locator()})
                for leaf in [entry, *entry.descendants()]:
                    statement = inclusion_statement(leaf.text(), requested_part)
                    if (statement and statement['state'] == 'INCLUDED' and _semantic_sound(leaf)
                            and not any(inclusion_statement(d.text(), requested_part) for d in leaf.descendants())):
                        inclusions.append({**statement, 'candidate': candidate, 'scope': entry_scope,
                            'description': leaf.text(), 'locator': leaf.locator()})
                # Standalone statement must name this exact base; no absent=>not-included.
                known_inclusion = re.compile(r"\b(?:sold separately|not included)\b", re.I)
                statement_nodes = [leaf for leaf in [entry, *entry.descendants()]
                    if known_inclusion.search(leaf.text()) and not any(
                        known_inclusion.search(desc.text()) for desc in leaf.descendants())]
                statement_checks = [bool(re.fullmatch(r"(?i:sold separately for|not included with)\s+"
                    + re.escape(requested_part) + r"\.?", leaf.text())) and _semantic_sound(leaf)
                    for leaf in statement_nodes]
                not_included = any(statement_checks)
                if statement_checks and not all(statement_checks):
                    issue("AMBIGUOUS_INCLUSION_STATEMENT")
                if not_included and entry_scope == "EXACT_VARIANT":
                    included = "no"
                    inclusions.append({"base": requested_part, "candidate": candidate,
                        "description": raw, "state": "NOT_INCLUDED", "scope": entry_scope,
                        "locator": entry.locator(), "quote": raw})
                relations.append({"base": explicit_base or page_part, "candidate": candidate, 'heading': heading.text(),
                    'conditions': conditions,
                    'applicabilityProof': {'rule': 'EXPLICIT_EXACT_SECTION' if explicit_base else 'EXACT_PAGE_CONTEXT',
                        'base': explicit_base or page_part, 'scope': entry_scope,
                        'headingLocator': heading.locator(), 'headingQuote': heading.text(),
                        'identityLocators': [p['locator'] for p in identities], 'familyPage': family},
                    "direction": direction, "group": group, "scope": entry_scope,
                    "locator": entry.locator(), "quote": f"{heading.text()} {raw}",
                    "sourceRole": "CANDIDATE_ACCESSORY" if hosts else "BASE_PRODUCT",
                    "included": included, "baseMarket": "", "candidateMarket": ""})
                if series_heading:
                    relations[-1]['scope'] = 'FAMILY_SERIES'
                    relations[-1]['observedSeries'] = series_heading.group(1)
                    relations[-1]['applicabilityProof'] = {
                        'rule': 'EXPLICIT_SERIES_MEMBERSHIP_AND_ALL_MODELS_V1',
                        'status': 'DERIVED' if membership and entry_scope == 'EXACT_VARIANT' else 'UNVERIFIED',
                        'base': requested_part, 'series': series_heading.group(1),
                        'headingLocator': heading.locator(), 'headingQuote': heading.text(),
                        'membership': membership, 'rawScope': 'FAMILY_SERIES'}
                # Market is never inferred from locale, SKU suffix, or blank labels.
                market_observations = []
                for leaf in [entry, *entry.descendants()]:
                    if not _semantic_sound(leaf):
                        continue
                    leaf_text = leaf.text()
                    if re.fullmatch(r"(?:Market|Market applicability)\s*:\s*(?:region[- ]neutral|all markets)(?:\s*\(all markets\))?\.?", leaf_text, re.I):
                        market_observations.append({"target": "marketScope", "value": "NEUTRAL",
                            "locator": leaf.locator(), "quote": leaf_text})
                    market = re.fullmatch(r"(Base|Candidate) market\s*:\s*([A-Za-z][A-Za-z0-9 _-]{0,50})", leaf_text, re.I)
                    if market:
                        market_observations.append({"target": market.group(1).lower() + "Market",
                            "value": market.group(2).strip(), "locator": leaf.locator(), "quote": leaf_text})
                relation = relations[-1]
                relation["marketObservations"] = market_observations
                values = {target: list(dict.fromkeys(o["value"] for o in market_observations if o["target"] == target))
                          for target in ("marketScope", "baseMarket", "candidateMarket")}
                market_conflict = (any(len({value.casefold() for value in group}) > 1 for group in values.values())
                                   or bool(values["marketScope"] and (values["baseMarket"] or values["candidateMarket"])))
                relation["marketConflict"] = market_conflict
                if market_conflict:
                    # Preserve every atomic label, but expose no selected market.
                    issue("MARKET_SOURCE_CONFLICT")
                else:
                    for target, group_values in values.items():
                        if group_values:
                            relation[target] = group_values[0]
    # An explicit native feature inclusion is still a name-only observation.
    for block in [n for n in dom.nodes if "bb-product-detail-features" in n.attrs.get("class", "").split()]:
        for entry in [n for n in block.descendants() if n.tag == "li" and re.match(r"Includes\s+", n.text(), re.I)]:
            tokens = _leaf_labelled_parts(entry)
            if not tokens:
                issue("INCLUSION_WITHOUT_CANDIDATE_PART")
            for candidate in tokens or [None]:
                inclusions.append({"base": page_part, "candidate": candidate, "description": entry.text(),
                    "state": "INCLUDED", "scope": scope(entry), "locator": entry.locator(), "quote": entry.text()})
    # Native description: explicit rackmount bracket mounting-role plus Options list.
    for block in [n for n in dom.nodes if "prodDetailsContent" in n.attrs.get("class", "").split()]:
        lead = " ".join(n.text() for n in block.children if isinstance(n, _Node) and n.tag == "p")
        if not re.search(r"\b(?:rackmount )?bracket\b.*\bmounting\b", lead, re.I):
            continue
        for label in [n for n in block.children if isinstance(n, _Node) and n.text().lower() == "options include:"]:
            for sibling in _siblings_after(label):
                if sibling.tag != "ul":
                    break
                relation_present = True
                relation_blocks += 1
                for entry in [n for n in sibling.children if isinstance(n, _Node) and n.tag == "li"]:
                    for token in _parts(entry.text()):
                        relations.append({"base": page_part, "candidate": token,
                            "direction": "BASE_FOR_ACCESSORY", "group": "compatible host",
                            "scope": scope(entry), "sourceRole": "CANDIDATE_ACCESSORY",
                            "included": "unknown", "baseMarket": "", "candidateMarket": "",
                            "locator": entry.locator(), "quote": f"{lead} {entry.text()}"})
                issue("UNLABELLED_RELATION_TOKEN")
    # Native AJAX containers and tab controls do not prove empty or complete capture.
    for node in dom.nodes:
        identifier = node.attrs.get("id", "").lower()
        if identifier in {"accessoriestab", "accessoriessection", "productaccessories", "accessoryitems", "accessoryitemsmobile"}:
            relation_present = True
            if node.hidden:
                issue("HIDDEN_ACCESSORY_SECTION")
            if not node.text() or identifier.startswith("accessoryitems"):
                issue("DYNAMIC_ACCESSORY_SECTION")
        if node.attrs.get("rel", "").lower() == "next" or (node.tag in {"a", "button"} and _INCOMPLETE.search(node.text())):
            issue("PAGINATED_OR_DYNAMIC_CAPTURE")
    if dom.malformed or len(dom.stack) > 1:
        issue("MALFORMED_OR_UNCLOSED_HTML")
    if not relation_blocks:
        issue("NO_PARSED_RELATION_SECTION")
    if family and (unbound_family_section or not enumeration_present):
        issue("FAMILY_PAGE_REQUIRES_EXPLICIT_SCOPE")
    # Name-only includes are reported separately; they are never mapped by name.
    # Aggregate containers cannot claim PARSED while an owned assertion remains
    # unresolved. Keep the precise child/owner reason as a separate ledger entry.
    nodes_by_locator = {node.locator(): node for node in dom.nodes}
    unresolved_owners = set()
    for account in content_accounting:
        if account['state'] != 'UNRESOLVED':
            continue
        node = nodes_by_locator.get(account['locator']) or nodes_by_locator.get(account['locator'].rsplit('/', 1)[0])
        while node is not None:
            unresolved_owners.add(node.locator())
            node = node.parent
    for account in content_accounting:
        if account['state'] == 'PARSED' and account['locator'] in unresolved_owners:
            account.update(state='UNRESOLVED', reason='OWNER_OR_DESCENDANT_UNRESOLVED')
    nonfatal_diagnostics = {"INCLUSION_WITHOUT_CANDIDATE_PART"}
    if visible_identity:
        nonfatal_diagnostics.add("HIDDEN_PRODUCT_IDENTITY")
    blockers = [i for i in issues if i not in nonfatal_diagnostics]
    if blockers:
        for relation in relations:
            proof = relation.get('applicabilityProof', {})
            if proof.get('rule') == 'EXPLICIT_SERIES_MEMBERSHIP_AND_ALL_MODELS_V1':
                proof['status'] = 'UNVERIFIED'
                proof['unresolvedReasons'] = list(blockers)
    complete = bool(((is_base and visible_identity) or has_requested_series_scope) and primary_enumeration_present and relation_blocks and not blockers)
    accessory_types = [p for p in page_type_proofs if p['status'] == 'VERIFIED' and p['value'].casefold() == 'accessory']
    type_exact = bool(accessory_types and all(p['status'] == 'VERIFIED' and p['value'].casefold() == 'accessory' for p in page_type_proofs))
    directional_edges = []
    for relation in relations:
        if relation['sourceRole'] != 'CANDIDATE_ACCESSORY' or relation['group'] != 'compatible host':
            continue
        directional_edges.append({'rule': 'TYPED_CANDIDATE_PAGE_DIRECTION_V1',
            'status': 'VERIFIED' if type_exact and relation['scope'] == 'EXACT_VARIANT' and not blockers else 'UNVERIFIED',
            'pageProduct': page_part, 'requestedBase': requested_part,
            'subject': page_part, 'predicate': 'ACCESSORY_FOR', 'object': relation['candidate'],
            'observedSubject': relation['base'], 'observedObject': relation['candidate'],
            'relationLocator': relation['locator'], 'relationQuote': relation['quote'],
            'typeProof': accessory_types[0] if type_exact else None,
            'identityLocators': [p['locator'] for p in identities if p['part'] == page_part],
            'rawDirection': relation['direction'], 'marketScope': relation.get('marketScope', ''),
            'conditions': relation.get('conditions', []),
            'baseMarket': relation.get('candidateMarket', ''), 'candidateMarket': relation.get('baseMarket', ''),
            'issues': list(blockers)})
    # Preserve the existing accessory/host observation contract. Newly supported
    # non-accessory categories have their own typed ledger; composition forwards
    # them to the same resolver for explicit exclusions, never flattens them into
    # Accessories or silently drops them from evidence.
    non_accessory_groups = {'consumable', 'spare part', 'wear part', 'replacement part',
                            'service part', 'related', 'variant'}
    classified_non_accessories = [r for r in relations if r['group'] in non_accessory_groups]
    # These are exact physical owners, not arbitrary node ranges supplied by a
    # caller. A second parser can abstain only where this parser accounts content.
    owned_fragments = []
    for heading in native_heading_nodes:
        owned_fragments.append({'profile': profile, 'kind': 'HEADING',
            'locator': heading.locator(), 'startNode': heading.order,
            'endNode': max(n.order for n in [heading, *heading.descendants()]),
            'state': 'PARSED' if _semantic_sound(heading) and not any(
                a['state'] == 'UNRESOLVED' and a['locator'] in {heading.locator(), heading.locator() + '/@owner'}
                for a in content_accounting) else 'UNRESOLVED'})
    for account in content_accounting:
        node = nodes_by_locator.get(account['locator'])
        if node is None or account.get('reason') not in {
                'NATIVE_INCLUSION_ENTRIES', 'NATIVE_RELATION_ENTRIES',
                'EXPLICIT_VARIANT_CONTEXT', 'SCOPED_NEXT_LIST_CONDITION', 'VERIFIED_IDENTITY_FRAGMENT', 'LAYOUT_SEPARATOR', 'NON_RENDERED_OR_EMPTY'}:
            continue
        owned_fragments.append({'profile': profile, 'kind': 'NATIVE',
            'locator': node.locator(), 'startNode': node.order,
            'endNode': max(n.order for n in [node, *node.descendants()]),
            'state': account['state'], 'reason': account['reason']})
    return {"profile": profile, "pagePart": page_part, "isBasePage": is_base, 'familyPage': family,
            'hasRequestedSeriesScope': has_requested_series_scope,
            'primaryEnumerationPresent': primary_enumeration_present,
            'pageTypeProofs': page_type_proofs, 'directionalEdges': directional_edges,
            'grammarVersion': GRAMMAR_VERSION,
            'ownedFragments': owned_fragments,
            'delegatedTables': list(dict.fromkeys(delegated_tables)),
            "observedProductName": observed_name,
            "identityStatus": "VERIFIED" if visible_identity else "UNVERIFIED",
            "identities": identities, "relations": [r for r in relations if r['group'] not in non_accessory_groups],
            'classifiedNonAccessories': classified_non_accessories, "inclusions": inclusions,
            "contentAccounting": content_accounting,
            "coverage": {"base": requested_part, "relationComplete": complete,
                         "relationPresent": relation_present, "issues": list(dict.fromkeys(issues))},
            "observationIssues": list(dict.fromkeys(issues)),
            "issues": [i for i in dict.fromkeys(issues) if i in {
                "AMBIGUOUS_PRODUCT_IDENTITY", "MALFORMED_OR_UNCLOSED_HTML",
                'UNVERIFIED_GENERIC_PRODUCT_IDENTITY',
                'CONFLICTING_EXACT_ROW_CONDITIONS',
                "UNCONSUMED_NATIVE_INCLUSION_CONTENT", "UNCONSUMED_NATIVE_RELATION_CONTENT"}
                or (i == "MARKET_SOURCE_CONFLICT" and any(
                    r.get("marketConflict") and r["scope"] == "EXACT_VARIANT" for r in relations))]}
