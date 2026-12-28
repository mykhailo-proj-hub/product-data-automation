"""Canonical protected input body, rebuilt only from verified frozen M01 input."""
from copy import deepcopy

from .discovery_store import product_seed_plan


def build_private_inputs(request, source_policy, *, search_passports=None, search_profile_ref=None, catalog_feeds=None):
    # product_seed_plan derives ordered seed URLs from frozen row membership,
    # comments and approved source policy; no stored private field is trusted.
    from .catalog import snapshot
    from .profiles import VERIFIED_CATALOG_FEED
    from .catalog import validate_snapshot
    feeds = (snapshot(source_policy.get('officialDomains', []), VERIFIED_CATALOG_FEED)
        if catalog_feeds is None else validate_snapshot(catalog_feeds))
    from .search.installation import snapshot as search_snapshot
    passports = search_snapshot(source_policy.get('officialDomains', [])) if search_passports is None else search_passports
    _, seed_urls = product_seed_plan(request, source_policy, catalog_feeds=feeds, search_passports=passports)
    return {**({'searchPassports': passports} if passports else {}),
        **({'searchPassportProfileRef': deepcopy(search_profile_ref)} if search_profile_ref is not None else {}),
        'format': 'M02_PRIVATE_INPUTS_V1', 'seedUrls': seed_urls,
        'sourcePolicy': deepcopy(source_policy), 'catalogFeeds': feeds,
        'inputBindings': deepcopy(request['inputBindings']),
        'rows': {row['rowId']: {key: deepcopy(row[key])
            for key in ('cellRefs', 'protectedValues')} for row in request['rows']}}
