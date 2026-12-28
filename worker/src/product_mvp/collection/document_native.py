"""Bounded native PDF operations, loaded only inside the document child.

No engine is imported at module import. The caller owns sandbox, admission and
termination proof. Runtime records work before calls, including failed calls.
"""
from __future__ import annotations

import hashlib
import math
import os
from pathlib import Path
import re
import stat
import time

from .document_model import DocumentError, DocumentLimits, canonical_digest, invalid, text, validate_document_job
from .document_extract import (CANONICAL_SYSTEM, PageGeometry, affine_transform,
    document_extract, empty_page, _validate_inventory)
from .document_runtime_contract import (build_inventory_result, inventory_allows_page_work,
    validate_inventory_job, validate_resource_receipt)

ENGINE_VERSION = '1.28.0'
PRODUCER = 'pymupdf-1.28.0-native-v1'


class NativeRuntime:
    """Actual local measurements; does not attest isolation or process stop."""
    def __init__(self, job, *, started=None, deadline=None, cancelled=None,
                 output_directory='/work/output', engine_loader=None):
        self.job = job
        self.limits = DocumentLimits.from_value(job['limits'])
        self.started = time.monotonic() if started is None else started
        self.deadline = min(self.started + self.limits.max_elapsed_milliseconds/1000,
                            deadline if deadline is not None else float('inf'))
        self.cancelled = cancelled or (lambda: False)
        self.output_directory = Path(output_directory)
        self.attempts = []
        self.termination_reason = None
        self.engine_loader = engine_loader
        self.temporary_peak = 0

    def check(self):
        reason = ('DOCUMENT_CANCELLED' if self.cancelled() else
                  'DOCUMENT_DEADLINE' if time.monotonic() >= self.deadline else None)
        if reason:
            self.termination_reason = reason
            invalid('Native operation interrupted.', reason)

    def engine(self):
        self.check()
        if self.engine_loader:
            engine = self.engine_loader()
        else:
            import pymupdf
            engine = pymupdf
        if engine.VersionBind != ENGINE_VERSION:
            invalid('Installed native engine differs from pinned composition.', 'DOCUMENT_COMPOSITION_MISMATCH')
        self.check()
        return engine

    def attempt(self, physical_page, *, heavy=False):
        self.check()
        self.attempts.append({'physicalPage': physical_page,
                              'categories': ['DIGITAL', 'HEAVY'] if heavy else ['DIGITAL']})

    def begin_layout(self,physical_page):
        self.check()
        if (not self.attempts or self.attempts[-1]['physicalPage']!=physical_page
                or 'HEAVY' in self.attempts[-1]['categories']):
            invalid('Layout must belong to the single admitted native page pass.')
        self.attempts[-1]['categories'].append('HEAVY')

    def telemetry(self):
        # Linux child ru_maxrss includes import/init and all native allocations.
        import resource
        peak = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024)
        cgroup_peak=Path('/sys/fs/cgroup/memory.peak')
        if cgroup_peak.is_file():
            peak=max(peak,int(cgroup_peak.read_text(encoding='ascii').strip()))
        temporary = 0
        for scratch_root in (self.output_directory.parent,Path('/tmp')):
            if not scratch_root.exists():
                continue
            for directory, dirs, files in os.walk(scratch_root, followlinks=False):
                for name in dirs + files:
                    info = os.lstat(Path(directory) / name)
                    if stat.S_ISREG(info.st_mode):
                        temporary += info.st_size
        self.temporary_peak = max(self.temporary_peak, temporary)
        return {'elapsedMilliseconds': max(0, math.ceil((time.monotonic()-self.started)*1000)),
            'peakMemoryBytes': peak, 'temporaryBytes': self.temporary_peak,
            'digitalPageAttempts': len(self.attempts),
            'heavyPageAttempts': sum('HEAVY' in a['categories'] for a in self.attempts),
            'ocrPageAttempts': 0, 'terminationReason': self.termination_reason}

    def receipt(self):
        telemetry = self.telemetry()
        limits = self.limits
        overruns = [code for key, cap, code in (
            ('elapsedMilliseconds', limits.max_elapsed_milliseconds, 'ELAPSED'),
            ('peakMemoryBytes', limits.max_memory_bytes, 'MEMORY'),
            ('temporaryBytes', limits.max_temporary_bytes, 'TEMPORARY')) if telemetry[key] > cap]
        selected = self.job.get('physicalPages', [])
        if {a['physicalPage'] for a in self.attempts} - set(selected):
            overruns.append('UNSELECTED_PAGE')
        from .document_plan import ROUTE_COSTS
        costs = ROUTE_COSTS[self.job['route']] if 'route' in self.job else (0, 0, 0)
        for key, cost, code in zip(('digitalPageAttempts','heavyPageAttempts','ocrPageAttempts'),
                                   costs, ('DIGITAL','HEAVY','OCR')):
            if telemetry[key] > cost * len(selected):
                overruns.append(code)
        return validate_resource_receipt(dict(format='M02_DOCUMENT_RESOURCE_RECEIPT_V1',
            attemptedPages=self.attempts, overruns=sorted(overruns), **telemetry), self.job)


