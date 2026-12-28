"""Exact M01 row-operation access shared by review, export and writeback."""
from copy import deepcopy
import re
from product_mvp.writeback.ownership import digest


def validate_scope(scope):
    if (not isinstance(scope, dict) or scope.get('format') != 'M01_CELL_SCOPE_V1'
            or digest({k: v for k, v in scope.items() if k != 'sha256'}) != scope.get('sha256')
            or not isinstance(scope.get('goals'), list)):
        raise ValueError('M01_CELL_SCOPE_INVALID')
    seen = set()
    for goal in scope['goals']:
        if (goal.get('operation') not in {'FILL_EMPTY', 'UPDATE_OWN_UNCHANGED'}
                or type(goal.get('columnIndex')) is not int or goal['columnIndex'] < 1
                or not isinstance(goal.get('field'), str) or goal['columnIndex'] in seen
                or goal.get('role') not in {'REQUIRED', 'OPTIONAL'}
                or set(goal) != ({'field', 'columnIndex', 'role', 'operation', 'ownedProofSha256'}
                    if goal['operation'] == 'UPDATE_OWN_UNCHANGED' else {'field', 'columnIndex', 'role', 'operation'})):
            raise ValueError('M01_CELL_SCOPE_INVALID')
        if goal['operation'] == 'UPDATE_OWN_UNCHANGED' and (not isinstance(goal['ownedProofSha256'], str)
                or not re.fullmatch(r'[0-9a-f]{64}', goal['ownedProofSha256'])
                or not isinstance(scope.get('ownedScopeSha256'), str)
                or not re.fullmatch(r'[0-9a-f]{64}', scope['ownedScopeSha256'])):
            raise ValueError('M01_CELL_SCOPE_INVALID')
        seen.add(goal['columnIndex'])
    return scope


def scope_for_row(schema, frozen):
    if 'm01' not in schema:
        return None
    owner = schema['m01']
    if 'cellScopeFormat' not in owner and 'ownedCellScope' not in owner:
        return None  # historical tasks retain their original report/proposal hashes
    if owner.get('cellScopeFormat') != 'M01_CELL_SCOPE_V1':
        raise ValueError('M01_CELL_SCOPE_INVALID')
    bindings = owner['columnPolicy']['bindings']
    for goal in frozen['allowedOperationGoals']:
        column = bindings[goal['columnIndex'] - 1]
        if any(goal[k] != column[v] for k, v in
               (('field', 'canonicalField'), ('role', 'effectiveRole'), ('columnIndex', 'columnIndex'))):
            raise ValueError('M01_CELL_SCOPE_BINDING_FAILED')
    value = {'format': 'M01_CELL_SCOPE_V1', 'preparedTaskRef': owner['preparedTaskRef'],
        'rowId': frozen['rowId'], 'sourceRow': frozen['sourceRow'], 'partText': frozen['partText'],
        'source': frozen['source'], 'inputCellsSha256': digest(frozen['cellRefs']),
        'goals': deepcopy(frozen['allowedOperationGoals']),
        'ownedScopeSha256': owner.get('ownedCellScope', {}).get('sha256')}
    return validate_scope({**value, 'sha256': digest(value)})


def allows(scope, name, column=None):
    if scope is None:
        return True  # explicit legacy/non-M01 path
    validate_scope(scope)
    return any(g['field'] == name and (column is None or g['columnIndex'] == column) for g in scope['goals'])


def row_scope(row):
    return validate_scope(row['m01CellScope']) if 'm01CellScope' in row else None
