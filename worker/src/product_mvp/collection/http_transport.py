"""One explicitly permitted HTTPS hop; no redirects, retries, cookies or proxies.

The coordinator, not this module, verifies grant currency and reserves durable
resources. Exact URLs are restricted data. Public diagnostics use ``safe_url``.
Only response payload bytes are counted here (including content coding); TLS and
HTTP framing overhead is not part of the collection byte quota.
"""
from __future__ import annotations

import hashlib
import http.client
import io
import ipaddress
import math
import queue
import re
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from urllib.parse import quote, unquote, urlsplit, urlunsplit

from .item_data import CONTENT_TYPE, wire_request


class TransportError(RuntimeError):
    """Safe diagnostic; stream accounting remains available after failures."""


class TlsCertificateVerificationFailed(TransportError):
    """Closed provenance from verified TLS wrapping, before any HTTP request."""
    code = "TLS_CERTIFICATE_VERIFICATION_FAILED"

    def __init__(self):
        super().__init__(self.code)


class UnsafeUrlError(TransportError):
    pass


class DeadlineExceeded(TransportError):
    pass


class ByteLimitExceeded(TransportError):
    pass


class UnsupportedMethod(TransportError):
    pass


_PERCENT = re.compile(r"%(?![0-9a-fA-F]{2})")
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")


def redact_url(url: str, *, hash_variant: bool = True, address_sha256: str | None = None) -> str:
    """Keep query values in restricted storage. Shopify variant IDs identify a page."""
    try:
        parts = urlsplit(url)
        query = []
        for item in parts.query.split("&") if parts.query else ():
            key, sep, value = item.partition("=")
            if (hash_variant and unquote(key) == "variant" and parts.path.startswith('/products/')
                    and re.fullmatch(r'(?:[0-9]{1,30}|sha256-[0-9a-f]{64})', value)):
                if address_sha256 and re.fullmatch(r'[0-9a-f]{64}', address_sha256):
                    query.append(f"variant=sha256-{address_sha256}")
                elif value.isascii() and value.isdecimal():
                    query.append(f"variant=sha256-{hashlib.sha256(value.encode('ascii')).hexdigest()}")
                else:
                    query.append("variant=[REDACTED]")
            else:
                query.append(key + "=[REDACTED]" if sep else "[REDACTED]")
        # Never retain credentials, including in a preview of an invalid URL.
        authority = parts.netloc.rsplit("@", 1)[-1]
        safe = urlunsplit((parts.scheme, authority, parts.path, "&".join(query), ""))
        if "?" in url.split("#", 1)[0] and not parts.query:
            safe += "?"
        return safe
    except (ValueError, UnicodeError):
        return "[INVALID_URL]"


@dataclass(frozen=True, slots=True)
class ValidatedUrl:
    exact_url: str = field(repr=False)
    host: str
    target: str = field(repr=False)
    safe_url: str


def validate_url(url: str) -> ValidatedUrl:
    """Strict syntax validation, independent of grant/source-role decisions."""
    if not isinstance(url, str) or len(url) > 16384:
        raise UnsafeUrlError("Invalid or oversized acquisition URL")
    if any(ord(c) <= 32 or ord(c) == 127 for c in url) or "\\" in url:
        raise UnsafeUrlError("Whitespace, controls and backslashes are forbidden in URLs")
    try:
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.netloc or not parsed.hostname:
            raise UnsafeUrlError("Only absolute HTTPS URLs are supported")
        if parsed.fragment:
            raise UnsafeUrlError("Acquisition URLs must not contain fragments")
        if "@" in parsed.netloc or "%" in parsed.netloc:
            raise UnsafeUrlError("Credentials or escaped authority are forbidden")
        if parsed.port not in (None, 443):
            raise UnsafeUrlError("Only the default HTTPS port is supported")
        raw_host = parsed.hostname
        if raw_host.endswith("."):
            raise UnsafeUrlError("Trailing-dot authority is ambiguous")
        host = raw_host.encode("idna").decode("ascii").lower()
        try:
            literal = ipaddress.ip_address(host)
        except ValueError:
            if len(host) > 253 or not all(_HOST_LABEL.fullmatch(p) for p in host.split(".")):
                raise UnsafeUrlError("Invalid DNS hostname")
            expected = raw_host
            if host == "localhost" or host.endswith((".localhost", ".local")):
                raise UnsafeUrlError("Local hostnames are forbidden")
        else:
            require_public_ip(str(literal))
            expected = f"[{raw_host}]" if literal.version == 6 else raw_host
        if parsed.netloc.lower() not in (expected.lower(), (expected + ":443").lower()):
            raise UnsafeUrlError("Ambiguous HTTPS authority")
        if _PERCENT.search(parsed.path + parsed.query):
            raise UnsafeUrlError("Invalid percent encoding in acquisition URL")
        path = quote(parsed.path or "/", safe="/%:@!$&'()*+,;=-._~")
        query = quote(parsed.query, safe="/%?:@!$&'()*+,;=-._~")
        target = path + ("?" + query if "?" in url else "")
        authority = f"[{host}]" if ":" in host else host
        exact = "https://" + authority + target
        return ValidatedUrl(exact, host, target, redact_url(exact))
    except (ValueError, UnicodeError):
        raise UnsafeUrlError("Invalid HTTPS URL authority") from None


