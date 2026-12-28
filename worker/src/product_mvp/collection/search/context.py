"""Deny-only passport target check against existing verified frozen context."""
from copy import deepcopy
from urllib.parse import urlsplit
from product_mvp.inputs.context_resolver import resolve_project_context, ContextResolutionError
from ..contracts import digest, fail
from ..discovery import new_product_discovery, transition_product_discovery
from .seeding import unavailable
from .examination import reason


def approved_domains(connection, settings, project_id, request):
    try:
        context = resolve_project_context(connection, settings, project_id,
            prepared_task_id=request['preparedTaskRef']['taskId'])
    except ContextResolutionError as error:
        fail(error.code, 'Verified approved target context is unavailable.', 503)
    return {domain for tier in context.payload.source_policy.tiers
        if tier.tier.value == 'OFFICIAL' and tier.enabled for domain in tier.domains}


def narrow_seed(request, plan, domains):
    denied = {rid for work in plan['work'] if work.get('locator', {}).get('kind') == 'PASSPORT_ROUTE'
        and urlsplit(work['origin']).hostname not in domains for rid in work['rowIds']}
    if not denied: return plan
    result = deepcopy(plan); kept = []
    for work in result['work']:
        members = [rid for rid in work['rowIds'] if rid not in denied]
        if not members: continue
        work['rowIds'] = members
        if work['rowId'] not in members: work['rowId'] = members[0]
        kept.append(work)
    for rid in sorted(denied):
        kept.append(unavailable(rid, 'TARGET_DOMAIN_NOT_APPROVED'))
        state = new_product_discovery(has_comment=False)
        state = transition_product_discovery(state, 'CATALOG', status='FAILED', reason=reason('TARGET_DOMAIN_NOT_APPROVED'))
        result['productDiscovery'][rid] = state
        result['usageByRow'][rid] = {key:0 for key in result['usageByRow'][rid]}
        result['chargedKeysByRow'][rid] = []
    result['work'] = kept
    result.pop('compatibilityDigest', None); result['compatibilityDigest'] = digest(result)
    return result
