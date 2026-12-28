"""Server-owned new-proposal fence. No approvals, collection or history writes."""
import json
from pathlib import Path

from product_mvp.operator.source_review import binding, digest
from product_mvp.operator.store import OperatorStoreError
from product_mvp.operator.html_boundary_proof import (
    VERSION, REASON, INVALID, source_key, required, checked_proof, _lineage_valid, validate, _VerifiedContext, verified_context, sources_affected, fence_automatic,
)


def fact_state(extraction, part, fact, *, boundary_index=None):
    from product_mvp.collection.html_boundaries import BoundaryIndex
    index=boundary_index if boundary_index is not None else BoundaryIndex(extraction,part)
    return index.fact_state(fact)


def resolve_proof(connection, report, storage_root):
    """Read exact immutable lineage in the caller's existing RR snapshot only."""
    if not any(required(report)):
        return checked_proof(report)
    from product_mvp.collection.blobs import BlobStore, BlobError
    from product_mvp.collection.contracts import CollectionError
    from product_mvp.collection.extraction_bridge import _manifest_index, _manifest_materials, _page
    from product_mvp.collection.production_store import ProductionCollectionStore
    from product_mvp.collection.integrity import require_no_blob_integrity_fence
    from product_mvp.collection.packages import blob_references
    packages, manifests, row_materials, pages, indexes, source_literals, verified_packages = {}, {}, {}, {}, {}, {}, set()
    store = BlobStore(storage_root) if storage_root and Path(storage_root).is_dir() else None

    def resolve(row, fact):
        if store is None: return 'UNKNOWN', {'unavailable': 'COLLECTION_STORAGE_UNAVAILABLE'}
        ref = row.get('bridge', {}).get('packageRef') or {}
        row_id = row.get('bridge', {}).get('rowId')
        key = (ref.get('packageId'), ref.get('revision'), ref.get('fingerprint'))
        if not all(key) or not row_id: return 'UNKNOWN', {'unavailable': 'EXACT_PACKAGE_ROW_LINEAGE_UNAVAILABLE'}
        if key not in packages:
            record = connection.execute('''SELECT body FROM m02_package_revisions
                WHERE project_id=%s AND package_id=%s AND revision=%s AND fingerprint=%s''',
                (report['projectId'], *key)).fetchone()
            packages[key] = record[0] if record else None
            if record:
                try:manifests[key]=_manifest_index(record[0])
                except (KeyError,TypeError,ValueError):packages[key]=None
        package = packages[key]
        if not package: return 'UNKNOWN', {'packageRef': ref, 'unavailable': 'EXACT_PACKAGE_UNAVAILABLE'}
        row_key=(key,row_id,row['partNumber'])
        if row_key not in row_materials:
            try:
                selected=_manifest_materials(manifests[key],row_id,row['partNumber'])
                by_source={}
                for material in selected:
                    if material.get('materialClass')!='HTML' or not material.get('extraction'):continue
                    capture=material.get('capture',{})
                    source=((capture.get('decodedBlob') or capture.get('rawBlob',{})).get('sha256'),capture.get('finalAddress',{}).get('exactSha256'))
                    by_source.setdefault(source,[]).append(material)
                row_materials[row_key]=by_source
            except (KeyError,TypeError,ValueError):row_materials[row_key]=None
        if row_materials[row_key] is None:return 'UNKNOWN',{'packageRef':ref,'unavailable':'EXACT_PACKAGE_ROW_LINEAGE_UNAVAILABLE'}
        import hashlib
        url=fact.get('sourceUrl')
        source=(fact.get('sourceSha256'),hashlib.sha256(url.encode()).hexdigest() if isinstance(url,str) else None)
        materials=row_materials[row_key].get(source,())
        # Current authority remains the caller's existing M01/bridge guard.
        # Integrity incidents cannot be bypassed by immutable hash verification.
        if key not in verified_packages:
            require_no_blob_integrity_fence(connection, report['projectId'], blob_references(package['content']))
            verified_packages.add(key)
        matched = []
        for material in materials:
            if material.get('materialClass') != 'HTML' or not material.get('extraction'): continue
            capture_id = material['captureId']
            pkey = (key, capture_id)
            if pkey not in pages:
                record = connection.execute('''SELECT body,body_sha256,response_ref,dispatch_id FROM m02_http_captures
                    WHERE project_id=%s AND capture_id=%s''', (report['projectId'],capture_id)).fetchone()
                if record is None or digest(record[0]) != record[1] or record[2] != material['responseRef']:
                    pages[pkey] = None
                else:
                    dispatch = ProductionCollectionStore._dispatch(connection, report['projectId'], str(record[3]))
                    result = ProductionCollectionStore._result(connection, report['projectId'], str(record[3]))
                    if (not dispatch or not result or result.get('admitted') is not True
                            or result.get('captureId') != capture_id or record[0].get('responseId') != capture_id
                            or dispatch.get('workId') != material.get('workId')
                            or dispatch.get('requestFingerprint') != record[0].get('requestFingerprint')
                            or dispatch.get('access') != record[0].get('grantRef')
                            or result.get('result', {}).get('response') != record[0]
                            or result.get('result', {}).get('responseRef') != record[2]):
                        pages[pkey] = None
                    else:
                        url = fact.get('sourceUrl') or ''
                        from urllib.parse import urlsplit
                        domain = urlsplit(url).hostname
                        try:
                            pages[pkey] = _page(material, package, store, dispatch.get('accessDomain'), (domain,) if domain else ())
                        except (CollectionError, BlobError, ValueError, TypeError, KeyError, OSError):
                            pages[pkey] = None
            page = pages[pkey]
            if page and page[0].sha256 == fact.get('sourceSha256') and page[0].final_url == fact.get('sourceUrl'):
                document, extraction = page
                if extraction.get('version') != 'M02_HTML_EXTRACTION_V1': continue
                index_key=(pkey,row['partNumber'])
                if index_key not in indexes:
                    from product_mvp.collection.html_boundaries import BoundaryIndex
                    indexes[index_key]=BoundaryIndex(extraction,row['partNumber'],source_url=document.final_url,source_document=document,source_literals=source_literals.setdefault(pkey,{}))
                matched.append((fact_state(extraction, row['partNumber'], fact, boundary_index=indexes[index_key]), {'packageRef': ref,
                    'packageRowId': row_id, 'captureId': capture_id, 'sourceSha256': document.sha256,
                    'extractionRef': material['extraction']['restrictedRef'], 'bodySha256': extraction['bodySha256'],
                    'captureOriginalSha256': extraction['captureOriginalSha256'], 'domVersion': extraction['dom']['version']}))
        return matched[0] if len(matched) == 1 else ('UNKNOWN', {'packageRef':ref,'unavailable':'EXACT_SOURCE_DOM_UNAVAILABLE_OR_AMBIGUOUS'})
    return checked_proof(report, resolve)