def _verified_input(job, path, runtime):
    """Read immutable staged bytes through one no-follow regular-file handle."""
    runtime.check()
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
    with os.fdopen(os.open(path, flags), 'rb') as stream:
        before = os.fstat(stream.fileno())
        expected = job['inputBlob']
        if not stat.S_ISREG(before.st_mode) or before.st_size != expected['sizeBytes']:
            invalid('Staged input size/type differs.', 'DOCUMENT_INPUT_MISMATCH')
        digest = hashlib.sha256()
        first, tail, size = b'', b'', 0
        while True:
            runtime.check()
            block = stream.read(256*1024)
            if not block:
                break
            size += len(block)
            if size > runtime.limits.max_input_bytes:
                invalid('Staged input exceeds cap.', 'DOCUMENT_INPUT_LIMIT')
            digest.update(block)
            first = (first+block)[:1024]
            tail = (tail+block)[-4096:]
        after = os.fstat(stream.fileno())
        if (size != expected['sizeBytes'] or digest.hexdigest() != expected['sha256']
                or (before.st_ino,before.st_dev,before.st_size,before.st_mtime_ns) !=
                   (after.st_ino,after.st_dev,after.st_size,after.st_mtime_ns)):
            invalid('Staged input identity differs.', 'DOCUMENT_INPUT_MISMATCH')
    actual_type = 'PDF' if first.startswith(b'%PDF-') else (
        'HTML' if re.search(br'<(?:!doctype\s+html|html)(?:\s|>)', first, re.I) else 'UNKNOWN')
    complete = actual_type == 'PDF' and bool(re.search(br'%%EOF\s*$', tail))
    return actual_type, complete


def _open_inventory(job, path, runtime):
    actual_type, complete = _verified_input(job, path, runtime)
    inv = dict(pageCount=None, pageCountState='UNKNOWN', byteComplete=complete,
        actualType=actual_type, encrypted=False, repaired=False, scope='STRUCTURE_ONLY', diagnostics=[])
    if actual_type != 'PDF':
        inv['diagnostics'].append('Input signature is not PDF.')
        return None, inv
    if not complete:
        inv['diagnostics'].append('Final PDF EOF marker absent; byte completeness is unverified.')
    try:
        doc = runtime.engine().open(str(path), filetype='pdf')
    except DocumentError:
        raise
    except Exception:
        inv.update(actualType='INVALID_PDF')
        inv['diagnostics'].append('Pinned engine could not open PDF structure.')
        return None, inv
    inv['encrypted'] = bool(doc.needs_pass)
    inv['repaired'] = bool(doc.is_repaired)
    if inv['repaired']:
        inv['diagnostics'].append('Pinned engine repaired the page tree; extent/mapping requires verification.')
    if not inv['encrypted']:
        try:
            count = doc.page_count
            if type(count) is int and 1 <= count <= runtime.limits.max_page_count:
                inv.update(pageCount=count, pageCountState='PARTIAL' if inv['repaired'] else 'KNOWN')
            else:
                inv['diagnostics'].append('Structural page extent exceeds cap or is empty.')
        except Exception:
            inv['diagnostics'].append('Structural page extent unavailable.')
    else:
        inv['diagnostics'].append('Encrypted input requires access not available to native reader.')
    runtime.check()
    return doc, inv


