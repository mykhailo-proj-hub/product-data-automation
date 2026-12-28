from product_mvp.writeback.receipts import matches

def outcome(cells,grid):
    if all(matches(c,grid[(c['row'],c['columnIndex'])]) for c in cells): return 'APPLIED'
    if all(grid[(c['row'],c['columnIndex'])]==c['before'] for c in cells): return 'NOT_APPLIED'
    return 'UNKNOWN'
