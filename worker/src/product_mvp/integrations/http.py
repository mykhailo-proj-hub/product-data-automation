from __future__ import annotations

import hashlib
import ipaddress
import socket
import time
from threading import Lock
from collections.abc import Callable, Iterable
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Protocol
from urllib.parse import urljoin, urlsplit

import httpx

from product_mvp.adapter_contract import SourceDocument


class SafeHttpError(RuntimeError):
    """Base class for deterministic network-policy failures."""


class UnsafeUrlError(SafeHttpError):
    pass


class ResponseTooLargeError(SafeHttpError):
    pass


class UnexpectedMimeTypeError(SafeHttpError):
    pass


class HttpStatusError(SafeHttpError):
    def __init__(self, message, *, status_code=None):
        super().__init__(message)
        self.status_code = status_code


class HostResolver(Protocol):
    def __call__(self, host: str) -> Iterable[str]:
        ...


def _normalize_host(host: str) -> str:
    value = host.rstrip(".").casefold()
    try:
        return value.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise UnsafeUrlError(f"Invalid internationalized host name: {host!r}") from exc


def _default_resolver(host: str) -> tuple[str, ...]:
    try:
        addresses = {
            item[4][0]
            for item in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        }
    except socket.gaierror as exc:
        raise UnsafeUrlError(f"Host cannot be resolved: {host}") from exc
    return tuple(sorted(addresses))


@dataclass(frozen=True, slots=True)
class DomainPolicy:
    allowed_hosts: frozenset[str]
    allowed_redirect_hosts: frozenset[str] = frozenset()
    allow_subdomains: bool = False
    allow_http: bool = False

    def __post_init__(self) -> None:
        if not self.allowed_hosts:
            raise ValueError("At least one allowed host is required")
        normalized_allowed = frozenset(_normalize_host(host) for host in self.allowed_hosts)
        normalized_redirects = frozenset(
            _normalize_host(host) for host in self.allowed_redirect_hosts
        )
        object.__setattr__(self, "allowed_hosts", normalized_allowed)
        object.__setattr__(self, "allowed_redirect_hosts", normalized_redirects)

    def host_allowed(self, host: str, *, redirect: bool = False) -> bool:
        normalized = _normalize_host(host)
        allowed = self.allowed_hosts | (self.allowed_redirect_hosts if redirect else frozenset())
        if normalized in allowed:
            return True
        return self.allow_subdomains and any(
            normalized.endswith(f".{parent}") for parent in allowed
        )


@dataclass(frozen=True, slots=True)
class HttpLimits:
    html_bytes: int = 10 * 1024 * 1024
    json_bytes: int = 10 * 1024 * 1024
    image_bytes: int = 25 * 1024 * 1024
    pdf_bytes: int = 100 * 1024 * 1024
    other_bytes: int = 10 * 1024 * 1024
    max_redirects: int = 5
    max_attempts: int = 3
    max_retry_after_seconds: float = 30.0

    def for_mime(self, mime_type: str) -> int:
        if mime_type in {"text/html", "application/xhtml+xml"}:
            return self.html_bytes
        if mime_type == "application/json" or mime_type.endswith("+json"):
            return self.json_bytes
        if mime_type.startswith("image/"):
            return self.image_bytes
        if mime_type == "application/pdf":
            return self.pdf_bytes
        return self.other_bytes


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _mime_matches(actual: str, expected: tuple[str, ...]) -> bool:
    return any(
        actual == item or (item.endswith("/*") and actual.startswith(item[:-1]))
        for item in expected
    )


def _is_public_address(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value.split("%", 1)[0])
    except ValueError as exc:
        raise UnsafeUrlError(f"Resolver returned a non-IP address: {value!r}") from exc
    return address.is_global