def inventory_native(job, *, input_path, runtime):
    job = validate_inventory_job(job)
    doc, inv = _open_inventory(job, input_path, runtime)
    bookmarks = []
    try:
        if doc is not None and not inv['encrypted']:
            # Walk outline links directly: get_toc allocates the whole outline.
            def link(xref,name):
                kind,value=doc.xref_get_key(xref,name)
                if kind=='null':return None
                if kind!='xref' or not re.fullmatch(r'\d+ \d+ R',value):
                    invalid('Malformed outline tree reference.')
                return int(value.split()[0])
            root=link(doc.pdf_catalog(),'Outlines')
            current=link(root,'First') if root else None
            item, visited = doc.outline if current else None, set()
            stack = []
            while item is not None:
                runtime.check()
                try:
                    title = item.title
                except AttributeError:
                    # 1.28.0 returns a null internal Outline wrapper for an
                    # absent outline/end link, rather than Python None.
                    inv['diagnostics'].append('Raw outline reference could not be resolved by the native structural view.')
                    break
                if len(visited) >= 1000:
                    inv['diagnostics'].append('Bookmark inventory stopped at structural cap.')
                    break
                identity=current
                if identity in visited:
                    inv['diagnostics'].append('Outline cycle or duplicate node encountered.')
                    break
                visited.add(identity)
                number = getattr(item, 'page', -1) + 1
                title = str(title or '')
                if len(title) > 2000:
                    inv['diagnostics'].append('Oversized outline title not retained; original xref:'+str(identity))
                elif not text(title, 2000, empty=True):
                    inv['diagnostics'].append('Invalid outline title not retained; original xref:'+str(identity))
                else:
                    bookmarks.append({'physicalPage': number if 1 <= number <= (inv['pageCount'] or 1_000_000) else None,
                        'title': title, 'objectRef': 'xref:' + str(identity)})
                next_xref,down_xref=link(identity,'Next'),link(identity,'First')
                if next_xref:
                    stack.append((item.next,next_xref))
                if down_xref:
                    item,current=item.down,down_xref
                elif stack:
                    item,current=stack.pop()
                else:
                    item,current=None,None
    finally:
        if doc is not None:
            doc.close()
    usable = inventory_allows_page_work(inv)
    return build_inventory_result(job, inventory=inv, bookmarks=bookmarks, telemetry=runtime.telemetry(),
        execution_outcome='SUCCESS' if usable and inv['pageCountState']=='KNOWN' and not inv['diagnostics'] else
                          'PARTIAL' if usable else 'FAILED')


def _raw_geometry(doc, page):
    """Resolve original inheritable page keys, without engine-normalized boxes."""
    def key(name, default=None, inherited=True):
        current, seen = page.xref, set()
        for _ in range(64):
            if current in seen:
                invalid('Cyclic page geometry inheritance.')
            seen.add(current)
            kind, value = doc.xref_get_key(current, name)
            if kind != 'null':
                if kind == 'xref':
                    value = doc.xref_object(int(value.split()[0]), compressed=True).strip()
                return value
            if not inherited:
                return default
            kind, value = doc.xref_get_key(current, 'Parent')
            if kind == 'null':
                return default
            if kind != 'xref':
                invalid('Malformed page parent.')
            current = int(value.split()[0])
        invalid('Page geometry inheritance cap exceeded.')
    def box(raw):
        if raw is None or not re.fullmatch(r'\[\s*[-+\d.eE\s]+\]', raw):
            invalid('Original box unavailable or malformed.')
        values = [float(v) for v in raw[1:-1].split()]
        if len(values) != 4:
            invalid('Malformed original box.')
        return tuple(values)
    media = box(key('MediaBox'))
    crop = box(key('CropBox')) if key('CropBox') is not None else media
    rotate = float(key('Rotate', '0'))
    if not rotate.is_integer() or int(rotate) % 90:
        invalid('Malformed original rotation.')
    return PageGeometry(media, crop, int(rotate) % 360, float(key('UserUnit', '1', False)))


