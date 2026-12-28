"""Pure proof reader for independently consumed selected-page media edges.

Only the caller's admitted PRODUCER_READ snapshot is authoritative. Shared work
keeps its original immutable parent; a row binding or equal bytes never replaces
the exact page's retained consumption/proposal/plan closure. No IO or approval.
"""
from product_mvp.collection.contracts import CollectionError, digest
from product_mvp.collection.discovery_input import VERSION as INPUT_VERSION
from product_mvp.collection.packages import (
    _snapshot_records, _validate_package_plans, capture_projection, retained_json_ref,
)


def consumed_media_parent(*, package, snapshot, row_id, primary, item, kind, url):
    """Fail closed unless a full consumed proposal proves this selected page edge.

    Attachment-only proposals and special logical-acquisition lineages are not
    interpreted here. The existing capture reader still verifies the terminal
    acquisition, current access, redirects, MIME and retained bytes afterwards.
    """
    try:
        return _consumed_media_parent(package, snapshot, row_id, primary, item, kind, url)
    except (CollectionError, KeyError, TypeError, ValueError, AttributeError):
        return False


def _consumed_media_parent(package, snapshot, row_id, primary, item, kind, url):
    content, request = package['content'], snapshot['request']
    if (not snapshot.get('semanticHash') or content.get('sourceBindingSha256') != snapshot['semanticHash']
            or any(package.get(k) != request[k] for k in ('projectId', 'requestId', 'requestVersion'))
            or content.get('requestRef') != {k: request[k] for k in ('requestId','requestVersion','fingerprint')}):
        return False
    rows = [r for r in request['rows'] if r['rowId'] == row_id]
    public_rows = [r for r in content['rows'] if r['rowId'] == row_id]
    if len(rows) != 1 or len(public_rows) != 1:
        return False
    row, public_row = rows[0], public_rows[0]
    work_id, work = item['workId'], item['body']
    address = {'kind':'DISCOVERED_ADDRESS', 'exactSha256':digest(url)}
    from .media_alias import VERSION as MEDIA_VERSION, validate_versions
    validate_versions(work)
    media_v2 = kind == 'IMAGE'
    charge = work.get('logicalChargeKey') if media_v2 else digest({'requestFingerprint':request['fingerprint'], 'materialClass':kind,
        'exactAddressSha256':address['exactSha256']})
    if (work.get('workId') != work_id or work.get('materialClass') != kind
            or (not media_v2 and work.get('addressRef') != address) or work.get('logicalChargeKey') != charge
            or work_id not in public_row['workIds']
            or not any(b.get('rowId') == row_id and b.get('workId') == work_id for b in snapshot['bindings'])):
        return False
    # Necessary for the proof below and checked again there: without such a proposal
    # no work can pass, so the whole package is not hashed for every foreign pair.
    if not any(p.get('materialClass') == kind and p.get('addressRef') == address and p.get('logicalChargeKey') == charge
               for r in snapshot['discovery']['consumptions'] if r.get('captureId') == primary['captureId'] or r['identity'] == primary['captureId']
               for p in r['body']['proposals']):
        return False
    works = {w['workId']:w for w in snapshot['work']}
    if len(works) != len(snapshot['work']):
        return False
    plans = snapshot['plans']
    current = _validate_package_plans(plans, request, works)
    refs = [retained_json_ref(request, 'PLAN_VERSION', '/planVersions/'+str(p['planRevision']), p) for p in plans]
    if content.get('planRefs') != refs or content.get('planRef') != refs[-1]:
        return False
    # Resolve identity by retained capture/work, never Part, URL or list order.
    cid, response = primary['captureId'], primary['response']
    captures = [c for c in snapshot['captures'] if c['captureId'] == cid]
    materials = [m for m in content['materials'] if m['captureId'] == cid and cid in public_row['captureIds']]
    if len(captures) != 1 or len(materials) != 1:
        return False
    capture, material = captures[0], materials[0]
    primary_work = works[capture['workId']]['body']
    selected_state = current['productDiscovery'][row_id]
    selected = selected_state.get('selected', {})
    if (selected_state.get('outcome') != 'FOUND' or not selected.get('url')
            or selected.get('addressRef') != primary_work.get('addressRef')
            or selected.get('stage') != primary_work.get('productDiscoveryStage')
            or primary_work.get('stage') != 'HTML' or primary_work.get('materialClass') != 'HTML'
            or primary_work.get('productCandidate') is not True or primary_work.get('genericAcquisition')
            or row_id not in primary_work.get('rowIds', [])
            or capture['body'] != response or capture['accessDomain'] != primary['accessDomain']
            or capture['responseRef'] != material['responseRef'] or material['workId'] != capture['workId']
            or material['materialClass'] != 'HTML' or material['capture'] != capture_projection(response)
            or not response.get('extractionRef')
            or material['extraction']['restrictedRef'] != response['extractionRef']):
        return False
    discovery = snapshot['discovery']
    records = [r for r in _snapshot_records(discovery, 'consumptions', request)
        if r.get('captureId') == cid or r['identity'] == cid]
    if len(records) != 1:
        return False
    record = records[0]; receipt = record['body']
    from .link_admission import validate_receipt as validate_html_admission
    validate_html_admission(receipt,row_ids={r['rowId'] for r in request['rows']})
    parent = {'captureId':cid, 'sha256':digest(response)}
    if (record['identity'] != cid or record.get('captureId') != cid
            or record.get('workId') != capture['workId']
            or receipt.get('format') != 'M02_DISCOVERY_CONSUMPTION_V1'
            or receipt.get('inputFormat', INPUT_VERSION) != INPUT_VERSION
            or receipt.get('captureId') != cid or receipt.get('parentRef') != parent
            or receipt.get('extractionRef') != response['extractionRef']):
        return False
    public = {'identity':cid, 'restrictedRef':retained_json_ref(request, 'DISCOVERY_CONSUMPTION',
        '/DISCOVERY_CONSUMPTION/'+cid, receipt)}
    if [r for r in content['discovery']['consumptions'] if r.get('identity') == cid] != [public]:
        return False
    revision = receipt.get('planRevision')
    if type(revision) is not int:
        return False
    receipt_plans = [p for p in plans if p['planRevision'] == revision]
    marker = {'kind':'DISCOVERY_CONSUMPTION','captureId':cid,'sha256':record['sha256']}
    if len(receipt_plans) != 1 or any(marker not in p['expansionRefs'] for p in (current,receipt_plans[0])):
        return False
    # Multiple independently valid locators for one work are a single proof,
    # rather than multiple acquisitions/assets. Invalid edges grant nothing.
    for index, proposal in enumerate(receipt['proposals']):
        if _proposal_proves_work(proposal, index, record, parent, response['extractionRef'],
                request, row, content, discovery, receipt_plans[0], current, work_id, kind, address, charge, url, work['addressRef']):
            return True
    return False


