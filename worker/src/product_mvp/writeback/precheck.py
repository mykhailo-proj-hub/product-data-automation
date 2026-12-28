"""Bounded grid read and optimistic precheck; never writes."""
from copy import deepcopy
from collections import Counter
from product_mvp.writeback.plan import entered,empty,value_sha256,PlanError,blank_preimage
from product_mvp.integrations.google.writeback_transport import grid_get_url
from product_mvp.writeback.ownership import written_value_matches

STALE_OWN_VALUE = 'OWN_VALUE_REMOVED_FROM_FINAL'

def column_name(number):
    text = ''
    while number:
        number,rem = divmod(number-1,26)
        text = chr(65+rem)+text
    return text

def source_conflict_groups(plan):
    groups = plan.get('sourceConflictGroups', [])
    if not isinstance(groups, list):
        raise PlanError('SOURCE_CONFLICT_COMMENT_GROUP_REQUIRED')
    result = []
    rows = set()
    pending = {(cell['row'], cell['columnIndex']): cell for cell in plan['cells']}
    for group in groups:
        if (not isinstance(group, dict) or set(group) != {'row', 'columns', 'satisfied'}
                or type(group['row']) is not int or group['row'] in rows
                or not plan['headerRow'] < group['row'] <= plan['lastRow']
                or not isinstance(group['columns'], list)
                or any(type(column) is not int or not 1 <= column <= len(plan['headers'])
                       for column in group['columns'])
                or group['columns'] != sorted(set(group['columns']))
                or not isinstance(group['satisfied'], list)):
            raise PlanError('SOURCE_CONFLICT_COMMENT_GROUP_REQUIRED')
        columns = group['columns']
        if (not 2 <= len(columns) <= 3
                or any(cell['column'] not in {'Description', 'Specification', 'Comment'}
                       for position, cell in pending.items()
                       if position[0] == group['row'] and position[1] in columns)):
            raise PlanError('SOURCE_CONFLICT_COMMENT_GROUP_REQUIRED')
        satisfied = {}
        for item in group['satisfied']:
            if (not isinstance(item, dict) or set(item) != {'columnIndex', 'value'}
                    or type(item['columnIndex']) is not int
                    or item['columnIndex'] not in columns or item['columnIndex'] in satisfied
                    or not isinstance(item['value'], dict) or set(item['value']) != {'stringValue'}
                    or not isinstance(item['value']['stringValue'], str)
                    or (group['row'], item['columnIndex']) in pending):
                raise PlanError('SOURCE_CONFLICT_COMMENT_GROUP_REQUIRED')
            satisfied[item['columnIndex']] = item['value']
        positions = {(group['row'], column) for column in columns}
        if positions != ({position for position in pending if position in positions}
                          | {(group['row'], column) for column in satisfied}):
            raise PlanError('SOURCE_CONFLICT_COMMENT_GROUP_REQUIRED')
        rows.add(group['row'])
        result.append((group['row'], columns, satisfied))
    return result


def coordinates(plan):
    return sorted({(plan['headerRow'],i) for i in range(1,len(plan['headers'])+1)} |
        {(row,plan['partColumn']) for row in range(plan['headerRow']+1,plan['lastRow']+1)} |
        {(c['row'],c['columnIndex']) for c in plan['cells']} |
        {(c['sourceRow'], c['columnIndex']) for c in plan.get('unconfirmedCells', [])} |
        {(c['row'], c['columnIndex']) for c in plan.get('staleOwnCells', [])} |
        {(row, column) for row, columns, _ in source_conflict_groups(plan) for column in columns})

GRID_FIELDS = ('spreadsheetId,sheets(properties(sheetId,title),data(startRow,startColumn,'
    'rowData(values(userEnteredValue,effectiveValue,formattedValue,userEnteredFormat(backgroundColor),textFormatRuns))))')


