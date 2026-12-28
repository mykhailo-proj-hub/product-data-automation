"""Pure document envelopes, geometry and reference/structure validation.

No engine runs here. Adapters supply actual stages, tokens and assembly ranges.
One job admits one integrated pass per physical page, with at most one stage of
each kind. Further extraction, changed options/input, or retries need a new job;
region calls inside the one admitted OCR stage are part of that same pass.
Exact text comparison below checks supplied lineage; it never discovers lineage
by text similarity, containment or coordinate proximity.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from .document_model import (DocumentLimits, JOB_VERSION, RESULT_VERSION, bounded_value,
    canonical_digest, contract, exact, finite, freeze, integer, invalid, job_bindings,
    sequence, sha256, text, validate_blob_ref, validate_document_job)
from .document_plan import unread_ranges

CANONICAL_SYSTEM = 'UNROTATED_CROP_TOP_LEFT_POINTS'
SYSTEMS = {CANONICAL_SYSTEM, 'PDF_USER_SPACE', 'ROTATED_CROP_TOP_LEFT_POINTS', 'RASTER_PIXELS', 'UNKNOWN'}


def _point(value):
    if (not isinstance(value, (list, tuple)) or len(value) != 2
            or any(not finite(v) or abs(v) > 1_000_000_000 for v in value)):
        invalid('A point requires two finite bounded coordinates.')
    return tuple(value)


def _box(value):
    if (not isinstance(value, (list, tuple)) or len(value) != 4
            or any(not finite(v) or abs(v) > 1_000_000_000 for v in value)
            or value[0] > value[2] or value[1] > value[3]):
        invalid('A box requires finite ordered bounded coordinates.')
    return tuple(value)


@dataclass(frozen=True)
class PageGeometry:
    """Original PDF boxes in user units; canonical dimensions are physical points."""
    media_box: tuple
    crop_box: tuple
    rotation: int = 0
    user_unit: float = 1.0

    def __post_init__(self):
        media, crop = _box(self.media_box), _box(self.crop_box)
        if (media[0] >= media[2] or media[1] >= media[3]
                or crop[0] >= crop[2] or crop[1] >= crop[3]
                or crop[0] < media[0] or crop[1] < media[1]
                or crop[2] > media[2] or crop[3] > media[3]
                or type(self.rotation) is not int or self.rotation not in (0, 90, 180, 270)
                or not finite(self.user_unit) or not 0 < self.user_unit <= 75_000):
            invalid('Invalid original MediaBox/CropBox, rotation or UserUnit.')
        object.__setattr__(self, 'media_box', media)
        object.__setattr__(self, 'crop_box', crop)
        if (not finite(self.width) or not finite(self.height)
                or min(self.width, self.height) <= 0 or max(self.width, self.height) > 1_000_000_000):
            invalid('Canonical page dimensions exceed the geometry ceiling.')

    @property
    def width(self):
        return (self.crop_box[2] - self.crop_box[0]) * self.user_unit

    @property
    def height(self):
        return (self.crop_box[3] - self.crop_box[1]) * self.user_unit

    def to_payload(self):
        return {'mediaBox': list(self.media_box), 'cropBox': list(self.crop_box),
                'rotation': self.rotation, 'userUnit': self.user_unit,
                'canonicalSystem': CANONICAL_SYSTEM}

    @classmethod
    def from_value(cls, value):
        if isinstance(value, cls):
            return value
        exact(value, {'mediaBox', 'cropBox', 'rotation', 'userUnit', 'canonicalSystem'}, 'page geometry')
        if value['canonicalSystem'] != CANONICAL_SYSTEM:
            invalid('Canonical geometry must use unrotated CropBox physical points.')
        return cls(value['mediaBox'], value['cropBox'], value['rotation'], value['userUnit'])


def pdf_to_canonical(point, geometry):
    geometry = PageGeometry.from_value(geometry)
    x, y = _point(point)
    return _point(((x - geometry.crop_box[0]) * geometry.user_unit,
                   (geometry.crop_box[3] - y) * geometry.user_unit))


def canonical_to_pdf(point, geometry):
    geometry = PageGeometry.from_value(geometry)
    x, y = _point(point)
    return _point((x / geometry.user_unit + geometry.crop_box[0],
                   geometry.crop_box[3] - y / geometry.user_unit))


def canonical_to_display(point, geometry):
    geometry = PageGeometry.from_value(geometry)
    x, y = _point(point)
    return _point({0: (x, y), 90: (geometry.height - y, x),
            180: (geometry.width - x, geometry.height - y),
            270: (y, geometry.width - x)}[geometry.rotation])


def display_to_canonical(point, geometry):
    geometry = PageGeometry.from_value(geometry)
    x, y = _point(point)
    return _point({0: (x, y), 90: (y, geometry.height - x),
            180: (geometry.width - x, geometry.height - y),
            270: (geometry.width - y, x)}[geometry.rotation])


def raster_dimensions(geometry, dpi, limits=None, *, channels=3, peak_buffers=4):
    """Preflight before allocation. No silent scale or tile fallback."""
    limits = DocumentLimits.from_value(limits)
    geometry = PageGeometry.from_value(geometry)
    if (not finite(dpi) or not 1 <= dpi <= 2400 or not integer(channels, 1, 4)
            or not integer(peak_buffers, 1, 16)):
        invalid('Invalid finite raster profile.')
    w, h = geometry.width, geometry.height
    if geometry.rotation in (90, 270):
        w, h = h, w
    width, height = math.ceil(w * dpi / 72), math.ceil(h * dpi / 72)
    pixels = width * height
    peak = pixels * channels * peak_buffers
    if pixels > limits.max_pixels or peak > min(limits.max_raster_bytes, limits.max_memory_bytes):
        invalid('Raster requires a new explicitly scaled/tiled plan or gap.', 'DOCUMENT_RASTER_LIMIT')
    return freeze({'widthPixels': width, 'heightPixels': height, 'pixels': pixels,
                   'estimatedPeakBytes': peak, 'dpi': dpi, 'channels': channels, 'peakBuffers': peak_buffers})


def apply_affine(point, matrix):
    x, y = _point(point)
    sequence(matrix, 6, 'affine matrix')
    if len(matrix) != 6 or any(not finite(v) or abs(v) > 1_000_000_000 for v in matrix):
        invalid('Affine mapping requires six finite bounded coefficients.')
    a, b, c, d, e, f = matrix
    return _point((a*x + c*y + e, b*x + d*y + f))


def inverse_affine(matrix):
    apply_affine((0, 0), matrix)
    a, b, c, d, e, f = matrix
    determinant = a*d - b*c
    if not math.isfinite(determinant) or abs(determinant) <= 1e-15:
        invalid('Affine transform is not invertible.')
    inverse = (d/determinant, -b/determinant, -c/determinant, a/determinant,
               (c*f - d*e)/determinant, (b*e - a*f)/determinant)
    apply_affine((0, 0), inverse)
    return inverse


def affine_transform(transform_id, from_system, matrix, source_ref):
    """Create exact forward/inverse metadata; overlay QA remains a runtime check."""
    if not text(transform_id) or from_system not in SYSTEMS - {'UNKNOWN'} or not text(source_ref):
        invalid('Invalid transform identity/system/source.')
    return freeze({'transformId': transform_id, 'kind': 'AFFINE', 'fromSystem': from_system,
                   'toSystem': CANONICAL_SYSTEM, 'forward': list(matrix),
                   'inverse': list(inverse_affine(matrix)), 'sourceRef': source_ref})


def pdf_transform(geometry, transform_id='pdf-to-canonical', source_ref='original-page-geometry'):
    geometry = PageGeometry.from_value(geometry)
    u = geometry.user_unit
    return affine_transform(transform_id, 'PDF_USER_SPACE',
        (u, 0, 0, -u, -geometry.crop_box[0]*u, geometry.crop_box[3]*u), source_ref)


def raster_transform(geometry, dpi, transform_id='raster-to-canonical', source_ref='render'):
    geometry = PageGeometry.from_value(geometry)
    if not finite(dpi) or not 1 <= dpi <= 2400:
        invalid('Invalid raster DPI.')
    scale = 72 / dpi
    p0 = display_to_canonical((0, 0), geometry)
    px = display_to_canonical((scale, 0), geometry)
    py = display_to_canonical((0, scale), geometry)
    return affine_transform(transform_id, 'RASTER_PIXELS',
        (px[0]-p0[0], px[1]-p0[1], py[0]-p0[0], py[1]-p0[1], *p0), source_ref)


def _canonical_box(box, geometry):
    if box is None:
        return
    box = _box(box)
    if geometry is None or box[0] < -1e-5 or box[1] < -1e-5 or box[2] > geometry.width+1e-5 or box[3] > geometry.height+1e-5:
        invalid('Canonical locator lies outside the known original CropBox.')


def _validate_transform(value):
    exact(value, {'transformId', 'kind', 'fromSystem', 'toSystem', 'forward', 'inverse', 'sourceRef'}, 'transform')
    if (not text(value['transformId']) or value['kind'] != 'AFFINE'
            or value['fromSystem'] not in SYSTEMS - {'UNKNOWN'} or value['toSystem'] != CANONICAL_SYSTEM
            or not text(value['sourceRef'])):
        invalid('Only explicit invertible affine maps are admitted; unknown/nonlinear maps require a gap.')
    inverse_affine(value['forward'])
    inverse_affine(value['inverse'])
    for point in ((0, 0), (1, 0), (0, 1)):
        restored = apply_affine(apply_affine(point, value['forward']), value['inverse'])
        if any(not math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-6) for a, b in zip(point, restored)):
            invalid('Forward and inverse transforms disagree.')


def _locator(value, canonical_box, geometry, transforms):
    exact(value, {'coordinateSystem', 'bbox', 'transformId'}, 'raw locator')
    if value['coordinateSystem'] not in SYSTEMS:
        invalid('Unknown locator coordinate system.')
    if value['bbox'] is not None:
        _box(value['bbox'])
    if value['transformId'] is None:
        if canonical_box is not None:
            invalid('A canonical bbox requires an explicit transform, including identity.')
        return
    transform = transforms.get(value['transformId'])
    if transform is None or transform['fromSystem'] != value['coordinateSystem'] or value['bbox'] is None:
        invalid('Locator transform does not resolve to its original coordinate system.')
    if canonical_box is None:
        invalid('Known affine locator requires its canonical bbox.')
    x0, y0, x1, y1 = value['bbox']
    points = [apply_affine(point, transform['forward']) for point in ((x0,y0), (x0,y1), (x1,y0), (x1,y1))]
    expected = (min(p[0] for p in points), min(p[1] for p in points), max(p[0] for p in points), max(p[1] for p in points))
    _canonical_box(canonical_box, geometry)
    if any(not math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-5) for a, b in zip(expected, canonical_box)):
        invalid('Canonical and original locator boxes disagree with the explicit transform.')


def _gap(value, page_number):
    exact(value, {'code', 'physicalPage', 'scope', 'refIds', 'detail'}, 'document gap')
    if (not text(value['code'], 128) or not integer(value['physicalPage'], 1) or value['physicalPage'] != page_number
            or value['scope'] not in {'PAGE', 'TOKEN', 'CELL', 'TABLE', 'OBSERVATION', 'DOCUMENT'}
            or not isinstance(value['detail'], str) or len(value['detail']) > 2000):
        invalid('Invalid scoped document gap.')
    for ref in sequence(value['refIds'], 1000, 'gap refs'):
        if not text(ref):
            invalid('Invalid gap reference.')


def _lineage(cell, tokens):
    """Validate provided exact assembly ranges, returning actual provenance kind."""
    previous, sources = 0, set()
    segments = sequence(cell['textSegments'], 20_000, 'cell assembly ranges')
    for segment in segments:
        exact(segment, {'start', 'end', 'tokenId', 'tokenStart', 'tokenEnd', 'assemblyRef'}, 'cell assembly range')
        if (not integer(segment['start'], previous, len(cell['rawText']))
                or not integer(segment['end'], segment['start'] + 1, len(cell['rawText']))
                or not text(segment['assemblyRef'])):
            invalid('Cell assembly ranges must be nonempty, ordered and nonoverlapping.')
        # Separators may be produced by assembly, but cannot conceal source text.
        if cell['rawText'][previous:segment['start']].strip():
            return 'UNKNOWN'
        token = tokens.get(segment['tokenId'])
        if token is None:
            invalid('Cell lineage references an absent token.')
        if (not integer(segment['tokenStart'], 0, len(token['rawText']))
                or not integer(segment['tokenEnd'], segment['tokenStart']+1, len(token['rawText']))
                or cell['rawText'][segment['start']:segment['end']] != token['rawText'][segment['tokenStart']:segment['tokenEnd']]):
            invalid('Provided cell assembly ranges disagree with exact raw token text.')
        sources.add(token['source'])
        previous = segment['end']
    if cell['rawText'][previous:].strip() or 'UNKNOWN' in sources or not sources:
        return 'UNKNOWN'
    return 'MIXED' if len(sources) > 1 else next(iter(sources))


def structural_issues(observation, cells, tokens, *, read_pages, known_refs, unresolved_refs=frozenset()):
    """Reasons a declared observation cannot yet claim complete structure."""
    issues = []
    if not observation['cellIds'] and not observation['tokenIds']:
        issues.append('NO_SOURCE_FRAGMENTS')
    seen, active = set(), set()
    def inspect_cell(ref):
        if ref in active:
            issues.append('STRUCTURAL_RELATION_CYCLE')
            return
        if ref in seen:
            return
        seen.add(ref)
        active.add(ref)
        cell = cells[ref]
        if ref in unresolved_refs:
            issues.append('SOURCE_HAS_UNRESOLVED_GAP')
        if known_refs[ref]['page'] not in read_pages:
            issues.append('DEPENDENCY_UNREAD_OR_UNRESOLVED')
        if cell['bbox'] is None:
            issues.append('LOCATOR_UNKNOWN')
        if cell['contentState'] in {'ABSENT', 'UNRECOGNIZED', 'UNKNOWN'}:
            issues.append('CONTENT_UNRESOLVED')
        if cell['textProvenance'] == 'UNKNOWN' and cell['contentState'] != 'SOURCE_EMPTY':
            issues.append('CELL_TEXT_LINEAGE_UNKNOWN')
        if cell['contentState'] in {'SOURCE_EMPTY', 'DASH', 'MARK_X'} and not cell['stateEvidenceRefs']:
            issues.append('CONTENT_STATE_EVIDENCE_MISSING')
        for key in RELATION_KEYS:
            for related in cell[key]:
                inspect_cell(related)
        active.remove(ref)
    def inspect_token(ref):
        if known_refs[ref]['page'] not in read_pages:
            issues.append('DEPENDENCY_UNREAD_OR_UNRESOLVED')
        if ref in unresolved_refs:
            issues.append('SOURCE_HAS_UNRESOLVED_GAP')
        if tokens[ref]['bbox'] is None:
            issues.append('LOCATOR_UNKNOWN')
        if tokens[ref]['source'] == 'UNKNOWN':
            issues.append('TOKEN_TEXT_LINEAGE_UNKNOWN')
    for ref in observation['cellIds']:
        inspect_cell(ref)
    for ref in observation['tokenIds']:
        inspect_token(ref)
    for dependency in observation['dependencies']:
        if (dependency['state'] != 'READ' or dependency['physicalPage'] not in read_pages
                or dependency['refId'] not in known_refs):
            issues.append('DEPENDENCY_UNREAD_OR_UNRESOLVED')
            continue
        ref = dependency['refId']
        if ref in cells:
            inspect_cell(ref)
            if not cells[ref]['rawText'].strip():
                issues.append('REQUIRED_CONTEXT_CONTENT_EMPTY')
        elif ref in tokens:
            inspect_token(ref)
            if not tokens[ref]['rawText'].strip():
                issues.append('REQUIRED_CONTEXT_CONTENT_EMPTY')
        else:
            issues.append('REQUIRED_CONTEXT_CONTENT_MISSING')
    if observation['observationId'] in unresolved_refs:
        issues.append('OBSERVATION_HAS_UNRESOLVED_GAP')
    if observation['conflictIds']:
        issues.append('UNRESOLVED_CONFLICT')
    return tuple(dict.fromkeys(issues))

PAGE_KEYS = {'physicalPage', 'printedLabel', 'geometry', 'representation', 'textLayer', 'outcome',
             'examined', 'read', 'stages', 'transforms', 'tokens', 'tables', 'observations', 'gaps'}
TOKEN_KEYS = {'tokenId', 'source', 'stageId', 'producerId', 'rawText', 'bbox', 'rawLocator', 'confidence'}
CELL_KEYS = {'cellId', 'row', 'column', 'rowSpan', 'columnSpan', 'rawText', 'contentState',
             'bbox', 'rawLocator', 'structureProducerId', 'finalTextProducerId', 'textProvenance',
             'textSegments', 'stateEvidenceRefs', 'headerCellIds', 'modelCellIds', 'unitCellIds',
             'conditionCellIds', 'footnoteCellIds'}
OBSERVATION_KEYS = {'observationId', 'cellIds', 'tokenIds', 'rawValue', 'rawLabel',
                    'structuralStatus', 'dependencies', 'conflictIds'}
RELATION_KEYS = ('headerCellIds', 'modelCellIds', 'unitCellIds', 'conditionCellIds', 'footnoteCellIds')


def empty_page(physical_page, *, outcome='NOT_RUN'):
    """Unexecuted placeholder, never a successful extraction."""
    if not integer(physical_page, 1, 1_000_000) or outcome not in {'NOT_RUN', 'FAILED', 'CANCELLED'}:
        invalid('Invalid unexecuted page placeholder.')
    return {'physicalPage': physical_page, 'printedLabel': None, 'geometry': None,
        'representation': 'UNKNOWN', 'textLayer': 'NOT_EXAMINED', 'outcome': outcome,
        'examined': False, 'read': False, 'stages': [], 'transforms': [], 'tokens': [],
        'tables': [], 'observations': [], 'gaps': [{'code': 'DOCUMENT_PAGE_' + outcome,
            'physicalPage': physical_page, 'scope': 'PAGE', 'refIds': [],
            'detail': 'No successful page content extraction is claimed.'}]}


def _validate_inventory(value, limits):
    exact(value, {'pageCount', 'pageCountState', 'byteComplete', 'actualType', 'encrypted',
                  'repaired', 'scope', 'diagnostics'}, 'document inventory')
    if (value['pageCountState'] not in {'KNOWN', 'PARTIAL', 'UNKNOWN'}
            or value['actualType'] not in {'PDF', 'HTML', 'UNKNOWN', 'INVALID_PDF'}
            or any(type(value[key]) is not bool for key in ('byteComplete', 'encrypted', 'repaired'))
            or value['scope'] not in {'STRUCTURE_ONLY', 'CONTENT_EXAMINED'}):
        invalid('Invalid document inventory axes.')
    count = value['pageCount']
    if ((count is None) != (value['pageCountState'] == 'UNKNOWN')
            or count is not None and not integer(count, 1, limits.max_page_count)):
        invalid('Page count and its reliability state disagree.')
    for diagnostic in sequence(value['diagnostics'], 1000, 'inventory diagnostics'):
        if not text(diagnostic, 2000):
            invalid('Invalid inventory diagnostic.')


def _validate_derivatives(values, job, limits):
    derivatives = {}
    for value in sequence(values, limits.max_derivatives, 'derivatives'):
        exact(value, {'derivativeId', 'kind', 'blob', 'pageMap', 'transformRefs', 'losses', 'nativeWordCount'}, 'derivative')
        identity = value['derivativeId']
        if (not text(identity) or identity in derivatives or value['kind'] not in
                {'SELECTED_PAGES', 'RASTER_ONLY', 'REPAIR', 'CROP', 'GRAYSCALE', 'DESKEW', 'SCALE', 'RAW_ENGINE_JSON'}):
            invalid('Invalid or duplicate derivative identity/kind.')
        validate_blob_ref(value['blob'], limits.max_output_bytes)
        if value['blob']['accessDomainHash'] != job['inputBlob']['accessDomainHash']:
            invalid('Derivative cannot change the original access partition.')
        derived_pages = set()
        for mapping in sequence(value['pageMap'], limits.max_pages, 'derivative page map'):
            exact(mapping, {'derivedPhysicalPage', 'originalPhysicalPage'}, 'derivative page mapping')
            if (not integer(mapping['derivedPhysicalPage'], 1, limits.max_pages)
                    or mapping['derivedPhysicalPage'] in derived_pages
                    or not integer(mapping['originalPhysicalPage'], 1, limits.max_page_count)
                    or mapping['originalPhysicalPage'] not in job['physicalPages']):
                invalid('Derivative requires a unique map to selected original physical pages.')
            derived_pages.add(mapping['derivedPhysicalPage'])
        if not derived_pages and value['kind'] != 'RAW_ENGINE_JSON':
            invalid('Page derivative requires its original physical page map.')
        for key in ('transformRefs', 'losses'):
            for item in sequence(value[key], 1000, key):
                if not text(item, 2000):
                    invalid(f'Invalid derivative {key}.')
        if value['nativeWordCount'] is not None and not integer(value['nativeWordCount']):
            invalid('Native word count must be measured or explicitly unknown.')
        if value['kind'] == 'RASTER_ONLY' and value['nativeWordCount'] != 0:
            invalid('Image-only isolation requires measured zero native words.')
        derivatives[identity] = value
    return derivatives


def _execution_outcome(pages):
    outcomes = {page['outcome'] for page in pages}
    if outcomes == {'SUCCESS'}:
        return 'SUCCESS'
    if any(page['read'] for page in pages):
        return 'PARTIAL'
    if outcomes == {'NOT_RUN'}:
        return 'NOT_RUN'
    if outcomes <= {'CANCELLED', 'NOT_RUN'}:
        return 'CANCELLED'
    return 'FAILED'


@contract
def validate_document_result(value, job, limits=None):
    """Validate a complete bounded engine-neutral result and immutable closure."""
    job = validate_document_job(job, limits)
    limits = DocumentLimits.from_value(job['limits'])
    value = bounded_value(value, limits)
    exact(value, {'format', 'jobSha256', 'bindings', 'composition', 'executionOutcome', 'inventory',
                  'coverage', 'pages', 'derivatives', 'conflicts', 'telemetry', 'approvalStatus',
                  'applicabilityStatus'}, 'document result')
    if (value['format'] != RESULT_VERSION or value['jobSha256'] != canonical_digest(job)
            or canonical_digest(value['bindings']) != canonical_digest(job_bindings(job))
            or canonical_digest(value['composition']) != canonical_digest(job['composition'])
            or value['approvalStatus'] != 'NOT_EVALUATED' or value['applicabilityStatus'] != 'NOT_EVALUATED'):
        invalid('Result must echo exact job bindings/composition without business approval.')
    inventory = value['inventory']
    _validate_inventory(inventory, limits)
    derivatives = _validate_derivatives(value['derivatives'], job, limits)
    input_derivatives = {}
    for derivative in derivatives.values():
        digest = derivative['blob']['sha256']
        if digest in input_derivatives and input_derivatives[digest]['pageMap'] != derivative['pageMap']:
            invalid('The same derivative bytes cannot have conflicting original page maps.')
        input_derivatives[digest] = derivative
    accepted_inputs = {job['inputBlob']['sha256']} | set(input_derivatives)
    pages = sequence(value['pages'], limits.max_pages, 'pages')
    numbers = [page.get('physicalPage') if isinstance(page, dict) else None for page in pages]
    if (any(not integer(number, 1, limits.max_page_count) for number in numbers)
            or len(set(numbers)) != len(numbers) or set(numbers) != set(job['physicalPages'])):
        invalid('Result must account for every selected physical page exactly once.')
    if inventory['pageCount'] is not None and any(page > inventory['pageCount'] for page in numbers):
        invalid('Selected page exceeds the inventoried page count.')
    refs, cells, tokens, observations, tables, stages, transforms = {}, {}, {}, {}, {}, {}, {}
    producers, page_geometries = {}, {}
    total_gaps = total_grid_slots = 0
    def register(identity, page, kind):
        if not text(identity) or identity in refs or identity in derivatives:
            invalid('Document evidence identities must be unique and bounded.')
        refs[identity] = {'page': page, 'kind': kind}
    for page in pages:
        exact(page, PAGE_KEYS, 'document page')
        number = page['physicalPage']
        if (page['printedLabel'] is not None and not text(page['printedLabel'], 256, empty=True)
                or page['representation'] not in {'DIGITAL', 'SCANNED', 'MIXED', 'UNKNOWN'}
                or page['textLayer'] not in {'NO_DETECTED_PROBLEM', 'SUSPICIOUS_OR_INCOMPLETE', 'ABSENT', 'NOT_EXAMINED'}
                or page['outcome'] not in {'SUCCESS', 'PARTIAL', 'FAILED', 'CANCELLED', 'NOT_RUN'}
                or type(page['examined']) is not bool or type(page['read']) is not bool
                or page['read'] and not page['examined']):
            invalid('Invalid independent page outcome/classification/read axes.')
        geometry = None if page['geometry'] is None else PageGeometry.from_value(page['geometry'])
        page_geometries[number] = geometry
        if not page['examined'] and (page['representation'] != 'UNKNOWN' or page['textLayer'] != 'NOT_EXAMINED'
                                     or page['tokens'] or page['tables'] or page['observations']):
            invalid('Unexamined page cannot claim content classification or extraction.')
        stage_kinds = set()
        for stage in sequence(page['stages'], 4, 'single integrated page-pass stages'):
            exact(stage, {'stageId', 'kind', 'producerId', 'inputSha256', 'inputPhysicalPage', 'effectiveOptionsSha256',
                          'outcome', 'elapsedMilliseconds', 'ocrCalls'}, 'actual document stage')
            register(stage['stageId'], number, 'STAGE')
            if (stage['kind'] not in {'NATIVE', 'LAYOUT', 'OCR', 'RENDER'} or not text(stage['producerId'])
                    or stage['inputSha256'] not in accepted_inputs or not sha256(stage['effectiveOptionsSha256'])
                    or stage['outcome'] not in {'SUCCESS', 'PARTIAL', 'FAILED', 'CANCELLED'}
                    or not integer(stage['elapsedMilliseconds'], 0, limits.max_elapsed_milliseconds)):
                invalid('Invalid actual document execution stage.')
            if stage['kind'] in stage_kinds:
                invalid('Repeated stage kind requires a new admitted page-attempt job.')
            stage_kinds.add(stage['kind'])
            if not integer(stage['inputPhysicalPage'], 1, limits.max_page_count):
                invalid('Actual stage requires its physical page within its exact input bytes.')
            if stage['inputSha256'] == job['inputBlob']['sha256']:
                if stage['inputPhysicalPage'] != number:
                    invalid('Original input page must equal the enclosing original physical page.')
            else:
                derivative = input_derivatives[stage['inputSha256']]
                if not any(mapping['derivedPhysicalPage'] == stage['inputPhysicalPage']
                           and mapping['originalPhysicalPage'] == number for mapping in derivative['pageMap']):
                    invalid('Stage derivative input must map its exact derived page to this original physical page.')
            allowed = {'NATIVE': {'NATIVE'}, 'LAYOUT': {'NATIVE', 'LAYOUT', 'RENDER'},
                'OCR': {'NATIVE', 'LAYOUT', 'OCR', 'RENDER'},
                'RASTER_ONLY_OCR': {'NATIVE', 'LAYOUT', 'OCR', 'RENDER'}, 'RENDER': {'RENDER'}}
            if stage['kind'] not in allowed[job['route']]:
                invalid('Actual stage was not admitted by this job route.')
            calls = sequence(stage['ocrCalls'], 1000, 'actual OCR calls')
            if stage['kind'] != 'OCR' and calls or stage['kind'] == 'OCR' and stage['outcome'] in {'SUCCESS', 'PARTIAL'} and not calls:
                invalid('OCR success requires actual call metadata, separate from intent.')
            for call in calls:
                exact(call, {'region', 'provider', 'device', 'languages'}, 'actual OCR call')
                _canonical_box(call['region'], geometry)
                if not text(call['provider'], 128) or not text(call['device'], 128):
                    invalid('Actual OCR call requires provider and device.')
                langs = sequence(call['languages'], 16, 'actual OCR languages')
                if not langs or any(not text(lang, 32) for lang in langs):
                    invalid('Actual OCR languages must be explicit.')
            stages[stage['stageId']] = stage
            producers.setdefault(number, set()).add(stage['producerId'])
        if page['read'] and not any(s['outcome'] in {'SUCCESS', 'PARTIAL'} for s in page['stages']):
            invalid('A read page requires an actual successful or partial execution stage.')
        if page['outcome'] == 'NOT_RUN' and page['stages']:
            invalid('NOT_RUN cannot conceal actual stage execution.')
        if page['outcome'] == 'SUCCESS' and not any(s['outcome'] == 'SUCCESS' for s in page['stages']):
            invalid('Execution success requires an actual successful stage.')
        page_transforms = {}
        for transform in sequence(page['transforms'], limits.max_transforms, 'transforms'):
            _validate_transform(transform)
            if geometry is not None and transform['fromSystem'] in {'PDF_USER_SPACE', CANONICAL_SYSTEM, 'ROTATED_CROP_TOP_LEFT_POINTS'}:
                convert = {'PDF_USER_SPACE': pdf_to_canonical, CANONICAL_SYSTEM: lambda point, _: point,
                           'ROTATED_CROP_TOP_LEFT_POINTS': display_to_canonical}[transform['fromSystem']]
                for point in ((0,0), (1,0), (0,1)):
                    if any(not math.isclose(a,b,rel_tol=1e-9,abs_tol=1e-6)
                           for a,b in zip(apply_affine(point,transform['forward']),convert(point,geometry))):
                        invalid('Page coordinate transform disagrees with original crop/rotation/UserUnit.')
            register(transform['transformId'], number, 'TRANSFORM')
            transforms[transform['transformId']] = page_transforms[transform['transformId']] = transform
        for token in sequence(page['tokens'], limits.max_tokens, 'tokens'):
            exact(token, TOKEN_KEYS, 'document token')
            register(token['tokenId'], number, 'TOKEN')
            stage = stages.get(token['stageId'])
            if (token['source'] not in {'NATIVE', 'OCR', 'UNKNOWN'} or not isinstance(token['rawText'], str)
                    or stage is None or refs[stage['stageId']]['page'] != number
                    or token['producerId'] != stage['producerId']):
                invalid('Token source must reference its actual same-page stage/producer.')
            if token['source'] == 'OCR' and (stage['kind'] != 'OCR' or not stage['ocrCalls']):
                invalid('OCR token requires a recorded actual OCR call.')
            if token['source'] == 'NATIVE' and stage['kind'] != 'NATIVE':
                invalid('Native token requires a recorded native reading stage.')
            if token['source'] == 'NATIVE' and any(d['kind'] == 'RASTER_ONLY'
                    and d['blob']['sha256'] == stage['inputSha256'] for d in derivatives.values()):
                invalid('Measured zero-native derivative cannot produce native text tokens.')
            _canonical_box(token['bbox'], geometry)
            _locator(token['rawLocator'], token['bbox'], geometry, page_transforms)
            if token['confidence'] is not None:
                exact(token['confidence'], {'method', 'value'}, 'diagnostic confidence')
                if not text(token['confidence']['method']) or not finite(token['confidence']['value']):
                    invalid('Confidence must be finite and name its method; retain nonfinite raw diagnostics separately.')
            tokens[token['tokenId']] = token
        for table in sequence(page['tables'], limits.max_tables, 'tables'):
            exact(table, {'tableId', 'rowCount', 'columnCount', 'bbox', 'cells', 'continuationRefs'}, 'document table')
            register(table['tableId'], number, 'TABLE')
            if (not integer(table['rowCount'], 1, 10_000) or not integer(table['columnCount'], 1, 10_000)
                    or table['rowCount'] * table['columnCount'] > limits.max_grid_slots):
                invalid('Table grid exceeds finite structural limits.')
            total_grid_slots += table['rowCount'] * table['columnCount']
            if total_grid_slots > limits.max_grid_slots:
                invalid('Document-wide table grid slot limit exceeded.', 'DOCUMENT_OUTPUT_LIMIT')
            _canonical_box(table['bbox'], geometry)
            occupied = set()
            for cell in sequence(table['cells'], limits.max_cells, 'table cells'):
                exact(cell, CELL_KEYS, 'document cell')
                register(cell['cellId'], number, 'CELL')
                if (not integer(cell['row'], 0, table['rowCount']-1)
                        or not integer(cell['column'], 0, table['columnCount']-1)
                        or not integer(cell['rowSpan'], 1, table['rowCount']-cell['row'])
                        or not integer(cell['columnSpan'], 1, table['columnCount']-cell['column'])
                        or not isinstance(cell['rawText'], str) or cell['contentState'] not in
                        {'TEXT', 'SOURCE_EMPTY', 'DASH', 'MARK_X', 'ABSENT', 'UNRECOGNIZED', 'UNKNOWN'}
                        or cell['textProvenance'] not in {'NATIVE', 'OCR', 'MIXED', 'UNKNOWN'}
                        or cell['structureProducerId'] not in producers.get(number, set())
                        or cell['finalTextProducerId'] not in producers.get(number, set())):
                    invalid('Invalid cell dimensions, source state or separate producers.')
                if cell['contentState'] in {'SOURCE_EMPTY', 'ABSENT'} and cell['rawText'] != '':
                    invalid('Empty/absent cells cannot hide raw text.')
                if cell['contentState'] == 'DASH' and cell['rawText'].strip() not in {'-', '—', '–', '−'}:
                    invalid('Dash source state must retain the original dash.')
                if cell['contentState'] == 'MARK_X' and cell['rawText'].strip() not in {'X', 'x', '×'}:
                    invalid('X source state must retain the original mark.')
                if cell['contentState'] == 'TEXT' and not cell['rawText']:
                    invalid('An empty extraction cannot claim observed source text.')
                for r in range(cell['row'], cell['row']+cell['rowSpan']):
                    for c in range(cell['column'], cell['column']+cell['columnSpan']):
                        if (r,c) in occupied:
                            invalid('Overlapping table spans are ambiguous; retain separate candidates with a gap.')
                        occupied.add((r,c))
                _canonical_box(cell['bbox'], geometry)
                _locator(cell['rawLocator'], cell['bbox'], geometry, page_transforms)
                for key in (*RELATION_KEYS, 'stateEvidenceRefs'):
                    items = sequence(cell[key], 1000, key)
                    if any(not text(item) for item in items) or len(set(items)) != len(items):
                        invalid('Cell relation references must be unique identities.')
                cells[cell['cellId']] = cell
            tables[table['tableId']] = table
        for observation in sequence(page['observations'], limits.max_observations, 'observations'):
            exact(observation, OBSERVATION_KEYS, 'document observation')
            register(observation['observationId'], number, 'OBSERVATION')
            if (not isinstance(observation['rawValue'], str) or not isinstance(observation['rawLabel'], str)
                    or observation['structuralStatus'] not in {'COMPLETE', 'PARTIAL', 'UNKNOWN'}):
                invalid('Observations retain raw values and a separate structural assertion.')
            for key in ('cellIds', 'tokenIds', 'conflictIds'):
                items = sequence(observation[key], 1000, key)
                if any(not text(item) for item in items) or len(set(items)) != len(items):
                    invalid('Observation refs must be bounded unique identities.')
            for dep in sequence(observation['dependencies'], 1000, 'observation dependencies'):
                exact(dep, {'kind', 'refId', 'physicalPage', 'state'}, 'observation dependency')
                if (dep['kind'] not in {'HEADER', 'MODEL', 'UNIT', 'CONDITION', 'FOOTNOTE', 'LEGEND', 'CONTINUATION'}
                        or not integer(dep['physicalPage'], 1, limits.max_page_count)
                        or dep['state'] not in {'READ', 'UNREAD', 'UNRESOLVED'}
                        or dep['refId'] is not None and not text(dep['refId'])):
                    invalid('Invalid explicit structural dependency.')
            observations[observation['observationId']] = observation
        for gap in sequence(page['gaps'], limits.max_gaps, 'page gaps'):
            _gap(gap, number)
        total_gaps += len(page['gaps'])
    if (len(tokens) > limits.max_tokens or len(cells) > limits.max_cells or len(tables) > limits.max_tables
            or len(observations) > limits.max_observations or len(transforms) > limits.max_transforms
            or total_gaps > limits.max_gaps):
        invalid('Document-wide output object limit exceeded.', 'DOCUMENT_OUTPUT_LIMIT')
    known_refs = refs | {key: {'page': None, 'kind': 'DERIVATIVE'} for key in derivatives}
    read_pages = {p['physicalPage'] for p in pages if p['read']}
    conflicts = {}
    for conflict in sequence(value['conflicts'], limits.max_gaps, 'conflicts'):
        exact(conflict, {'conflictId', 'memberRefs', 'reasonCode'}, 'document conflict')
        members = sequence(conflict['memberRefs'], 1000, 'conflict members')
        identity = conflict['conflictId']
        if (not text(identity) or identity in known_refs or identity in conflicts
                or not text(conflict['reasonCode'], 128) or len(members) < 2
                or any(not text(member) or member not in known_refs for member in members)
                or len(set(members)) != len(members)):
            invalid('Conflicts require distinct retained evidence, without choosing a winner.')
        conflicts[identity] = conflict
    for cell in cells.values():
        for segment in cell['textSegments']:
            if (segment.get('assemblyRef') not in stages
                    or stages[segment['assemblyRef']]['producerId'] != cell['finalTextProducerId']
                    or refs[segment['assemblyRef']]['page'] != refs[cell['cellId']]['page']
                    or segment.get('tokenId') in refs and refs[segment['tokenId']]['page'] != refs[cell['cellId']]['page']):
                invalid('Actual assembly must reference the final-text producer stage and same-page tokens.')
        actual = _lineage(cell, tokens)
        if cell['textProvenance'] != 'UNKNOWN' and actual != cell['textProvenance']:
            invalid('Claimed cell provenance is not established by actual assembly ranges.')
        for key in RELATION_KEYS:
            if any(ref not in cells or ref == cell['cellId'] for ref in cell[key]):
                invalid('Cell structural association references an absent/self cell.')
        if any(ref not in known_refs for ref in cell['stateEvidenceRefs']):
            invalid('Source-state evidence reference does not resolve.')
    for table in tables.values():
        for link in sequence(table['continuationRefs'], 1000, 'continuation refs'):
            exact(link, {'tableId', 'state', 'evidenceRefs'}, 'table continuation')
            if link['state'] not in {'CANDIDATE', 'VERIFIED'} or not text(link['tableId']):
                invalid('Invalid explicit table continuation state.')
            evidence = sequence(link['evidenceRefs'], 1000, 'continuation evidence')
            if any(not text(ref) or ref not in known_refs for ref in evidence):
                invalid('Continuation evidence does not resolve.')
            if link['state'] == 'VERIFIED' and (link['tableId'] not in tables or link['tableId'] == table['tableId'] or not evidence):
                invalid('Verified continuation requires another retained table and observed transition evidence.')
    unresolved_refs = {ref for page in pages for gap in page['gaps'] for ref in gap['refIds']}
    for observation in observations.values():
        if (any(ref not in cells for ref in observation['cellIds'])
                or any(ref not in tokens for ref in observation['tokenIds'])
                or any(ref not in conflicts for ref in observation['conflictIds'])):
            invalid('Observation source/conflict reference does not resolve.')
        for dep in observation['dependencies']:
            if dep['state'] == 'READ' and (dep['refId'] not in known_refs or known_refs[dep['refId']]['page'] != dep['physicalPage']):
                invalid('Read dependency must resolve to its exact physical page.')
            if dep['state'] == 'READ' and known_refs[dep['refId']]['kind'] not in {'CELL', 'TOKEN'}:
                invalid('Required read context must reference concrete cell/token content, not execution metadata.')
        source_texts = [cells[ref]['rawText'] for ref in observation['cellIds']] + [tokens[ref]['rawText'] for ref in observation['tokenIds']]
        if observation['rawValue'] not in source_texts + ['\n'.join(source_texts), ' '.join(source_texts)]:
            invalid('Raw observation value must retain its referenced source text without rewriting.')
        related = set(observation['cellIds']) | set(observation['tokenIds'])
        pending = list(observation['cellIds'])
        while pending:
            current = pending.pop()
            for key in RELATION_KEYS:
                for ref in cells[current][key]:
                    if ref not in related:
                        related.add(ref)
                        pending.append(ref)
        related.update(dep['refId'] for dep in observation['dependencies'] if dep['refId'] in known_refs)
        labels = [cells[ref]['rawText'] if ref in cells else tokens[ref]['rawText']
                  for ref in related if ref in cells or ref in tokens]
        if observation['rawLabel'] and observation['rawLabel'] not in labels:
            invalid('Raw observation label requires its own retained source relation/locator.')
        applicable_conflicts = {key for key, conflict in conflicts.items() if related.intersection(conflict['memberRefs'])}
        if not applicable_conflicts <= set(observation['conflictIds']):
            invalid('Observation cannot omit a retained conflict affecting its source/dependencies.')
        issues = structural_issues(observation, cells, tokens, read_pages=read_pages,
                                   known_refs=known_refs, unresolved_refs=unresolved_refs)
        if observation['structuralStatus'] == 'COMPLETE' and issues:
            invalid('Complete structure has unresolved source, locator, dependency or conflict: ' + ', '.join(issues))
    for page in pages:
        for gap in page['gaps']:
            if any(ref not in known_refs and ref not in conflicts for ref in gap['refIds']):
                invalid('Gap reference does not resolve to retained evidence.')
        if page['examined'] and inventory['scope'] != 'CONTENT_EXAMINED':
            invalid('Content inspection cannot be hidden as structural inventory.')
        covered = {ref for gap in page['gaps'] for ref in gap['refIds']}
        for token in page['tokens']:
            if (token['source'] == 'UNKNOWN' or token['bbox'] is None) and token['tokenId'] not in covered:
                invalid('Unknown token lineage/locator requires an explicit scoped gap.')
        for table in page['tables']:
            for cell in table['cells']:
                if (cell['bbox'] is None or cell['textProvenance'] == 'UNKNOWN' and cell['rawText']
                        or cell['contentState'] in {'ABSENT', 'UNRECOGNIZED', 'UNKNOWN'}) and cell['cellId'] not in covered:
                    invalid('Unknown cell lineage/content/locator requires an explicit scoped gap.')
        for observation in page['observations']:
            if observation['structuralStatus'] != 'COMPLETE' and observation['observationId'] not in covered:
                invalid('Partial observations require their concrete remaining gap.')
        if not page['read'] and not page['gaps']:
            invalid('Unread selected pages require a reason.')
    for derivative in derivatives.values():
        if any(ref not in transforms for ref in derivative['transformRefs']):
            invalid('Derivative transform reference does not resolve.')
        mapped_pages = {item['originalPhysicalPage'] for item in derivative['pageMap']}
        if any(refs[ref]['page'] not in mapped_pages for ref in derivative['transformRefs']):
            invalid('Derivative transform must belong to its mapped original physical page.')
    for identity, transform in transforms.items():
        if transform['sourceRef'] == 'original-page-geometry':
            if page_geometries[refs[identity]['page']] is None:
                invalid('Transform cannot reference unknown original page geometry.')
        elif transform['sourceRef'] in stages:
            if refs[transform['sourceRef']]['page'] != refs[identity]['page']:
                invalid('Transform stage source must belong to this original physical page.')
        elif transform['sourceRef'] in derivatives:
            if not any(mapping['originalPhysicalPage'] == refs[identity]['page']
                       for mapping in derivatives[transform['sourceRef']]['pageMap']):
                invalid('Transform derivative source must map to this original physical page.')
        elif transform['sourceRef'] != job['captureRef']['captureId']:
            invalid('Transform source must resolve to retained capture, geometry, stage or derivative.')
    if job['route'] == 'RASTER_ONLY_OCR':
        for page in pages:
            for stage in page['stages']:
                if stage['kind'] == 'OCR' and not any(d['kind'] == 'RASTER_ONLY'
                        and d['blob']['sha256'] == stage['inputSha256']
                        and any(m['originalPhysicalPage'] == page['physicalPage'] for m in d['pageMap'])
                        for d in derivatives.values()):
                    invalid('Raster-only OCR must consume the measured zero-native derivative of this original page.')
    coverage = exact(value['coverage'], {'selectedPages', 'examinedPages', 'readPages', 'unreadRanges', 'unreadCountUnknown'}, 'coverage')
    expected_coverage = {'selectedPages': list(job['physicalPages']),
        'examinedPages': sorted(p['physicalPage'] for p in pages if p['examined']),
        'readPages': sorted(read_pages), 'unreadRanges': unread_ranges(inventory['pageCount'], read_pages),
        'unreadCountUnknown': inventory['pageCountState'] != 'KNOWN'}
    if canonical_digest(coverage) != canonical_digest(expected_coverage) or value['executionOutcome'] != _execution_outcome(pages):
        invalid('Document coverage/execution outcome must agree with actual per-page axes.')
    telemetry = exact(value['telemetry'], {'elapsedMilliseconds', 'peakMemoryBytes', 'temporaryBytes',
        'digitalPageAttempts', 'heavyPageAttempts', 'ocrPageAttempts', 'terminationReason'}, 'telemetry')
    for key, maximum in (('elapsedMilliseconds', limits.max_elapsed_milliseconds), ('peakMemoryBytes', limits.max_memory_bytes),
                         ('temporaryBytes', limits.max_temporary_bytes)):
        if not integer(telemetry[key], 0, maximum):
            invalid('Actual resource telemetry exceeds the admitted job limit.')
    expected_counts = {'digitalPageAttempts': sum(p['examined'] for p in pages),
        'heavyPageAttempts': sum(any(s['kind'] in {'LAYOUT', 'OCR', 'RENDER'} for s in p['stages']) for p in pages),
        'ocrPageAttempts': sum(any(s['kind'] == 'OCR' for s in p['stages']) for p in pages)}
    if any(type(telemetry[k]) is not int or telemetry[k] != count for k, count in expected_counts.items()):
        invalid('Actual page-attempt categories disagree with stages/content inspection.')
    if telemetry['terminationReason'] is not None and not text(telemetry['terminationReason'], 128):
        invalid('Invalid explicit termination reason.')
    if any(s['elapsedMilliseconds'] > telemetry['elapsedMilliseconds'] for s in stages.values()):
        invalid('A stage cannot outlive the actual job elapsed time.')
    if (not inventory['byteComplete'] or inventory['actualType'] != 'PDF' or inventory['encrypted']) and read_pages:
        invalid('Unadmitted incomplete/non-PDF/encrypted input cannot claim read pages.')
    return freeze(value)


@contract
def document_extract(job, inventory, pages, *, derivatives=(), conflicts=(), telemetry=None, limits=None):
    """Build a strict envelope around supplied actual engine outputs; never runs them."""
    job = validate_document_job(job, limits)
    effective = DocumentLimits.from_value(job['limits'])
    inventory, pages, derivatives, conflicts = bounded_value([inventory, pages, derivatives, conflicts], effective)
    # Mechanical uncertainty annotations only: no new source, relation or lineage.
    for page in pages:
        def gap(code, scope, ref):
            if any(item.get('code') == code and ref in item.get('refIds', []) for item in page['gaps']):
                return
            page['gaps'].append({'code': code, 'physicalPage': page['physicalPage'], 'scope': scope,
                'refIds': [ref] if ref else [], 'detail': 'Adapter evidence leaves this scope unresolved.'})
        if not page['read'] and not page['gaps']:
            gap('DOCUMENT_PAGE_UNREAD', 'PAGE', None)
        for token in page['tokens']:
            if token['source'] == 'UNKNOWN':
                gap('DOCUMENT_TOKEN_LINEAGE_UNKNOWN', 'TOKEN', token['tokenId'])
            if token['bbox'] is None:
                gap('DOCUMENT_LOCATOR_UNKNOWN', 'TOKEN', token['tokenId'])
        for table in page['tables']:
            for cell in table['cells']:
                if cell['textProvenance'] == 'UNKNOWN' and cell['rawText']:
                    gap('DOCUMENT_CELL_LINEAGE_UNKNOWN', 'CELL', cell['cellId'])
                if cell['bbox'] is None:
                    gap('DOCUMENT_LOCATOR_UNKNOWN', 'CELL', cell['cellId'])
                if cell['contentState'] in {'ABSENT', 'UNRECOGNIZED', 'UNKNOWN'}:
                    gap('DOCUMENT_CELL_CONTENT_UNRESOLVED', 'CELL', cell['cellId'])
        for observation in page['observations']:
            if observation['structuralStatus'] != 'COMPLETE':
                gap('DOCUMENT_STRUCTURE_' + observation['structuralStatus'], 'OBSERVATION', observation['observationId'])
    if telemetry is None:
        if any(page.get('stages') for page in pages):
            invalid('Actual execution requires actual resource telemetry.')
        telemetry = {'elapsedMilliseconds': 0, 'peakMemoryBytes': 0, 'temporaryBytes': 0,
            'digitalPageAttempts': 0, 'heavyPageAttempts': 0, 'ocrPageAttempts': 0, 'terminationReason': None}
    read_pages = sorted(page['physicalPage'] for page in pages if page['read'])
    result = {'format': RESULT_VERSION, 'jobSha256': canonical_digest(job), 'bindings': job_bindings(job),
        'composition': job['composition'], 'executionOutcome': _execution_outcome(pages), 'inventory': inventory,
        'coverage': {'selectedPages': list(job['physicalPages']),
            'examinedPages': sorted(page['physicalPage'] for page in pages if page['examined']),
            'readPages': read_pages, 'unreadRanges': unread_ranges(inventory['pageCount'], read_pages),
            'unreadCountUnknown': inventory['pageCountState'] != 'KNOWN'},
        'pages': pages, 'derivatives': derivatives, 'conflicts': conflicts, 'telemetry': telemetry,
        'approvalStatus': 'NOT_EVALUATED', 'applicabilityStatus': 'NOT_EVALUATED'}
    return validate_document_result(result, job, limits)
