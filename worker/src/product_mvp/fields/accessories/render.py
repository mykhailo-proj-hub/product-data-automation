"""Isolated actual browser acquisition, not semantic approval or hidden repair.

All browser HTTP is fulfilled from frozen primary bytes or SafeHttpClient.
Only a source-declared information tab may be clicked. Rendered DOM has its
own typed archive and is not an original manufacturer HTTP response.
"""
from datetime import datetime, timezone
import re
from urllib.parse import urldefrag, urljoin

from product_mvp.fields.accessories.html import _sound, parse_html
from product_mvp.fields.accessories.source_dom import read_only_discovery_url, dom_for
from product_mvp.adapter_contract import SourceDocument
from product_mvp.fields.box_qty import _allowed_url, digest
from product_mvp.evidence.archive import SourceArchive, ArchiveIntegrityError
from product_mvp.integrations.http import SafeHttpError

VERSION = 'ACCESSORIES_RENDERED_TAB_V1'
DOM_MIME = 'application/vnd.product-mvp.rendered-html'
CAP = 8 * 1024 * 1024


def _identity(body, url, part):
    native = parse_html(body, part, url)
    return bool(native and native.get('pagePart') == part
                and not any('IDENTITY' in i for i in native.get('issues', []))
                and any(i.get('part') == part and i.get('ownerKind', 'PAGE') == 'PAGE'
                        for i in native.get('identities', [])))


def tab_task(primary, part_number):
    if not _identity(primary.body, primary.final_url, part_number):
        return None
    try:
        dom = dom_for(primary)
    except (ValueError, UnicodeError):
        return None
    if dom.malformed or len(dom.stack) != 1 or any(n.malformed for n in dom.nodes):
        return None
    tabs = [n for n in dom.nodes if n.tag == 'a' and n.attrs.get('role') == 'tab'
            and n.text().casefold() in {'accessories', 'compatible accessories'}]
    if len(tabs) != 1 or not all(_sound(n) for n in [tabs[0], *tabs[0].descendants()]):
        return None
    tab = tabs[0]
    target = tab.attrs.get('aria-controls', '')
    if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,100}', target) or tab.attrs.get('href') != '#'+target:
        return None
    panels = [n for n in dom.nodes if n.attrs.get('id') == target]
    if len(panels) != 1 or panels[0].attrs.get('role') != 'tabpanel':
        return None
    resources = []
    for n in dom.nodes:
        kind = 'script' if n.tag == 'script' and n.attrs.get('src') else (
            'stylesheet' if n.tag == 'link' and n.attrs.get('rel') == 'stylesheet' else None)
        if kind:
            resources.append({'url': urljoin(primary.final_url, n.attrs.get('src') or n.attrs.get('href', '')),
                              'type': kind, 'locator': n.locator()})
    return {'version': VERSION, 'partNumber': part_number, 'sourceUrl': primary.final_url,
            'sourceSha256': primary.sha256, 'locator': tab.locator(), 'target': '#'+target,
            'selector': '[role="tab"][aria-controls="'+target+'"]', 'resources': resources}


def _visible_panel(document, target):
    dom = dom_for(document)
    panels = [n for n in dom.nodes if n.attrs.get('id') == target[1:]]
    return (len(panels) == 1 and panels[0].attrs.get('role') == 'tabpanel'
            and _sound(panels[0]) and not dom.malformed and len(dom.stack) == 1)


