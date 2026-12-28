from __future__ import annotations

from contextlib import contextmanager
import re
import unicodedata
from dataclasses import dataclass
from enum import StrEnum

import fitz

from product_mvp.evidence.pdf_read_scope import open_pdf, parsed_pdf_value

from product_mvp.adapter_contract import (
    ClaimScope,
    ClaimStatus,
    FieldEvidence,
    Provenance,
    SourceDocument,
    normalize_part_number,
)


class PdfPartMatchStatus(StrEnum):
    EXACT_TEXT_FOUND = "EXACT_TEXT_FOUND"
    NO_MATCH = "NO_MATCH"
    INVALID_PDF = "INVALID_PDF"


class PdfScopedRowStatus(StrEnum):
    EXACT_ROW_FOUND = "EXACT_ROW_FOUND"
    NO_SCOPED_ROW = "NO_SCOPED_ROW"
    AMBIGUOUS = "AMBIGUOUS"
    INVALID_PDF = "INVALID_PDF"


@dataclass(frozen=True, slots=True)
class PdfPartMatch:
    status: PdfPartMatchStatus
    requested_part_number: str
    pages: tuple[int, ...]
    excerpts: tuple[str, ...]
    reason: str


@dataclass(frozen=True, slots=True)
class PdfTableCell:
    page: int
    table_index: int
    row_index: int
    column_index: int
    header: str
    value: str


@dataclass(frozen=True, slots=True)
class PdfScopedRow:
    status: PdfScopedRowStatus
    requested_part_number: str
    cells: tuple[PdfTableCell, ...]
    matched_row_count: int
    reason: str


_DEFAULT_PART_HEADERS = frozenset(
    {
        "part #",
        "part number",
        "part no",
        "part no.",
        "part number #",
        "sku",
    }
)


def _cell_text(value: object) -> str:
    if value is None:
        return ""
    return " ".join(unicodedata.normalize("NFC", str(value)).split())


def _header_key(value: object) -> str:
    return _cell_text(value).casefold()


def _scoped_rows_from_tables(
    *,
    tables: list[list[list[object]]],
    page_number: int,
    part_number: str,
    part_headers: frozenset[str],
) -> list[tuple[PdfTableCell, ...]]:
    matches: list[tuple[PdfTableCell, ...]] = []
    for table_index, rows in enumerate(tables, start=1):
        if not rows:
            continue
        header_match: tuple[int, int] | None = None
        for header_row_index, row in enumerate(rows[:6]):
            keys = [_header_key(cell) for cell in row]
            part_columns = [
                index for index, key in enumerate(keys) if key in part_headers
            ]
            if len(part_columns) == 1 and sum(bool(key) for key in keys) >= 2:
                header_match = (header_row_index, part_columns[0])
                break
        if header_match is None:
            continue
        header_row_index, part_column = header_match
        headers = [_cell_text(cell) for cell in rows[header_row_index]]
        for row_index, row in enumerate(rows[header_row_index + 1 :], start=header_row_index + 2):
            if part_column >= len(row):
                continue
            observed_part = _cell_text(row[part_column])
            if not observed_part or normalize_part_number(observed_part) != normalize_part_number(part_number):
                continue
            cells = tuple(
                PdfTableCell(
                    page=page_number,
                    table_index=table_index,
                    row_index=row_index,
                    column_index=column_index,
                    header=headers[column_index - 1],
                    value=_cell_text(value),
                )
                for column_index, value in enumerate(row, start=1)
                if column_index <= len(headers)
                and headers[column_index - 1]
                and _cell_text(value)
            )
            if cells:
                matches.append(cells)
    return matches