def require_public_ip(value: str) -> str:
    try:
        if "%" in value:
            raise ValueError
        address = ipaddress.ip_address(value)
    except (ValueError, TypeError):
        raise UnsafeUrlError("Resolver returned an invalid IP address") from None
    if (not address.is_global or address.is_multicast or address.is_reserved
            or address.is_unspecified or address.is_loopback or address.is_link_local
            or (address.version == 6 and (address.ipv4_mapped or address.sixtofour or address.teredo))):
        raise UnsafeUrlError("Private, special or non-global network address is forbidden")
    return str(address)


@dataclass(frozen=True, slots=True)
class DispatchPermit:
    """Internal single-use handoff from the trusted grant/reservation coordinator.

    This type is not a client request schema and does not confer authority by
    itself. The caller must persist dispatch intent before constructing it.
    ``deadline_monotonic`` is shared by all hops of an attempt.
    """
    url: str = field(repr=False)
    grant_ref: str
    reservation_ref: str
    attempt_id: str
    byte_limit: int
    deadline_monotonic: float
    method: str = "GET"
    item_site: Mapping | None = None
    _used: bool = field(default=False, init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def claim(self) -> None:
        with self._lock:
            if self._used:
                raise TransportError("Dispatch permit has already been consumed")
            if not all(isinstance(v, str) and v for v in
                       (self.grant_ref, self.reservation_ref, self.attempt_id)):
                raise TransportError("Explicit grant, reservation and attempt references are required")
            if type(self.byte_limit) is not int or self.byte_limit < 0:
                raise TransportError("Reserved byte allowance must be a nonnegative integer")
            if (type(self.deadline_monotonic) not in (int, float)
                    or not math.isfinite(self.deadline_monotonic)):
                raise TransportError("A finite attempt deadline is required")
            if self.method == "POST":
                # Never a general POST: the item-data module alone derives the path
                # and the body, from this address and its installed description.
                try:
                    wire_request(self.url, self.item_site)
                except ValueError:
                    raise UnsupportedMethod("Transport supports POST only for a verified item-data address") from None
            elif self.method not in ("GET", "HEAD"):
                raise UnsupportedMethod("Transport supports only GET and HEAD")
            object.__setattr__(self, "_used", True)


def _resolve(host: str) -> tuple[str, ...]:
    return tuple(sorted({item[4][0] for item in socket.getaddrinfo(
        host, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)}))


# A timed-out system resolver cannot be cancelled. Bound the number of daemon
# resolver calls so unresponsive DNS cannot create unbounded threads on retries.
_DNS_SLOTS = threading.BoundedSemaphore(8)


def _remaining(deadline: float, monotonic: Callable[[], float]) -> float:
    value = deadline - monotonic()
    if value <= 0:
        raise DeadlineExceeded("HTTP attempt total deadline exceeded")
    return value


def _bounded_resolve(host, resolver, deadline, monotonic):
    remaining = _remaining(deadline, monotonic)
    if not _DNS_SLOTS.acquire(timeout=remaining):
        raise DeadlineExceeded("DNS capacity wait exceeded attempt deadline")
    result: queue.Queue = queue.Queue(maxsize=1)

    def run():
        try:
            result.put((True, tuple(resolver(host))))
        except Exception:
            result.put((False, ()))
        finally:
            _DNS_SLOTS.release()

    threading.Thread(target=run, name="m02-dns", daemon=True).start()
    try:
        success, addresses = result.get(timeout=_remaining(deadline, monotonic))
    except queue.Empty:
        raise DeadlineExceeded("DNS resolution exceeded attempt deadline") from None
    _remaining(deadline, monotonic)
    if not success or not addresses:
        raise TransportError("Public DNS resolution failed")
    # Reject a mixed answer, rather than silently choosing the public member.
    return tuple(require_public_ip(address) for address in addresses)


class _DeadlineReader(io.RawIOBase):
    def __init__(self, sock, deadline, monotonic, owner):
        self.sock, self.deadline, self.monotonic = sock, deadline, monotonic
        self.owner = owner
        self.header_phase = True
        self.header_bytes = 0

    def readable(self):
        return True

    def readinto(self, buffer):
        self.sock.settimeout(_remaining(self.deadline, self.monotonic))
        # Unbuffered header/framing readline avoids reading payload beyond its
        # reserved allowance while trying to find the end of a header line.
        size = self.sock.recv_into(buffer)
        if self.header_phase:
            self.header_bytes += size
            if self.header_bytes > 65536:
                raise TransportError("Response header parsing exceeded 65536 bytes")
        return size

    def read(self, size=-1):
        # HTTPResponse._safe_read(2) expects file-style reads that fill the
        # requested framing bytes or reach EOF. A single socket recv is allowed
        # to return a shorter fragment, including a lone CR before its LF.
        if size < 0:
            raise TransportError("Unbounded wire reads are unsupported")
        result = bytearray(size)
        offset = 0
        while offset < size:
            count = self.readinto(memoryview(result)[offset:])
            if count == 0:
                break
            offset += count
        return bytes(result[:offset])

    def read1(self, size=-1):
        # Payload reads must retain one-recv semantics: fill-style reads could
        # wait for more payload instead of returning already observed bytes.
        # The caller supplies a size within the remaining reserved allowance.
        if size < 0:
            raise TransportError("Unbounded wire reads are unsupported")
        if size == 0:
            return b""
        result = bytearray(size)
        count = self.readinto(result)
        return bytes(result[:count])

    def close(self):
        if not self.closed:
            super().close()
            self.owner.reader_closed()


class _DeadlineSocket:
    """http.client adapter: every underlying read receives the remaining time."""
    def __init__(self, sock, deadline, monotonic):
        self.sock, self.deadline, self.monotonic = sock, deadline, monotonic
        self.readers = []
        self.close_requested = False

    def makefile(self, mode):
        if mode != "rb":
            raise ValueError("Only binary response streams are supported")
        reader = _DeadlineReader(self.sock, self.deadline, self.monotonic, self)
        self.readers.append(reader)
        return reader

    def sendall(self, data):
        self.sock.settimeout(_remaining(self.deadline, self.monotonic))
        self.sock.sendall(data)
        _remaining(self.deadline, self.monotonic)

    def close(self):
        self.close_requested = True
        self.reader_closed()

    def reader_closed(self):
        # Match socket.makefile lifetime: HTTPConnection closes its socket on
        # Connection: close, while HTTPResponse still owns the response file.
        if self.close_requested and all(reader.closed for reader in self.readers):
            self.sock.close()

    def abort(self):
        self.sock.close()


class _PinnedConnection(http.client.HTTPConnection):
    default_port = http.client.HTTPS_PORT  # keep `:443` out of the Host header

    def __init__(self, host, address, deadline, monotonic, socket_factory, tls_context):
        super().__init__(host, 443, timeout=_remaining(deadline, monotonic))
        self.address, self.deadline, self.monotonic = address, deadline, monotonic
        self.socket_factory, self.tls_context = socket_factory, tls_context

    def connect(self):
        family = socket.AF_INET6 if ":" in self.address else socket.AF_INET
        raw = self.socket_factory(family, socket.SOCK_STREAM)
        secured = None
        try:
            raw.settimeout(_remaining(self.deadline, self.monotonic))
            # A numeric IP is supplied to the actual socket, never the hostname.
            raw.connect((self.address, 443))
            self._check_peer(raw)
            raw.settimeout(_remaining(self.deadline, self.monotonic))
            try:
                secured = self.tls_context.wrap_socket(raw, server_hostname=self.host)
            except ssl.SSLCertVerificationError:
                raise TlsCertificateVerificationFailed() from None
            self._check_peer(secured)
            _remaining(self.deadline, self.monotonic)
            self.sock = _DeadlineSocket(secured, self.deadline, self.monotonic)
            self._transport_socket = self.sock
        except BaseException:
            (secured or raw).close()
            raise

    def _check_peer(self, sock):
        actual = require_public_ip(sock.getpeername()[0])
        if actual != self.address:
            raise UnsafeUrlError("Connected address differs from the pinned public address")


_RETAIN_HEADERS = frozenset({
    "content-type", "content-length", "content-encoding", "content-language",
    "etag", "last-modified", "vary", "cache-control", "expires", "date", "age",
    "retry-after", "location", "accept-ranges", "content-range",
})
_REQUEST_HEADERS = frozenset({
    "accept", "accept-language", "user-agent", "if-none-match", "if-modified-since",
    "cache-control", "range", "if-range",
})


@dataclass(frozen=True, slots=True)
class ResponseMetadata:
    status: int
    headers: tuple[tuple[str, str], ...]
    requested_url: str = field(repr=False)
    actual_url: str = field(repr=False)
    safe_url: str
    connected_ip: str
    exact_location: str | None = field(default=None, repr=False)
    content_length: int | None = None
    body_absent_reason: str | None = None


class HttpResponseStream:
    """Context-managed, single-consumer stream retaining content-encoded bytes."""
    def __init__(self, connection, response, metadata, permit, deadline, monotonic):
        self.metadata, self._connection, self._response = metadata, connection, response
        self._permit, self._deadline, self._monotonic = permit, deadline, monotonic
        self._byte_limit = permit.byte_limit
        self.transferred_bytes = 0
        self.complete = metadata.body_absent_reason is not None or metadata.content_length == 0
        self.truncated = False
        self.closed = False
        self._iterated = False

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()

    def close(self):
        if not self.closed:
            self.closed = True
            self.truncated = not self.complete
            self._response.close()
            self._connection.close()

    def constrain_byte_limit(self, limit: int):
        """Tighten a reservation after MIME/signature inspection; never enlarge."""
        if type(limit) is not int or limit < 0 or limit > self._byte_limit:
            raise ValueError('Stream byte limit can only decrease')
        self._byte_limit = limit

    def iter_bytes(self, chunk_size: int = 65536) -> Iterator[bytes]:
        if type(chunk_size) is not int or not 1 <= chunk_size <= 262144:
            raise ValueError("Chunk size must be 1..262144 bytes")
        if self._iterated or self.closed:
            raise TransportError("Response stream is closed or already consumed")
        self._iterated = True
        if self.complete:
            self.close()
            return
        try:
            while True:
                _remaining(self._deadline, self._monotonic)
                remaining = self._byte_limit - self.transferred_bytes
                if remaining <= 0:
                    # Do not probe one byte beyond the reservation, even to see EOF.
                    self.truncated = True
                    raise ByteLimitExceeded("Response reached reserved byte allowance without proven EOF")
                block = self._response.read1(min(chunk_size, remaining))
                if not block:
                    if self._response.length not in (None, 0):
                        raise TransportError("HTTP body ended before declared Content-Length")
                    self.complete = True
                    return
                self.transferred_bytes += len(block)
                # Account observed bytes even when a deadline expires on this read.
                if self._monotonic() >= self._deadline:
                    self.truncated = True
                    raise DeadlineExceeded("HTTP attempt total deadline exceeded")
                if self._response.length == 0:
                    self.complete = True
                yield block
                if self.complete:
                    return
        except TransportError:
            self.truncated = not self.complete
            raise
        except (TimeoutError, socket.timeout):
            self.truncated = not self.complete
            raise DeadlineExceeded("HTTP body exceeded attempt deadline") from None
        except (OSError, http.client.HTTPException, ValueError):
            self.truncated = not self.complete
            raise TransportError("HTTP body stream failed") from None
        finally:
            self.close()


class SingleHopHttpTransport:
    def __init__(self, *, timeout_seconds: float = 30.0,
                 resolver: Callable[[str], Iterable[str]] = _resolve,
                 monotonic: Callable[[], float] = time.monotonic,
                 socket_factory=socket.socket, tls_context=None):
        if (type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds)
                or not 0 < timeout_seconds <= 30):
            raise ValueError("HTTP timeout must be finite, positive and no greater than 30 seconds")
        context = tls_context if tls_context is not None else ssl.create_default_context()
        if context.verify_mode != ssl.CERT_REQUIRED or not context.check_hostname:
            raise ValueError("TLS certificate and original hostname verification are mandatory")
        self.timeout_seconds, self.resolver, self.monotonic = timeout_seconds, resolver, monotonic
        self.socket_factory, self.tls_context = socket_factory, context

    def open(self, permit: DispatchPermit, *, headers: Mapping[str, str] | None = None) -> HttpResponseStream:
        if not isinstance(permit, DispatchPermit):
            raise TransportError("An explicit internal dispatch permit is required")
        permit.claim()
        deadline = min(permit.deadline_monotonic, self.monotonic() + self.timeout_seconds)
        _remaining(deadline, self.monotonic)
        if self.tls_context.verify_mode != ssl.CERT_REQUIRED or not self.tls_context.check_hostname:
            raise TransportError("TLS certificate and hostname verification are mandatory")
        url = validate_url(permit.url)
        request_headers = {"user-agent": "ProductMvpCollector", "accept-encoding": "identity", "connection": "close"}
        for key, value in (headers or {}).items():
            if (not isinstance(key, str) or key.lower() not in _REQUEST_HEADERS
                    or not isinstance(value, str) or len(value) > 8192
                    or any(ord(c) < 32 or ord(c) > 126 for c in value)):
                raise TransportError("Unsupported or unsafe request header")
            request_headers[key.lower()] = value
        try:
            literal = ipaddress.ip_address(url.host)
        except ValueError:
            addresses = _bounded_resolve(url.host, self.resolver, deadline, self.monotonic)
        else:
            addresses = (require_public_ip(str(literal)),)
        # A failed address is a failed dispatch: no hidden address fallback/retry.
        connection = _PinnedConnection(url.host, addresses[0], deadline, self.monotonic,
                                       self.socket_factory, self.tls_context)
        try:
            if permit.method == "POST":
                target, body = wire_request(url.exact_url, permit.item_site)
                connection.request("POST", target, body=body, headers=request_headers | {"content-type": CONTENT_TYPE})
            else:
                connection.request(permit.method, url.target, headers=request_headers)
            response = connection.getresponse()
            _remaining(deadline, self.monotonic)
            for reader in connection._transport_socket.readers:
                reader.header_phase = False
            if response.status < 200:
                raise TransportError("Protocol upgrades and informational final responses are unsupported")
            pairs = response.getheaders()
            # stdlib already limits line length/count; also bound retained headers.
            if sum(len(k) + len(v) for k, v in pairs) > 65536:
                raise TransportError("Response headers exceed the transport bound")
            lengths = [v.strip() for k, v in pairs if k.lower() == "content-length"]
            encodings = [v.strip().lower() for k, v in pairs if k.lower() == "transfer-encoding"]
            if lengths and (len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,20}", lengths[0])):
                raise TransportError("Ambiguous or invalid Content-Length")
            if encodings and (len(encodings) != 1 or encodings[0] != "chunked" or lengths):
                raise TransportError("Unsupported or ambiguous HTTP transfer framing")
            locations = [v for k, v in pairs if k.lower() == "location"]
            if len(locations) > 1:
                raise TransportError("Ambiguous redirect Location")
            retained = tuple((k.lower(), redact_url(v) if k.lower() == "location" else v)
                             for k, v in pairs if k.lower() in _RETAIN_HEADERS)
            absent = ("HEAD" if permit.method == "HEAD" else
                      "STATUS_BODYLESS" if response.status in (204, 304) else
                      "EMPTY_BODY" if lengths == ["0"] else None)
            metadata = ResponseMetadata(response.status, retained, permit.url, url.exact_url,
                                        url.safe_url, addresses[0], locations[0] if locations else None,
                                        int(lengths[0]) if lengths else None, absent)
            return HttpResponseStream(connection, response, metadata, permit, deadline, self.monotonic)
        except TransportError:
            connection.close()
            if hasattr(connection, "_transport_socket"):
                connection._transport_socket.abort()
            raise
        except (TimeoutError, socket.timeout):
            connection.close()
            if hasattr(connection, "_transport_socket"):
                connection._transport_socket.abort()
            raise DeadlineExceeded("HTTPS request exceeded attempt deadline") from None
        except (OSError, http.client.HTTPException, ValueError):
            connection.close()
            if hasattr(connection, "_transport_socket"):
                connection._transport_socket.abort()
            raise TransportError("HTTPS connection or response failed") from None
        except BaseException:
            connection.close()
            if hasattr(connection, "_transport_socket"):
                connection._transport_socket.abort()
            raise
