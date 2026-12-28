"""Comparison-only image variants; exact transport and evidence identities stay literal.

No URL key, caller flag, or self hash supplies row/source/access authority.
Callers must run owner and row fences before grouping and validate bytes afterwards.
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit, parse_qsl
from .contracts import digest, fail

VERSION = 'IMAGE_URL_VARIANT_V1'
PROPOSAL_VERSION = 'IMAGE_ALIAS_PROPOSAL_V2'
CORRESPONDENCE = 'BRIDGE_MEDIA_CANDIDATES_V2'
CONTROLS = frozenset(('width', 'height', 'w', 'h', 'size', 'crop', 'format'))
_UNRESERVED = frozenset('ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~')
_ESCAPE = re.compile(r'%([0-9a-fA-F]{2})')


def comparison_path(path):
    return _ESCAPE.sub(lambda m: chr(int(m[1], 16)) if chr(int(m[1], 16)) in _UNRESERVED
                       else '%' + m[1].upper(), path)


def image_key(url):
    """Same host/explicit port, no scheme, no sorting or reserved-byte decoding."""
    p = urlsplit(url)
    if p.scheme.lower() not in ('http', 'https') or not p.hostname or p.username or p.password:
        raise ValueError('INVALID_IMAGE_ALIAS_URL')
    # Parse raw pairs to preserve unknown encodings, duplicates, blank pairs and
    # the distinction between a bare flag and flag=. Only literal closed names drop.
    pairs = tuple(pair for pair in p.query.split('&') if pair.partition('=')[0] not in CONTROLS) if p.query else ()
    return (p.hostname.lower(), p.port, comparison_path(p.path), pairs)


def key_sha256(url):
    return digest({'version': VERSION, 'key': image_key(url)})


def proposal_id(legacy, row_id):
    return digest({'legacyProposalId': legacy, 'rowId': row_id, 'mediaAliasPolicyVersion': VERSION})


def charge_key(request, url, partition=None):
    return digest({'requestFingerprint': request['fingerprint'], 'materialClass': 'IMAGE',
        'mediaAliasPolicyVersion': VERSION, 'comparisonKeySha256': key_sha256(url),
        'sha256Partition': partition})


def preference(item):
    """Caller marks terminal captures only after validating their actual closure."""
    url = item['url']; p = urlsplit(url)
    widths = [int(v) for k, v in parse_qsl(p.query, keep_blank_values=True)
              if k in ('width', 'w') and v.isascii() and v.isdigit() and int(v) > 0]
    bound = 0 if item.get('validTerminal') else 1 if item.get('workId') else 2
    if bound < 2:
        return (bound, item.get('admissionRevision',2**63), item.get('workId',''),
                item.get('captureId',''), url, item.get('ordinal',0))
    return (bound, 0 if p.scheme.lower()=='https' else 1, -max(widths,default=0),
            url, '', item.get('ordinal',0))



def groups(items, *, preferred=None):
    """Partition known conflicts; unknown bytes cannot pick one conflict branch.

    Items are already owner/row eligible. Equal validated SHA is optional proof,
    never a claim that unknown URL aliases contain identical bytes.
    """
    items = list(items)
    refused = {x.get('workId',x['url']) for x in items if x.get('specificRefusal')}
    refused_urls = {x['url']:x.get('workId',x['url']) for x in items if x.get('specificRefusal')}
    literal_sha = {}
    for item in items:
        if item.get('verifiedSha256'):
            literal_sha.setdefault(item['url'], set()).add(item['verifiedSha256'])
    by_key = {}
    for item in items:
        known_literal = literal_sha.get(item['url'], set())
        if len(known_literal) == 1 and not item.get('verifiedSha256'):
            item = {**item, 'verifiedSha256': next(iter(known_literal))}
        refusal = item.get('workId') if item.get('workId') in refused else refused_urls.get(item['url'])
        key = (image_key(item['url']), refusal)
        by_key.setdefault(key, []).append(item)
    result = []
    for values in by_key.values():
        known = {x['verifiedSha256'] for x in values if x.get('verifiedSha256')}
        partitions = {}
        for value in values:
            # With conflicting known bytes each unknown literal remains distinct.
            part = value.get('verifiedSha256') if len(known) > 1 else None
            if len(known) > 1 and part is None:
                part = 'UNKNOWN:' + digest(value['url'])
            partitions.setdefault(part, []).append(value)
        for partition, members in partitions.items():
            # Preserve an immutable admitted representative. For a new group,
            # a usable exact address precedes an ungranted alias of that address.
            representative = min(members, key=preference if preferred is None else lambda x: (
                bool(not x.get('workId') and not preferred(x['url'])), preference(x)))
            result.append((representative, members, partition))
    return sorted(result, key=lambda g: preference(g[0]))


def validate_versions(value):
    for field, expected in (('mediaAliasPolicyVersion', VERSION), ('mediaAliasProposalVersion', PROPOSAL_VERSION)):
        if field in value and value[field] != expected:
            fail('UNKNOWN_MEDIA_ALIAS_POLICY', 'Unknown media alias version.')


def validate_proposal(proposal, row_id):
    """Dual-read exact old identity and explicit row-qualified IMAGE identity."""
    validate_versions(proposal)
    legacy = digest({'parentRef': proposal['parentRef'], 'extractionRef': proposal['extractionRef'],
        'locator': proposal['locator'], 'kind': proposal['materialClass'],
        'exactSha256': proposal['addressRef']['exactSha256']})
    if 'mediaAliasPolicyVersion' not in proposal:
        return proposal.get('proposalId') == legacy
    return (proposal.get('mediaAliasProposalVersion') == PROPOSAL_VERSION
        and proposal.get('materialClass') == 'IMAGE' and proposal.get('rowIds') == [row_id]
        and proposal.get('legacyProposalId') == legacy
        and proposal.get('proposalId') == proposal_id(legacy, row_id))


def seal_entry(entry):
    entry = dict(entry)
    entry['entryId'] = digest({'sourceRef': entry['sourceRef'], 'sourceOrdinal': entry['sourceOrdinal'],
        'locatorSha256': entry['locatorSha256'], 'discoveryAddressSha256': entry['discoveryAddressSha256']})
    entry['entrySha256'] = digest(entry)
    return entry


def inventory_summary(entries):
    counts = {k: sum(e.get('disposition') == k for e in entries) for k in ('CAPTURED','REFUSED','SKIPPED','ALIAS_OF')}
    return {'observedCandidateCount': len(entries),
        'literalCandidateCount': len({(e.get('kind'),e.get('discoveryAddressSha256')) for e in entries}), 'representativeCount': len(entries)-counts['ALIAS_OF'],
        'aliasCount': counts['ALIAS_OF'], 'candidateCount': counts['CAPTURED']+counts['REFUSED'],
        'capturedCount': counts['CAPTURED'], 'invalidCount': counts['REFUSED'], 'skippedCount': counts['SKIPPED']}


def validate_inventory(payload, *, expected_sources, independent, assets, row_id, source_ref):
    """Independently bind every V2 entry to retained source and actual work refs.

    expected_sources are freshly rederived from the selected retained extraction;
    independent is the existing current-access/terminal/settlement closure.
    """
    if (payload.get('format') != CORRESPONDENCE or payload.get('mediaAliasPolicyVersion') != VERSION
            or payload.get('sourceRef') != source_ref or payload.get('rowId') != row_id
            or digest({k:v for k,v in payload.items() if k != 'sha256'}) != payload.get('sha256')):
        return None
    if set(payload) != {'format','mediaAliasPolicyVersion','rowId','sourceRef','entries','counts','bridgeMediaBindingSha256','sha256'}: return None
    entries = payload.get('entries')
    if not isinstance(entries, list) or len(entries) != len(expected_sources): return None
    sources = {(s['sourceOrdinal'], s['locatorSha256'], digest(s['url'])): s for s in expected_sources}
    if len(sources) != len(expected_sources): return None
    seen, seen_sources, remaining = {}, set(), list(assets)
    import hashlib
    for entry in entries:
        if not isinstance(entry, dict) or set(entry)-{'sourceOrdinal','locatorSha256','sourceRef','kind',
            'discoveryAddressSha256','httpAddressSha256','workId','captureId','captureSha256','workAddressSha256',
            'proposalRef','disposition','reasonCode','assetSha256','assetSourceAddressSha256','entryId','entrySha256',
            'aliasRelation','aliasKeyVersion','aliasOf','verifiedBytesWorkRef'}: return None
        body = {k:v for k,v in entry.items() if k != 'entrySha256'}
        if digest(body) != entry.get('entrySha256'): return None
        identity = (entry.get('sourceOrdinal'), entry.get('locatorSha256'), entry.get('discoveryAddressSha256'))
        source = sources.get(identity)
        if (source is None or identity in seen_sources or entry.get('kind') != source['kind']
                or entry.get('sourceRef') != source_ref
                or entry.get('entryId') != seal_entry({k:v for k,v in body.items() if k != 'entryId'})['entryId']
                or entry.get('httpAddressSha256') != hashlib.sha256(source['url'].encode()).hexdigest()): return None
        seen_sources.add(identity)
        disp = entry.get('disposition')
        if disp == 'ALIAS_OF':
            ref = entry.get('aliasOf', {})
            target = seen.get(ref.get('entryId'))
            if (not target or target.get('disposition') == 'ALIAS_OF' or ref.get('entrySha256') != target['entrySha256']
                    or entry.get('aliasKeyVersion') != VERSION or entry.get('kind') != target['kind']
                    or any(entry.get(k) != target.get(k) for k in ('workId','captureId','captureSha256'))): return None
            target_source = sources[(target['sourceOrdinal'], target['locatorSha256'], target['discoveryAddressSha256'])]
            if entry.get('aliasRelation') == 'URL_VARIANT':
                if entry['kind'] != 'IMAGE' or image_key(source['url']) != image_key(target_source['url']): return None
                # Actual verified captures with different bytes cannot collapse.
                literal = [v for v in independent.values() if v.get('discoveryAddressSha256') == identity[2]]
                actual = independent.get(target.get('workId'), {})
                conflicts = {v['verifiedSha256'] for v in independent.values()
                    if v.get('comparisonKeySha256')==key_sha256(source['url']) and v.get('verifiedSha256')}
                if len(conflicts)>1 and not literal: return None
                if any(v.get('verifiedSha256') and actual.get('verifiedSha256')
                       and v['verifiedSha256'] != actual['verifiedSha256'] for v in literal): return None
            elif entry.get('aliasRelation') == 'VERIFIED_BYTES':
                if (entry.get('assetSha256') != target.get('assetSha256') or not entry.get('assetSha256')
                        or entry['kind'] != target['kind']): return None
                matches = [v for v in independent.values() if v.get('discoveryAddressSha256') == identity[2]
                           and v.get('outcome') == 'ACQUIRED' and v.get('verifiedSha256') == entry['assetSha256']]
                if not matches: return None
                own = entry.get('verifiedBytesWorkRef', {})
                if not any(own.get('workId') == wid and all(own.get(k) == value.get(k) for k in ('captureId','captureSha256'))
                    for wid,value in independent.items() if value in matches): return None
            else: return None
        elif disp == 'CAPTURED':
            matches = [a for a in remaining if a.get('validationStatus') == 'VALID'
                and a.get('sha256') == entry.get('assetSha256') and digest(a.get('sourceUrl')) == entry.get('assetSourceAddressSha256')
                and (a.get('mimeType','').startswith('image/') if entry['kind']=='IMAGE' else a.get('mimeType')=='application/pdf')]
            if len(matches) != 1: return None
            actual = independent.get(entry.get('workId'), {})
            if (actual.get('outcome') != 'ACQUIRED' or any(entry.get(k) != actual.get(k) or entry.get(k) is None
                    for k in ('captureId','captureSha256'))
                    or actual.get('verifiedSha256') != entry.get('assetSha256')
                    or actual.get('discoveryAddressSha256') != entry.get('workAddressSha256')
                    or entry.get('kind') == 'DOCUMENT' and (actual.get('discoveryAddressSha256') != identity[2]
                        or actual.get('httpAddressSha256') != entry.get('httpAddressSha256'))
                    or actual.get('finalHttpAddressSha256') != hashlib.sha256(matches[0]['sourceUrl'].encode()).hexdigest()
                    or entry.get('kind') == 'IMAGE' and actual.get('comparisonKeySha256') != key_sha256(source['url'])
                    or entry.get('kind') != actual.get('material')): return None
            remaining.remove(matches[0])
        elif disp not in ('REFUSED','SKIPPED'): return None
        seen[entry['entryId']] = entry
    if remaining: return None
    summary = inventory_summary(entries)
    if payload.get('counts') != summary: return None
    return summary


def document_proposal_proves(proposal, *, request, row_id, source_ref, receipt,
        receipt_plan, current_plan, work_id, work, source_address_sha256):
    """Exact PDF lineage, independently read from current selected-source SQL.

    PDF URLs never enter resize/scheme aliases. Equal validated byte aliases
    still resolve their own exact PDF proposal/work before sharing an asset.
    The caller has verified both retained plan hashes in the same operation.
    """
    parent={'captureId':source_ref['captureId'],'sha256':source_ref['captureSha256']}
    address={'kind':'DISCOVERED_ADDRESS','exactSha256':source_address_sha256}
    charge=digest({'requestFingerprint':request['fingerprint'],'materialClass':'PDF',
                   'exactAddressSha256':source_address_sha256})
    rows={row['rowId']:row for row in request['rows']}
    if (row_id not in rows or proposal.get('materialClass')!='PDF'
            or proposal.get('addressRef')!=address or work.get('materialClass')!='PDF'
            or work.get('workId')!=work_id or work.get('addressRef',{}).get('exactSha256')!=source_address_sha256
            or proposal.get('logicalChargeKey')!=charge or work.get('logicalChargeKey')!=charge
            or proposal.get('parentRef')!=parent or receipt.get('parentRef')!=parent
            or proposal.get('extractionRef')!=source_ref['extractionRef']
            or receipt.get('extractionRef')!=source_ref['extractionRef']
            or proposal.get('disposition')!='PROPOSED_ONLY'
            or 'mediaAliasPolicyVersion' in proposal or 'lineageRef' in proposal or 'logicalAcquisitionRef' in proposal
            or not validate_proposal(proposal,row_id)):
        return False
    bound=proposal.get('rowIds')
    if (not isinstance(bound,list) or row_id not in bound or len(bound)!=len(set(bound)) or not set(bound)<=set(rows)):
        return False
    required={(row_id,goal['goalId']) for goal in rows[row_id]['goals']}
    valid={(row['rowId'],goal['goalId']) for row in request['rows'] for goal in row['goals']}
    def goals_match(value):
        goals={(goal['rowId'],goal['goalId']) for goal in value.get('goalRefs',[])}
        return bool(required) and required<=goals<=valid
    if not goals_match(proposal) or not {'CURRENT_ACCESS','ROBOTS','NETWORK','SOURCE_ROLE'}<=set(proposal.get('requiredChecks',[])):
        return False
    dependencies=proposal.get('dependencyRefs',[])
    if [d.get('ref') for d in dependencies if d.get('kind')=='DISCOVERY_PARENT']!=[parent]: return False
    actual_proofs=[d.get('ref') for d in work.get('dependencyRefs',[]) if d.get('kind')=='SOURCE_PROOF']
    if any(d.get('kind') not in ('DISCOVERY_PARENT','SOURCE_PROOF') or
           d.get('kind')=='SOURCE_PROOF' and d.get('ref') not in actual_proofs for d in dependencies): return False
    pid=proposal['proposalId']
    for plan in (receipt_plan,current_plan):
        binding=plan.get('bindingsByProposalId',{}).get(pid,{})
        if (binding.get('workRef')!={'workId':work_id} or row_id not in binding.get('rowIds',[])
                or not set(binding.get('rowIds',[]))<=set(rows) or binding.get('logicalChargeKey')!=charge
                or charge not in plan.get('chargedKeysByRow',{}).get(row_id,[]) or not goals_match(binding)):
            return False
    return True
