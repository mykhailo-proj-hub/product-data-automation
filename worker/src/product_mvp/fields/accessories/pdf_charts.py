"""Closed native performance charts: local accounting, never product facts."""
from decimal import Decimal
import re
import fitz
from product_mvp.fields.accessories.pdf_technical import inside, text, NUMBER

VERSION='PDF_PERFORMANCE_CHART_ACCOUNTING_V1'
HEADINGS={'Cutting performance per battery charge':'m','Joining per battery charge':''}
MATERIAL=re.compile(r'\([Ss]teel 400 N\s*/\s*mm[²2]\)')
NUMERIC=re.compile(NUMBER)
THICKNESS=re.compile(NUMBER+r' mm')
CAPACITY=re.compile(NUMBER+r' Ah')


def intersects(a,b):
    # Zero-width grid strokes are still meaningful visual content.
    return a[0]<b[2]+.1 and a[2]>b[0]-.1 and a[1]<b[3]+.1 and a[3]>b[1]-.1


def shapes(page,band,axis,rows):
    drawings=[d for d in page.get_drawings() if intersects(d['rect'],band)]
    bars=[];grid=[]
    for d in drawings:
        if not inside(d['rect'],band) or len(d['items'])!=1:
            return None
        item=d['items'][0]
        if d['type']=='f' and item[0]=='re' and d.get('fill'):
            color=d['fill']
            if (max(color)-min(color)>.1 or min(color)<.2 or max(color)>.95
                    or d.get('fill_opacity',1)<.99):
                return None
            bars.append(d)
        elif d['type']=='s' and item[0]=='l':
            a,b=item[1:3]
            if (abs(a.x-b.x)>.1 or abs(a.y-b.y)<10 or d.get('stroke_opacity',1)<.99
                    or not re.search(r'[1-9]',d.get('dashes') or '')):
                return None
            grid.append(d)
        else:
            return None
    if len(bars)!=2 or not len(axis)<=len(grid)<=25:
        return None
    low=(axis[0]['bbox'][0]+axis[0]['bbox'][2])/2
    # Bar endpoints are approximate illustrations, not numeric measurements.
    # Keep them within the actual first/last tick-label bounds rather than
    # imposing an artificial endpoint at the centre of a printed number.
    if any(d['rect'][0]<axis[0]['bbox'][0]-.5 or d['rect'][2]>axis[-1]['bbox'][2]+.5 for d in drawings):
        return None
    bars.sort(key=lambda d:d['rect'][1])
    if bars[0]['rect'][3]>=bars[1]['rect'][1]:
        return None
    for bar,row in zip(bars,rows):
        if (abs(bar['rect'][0]-low)>3 or bar['rect'].width<=bar['rect'].height
                or not inside(row['capacity']['bbox'],bar['rect'])):
            return None
    if any(g['rect'][1]>bars[0]['rect'][1] or g['rect'][3]<bars[-1]['rect'][3]
           or g['rect'][3]>axis[0]['bbox'][1]+1 for g in grid):
        return None
    return [{'kind':'BAR' if d in bars else 'GRID','bbox':list(d['rect']),
             'seqno':d['seqno'],'fill':list(d['fill']) if d.get('fill') is not None else None,
             'dashes':d.get('dashes')}
            for d in drawings]


def regions(page,lines,tables=()):
    results=[]
    headings=[l for l in lines if text(l['text']) in HEADINGS]
    if len(headings)>16:
        return results
    for heading in headings:
        x=heading['bbox'][0];y=heading['bbox'][1]
        ends=[l for l in lines if text(l['text'])=='Up to approx' and
              x<=l['bbox'][0]<=x+30 and y+40<l['bbox'][1]<y+150]
        if len(ends)!=1:
            continue
        end=ends[0]
        near=[l for l in lines if abs(l['bbox'][1]-end['bbox'][1])<2 and
              end['bbox'][2]<l['bbox'][0]<x+300]
        axis=sorted([l for l in near if NUMERIC.fullmatch(text(l['text']))],key=lambda l:l['bbox'][0])
        units=[l for l in near if text(l['text'])=='m']
        expected=HEADINGS[text(heading['text'])]
        if (not 3<=len(axis)<=11 or len(units)!=(1 if expected else 0)
                or (units and units[0]['bbox'][0]<axis[-1]['bbox'][2])):
            continue
        numbers=[Decimal(text(l['text']).replace(',','.')) for l in axis]
        if numbers[0]!=0 or numbers[1]<=0 or any(b-a!=numbers[1] for a,b in zip(numbers,numbers[1:])):
            continue
        band=[x-.5,y-.5,max(l['bbox'][2] for l in [heading,*axis,*units])+.5,
              max(l['bbox'][3] for l in [end,*axis,*units])+.5]
        members=[l for l in lines if intersects(l['bbox'],band)]
        if len(members)>40 or any(not inside(l['bbox'],band) for l in members):
            continue
        subtitles=[l for l in members if MATERIAL.fullmatch(text(l['text'])) and
                   abs(l['bbox'][0]-x)<3 and heading['bbox'][3]<=l['bbox'][1]<heading['bbox'][3]+20]
        thickness=sorted([l for l in members if THICKNESS.fullmatch(text(l['text']))],key=lambda l:l['bbox'][1])
        capacity=sorted([l for l in members if CAPACITY.fullmatch(text(l['text']))],key=lambda l:l['bbox'][1])
        if len(subtitles)!=1 or len(thickness)!=2 or len(capacity)!=2:
            continue
        consumed=[heading,end,*axis,*units,*subtitles,*thickness,*capacity]
        if len(consumed)!=len(members) or any(l not in consumed for l in members):
            continue
        if any(min(a['bbox'][2],b['bbox'][2])-max(a['bbox'][0],b['bbox'][0])>1 and
               min(a['bbox'][3],b['bbox'][3])-max(a['bbox'][1],b['bbox'][1])>1
               for i,a in enumerate(members) for b in members[i+1:]):
            continue
        rows=[]
        for size,ah in zip(thickness,capacity):
            if (abs(size['bbox'][1]-ah['bbox'][1])>2 or size['bbox'][2]>=axis[0]['bbox'][0]
                    or size['bbox'][1]<=subtitles[0]['bbox'][3] or ah['bbox'][3]>=end['bbox'][1]):
                break
            rows.append({'thickness':size,'capacity':ah})
        if len(rows)!=2 or thickness[1]['bbox'][1]-thickness[0]['bbox'][3]<2:
            continue
        visual=shapes(page,band,axis,rows)
        if not visual:
            continue
        if any(b['type']==1 and intersects(b['bbox'],band) for b in page.get_text('dict')['blocks']):
            continue
        # A detected table crossing the boundary is not silently trimmed.
        if any(intersects(t.bbox,band) and not inside(t.bbox,band) for t in tables):
            continue
        results.append({'version':VERSION,'page':page.number+1,'bbox':band,
            'rule':'CLOSED_PERFORMANCE_CHART_ONLY','scopeEffect':'RECTANGLE_ONLY_NO_SECTION_RESET',
            'lines':members,'axis':axis,'rows':rows,'visualProof':visual})
    return results
