"""Lossless row-set codec for discovery inputs, without acquisition authority.

This module deliberately has no database/runtime dependencies. It does not prune
link fields or decide the physical-versus-virtual edge-limit contract. Callers
must validate capture, extraction, authority and catalog closure separately.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
import hashlib
import json

VERSION = 'M02_DISCOVERY_INPUT_V2'
MAXIMUM_BYTES = 4_000_000
MAXIMUM_SOURCES = 10_000
MAXIMUM_BINDINGS = 60_000
LIMIT_RECEIPT = 'M02_DISCOVERY_INPUT_LIMIT_V1'
LIMIT_CODES = frozenset(('DISCOVERY_INPUT_LIMIT', 'DISCOVERY_EDGE_LIMIT', 'DISCOVERY_BINDING_LIMIT'))
SOURCE_IDENTITY_FIELDS = frozenset(('proposalId', 'resolvedUrl', 'rawUrl', 'locator'))


class DiscoveryInputError(ValueError):
    def __init__(self, code, message, **details):
        super().__init__(message)
        self.code, self.details = code, details


def _fail(message):
    raise DiscoveryInputError('INVALID_DISCOVERY_INPUT', message)


def canonical_bytes(value):
    """Match M02 canonical JSON, using compact UTF-8 bytes for the input cap."""
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False,
                          sort_keys=True, separators=(',', ':')).encode('utf-8')
    except (ValueError, TypeError, RecursionError, UnicodeError) as error:
        raise DiscoveryInputError('INVALID_JSON', 'Expected finite JSON.') from error


def input_digest(value):
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def bounded_input(value, *, maximum=MAXIMUM_BYTES):
    encoded = canonical_bytes(value)
    if len(encoded) > maximum:
        raise DiscoveryInputError('DISCOVERY_INPUT_LIMIT', 'Discovery input exceeds the compact byte limit.',
                                  measuredBytes=len(encoded), limit=maximum)
    return json.loads(encoded)


def _rows(value, allowed):
    if (not isinstance(value, list) or not value or any(not isinstance(row, str) for row in value)
            or len(set(value)) != len(value) or any(row not in allowed for row in value)):
        _fail('Row sets must retain distinct rows inside the parent scope.')
    return value


def _ordinal(value, length):
    return type(value) is int and 0 <= value < length


def _reference(metadata, ordinal, edge, origin=None):
    # Source ordinal is essential: identical proposal IDs/URLs remain distinct.
    return {'parentRef': metadata['parentRef'], 'extractionRef': metadata['extractionRef'],
            'ordinal': ordinal, 'proposalId': edge.get('proposalId'), 'sha256': input_digest(edge),
            'originRef': origin or {'kind': 'RETAINED_EXTRACTION' if metadata['extractionRef'] is not None else 'RETAINED_RESPONSE'}}


def encode_input(verified):
    """One base per source occurrence; parent row binding is implicit by default.

    Preserve every field, including modelContext, labels and unknown future
    fields. Field removal requires a separately qualified semantic-read trace.
    The output is not size-checked here so an oversized valid input can be
    measured/hashed before an atomic terminal limit receipt is considered.
    """
    value = json.loads(canonical_bytes(verified))
    if not isinstance(value, dict) or 'inputFormat' in value:
        _fail('Supply an unversioned verified input.')
    metadata = {key: item for key, item in value.items() if key != 'linkProposals'}
    if (not metadata.get('parentRef') or 'extractionRef' not in metadata
            or not isinstance(metadata.get('rowIds'), list)):
        _fail('Parent, extraction and explicit row scope are required.')
    _rows(metadata['rowIds'], metadata['rowIds'])
    links = value.get('linkProposals', [])
    if not isinstance(links, list) or any(not isinstance(edge, dict) for edge in links):
        _fail('Source occurrences must be link objects.')
    compact = {'inputFormat': VERSION, 'metadata': metadata, 'sources': [],
               'rowSets': [metadata['rowIds']], 'overlays': [], 'views': []}
    row_sets, overlays = {}, {}
    for ordinal, edge in enumerate(links):
        compact['sources'].append({'ref': _reference(metadata, ordinal, edge), 'edge': edge})
        rows = edge.get('rowIds', metadata['rowIds'])
        _append_view(compact, ordinal, rows, {}, [], row_sets, overlays, explicit_rows="rowIds" in edge)
    validate_input(compact)
    return compact


def _append_view(compact, source, rows, changes, removed, row_sets, overlays, *, explicit_rows=True):
    _rows(rows, compact['metadata']['rowIds'])
    row_key = tuple(rows)
    if row_key not in row_sets:
        try:
            row_sets[row_key] = compact['rowSets'].index(rows)
        except ValueError:
            row_sets[row_key] = len(compact['rowSets'])
            compact['rowSets'].append(list(rows))
    overlay = {'rowSet': row_sets[row_key], 'explicitRows': explicit_rows, 'changes': changes, 'removed': removed}
    key = canonical_bytes(overlay)
    if key not in overlays:
        overlays[key] = len(compact['overlays'])
        compact['overlays'].append(overlay)
    compact['views'].append([source, overlays[key]])


def project_input(compact, views, *, metadata=None):
    """Encode ordered (source ordinal, rowIds, changed fields, removed fields).

    Overlays are interned small deltas, never full link copies. Repeated view
    pairs are permitted: repeated output occurrences/order are significant.
    A rowIds override is expressed through row sets, not through changes.
    """
    validate_input(compact)
    result = {'inputFormat': VERSION,
              'metadata': deepcopy(compact['metadata'] if metadata is None else metadata),
              'sources': compact['sources'], 'rowSets': [compact['metadata']['rowIds']],
              'overlays': [], 'views': []}
    if (result['metadata'].get('parentRef') != compact['metadata']['parentRef']
            or result['metadata'].get('extractionRef') != compact['metadata']['extractionRef']
            or result['metadata'].get('rowIds') != compact['metadata']['rowIds']):
        _fail('A projection cannot rebind the source scope.')
    row_sets, overlays = {}, {}
    for source, rows, changes, removed in views:
        if not _ordinal(source, len(result['sources'])):
            _fail('View references a missing source occurrence.')
        if not isinstance(changes, dict) or not isinstance(removed, list):
            _fail('An overlay requires explicit changes and removals.')
        _append_view(result, source, list(rows), deepcopy(changes), list(removed), row_sets, overlays)
    validate_input(result)
    return result


def validate_input(compact, *, expected_source=None):
    """Validate internal lineage; expected_source binds trusted retained bytes.

    Self-consistent hashes alone do not prove authenticity. The installed
    coordinator must supply/verify the trusted source and surrounding guards.
    """
    if not isinstance(compact, dict) or compact.get('inputFormat') != VERSION:
        raise DiscoveryInputError('UNKNOWN_DISCOVERY_INPUT_FORMAT', 'Unsupported discovery input format.')
    if set(compact) != {'inputFormat', 'metadata', 'sources', 'rowSets', 'overlays', 'views'}:
        _fail('Unexpected compact envelope fields.')
    meta = compact['metadata']
    if not isinstance(meta, dict) or not meta.get('parentRef') or 'extractionRef' not in meta or 'linkProposals' in meta:
        _fail('Invalid source metadata.')
    if not isinstance(meta.get('rowIds'), list):
        _fail('Missing parent row scope.')
    _rows(meta['rowIds'], meta['rowIds'])
    for key in ('sources', 'rowSets', 'overlays', 'views'):
        if not isinstance(compact[key], list):
            _fail('Compact collections must be arrays.')
    if not compact['rowSets'] or compact['rowSets'][0] != meta['rowIds']:
        _fail('Default row set must equal the parent rows.')
    for rows in compact['rowSets']:
        _rows(rows, meta['rowIds'])
    if len({tuple(rows) for rows in compact['rowSets']}) != len(compact['rowSets']):
        _fail('Duplicate row-set identities are invalid.')
    for ordinal, source in enumerate(compact['sources']):
        if (not isinstance(source, dict) or set(source) != {'ref', 'edge'}
                or not isinstance(source['edge'], dict)
                or not isinstance(source.get('ref'), dict)
                or not isinstance(source['ref'].get('originRef'), dict)
                or source['ref']['originRef'].get('kind') not in {
                    'RETAINED_EXTRACTION', 'RETAINED_RESPONSE', 'GENERATED_POLICY_EDGE'}
                or source['ref'] != _reference(meta, ordinal, source['edge'], source['ref']['originRef'])):
            _fail('Source occurrence reference, ordinal or proposal identity changed.')
        if 'rowIds' in source['edge']:
            _rows(source['edge']['rowIds'], meta['rowIds'])
    if expected_source is not None:
        expected = encode_input(expected_source)
        if (compact['sources'] != expected['sources']
                or any(meta.get(key) != expected['metadata'].get(key)
                       for key in ('parentRef', 'extractionRef', 'rowIds'))):
            _fail('Compact sources differ from the trusted retained input.')
    for overlay in compact['overlays']:
        if (not isinstance(overlay, dict) or set(overlay) != {'rowSet', 'explicitRows', 'changes', 'removed'}
                or not _ordinal(overlay['rowSet'], len(compact['rowSets']))
                or type(overlay.get('explicitRows')) is not bool
                or not isinstance(overlay['changes'], dict) or 'rowIds' in overlay['changes']
                or not isinstance(overlay['removed'], list)
                or any(not isinstance(key, str) or key == 'rowIds' for key in overlay['removed'])
                or len(set(overlay['removed'])) != len(overlay['removed'])
                or set(overlay['removed']) & set(overlay['changes'])
                or SOURCE_IDENTITY_FIELDS & (set(overlay['changes']) | set(overlay['removed']))):
            _fail('Invalid row-set overlay.')
    for view in compact['views']:
        if (not isinstance(view, list) or len(view) != 2
                or not _ordinal(view[0], len(compact['sources']))
                or not _ordinal(view[1], len(compact['overlays']))):
            _fail('Missing source or overlay occurrence reference.')
        source, overlay = compact['sources'][view[0]]['edge'], compact['overlays'][view[1]]
        rows = compact['rowSets'][overlay['rowSet']]
        if not overlay['explicitRows'] and ('rowIds' in source or rows != meta['rowIds']):
            _fail('Implicit rows must preserve the original parent default.')
        if any(row not in source.get('rowIds', meta['rowIds']) for row in rows):
            _fail('A view cannot expand its source occurrence row scope.')
    canonical_bytes(compact)  # reject NaN/corruption separately from size limits
    return compact


class EdgeView(Mapping):
    """A read-only one-occurrence view; nested values remain shared, unmodified."""
    def __init__(self, source, overlay, rows, ordinal=None):
        self.source, self.overlay, self.rows, self.ordinal = source, overlay, rows, ordinal

    def __getitem__(self, key):
        if key == 'rowIds':
            if self.overlay['explicitRows']:
                return self.rows
            raise KeyError(key)
        if key in self.overlay['removed']:
            raise KeyError(key)
        if key in self.overlay['changes']:
            return self.overlay['changes'][key]
        return self.source[key]

    def __iter__(self):
        yield from dict.fromkeys([key for key in self.source if key not in self.overlay['removed'] and key != 'rowIds']
                                 + list(self.overlay['changes']) + (['rowIds'] if self.overlay['explicitRows'] else []))

    def __len__(self):
        return sum(1 for _ in self)

    def __deepcopy__(self, memo):
        return deepcopy(dict(self), memo)


class LinkViews(Sequence):
    """Lazy random-access sequence preserving virtual ordinal and duplicates."""
    def __init__(self, compact):
        self.compact = validate_input(compact)

    def __len__(self):
        return len(self.compact['views'])

    def __getitem__(self, index):
        if isinstance(index, slice):
            return [self[position] for position in range(*index.indices(len(self)))]
        source, overlay = self.compact['views'][index]
        overlay = self.compact['overlays'][overlay]
        return EdgeView(self.compact['sources'][source]['edge'], overlay,
                        self.compact['rowSets'][overlay['rowSet']], source)


def counts(compact):
    validate_input(compact)
    return {'sourceOccurrences': len(compact['sources']), 'virtualEdges': len(compact['views']),
            'rowBindings': sum(len(compact['rowSets'][compact['overlays'][overlay]['rowSet']])
                               for _, overlay in compact['views']),
            'compactBytes': len(canonical_bytes(compact))}



def receipt_input_format(receipt):
    """Missing means immutable legacy; explicit null/unknown never means legacy."""
    HTML_VERSION = 'HTML_PLAN_ADMISSION_V1'
    if 'htmlPlanAdmissionPolicyVersion' in receipt and receipt['htmlPlanAdmissionPolicyVersion'] != HTML_VERSION:
        raise DiscoveryInputError('UNKNOWN_HTML_PLAN_ADMISSION_POLICY', 'Unsupported receipt HTML admission policy.')
    if 'htmlPlanAdmission' in receipt and 'htmlPlanAdmissionPolicyVersion' not in receipt:
        raise DiscoveryInputError('INVALID_LINK_ADMISSION', 'HTML admission summary requires explicit policy.')
    MEDIA_VERSION = 'IMAGE_URL_VARIANT_V1'
    if 'mediaAliasPolicyVersion' in receipt and receipt['mediaAliasPolicyVersion'] != MEDIA_VERSION:
        raise DiscoveryInputError('UNKNOWN_MEDIA_ALIAS_POLICY', 'Unsupported receipt IMAGE grouping policy.')
    if 'photoPolicyVersion' in receipt and receipt['photoPolicyVersion'] != 'PHOTO_PLACE_V1':
        raise DiscoveryInputError('UNKNOWN_PHOTO_POLICY', 'Unsupported receipt photo ownership policy.')
    if 'inputFormat' not in receipt:
        return None
    if receipt['inputFormat'] != VERSION:
        raise DiscoveryInputError('UNKNOWN_DISCOVERY_INPUT_FORMAT', 'Unsupported receipt input format.')
    return VERSION


def decode_input(compact, *, source_input=False):
    validate_input(compact)
    if source_input:
        if len(compact['views']) != len(compact['sources']):
            _fail('A producer input must include every source occurrence exactly once.')
        for ordinal, (source, overlay_id) in enumerate(compact['views']):
            edge = compact['sources'][ordinal]['edge']
            overlay = compact['overlays'][overlay_id]
            if (source != ordinal or overlay['changes'] or overlay['removed']
                    or overlay['explicitRows'] != ('rowIds' in edge)
                    or compact['rowSets'][overlay['rowSet']] != edge.get('rowIds', compact['metadata']['rowIds'])
                    or compact['sources'][ordinal]['ref'] != _reference(compact['metadata'], ordinal, edge)):
                _fail('Producer views cannot omit, duplicate, transform or rebind retained occurrences.')
    return {**deepcopy(compact['metadata']), 'linkProposals': LinkViews(compact)}


def overlay_link(link, changes, removed=()):
    """Derive a small view while retaining the exact source ordinal and payload."""
    if not isinstance(link, EdgeView):
        return {**{key: value for key, value in link.items() if key not in removed}, **changes}
    delta = {**link.overlay['changes'], **{key: value for key, value in changes.items() if key != 'rowIds'}}
    removals = (set(link.overlay['removed']) | set(removed)) - set(delta)
    for key in removed:
        delta.pop(key, None)
    rows = changes.get('rowIds', link.rows)
    return EdgeView(link.source, {'changes': delta, 'removed': sorted(removals),
                    'explicitRows': 'rowIds' in changes or link.overlay['explicitRows']}, rows, link.ordinal)


def compact_projection(compact, projected):
    """Retain original source occurrences; generated policy edges get typed refs.

    No URL/proposal/content deduplication. New dictionary edges are distinct
    generated occurrences; transformed extracted edges retain their ordinals.
    """
    metadata = {key: value for key, value in projected.items() if key != 'linkProposals'}
    result = {'inputFormat': VERSION, 'metadata': deepcopy(metadata),
              'sources': list(compact['sources']), 'rowSets': [compact['metadata']['rowIds']],
              'overlays': [], 'views': []}
    if any(metadata.get(key) != compact['metadata'].get(key) for key in ('parentRef', 'extractionRef', 'rowIds')):
        _fail('A projection cannot change source parent/extraction/row scope.')
    row_sets, overlays = {}, {}
    for edge in projected['linkProposals']:
        if isinstance(edge, EdgeView):
            ordinal = edge.ordinal
            if not _ordinal(ordinal, len(compact['sources'])) or edge.source is not compact['sources'][ordinal]['edge']:
                _fail('A projected view refers to a foreign source occurrence.')
            _append_view(result, ordinal, edge.rows, edge.overlay['changes'], edge.overlay['removed'],
                         row_sets, overlays, explicit_rows=edge.overlay['explicitRows'])
        else:
            if not isinstance(edge, dict):
                _fail('Generated policy edges must be explicit objects.')
            ordinal = len(result['sources'])
            origin = {'kind': 'GENERATED_POLICY_EDGE', 'route': edge.get('route'),
                      'locatorSha256': input_digest(edge.get('locator'))}
            result['sources'].append({'ref': _reference(metadata, ordinal, edge, origin), 'edge': deepcopy(edge)})
            _append_view(result, ordinal, edge.get('rowIds', metadata['rowIds']), {}, [], row_sets, overlays,
                         explicit_rows='rowIds' in edge)
    validate_input(result)
    return result


def enforce_limits(compact):
    """307: 10k retained source occurrences, unchanged 60k logical bindings."""
    measured = counts(compact)
    if measured['sourceOccurrences'] > MAXIMUM_SOURCES:
        raise DiscoveryInputError('DISCOVERY_EDGE_LIMIT', 'At most 10000 retained source occurrences are allowed.',
                                  **measured, maximumSources=MAXIMUM_SOURCES)
    if measured['rowBindings'] > MAXIMUM_BINDINGS:
        raise DiscoveryInputError('DISCOVERY_BINDING_LIMIT', 'At most 60000 row bindings are allowed.',
                                  **measured, maximumBindings=MAXIMUM_BINDINGS)
    if measured['compactBytes'] > MAXIMUM_BYTES:
        raise DiscoveryInputError('DISCOVERY_INPUT_LIMIT', 'Discovery input exceeds the compact byte limit.',
                                  **measured, measuredBytes=measured['compactBytes'], limit=MAXIMUM_BYTES)
    return measured


def validate_limit_receipt(receipt, *, request, work, capture, basis, consumed_plan):
    """Validate terminal metadata against immutable before/after plans, no IO."""
    receipt_input_format(receipt)
    if (receipt.get('format') != LIMIT_RECEIPT or receipt.get('inputFormat') != VERSION
            or receipt.get('outcome') != 'DISCOVERY_INPUT_LIMIT'
            or receipt.get('rowIds') != work.get('rowIds')
            or receipt.get('requestRef') != {key: request[key] for key in ('requestId', 'requestVersion', 'fingerprint')}
            or receipt.get('basisPlanRef') != {'planRevision': basis.get('planRevision'), 'sha256': input_digest(basis)}
            or receipt.get('planRevision') != basis.get('planRevision', 0) + 1
            or consumed_plan.get('planRevision') != receipt.get('planRevision')
            or consumed_plan.get('previousRef') != receipt.get('basisPlanRef')
            or receipt.get('parentRef') != {'captureId': capture.get('responseId'), 'sha256': input_digest(capture)}
            or receipt.get('captureId') != capture.get('responseId')
            or not isinstance(receipt.get('inputDigest'), str) or len(receipt['inputDigest']) != 64
            or any(char not in '0123456789abcdef' for char in receipt['inputDigest'])
            or any(receipt.get(key) != [] for key in ('proposals', 'bindingProposals', 'rejectedEdges'))
            or receipt.get('remainder') != {'unknown': True, 'prunedEdges': 0, 'reasonCode': 'DISCOVERY_INPUT_LIMIT'}):
        _fail('Terminal limit receipt requires exact capture/request/plan scope and no partial admissions.')
    detail = receipt.get('limit')
    if (not isinstance(detail, dict) or detail.get('reasonCode') not in LIMIT_CODES
            or detail.get('phase') not in ('PRE_EXPANSION', 'POST_EXPANSION')):
        _fail('Terminal limit receipt requires measured limit evidence.')
    required = {'sourceOccurrences': MAXIMUM_SOURCES, 'rowBindings': MAXIMUM_BINDINGS, 'compactBytes': MAXIMUM_BYTES}
    for key in required:
        if type(detail.get(key)) is not int or detail[key] < 0:
            _fail('Limit measurements must be nonnegative integers.')
    key = {'DISCOVERY_EDGE_LIMIT': 'sourceOccurrences', 'DISCOVERY_BINDING_LIMIT': 'rowBindings',
           'DISCOVERY_INPUT_LIMIT': 'compactBytes'}[detail['reasonCode']]
    if detail[key] <= required[key]:
        _fail('Terminal limit evidence does not exceed the fixed guard.')
    for key in set(basis) | set(consumed_plan):
        if key not in {'planRevision', 'previousRef', 'compatibilityDigest', 'productDiscovery', 'discoveryState',
                       'discoveryRemainders', 'expansionRefs'} and consumed_plan.get(key) != basis.get(key):
            _fail('A terminal limit cannot partially admit work, catalog proofs, charges or bindings.')
    before_states, after_states = basis.get('productDiscovery', {}), consumed_plan.get('productDiscovery', {})
    affected = set(work['rowIds'])
    if set(after_states) != set(before_states) | affected:
        _fail('Terminal input limit introduced a foreign product row.')
    if consumed_plan.get('discoveryRemainders') != basis.get('discoveryRemainders', []) + [
            {'captureId': receipt['captureId'], **receipt['remainder']}]:
        _fail('Terminal input limit must retain the exact unknown remainder history.')
    if consumed_plan.get('compatibilityDigest') != input_digest({
            key: value for key, value in consumed_plan.items() if key != 'compatibilityDigest'}):
        _fail('Terminal input limit plan compatibility digest is invalid.')
    for row, state in before_states.items():
        if row not in affected and after_states.get(row) != state:
            _fail('Terminal limit changed an unaffected product row.')
    for row in affected:
        state = after_states.get(row, {})
        if (state.get('outcome') != 'INCOMPLETE' or not any(
                stage.get('status') == 'FAILED' and stage.get('reason') == 'DISCOVERY_INPUT_LIMIT'
                for stage in state.get('stages', []))):
            _fail('Every affected row must retain an incomplete operator reason.')
    marker = {'kind': 'DISCOVERY_CONSUMPTION', 'captureId': receipt['captureId'], 'sha256': input_digest(receipt)}
    if consumed_plan.get('expansionRefs') != basis.get('expansionRefs', []) + [marker]:
        _fail('Terminal receipt marker is not appended exactly once.')
    return receipt