def _gap(page, code, scope='PAGE', refs=(), detail='Native evidence leaves this relation unresolved.'):
    page['gaps'].append(dict(code=code,physicalPage=page['physicalPage'],scope=scope,refIds=list(refs),detail=detail))


def _located(box, geometry, transform):
    raw = [float(v) for v in box]
    valid = geometry is not None and all(math.isfinite(v) for v in raw) and (
        0 <= raw[0] <= raw[2] <= geometry.width and 0 <= raw[1] <= raw[3] <= geometry.height)
    return (raw if valid else None, dict(coordinateSystem=CANONICAL_SYSTEM,
        bbox=raw, transformId=transform if valid else None))


def _stage(job, number, kind, elapsed):
    return dict(stageId=f'p{number}-{kind}',kind=kind,producerId=PRODUCER+'-'+kind.lower(),
        inputSha256=job['inputBlob']['sha256'],inputPhysicalPage=number,
        effectiveOptionsSha256=job['composition']['optionsSha256'],outcome='SUCCESS',
        elapsedMilliseconds=elapsed,ocrCalls=[])


def _numeric(raw):
    return bool(re.match(r'^\s*[+\-−–]?\s*(?:±\s*)?\d',raw))


def _model_text(raw):
    # Generic mixed letter/digit identifiers; these are source header roles,
    # never interpreted manufacturer/model applicability.
    return bool(re.search(r'(?=[A-Za-z0-9-]*[A-Za-z])(?=[A-Za-z0-9-]*\d)[A-Za-z][A-Za-z0-9-]+',raw))


