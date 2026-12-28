"""Only matching typed read-back earns receipts."""
from product_mvp.writeback.plan import entered,value_sha256
from product_mvp.writeback.precheck import conflict

def matches(cell,current):
    if value_sha256(entered(current))!=value_sha256(cell['value']): return False
    if 'backgroundColor' in cell:
        color=current.get('userEnteredFormat',{}).get('backgroundColor',{})
        if any(color.get(k,0)!=v for k,v in cell['backgroundColor'].items()): return False
    return True

def verify(cells,grid):
    return [conflict(c,grid[(c['row'],c['columnIndex'])]) for c in cells
            if not matches(c,grid[(c['row'],c['columnIndex'])])]

def receipts(plan,cells):
    return [{'planId':plan['id'],'row':c['row'],'columnIndex':c['columnIndex'],
        'writtenValueSha256':value_sha256(c['value']),
        'finalVersionRef':plan['request']['finalVersionRef']} for c in cells]
