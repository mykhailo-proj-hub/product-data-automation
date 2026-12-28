"""Closed regional order rows prove named-market choices, never global neutrality."""
from product_mvp.fields.accessories.order_catalog import VERSION as CATALOG_VERSION

VERSION = 'CLOSED_ORDER_MARKET_RESOLUTION_V1'
LABELS = {'US': 'US', 'UK': 'GB'}


def resolve_order_market(record, proofs):
    """Called only with archive-reverified independent exact candidate identities.

    Returns a derived proof/status. No raw record or manufacturer assertion is
    overwritten, and incomplete/mixed regional evidence stays unresolved.
    """
    label = LABELS.get(record.get('baseMarket'))
    result = {'rule':VERSION, 'requestedLabel':label, 'status':'UNRESOLVED',
              'parents':proofs, 'rows':[]}
    if not label or not proofs:
        return result
    states = set()
    for identity in proofs:
        catalog = identity.get('orderCatalog') or {}
        row = catalog.get('regionRow') or {}
        columns = row.get('columns', [])
        if (catalog.get('version') != CATALOG_VERSION or row.get('rule') != 'CLOSED_NAMED_ORDER_ROW_V1'
                or row.get('scope') != 'ORDER_CHOICE_FOR_NAMED_MARKETS'
                or row.get('productName') != identity.get('productName')
                or row.get('section') != catalog.get('section')
                or sorted(c.get('marketLabel', '') for c in columns) != ['DE / CH', 'GB', 'US']
                or len(row.get('headerPositions', [])) != 5
                or any(not c.get('position') or c.get('state') not in {'ORDER_NUMBER','NOT_OFFERED'}
                       or (c['state'] == 'ORDER_NUMBER') != bool(c.get('partNumber')) for c in columns)):
            return result
        own_labels = {c['marketLabel'] for c in columns if c.get('partNumber') == record['candidate']}
        if not own_labels or not set(catalog.get('marketLabels', [])) <= own_labels:
            return result
        selected = next(c for c in columns if c['marketLabel'] == label)
        state = 'APPLICABLE' if selected.get('partNumber') == record['candidate'] else 'OUTSIDE_NAMED_MARKET'
        states.add(state)
        result['rows'].append({'sourceUrl':identity['sourceUrl'], 'sourceSha256':identity['sourceSha256'],
            'regionRow':row, 'requestedColumn':selected, 'status':state})
    if len({p['productName'] for p in proofs}) != 1:
        return result
    result['status'] = next(iter(states)) if len(states) == 1 else 'CONFLICT'
    raw_market = record.get('candidateMarket', '')
    if result['status'] == 'OUTSIDE_NAMED_MARKET':
        if (raw_market == record['baseMarket'] or raw_market.casefold() in {'neutral','all markets'}
                or record.get('marketScope') == 'NEUTRAL'):
            result['status'] = 'CONFLICT'
        elif raw_market and raw_market not in {'US','UK','EU','CA','AU'}:
            result['status'] = 'UNRESOLVED'  # Explicit unknown is not silently replaced.
    return result