def _edges(values,tolerance=.25):
    groups=[]
    for value in sorted(set(values)):
        if not groups or value-groups[-1][0]>tolerance:groups.append([value])
        else:groups[-1].append(value)
    # Only topology uses a representative. Original locator rectangles retain
    # their exact engine coordinates; no glyph/cell box is rounded or expanded.
    return [g[len(g)//2] for g in groups]


def _context_notes(page,token_lines):
    lines={}
    for token in page['tokens']:
        lines.setdefault(token_lines[token['tokenId']][:2],[]).append(token)
    notes={}
    active=None
    for (block,line),tokens in sorted(lines.items()):
        raw=' '.join(t['rawText'] for t in tokens)
        match=re.match(r'^\s*(?:Note\.?\s*)?(?:\((\d+)\)|(\d+)[.)])\s',raw,re.I)
        if match:
            active=(block,match.group(1) or match.group(2))
            notes.setdefault(active[1],[]).extend(tokens)
        elif active and active[0]==block:
            notes[active[1]].extend(tokens)
        else:active=None
    shared=[]
    for tokens in notes.values():
        raw=' '.join(t['rawText'] for t in tokens)
        if re.search(r'\ball parameters\b|\bunless otherwise\b',raw,re.I):
            shared.extend(tokens)
    return notes,shared


def _tables(page,found,job,geometry,token_lines):
    """Canonical grid topology, original ranges and explicit dependency closure."""
    limits=DocumentLimits.from_value(job['limits']);number=page['physicalPage']
    notes,shared_conditions=_context_notes(page,token_lines)
    contexts={};roles={};members_by_cell={}
    def dep(kind,ref=None,state='UNRESOLVED'):
        return dict(kind=kind,refId=ref,physicalPage=number,state=state)
    def unique(items):
        return list({(d['kind'],d['refId'],d['state']):d for d in items}.values())
    def named_context(raw):
        return bool(re.search(r'\b(?:refer|see)\b.{0,100}\b(?:curve|addendum|figure|table|section|page)\b',raw,re.I))
    for index,source in enumerate(found.tables):
        if index>=limits.max_tables:
            invalid('Native table budget exceeded.','DOCUMENT_OUTPUT_LIMIT')
        identity=f'p{number}-table{index}'
        rectangles={}
        for r,row in enumerate(source.rows):
            for c,box in enumerate(row.cells):
                if box is not None:rectangles.setdefault(tuple(box),[]).append((r,c))
        rejected={b for b in rectangles if any(b!=o and b[0]<=o[0] and b[1]<=o[1] and o[2]<=b[2] and o[3]<=b[3]
            and (b[2]-b[0])*(b[3]-b[1])>(o[2]-o[0])*(o[3]-o[1]) for o in rectangles)}
        for b in sorted(rejected):
            _gap(page,'DOCUMENT_GRID_ENCLOSING_CELL_REJECTED','TABLE',[identity],
                'Rejected exact canonical rectangle '+repr(b)+' at engine slots '+repr(rectangles[b])[:1000]+'.')
        rectangles={b:s for b,s in rectangles.items() if b not in rejected}
        xs=_edges(v for b in rectangles for v in (b[0],b[2]));ys=_edges(v for b in rectangles for v in (b[1],b[3]))
        if len(xs)<2 or len(ys)<2:continue
        columns,rows=len(xs)-1,len(ys)-1
        if columns*rows>limits.max_grid_slots:
            invalid('Native refined grid exceeds output budget.','DOCUMENT_OUTPUT_LIMIT')
        edge_index=lambda value,axis:min(range(len(axis)),key=lambda i:abs(axis[i]-value))
        table=dict(tableId=identity,rowCount=rows,columnCount=columns,
            bbox=_located(source.bbox,geometry,f'p{number}-identity')[0],cells=[],continuationRefs=[])
        assigned={}
        for token in page['tokens']:
            b=token['bbox']
            if b is not None:
                assigned[token['tokenId']]=[box for box in rectangles if box[0]<=b[0] and box[1]<=b[1] and b[2]<=box[2] and b[3]<=box[3]]
        occupied={}
        for ordinal,(box,slots) in enumerate(rectangles.items()):
            c0,c1=edge_index(box[0],xs),edge_index(box[2],xs)
            r0,r1=edge_index(box[1],ys),edge_index(box[3],ys)
            slots={(r,c) for r in range(r0,r1) for c in range(c0,c1)}
            if not slots or occupied.keys()&slots:
                _gap(page,'DOCUMENT_GRID_SPAN_AMBIGUOUS','TABLE',[identity],
                    'Conflicting canonical rectangle '+repr(box)+' cannot supply a verified logical span.')
                owners=sorted({occupied[slot] for slot in slots if slot in occupied})
                if owners:_gap(page,'DOCUMENT_GRID_SPAN_AMBIGUOUS','CELL',owners,
                    'An overlapping rejected rectangle conflicts with these cells; no winner is certified complete.')
                continue
            occupied.update({slot:identity+f'-c{ordinal}' for slot in slots})
            members=[t for t in page['tokens'] if assigned.get(t['tokenId'])==[box]]
            members_by_cell[identity+f'-c{ordinal}']=members
            raw='';segments=[]
            for token in members:
                if raw:raw+=' '
                start=len(raw);raw+=token['rawText']
                if token['rawText']:segments.append(dict(start=start,end=len(raw),tokenId=token['tokenId'],tokenStart=0,
                    tokenEnd=len(token['rawText']),assemblyRef=f'p{number}-LAYOUT'))
            bbox,locator=_located(box,geometry,f'p{number}-layout-canonical')
            state=('UNKNOWN' if not raw else 'DASH' if raw.strip() in {'-','—','–','−'} else
                'MARK_X' if raw.strip() in {'X','x','×'} else 'TEXT')
            cell=dict(cellId=identity+f'-c{ordinal}',row=r0,column=c0,rowSpan=r1-r0,columnSpan=c1-c0,
                rawText=raw,contentState=state,bbox=bbox,rawLocator=locator,structureProducerId=PRODUCER+'-layout',
                finalTextProducerId=PRODUCER+'-layout',textProvenance='NATIVE' if segments else 'UNKNOWN',textSegments=segments,
                stateEvidenceRefs=[f'p{number}-LAYOUT'] if raw else [],headerCellIds=[],modelCellIds=[],unitCellIds=[],
                conditionCellIds=[],footnoteCellIds=[])
            table['cells'].append(cell)
            crossing=[t for t in page['tokens'] if t['bbox'] and t not in members and
                max(box[0],t['bbox'][0])<min(box[2],t['bbox'][2]) and max(box[1],t['bbox'][1])<min(box[3],t['bbox'][3])]
            if crossing:_gap(page,'DOCUMENT_GRID_TOKEN_CROSSES_CELL','CELL',[cell['cellId']],
                'Token lacks unique whole-token containment; missing text is not guessed.')
            if not raw:_gap(page,'DOCUMENT_NATIVE_CELL_UNRECOGNIZED','CELL',[cell['cellId']],
                'A grid with no native text does not establish original source emptiness.')
        page['tables'].append(table)
        headers=[c for c in table['cells'] if c['row']==0]
        unit_cols={c['column'] for c in headers if c['rawText'].strip().casefold() in {'unit','units'}}
        condition_cols={c['column'] for c in headers if c['rawText'].strip().casefold() in {'condition','conditions','test conditions'}}
        label_cols={c['column'] for c in headers if re.match(r'^(?:parameter|specification|characteristic|description)s?\b',c['rawText'],re.I)}
        model_cols={c['column'] for c in headers if re.match(r'^(?:part\s*number|model)s?\b',c['rawText'],re.I)}
        model_headers=[c for c in headers if c['column'] not in unit_cols|condition_cols|label_cols|model_cols and _model_text(c['rawText'])]
        if not label_cols and model_headers:
            first_model=min(c['column'] for c in model_headers)
            candidate=first_model-1
            if candidate>=0 and candidate not in model_cols and any(c['column']==candidate and c['row']>0 and c['rawText'] and not _numeric(c['rawText']) for c in table['cells']):
                label_cols.add(candidate)
        for cell in table['cells']:
            cid=cell['cellId'];row=cell['row'];col=cell['column']
            role=('HEADER' if row==0 else 'LABEL' if col in label_cols else 'MODEL' if col in model_cols else
                  'UNIT' if col in unit_cols else 'CONDITION' if col in condition_cols else 'VALUE')
            roles[cid]=role;own=[]
            covering=[h for h in headers if row>0 and h['column']<col+cell['columnSpan'] and col<h['column']+h['columnSpan']]
            same_row=lambda c:c['row']<=row<c['row']+c['rowSpan'] and c!=cell and c['row']>0
            labels=[c for c in table['cells'] if same_row(c) and c['column'] in label_cols]
            models=[c for c in table['cells'] if same_row(c) and c['column'] in model_cols]
            units=[c for c in table['cells'] if same_row(c) and c['column'] in unit_cols]
            conditions=[c for c in table['cells'] if same_row(c) and c['column'] in condition_cols]
            cell['headerCellIds']=[c['cellId'] for c in covering+(labels if role=='VALUE' else [])]
            if role=='VALUE':
                cell['modelCellIds']=[c['cellId'] for c in models+[h for h in covering if h in model_headers]]
                cell['unitCellIds']=[c['cellId'] for c in units]
                cell['conditionCellIds']=[c['cellId'] for c in conditions]
                # Preserve the located universal note, including its exceptions,
                # for text and inequality values as well as digit-leading values.
                # This is source context, not unconditional fact applicability.
                for token in shared_conditions:own.append(dep('CONDITION',token['tokenId'],'READ'))
            if role=='VALUE' and _numeric(cell['rawText']):
                if not labels and not models:own.append(dep('HEADER'))
                if model_headers and not cell['modelCellIds']:own.append(dep('MODEL'))
                # Distinct native text lines under a group of models retain an
                # explicit ambiguity until their per-model mapping is proved.
                model_count=sum(len(re.findall(r'\b[A-Za-z][A-Za-z0-9-]*\d[A-Za-z0-9-]*\b',m['rawText'])) for m in models+[h for h in covering if h in model_headers])
                lines={token_lines[t['tokenId']][:2] for t in members_by_cell[cid] if _numeric(t['rawText'])}
                if model_count>1 and len(lines)>1:
                    own.append(dep('MODEL'))
                    _gap(page,'DOCUMENT_MULTI_MODEL_VALUE_MAPPING_UNRESOLVED','CELL',[cid],
                        'Multiple original numeric text lines share a multi-model rectangle; ranges are not assigned by reading order.')
                context=' '.join(c['rawText'] for c in labels+covering)+cell['rawText']
                if (re.search(r'\b(voltage|current|power|frequency|temperature|weight|length|width|height)\b',context,re.I)
                        and not units and not re.search(r'(?:\d\s*(?:[munpkMG]?V|[munp]?A|[mkM]?W|[kM]?Hz|mm|cm|kg|%|°C|℃)|\((?:V|A|W|Hz|mm|kg|°C)\))',context)):
                    own.append(dep('UNIT'))
            raw=cell['rawText']
            markers=re.findall(r'\((\d+)\)|\bNote\.?\s*(\d+)',raw,re.I)
            for pair in markers:
                note=notes.get(pair[0] or pair[1])
                if note:
                    own.extend(dep('FOOTNOTE',t['tokenId'],'READ') for t in note)
                    if named_context(' '.join(t['rawText'] for t in note)):own.append(dep('FOOTNOTE'))
                else:own.append(dep('FOOTNOTE'))
            if re.search(r'[†‡*]',raw):own.append(dep('FOOTNOTE'))
            if named_context(raw):own.append(dep('CONTINUATION'))
            contexts[cid]=unique(own)
            if any(d['state']!='READ' for d in own):
                _gap(page,'DOCUMENT_SOURCE_CONTEXT_UNRESOLVED','CELL',[cid],
                    'Required source context/relationship remains unresolved and must propagate to dependent values.')
        for cell in table['cells']:
            if not cell['rawText']:continue
            pending=[cell['cellId']];seen=set();dependencies=[]
            while pending:
                cid=pending.pop()
                if cid in seen:continue
                seen.add(cid);dependencies.extend(contexts.get(cid,[]))
                related=next(c for c in table['cells'] if c['cellId']==cid)
                for key in ('headerCellIds','modelCellIds','unitCellIds','conditionCellIds','footnoteCellIds'):pending.extend(related[key])
            labels=[c for c in table['cells'] if c['cellId'] in cell['headerCellIds'] and roles[c['cellId']]=='LABEL']
            page['observations'].append(dict(observationId=cell['cellId']+'-obs',cellIds=[cell['cellId']],tokenIds=[],
                rawValue=cell['rawText'],rawLabel=labels[0]['rawText'] if len(labels)==1 else '',structuralStatus='COMPLETE',
                dependencies=unique(dependencies),conflictIds=[]))
    from .document_extract import structural_issues
    cells={c['cellId']:c for t in page['tables'] for c in t['cells']};tokens={t['tokenId']:t for t in page['tokens']}
    refs={ref:{'page':number,'kind':'CELL' if ref in cells else 'TOKEN'} for ref in cells.keys()|tokens.keys()}
    unresolved={ref for gap in page['gaps'] for ref in gap['refIds']}
    for obs in page['observations']:
        if structural_issues(obs,cells,tokens,read_pages={number},known_refs=refs,unresolved_refs=unresolved):obs['structuralStatus']='PARTIAL'


def extract_native(job, *, input_path, inventory, runtime):
    job = validate_document_job(job)
    if job['route'] not in {'NATIVE','LAYOUT'}:
        invalid('Native engine cannot provide this route.', 'DOCUMENT_CAPABILITY_UNAVAILABLE')
    _validate_inventory(inventory,runtime.limits)
    if not inventory_allows_page_work(inventory):
        invalid('Inventory does not admit page content.', 'DOCUMENT_INPUT_UNREADABLE')
    doc, observed = _open_inventory(job,input_path,runtime)
    if doc is None:
        invalid('Previously inventoried PDF no longer opens.', 'DOCUMENT_INPUT_MISMATCH')
    pages = []
    inv = dict(inventory,scope='CONTENT_EXAMINED',diagnostics=list(inventory['diagnostics']))
    try:
        for axis in ('pageCount','pageCountState','byteComplete','actualType','encrypted','repaired'):
            # A retained UNKNOWN/PARTIAL extent is never promoted by content pass.
            if axis not in {'pageCount','pageCountState'} and observed[axis] != inventory[axis]:
                invalid('Structural inventory changed.', 'DOCUMENT_INPUT_MISMATCH')
        for number in job['physicalPages']:
            runtime.check()
            # Record before page load: a failing native load is still an attempt.
            runtime.attempt(number)
            started = time.monotonic()
            source = doc.load_page(number-1)
            page = empty_page(number)
            page.update(examined=True,read=True,outcome='SUCCESS',gaps=[],representation='DIGITAL',
                textLayer='NO_DETECTED_PROBLEM',printedLabel=source.get_label() or None)
            try:
                geometry = _raw_geometry(doc,source)
            except (DocumentError,ValueError,TypeError,OverflowError):
                geometry = None
                _gap(page,'DOCUMENT_GEOMETRY_UNKNOWN')
                page['outcome']='PARTIAL'
            page['geometry'] = geometry.to_payload() if geometry else None
            native = _stage(job,number,'NATIVE',0)
            page['stages'].append(native)
            if geometry:
                page['transforms'].append(affine_transform(f'p{number}-identity',CANONICAL_SYSTEM,
                    (1,0,0,1,0,0),native['stageId']))
            words = source.get_text('words',sort=False)
            token_lines={}
            images=source.get_image_info()
            if images:
                page['representation']='MIXED' if words else 'SCANNED'
            if len(words)>runtime.limits.max_tokens:
                invalid('Native tokens exceed output budget.','DOCUMENT_OUTPUT_LIMIT')
            for ordinal, word in enumerate(words):
                runtime.check()
                bbox, locator = _located(word[:4],geometry,f'p{number}-identity')
                local = canonical_digest([job['inputBlob']['sha256'],number,list(word[5:8]),ordinal])[:24]
                page['tokens'].append(dict(tokenId=f'p{number}-t{local}',source='NATIVE',
                    stageId=native['stageId'],producerId=native['producerId'],rawText=word[4],
                    bbox=bbox,rawLocator=locator,confidence=None))
                token_lines[f'p{number}-t{local}']=tuple(word[5:8])
            native['elapsedMilliseconds']=math.ceil((time.monotonic()-started)*1000)
            if not words:
                page.update(representation='SCANNED' if images else 'UNKNOWN',textLayer='ABSENT',outcome='PARTIAL')
                _gap(page,'DOCUMENT_NATIVE_LAYER_ABSENT',detail='No native words; image/OCR classification requires a later admitted pass.')
            elif any('\ufffd' in t['rawText'] or '\x00' in t['rawText'] for t in page['tokens']):
                page.update(textLayer='SUSPICIOUS_OR_INCOMPLETE',outcome='PARTIAL')
                _gap(page,'DOCUMENT_NATIVE_LAYER_SUSPICIOUS')
            if job['route']=='LAYOUT':
                runtime.begin_layout(number)
                layout_started=time.monotonic()
                layout=_stage(job,number,'LAYOUT',0)
                page['stages'].append(layout)
                if geometry:
                    page['transforms'].append(affine_transform(f'p{number}-layout-canonical',CANONICAL_SYSTEM,
                        (1,0,0,1,0,0),layout['stageId']))
                rotation=source.rotation
                try:
                    # Avoid the pinned table wrapper's content/MediaBox rewrite.
                    # Native words and raw geometry were captured before this
                    # in-memory metadata normalization; no file bytes change.
                    source.set_rotation(0)
                    found=source.find_tables(strategy='lines_strict')
                    _tables(page,found,job,geometry,token_lines)
                finally:
                    source.set_rotation(rotation)
                layout['elapsedMilliseconds']=math.ceil((time.monotonic()-layout_started)*1000)
                if not page['tables']:
                    _gap(page,'DOCUMENT_SIMPLE_GRID_NOT_DETECTED',detail='Classic strict-line pass found no supported grid; complex layout remains unassessed.')
            runtime.check()
            pages.append(page)
    finally:
        doc.close()
    telemetry=runtime.telemetry()
    if runtime.receipt()['overruns']:
        invalid('Measured native budget exceeded.','DOCUMENT_RESOURCE_LIMIT')
    return document_extract(job,inv,pages,telemetry=telemetry)
