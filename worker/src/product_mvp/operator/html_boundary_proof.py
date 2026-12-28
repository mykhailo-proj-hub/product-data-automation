"""Pure report-bound proof and operation context; no storage I/O."""
from copy import deepcopy
from contextlib import contextmanager
import re

from product_mvp.operator.source_binding import binding, digest
from product_mvp.operator.store import OperatorStoreError

VERSION = 'HTML_TEXT_BOUNDARY_FINAL_V1'


REASON = 'LEGACY_HTML_TEXT_BOUNDARY_UNSAFE'


INVALID = 'HTML_BOUNDARY_PROOF_INVALID'


def source_key(source):
    return digest({k: source.get(k) for k in ('sourceUrl', 'sourceSha256', 'excerpt', 'method')})


def required(report):
    for row in report.get('rows', []):
        for position, fact in enumerate(row.get('fields', [])):
            method = str(fact.get('method') or '')
            if not method.startswith('m02_html_extract_'):
                continue
            if method == 'm02_html_extract_v2' or method.startswith(('m02_html_extract_v2:', 'm02_html_extract_v2;')):
                continue
            yield row, position, fact


def checked_proof(report, resolve=None):
    entries = []
    for row, position, fact in required(report):
        entry = {'rowId': row['rowId'], 'position': position, 'factSha256': digest(fact),
            'sourceKey': source_key(fact), 'field': fact.get('name'), 'state': 'UNKNOWN',
            'reason': REASON, 'lineage': {}}
        method = str(fact.get('method') or '')
        known = method == 'm02_html_extract_v1' or method.startswith(('m02_html_extract_v1:', 'm02_html_extract_v1;'))
        if known and resolve is not None:
            try:
                state, lineage = resolve(row, fact)
                if state in {'SAFE', 'UNSAFE', 'UNKNOWN'} and isinstance(lineage, dict):
                    entry.update(state=state, lineage=lineage, reason=None if state == 'SAFE' else REASON)
            except (KeyError, TypeError, ValueError, OSError):
                pass  # Missing proof never means SAFE; authority errors are not swallowed.
        entries.append(entry)
    result = {'version': VERSION, 'sourceBinding': binding(report), 'checked': entries,
        'affected': [{k:e[k] for k in ('rowId','position','factSha256')} for e in entries if e['state'] != 'SAFE']}
    result['sha256'] = digest(result)
    return result


def _lineage_valid(lineage, state):
    keys={'packageRef','packageRowId','captureId','sourceSha256','extractionRef',
        'bodySha256','captureOriginalSha256','domVersion'}
    if set(lineage)-keys-{'unavailable'}: return False
    if state=='UNKNOWN': return True
    if set(lineage)!=keys: return False
    sha=lambda value: isinstance(value,str) and re.fullmatch('[0-9a-f]{64}',value) is not None
    package=lineage.get('packageRef')
    ref=lineage.get('extractionRef')
    if (not isinstance(package,dict) or set(package)!={'packageId','revision','fingerprint'}
            or not isinstance(package['packageId'],str) or not package['packageId']
            or type(package['revision']) is not int or package['revision']<=0 or not sha(package['fingerprint'])
            or any(not isinstance(lineage.get(k),str) or not lineage[k] for k in ('packageRowId','captureId'))
            or any(not sha(lineage.get(k)) for k in ('sourceSha256','bodySha256','captureOriginalSha256'))
            or lineage.get('domVersion')!='STDLIB_HTMLPARSER_LEXICAL_V1'
            or not isinstance(ref,dict) or set(ref)!={'format','sha256','sizeBytes','accessDomainHash','storageKey'}
            or ref.get('format')!='M02_BLOB_REF_V1' or not sha(ref.get('sha256')) or not sha(ref.get('accessDomainHash'))
            or type(ref.get('sizeBytes')) is not int or not 0<ref['sizeBytes']<=64*1024*1024):
        return False
    from product_mvp.collection.blobs import BlobRef
    return BlobRef(ref['sha256'],ref['sizeBytes'],ref['accessDomainHash']).storage_key==ref['storageKey']


