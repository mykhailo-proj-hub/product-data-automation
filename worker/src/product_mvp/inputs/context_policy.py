"""Pure approved context narrowing and retained OWN policy verification.

This leaf does not resolve active tasks or read workflow/application receipts.
"""
from urllib.parse import urlsplit

from .context import ProjectContextDocument
from .intake.context_card import AppliedContextCard
from product_mvp.writeback.ownership import digest


class ContextResolutionError(ValueError):
    def __init__(self, code, message='Approved runtime context is unavailable.'):
        super().__init__(message)
        self.code, self.status = code, 503

    def payload(self):
        return {'code': self.code, 'message': str(self)}


def _fail(code):
    raise ContextResolutionError(code)


def _narrow_payload(base, project_id, frozen, card, *, source_policy=None, comment_urls=()):
    """A card selects whole approved records; it cannot create domain grants.

    PROJECT_CONTEXT_V1 has exactly one OFFICIAL record. Matching any card URL
    selects that record with all its domains and flags; no URLs means no source
    narrowing. Optional frozen inputs leave pre-freeze OWN callers independent
    of active-task resolution.
    """
    if card.draft.project_id != project_id or card.to_payload()['manufacturer'] != base.payload.identity.manufacturer:
        _fail('M01_RUNTIME_BASE_CONTEXT_MISMATCH')
    fields = card.draft.fields
    identity = base.payload.identity
    known_brands = (set(identity.brand_mapping) | set(identity.brand_mapping.values())
                    if identity.brand_policy == 'MAPPED' else set())
    if set(fields['brands'].value) - known_brands:
        _fail('M01_RUNTIME_CONTEXT_WIDENING')
    payload = base.payload.model_dump(by_alias=True, mode='json')
    official = next(t for t in payload['sourcePolicy']['tiers'] if t['tier'] == 'OFFICIAL')
    def allowed(host):
        return official['enabled'] and any(host == domain or
            (official['includeSubdomains'] and host.endswith('.' + domain)) for domain in official['domains'])

    urls = [*fields['sourceUrls'].value, *comment_urls]
    if source_policy is not None:
        for host in source_policy.get('officialDomains', ()):
            if not allowed(host.casefold().rstrip('.')):
                _fail('M01_RUNTIME_CONTEXT_WIDENING')
        urls.extend(url for values in source_policy.get('commentUrlsByRow', {}).values() for url in values)
    for value in urls:
        parsed = urlsplit(value)
        host = (parsed.hostname or '').casefold().rstrip('.')
        if (parsed.scheme not in {'http', 'https'} or not host or parsed.username or parsed.password
                or not allowed(host)):
            _fail('M01_RUNTIME_CONTEXT_WIDENING')
    box = fields['boxQtyPermission'].value
    if box == 'FILL' and (not base.payload.box_qty_policy or base.payload.box_qty_policy.mode != 'FILL'):
        _fail('M01_RUNTIME_CONTEXT_WIDENING')
    payload['boxQtyPolicy'] = {'mode': box, 'scopeSource': 'm01-applied:' + frozen['version']}
    payload['projectId'] = project_id
    return payload


def verify_owned_policy(basis, project_id, applied):
    """Reproduce grants solely from retained approved policy, never current files."""
    if (not isinstance(basis, dict) or set(basis) != {'format', 'baseContext', 'registry', 'sha256'}
            or basis['format'] != 'M01_OWNED_POLICY_V1'
            or digest({k: v for k, v in basis.items() if k != 'sha256'}) != basis['sha256']):
        _fail('M01_OWNED_POLICY_INVALID')
    base = ProjectContextDocument.model_validate(basis['baseContext'])
    card = AppliedContextCard.from_payload(applied)
    _narrow_payload(base, project_id, {'version': card.applied_version}, card)
    return base
