"""Bounded physical-page planning; never reads a document or reserves resources."""
from __future__ import annotations

from dataclasses import dataclass
from .document_model import DocumentLimits, contract, exact, freeze, integer, invalid, sequence, text

# Planned integrated passes. Runtime must report actual stages; this is not a ledger.
ROUTE_COSTS = {'NATIVE': (1, 0, 0), 'LAYOUT': (1, 1, 0), 'OCR': (1, 1, 1),
               'RASTER_ONLY_OCR': (1, 1, 1), 'RENDER': (0, 1, 0)}
DEPENDENCY_KINDS = frozenset({'HEADER', 'MODEL', 'UNIT', 'CONDITION', 'FOOTNOTE', 'LEGEND', 'CONTINUATION'})


@dataclass(frozen=True)
class PageBudget:
    digital: int = 100
    heavy: int = 40
    ocr: int = 20

    def __post_init__(self):
        if (not integer(self.digital, 0, 100) or not integer(self.heavy, 0, 40)
                or not integer(self.ocr, 0, 20) or self.ocr > self.heavy):
            invalid('Remaining page budget must obey 100 digital / 40 heavy / 20 OCR.')


def _bounded_page_values(pages):
    if not isinstance(pages, (list, tuple, set, frozenset)) or len(pages) > 10_000:
        invalid('Page scopes require finite bounded collections, not iterators.')
    return pages


@contract
def page_ranges(pages):
    """Compact an already bounded iterable of physical page numbers."""
    values = sorted(set(_bounded_page_values(pages)))
    if any(not integer(page, 1, 1_000_000) for page in values):
        invalid('Invalid physical page range.')
    result = []
    for page in values:
        if result and page == result[-1][1] + 1:
            result[-1][1] = page
        else:
            result.append([page, page])
    return result


@contract
def unread_ranges(page_count, read_pages):
    """Complement using gaps, without allocating an entire large catalogue."""
    if page_count is None:
        return None
    if not integer(page_count, 1, 1_000_000):
        invalid('Invalid known page count.')
    values = sorted(set(_bounded_page_values(read_pages)))
    if any(not integer(page, 1, page_count) for page in values):
        invalid('Read page is outside the known document.')
    result, first = [], 1
    for page in values:
        if first < page:
            result.append([first, page - 1])
        first = page + 1
    if first <= page_count:
        result.append([first, page_count])
    return result


@contract
def plan_pages(page_count, *, physical_hints=(), bookmark_pages=(), index_pages=(),
               dependencies=(), completed_pages=(), budget=None, route='NATIVE', limits=None):
    """Choose finite physical pages; hints are never evidence of a product fact.

    Dependencies are explicit observed links and outrank independent candidates.
    Completed pages are reused without another attempt. A changed transform or
    extraction must not be represented as completed reuse by the coordinator.
    Unknown counts require explicit addressed pages; no invented catalogue size.
    """
    limits = DocumentLimits.from_value(limits)
    budget = PageBudget() if budget is None else budget
    if not isinstance(budget, PageBudget) or route not in ROUTE_COSTS:
        invalid('Invalid page budget or route.')
    if page_count is not None and not integer(page_count, 1, limits.max_page_count):
        invalid('Invalid document page count.')
    maximum = page_count if page_count is not None else limits.max_page_count
    def pages(value, label):
        values = sequence(value, limits.max_pages * 10, label)
        if any(not integer(page, 1, maximum) for page in values):
            invalid(f'{label} requires physical page integers, not printed labels.')
        return tuple(dict.fromkeys(values))
    hints = pages(physical_hints, 'physical hints')
    bookmarks = pages(bookmark_pages, 'bookmark pages')
    indexes = pages(index_pages, 'index pages')
    completed = pages(completed_pages, 'completed pages')
    completed_set = set(completed)
    dependency_values = sequence(dependencies, 1000, 'page dependencies')
    candidates, seen = [], set()
    def add(page, reason, ref=None):
        if page not in seen and page not in completed_set:
            seen.add(page)
            candidates.append({'physicalPage': page, 'reasonCode': reason, 'evidenceRef': ref})
    for dep in dependency_values:
        exact(dep, {'physicalPage', 'requiredByPage', 'kind', 'evidenceRef'}, 'page dependency')
        if (not integer(dep['physicalPage'], 1, maximum) or not integer(dep['requiredByPage'], 1, maximum)
                or dep['kind'] not in DEPENDENCY_KINDS or not text(dep['evidenceRef'])):
            invalid('Dependencies require explicit physical pages and observed evidence.')
        add(dep['physicalPage'], 'DEPENDENCY_' + dep['kind'], dep['evidenceRef'])
    for values, reason in ((hints, 'PHYSICAL_HINT'), (bookmarks, 'BOOKMARK'), (indexes, 'INDEX')):
        for page in values:
            add(page, reason)
    # Sequential search is only the fallback in the absence of any addressing.
    if not candidates and not (hints or bookmarks or indexes or dependency_values):
        upper = min(maximum, limits.max_pages + len(completed)) if page_count is not None else 0
        for page in range(1, upper + 1):
            add(page, 'BOUNDED_SEQUENTIAL_SEARCH')
    costs = ROUTE_COSTS[route]
    available = (budget.digital, budget.heavy, budget.ocr)
    capacity = min([limits.max_pages] + [available[i] // cost for i, cost in enumerate(costs) if cost])
    selected = candidates[:capacity]
    for item in selected:
        item['route'] = route
    selected_set = {item['physicalPage'] for item in selected}
    return freeze({'format': 'M02_DOCUMENT_PAGE_PLAN_V1', 'pageCount': page_count,
        'selected': selected, 'reusedPages': list(completed),
        'plannedAttempts': dict(zip(('digital', 'heavy', 'ocr'), (len(selected) * cost for cost in costs))),
        'deferred': candidates[capacity:], 'unreadRanges': unread_ranges(page_count, completed),
        'unreadCountUnknown': page_count is None, 'examinedPages': [], 'readPages': [],
        'selectionIsEvidence': False,
        'remainingUnselectedRanges': unread_ranges(page_count, completed_set | selected_set)})


@contract
def route_for_page(representation, text_layer, *, structural_gaps=(), required_raster=False,
                   proven_native_omission=False):
    """Route from explicit diagnostics, without character/image thresholds."""
    if (representation not in {'DIGITAL', 'SCANNED', 'MIXED', 'UNKNOWN'}
            or text_layer not in {'NO_DETECTED_PROBLEM', 'SUSPICIOUS_OR_INCOMPLETE', 'ABSENT', 'NOT_EXAMINED'}
            or type(required_raster) is not bool or type(proven_native_omission) is not bool):
        invalid('Invalid page representation or independent text-layer state.')
    gaps = sequence(structural_gaps, 100, 'structural gaps')
    if any(not text(gap, 128) for gap in gaps):
        invalid('Structural gaps require explicit reason codes.')
    if text_layer == 'SUSPICIOUS_OR_INCOMPLETE':
        return freeze({'route': 'RASTER_ONLY_OCR', 'reasonCode': 'SUSPICIOUS_TEXT_LAYER'})
    if required_raster or proven_native_omission or text_layer == 'ABSENT':
        return freeze({'route': 'OCR', 'reasonCode': 'REQUIRED_RASTER_OR_NATIVE_OMISSION'})
    if gaps:
        return freeze({'route': 'LAYOUT', 'reasonCode': 'OBSERVED_STRUCTURAL_GAP'})
    return freeze({'route': 'NATIVE', 'reasonCode': 'BOUNDED_NATIVE_INSPECTION'})