def validate(report, value, *, source_binding=None, require_current_facts=True):
    if (not isinstance(value, dict) or set(value) != {'version', 'sourceBinding', 'checked', 'affected', 'sha256'}
            or value.get('version') != VERSION or value.get('sourceBinding') != (binding(report) if source_binding is None else source_binding)
            or value.get('sha256') != digest({k:v for k,v in value.items() if k != 'sha256'})
            or not isinstance(value.get('checked'), list)):
        raise OperatorStoreError(INVALID)
    expected = checked_proof(report)['checked'] if require_current_facts else value['checked']
    if len(expected) != len(value['checked']): raise OperatorStoreError(INVALID)
    seen=set()
    for want, entry in zip(expected, value['checked'], strict=True):
        if (not isinstance(entry, dict) or set(entry) != set(want)
                or any(entry.get(k) != want[k] for k in ('rowId','position','factSha256','sourceKey','field'))
                or not isinstance(entry.get('rowId'),str) or not entry['rowId']
                or not isinstance(entry.get('field'),str) or not entry['field']
                or any(not isinstance(entry.get(k),str) or re.fullmatch('[0-9a-f]{64}',entry[k]) is None for k in ('factSha256','sourceKey'))
                or type(entry.get('position')) is not int or entry['position']<0
                or entry.get('state') not in {'SAFE','UNSAFE','UNKNOWN'} or not isinstance(entry.get('lineage'), dict)
                or entry.get('reason') != (None if entry.get('state') == 'SAFE' else REASON)
                or not _lineage_valid(entry['lineage'],entry['state'])):
            raise OperatorStoreError(INVALID)
        identity=(entry['rowId'],entry['position'])
        if identity in seen:raise OperatorStoreError(INVALID)
        seen.add(identity)
    if value['affected'] != [{k:e[k] for k in ('rowId','position','factSha256')} for e in value['checked'] if e['state'] != 'SAFE']:
        raise OperatorStoreError(INVALID)
    return value


class _VerifiedContext:
    """One operation, exact report identity, copied proof and immutable indexes.

    Successful scope exit checks report immutability once, rather than hashing
    every other row for each row. A failed operation invalidates the context too.
    """
    def __init__(self,report,proof,*,source_binding=None,require_current_facts=True):
        self._report=report
        self._proof=deepcopy(validate(report,proof,source_binding=source_binding,
            require_current_facts=require_current_facts))
        self._report_sha=digest(report)
        self._rows={id(row):row['rowId'] for row in report.get('rows',[])}
        self._current=require_current_facts
        self._active=True
        self._affected={};self._identity=set()
        for entry in self._proof['checked']:
            if entry['state']=='SAFE':continue
            self._affected.setdefault(entry['rowId'],set()).add(entry['sourceKey'])
            if entry['field']=='Manuf Link':self._identity.add(entry['rowId'])
        self._affected={rid:frozenset(keys) for rid,keys in self._affected.items()}

    def assert_row(self,report,row,*,current=False):
        if (not self._active or report is not self._report
                or self._rows.get(id(row))!=row.get('rowId') or current and not self._current):
            raise OperatorStoreError(INVALID)

    def proof(self):
        if not self._active:raise OperatorStoreError(INVALID)
        return deepcopy(self._proof)

    @property
    def sha256(self):
        if not self._active:raise OperatorStoreError(INVALID)
        return self._proof['sha256']

    def sources_affected(self,row_id,sources):
        if not self._active:raise OperatorStoreError(INVALID)
        return row_id in self._identity or any(source_key(s) in self._affected.get(row_id,()) for s in sources)

    def close(self,*,successful):
        try:
            if successful and digest(self._report)!=self._report_sha:raise OperatorStoreError(INVALID)
        finally:
            self._active=False
            self._report=None;self._rows.clear();self._affected.clear();self._identity.clear()


@contextmanager
def verified_context(report,proof,*,source_binding=None,require_current_facts=True):
    context=_VerifiedContext(report,proof,source_binding=source_binding,require_current_facts=require_current_facts)
    successful=False
    try:
        yield context
        successful=True
    finally:
        context.close(successful=successful)


def sources_affected(proof,row_id,sources):
    if isinstance(proof,_VerifiedContext):return proof.sources_affected(row_id,sources)
    # Standalone compatibility helper; row-loop consumers use verified_context.
    entries=[e for e in proof['checked'] if e['rowId']==row_id and e['state']!='SAFE']
    keys={e['sourceKey'] for e in entries}
    return any(e['field']=='Manuf Link' for e in entries) or any(source_key(s) in keys for s in sources)


def fence_automatic(decisions,context,row_id):
    if not isinstance(context,_VerifiedContext):raise OperatorStoreError(INVALID)
    result=deepcopy(decisions)
    for decision in result.values():
        decision['proof'].update(htmlBoundaryPolicyVersion=VERSION,htmlBoundaryProofSha256=context.sha256)
        decision['proofSha256']=digest(decision['proof'])
        if context.sources_affected(row_id,decision.get('proof',{}).get('sources',[])):
            decision.update(status='HOLD',reason=REASON)
    return result
