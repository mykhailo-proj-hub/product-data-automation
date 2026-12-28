"""Closed technical-table accounting, not product facts or a section terminator.

The PDF table detector can clip labels or split a table. This profile consumes
the original positioned text, including every line across the table's vertical
band. It excludes only the closed table rectangle; following notes and pages
remain in the previous relation scope.
"""
import re

VERSION = 'PDF_TECHNICAL_TABLE_ACCOUNTING_V3'


def text(value):
    return ' '.join(value.split())


MODEL = re.compile(r'TruTool [A-Z]{1,3} [0-9]{2,4}(?: with (?:chip clipper|extension))?(?: LiHD (?:12|18)V)?')
NUMBER = r'[0-9]+(?:[.,][0-9]+)?'
VALUE = re.compile(NUMBER + r'(?:\s*(?:x|/|–|-)\s*' + NUMBER + r')*')
RANGE = re.compile(r'(?:<\s*)?' + NUMBER + r'(?:\s*[–-]\s*' + NUMBER + r')? mm')
UNITS = {'Working speed': 'm / min', 'Tension': 'V', 'Weight (with LiHD battery)': 'kg',
         'Length / height': 'mm', 'Start hole diameter': 'mm', 'Smallest radius': 'mm',
         'Smallest radius (L / R)': 'mm', 'Minimal tube diameter': 'mm', 'Throat depths': 'mm',
         'Minimum sheet thickness': 'mm', 'Maximum locking power': 'kn',
         'Maximum stroke power': '1/s', 'Edge distance minimum': 'mm',
         'Edge distance maximum': 'mm', 'Straight flange heigth maximum': 'mm',
         'Straight flange height maximum': 'mm'}
MATERIAL = re.compile(r'(?:Steel (?:400|600|800)|Aluminium 250) N\s*/\s*mm[²2]')
SPIRAL = re.compile(r'Spiral ducts steel (?:400|600) N\s*/\s*mm[²2]')
CUTTERS = {'Straight cutter', 'Curve cutter', 'CR cutter', 'Spiral cutter SC'}
SETS = {'Set Spiro', 'Set Hig Speed', 'Set High Speed', 'Set High Quality',
        'Set Thin Sheet', 'Set Curves', 'Set CR'}
RADIUS = re.compile(r'L\s*'+NUMBER+r'\s*/\s*R\s*'+NUMBER)


def header_columns(header, models):
    """Consume entire physical column labels, including wrapped source text.

    Labels are not corrected into facts. The source spelling 'Set Hig Speed'
    remains in the proof. Unknown suffixes/footnotes never count as a column.
    """
    fixed={'Technical data', 'Max. sheet thickness'}
    if any(sum(text(l['text'])==name for l in header)!=1 for name in fixed):
        return None
    extras=[l for l in header if text(l['text']) not in fixed and l not in models]
    if not extras:
        return {'count':len(models),'groups':[]}
    groups=[]
    for line in sorted(extras,key=lambda l:(l['bbox'][1],l['bbox'][0])):
        center=(line['bbox'][0]+line['bbox'][2])/2
        matches=[g for g in groups if abs(g['center']-center)<=3]
        if len(matches)>1:
            return None
        if matches:
            group=matches[0];last=group['lines'][-1]
            if line['bbox'][1]<last['bbox'][3] or line['bbox'][1]-last['bbox'][3]>12:
                return None
            group['lines'].append(line)
        else:
            groups.append({'center':center,'lines':[line]})
    if not 1<=len(groups)<=6:
        return None
    styles=set()
    for group in groups:
        lines=group['lines'];joined=' '.join(text(l['text']) for l in lines)
        if joined in SETS:
            styles.add('SETS')
        elif (text(lines[0]['text']) in CUTTERS and len(lines)<=2 and
              (len(lines)==1 or RANGE.fullmatch(text(lines[1]['text'])) or
               (text(lines[0]['text'])=='Spiral cutter SC' and text(lines[1]['text'])=='For spiral ducts'))):
            styles.add('CUTTERS')
        else:
            return None
        group['text']=joined
    if len(styles)!=1:
        return None
    return {'count':len(groups),'groups':sorted(groups,key=lambda g:g['center'])}


def inside(a, b):
    return a[0] >= b[0]-.5 and a[1] >= b[1]-.5 and a[2] <= b[2]+.5 and a[3] <= b[3]+.5


