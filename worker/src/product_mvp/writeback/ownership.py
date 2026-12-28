"""Pure W typed-value and cell-identity rules, shared with M01 scope creation."""
from collections import Counter
from copy import deepcopy
from hashlib import sha256
import json
import math
import re
from datetime import datetime


def digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                            separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def value_sha256(value):
    value = deepcopy(value)
    if set(value) == {'numberValue'}:
        value['numberValue'] = float(value['numberValue'])
    return digest(value)


def entered(cell):
    value = cell.get('userEnteredValue', {})
    return deepcopy(value) if isinstance(value, dict) else {'invalid': True}


def part_text(cell):
    value = entered(cell)
    return cell.get('formattedValue', value.get('stringValue', str(value.get('numberValue', ''))))


def full_part_counts(plan):
    first, last, cells = plan.get('headerRow'), plan.get('lastRow'), plan.get('partCells')
    if (type(first) is not int or first < 1 or type(last) is not int or not 0 < last-first <= 100000
            or not isinstance(cells, dict) or set(cells) != {str(row) for row in range(first+1, last+1)}
            or any(not isinstance(cell, dict) for cell in cells.values())):
        return None
    return Counter(part_text(cell) for cell in cells.values())


def unique_frozen_part(plan, part):
    counts = full_part_counts(plan)
    return counts is not None and counts[part] == 1


def literal_part_preimage(plan):
    """Additional strict M01 gate; legacy W's historical classifier is unchanged."""
    for raw in plan.get('partCells', {}).values():
        value = entered(raw)
        if set(value) not in (set(), {'stringValue'}, {'numberValue'}):
            return False
        if ('stringValue' in value and not isinstance(value['stringValue'], str)
                or 'numberValue' in value and (type(value['numberValue']) not in (int, float)
                    or not math.isfinite(value['numberValue']))):
            return False
        effective = raw.get('effectiveValue', {})
        if effective and effective != value:
            return False
        if raw.get('formattedValue') is not None and not isinstance(raw['formattedValue'], str):
            return False
        if not value and (effective or raw.get('formattedValue')):
            return False
    return True


def identity_matches(proof, current, *, strict=False):
    if (not isinstance(proof, dict) or proof.get('part') != current.get('part')
            or proof.get('field') != current.get('field')):
        return False
    if strict:
        keys = ('projectId', 'spreadsheetId', 'sheetId', 'row', 'columnIndex')
        if any(key not in proof or proof[key] != current.get(key) for key in keys):
            return False
        return proof.get('priorPartUnique') is True and current.get('partUnique') is True
    return (proof.get('snapshotRef') == current.get('snapshotRef')
            or proof.get('priorPartUnique') is True and current.get('partUnique') is True)


def same_task_receipt(proof, current):
    """A receipt of this very snapshot names the same cell; row order is proved by the frozen Part column."""
    keys = ('projectId', 'spreadsheetId', 'sheetId', 'row', 'columnIndex', 'part', 'field', 'snapshotRef')
    return (isinstance(proof, dict) and all(key in proof and proof[key] == current[key] for key in keys)
            and isinstance(proof.get('writtenValueSha256'), str) and bool(proof.get('planId')))


def written_value_matches(proof, raw_cell):
    return (isinstance(proof, dict)
            and value_sha256(entered(raw_cell)) == proof.get('writtenValueSha256'))


def validate_receipt_proof(proof):
    """Validate serialized pin shape; stored-row authority stays in the reader."""
    keys = {'projectId', 'spreadsheetId', 'sheetId', 'row', 'columnIndex', 'part', 'field',
        'snapshotRef', 'priorPartUnique', 'writtenValueSha256', 'planId', 'planSha256', 'receipt'}
    receipt_keys = {'receiptId', 'planId', 'row', 'columnIndex', 'writtenValueSha256', 'finalVersionRef', 'verifiedAt', 'sha256'}
    try:
        receipt = proof['receipt']
        when = datetime.fromisoformat(receipt['verifiedAt'])
        ok = (set(proof) == keys and set(receipt) == receipt_keys
            and type(proof['priorPartUnique']) is bool
            and all(isinstance(proof[k], str) and proof[k] for k in ('projectId', 'spreadsheetId', 'part', 'field', 'snapshotRef'))
            and all(isinstance(proof[k], str) and re.fullmatch(r'[0-9a-f]{64}', proof[k])
                for k in ('writtenValueSha256', 'planId', 'planSha256'))
            and type(proof['sheetId']) is int and proof['sheetId'] >= 0
            and all(type(proof[k]) is int and proof[k] > 0 for k in ('row', 'columnIndex'))
            and type(receipt['receiptId']) is int and receipt['receiptId'] > 0
            and when.tzinfo is not None and bool(receipt['finalVersionRef'])
            and all(receipt[k] == proof[k] for k in ('planId', 'row', 'columnIndex', 'writtenValueSha256'))
            and digest({k: v for k, v in receipt.items() if k != 'sha256'}) == receipt['sha256'])
    except (KeyError, TypeError, ValueError, AttributeError):
        ok = False
    if not ok:
        raise ValueError('OWNERSHIP_RECEIPT_BINDING_FAILED')
    return proof