def read_ranges(plan, max_grid_read_cells=50000):
    """Coalesce only truly adjacent target rows with identical column spans."""
    title = "'"+plan['sheetTitle'].replace("'","''")+"'"
    regions = [(plan['headerRow'],1,plan['headerRow'],len(plan['headers'])),
               (plan['headerRow']+1,plan['partColumn'],plan['lastRow'],plan['partColumn'])]
    rows = {}
    for cell in [*plan['cells'], *plan.get('staleOwnCells', [])]:
        rows.setdefault(cell['row'], []).append(cell['columnIndex'])
    for cell in plan.get('unconfirmedCells', []):
        rows.setdefault(cell['sourceRow'], []).append(cell['columnIndex'])
    for row, columns, _ in source_conflict_groups(plan):
        rows.setdefault(row, []).extend(columns)
    target_regions = []
    for row, cols in sorted(rows.items()):
        first, last = min(cols), max(cols)
        previous = target_regions[-1] if target_regions else None
        if previous and previous[2] == row-1 and (previous[1], previous[3]) == (first, last):
            target_regions[-1] = previous[0], first, row, last
        else:
            target_regions.append((row, first, row, last))
    regions.extend(target_regions)
    if sum((r2-r1+1)*(c2-c1+1) for r1,c1,r2,c2 in regions) > max_grid_read_cells:
        raise PlanError('WRITEBACK_READ_CELL_LIMIT')
    return regions, [f'{title}!{column_name(c1)}{r1}:{column_name(c2)}{r2}' for r1,c1,r2,c2 in regions]


def read_grid(sheets,plan):
    coords = coordinates(plan)
    regions, ranges = read_ranges(plan, getattr(sheets, 'max_grid_read_cells', 50000))
    fields = GRID_FIELDS
    if plan.get('unconfirmedCells'):
        fields = fields.replace('userEnteredFormat(backgroundColor)',
            'userEnteredFormat(backgroundColor,numberFormat),effectiveFormat(numberFormat)').replace(
            'textFormatRuns', 'textFormatRuns,note,hyperlink,dataValidation')
    if len(grid_get_url(plan['request']['spreadsheetId'], ranges, True, fields)) >= 8000:
        raise PlanError('WRITEBACK_READ_REQUEST_TOO_LARGE')
    payload = sheets.get(spreadsheetId=plan['request']['spreadsheetId'],ranges=ranges,
                         includeGridData=True,fields=fields)
    if payload.get('spreadsheetId') != plan['request']['spreadsheetId']: raise ValueError('READ_TARGET_MISMATCH')
    selected = [s for s in payload.get('sheets',[]) if s.get('properties',{}).get('sheetId')==plan['request']['sheetId']
                and s.get('properties',{}).get('title')==plan['sheetTitle']]
    if len(selected)!=1: raise ValueError('READ_SHEET_MISSING')
    blocks = selected[0].get('data',[])
    anchors = Counter((r,c) for r,c,_,_ in regions)
    if Counter((b.get('startRow',0)+1,b.get('startColumn',0)+1) for b in blocks) != anchors:
        raise ValueError('INCOMPLETE_GRID_READ')
    # Google omits trailing empty rows/cells. An anchored GridData block proves
    # the range was read; a missing block never proves an empty cell.
    grid = {coordinate: {} for coordinate in coords}
    for block in blocks:
        row,col = block.get('startRow',0)+1,block.get('startColumn',0)+1
        for offset, row_data in enumerate(block.get('rowData', [])):
            for index, cell in enumerate(row_data.get('values', [])):
                coordinate = row+offset, col+index
                if coordinate in grid: grid[coordinate] = deepcopy(cell)
    return grid

def structure_matches(plan,grid):
    # Shared by the first precheck, retry, reconciliation and post-write read.
    for cell in plan.get('unconfirmedCells', []):
        current = grid.get((cell['sourceRow'], cell['columnIndex']))
        if blank_preimage(current) != cell['inputSha256']:
            return False
    for index, name in enumerate(plan['headers'], 1):
        allowed = ({'stringValue': name}, {}) if name == '' else ({'stringValue': name},)
        if entered(grid[(plan['headerRow'], index)]) not in allowed: return False
    if set(plan.get('partCells', {})) != {str(row) for row in range(plan['headerRow']+1, plan['lastRow']+1)}:
        return False
    for row,captured in plan['partCells'].items():
        cell = grid[(int(row),plan['partColumn'])]
        if 'mutationScope' in plan and any(cell.get(key, {}) != captured.get(key, {})
                for key in ('userEnteredValue', 'effectiveValue')):
            return False
        value = entered(cell)
        # Display formatting cannot prove that the original typed identifier
        # survived. Old plans without a captured preimage fail closed too.
        if not isinstance(captured, dict) or value != entered(captured):
            return False
        if 'formulaValue' in value: return False
        def displayed(raw):
            typed = entered(raw)
            return raw.get('formattedValue',typed.get('stringValue',str(typed.get('numberValue',''))))
        if displayed(cell) != displayed(captured): return False
    return True

def conflict(cell,current):
    return {'row':cell['row'],'column':cell['column'],'current':entered(current),'planned':cell['value']}