def regions(page, lines, tables=()):
    """Return reproducible exclusions only for fully consumed supported tables."""
    results = []
    starts = [l for l in lines if text(l['text']) == 'Technical data']
    if len(starts) > 32:
        return results
    for start in starts:
        endings = [l for l in lines if text(l['text']) == 'Length / height'
                   and l['bbox'][1] > start['bbox'][3]]
        if not endings:
            continue
        end = min(endings, key=lambda l: l['bbox'][1])
        bottom = max(l['bbox'][3] for l in lines if abs(l['bbox'][1]-end['bbox'][1]) < 2)
        band = [0, start['bbox'][1]-.5, page.rect.width, bottom+.5]
        # Native table borders may extend a few points past text and the table
        # detector may split the grid. Expand to close adjacent borders, then
        # re-read ALL text in that expanded band, not just extracted cells.
        borders = [t.bbox for t in tables if t.bbox[1] >= band[1]-4 and t.bbox[3] <= band[3]+4
                   and t.bbox[3] > band[1] and t.bbox[1] < band[3]]
        if borders:
            band[1] = min(band[1], *(b[1] for b in borders))
            band[3] = max(band[3], *(b[3] for b in borders))
        members = [l for l in lines if l['bbox'][3] > band[1] and l['bbox'][1] < band[3]]
        if len(members) > 500 or any(not inside(l['bbox'], band) for l in members):
            continue
        # All overlapping text must be read; two overprinted alternatives are
        # not a single supported source value.
        if any(min(a['bbox'][2], b['bbox'][2])-max(a['bbox'][0], b['bbox'][0]) > 1
               and min(a['bbox'][3], b['bbox'][3])-max(a['bbox'][1], b['bbox'][1]) > 1
               for i, a in enumerate(members) for b in members[i+1:]):
            continue
        models = [l for l in members if MODEL.fullmatch(text(l['text']))]
        metrics = [l for l in members if text(l['text']) in UNITS
                   or MATERIAL.fullmatch(text(l['text'])) or SPIRAL.fullmatch(text(l['text']))]
        if not 1 <= len(models) <= 3 or not metrics:
            continue
        metrics.sort(key=lambda l: l['bbox'][1])
        if (len({text(l['text']) for l in metrics}) != len(metrics)
                or not {'Tension', 'Weight (with LiHD battery)', 'Length / height'} <= {text(l['text']) for l in metrics}
                or text(metrics[-1]['text']) != 'Length / height'):
            continue
        header = [l for l in members if l['bbox'][1] < metrics[0]['bbox'][1]-2]
        column_proof = header_columns(header, models)
        if column_proof is None:
            continue
        columns = column_proof['count']
        consumed = list(header)
        rows = []
        valid = True
        for label in metrics:
            name = text(label['text'])
            peers = [l for l in members if abs(l['bbox'][1]-label['bbox'][1]) < 2 and l != label]
            expected = UNITS.get(name, 'mm')
            unit = [l for l in peers if ''.join(text(l['text']).split()) == ''.join(expected.split())
                    or (expected=='kn' and text(l['text'])=='kN')]
            values = [l for l in peers if VALUE.fullmatch(text(l['text'])) or
                      (name in {'Smallest radius','Smallest radius (L / R)'} and RADIUS.fullmatch(text(l['text'])))]
            # Spiral duct rows omit the repeated mm unit in the source layout.
            if ((len(unit) != 1 and not (SPIRAL.fullmatch(name) and not unit))
                    or not 1 <= len(values) <= columns or len(peers) != len(unit)+len(values)
                    or any(l['bbox'][0] <= label['bbox'][2] for l in peers)):
                valid = False
                break
            consumed += [label] + peers
            rows.append({'label': name, 'unit': expected, 'positions': [l['bbox'] for l in [label]+peers]})
        if not valid or len(consumed) != len(members) or any(l not in consumed for l in members):
            continue
        results.append({'version': VERSION, 'page': page.number+1, 'bbox': band,
                        'rule': 'CLOSED_TECHNICAL_DATA_ONLY', 'scopeEffect': 'RECTANGLE_ONLY_NO_SECTION_RESET',
                        'models': [text(l['text']) for l in models], 'columnProof': column_proof,
                        'lines': members, 'rows': rows})
    return results