def resolve_variant_proof(connection, report, storage_root):
    """One caller-owned RR snapshot, with per-operation immutable page indexes."""
    from product_mvp.operator.variant_object_proof import required, checked_proof, _ResolvedProof, _ISSUER
    from pathlib import Path
    from urllib.parse import urlsplit
    import hashlib
    if not any(required(report)): return _ResolvedProof(checked_proof(report),_ISSUER)
    from product_mvp.collection.blobs import BlobStore, BlobError
    from product_mvp.collection.contracts import CollectionError
    from product_mvp.collection.extraction_bridge import _manifest_index, _manifest_materials, _page
    from product_mvp.collection.production_store import ProductionCollectionStore
    from product_mvp.collection.integrity import require_no_blob_integrity_fence
    from product_mvp.collection.packages import blob_references
    from product_mvp.collection.html_boundaries import BoundaryIndex
    from product_mvp.collection.variant_object import VariantObjectIndex
    packages, materials, pages, indexes, integrity = {}, {}, {}, {}, set()
    store = BlobStore(storage_root) if storage_root and Path(storage_root).is_dir() else None
    def resolve(row, fact):
        if store is None: return None
        ref = row.get('bridge', {}).get('packageRef') or {}
        row_id = row.get('bridge', {}).get('rowId')
        key = (ref.get('packageId'),ref.get('revision'),ref.get('fingerprint'))
        if not all(key) or not row_id: return None
        if key not in packages:
            record = connection.execute('''SELECT body FROM m02_package_revisions
                WHERE project_id=%s AND package_id=%s AND revision=%s AND fingerprint=%s''',
                (report['projectId'],*key)).fetchone()
            package = record[0] if record else None
            packages[key] = (package,_manifest_index(package)) if package else None
        if packages[key] is None: return None
        package, manifest_index = packages[key]
        row_key = (key,row_id,row['partNumber'])
        if row_key not in materials:
            by_source = {}
            for material in _manifest_materials(manifest_index,row_id,row['partNumber']):
                if material.get('materialClass') != 'HTML' or not material.get('extraction'): continue
                capture = material.get('capture', {})
                source = ((capture.get('decodedBlob') or capture.get('rawBlob', {})).get('sha256'),
                    capture.get('finalAddress', {}).get('exactSha256'))
                by_source.setdefault(source, []).append(material)
            materials[row_key] = by_source
        source = (fact.get('sourceSha256'),hashlib.sha256(str(fact.get('sourceUrl','')).encode()).hexdigest())
        selected = (materials[row_key].get(source, ()) if fact.get('sourceUrl') else
            [m for (sha,url),items in materials[row_key].items() if sha == fact.get('sourceSha256') for m in items])
        if len(selected) != 1: return None
        material = selected[0]
        if key not in integrity:
            require_no_blob_integrity_fence(connection,report['projectId'],blob_references(package['content']))
            integrity.add(key)
        pkey = (key,material['captureId'])
        if pkey not in pages:
            record = connection.execute('''SELECT body,body_sha256,response_ref,dispatch_id FROM m02_http_captures
                WHERE project_id=%s AND capture_id=%s''',(report['projectId'],material['captureId'])).fetchone()
            pages[pkey] = None
            if record and digest(record[0]) == record[1] and record[2] == material['responseRef']:
                dispatch = ProductionCollectionStore._dispatch(connection,report['projectId'],str(record[3]))
                result = ProductionCollectionStore._result(connection,report['projectId'],str(record[3]))
                if (dispatch and result and result.get('admitted') is True
                        and result.get('captureId') == material['captureId']
                        and record[0].get('responseId') == material['captureId']
                        and dispatch.get('workId') == material.get('workId')
                        and dispatch.get('requestFingerprint') == record[0].get('requestFingerprint')
                        and dispatch.get('access') == record[0].get('grantRef')
                        and result.get('result', {}).get('response') == record[0]
                        and result.get('result', {}).get('responseRef') == record[2]):
                    from product_mvp.collection.extraction_bridge import _address
                    source_url = fact.get('sourceUrl') or _address(store,record[0]['finalAddress'],dispatch.get('accessDomain'))
                    domain = urlsplit(source_url).hostname
                    try:
                        pages[pkey] = _page(material,package,store,dispatch.get('accessDomain'),(domain,) if domain else ())
                    except (CollectionError,BlobError,ValueError,TypeError,KeyError,OSError):
                        pass
        page = pages[pkey]
        if not page: return None
        document, extraction = page
        if document.sha256 != fact.get('sourceSha256') or fact.get('sourceUrl') is not None and document.final_url != fact.get('sourceUrl'): return None
        if pkey not in indexes:
            boundary = BoundaryIndex(extraction,'',source_url=document.final_url,source_document=document)
            indexes[pkey] = VariantObjectIndex(extraction,document,boundary)
        index = indexes[pkey]
        record, issue = index.select(row['partNumber'])
        if issue or record is None: return None
        lineage = {'packageRef':ref, 'packageRowId':row_id, 'captureId':material['captureId'],
            'responseRef':material['responseRef'], 'extractionRef':material['extraction']['restrictedRef'],
            'rawBlob':material['capture'].get('rawBlob'),
            'inputBlob':material['capture'].get('decodedBlob') or material['capture'].get('rawBlob')}
        domains = (urlsplit(document.final_url).hostname,)
        properties = index.properties(record,row['partNumber'],lineage,domains)
        if fact.get('name') == 'Part #':
            key = next(k for k in ('sku','mpn') if isinstance(record['value'].get(k),str))
            return index.property_proof(record,row['partNumber'],record['pointer']+'/'+key,lineage)
        name = {'Name':'name','Description':'description','Manuf Link':'url'}.get(fact.get('name'))
        proof = properties.get(name)
        if proof and proof['value'] == fact.get('value') and proof['quote'] == fact.get('excerpt'):
            return proof
        return None
    return _ResolvedProof(checked_proof(report,resolve),_ISSUER)
