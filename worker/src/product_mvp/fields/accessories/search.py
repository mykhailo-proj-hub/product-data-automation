"""Bounded source-declared manufacturer GET search, discovery-only provenance."""
import re
import unicodedata
from urllib.parse import parse_qsl, urlencode, urldefrag, urljoin, urlsplit, urlunsplit, unquote

from product_mvp.fields.accessories.html import _sound, _semantic_sound
from product_mvp.fields.accessories.source_dom import read_only_discovery_url, _SearchDOM, dom_for
from product_mvp.fields.box_qty import _allowed_url, digest

VERSION = 'ACCESSORIES_SEARCH_FORM_V1'


def search_tasks(primary, obligations, source_policy):
    """No guessed endpoint or hidden account parameters; exact candidate only."""
    origin = urlsplit(primary.final_url)
    candidates = list(dict.fromkeys(o['candidatePart'] for o in obligations
        if isinstance(o.get('candidatePart'), str) and o['candidatePart'].strip()
        and len(o['candidatePart']) <= 160 and not any(ord(c) < 32 for c in o['candidatePart'])))
    tasks = []
    for form in [n for n in dom_for(primary).nodes if n.tag == 'form' and _semantic_sound(n)]:
        if form.attrs.get('method', 'get').casefold() != 'get':
            continue
        action = urlsplit(urljoin(primary.final_url, form.attrs.get('action', '')))
        if (action.scheme != origin.scheme or action.netloc != origin.netloc or action.query or action.fragment
                or not re.search(r'/(?:search|search\.html|search\.aspx)/?$', action.path, re.I)
                or not _allowed_url(urlunsplit(action), source_policy)):
            continue
        controls = [n for n in form.descendants() if n.tag in {'input', 'select', 'textarea', 'button'}]
        queries = [n for n in controls if n.tag == 'input' and n.attrs.get('name') in {'q', 'query', 'search', 'searchTerm'}
                   and n.attrs.get('type', 'text').casefold() in {'search', 'text'}
                   and 'disabled' not in n.attrs and 'readonly' not in n.attrs]
        if len(queries) != 1 or not (form.attrs.get('role') == 'search' or queries[0].attrs.get('type') == 'search'):
            continue
        fixed, supported = [], True
        for control in controls:
            if control is queries[0]:
                continue
            if not control.attrs.get('name') and control.tag in {'button', 'input'} and control.attrs.get('type', 'submit') == 'submit':
                continue
            if (control.tag == 'input' and control.attrs.get('type') == 'hidden'
                    and control.attrs.get('name') == 'type' and control.attrs.get('value') == 'product'):
                fixed.append(('type', 'product'))
            else:
                supported = False
        if not supported or len(fixed) > 1:
            continue
        for candidate in candidates:
            url = urlunsplit(action._replace(query=urlencode([(queries[0].attrs['name'], candidate), *fixed])))
            tasks.append({'url': url, 'candidateParts': [candidate], 'queryCandidate': candidate,
                'reason': 'OFFICIAL_EXACT_SEARCH', 'sourceUrl': primary.final_url, 'sourceSha256': primary.sha256,
                'locator': form.locator(), 'queryLocator': queries[0].locator(), 'profile': VERSION,
                'quote': f"GET {form.attrs.get('action', '')}; query field {queries[0].attrs['name']}", 'depth': 1})
    return tasks


def result_links(document, candidate):
    token = re.compile(r'(?<![\w./+-])' + re.escape(unicodedata.normalize('NFC', candidate)) + r'(?![\w./+-])', re.I)
    links = []
    for node in dom_for(document).nodes:
        if node.tag != 'a' or not node.attrs.get('href') or not _semantic_sound(node):
            continue
        ancestor, navigation = node, False
        while ancestor is not None:
            navigation |= ancestor.tag == 'nav' or ancestor.attrs.get('role', '').casefold() == 'navigation'
            ancestor = ancestor.parent
        if navigation or not token.search(unicodedata.normalize('NFC', node.text())):
            continue
        url = urldefrag(urljoin(document.final_url, node.attrs['href']))[0]
        if not read_only_discovery_url(url):
            continue
        links.append({'url': url, 'candidateParts': [candidate], 'reason': 'SEARCH_RESULT_LINK',
            'sourceUrl': document.final_url, 'sourceSha256': document.sha256,
            'locator': node.locator(), 'quote': node.text(), 'profile': VERSION})
    return links


