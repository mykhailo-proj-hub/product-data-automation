"""Bounded, offline Merrill single-family PDF variant evidence.

This profile recognizes the one-page Deluxe drain-back specification layout,
not arbitrary family PDFs. Materials describe construction, never a complete
scope of delivery. Dependencies are a separate business-policy decision.
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict
from decimal import Decimal

import fitz

from product_mvp.fields.variants.source import verify_document

from product_mvp.adapter_contract import (
    ClaimScope, ClaimStatus, ExtractionResult, ExtractionStatus, FieldEvidence,
    ProductCandidate, Provenance, normalize_part_number,
)
from product_mvp.evidence.claims import atomic_claims
from product_mvp.evidence.pdf import (extract_exact_pdf_table_row, PdfScopedRowStatus,
                                     find_part_number_in_pdf, PdfPartMatchStatus)

PROFILE = 'MERRILL_SINGLE_FAMILY_PDF_VARIANTS_V1'
HEADERS = ('Part No.', 'Bury Depth', 'Overall Length', 'Width', 'Weight (lbs)')
SECTION = 'ANY TEMP® H-3000 SERIES WITH DRAIN BACK - DELUXE'
MATERIAL_PARTS = frozenset({
    'Head', 'Steel Collar', 'Cap Screws', 'Heating Cable', 'Insulation',
    'Quad Ring Seals', 'Plunger Assembly', 'Valve Body', 'Inlet Bushing',
    'Inner Riser Pipe', 'Stand Pipe',
})
FIELDS = (
    ('bury_depth', 'Bury depth', 'ft'),
    ('overall_length', 'Overall length', 'in'),
    ('manufacturer_width', 'Manufacturer width', 'in'),
    ('weight', 'Weight', 'lb'),
)
_NUMBER = r'(?:0|[1-9][0-9]*)(?:\.[0-9]+)?'
_NOISE = re.compile(
    r'(?i)\b(?:warning|caution|disclaimer|contact|cart|price|shipping|gross|'
    r'optional|except|excluding|only|for|models?|variants?|varies|unknown|tbd|incomplete|partial|not|see|etc)\b|'
    r'https?://|www\.|@|\$|\.\.\.|…')
_APPLICABILITY = re.compile(
    r'(?i)\b(?:appl(?:y|ies|icable)\s+(?:only|to)|except(?:ing)?|excluding|'
    r'(?:materials?|construction)\s+(?:var(?:y|ies)|only)|'
    r'(?:standard|deluxe)\s+(?:models?|variants?)\s+only)\b')


def _text(value):
    return ' '.join(str(value).split()) if value is not None else ''


def _measure(value, unit):
    """Only explicit foot/inch cells or the explicit Weight (lbs) column."""
    suffix = {'ft': r"(?:ft|['’′])", 'in': r'(?:in|["”″])', 'lb': ''}[unit]
    match = re.fullmatch(r'(' + _NUMBER + r')\s*' + suffix, value)
    if not match or Decimal(match[1]) <= 0:
        raise ValueError('INVALID_NUMERIC_VALUE_OR_UNIT')
    return {'value': format(Decimal(match[1]).normalize(), 'f'), 'unit': unit}


def _validated_tables(tables):
    """Require the complete supported two-table schema; never discard extras."""
    if len(tables) != 2:
        raise ValueError('UNSUPPORTED_TABLE_COUNT')
    normalized = [[[_text(cell) for cell in row] for row in table] for table in tables]
    material, dimensions = normalized
    if (len(material) != len(MATERIAL_PARTS) + 2
            or material[:2] != [['MATERIAL LIST', ''], ['Part Name', 'Material']]):
        raise ValueError('UNSUPPORTED_MATERIAL_TABLE')
    parts = [row[0] for row in material[2:] if len(row) == 2]
    if len(parts) != len(set(parts)) or set(parts) != MATERIAL_PARTS:
        raise ValueError('INCOMPLETE_OR_DUPLICATE_CONSTRUCTION_PARTS')
    for row in material[2:]:
        if (len(row) != 2 or not 2 <= len(row[1]) <= 100
                or _NOISE.search(row[1]) or not re.search(r'[A-Za-z]', row[1])):
            raise ValueError('UNSUPPORTED_MATERIAL_VALUE')
    if (len(dimensions) < 3 or dimensions[0] != ['DIMENSIONS', '', '', '', '']
            or tuple(dimensions[1]) != HEADERS):
        raise ValueError('UNSUPPORTED_DIMENSION_HEADERS')
    rows, seen = [], set()
    for row_index, row in enumerate(dimensions[2:], 3):
        if (len(row) != 5 or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._/-]{1,63}', row[0])):
            raise ValueError('MALFORMED_DIMENSION_ROW')
        key = normalize_part_number(row[0])
        if key in seen:
            raise ValueError('DUPLICATE_PART_ROW')
        seen.add(key)
        parsed = {'partNumber': row[0], 'rowIndex': row_index}
        for cell, (semantic, _parameter, unit) in zip(row[1:], FIELDS):
            parsed[semantic] = _measure(cell, unit)
        rows.append(parsed)
    materials = sorted([{'part': row[0], 'material': row[1]} for row in material[2:]],
                       key=lambda item: item['part'])
    signature = json.dumps({'section': SECTION, 'materials': materials},
                           ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return rows, materials, signature


def _claims(document, part_number, evidence, identity=None):
    result = ExtractionResult(ExtractionStatus.EXACT if identity else ExtractionStatus.REVIEW,
        part_number, document.final_url, identity, tuple(evidence), (), PROFILE, document)
    return tuple(asdict(claim) for claim in atomic_claims(result))


def _blocked(document, part_number, reason, *, hold=False, excerpt='', retain=False):
    claims = ()
    if retain:
        proof = Provenance(document.final_url, excerpt or reason, PROFILE + ':unresolved',
                           document.fetched_at, document.sha256)
        evidence = FieldEvidence('Specification', {'parameter': 'PDF variant evidence', 'value': reason},
            'PDF variant evidence', proof, ClaimStatus.CONFLICT if hold else ClaimStatus.MISSING,
            ClaimScope.EXACT_VARIANT, True, reason)
        claims = _claims(document, part_number, (evidence,))
    return {'status': 'HOLD' if hold else 'REVIEW', 'issues': (reason,), 'claims': claims, 'table': None}


def merrill_pdf_variant_evidence(document, part_number):
    """Return atomic claims plus inspectable same-table evidence, or fail closed.

    ``table.rows`` retains each row's explicit number/unit pairs. It is evidence
    for downstream policy, not a manufacturer claim about causal dependencies.
    Unrelated/nonmatching PDF shapes have no table proof. Malformed matching
    tables retain an unresolved claim so they cannot disappear from inventory.
    """
    verify_document(document)
    if (document.content_type.split(';', 1)[0].strip().lower() != 'application/pdf'
            or not document.body.startswith(b'%PDF-')):
        return _blocked(document, part_number, 'NOT_A_PDF')
    if not isinstance(part_number, str) or not part_number.strip():
        return _blocked(document, '', 'PART_NUMBER_REQUIRED')
    row = extract_exact_pdf_table_row(document, part_number, part_headers=('Part No.',))
    if row.status != PdfScopedRowStatus.EXACT_ROW_FOUND:
        match = find_part_number_in_pdf(document, part_number)
        return _blocked(document, part_number, str(row.status),
            hold=row.status == PdfScopedRowStatus.AMBIGUOUS,
            retain=row.status in {PdfScopedRowStatus.AMBIGUOUS, PdfScopedRowStatus.INVALID_PDF}
                   or match.status == PdfPartMatchStatus.EXACT_TEXT_FOUND,
            excerpt=row.reason + ' | ' + ' | '.join(match.excerpts))
    row_excerpt = ' | '.join(f'{cell.header}: {cell.value}' for cell in row.cells)
    try:
        with fitz.open(stream=document.body, filetype='pdf') as pdf:
            if pdf.needs_pass or pdf.page_count != 1:
                raise ValueError('UNSUPPORTED_MULTIPAGE_OR_ENCRYPTED_PDF')
            page = pdf[0]
            lines = [_text(line) for line in page.get_text('text').splitlines() if _text(line)]
            if (lines[:3] != ['ANY TEMP® H-3000 SERIES', 'WITH DRAIN BACK - DELUXE', 'SPECIFICATION:']
                    or lines.count('SPECIFICATION:') != 1
                    or lines.count('MATERIAL LIST') != 1 or lines.count('DIMENSIONS') != 1):
                raise ValueError('UNSUPPORTED_SINGLE_FAMILY_SECTION')
            prominent = [
                _text(''.join(span.get('text', '') for span in line.get('spans', [])))
                for block in page.get_text('dict').get('blocks', [])
                for line in block.get('lines', [])
                if any(span.get('size', 0) > 14 for span in line.get('spans', []))
            ]
            uppercase_headings = [line for line in lines if line.isupper() and len(line) > 8 and ' ' in line]
            allowed_headings = {lines[0], lines[1], 'SPECIFICATION:', 'MATERIAL LIST', 'DIMENSIONS'}
            if (prominent != lines[:2] or set(uppercase_headings) - allowed_headings
                    or _APPLICABILITY.search(' '.join(lines))):
                raise ValueError('AMBIGUOUS_CONSTRUCTION_SECTION_APPLICABILITY')
            tables = page.find_tables().tables
            parsed_rows, materials, signature = _validated_tables([table.extract() for table in tables])
            # The materials and dimension tables share the single headed section,
            # aligned side-by-side; separate sections are not silently combined.
            if (tables[0].bbox[2] >= tables[1].bbox[0]
                    or abs(tables[0].bbox[1] - tables[1].bbox[1]) > 5):
                raise ValueError('UNSUPPORTED_CONSTRUCTION_TABLE_PLACEMENT')
            selected = [item for item in parsed_rows
                        if normalize_part_number(item['partNumber']) == normalize_part_number(part_number)]
            if (len(selected) != 1 or len(row.cells) != 5
                    or tuple(cell.header for cell in row.cells) != HEADERS
                    or any(cell.page != 1 or cell.table_index != 2
                           or cell.row_index != selected[0]['rowIndex'] for cell in row.cells)):
                raise ValueError('EXACT_ROW_BINDING_MISMATCH')
            selected = selected[0]
    except (fitz.FileDataError, RuntimeError, TypeError, ValueError, IndexError) as error:
        reason = str(error) if isinstance(error, ValueError) else 'PDF_PARSE_FAILED'
        return _blocked(document, part_number, reason, hold=reason == 'DUPLICATE_PART_ROW',
                        excerpt=row_excerpt, retain=True)

    locator = f"page=1;table=2;row={selected['rowIndex']}"
    identity = ProductCandidate(part_number, selected['partNumber'], document.final_url, '', 0,
        Provenance(document.final_url, row_excerpt, PROFILE + ':' + locator + ';column=1',
                   document.fetched_at, document.sha256))
    evidence = []
    for column, (semantic, parameter, unit) in enumerate(FIELDS, 2):
        value = selected[semantic]['value'] + ' ' + unit
        evidence.append(FieldEvidence('Specification', {'parameter': parameter, 'value': value}, parameter,
            Provenance(document.final_url, row_excerpt, PROFILE + ':' + locator + f';column={column}',
                       document.fetched_at, document.sha256),
            ClaimStatus.SUPPORTED_CURRENT, ClaimScope.EXACT_VARIANT))
    construction_excerpt = (SECTION + ' | ' + row_excerpt + ' | MATERIAL LIST | Part Name | Material | '
                            + ' | '.join(item['part'] + ': ' + item['material'] for item in materials))
    evidence.append(FieldEvidence('Product construction', signature, 'Product construction',
        Provenance(document.final_url, construction_excerpt,
                   PROFILE + ':' + locator + ';section=single_family;materials_table=1;material_rows=3-13',
                   document.fetched_at, document.sha256),
        ClaimStatus.SUPPORTED_CURRENT, ClaimScope.EXACT_VARIANT))
    claims = _claims(document, part_number, evidence, identity)
    proof = {'sourceSha256': document.sha256, 'sourceUrl': document.final_url,
        'page': 1, 'tableIndex': 2, 'rowIndex': selected['rowIndex'], 'headers': list(HEADERS),
        'partNumbers': [item['partNumber'] for item in parsed_rows], 'rows': parsed_rows,
        'constructionSignature': signature, 'constructionClaimId': claims[-1]['claim_id'],
        'locator': 'page=1;table=2', 'profile': PROFILE}
    return {'status': 'SUPPORTED', 'issues': (), 'claims': claims, 'table': proof}


def merrill_pdf_variant_claims(document, part_number):
    """Compatibility interface: atomic-claim dictionaries only."""
    return merrill_pdf_variant_evidence(document, part_number)['claims']