def extract_exact_pdf_table_row(
    document: SourceDocument,
    part_number: str,
    *,
    part_headers: tuple[str, ...] = tuple(_DEFAULT_PART_HEADERS),
    pages: tuple[int, ...] | None = None,
) -> PdfScopedRow:
    """Extract only the unique table row whose Part # cell is an exact match.

    Nearby prose and neighbouring product rows are deliberately ignored. The
    returned cells remain review-only candidates until source and header mapping
    are approved by the project workflow.
    """

    normalized_headers = frozenset(_header_key(item) for item in part_headers if _header_key(item))
    if (
        not part_number.strip()
        or not normalized_headers
        or not document.body.startswith(b"%PDF-")
    ):
        return PdfScopedRow(
            status=PdfScopedRowStatus.INVALID_PDF,
            requested_part_number=part_number,
            cells=(),
            matched_row_count=0,
            reason="A parseable PDF, Part #, and approved Part # header are required",
        )

    matched_rows: list[tuple[PdfTableCell, ...]] = []
    try:
        with fitz.open(stream=document.body, filetype="pdf") as pdf:
            if pdf.needs_pass or pdf.page_count < 1:
                raise ValueError("PDF is encrypted or empty")
            page_numbers = pages or tuple(range(1, pdf.page_count + 1))
            if any(page < 1 or page > pdf.page_count for page in page_numbers):
                raise ValueError("Requested PDF page is outside the document")
            for page_number in page_numbers:
                page = pdf[page_number - 1]
                finder = page.find_tables()
                extracted_tables = [table.extract() for table in finder.tables]
                matched_rows.extend(
                    _scoped_rows_from_tables(
                        tables=extracted_tables,
                        page_number=page_number,
                        part_number=part_number,
                        part_headers=normalized_headers,
                    )
                )
    except (fitz.FileDataError, RuntimeError, TypeError, ValueError):
        return PdfScopedRow(
            status=PdfScopedRowStatus.INVALID_PDF,
            requested_part_number=part_number,
            cells=(),
            matched_row_count=0,
            reason="PDF tables could not be safely parsed",
        )

    if not matched_rows:
        return PdfScopedRow(
            status=PdfScopedRowStatus.NO_SCOPED_ROW,
            requested_part_number=part_number,
            cells=(),
            matched_row_count=0,
            reason="No table row has both an approved Part # header and exact Part # cell",
        )
    if len(matched_rows) != 1:
        return PdfScopedRow(
            status=PdfScopedRowStatus.AMBIGUOUS,
            requested_part_number=part_number,
            cells=(),
            matched_row_count=len(matched_rows),
            reason="Exact Part # occurs in more than one scoped PDF table row",
        )
    return PdfScopedRow(
        status=PdfScopedRowStatus.EXACT_ROW_FOUND,
        requested_part_number=part_number,
        cells=matched_rows[0],
        matched_row_count=1,
        reason="Unique exact Part # table row found; source and field mapping still require approval",
    )


def _horizontal_groups(
    words: list[tuple[float, float, float, float, str, int, int, int]],
    *,
    gap: float = 10.0,
) -> list[list[tuple[float, float, float, float, str, int, int, int]]]:
    groups: list[list[tuple[float, float, float, float, str, int, int, int]]] = []
    for word in sorted(words, key=lambda item: (item[0], item[1])):
        if not groups or word[0] - groups[-1][-1][2] > gap:
            groups.append([word])
        else:
            groups[-1].append(word)
    return groups


def _vertical_lines(
    words: list[tuple[float, float, float, float, str, int, int, int]],
    *,
    tolerance: float,
) -> list[list[tuple[float, float, float, float, str, int, int, int]]]:
    lines: list[list[tuple[float, float, float, float, str, int, int, int]]] = []
    centers: list[float] = []
    for word in sorted(words, key=lambda item: (((item[1] + item[3]) / 2), item[0])):
        center = (word[1] + word[3]) / 2
        if not lines or abs(center - centers[-1]) > tolerance:
            lines.append([word])
            centers.append(center)
        else:
            lines[-1].append(word)
            centers[-1] = sum((item[1] + item[3]) / 2 for item in lines[-1]) / len(
                lines[-1]
            )
    return lines


