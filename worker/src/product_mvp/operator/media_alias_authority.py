"""Operation-local independent W2 source reader, after FIELD_EMPTY guards.

The SQL metadata closure remains metadata-only. This resolver reopens only the
selected retained source, once, in the caller's same current RR operation.
"""
from pathlib import Path
from product_mvp.collection.contracts import digest, CollectionError
from product_mvp.collection.blobs import BlobStore, BlobError
from product_mvp.collection.media_alias import (VERSION, CORRESPONDENCE, validate_inventory, key_sha256)

AUTHORITY_VERSION = 'MEDIA_ALIAS_SOURCE_AUTHORITY_V1'


class MediaAliasAuthority:
    def __init__(self, connection, *, project, request, resolved, settings, work, bindings, closure, plan, source_url_scope=None):
        self.connection, self.project, self.request = connection, project, request
        self.independent_loaded = False
        self.settings, self.resolved, self.closure, self.plan = settings, resolved, closure, plan
        self.source_url_scope = source_url_scope
        self.work = {x['workId']:x['body'] for x in work}
        self.rows_by_work = {wid:set(x.get('rowIds', [])) for wid,x in self.work.items()}
        for binding in bindings: self.rows_by_work.setdefault(binding['workId'],set()).add(binding['rowId'])
        self.pages, self.independent, self.domains = {}, {}, None
        root = getattr(settings, 'collection_storage_root', None)
        self.store = BlobStore(root) if root and Path(root).is_dir() else None

    def _domains(self):
        if self.domains is None:
            # The frozen manifest source policy has already passed the producer
            # gate. Resolve the same approved runtime OFFICIAL policy as bridge.
            from product_mvp.inputs.context_resolver import resolve_project_context
            context = resolve_project_context(self.connection, self.settings, self.project,
                prepared_task_id=self.resolved['task']['taskId'])
            self.domains = tuple(d for tier in context.payload.source_policy.tiers
                if tier.enabled and str(tier.tier) in ('OFFICIAL','SourceTier.OFFICIAL') for d in tier.domains)
            if not self.domains: raise ValueError('BRIDGE_OFFICIAL_DOMAINS_REQUIRED')
        return self.domains

    def _page(self, package, material, proof):
        from product_mvp.collection.extraction_bridge import _page, MediaSourceIndex
        from product_mvp.collection.production_store import ProductionCollectionStore
        from product_mvp.collection.profiles import SITE_PARSERS
        from product_mvp.collection.packages import capture_projection
        from urllib.parse import urlsplit
        known = self.closure['work'].get(material['workId'], {})
        key = digest({'package':{k:package[k] for k in ('projectId','requestId','requestVersion','packageId','revision','fingerprint')},
            'captureId':material['captureId'], 'responseRef':material['responseRef'], 'extraction':material.get('extraction'),
            'captureSha256':proof['captureSha256'], 'dispatchSha256':known.get('dispatchSha256'),
            'policy':VERSION,'projection':AUTHORITY_VERSION})
        if key in self.pages: return self.pages[key]
        self.pages[key] = None
        if self.store is None: return None
        retained = known.get('retainedUseRef')
        scope = material['capture'] if retained else self.request
        if retained and retained != material.get('retainedUseRef'):
            return None
        saved = self.connection.execute('''SELECT body,body_sha256,response_ref,dispatch_id FROM m02_http_captures
            WHERE project_id=%s AND request_id=%s AND request_version=%s AND capture_id=%s''',
            (self.project,scope['requestId'],scope['requestVersion'],material['captureId'])).fetchone()
        if not saved: return None
        body, sha, ref, did = saved
        dispatch = ProductionCollectionStore._dispatch(self.connection,self.project,str(did))
        result = ProductionCollectionStore._result(self.connection,self.project,str(did))
        if (digest(body) != sha or sha != proof['captureSha256'] or sha != known.get('captureSha256')
                or material['responseRef'] != ref or material['capture'] != capture_projection(body)
                or body.get('responseId') != material['captureId']
                or body.get('workId') != material.get('originalWorkId' if retained else 'workId')
                or known.get('captureId') != material['captureId'] or known.get('outcome') != 'ACQUIRED'
                or body.get('projectId') != self.project
                or body.get('requestFingerprint') != (scope['requestFingerprint'] if retained else scope['fingerprint'])
                or any(body.get(k) != scope[k] for k in ('requestId','requestVersion'))
                or not dispatch or not result or digest(dispatch) != known.get('dispatchSha256')
                or digest(result) != known.get('resultSha256') or result.get('admitted') is not True
                or result.get('captureId') != material['captureId'] or result.get('result',{}).get('response') != body
                or result.get('result',{}).get('responseRef') != ref or dispatch.get('access') != body.get('grantRef')
                or dispatch.get('workId') != body.get('workId')): return None
        primary = {'captureId':material['captureId'],'response':body,'accessDomain':dispatch['accessDomain'],'validatedPrior':False}
        if retained:
            primary['retainedUseRef'] = retained
        page = _page(material,package,self.store,dispatch['accessDomain'],self._domains(),primary)
        if not page: return None
        document, extraction = page
        if SITE_PARSERS.get(urlsplit(document.final_url).hostname): return None
        source_ref = {'packageRef':{k:package[k] for k in ('projectId','requestId','requestVersion','packageId','revision','fingerprint')},
            'captureId':material['captureId'],'captureSha256':sha,'extractionRef':body['extractionRef']}
        receipt = self.connection.execute('''SELECT d.body,d.body_sha256,v.body,v.body_sha256
            FROM m02_discovery_consumptions d JOIN m02_plan_versions v
            ON v.project_id=d.project_id AND v.request_id=d.request_id AND v.request_version=d.request_version
            AND v.plan_revision=d.plan_revision
            WHERE d.project_id=%s AND d.request_id=%s AND d.request_version=%s AND d.capture_id=%s''',
            (self.project,self.request['requestId'],self.request['requestVersion'],material['captureId'])).fetchone()
        if (not receipt or digest(receipt[0]) != receipt[1] or receipt[1] != proof['consumptionSha256']
                or receipt[0].get('mediaAliasPolicyVersion') != VERSION
                or digest(receipt[2])!=receipt[3] or receipt[2].get('planRevision')!=receipt[0].get('planRevision')
                or receipt[2].get('requestFingerprint')!=self.request['fingerprint']): return None
        marker={'kind':'DISCOVERY_CONSUMPTION','captureId':material['captureId'],'sha256':receipt[1]}
        if any(marker not in plan.get('expansionRefs',[]) for plan in (receipt[2],self.plan)): return None
        from product_mvp.collection.link_admission import validate_receipt as validate_html_admission
        validate_html_admission(receipt[0],row_ids={r['rowId'] for r in self.request['rows']})
        self.pages[key] = (MediaSourceIndex(document,extraction,self.domains),source_ref,receipt[0],receipt[2])
        return self.pages[key]

    def _independent(self, row_id):
        from product_mvp.collection.production_store import ProductionCollectionStore
        store = ProductionCollectionStore('')
        # One work index, shared by all row checks; never SQL per alias/edge.
        if not self.independent_loaded:
            self.independent_loaded = True
            records = self.connection.execute('''SELECT c.work_id,c.body,c.body_sha256 FROM m02_acquisition_heads h
                JOIN m02_http_captures c ON c.project_id=h.project_id AND c.request_id=h.request_id
                AND c.request_version=h.request_version AND c.capture_id::text=h.body->>'lastCaptureId'
                WHERE h.project_id=%s AND h.request_id=%s AND h.request_version=%s''',
                (self.project,self.request['requestId'],self.request['requestVersion'])).fetchall()
            captures = {wid:(body,sha) for wid,body,sha in records}
            retained = {known['captureId']: wid for wid, known in self.closure['work'].items()
                        if known.get('retainedUseRef')}
            if retained:
                for capture_id, body, sha in self.connection.execute('''SELECT capture_id::text,body,body_sha256
                    FROM m02_http_captures WHERE project_id=%s AND capture_id::text=ANY(%s::text[])''',
                    (self.project, list(retained))).fetchall():
                    captures[retained[capture_id]] = (body, sha)
            for wid, known in self.closure['work'].items():
                if known.get('material') not in ('IMAGE','DOCUMENT'): continue
                body, sha = captures.get(wid, ({},None))
                if digest(body) != sha or body.get('responseId') != known.get('captureId') or sha != known.get('captureSha256'):
                    continue
                url = store._exact_url(self.connection,self.project,self.request,self.work[wid],
                    **({'source_url_scope':self.source_url_scope} if self.source_url_scope is not None else {}))
                self.independent[wid] = {**known,'finalHttpAddressSha256':body.get('finalAddress',{}).get('exactSha256'),
                    'comparisonKeySha256':key_sha256(url) if known['material']=='IMAGE' else None,
                    'verifiedSha256':(body.get('decodedBlob') or body.get('rawBlob') or {}).get('sha256') if known.get('outcome')=='ACQUIRED' else None}
        return {wid:value for wid,value in self.independent.items() if row_id in self.rows_by_work.get(wid,set())}

    def resolve(self, *, package, row_id, selected, sources, output, assets, asset_issues=(), document_limits=()):
        payload = output.get('candidateCorrespondence') or {}
        denied = {'format':AUTHORITY_VERSION,'verified':False,'payloadSha256':digest(payload)}
        try:
            if payload.get('format') != CORRESPONDENCE or payload.get('mediaAliasPolicyVersion') != VERSION: return denied
            rows = [r for r in package['content']['rows'] if r['rowId']==row_id]
            if len(rows)!=1: return denied
            proofs = [p for p in sources if p.get('finalUrlSha256')==digest(selected['url'])
                and self.closure['work'].get(p['workId'],{}).get('captureId')==p['captureId']]
            if len(proofs)!=1: return denied
            proof = proofs[0]
            materials = [m for m in package['content']['materials'] if m['captureId']==proof['captureId']
                         and m['workId']==proof['workId'] and m['captureId'] in rows[0]['captureIds']]
            if len(materials)!=1: return denied
            page = self._page(package,materials[0],proof)
            if page is None: return denied
            index, source_ref, receipt, receipt_plan = page
            expected = index.records(rows[0]['partText'])
            independent = self._independent(row_id)
            from product_mvp.collection.media_alias import validate_proposal, document_proposal_proves
            proposals = {}
            for proposal in receipt.get('proposals',[]):
                if row_id in proposal.get('rowIds',[]) and (proposal.get('mediaAliasPolicyVersion') == VERSION or proposal.get('materialClass')=='PDF'):
                    if not validate_proposal(proposal,row_id): return denied
                    proposals.setdefault(proposal['addressRef']['exactSha256'],[]).append(proposal)
            for entry in payload.get('entries',[]):
                if entry.get('kind') not in ('IMAGE','DOCUMENT') or not entry.get('workId'): continue
                proof_work = entry.get('verifiedBytesWorkRef',{}) if entry.get('aliasRelation')=='VERIFIED_BYTES' else entry
                work_id = proof_work.get('workId')
                known = independent.get(work_id,{})
                if not known: return denied
                if entry['kind']=='DOCUMENT':
                    if not any(document_proposal_proves(p,request=self.request,row_id=row_id,source_ref=source_ref,
                            receipt=receipt,receipt_plan=receipt_plan,current_plan=self.plan,work_id=work_id,
                            work=self.work[work_id],source_address_sha256=entry['discoveryAddressSha256'])
                            for p in proposals.get(entry['discoveryAddressSha256'],[])):
                        return denied
                    continue
                matched = [p for p in proposals.get(entry.get('discoveryAddressSha256'),[])
                    if p.get('logicalChargeKey') == self.work[work_id].get('logicalChargeKey')
                    and p.get('mediaAliasBinding',{}).get('representativeAddressSha256') == known.get('discoveryAddressSha256')]
                if not matched: return denied
            summary = validate_inventory(payload,expected_sources=expected,independent=independent,
                assets=assets,row_id=row_id,source_ref=source_ref)
            if summary is None or any(output.get(k)!=v for k,v in summary.items()): return denied
            inventory=[{k:e[k] for k in ('entryId','entrySha256','sourceOrdinal','locatorSha256','kind','disposition',
                'aliasOf','aliasRelation','assetSha256','reasonCode') if k in e} for e in payload['entries']]
            aliases=[{k:e[k] for k in ('entryId','entrySha256','aliasOf','aliasRelation','kind')}
                for e in payload['entries'] if e['disposition']=='ALIAS_OF']
            denied.update(inventoryVerified=True,inventory=inventory,aliases=aliases,counts=summary,sourceRefSha256=digest(source_ref))
            # Refused and skipped representatives retain the existing material
            # refusal/limit semantics; aliases inherit, never erase, that result.
            allowed = {'Image':True,'Images':True,'Datasheets':True}
            reasons, refused = set(), []
            for entry in payload['entries']:
                if entry['disposition']=='ALIAS_OF': continue
                if entry['disposition'] in ('REFUSED','SKIPPED'):
                    reason=entry.get('reasonCode'); known=independent.get(entry.get('workId'),{})
                    limit = entry['kind']=='DOCUMENT' and any(entry.get('proposalRef')=={k:x[k] for k in
                        ('proposalId','receiptSha256','edgeSha256','parentRef','extractionRef','locatorSha256')}
                        for x in document_limits)
                    matched=all(entry.get(k) is not None and entry.get(k)==known.get(k) for k in ('captureId','captureSha256'))
                    if entry['disposition']=='SKIPPED':
                        if reason!='MAX_ASSETS_PER_ROW' or not limit: return denied
                    else:
                        reasons.add(reason); refused.append(entry)
                        if not limit and not matched: return denied
                        permitted=limit or known.get('outcome')=='MATERIAL_REFUSAL' and reason in {
                            'BRIDGE_MEDIA_RETAINED_CAPTURE_REQUIRED','BRIDGE_MEDIA_RETAINED_BODY_REQUIRED',
                            'BRIDGE_MEDIA_MIME_KIND_MISMATCH','MATERIAL_TYPE_MISMATCH','SVG_RENDERING_UNSUPPORTED'}
                        if not permitted:
                            for field in ('Image','Images') if entry['kind']=='IMAGE' else ('Datasheets',): allowed[field]=False
            if set(output.get('reasonCodes',[])) != reasons: return denied
            for issue in asset_issues:
                evidence=issue.get('evidence')
                url=next((evidence.get(k) for k in ('candidateUrl','sourceUrl','url') if isinstance(evidence.get(k),str)),None) if isinstance(evidence,dict) else None
                if not url or not any(e.get('discoveryAddressSha256')==digest(url) and e.get('reasonCode')==issue.get('code') for e in refused): return denied
            result={'format':AUTHORITY_VERSION,'verified':True,'payloadSha256':digest(payload),'counts':summary,
                    'fields':allowed,'sourceRefSha256':digest(source_ref),
                    'inventoryVerified':True,'inventory':inventory,'aliases':aliases}
            result['sha256']=digest(result)
            return result
        except (CollectionError,BlobError,KeyError,TypeError,ValueError,OSError):
            return denied
