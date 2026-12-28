"""Physical HTML fragment parsing without resolution or collection dependencies."""
from __future__ import annotations

from html.parser import HTMLParser
import re

from product_mvp.adapter_contract import part_numbers_match
from product_mvp.fields.accessories.capture_contracts import VERSION, MAX_SOURCE
from product_mvp.fields.accessories.grammar import QUALIFIER_COLUMNS, inclusion_statement, table_conditions

HEADINGS = {"accessories", "compatible accessories", "works with", "compatible with",
            "related products", "similar products", "recommended products", "variants",
            "consumables", "wear parts", "spare parts", "replacement parts", "service parts",
            "product includes", "scope of delivery", "shipping materials", "compatibility"}



class _Tables(HTMLParser):
    def __init__(self, native_fragments=()):
        super().__init__(convert_charrefs=True)
        self.tables, self.table, self.row, self.cell = [], None, None, None
        self.caption, self.heading, self.headings = None, None, []
        self.sections, self.section_stack = [], []
        self.heading_level, self.heading_hidden = None, False
        self.heading_signals = []
        self.node_index = 0
        self.ignored = []
        self.content_accounting = []
        self.raw_content = []
        self.control_account = None
        self.errors = []
        self.control = None
        self.visibility_stack = []
        self.native_fragments = list(native_fragments)
        self.native_headings = {f['startNode'] for f in native_fragments if f['kind'] == 'HEADING'}
        self.heading_node = None
        self.element_stack = []

    def _account_content(self, kind, tag, state, reason):
        """One loss-accounting boundary for text, signals and suppressed content.

        Wrapper/table position never consumes a node by itself. The caller must
        name a supported text rule, a non-rendered exclusion, or uncertainty.
        Owner references stay private; the public audit contains only locators.
        """
        sections = [i for i in self.section_stack if self.sections[i]['scoped']]
        if not sections and self.table is None and self.heading is None:
            return None
        entry = {'locator': f'node[{self.node_index}]', 'kind': kind, 'tag': tag,
                 'sectionLocators': [f'heading[{i+1}]' for i in sections],
                 'tableIndex': len(self.tables) + 1 if self.table is not None else None,
                 'headingIndex': len(self.sections) + 1 if self.heading is not None else None}
        handle = (entry, self.table, sections, self.heading_signals if self.heading is not None else None)
        content_node = self.element_stack[-1][1] if kind == 'TEXT' and self.element_stack else self.node_index
        owner = next((f for f in self.native_fragments
                      if f['startNode'] <= content_node <= f['endNode']), None)
        if self.table is None and owner and owner['state'] in {'PARSED', 'EXCLUDED'}:
            entry['delegatedTo'] = owner['locator']
            state, reason = 'EXCLUDED', 'NATIVE_PROFILE_HANDOFF'
        self.content_accounting.append(entry)
        if state == 'RAW':
            self.raw_content.append(handle)
        self._finish_content(handle, state, reason)
        return handle

    def _finish_content(self, handle, state, reason):
        if handle is None:
            return
        entry, table, sections, heading_signals = handle
        entry.update(state=state, reason=reason)
        if state != 'UNRESOLVED':
            return
        if table is not None:
            table['unsupported'] = True
        for index in sections:
            self.sections[index]['unparsedContent'] = True
            self.sections[index]['unparsedNodes'].append(entry)
        if heading_signals is not None:
            heading_signals.append(entry)

    def _suppressed_content(self, kind, tag):
        if not self.ignored:
            return False
        nonrendered = any(t in {'script', 'style'} for t in self.ignored)
        self._account_content(kind, tag, 'EXCLUDED' if nonrendered else 'UNRESOLVED',
                              'NON_RENDERED_SCRIPT_STYLE' if nonrendered else 'UNSUPPORTED_WRAPPER_CONTENT')
        return True

    def handle_starttag(self, tag, attrs):
        self.node_index += 1
        if tag not in {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr'}:
            self.element_stack.append((tag, self.node_index))
        attrs = dict(attrs)
        hidden = ("hidden" in attrs or ("aria-hidden" in attrs and (attrs.get("aria-hidden") or "").casefold() != "false")
                  or tag in {"template", "noscript"}
                  or bool({"hide", "hidden", "d-none"} & set((attrs.get("class") or "").casefold().split()))
                  or bool(re.search(r"(?:display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse))\b",
                                    attrs.get("style") or "", re.I)))
        inherited_hidden = hidden or any(value for _, value in self.visibility_stack)
        if tag not in {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}:
            self.visibility_stack.append((tag, inherited_hidden))
        if tag in {"h1", "h2", "h3", "h4", "h5", "h6"} and not self.ignored:
            self.heading = []
            self.heading_node = self.node_index
            self.heading_signals = []
            self.heading_level, self.heading_hidden = int(tag[1]), inherited_hidden
            # End the preceding section before observing the new heading's
            # children, so an unrelated sibling section cannot contaminate it.
            while self.section_stack and self.sections[self.section_stack[-1]]['level'] >= self.heading_level:
                self.section_stack.pop()
        visual = tag in {'img', 'picture', 'svg', 'object', 'embed', 'iframe', 'video', 'canvas'}
        attribute_signal = (attrs.get('role', '').casefold() in {'img', 'link', 'button'}
                  or any(attrs.get(key) for key in ('alt', 'title', 'aria-label', 'data-src', 'srcset',
                                                    'data-product-id', 'data-sku', 'data-product-url'))
                  or bool(re.search(r'url\s*\(', attrs.get('style') or '', re.I)))
        signal = visual or tag in {'a', 'button', 'input', 'select'} or attribute_signal
        if tag in {"script", "style", "nav", "footer", "header"}:
            self.ignored.append(tag)
        if self.ignored:
            if signal or tag in {'script', 'style'}:
                self._suppressed_content('SIGNAL', tag)
            return  # Accounting above happens before extraction suppression.
        if tag == 'table':
            if self.table is not None:
                self.errors.append('NESTED_TABLE')
            # Establish the owner before accounting for attributes on the table
            # itself, including tables whose relevance is known only by headers.
            self.table = {'rows': [], 'caption': '', 'heading': self.headings[-1] if self.headings else '',
                          'startNode': self.node_index,
                          'unsupported': inherited_hidden,
                          'sectionIds': [i for i in self.section_stack if self.sections[i]['scoped']]}
        if tag in {'a', 'button'} and self.control_account is not None:
            self._finish_content(self.control_account, 'UNRESOLVED', 'NESTED_OR_UNCLOSED_CONTROL')
        pending_link = tag == 'a' and self.cell is not None and not attribute_signal
        if signal:
            handle = self._account_content('SIGNAL', tag,
                'PENDING' if pending_link else 'UNRESOLVED',
                'CELL_LINK_REQUIRES_TEXT' if pending_link else 'UNSUPPORTED_SEMANTIC_SIGNAL')
            if tag in {'a', 'button'}:
                self.control_account = handle
        if tag in {"a", "button"}:
            self.control = []
            if attrs.get("rel") == "next" and self.headings and self.headings[-1] in HEADINGS:
                self.errors.append("INCOMPLETE_RELATION_PAGINATION")
        if tag == "caption" and self.table is not None:
            if self.table.get('captionSeen'):
                self.table['unsupported'] = True
            self.table['captionSeen'] = True
            self.caption = []
        elif tag == "tr" and self.table is not None:
            if self.row is not None:
                self.errors.append("UNCLOSED_TABLE_ROW")
            self.row = []
        elif tag in {"td", "th"} and self.row is not None:
            if self.cell is not None:
                self.errors.append("UNCLOSED_TABLE_CELL")
            self.cell = []
            if attrs.get("rowspan", "1") != "1" or attrs.get("colspan", "1") != "1":
                self.table["unsupported"] = True
        if self.table is not None and (tag in {"button", "input", "select"} or inherited_hidden):
            self.table["unsupported"] = True

    def handle_data(self, data):
        if data.strip() and self._suppressed_content('TEXT', '#text'):
            return
        if self.ignored:
            return  # Whitespace only: no meaningful content to account for.
        if data.strip():
            rule = ('TABLE_CELL_TEXT' if self.cell is not None else
                    'TABLE_CAPTION_TEXT' if self.caption is not None else
                    'HEADING_REQUIRES_SUBTREE_COVERAGE' if self.heading is not None and self.table is None else None)
            self._account_content('TEXT', '#text', 'RAW' if rule in {'TABLE_CELL_TEXT','TABLE_CAPTION_TEXT'} else 'PARSED' if rule else 'UNRESOLVED',
                                  rule or 'UNSUPPORTED_TEXT')
        if self.control is not None:
            self.control.append(data)
        if self.cell is not None:
            self.cell.append(data)
        if self.caption is not None:
            self.caption.append(data)
        if self.heading is not None:
            self.heading.append(data)

    def handle_endtag(self, tag):
        for index in range(len(self.element_stack) - 1, -1, -1):
            if self.element_stack[index][0] == tag:
                del self.element_stack[index:]
                break
        for index in range(len(self.visibility_stack) - 1, -1, -1):
            if self.visibility_stack[index][0] == tag:
                del self.visibility_stack[index:]
                break
        if self.ignored:
            if tag in self.ignored:
                if self.ignored[-1] != tag:
                    self.errors.append('UNBALANCED_SUPPRESSED_CONTENT')
                index = len(self.ignored) - 1 - self.ignored[::-1].index(tag)
                del self.ignored[index:]
            return
        if tag in {"a", "button"} and self.control is not None:
            label = " ".join("".join(self.control).split()).casefold()
            if self.control_account is not None and self.control_account[0]['state'] == 'PENDING':
                self._finish_content(self.control_account, 'RAW' if label else 'UNRESOLVED',
                    'TABLE_CELL_TEXT_LINK' if label else 'EMPTY_CELL_LINK')
                if label:
                    self.raw_content.append(self.control_account)
            self.control_account = None
            if (self.headings and self.headings[-1] in HEADINGS and
                    re.search(r"\b(more|next|load|view all|show all)\b", label)):
                self.errors.append("INCOMPLETE_RELATION_PAGINATION")
            self.control = None
        if tag in {"h1", "h2", "h3", "h4", "h5", "h6"} and self.heading is not None:
            self.headings.append(" ".join("".join(self.heading).split()).casefold())
            scoped = (self.headings[-1] in HEADINGS or self.heading_node in self.native_headings
                      or any(self.sections[i]['scoped'] for i in self.section_stack))
            self.section_stack.append(len(self.sections))
            self.sections.append({'heading': self.headings[-1], 'level': self.heading_level,
                                  'scoped': scoped, 'hidden': self.heading_hidden,
                                  'nativeOwned': self.heading_node in self.native_headings,
                                  'unparsedContent': bool(self.heading_signals),
                                  'unparsedNodes': self.heading_signals})
            self.heading = None
        if tag == "caption" and self.caption is not None:
            self.table["caption"] = " ".join("".join(self.caption).split()).casefold()
            self.caption = None
        elif tag in {"td", "th"} and self.cell is not None:
            self.row.append("".join(self.cell).strip())
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.table["rows"].append(self.row)
            self.row = None
        elif tag == "table" and self.table is not None:
            if self.row is not None or self.cell is not None:
                self.errors.append("TRUNCATED_TABLE")
            self.table['endNode'] = self.node_index
            self.tables.append(self.table)
            self.table = None



def _parse_table_capture(body: bytes, part_number: str, native_fragments=(), claimed_tables=()) -> dict:
    """Parse explicit manufacturer tables. No network, heuristic SKU repair or AI."""
    parser = _Tables(native_fragments)
    issues, records, covered_sections = [], [], set()
    try:
        if len(body) > MAX_SOURCE:
            raise ValueError("SOURCE_TOO_LARGE")
        parser.feed(body.decode("utf-8-sig", errors="strict")); parser.close()
    except (ValueError, UnicodeError):
        issues.append("UNREADABLE_SOURCE")
    if parser.table is not None or parser.row is not None or parser.cell is not None or parser.heading is not None:
        issues.append("TRUNCATED_TABLE")
    issues.extend(parser.errors)
    covered_sections.update(i for i, s in enumerate(parser.sections) if s.get('nativeOwned'))
    if parser.control_account is not None and parser.control_account[0]['state'] == 'PENDING':
        parser._finish_content(parser.control_account, 'UNRESOLVED', 'UNCLOSED_CELL_LINK')
    identity_proofs, inclusion_proofs, support_sections, memberships, ownerships = [], [], set(), [], []
    relevant_tables = set()
    # Text callbacks only capture bytes. A bounded schema must consume them
    # before they can certify completeness; unknown qualifiers stay unresolved.
    for table in parser.tables:
        rows = table['rows']
        headers = [h.casefold() for h in rows[0]] if rows else []
        required = {'base part #', 'relation', 'included', 'base market', 'candidate market'}
        candidate_header = 'accessory part #' if 'accessory part #' in headers else 'candidate part #'
        relation_schema = (required | {candidate_header}) <= set(headers) <= (required | {candidate_header, 'product type', 'candidate manufacturer'} | QUALIFIER_COLUMNS)
        membership_schema = set(headers) == {'series', 'manufacturer part #', 'product name'}
        ownership_schema = set(headers) == {'official domain', 'manufacturer'}
        identity_schema = set(headers) in ({'manufacturer part #', 'product name'}, {'manufacturer part #', 'product name', 'manufacturer'})
        support_schema = ownership_schema or membership_schema or identity_schema or set(headers) == {'base part #','included part #','included'}
        schema_ok = (not table['unsupported'] and len(headers) == len(set(headers))
                     and (relation_schema or support_schema) and bool(rows)
                     and all(len(r) == len(headers) for r in rows[1:])
                     and table['caption'] in HEADINGS | {''} | ({'series models'} if membership_schema else set()) | ({'official manufacturer domains'} if ownership_schema else set()))
        if schema_ok and relation_schema:
            schema_ok = all(table_conditions(dict(zip(headers, r, strict=True))) is not None for r in rows[1:])
        table['schemaParsed'] = schema_ok
        table['fragmentKind'] = 'RELATION' if relation_schema else 'SUPPORT' if support_schema else 'UNKNOWN'
        for handle in parser.raw_content:
            if handle[1] is table:
                parser._finish_content(handle, 'PARSED' if schema_ok else 'UNRESOLVED',
                    'EXPLICIT_TABLE_SCHEMA' if schema_ok else 'UNCONSUMED_TABLE_SEMANTICS')
    for index, t in enumerate(parser.tables):
        rows = t['rows']
        headers = [h.casefold() for h in rows[0]] if rows else []
        relevant = (t['startNode'] in claimed_tables or bool(t['sectionIds']) or t['caption'] in HEADINGS or
                    bool(set(headers) & {'accessory part #', 'candidate part #', 'included part #', 'manufacturer part #', 'official domain'}))
        if relevant:
            relevant_tables.add(index + 1)
            if t['unsupported']:
                issues.append('UNPARSED_TABLE_CONTENT')
        if not t['unsupported'] and t['schemaParsed'] and set(headers) == {'series', 'manufacturer part #', 'product name'}:
            for n, cells in enumerate(rows[1:], 1):
                data = dict(zip(headers, cells, strict=True))
                if not all(value.strip() for value in data.values()):
                    issues.append('INCOMPLETE_SERIES_MEMBERSHIP')
                    continue
                locator = f'table[{index+1}]/row[{n+1}]'
                memberships.append({'series': data['series'], 'part': data['manufacturer part #'],
                    'productName': data['product name'], 'locator': locator,
                    'quote': data, 'rule': 'EXPLICIT_SERIES_MEMBERSHIP_V1'})
                identity_proofs.append({'column': 'manufacturer part #', 'partNumber': data['manufacturer part #'],
                    'productName': data['product name'], 'locator': locator, 'quote': data})
        if not t['unsupported'] and t['schemaParsed'] and set(headers) == {'official domain', 'manufacturer'}:
            for n, cells in enumerate(rows[1:], 1):
                data = dict(zip(headers, cells, strict=True))
                ownerships.append({'domain': data['official domain'], 'manufacturer': data['manufacturer'],
                    'locator': f'table[{index+1}]/row[{n+1}]', 'quote': data, 'rule': 'EXPLICIT_DOMAIN_OWNERSHIP_V1'})
        if (not t['unsupported'] and t['schemaParsed'] and set(headers) in (
                {'manufacturer part #', 'product name'}, {'manufacturer part #', 'product name', 'manufacturer'})):
            for n, cells in enumerate(rows[1:], 1):
                data = dict(zip(headers, cells, strict=True))
                if 'manufacturer' in data and not data['manufacturer']:
                    issues.append('EMPTY_MANUFACTURER_IDENTITY')
                identity_proofs.append({'column': 'manufacturer part #', 'partNumber': data['manufacturer part #'],
                    'productName': data['product name'], 'manufacturer': data.get('manufacturer', ''),
                    'locator': f'table[{index+1}]/row[{n+1}]'})
        headers = [h.casefold() for h in rows[0]] if rows else []
        if (not t['unsupported'] and set(headers) == {'base part #', 'included part #', 'included'}
                and len(headers) == 3):
            if any(parser.sections[i]['heading'] in {'product includes','scope of delivery'} for i in t['sectionIds']):
                covered_sections.update(t['sectionIds']); support_sections.update(t['sectionIds'])
            for n, cells in enumerate(rows[1:], 1):
                if len(cells) != 3:
                    issues.append('INCOMPLETE_INCLUSION_ROW'); continue
                data = dict(zip(headers, cells, strict=True))
                state = {'yes': 'INCLUDED', 'no': 'NOT_INCLUDED', 'not included': 'NOT_INCLUDED',
                         'sold separately': 'NOT_INCLUDED'}.get(data['included'].casefold(), 'UNKNOWN')
                inclusion_proofs.append({'base':data['base part #'], 'candidate':data['included part #'],
                    'state':state, 'scope':'EXACT_VARIANT', 'locator':f'table[{index+1}]/row[{n+1}]', 'quote':data})
    applicable_tables = 0
    for index, table in enumerate(parser.tables):
        rows = table["rows"]
        headers = [s.casefold() for s in rows[0]] if rows else []
        if (set(headers) in ({'manufacturer part #', 'product name'}, {'manufacturer part #', 'product name', 'manufacturer'}, {'official domain', 'manufacturer'})
                or set(headers) == {'series', 'manufacturer part #', 'product name'}
                or set(headers) == {'base part #', 'included part #', 'included'}):
            continue  # Identity evidence is not a relationship table.
        relevant = (table['startNode'] in claimed_tables or table["caption"] in HEADINGS or bool(table['sectionIds'])
                    or "accessory part #" in headers or "candidate part #" in headers)
        if not relevant:
            continue
        covered_sections.update(table['sectionIds'])
        candidate_header = "accessory part #" if "accessory part #" in headers else "candidate part #"
        required = {"base part #", candidate_header, "relation", "included", "base market", "candidate market"}
        if (table["unsupported"] or not required <= set(headers)
                or len(headers) != len(set(headers))):
            issues.append("UNSUPPORTED_RELATION_TABLE")
            continue
        found = False
        for row_index, cells in enumerate(rows[1:], 1):
            if len(cells) != len(headers):
                issues.append("INCOMPLETE_RELATION_ROW"); continue
            data = dict(zip(headers, cells, strict=True))
            # An explicit manufacturer enumeration is allowed; a family prefix
            # or wildcard is never used to infer current-SKU membership.
            members = [s.strip() for s in data["base part #"].split(",")]
            if not any(part_numbers_match(s, part_number) for s in members):
                continue
            found = True
            if 'candidate manufacturer' in data and not data['candidate manufacturer']:
                issues.append('EMPTY_CANDIDATE_MANUFACTURER')
            row_locator = f'table[{index + 1}]/row[{row_index + 1}]'
            conditions = [{**c, 'locator': row_locator + f'/column[{headers.index(c["column"]) + 1}]'}
                          for c in table_conditions(data) or []]
            included_statement = inclusion_statement(data['included'], part_number)
            included = ('yes' if included_statement['state'] == 'INCLUDED' else 'no') if included_statement else data['included'].casefold()
            record = {"base": part_number, "candidate": data[candidate_header],
                      "candidateManufacturer": data.get('candidate manufacturer', ''),
                      "relation": data["relation"].casefold(), "included": included,
                      'conditions': conditions,
                      "hasInclusionEvidence": bool(data['included'].strip()),
                      "baseMarket": data["base market"], "candidateMarket": data["candidate market"],
                      "productType": data.get("product type", ""),
                      "locator": f"table[{index + 1}]/row[{row_index + 1}]",
                      "sectionHeadings": [parser.sections[i]['heading'] for i in table['sectionIds']],
                      "sectionLocators": [f'heading[{i + 1}]' for i in table['sectionIds']],
                      "quote": data, "heading": table["caption"] or table["heading"]}
            record['identityProofs'] = [p for p in identity_proofs if p['partNumber'] == record['candidate'].strip()]
            for condition in conditions:
                if condition['kind'] == 'INCLUSION':
                    inclusion_proofs.append({**condition, 'candidate': record['candidate'], 'scope': 'EXACT_VARIANT'})
            records.append(record)
        if found:
            applicable_tables += 1
        else:
            issues.append("EXACT_BASE_SCOPE_NOT_FOUND")
    section_coverage = [
        {'locator': f'heading[{index + 1}]', 'heading': section['heading'],
         'covered': index in covered_sections, 'hidden': section['hidden'],
         'unparsedContent': section['unparsedContent'],
         **({'unparsedNodes': section['unparsedNodes']} if section['unparsedNodes'] else {})}
        for index, section in enumerate(parser.sections) if section['scoped']]
    if any(not section['covered'] or section['hidden'] or section['unparsedContent']
           for section in section_coverage):
        issues.append("UNPARSED_RELATION_SECTION")
    if not applicable_tables:
        issues.append("NO_COMPLETE_EXACT_RELATION_TABLE")
    # A parsed negative is not unknown text, but an independent positive in the
    # same document is still a semantic conflict. Preserve capture-level veto as
    # well as the resolver's HOLD; do not certify the contradictory document.
    relation_polarities = {}
    for record in records:
        if record['relation'] not in {'accessory', 'accessories'}:
            continue
        conditions = [c for c in record.get('conditions', [])
                      if c['kind'] == 'COMPATIBILITY' and c['base'] == part_number]
        polarities = {c['compatible'] for c in conditions} or {True}
        relation_polarities.setdefault((record.get('candidateManufacturer', ''), record['candidate']), set()).update(polarities)
    if any(len(values) > 1 for values in relation_polarities.values()):
        issues.append('CONFLICTING_EXACT_RELATION_CONDITIONS')
    relation_markup = any(section['heading'] in HEADINGS and index not in support_sections
                          for index, section in enumerate(parser.sections)) or any(
        any(h.casefold() in {'accessory part #','candidate part #'} for h in t['rows'][0])
        for t in parser.tables if t['rows'])
    role = 'PRIMARY' if relation_markup else ('SUPPORT' if identity_proofs or inclusion_proofs or ownerships else 'UNKNOWN')
    if role == 'SUPPORT':
        issues = [i for i in issues if i != 'NO_COMPLETE_EXACT_RELATION_TABLE']
    return {"version": VERSION, "partNumber": part_number, 'profile':'EXPLICIT_TABLE_V1',
            'captureRole':role, 'identities':identity_proofs, 'inclusions':inclusion_proofs, 'seriesMemberships': memberships, 'ownerships': ownerships,
            'explicitRelationTable':any(any(h.casefold() in {'accessory part #','candidate part #'}
                for h in t['rows'][0]) for t in parser.tables if t['rows']),
            'sectionCoverage': section_coverage,
            'fragments': [{'profile': 'EXPLICIT_TABLE_V1', 'locator': f'table[{i+1}]',
                'startNode': t['startNode'], 'endNode': t['endNode'], 'kind': t['fragmentKind'],
                'state': 'PARSED' if t['schemaParsed'] else 'UNRESOLVED',
                'reason': 'EXPLICIT_TABLE_SCHEMA' if t['schemaParsed'] else 'UNCONSUMED_TABLE_SEMANTICS'}
                for i, t in enumerate(parser.tables)],
            'contentAccounting': [entry for entry in parser.content_accounting
                if entry['sectionLocators'] or entry['tableIndex'] in relevant_tables
                or (entry['headingIndex'] is not None and entry['headingIndex'] <= len(parser.sections)
                    and parser.sections[entry['headingIndex']-1]['scoped'])],
            "records": records, "issues": sorted(set(issues)),
            "status": "COMPLETE" if not issues else "INCOMPLETE"}



def parse_capture(body: bytes, part_number: str, source_url: str = '') -> dict:
    """Compose physical fragment owners; no cross-source proof hydration here."""
    from product_mvp.fields.accessories.pagination import observe, OBLIGATION
    pagination = observe(body, source_url)
    fragments = [pagination['fragment']] if pagination and pagination.get('status') == 'PARSED' else []
    result = _parse_capture_profiles(body, part_number, source_url, fragments)
    from product_mvp.fields.accessories.trumpf import observe
    manufacturer = observe(body, source_url)
    if manufacturer is not None:
        result['manufacturerObservations'] = manufacturer
        # Observing a new physical catalog scope does not make its mixed
        # semantics complete, even if another fragment already parsed well.
        result['issues'] = sorted(set(result['issues'] + ['TRUMPF_CATALOG_SCOPE_SEMANTICS_UNRESOLVED']
                                     + manufacturer['issues']))
        result['status'] = 'INCOMPLETE'
    if pagination:
        result['pagination'] = pagination
        result['issues'] = sorted(set(result['issues'] + [OBLIGATION]))
        result['status'] = 'INCOMPLETE'
    return result



def _parse_capture_profiles(body, part_number, source_url, pagination_fragments):
    table = _parse_table_capture(body, part_number, pagination_fragments)
    from product_mvp.fields.accessories.html import parse_html
    native = parse_html(body, part_number, source_url, table_fragments=table['fragments'], series_memberships=table['seriesMemberships'],
                        pagination_fragments=pagination_fragments)
    if native is None:
        return table
    table = _parse_table_capture(body, part_number, native['ownedFragments'] + pagination_fragments, native['delegatedTables'])
    coverage = native['coverage']
    page_part = native.get('pagePart') or ''
    is_base = part_numbers_match(page_part, part_number) if page_part else False
    records=[]
    for item in sorted(native['relations'] + native['classifiedNonAccessories'],
                       key=lambda r: int(r['locator'].rsplit('node=', 1)[-1])):
        # An accessory-page relation can support this base only with explicit
        # exact base binding. Unrelated own accessories do not change its list.
        if not part_numbers_match(item['base'], part_number):
            continue
        records.append({'base':item['base'],'candidate':item['candidate'],
            'applicabilityProof': item.get('applicabilityProof'),
            'conditions': item.get('conditions', []),
            'relation':item['group'],'included':item.get('included','unknown'),
            'hasInclusionEvidence':item.get('included') in {'yes','no','sold separately','not included'},
            'baseMarket':item.get('baseMarket',''),'candidateMarket':item.get('candidateMarket',''),
            'marketScope':item.get('marketScope',''),
            'productType':item.get('productType',''),'locator':item['locator'],'quote':item['quote'],
            'heading':item.get('heading',item['group']),'identityProofs':[],
            'scope':item.get('scope','UNVERIFIED'),'direction':item['direction'],'sourceRole':item['sourceRole']})
    identities=[{**p, 'column':'manufacturer part #','partNumber':p['part']} for p in native['identities']]
    # Relevant unknown/hidden base sections remain PRIMARY and block readiness.
    directional_edges = native.get('directionalEdges', [])
    for edge in directional_edges:
        if edge['status'] != 'VERIFIED' or edge['object'] != part_number or edge['subject'] == part_number:
            continue
        records.append({'base': part_number, 'candidate': edge['subject'],
            'relation': 'compatible hosts', 'direction': 'ACCESSORY_FOR_BASE',
            'sourceRole': 'CANDIDATE_ACCESSORY', 'scope': 'EXACT_VARIANT',
            'directionalProof': edge, 'conditions': edge['conditions'], 'included': 'unknown', 'hasInclusionEvidence': False,
            'baseMarket': edge['baseMarket'], 'candidateMarket': edge['candidateMarket'], 'marketScope': edge['marketScope'],
            'productType': '', 'locator': edge['relationLocator'], 'quote': edge['relationQuote'],
            'heading': 'compatible hosts', 'identityProofs': []})
    host_only = bool(directional_edges) and not native.get('primaryEnumerationPresent') and not coverage['issues']
    role = 'PRIMARY' if (is_base or native.get('hasRequestedSeriesScope')) and coverage['relationPresent'] and not host_only else (
        'SUPPORT' if identities or native['inclusions'] else 'UNKNOWN')
    issues=list(native['issues'])
    if role == 'PRIMARY' or role == 'UNKNOWN':
        if not coverage['relationComplete']:
            issues.extend(coverage['issues'])
            issues.append('INCOMPLETE_NATIVE_RELATION_CAPTURE')
    # A profile abstains only at a named physical fragment claimed by its peer.
    # It does not erase raw constraints or infer that one successful candidate
    # certifies other sections. The table parser still audits all non-owned text.
    table_issues = list(table['issues'])
    if role == 'PRIMARY' and coverage['relationPresent']:
        table_issues = [i for i in table_issues if i != 'NO_COMPLETE_EXACT_RELATION_TABLE']
    # Native-only sources retain the native completeness rules; table-specific
    # "no relation table" is not a competing requirement for them.
    has_tables = bool(table['fragments'])
    if has_tables or table['explicitRelationTable']:
        issues.extend(table_issues)
    records = table['records'] + records
    identities = table['identities'] + identities
    inclusions = table['inclusions'] + native['inclusions']
    if table['explicitRelationTable']:
        role = 'PRIMARY'
    elif role == 'UNKNOWN' and (identities or inclusions):
        role = 'SUPPORT'
    return {'version':VERSION,'partNumber':part_number,'profile':native['profile'],'captureRole':role,
            'identities':identities,'inclusions':inclusions,'records':records,'ownerships':table['ownerships'],
            'directionalEdges': directional_edges,
            'fragments': table['fragments'] + native['ownedFragments'],
            'tableObservations': table,
            'nativeObservations':native,'issues':sorted(set(issues)),
            'status':'COMPLETE' if not issues else 'INCOMPLETE'}