def capture_tab(*, primary, part_number, source_policy, http, storage_root, timeout_ms=10000,
                before_request=None, consume_bytes=None):
    from playwright.sync_api import sync_playwright, Error
    if type(timeout_ms) is not int or not 100 <= timeout_ms <= 30000:
        raise ValueError('Invalid browser timeout')
    result = {'version': VERSION, 'partNumber': part_number, 'engine': 'chromium', 'browserVersion': None,
              'status': 'UNRESOLVED', 'eligibleForSReview': False, 'issues': [], 'actions': [],
              'requests': [], 'original': None, 'before': None, 'after': None, 'task': None,
              'attempts': 0, 'bytes': 0}
    raw = SourceArchive(storage_root / 'raw/merrill-runtime')
    rendered = SourceArchive(storage_root / 'raw/accessories-rendered')

    def reference(doc, archive):
        saved = archive.archive(doc)
        return {'archiveManifest': saved.manifest_path, 'sourceSha256': doc.sha256,
                'sourceUrl': doc.final_url, 'mimeType': doc.content_type}

    def finish():
        result['issues'] = sorted(set(result['issues']))
        result['captureSha256'] = digest(result)
        return result

    if (http.client.auth is not None or http.client.cookies or any(
            key in http.client.headers for key in ('authorization', 'cookie', 'proxy-authorization'))):
        result['issues'].append('ANONYMOUS_HTTP_CLIENT_REQUIRED'); return finish()
    if (primary.status_code != 200 or primary.content_type not in {'text/html', 'application/xhtml+xml'}
            or not _allowed_url(primary.final_url, source_policy)
            or not _allowed_url(primary.requested_url, source_policy)
            or not read_only_discovery_url(primary.final_url)
            or not read_only_discovery_url(primary.requested_url) or len(primary.body) > CAP):
        result['issues'].append('PRIMARY_POLICY_INVALID'); return finish()
    try:
        captured_at = datetime.fromisoformat(primary.fetched_at.replace('Z', '+00:00'))
        if captured_at.tzinfo is None or not 0 <= (http.now() - captured_at).total_seconds() <= 86400:
            raise ValueError('STALE_PRIMARY')
    except (TypeError, ValueError):
        result['issues'].append('PRIMARY_FRESHNESS_UNVERIFIED'); return finish()
    task = tab_task(primary, part_number)
    try:
        result['original'] = reference(primary, raw)
    except ArchiveIntegrityError:
        result['issues'].append('PRIMARY_INTEGRITY_FAILED'); return finish()
    result['task'] = task
    if task is None:
        result['issues'].append('EXACT_SOURCE_BOUND_TAB_REQUIRED'); return finish()
    allowed = {x['url']: x['type'] for x in task['resources']}
    responses = {primary.final_url: primary}
    result['bytes'] = len(primary.body)

    def attempt(url):
        if (result['attempts'] >= 40 or not _allowed_url(url, source_policy)
                or not read_only_discovery_url(url) or url not in allowed):
            raise SafeHttpError('UNAUTHORIZED_RENDER_REQUEST')
        result['attempts'] += 1
        if before_request is not None:
            before_request(url)

    def consume(size):
        result['bytes'] += size
        if result['bytes'] > 96 * 1024 * 1024:
            raise SafeHttpError('RENDER_BYTE_LIMIT')
        if consume_bytes is not None:
            consume_bytes(size)

    def route_request(route):
        request = route.request
        url = urldefrag(request.url)[0]
        record = {'url': url, 'method': request.method, 'resourceType': request.resource_type, 'status': 'BLOCKED'}
        result['requests'].append(record)
        if request.resource_type in {'image', 'font', 'media'} and request.method == 'GET':
            record['status'] = 'EXCLUDED_NON_FACTUAL_ASSET'; route.abort(); return
        try:
            if (request.method != 'GET' or (url != primary.final_url and allowed.get(url) != request.resource_type)
                    or (url == primary.final_url and request.resource_type != 'document')
                    or request.frame.parent_frame is not None):
                raise SafeHttpError('NON_INFORMATION_REQUEST')
            if url not in responses:
                mime = ('application/javascript', 'text/javascript') if request.resource_type == 'script' else ('text/css',)
                responses[url] = http.get(url, expected_mime_types=mime, before_request=attempt,
                                          consume_bytes=consume, max_response_bytes=CAP)
            doc = responses[url]
            record.update(status='FULFILLED', capture=reference(doc, raw))
            route.fulfill(status=200, content_type=doc.content_type, body=doc.body)
        except (SafeHttpError, ValueError):
            result['issues'].append('BLOCKED_REQUIRED_REQUEST'); route.abort()

    def snapshot(page):
        body = page.content().encode('utf-8')
        if len(body) > CAP:
            raise ValueError('RENDER_DOM_LIMIT')
        consume(len(body))
        doc = SourceDocument.from_bytes(requested_url=primary.final_url, final_url=page.url,
            status_code=200, content_type=DOM_MIME, body=body,
            fetched_at=http.now().isoformat(), method='BROWSER_DOM')
        return doc, reference(doc, rendered)

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                result['browserVersion'] = browser.version
                context = browser.new_context(service_workers='block', accept_downloads=False, permissions=[])
                # HTTP routing is not a guard for UDP/QUIC or arbitrary worker
                # realms. Those capabilities are not needed by this tab profile.
                context.add_init_script("""(() => {
                    for (const name of ['RTCPeerConnection', 'webkitRTCPeerConnection',
                                        'WebTransport', 'Worker', 'SharedWorker']) {
                        Object.defineProperty(globalThis, name, {configurable: false, writable: false,
                            value: function() { throw new Error('Unsupported acquisition capability'); }});
                    }
                })();""")
                context.route('**/*', route_request)
                context.route_web_socket('**/*', lambda socket: (result['issues'].append('WEBSOCKET_BLOCKED'), socket.close()))
                page = context.new_page()
                context.on('page', lambda new: (result['issues'].append('POPUP_BLOCKED'), new.close()))
                page.set_default_timeout(timeout_ms)
                page.goto(primary.final_url, wait_until='load')
                before, result['before'] = snapshot(page)
                if page.url != primary.final_url or not _identity(before.body, before.final_url, part_number):
                    raise ValueError('IDENTITY_CHANGED')
                current_task = tab_task(before, part_number)
                if current_task is None or any(current_task[k] != task[k] for k in ('selector', 'target')):
                    raise ValueError('INFORMATION_TAB_CHANGED')
                action = {'kind': 'OPEN_INFORMATION_TAB', 'target': task['target'], 'identityBefore': part_number,
                          'identityAfter': None, 'status': 'STARTED'}
                result['actions'].append(action)
                if page.locator(task['selector']).count() != 1:
                    raise ValueError('AMBIGUOUS_TAB')
                page.locator(task['selector']).click()
                page.locator(task['target']).wait_for(state='visible')
                page.wait_for_load_state('networkidle')
                after, result['after'] = snapshot(page)
                if page.url != primary.final_url or not _identity(after.body, after.final_url, part_number):
                    raise ValueError('IDENTITY_CHANGED')
                if not _visible_panel(after, task['target']):
                    raise ValueError('PANEL_NOT_VISIBLE')
                action.update(status='CAPTURED', identityAfter=part_number)
                if not result['issues']:
                    result['status'] = 'CAPTURED'
            finally:
                browser.close()
    except (Error, ValueError, SafeHttpError) as exc:
        result['issues'].append(str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
    return finish()


def verify_capture(capture, storage_root, source_policy):
    """Integrity/type/binding replay only; not a completeness or approval gate."""
    try:
        if (capture['version'] != VERSION or capture['status'] != 'CAPTURED' or capture['issues']
                or capture['eligibleForSReview'] is not False or capture['engine'] != 'chromium'
                or not capture['browserVersion']
                or capture['captureSha256'] != digest({k: v for k, v in capture.items() if k != 'captureSha256'})):
            return False
        raw = SourceArchive(storage_root / 'raw/merrill-runtime')
        rendered = SourceArchive(storage_root / 'raw/accessories-rendered')
        def read(ref, archive, mime):
            doc = archive.read(ref['archiveManifest'], max_bytes=CAP)
            if (doc.sha256 != ref['sourceSha256'] or doc.final_url != ref['sourceUrl']
                    or doc.content_type != ref['mimeType'] or doc.content_type not in mime
                    or doc.status_code != 200 or not _allowed_url(doc.final_url, source_policy)
                    or not _allowed_url(doc.requested_url, source_policy)
                    or not read_only_discovery_url(doc.final_url) or not read_only_discovery_url(doc.requested_url)):
                raise ValueError('CAPTURE_CHANGED')
            return doc
        primary = read(capture['original'], raw, {'text/html', 'application/xhtml+xml'})
        task = tab_task(primary, capture['partNumber'])
        if task != capture['task'] or task is None:
            return False
        for key in ('before', 'after'):
            doc = read(capture[key], rendered, {DOM_MIME})
            if (doc.final_url != primary.final_url or doc.method != 'BROWSER_DOM'
                    or not _identity(doc.body, doc.final_url, capture['partNumber'])):
                return False
            if key == 'before':
                current_task = tab_task(doc, capture['partNumber'])
                if current_task is None or any(current_task[k] != task[k] for k in ('selector', 'target')):
                    return False
            elif not _visible_panel(doc, task['target']):
                return False
        expected = {'kind': 'OPEN_INFORMATION_TAB', 'target': task['target'], 'identityBefore': capture['partNumber'],
                    'identityAfter': capture['partNumber'], 'status': 'CAPTURED'}
        if capture['actions'] != [expected]:
            return False
        allowed = {r['url']: r['type'] for r in task['resources']}
        expected_requests = {primary.final_url, *allowed}
        observed_requests = set()
        for request in capture['requests']:
            if request['status'] == 'EXCLUDED_NON_FACTUAL_ASSET':
                if request['resourceType'] not in {'image', 'font', 'media'} or request['method'] != 'GET':
                    return False
                continue
            if request['status'] != 'FULFILLED' or request['method'] != 'GET':
                return False
            if request['url'] == primary.final_url:
                if request['resourceType'] != 'document' or request['capture'] != capture['original']:
                    return False
            elif allowed.get(request['url']) != request['resourceType']:
                return False
            doc = read(request['capture'], raw, {'text/html','application/xhtml+xml','text/css','application/javascript','text/javascript'})
            if doc.requested_url != request['url'] or doc.final_url != request['url']:
                return False
            observed_requests.add(request['url'])
        if expected_requests != observed_requests:
            return False
    except (KeyError, ValueError, TypeError, OSError, ArchiveIntegrityError):
        return False
    return True