def extract_exact_pdf_visual_row(
    document: SourceDocument,
    part_number: str,
    *,
    part_headers: tuple[str, ...] = tuple(_DEFAULT_PART_HEADERS),
    row_tolerance: float = 2.5,
    header_height: float = 35.0,
    pages: tuple[int, ...] | None = None,
) -> PdfScopedRow:
    """Extract one visually aligned PDF row when vector table borders are absent.

    Words are grouped only on the exact Part # baseline and assigned headers from
    the immediately preceding header band. This is intentionally conservative:
    a unique exact token, multiple columns, and an approved Part # header are all
    required. Returned cells remain review-only.
    """

    normalized_headers = frozenset(
        _header_key(item) for item in part_headers if _header_key(item)
    )
    if (
        not part_number.strip()
        or not normalized_headers
        or not document.body.startswith(b"%PDF-")
    ):
        return PdfScopedRow(
            status=PdfScopedRowStatus.INVALID_PDF,
            requested_part_number=part_number,
            cells=(),
            matched_row_count=0,
            reason="A parseable PDF, Part #, and approved visual header are required",
        )

    matched_rows: list[tuple[PdfTableCell, ...]] = []
    try:
        with fitz.open(stream=document.body, filetype="pdf") as pdf:
            if pdf.needs_pass or pdf.page_count < 1:
                raise ValueError("PDF is encrypted or empty")
            page_numbers = pages or tuple(range(1, pdf.page_count + 1))
            if any(page < 1 or page > pdf.page_count for page in page_numbers):
                raise ValueError("Requested PDF page is outside the document")
            for page_number in page_numbers:
                page = pdf[page_number - 1]
                words = page.get_text("words")
                exact_words = [
                    word
                    for word in words
                    if normalize_part_number(_cell_text(word[4]))
                    == normalize_part_number(part_number)
                ]
                for exact_word in exact_words:
                    target_center_y = (exact_word[1] + exact_word[3]) / 2
                    row_words = [
                        word
                        for word in words
                        if abs(((word[1] + word[3]) / 2) - target_center_y)
                        <= row_tolerance
                    ]
                    groups = _horizontal_groups(row_words)
                    if len(groups) < 2:
                        continue
                    part_groups = [
                        index
                        for index, group in enumerate(groups)
                        if normalize_part_number(" ".join(word[4] for word in group))
                        == normalize_part_number(part_number)
                    ]
                    if len(part_groups) != 1:
                        continue
                    part_index = part_groups[0]

                    preceding_words = [
                        word
                        for word in words
                        if target_center_y - header_height
                        <= (word[1] + word[3]) / 2
                        < target_center_y - row_tolerance
                    ]
                    centers = [
                        (group[0][0] + group[-1][2]) / 2 for group in groups
                    ]
                    preceding_by_column: list[
                        list[tuple[float, float, float, float, str, int, int, int]]
                    ] = [
                        [] for _group in groups
                    ]
                    for word in preceding_words:
                        word_center = (word[0] + word[2]) / 2
                        index = min(
                            range(len(centers)),
                            key=lambda item: abs(centers[item] - word_center),
                        )
                        preceding_by_column[index].append(word)
                    part_header_span: tuple[float, float] | None = None
                    part_lines = _vertical_lines(
                        preceding_by_column[part_index], tolerance=row_tolerance
                    )
                    for start in range(len(part_lines)):
                        for end in range(start, min(start + 3, len(part_lines))):
                            candidate_lines = part_lines[start : end + 1]
                            candidate_header = _header_key(
                                " ".join(
                                    word[4]
                                    for line in candidate_lines
                                    for word in sorted(line, key=lambda item: item[0])
                                )
                            )
                            if candidate_header not in normalized_headers:
                                continue
                            low = min(word[1] for line in candidate_lines for word in line)
                            high = max(word[3] for line in candidate_lines for word in line)
                            candidate_span = (low, high)
                            if (
                                part_header_span is None
                                or candidate_span[1] > part_header_span[1]
                            ):
                                part_header_span = candidate_span
                    if part_header_span is None:
                        continue
                    header_words = [
                        word
                        for word in preceding_words
                        if part_header_span[0] - row_tolerance
                        <= (word[1] + word[3]) / 2
                        <= part_header_span[1] + row_tolerance
                    ]
                    assigned: list[
                        list[tuple[float, float, float, float, str, int, int, int]]
                    ] = [[] for _group in groups]
                    for word in header_words:
                        word_center = (word[0] + word[2]) / 2
                        index = min(
                            range(len(centers)),
                            key=lambda item: abs(centers[item] - word_center),
                        )
                        assigned[index].append(word)
                    headers = [
                        _cell_text(
                            " ".join(
                                word[4]
                                for word in sorted(
                                    group, key=lambda item: (item[1], item[0])
                                )
                            )
                        )
                        for group in assigned
                    ]
                    if _header_key(headers[part_index]) not in normalized_headers:
                        continue
                    if sum(bool(header) for header in headers) < 2:
                        continue
                    cells = tuple(
                        PdfTableCell(
                            page=page_number,
                            table_index=0,
                            row_index=int(exact_word[6]) + 1,
                            column_index=index,
                            header=headers[index - 1],
                            value=_cell_text(" ".join(word[4] for word in group)),
                        )
                        for index, group in enumerate(groups, start=1)
                        if headers[index - 1]
                    )
                    if cells:
                        matched_rows.append(cells)
    except (fitz.FileDataError, RuntimeError, TypeError, ValueError):
        return PdfScopedRow(
            status=PdfScopedRowStatus.INVALID_PDF,
            requested_part_number=part_number,
            cells=(),
            matched_row_count=0,
            reason="PDF visual rows could not be safely parsed",
        )

    if not matched_rows:
        return PdfScopedRow(
            status=PdfScopedRowStatus.NO_SCOPED_ROW,
            requested_part_number=part_number,
            cells=(),
            matched_row_count=0,
            reason="No unique visual row has an approved header and exact Part # token",
        )
    if len(matched_rows) != 1:
        return PdfScopedRow(
            status=PdfScopedRowStatus.AMBIGUOUS,
            requested_part_number=part_number,
            cells=(),
            matched_row_count=len(matched_rows),
            reason="Exact Part # occurs in more than one visual PDF row",
        )
    return PdfScopedRow(
        status=PdfScopedRowStatus.EXACT_ROW_FOUND,
        requested_part_number=part_number,
        cells=matched_rows[0],
        matched_row_count=1,
        reason="Unique visual exact Part # row found; header mapping still requires approval",
    )


