"""Current exact-row claim authority backed only by server-retained HTML bytes.

No fetch, write, arbitrary imported file path, corrections or whole-page quote
fallback. Unsupported extraction/locator forms remain unavailable for approval.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from pathlib import Path
from urllib.parse import urlsplit

from product_mvp.collection.html_extract import (
    DOM_VERSION, VERSION as EXTRACTOR_VERSION, HtmlExtractionOptions, _DOM, _Limit, _decode, html_extract,
)
from product_mvp.evidence.archive import ArchiveIntegrityError
from product_mvp.evidence.retained import ARCHIVE_STORES, _read_archive, resolve_retained_document
from product_mvp.operator.agent_text import AgentTextError, CLAIM_KEYS, digest
from product_mvp.operator.source_applicability import FACT_VERSION, options as reviewed_options
from product_mvp.operator.source_binding import binding
from product_mvp.operator.source_review import source_options

VERSION = 'IMPORTED_AI_TEXT_RETAINED_HTML_V1'
SUPPORTED_METHOD = 'm02_html_extract_v2'
BLOCKING_EXTRACTION_GAPS = frozenset(('DECODING_REPLACEMENTS', 'UNKNOWN_DECLARED_ENCODING',
    'NON_TEXT_ENCODING_REJECTED', 'UNSUPPORTED_HTML_ENCODING', 'NON_SCALAR_UNICODE_REPAIRED',
    'INVALID_UNICODE_CHARACTER_REFERENCE_REPAIRED', 'HTML_BYTE_LIMIT', 'HTML_PARSE_FAILURE'))
EXCLUDED_FACTS = frozenset(('Category', 'Google Product Category', 'Image', 'Images', 'Datasheets',
    'Manuf Link', 'Keywords', 'Attributes', 'Accessories'))


_QUOTE_READ_MEMO = ContextVar('retained_html_quote_read_memo', default=None)
_MAX_MEMO_BODY_BYTES = 8 * 1024 * 1024


class _ReadMemo:
    def __init__(self):
        self.parsed = {}
        self.quotes = {}
        self.nodes = {}
        self.lexical = {}
        self.body_bytes = 0


@contextmanager
def retained_quote_read_scope():
    """Retain only parsing results within one export readback."""
    token = _QUOTE_READ_MEMO.set(_ReadMemo())
    try:
        yield
    finally:
        _QUOTE_READ_MEMO.reset(token)


def _parent_current(base, row, fact):
    key = fact.get('sourceTargetKey')
    target = base.get('reviewTargets', {}).get(key, {})
    event = base.get('currentDecisions', {}).get(key, {})
    return (target.get('kind') == 'SOURCE_APPLICABILITY' and target.get('rowId') == row['rowId']
        and target.get('canApprove') is True and target.get('sourceSha256') == fact.get('sourceSha256')
        and target.get('sourceUrl') == fact.get('sourceUrl') and event.get('action') == 'APPROVE'
        and event.get('revisionSha256') == target.get('revisionSha256')
        and event.get('decisionId') == fact.get('sourceApprovalId'))


def claim_resolver(base, storage_root):
    """Return a resolver for a current decorated authoritative base report.

    Re-evaluate current approvals/binding and reread retained bytes on *each*
    call, including calls made through an already-created resolver. The caller
    must load base from its trusted transaction snapshot, never proposal JSON.

    The supported locator is exactly the approved fact's original sourceMethod
    (method for ordinary FIELD evidence), currently m02_html_extract_v2 with an
    optional existing '; review=...' suffix. sourceId is the canonical decimal
    string of the positive sourceCapture.sourceId. quote must occur verbatim in
    that fact's approved excerpt AND one nonhidden, non-UI, explicitly closed
    text/dom observation reproduced by the stock inert HTML extractor. No case
    or whitespace normalization, guessed CSS locator, PDF, or script fallback.

    Returns the agent_text/AgentTextAuthority live evidence contract including
    the complete current source fact. Missing or changed evidence raises
    AgentTextError and never returns quoteVerified=False as an approval signal.
    """
    root = Path(storage_root)

    def resolve(claim):
        try:
            return _resolve(base, root, claim)
        except AgentTextError:
            raise
        except (KeyError, TypeError, ValueError, OSError, ArchiveIntegrityError) as exc:
            raise AgentTextError('IMPORTED_TEXT_RETAINED_EVIDENCE_UNAVAILABLE') from exc

    return resolve


def terminology_resolver(storage_root):
    """Verify a definition on the hostname of an already approved exact-item claim."""
    root = Path(storage_root)

    def resolve(term, source_url):
        try:
            source = urlsplit(source_url or '')
            target = urlsplit(term['sourceUrl'])
            if (not source.hostname or target.hostname != source.hostname
                    or target.scheme not in {'https', 'http'} or target.username is not None):
                return False
        except ValueError:
            return False
        for store in ARCHIVE_STORES:
            try:
                document = _read_archive(root / store, term['archiveManifest'])
            except (OSError, ValueError, TypeError, KeyError, ArchiveIntegrityError):
                continue
            if (document.final_url == term['sourceUrl'] and document.sha256 == term['sourceSha256']
                    and document.status_code == 200
                    and document.content_type.split(';', 1)[0].strip().lower() in {'text/html', 'application/xhtml+xml'}):
                return _retained_quote(document, term['quote']) is not None
        return False

    return resolve


def _resolve(base, root, claim):
    if (not isinstance(claim, dict) or set(claim) != CLAIM_KEYS
            or any(not isinstance(v, str) or not v.strip() for v in claim.values())
            or claim['projectId'] != base['projectId'] or claim['sourceBinding'] != digest(binding(base))):
        raise AgentTextError('IMPORTED_TEXT_EVIDENCE_BINDING_INVALID')
    rows = [r for r in base['rows'] if r['rowId'] == claim['rowId']]
    if len(rows) != 1:
        raise AgentTextError('IMPORTED_TEXT_EVIDENCE_ROW_INVALID')
    row = rows[0]
    stopped = any(event.get('action') in {'STOP', 'REJECT'}
        and base.get('reviewTargets', {}).get(key, {}).get('kind') in {'RUN', 'ROW'}
        and base['reviewTargets'][key].get('rowId') in (None, row['rowId'])
        for key, event in base.get('currentDecisions', {}).items())
    if (row.get('identityStatus') != 'EXACT' or row.get('rowRunStatus') != 'SUCCEEDED'
            or row.get('status') == 'HOLD' or stopped
            or any(f.get('claimStatus') == 'CONFLICT' for f in row.get('fields', []))):
        raise AgentTextError('IMPORTED_TEXT_EVIDENCE_ROW_BLOCKED')
    ordinary, _, _, identity_current = source_options(base, row)
    facts = {**ordinary, **reviewed_options(base, row)}
    fact = facts.get(claim['factId'])
    if (not fact or fact.get('name') in EXCLUDED_FACTS or fact.get('sourceSha256') != claim['sourceSha256']
            or not isinstance(fact.get('excerpt'), str) or claim['quote'] not in fact['excerpt']):
        raise AgentTextError('IMPORTED_TEXT_EVIDENCE_FACT_INVALID')
    if 'sentenceOffsets' in fact.get('descriptionNode', {}):
        from product_mvp.fields.automatic import conflict_fields
        if 'Description' in conflict_fields(base, row):
            raise AgentTextError('IMPORTED_TEXT_DESCRIPTION_SOURCE_CONFLICT')
    if fact.get('method') == FACT_VERSION:
        if not _parent_current(base, row, fact):
            raise AgentTextError('IMPORTED_TEXT_SOURCE_APPROVAL_CHANGED')
        locator = fact.get('sourceMethod')
    else:
        if not identity_current:
            raise AgentTextError('IMPORTED_TEXT_IDENTITY_APPROVAL_REQUIRED')
        locator = fact.get('method')
    if (not isinstance(locator, str) or claim['locator'] != locator
            or not (locator == SUPPORTED_METHOD or locator.startswith(SUPPORTED_METHOD + '; review='))):
        raise AgentTextError('IMPORTED_TEXT_LOCATOR_UNSUPPORTED_OR_CHANGED')
    capture = fact.get('sourceCapture')
    if (not isinstance(capture, dict) or type(capture.get('sourceId')) is not int or capture['sourceId'] <= 0
            or claim['sourceId'] != str(capture['sourceId'])):
        raise AgentTextError('IMPORTED_TEXT_SOURCE_ID_CHANGED')
    document = resolve_retained_document(root, fact)
    if document.sha256 != claim['sourceSha256'] or document.content_type.split(';', 1)[0].strip().lower() not in {'text/html', 'application/xhtml+xml'}:
        raise AgentTextError('IMPORTED_TEXT_RETAINED_SOURCE_UNSUPPORTED')
    prefix = fact.get('reviewedPrefix')
    if prefix is not None:
        from product_mvp.collection.reviewed_description import replay_reviewed_description
        from product_mvp.inputs.al30_scope import in_al30_scope
        matched_prefix = replay_reviewed_description(document)
        if (fact.get('method') != FACT_VERSION or not in_al30_scope(base, row)
                or (row['rowId'], row.get('partNumber')) != ('runtime-row-31', '2003')
                or matched_prefix != {**prefix, 'rawText': fact['excerpt']}):
            raise AgentTextError('IMPORTED_TEXT_REVIEWED_PREFIX_CHANGED')
        return {**deepcopy(claim), 'current': True, 'quoteVerified': True,
                'sourceBytes': document.body, 'retainedText': fact['excerpt'], 'source': deepcopy(fact)}
    # Approval, locator and archive integrity above are checked on every claim.
    matched = _retained_quote(document, claim['quote'])
    if matched is None:
        raise AgentTextError('IMPORTED_TEXT_QUOTE_NOT_IN_RETAINED_FACT_CAPTURE')
    if 'descriptionNode' in fact or locator.endswith('; review=DESCRIPTION_NODE_V1'):
        from product_mvp.operator.description_nodes import replay_node
        memo = _QUOTE_READ_MEMO.get()
        key = (document.sha256, EXTRACTOR_VERSION, DOM_VERSION, document.final_url)
        cache = memo.nodes if memo and key in memo.parsed else {}
        if fact.get('method') != FACT_VERSION or not replay_node(base, row, fact, document, cache):
            raise AgentTextError('IMPORTED_TEXT_DESCRIPTION_NODE_CHANGED')
        matched = fact['excerpt']
    return {**deepcopy(claim), 'current': True, 'quoteVerified': True,
            'sourceBytes': document.body, 'retainedText': matched, 'source': deepcopy(fact)}


def _retained_quote(document, quote):
    memo = _QUOTE_READ_MEMO.get()
    # The URL influences extracted links and is part of the capture input.
    capture_key = (document.sha256, EXTRACTOR_VERSION, DOM_VERSION, document.final_url)
    quote_key = (capture_key, quote)
    extraction = None
    if memo is not None:
        if quote_key in memo.quotes:
            return memo.quotes[quote_key]
        extraction = memo.parsed.get(capture_key)
        if extraction is None and memo.body_bytes + len(document.body) > _MAX_MEMO_BODY_BYTES:
            memo = None
    if extraction is None:
        extraction = html_extract(document.body, {'sha256': document.sha256, 'sourceUrl': document.final_url}, VERSION)
        if memo is not None:
            memo.parsed[capture_key] = extraction
            memo.body_bytes += len(document.body)
    matched = _match_quote(document, extraction, quote, memo, capture_key)
    if memo is not None:
        memo.quotes[quote_key] = matched
    return matched


def _match_quote(document, extraction, quote, memo, capture_key):
    if any(gap['code'] in BLOCKING_EXTRACTION_GAPS for gap in extraction['gaps']):
        raise AgentTextError('IMPORTED_TEXT_EXTRACTION_UNAVAILABLE')
    # An observation's own visibility does not cover hidden/UI descendants.
    # Reject that entire observation rather than guessing which characters came
    # from them. A separate safe leaf observation may still prove the quote.
    safe_nodes = {}
    for node in reversed(extraction['dom']['nodes']):
        safe_nodes[node['nodeId']] = (not node.get('hiddenSignals')
            and node.get('tag') not in {'script', 'style', 'noscript', 'template', 'nav', 'header',
                                       'footer', 'form', 'button', 'input', 'select'}
            and node.get('attributes', {}).get('role') not in {'navigation', 'menu', 'banner', 'contentinfo'}
            and all(safe_nodes.get(child, False) for child in node['childNodeIds']))
    nodes = {node['nodeId']: node for node in extraction['dom']['nodes']}
    microdata = []
    matched = None
    for observation in extraction['observations']:
        channel = observation.get('channel')
        locator = observation.get('locator', {})
        node_id = locator.get('nodeId')
        text = observation.get('rawText')
        if (channel not in {'text', 'dom', 'microdata'} or observation.get('hiddenSignals')
                or observation.get('contentRole') != 'CANDIDATE_SOURCE_CONTENT'
                or locator.get('endStatus') != 'EXPLICIT_END_TAG'
                or not safe_nodes.get(node_id, False)
                or not isinstance(text, str) or quote not in text):
            continue
        if channel in {'text', 'dom'}:
            matched = text
            break
        node = nodes[node_id]
        if (node['tag'] not in {'meta', 'link', 'data', 'time'}
                and not {'content', 'value', 'datetime', 'resource', 'href', 'src'}.intersection(node['attributes'])):
            microdata.append((node_id, text))
    if matched is None and microdata:
        # Verify the whole observation against lexical text from the exact retained node.
        dom = memo.lexical.get(capture_key) if memo is not None else None
        if dom is None:
            decoded, _ = _decode(document.body, extraction['captureRef'].get('declaredEncoding'))
            dom = _DOM(decoded, HtmlExtractionOptions.from_value(extraction['options']), boundary_text=True)
            try:
                dom.feed(decoded)
                dom.close()
                dom.finish()
            except (_Limit, ValueError, AssertionError, RecursionError) as error:
                raise AgentTextError('IMPORTED_TEXT_EXTRACTION_UNAVAILABLE') from error
            if memo is not None:
                memo.lexical[capture_key] = dom
        matched = next((text for node_id, text in microdata
                        if node_id < len(dom.nodes) and text == dom.text(node_id)), None)
    return matched
