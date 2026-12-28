"""Tavily executor for the injected ``SearchExecutor`` contract (PAR-Q02, M02 §4.2.10).

Paid fallback only after the free on-site cascade: one request, restricted to the
manufacturer's official domains, never a general web search. There is no
automatic retry; an outcome that may already have been charged is reported as
such so the coordinator reconciles instead of dispatching again. The API key is
read from a secret file and never appears in envelopes, evidence or errors.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path
from typing import Callable, Protocol

import httpx

from .contracts import fail
from .http_transport import UnsafeUrlError, validate_url

VERSION = 'M02_TAVILY_EXECUTOR_V1'
ENDPOINT = 'https://api.tavily.com/search'
MAX_RESULTS = 10
MAX_RESPONSE_BYTES = 2_000_000
_DOMAIN = re.compile(r'(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}\Z')


class SearchNotSent(RuntimeError):
    """The request never reached the provider; nothing was charged."""


class SearchRejected(RuntimeError):
    """The provider answered with a definite refusal (bad key, plan or rate limit)."""

    def __init__(self, status: int):
        super().__init__(f'Tavily refused the search with HTTP {status}')
        self.status = status


class SearchOutcomeUnknown(RuntimeError):
    """The request may have been charged; reconcile, do not retry blindly."""


class SearchResponseInvalid(RuntimeError):
    """A charged response arrived but cannot be used."""


class RestrictedEvidenceSink(Protocol):
    """Access-controlled storage owned by the coordinator; returns an opaque ref."""
    def retain(self, kind: str, payload: bytes) -> dict: ...


def read_api_key(path: Path | str) -> str:
    value = Path(path).read_text(encoding='utf-8').strip()
    if not value or len(value) > 256 or any(c.isspace() for c in value):
        raise ValueError('Tavily API key file is empty or malformed')
    return value


def official_domains(scope) -> list[str]:
    domains = scope.get('officialDomains') if isinstance(scope, dict) else None
    if (not isinstance(domains, list) or not 1 <= len(domains) <= 20
            or not all(isinstance(d, str) and _DOMAIN.fullmatch(d) for d in domains)):
        fail('SEARCH_SCOPE_REQUIRED',
             'Paid search needs the manufacturer official domains; general web search is not allowed.')
    return list(domains)


def _in_scope(host: str, domains: list[str]) -> bool:
    return any(host == d or host.endswith('.' + d) for d in domains)


def search_query(request: dict) -> str:
    part = request['originalTerms']['partText']
    return ' '.join(f'"{t.strip()}"' if t == part else t.strip() for t in request['queryTerms'])


class TavilySearchExecutor:
    def __init__(self, *, api_key_file: Path | str, sink: RestrictedEvidenceSink,
                 client: httpx.Client | None = None, timeout_seconds: float = 20.0,
                 clock: Callable[[], dt.datetime] | None = None):
        self._key_file = Path(api_key_file)
        self._sink = sink
        self._client = client or httpx.Client(timeout=timeout_seconds, follow_redirects=False)
        self._clock = clock or (lambda: dt.datetime.now(dt.timezone.utc))

    def search(self, request: dict) -> dict:
        if not isinstance(request, dict) or request.get('format') != 'M02_SEARCH_REQUEST_V1':
            fail('INVALID_SEARCH_REQUEST', 'Expected an M02_SEARCH_REQUEST_V1 envelope.')
        domains = official_domains(request.get('scope'))
        body = {'query': search_query(request), 'search_depth': 'basic', 'max_results': MAX_RESULTS,
                'include_domains': domains, 'include_domains_mode': 'restrict', 'exact_match': True,
                'include_answer': False, 'include_raw_content': False, 'include_images': False,
                'auto_parameters': False, 'include_usage': True}
        payload = json.dumps(body, ensure_ascii=False, sort_keys=True).encode('utf-8')
        request_ref = self._sink.retain('SEARCH_REQUEST', payload)
        headers = {'authorization': 'Bearer ' + read_api_key(self._key_file),
                   'content-type': 'application/json'}
        try:
            response = self._client.post(ENDPOINT, content=payload, headers=headers)
        except httpx.ConnectError:
            raise SearchNotSent('Tavily could not be reached; nothing was sent') from None
        except httpx.HTTPError:
            raise SearchOutcomeUnknown('Tavily request outcome is unknown; reconcile before any retry') from None
        if response.status_code >= 500:
            raise SearchOutcomeUnknown(f'Tavily answered HTTP {response.status_code}; outcome unknown')
        if response.status_code != 200:
            raise SearchRejected(response.status_code)
        raw = response.content
        if len(raw) > MAX_RESPONSE_BYTES:
            raise SearchResponseInvalid('Tavily response exceeds the retained size bound')
        evidence_ref = self._sink.retain('SEARCH_RESPONSE', raw)
        try:
            data = json.loads(raw)
            results = data['results']
            if not isinstance(results, list):
                raise TypeError
        except (ValueError, KeyError, TypeError):
            raise SearchResponseInvalid('Tavily response is not a search result document') from None

        candidates, dropped = [], 0
        for index, item in enumerate(results[:MAX_RESULTS]):
            try:
                url = validate_url(item.get('url') if isinstance(item, dict) else None)
            except UnsafeUrlError:
                dropped += 1
                continue
            if not _in_scope(url.host, domains):
                dropped += 1
                continue
            candidates.append({
                'addressRef': self._sink.retain('SEARCH_CANDIDATE_URL', url.exact_url.encode('utf-8')),
                'rank': index + 1, 'safeUrl': url.safe_url,
                'title': item.get('title') if isinstance(item.get('title'), str) else None,
                'locator': {'resultIndex': index, 'providerResultId': item.get('id')}})
        credits = (data.get('usage') or {}).get('credits') if isinstance(data.get('usage'), dict) else None
        full = len(results) >= MAX_RESULTS
        return {'searchId': request['searchId'], 'queryTerms': request['queryTerms'],
                'providerRef': request['providerRef'], 'executorVersion': VERSION,
                'searchedAt': self._clock().astimezone(dt.timezone.utc).isoformat().replace('+00:00', 'Z'),
                'restrictedEvidenceRef': evidence_ref, 'restrictedRequestRef': request_ref,
                'complete': not full, 'remainingUnknown': full, 'paginationCursor': None,
                'candidates': candidates, 'droppedOutOfScope': dropped,
                'providerUsage': {'credits': credits} if isinstance(credits, (int, float)) else {'credits': None, 'unknown': True}}