def unapproved_pdf_table_evidence(
    document: SourceDocument,
    row: PdfScopedRow,
    *,
    approved_header_map: dict[str, str],
) -> tuple[FieldEvidence, ...]:
    """Map scoped cells only through an explicit project-approved header map."""

    if row.status is not PdfScopedRowStatus.EXACT_ROW_FOUND:
        raise ValueError("A unique exact PDF table row is required")
    mapping = {
        _header_key(header): field.strip()
        for header, field in approved_header_map.items()
        if _header_key(header) and field.strip()
    }
    output: list[FieldEvidence] = []
    seen_fields: set[str] = set()
    row_excerpt = " | ".join(f"{cell.header}: {cell.value}" for cell in row.cells)
    for cell in row.cells:
        field = mapping.get(_header_key(cell.header))
        if not field:
            continue
        if field in seen_fields:
            raise ValueError("Approved PDF header map resolves multiple cells to one field")
        seen_fields.add(field)
        output.append(
            FieldEvidence(
                field=field,
                value=cell.value,
                source_label=f"PDF table: {cell.header}",
                provenance=Provenance(
                    url=document.final_url,
                    excerpt=row_excerpt,
                    method=(
                        f"{document.method}:pdf_table:page={cell.page}:"
                        f"table={cell.table_index}:row={cell.row_index}:"
                        f"column={cell.column_index}"
                    ),
                    captured_at=document.fetched_at,
                    source_sha256=document.sha256,
                ),
                claim_status=ClaimStatus.LEGACY_UNVERIFIED,
                claim_scope=ClaimScope.EXACT_VARIANT,
                review_required=True,
                review_reason="PDF_SOURCE_ROW_AND_HEADER_MAPPING_REQUIRE_APPROVAL",
            )
        )
    return tuple(output)