@dataclass(slots=True)
class SafeHttpClient:
    policy: DomainPolicy
    client: httpx.Client
    limits: HttpLimits = field(default_factory=HttpLimits)
    resolver: HostResolver = _default_resolver
    sleeper: Callable[[float], None] = time.sleep
    now: Callable[[], datetime] = _utc_now
    monotonic: Callable[[], float] = time.monotonic
    minimum_request_interval_seconds: float = 0.0
    _last_request_at: dict[str, float] = field(default_factory=dict, init=False)
    _throttle_lock: Lock = field(default_factory=Lock, init=False, repr=False)

    _REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})
    _RETRY_CODES = frozenset({429, 500, 502, 503, 504})

    def validate_url(self, url: str, *, redirect: bool = False) -> str:
        parsed = urlsplit(url)
        permitted_schemes = {"https"} | ({"http"} if self.policy.allow_http else set())
        if parsed.scheme.casefold() not in permitted_schemes:
            raise UnsafeUrlError(f"URL scheme is not allowed: {parsed.scheme!r}")
        if not parsed.hostname:
            raise UnsafeUrlError("URL must contain a host")
        if parsed.username is not None or parsed.password is not None:
            raise UnsafeUrlError("Credentials in URLs are forbidden")

        host = _normalize_host(parsed.hostname)
        if host == "localhost" or host.endswith(".localhost") or host.endswith(".local"):
            raise UnsafeUrlError(f"Local host is forbidden: {host}")
        if not self.policy.host_allowed(host, redirect=redirect):
            raise UnsafeUrlError(f"Host is outside the allowlist: {host}")

        default_port = 443 if parsed.scheme.casefold() == "https" else 80
        try:
            port = parsed.port
        except ValueError as exc:
            raise UnsafeUrlError("Invalid URL port") from exc
        if port not in {None, default_port}:
            raise UnsafeUrlError(f"Non-default port is forbidden: {port}")

        try:
            literal = ipaddress.ip_address(host)
        except ValueError:
            addresses = tuple(self.resolver(host))
            if not addresses:
                raise UnsafeUrlError(f"Host resolved to no addresses: {host}")
        else:
            addresses = (str(literal),)
        if not all(_is_public_address(address) for address in addresses):
            raise UnsafeUrlError(f"Host has a private or non-global address: {host}")
        return url

    def url_allowed_by_policy(self, url: str, *, redirect: bool = True) -> bool:
        """Check URL syntax/host only; downloading still performs DNS validation."""

        parsed = urlsplit(url)
        if parsed.scheme.casefold() not in ({"https"} | ({"http"} if self.policy.allow_http else set())):
            return False
        if not parsed.hostname or parsed.username is not None or parsed.password is not None:
            return False
        host = parsed.hostname.casefold().rstrip(".")
        if host == "localhost" or host.endswith(".localhost") or host.endswith(".local"):
            return False
        default_port = 443 if parsed.scheme.casefold() == "https" else 80
        try:
            if parsed.port not in {None, default_port}:
                return False
            return self.policy.host_allowed(parsed.hostname, redirect=redirect)
        except (UnsafeUrlError, ValueError):
            return False

    def validate_external_document(
        self,
        document: SourceDocument,
        *,
        expected_mime_types: tuple[str, ...],
    ) -> None:
        """Validate output from an optional rendered-browser implementation."""

        self.validate_url(document.requested_url)
        self.validate_url(
            document.final_url,
            redirect=document.final_url != document.requested_url,
        )
        mime = document.content_type.partition(";")[0].strip().casefold()
        if not mime or not _mime_matches(mime, expected_mime_types):
            raise UnexpectedMimeTypeError(f"Unexpected rendered MIME type: {mime!r}")
        if len(document.body) > self.limits.for_mime(mime):
            raise ResponseTooLargeError("Rendered response exceeds the MIME-specific limit")
        if hashlib.sha256(document.body).hexdigest() != document.sha256:
            raise SafeHttpError("Rendered response SHA-256 does not match its body")

    def get(
        self,
        url: str,
        *,
        expected_mime_types: tuple[str, ...],
        before_request: Callable[[str], None] | None = None,
        consume_bytes: Callable[[int], None] | None = None,
        before_body: Callable[[str, str, str], None] | None = None,
        max_response_bytes: int | None = None,
    ) -> SourceDocument:
        if max_response_bytes is not None and (type(max_response_bytes) is not int or max_response_bytes < 1):
            raise ValueError('max_response_bytes must be a positive integer')
        requested_url = url
        current_url = url
        redirects = 0

        while True:
            self.validate_url(current_url, redirect=redirects > 0)
            redirected_to: str | None = None

            for attempt in range(1, self.limits.max_attempts + 1):
                if before_request is not None:
                    before_request(current_url)
                try:
                    self._throttle(current_url)
                    request = self.client.build_request(
                        "GET",
                        current_url,
                        headers={"Accept-Encoding": "identity"},
                    )
                    response = self.client.send(request, stream=True)
                except httpx.TransportError as exc:
                    if attempt >= self.limits.max_attempts:
                        raise SafeHttpError(
                            f"Network request failed after {attempt} attempts"
                        ) from exc
                    self.sleeper(min(float(2 ** (attempt - 1)), 4.0))
                    continue

                with closing(response):
                    if response.status_code in self._RETRY_CODES:
                        if attempt >= self.limits.max_attempts:
                            raise HttpStatusError(
                                f"Retryable HTTP {response.status_code} persisted "
                                f"for {attempt} attempts"
                            )
                        self.sleeper(self._retry_delay(response, attempt))
                        continue

                    if response.status_code in self._REDIRECT_CODES:
                        location = response.headers.get("location")
                        if not location:
                            raise HttpStatusError(
                                f"HTTP {response.status_code} redirect has no Location"
                            )
                        redirects += 1
                        if redirects > self.limits.max_redirects:
                            raise UnsafeUrlError("Maximum redirect count exceeded")
                        redirected_to = urljoin(current_url, location)
                        self.validate_url(redirected_to, redirect=True)
                        break

                    if not 200 <= response.status_code < 300:
                        raise HttpStatusError(f"Unexpected HTTP status {response.status_code}", status_code=response.status_code)

                    mime = response.headers.get("content-type", "").partition(";")[0].strip().casefold()
                    if not mime or not _mime_matches(mime, expected_mime_types):
                        raise UnexpectedMimeTypeError(f"Unexpected MIME type: {mime!r}")
                    limit = self.limits.for_mime(mime)
                    if max_response_bytes is not None:
                        limit = min(limit, max_response_bytes)
                    content_length = response.headers.get("content-length")
                    if content_length:
                        try:
                            declared_length = int(content_length)
                        except ValueError as exc:
                            raise SafeHttpError("Invalid Content-Length response header") from exc
                        if declared_length < 0 or declared_length > limit:
                            raise ResponseTooLargeError(
                                f"Declared response size {declared_length} exceeds {limit}"
                            )

                    # Admission after redirects/MIME validation, before streaming.
                    # A rejected body must be closed, not consumed or retried.
                    if before_body is not None:
                        before_body(requested_url, str(response.url), mime)
                    body = bytearray()
                    try:
                        for chunk in response.iter_bytes():
                            if consume_bytes is not None:
                                consume_bytes(len(chunk))
                            body.extend(chunk)
                            if len(body) > limit:
                                raise ResponseTooLargeError(
                                    f"Response body exceeds the {limit}-byte limit"
                                )
                    except httpx.TransportError as exc:
                        raise SafeHttpError('Response body transfer failed') from exc
                    captured_at = self.now().astimezone(timezone.utc).isoformat()
                    return SourceDocument.from_bytes(
                        requested_url=requested_url,
                        final_url=str(response.url),
                        status_code=response.status_code,
                        content_type=mime,
                        body=bytes(body),
                        fetched_at=captured_at,
                        method="http_get",
                    )

            if redirected_to is None:
                raise AssertionError("Retry loop exited without response or redirect")
            current_url = redirected_to

    def _retry_delay(self, response: httpx.Response, attempt: int) -> float:
        raw = response.headers.get("retry-after", "").strip()
        delay: float | None = None
        if raw:
            try:
                delay = max(0.0, float(raw))
            except ValueError:
                try:
                    retry_at = parsedate_to_datetime(raw)
                    if retry_at.tzinfo is None:
                        retry_at = retry_at.replace(tzinfo=timezone.utc)
                    delay = max(0.0, (retry_at - self.now()).total_seconds())
                except (TypeError, ValueError, OverflowError):
                    delay = None
        if delay is None:
            delay = min(float(2 ** (attempt - 1)), 4.0)
        return min(delay, self.limits.max_retry_after_seconds)

    def _throttle(self, url: str) -> None:
        if self.minimum_request_interval_seconds <= 0:
            return
        host = (urlsplit(url).hostname or "").casefold()
        with self._throttle_lock:
            current = self.monotonic()
            previous = self._last_request_at.get(host)
            if previous is not None:
                wait = self.minimum_request_interval_seconds - (current - previous)
                if wait > 0:
                    self.sleeper(wait)
                    current = self.monotonic()
            self._last_request_at[host] = current