def _proposal_proves_work(proposal, index, record, parent, extraction_ref, request,
        row, content, discovery, receipt_plan, current, work_id, kind, address, charge, url, work_address):
    valid_rows = {r['rowId'] for r in request['rows']}
    if (row['rowId'] not in proposal['rowIds'] or not set(proposal['rowIds']) <= valid_rows
            or proposal.get('materialClass') != kind
            or proposal.get('addressRef') != address or proposal.get('parentRef') != parent
            or proposal.get('extractionRef') != extraction_ref or not isinstance(proposal.get('locator'), dict)
            or proposal.get('disposition') != 'PROPOSED_ONLY' or proposal.get('logicalChargeKey') != charge
            or 'lineageRef' in proposal or 'logicalAcquisitionRef' in proposal
            or not {'CURRENT_ACCESS','ROBOTS','NETWORK','SOURCE_ROLE'} <= set(proposal['requiredChecks'])):
        return False
    dependencies = proposal['dependencyRefs']
    if [d['ref'] for d in dependencies if d['kind'] == 'DISCOVERY_PARENT'] != [parent]:
        return False
    if any(d['kind'] not in {'DISCOVERY_PARENT','SOURCE_PROOF'} or
            d['kind'] == 'SOURCE_PROOF' and d['ref'] not in discovery.get('sourceProofRefs', []) for d in dependencies):
        return False
    from .media_alias import validate_proposal, VERSION as MEDIA_VERSION, key_sha256, charge_key
    if not validate_proposal(proposal, row['rowId']): return False
    pid = proposal['proposalId']
    if proposal.get('mediaAliasPolicyVersion') == MEDIA_VERSION:
        binding = proposal.get('mediaAliasBinding', {})
        if (binding.get('comparisonKeySha256') != key_sha256(url)
                or binding.get('representativeAddressSha256') != work_address.get('exactSha256')
                or binding.get('workRef', {'workId':work_id}) != {'workId':work_id}
                or charge != (charge if binding.get('workRef') else charge_key(request,url,binding.get('sha256Partition')))):
            return False
    elif (work_address != address or charge != digest({'requestFingerprint':request['fingerprint'],
            'materialClass':kind,'exactAddressSha256':address['exactSha256']})):
        return False
    public = {k:proposal[k] for k in ('proposalId','rowIds','materialClass','route','code','disposition','logicalChargeKey') if k in proposal}
    public.update(outcome='PROPOSED',parentCaptureId=record['captureId'],
        restrictedRef=retained_json_ref(request,'DISCOVERY_PROPOSAL',
            '/consumptions/'+record['identity']+'/proposals/'+str(index),proposal))
    if [p for p in content['discovery']['proposalDispositions']
            if p.get('restrictedRef', {}).get('pointer') == public['restrictedRef']['pointer']] != [public]:
        return False
    valid_goals = {(r['rowId'],g['goalId']) for r in request['rows'] for g in r['goals']}
    required_goals = {(row['rowId'],g['goalId']) for g in row['goals']}
    def goals_match(value):
        goals = {(g['rowId'],g['goalId']) for g in value['goalRefs']}
        return bool(required_goals) and required_goals <= goals <= valid_goals
    if not goals_match(proposal):
        return False
    for plan in (receipt_plan,current):
        binding = plan['bindingsByProposalId'][pid]
        if (binding['workRef'] != {'workId':work_id} or row['rowId'] not in binding['rowIds']
                or not set(binding['rowIds']) <= valid_rows
                or binding['logicalChargeKey'] != charge or not goals_match(binding)
                or charge not in plan['chargedKeysByRow'][row['rowId']]):
            return False
    return True