def _exact_part_pattern(part_number: str) -> re.Pattern[str]:
    needle = normalize_part_number(part_number)
    return re.compile(rf"(?<![\w./-]){re.escape(needle)}(?![\w./-])")


def _excerpt(text: str, match: re.Match[str], *, radius: int = 180) -> str:
    start = max(0, match.start() - radius)
    end = min(len(text), match.end() + radius)
    return " ".join(text[start:end].split())


@contextmanager
def _exact_part_pages(body):
    with open_pdf(body) as pdf:
        if pdf.needs_pass or pdf.page_count < 1:
            raise ValueError("PDF is encrypted or empty")
        yield (unicodedata.normalize("NFC", page.get_text("text")).casefold() for page in pdf)


def _bounded_part_pages(body):
    texts = []
    characters = 0
    with _exact_part_pages(body) as pages:
        for text in pages:
            characters += len(text)
            if characters > 512 * 1024:
                return None
            texts.append(text)
    return tuple(texts)


@contextmanager
def _part_pages(body):
    memoized = parsed_pdf_value(body, 'EXACT_PART_TEXT_V1', lambda: _bounded_part_pages(body), uncached=lambda: None)
    if memoized is None:
        with _exact_part_pages(body) as texts:
            yield texts
    else:
        yield memoized


def find_part_number_in_pdf(
    document: SourceDocument,
    part_number: str,
) -> PdfPartMatch:
    """Find only an exact Part # token; never infer table columns or nearby facts."""

    if not part_number.strip() or not document.body.startswith(b"%PDF-"):
        return PdfPartMatch(
            status=PdfPartMatchStatus.INVALID_PDF,
            requested_part_number=part_number,
            pages=(),
            excerpts=(),
            reason="A parseable PDF and non-empty Part # are required",
        )
    return parsed_pdf_value(document.body, ('EXACT_PART_MATCH_V1', part_number),
                            lambda: _find_exact_pdf_part(document, part_number))


def _find_exact_pdf_part(document, part_number):
    pattern = _exact_part_pattern(part_number)
    pages: list[int] = []
    excerpts: list[str] = []
    try:
        with _part_pages(document.body) as texts:
            for index, text in enumerate(texts, start=1):
                matches = tuple(pattern.finditer(text))
                if not matches:
                    continue
                pages.append(index)
                excerpts.extend(_excerpt(text, match) for match in matches[:3])
    except (fitz.FileDataError, RuntimeError, ValueError):
        return PdfPartMatch(
            status=PdfPartMatchStatus.INVALID_PDF,
            requested_part_number=part_number,
            pages=(),
            excerpts=(),
            reason="PDF bytes could not be safely parsed",
        )

    if not pages:
        return PdfPartMatch(
            status=PdfPartMatchStatus.NO_MATCH,
            requested_part_number=part_number,
            pages=(),
            excerpts=(),
            reason="Exact Part # token was not found in PDF text",
        )
    return PdfPartMatch(
        status=PdfPartMatchStatus.EXACT_TEXT_FOUND,
        requested_part_number=part_number,
        pages=tuple(pages),
        excerpts=tuple(dict.fromkeys(excerpts)),
        reason="Exact Part # text found; source and row applicability still need review",
    )


def unapproved_pdf_identity_evidence(
    document: SourceDocument,
    match: PdfPartMatch,
) -> FieldEvidence:
    if match.status is not PdfPartMatchStatus.EXACT_TEXT_FOUND:
        raise ValueError("Exact PDF Part # match is required")
    return FieldEvidence(
        field="Part #",
        value=match.requested_part_number,
        source_label="PDF Part #",
        provenance=Provenance(
            url=document.final_url,
            excerpt=match.excerpts[0],
            method=f"{document.method}:pdf_text:pages={','.join(map(str, match.pages))}",
            captured_at=document.fetched_at,
            source_sha256=document.sha256,
        ),
        claim_status=ClaimStatus.LEGACY_UNVERIFIED,
        claim_scope=ClaimScope.EXACT_VARIANT,
        review_required=True,
        review_reason="PDF_SOURCE_AND_ROW_REQUIRE_APPROVAL",
    )
