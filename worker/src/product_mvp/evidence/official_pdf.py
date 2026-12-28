"""Review-only official PDF claims, bound to a unique exact-SKU table row."""
import re
import fitz
from product_mvp.adapter_contract import FieldEvidence, Provenance, ClaimScope, ClaimStatus
from product_mvp.evidence.pdf import extract_exact_pdf_table_row, PdfScopedRowStatus
from product_mvp.fields.specification import prose_pairs


def official_pdf_evidence(document, part_number):
    row = extract_exact_pdf_table_row(document, part_number)
    if row.status != PdfScopedRowStatus.EXACT_ROW_FOUND:
        return ()
    output = []

    def add(parameter, value, locator, scope=ClaimScope.EXACT_VARIANT, field='Specification'):
        output.append(FieldEvidence(field=field,
            value={'parameter': parameter, 'value': value} if field == 'Specification' else value,
            source_label=parameter,
            provenance=Provenance(url=document.final_url, excerpt=f'{locator}: {parameter}: {value}',
                method='official_pdf_scoped_v1:' + locator, captured_at=document.fetched_at, source_sha256=document.sha256),
            claim_status=ClaimStatus.MISSING, claim_scope=scope, review_required=True,
            review_reason='PDF_HEADER_MAPPING_AND_APPLICABILITY_REVIEW'))

    for cell in row.cells:
        if cell.value.casefold() == part_number.casefold():
            continue
        add(cell.header, cell.value, f'page={cell.page};table={cell.table_index};row={cell.row_index};column={cell.column_index}')
    with fitz.open(stream=document.body, filetype='pdf') as pdf:
        for page_number in sorted({c.page for c in row.cells}):
            page = pdf[page_number - 1]
            for ti, table in enumerate(page.find_tables().tables, 1):
                rows = table.extract()
                for ri, cells in enumerate(rows):
                    normalized = [' '.join((c or '').split()) for c in cells]
                    if normalized == ['Part Name', 'Material']:
                        for rj, values in enumerate(rows[ri+1:], ri+2):
                            if len(values) == 2 and all(values):
                                add(' '.join(values[0].split()) + ' material', ' '.join(values[1].split()),
                                    f'page={page_number};table={ti};row={rj};column=2', ClaimScope.FAMILY_SERIES)
                        break
            text = page.get_text()
            for match in re.finditer(r'Max (Pressure|Temperature):\s*([^\n]+)', text):
                add('Max ' + match[1], match[2].strip(), f'page={page_number};label={match[1]}', ClaimScope.FAMILY_SERIES)
            # Retain the full specification prose as family source material, not exact facts.
            if 'SPECIFICATION:' in text and 'MATERIAL LIST' in text:
                body = text.split('SPECIFICATION:', 1)[1].split('MATERIAL LIST', 1)[0].strip()
                add('PDF specification prose', body, f'page={page_number};section=SPECIFICATION', ClaimScope.FAMILY_SERIES, 'Description')
                for parameter, value, excerpt in prose_pairs(body):
                    add(parameter, value, f'page={page_number};section=SPECIFICATION;prose_rule=v1;quote={excerpt}', ClaimScope.FAMILY_SERIES)
    return tuple(output)