def recovery_resolutions(decision, trace):
    """Resolve only failed identity discovery, never hide an observed conflict."""
    resolutions = []
    if decision['status'] != 'RESOLVED':
        return resolutions
    for failure in trace:
        if (failure.get('status') != 'UNRESOLVED' or failure.get('httpStatus') != 404
                or failure.get('reason') != 'CANDIDATE_SOURCE_LINK'
                or len(failure.get('candidateParts', [])) != 1
                or not any(o.get('kind') == 'IDENTITY' for o in failure.get('obligations', []))):
            continue
        candidate = failure['candidateParts'][0]
        proofs = {}
        for item in decision['ledger']:
            for record in item['records']:
                if record['candidate'] != candidate or record['sourceSha256'] != failure['sourceSha256']:
                    continue
                for proof in record.get('identityProofs', []):
                    if proof['sourceUrl'] != failure['url']:
                        proofs[digest(proof)] = proof
        if proofs:
            resolutions.append({'rule': 'EXACT_IDENTITY_REPLACES_MISSING_URL_V1',
                'failedTraceSha256': digest(failure), 'candidate': candidate,
                'identityProofs': [proofs[k] for k in sorted(proofs)]})
    return resolutions


def verify_discovery(payload, storage_root):
    """Rebuild search mappings from archived responses, not trusted JSON flags."""
    from product_mvp.evidence.archive import SourceArchive, ArchiveIntegrityError
    from product_mvp.fields.accessories.resolver import resolve, verify_captures
    archive = SourceArchive(storage_root / 'raw/merrill-runtime')
    manifest, policy = payload['manifest'], payload['sourcePolicy']
    try:
        for captured in manifest.get('discoveryCaptures', []):
            task = captured['task']
            primary_field = next(f for f in payload['fields']
                if f['sourceUrl'] == task['sourceUrl'] and f['sourceSha256'] == task['sourceSha256'])
            primary = archive.read(primary_field['sourceCapture']['archiveManifest'], max_bytes=8*1024*1024)
            candidates = {r['candidate'] for f in payload['fields'] for r in f['value'].get('records', [])}
            if task['queryCandidate'] not in candidates:
                return False
            rebuilt = search_tasks(primary, [{'candidatePart': task['queryCandidate']}], policy)
            if {k: v for k, v in task.items() if k != 'obligations'} not in rebuilt:
                return False
            doc = archive.read(captured['archiveManifest'], max_bytes=8*1024*1024)
            if (doc.requested_url != task['url'] or doc.requested_url != captured['requestedUrl']
                    or doc.final_url != captured['sourceUrl'] or doc.sha256 != captured['sourceSha256']
                    or doc.status_code != 200 or doc.content_type not in {'text/html', 'application/xhtml+xml'}
                    or not _allowed_url(doc.final_url, policy) or not _allowed_url(doc.requested_url, policy)
                    or result_links(doc, task['queryCandidate']) != captured['resultLinks']):
                return False
        scratch = {'rowId': payload['scope']['row_id'], 'partNumber': payload['scope']['part_number'],
            'identityStatus': 'EXACT', 'rowRunStatus': 'SUCCEEDED', 'fields': payload['fields']}
        scratch['accessoriesVerifiedCaptures'] = verify_captures(scratch, policy, storage_root)
        expected = recovery_resolutions(resolve(scratch, policy), manifest['trace'])
        if expected != manifest.get('recoveryResolutions', []):
            return False
        resolved = {r['failedTraceSha256'] for r in expected}
        # An unresolved retrieval cannot disappear from the terminal pending list.
        if any(digest(t) not in resolved and t not in manifest['pending']
               for t in manifest['trace'] if t.get('status') == 'UNRESOLVED'):
            return False
    except (OSError, ValueError, KeyError, TypeError, AttributeError, StopIteration, ArchiveIntegrityError):
        return False
    return True
