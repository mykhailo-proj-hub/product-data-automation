"""Pure immutable row/capture binding checks shared by runtime and resolver."""
from product_mvp.fields.box_qty import digest

def _field_key(field):
    # DB display metadata may differ; never deduplicate different source claims.
    return digest({k: field.get(k) for k in ('name', 'value', 'sourceUrl', 'sourceSha256', 'method', 'claimStatus', 'claimScope')})



def _row_binding(row):
    return {'rowId': row.get('rowId'), 'partNumber': row.get('partNumber'),
            'sourceSha256': row.get('sourceSha256'), 'inputAccessories': row.get('inputAccessories'),
            'fields': [f for f in row.get('fields', []) if f.get('name') == 'Accessories']}



def current_collection_gate(row):
    if 'accessoriesCollection' not in row:
        return True  # Pre-collector immutable runs retain their original gates.
    gate = row.get('accessoriesCollectionGate') or {}
    return (gate.get('eligible') is True and gate.get('captureSha256') == digest(row['accessoriesCollection'])
            and gate.get('rowSha256') == digest(_row_binding(row)))
