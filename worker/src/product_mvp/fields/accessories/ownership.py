"""Explicit project-authorized domain ownership, re-proven by frozen sources.

An allowlist is permission to fetch, not manufacturer identity. No suffix,
redirect, www alias, or brand-name similarity creates an ownership edge.
"""
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

VERSION = 'ACCESSORY_OWNERSHIP_V1'


class OwnershipBinding(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, populate_by_name=True, strict=True)
    domain: str = Field(pattern=r'^(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$')
    manufacturer: str = Field(min_length=1)
    source_url: str = Field(alias='sourceUrl')
    source_sha256: str = Field(alias='sourceSha256', pattern=r'^[0-9a-f]{64}$')
    locator: str = Field(pattern=r'^table\[[1-9][0-9]*\]/row\[[1-9][0-9]*\]$')

    @field_validator('manufacturer')
    @classmethod
    def exact_name(cls, value):
        if value != value.strip():
            raise ValueError('Manufacturer must be an exact nonblank name')
        return value

    @field_validator('source_url')
    @classmethod
    def https_source(cls, value):
        url = urlsplit(value)
        if url.scheme != 'https' or not url.hostname or url.username or url.password or url.fragment:
            raise ValueError('Ownership source must be an HTTPS document URL')
        return value


def host(url):
    return (urlsplit(url).hostname or '').lower()


def verified_owners(policy, captures):
    """Only called with archive-verified/reparsed captures; fail closed on claims.

Policy entries select assertions, not answers: the same domain, manufacturer,
URL, SHA and row locator must exist in a completely parsed source. All observed
ownership contradictions in that selected corpus invalidate the mapping.
"""
    bindings = (policy or {}).get('manufacturerOwnership', [])
    owners, proofs, issues = {}, [], []
    if not isinstance(bindings, (list, tuple)):
        return {}, [], ['INVALID_MANUFACTURER_OWNERSHIP_CONFIG']
    for raw in bindings:
        try:
            binding = OwnershipBinding.model_validate(raw)
        except (ValueError, TypeError):
            issues.append('INVALID_MANUFACTURER_OWNERSHIP_CONFIG')
            continue
        observations = [(p, f, c) for f, c in captures for p in c.get('ownerships', [])
                        if p.get('domain') == binding.domain]
        matches = [(p, f) for p, f, c in observations
                   if c.get('status') == 'COMPLETE' and p.get('manufacturer') == binding.manufacturer
                   and f['sourceUrl'] == binding.source_url and f['sourceSha256'] == binding.source_sha256
                   and p.get('locator') == binding.locator]
        if any(p.get('manufacturer') != binding.manufacturer for p, _, _ in observations):
            issues.append('MANUFACTURER_OWNERSHIP_CONFLICT')
        if not matches:
            issues.append('MANUFACTURER_OWNERSHIP_UNVERIFIED')
            continue
        if binding.domain in owners and owners[binding.domain] != binding.manufacturer:
            issues.append('MANUFACTURER_OWNERSHIP_CONFLICT')
        owners[binding.domain] = binding.manufacturer
        proofs.append({'rule': VERSION, **binding.model_dump(by_alias=True), 'assertion': matches[0][0]})
    return owners, proofs, sorted(set(issues))


def qualified_owner(url, manufacturer, owners):
    """Explicit manufacturer on source requires independently verified identity.

An unqualified record remains local to its exact host without a mapping.
"""
    if manufacturer:
        return ('manufacturer', manufacturer)
    owner = owners.get(host(url))
    return ('manufacturer', owner) if owner else ('host', host(url))