def check(plan,grid):
    if not structure_matches(plan,grid):
        return {'blocked':'BLOCKED_STRUCTURE','cells':[],'conflicts':[],'changedAfterWrite':[]}
    accepted,conflicts,changed = [],[],[]
    conflict_groups = source_conflict_groups(plan)
    grouped_positions = {(row, column) for row, columns, _ in conflict_groups for column in columns}
    satisfied_positions = set()
    for row, _, satisfied in conflict_groups:
        for column, expected in satisfied.items():
            if entered(grid[(row, column)]) == expected:
                satisfied_positions.add((row, column))
            else:
                conflicts.append({'row': row, 'column': plan['headers'][column - 1],
                                  'current': entered(grid[(row, column)]), 'planned': expected,
                                  'code': 'SOURCE_CONFLICT_COMMENT_GROUP_CONFLICT'})
    for cell in plan.get('staleOwnCells', []):
        current = grid[(cell['row'], cell['columnIndex'])]
        if written_value_matches(cell, current):
            conflicts.append({'row': cell['row'], 'column': cell['column'], 'current': entered(current),
                              'planned': {}, 'code': STALE_OWN_VALUE})
    for cell in plan['cells']:
        current = grid[(cell['row'],cell['columnIndex'])]
        own = cell['expected'].startswith('OWN:')
        if cell.get('scopeAction', 'WRITE') not in {'WRITE', 'DIAGNOSTIC_ONLY'}:
            raise PlanError('M01_WRITE_SCOPE_INVALID')
        # A new command may reuse the frozen pre-append snapshot after a
        # verified write. Exact typed equality needs neither another append
        # nor another write/receipt. Explicit Weight formatting still matters.
        color = current.get('userEnteredFormat', {}).get('backgroundColor', {})
        format_matches = ('backgroundColor' not in cell or
            all(color.get(key, 0) == value for key, value in cell['backgroundColor'].items()))
        if (cell.get('scopeAction', 'WRITE') == 'WRITE'
                and (own or 'appendBase' in cell or (cell['row'], cell['columnIndex']) in grouped_positions)
                and entered(current) == cell['value'] and format_matches):
            satisfied_positions.add((cell['row'], cell['columnIndex']))
            continue
        if 'appendBase' in cell: allowed = current==cell['appendBase']
        elif own: allowed = written_value_matches({'writtenValueSha256': cell['expected'][4:]}, current)
        else: allowed = cell['snapshotEmpty'] and empty(current)
        if allowed and cell.get('scopeAction', 'WRITE') == 'WRITE':
            accepted.append({**cell,'before':deepcopy(current)})
        elif not allowed:
            detail = conflict(cell,current)
            conflicts.append(detail)
            if own: changed.append(detail)
    if plan.get('specificationCommentPairs'):
        by_position = {(cell['row'], cell['columnIndex']): cell for cell in plan['cells']}
        accepted_positions = {(cell['row'], cell['columnIndex']) for cell in accepted}
        excluded = set()
        for row, specification, comment in plan['specificationCommentPairs']:
            positions = {(row, specification), (row, comment)}
            if not positions <= by_position.keys():
                raise PlanError('SPECIFICATION_COMMENT_PAIR_REQUIRED')
            pending = positions & accepted_positions
            if len(pending) != 1:
                continue
            excluded.update(pending)
            for position in pending:
                conflicts.append({**conflict(by_position[position], grid[position]),
                                  'code': 'SPECIFICATION_COMMENT_PAIR_CONFLICT'})
        accepted = [cell for cell in accepted if (cell['row'], cell['columnIndex']) not in excluded]
    by_position = {(cell['row'], cell['columnIndex']): cell for cell in plan['cells']}
    accepted_positions = {(cell['row'], cell['columnIndex']) for cell in accepted}
    excluded = set()
    for row, columns, _ in conflict_groups:
        positions = {(row, column) for column in columns}
        pending = positions & accepted_positions
        partly_written = bool(pending and positions & by_position.keys() & satisfied_positions)
        if positions <= accepted_positions | satisfied_positions and not partly_written:
            continue
        excluded.update(pending)
        for position in sorted(pending):
            conflicts.append({**conflict(by_position[position], grid[position]),
                              'code': 'SOURCE_CONFLICT_COMMENT_GROUP_CONFLICT'})
    accepted = [cell for cell in accepted if (cell['row'], cell['columnIndex']) not in excluded]
    return {'blocked':None,'cells':accepted,'conflicts':conflicts,'changedAfterWrite':changed}
