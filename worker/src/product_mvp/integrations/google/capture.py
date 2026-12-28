"""Bounded read-only M01 capture with explicit Drive revision consistency."""
from __future__ import annotations

import hashlib
import json
import re
import queue
import socket
import threading
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

from product_mvp.inputs.intake.snapshot import IntakeCaptureError, build_intake_snapshot

MAX_RESPONSE_BYTES = 64 * 1024 * 1024
MAX_CAPTURE_ATTEMPTS = 2
CAPTURE_TIMEOUT_SECONDS = 120
# A timed-out DNS/header call may remain inside a third-party library until it
# returns. Bound those read-only daemon workers; never accumulate unbounded work.
_CAPTURE_SLOTS = threading.BoundedSemaphore(2)
METADATA_FIELDS = (
    "spreadsheetId,properties(title),"
    "sheets(properties(sheetId,title,hidden,sheetType))"
)
GRID_FIELDS = (
    "spreadsheetId,properties(title,locale,timeZone),"
    "sheets(properties(sheetId,title,index,hidden,sheetType,gridProperties(rowCount,columnCount)),"
    "merges,data(startRow,startColumn,rowMetadata(hiddenByUser,hiddenByFilter),"
    "columnMetadata(hiddenByUser,hiddenByFilter),rowData(values(userEnteredValue,effectiveValue,"
    "formattedValue,userEnteredFormat(numberFormat),effectiveFormat(numberFormat),"
    "dataValidation,note,hyperlink,textFormatRuns))))"
)


def _reader_from_credentials(settings: Any, *, deadline: float) -> Any:
    # Keep pure capture fixtures importable with the standard library. The
    # Reuse scope/file validation, but stream verification and refresh through
    # this transport: legacy verification's response.json() is not interruptible.
    import requests
    from .auth import USERINFO_URL, load_google_credentials
    from .sheets import GoogleSheetsApiReader
    timeout = min(settings.google_request_timeout_seconds, _remaining(deadline))
    credentials = load_google_credentials(settings.google_token_file, refresh=False,
                                          timeout_seconds=timeout)
    session = requests.Session()

    def refresh_request(url: str, method: str = "GET", body: Any = None,
                        headers: Any = None, **_: Any) -> Any:
        # OAuth refresh stays on Google's known token endpoints and checks the
        # deadline before every retry initiated by google-auth.
        endpoint = urlparse(url)
        if (endpoint.scheme != "https" or endpoint.netloc not in {"oauth2.googleapis.com", "accounts.google.com"}
                or endpoint.path not in {"/token", "/o/oauth2/token"}):
            raise IntakeCaptureError("GOOGLE_ACCESS_REQUIRED", "Unsupported Google authorization endpoint")
        payload = _read_json(session, url, {}, timeout, deadline=deadline,
                             method=method, body=body, headers=headers)
        return SimpleNamespace(status=200, data=json.dumps(payload).encode(), headers={})

    class CredentialSession:
        def get(self, url: str, **kwargs: Any) -> Any:
            _remaining(deadline)
            if credentials.expired or not credentials.valid:
                credentials.refresh(refresh_request)
            _remaining(deadline)
            headers = dict(kwargs.pop("headers", None) or {})
            credentials.apply(headers)
            return session.get(url, headers=headers, **kwargs)

        def close(self) -> None:
            session.close()

    adapter = CredentialSession()
    try:
        verified = _read_json(adapter, USERINFO_URL, {}, timeout, deadline=deadline)
        actual = str(verified.get("email", "")).strip().casefold()
        expected = settings.google_expected_email.strip().casefold()
        if not expected or actual != expected:
            raise IntakeCaptureError("GOOGLE_ACCESS_REQUIRED", "The authorized Google account does not match the configured account")
        return GoogleSheetsApiReader(adapter, timeout_seconds=timeout)
    except BaseException:
        adapter.close()
        raise


def _reference(value: str) -> tuple[str, int | None]:
    if not isinstance(value, str):
        raise ValueError
    value = value.strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{20,}", value):
        return value, None
    parsed = urlparse(value)
    if parsed.scheme not in {"https", "http"} or parsed.netloc.casefold() not in {"docs.google.com", "drive.google.com"}:
        raise ValueError
    match = re.fullmatch(r"/spreadsheets/(?:u/\d+/)?d/([A-Za-z0-9_-]{20,})(?:/.*)?", parsed.path)
    if not match:
        raise ValueError
    gids = {int(gid) for params in (parsed.query, parsed.fragment)
            for gid in parse_qs(params, keep_blank_values=True).get("gid", [])}
    if any(gid < 0 for gid in gids):
        raise ValueError
    if len(gids) > 1:
        raise IntakeCaptureError("CONFLICTING_SHEET_IDS", "Sheet IDs in the URL disagree")
    return match.group(1), next(iter(gids), None)


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise IntakeCaptureError("CAPTURE_TIMEOUT", "The read-only capture exceeded its acquisition time budget")
    return remaining


def _socket_for_response(response: Any) -> Any:
    """Require requests/urllib3's available-byte reader and live socket.

    These are transport capabilities, deliberately checked rather than falling
    back to iter_content, which may aggregate a drip feed indefinitely.
    urllib3 2.x exposes the connection or the HTTPResponse buffered socket.
    """
    raw = getattr(response, "raw", None)
    if not callable(getattr(raw, "read1", None)):
        raise IntakeCaptureError("UNBOUNDED_TRANSPORT", "Google transport cannot provide deadline-bounded streaming")
    candidates = [getattr(getattr(raw, "connection", None), "sock", None),
                  getattr(getattr(raw, "_connection", None), "sock", None)]
    try:
        candidates.append(raw._fp.fp.raw._sock)
    except AttributeError:
        pass
    for candidate in candidates:
        if all(callable(getattr(candidate, method, None)) for method in ("settimeout", "shutdown", "close")):
            return candidate
    raise IntakeCaptureError("UNBOUNDED_TRANSPORT", "Google transport cannot expose a deadline-controlled socket")


def _abort_socket(connection: Any) -> None:
    try:
        connection.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    finally:
        connection.close()


def _supervised(operation: Any, deadline: float) -> Any:
    """Bound caller latency even during account verification/header acquisition.

    The daemon performs read-only work. If a library stalls before exposing its
    socket, its late result is discarded; the worker's deadline checks close its
    reader when it unblocks. Active body sockets also have an abort watchdog.
    """
    completed: queue.Queue = queue.Queue(maxsize=1)
    slots = _CAPTURE_SLOTS
    if not slots.acquire(blocking=False):
        raise IntakeCaptureError("CAPTURE_BUSY", "Capture workers are occupied; wait for an earlier read to finish")

    def run() -> None:
        try:
            completed.put((True, operation()))
        except BaseException as exc:
            completed.put((False, exc))
        finally:
            slots.release()

    try:
        threading.Thread(target=run, name="m01-readonly-capture", daemon=True).start()
    except BaseException:
        slots.release()
        raise
    try:
        success, result = completed.get(timeout=_remaining(deadline))
    except queue.Empty:
        raise IntakeCaptureError("CAPTURE_TIMEOUT", "The read-only capture exceeded its acquisition time budget") from None
    _remaining(deadline)
    if success:
        return result
    raise result


def _read_json(session: Any, url: str, params: dict[str, str], timeout: int,
               *, deadline: float, revision: bool = False, method: str = "GET",
               body: Any = None, headers: Any = None) -> dict[str, Any]:
    response = None
    watchdog = None
    expired = threading.Event()
    try:
        remaining = _remaining(deadline)
        # Compact JSON: Google's default indentation alone pushed a real
        # 1 506 x 100 sheet (P029) from 28 to 73 MiB, past the 64 MiB bound.
        options = {"params": {**params, "prettyPrint": "false"}, "timeout": (min(5, remaining), min(timeout, remaining)),
                   "stream": True, "allow_redirects": False}
        if headers is not None:
            options["headers"] = headers
        response = (session.get(url, **options) if method.upper() == "GET"
                    else session.request(method, url, data=body, **options))
        _remaining(deadline)
        if revision and response.status_code == 403:
            # Drive API disabled or no Drive metadata scope: the caller may fall
            # back to a weaker double read; a 401 (bad token) never does.
            raise IntakeCaptureError("REVISION_METADATA_FORBIDDEN",
                                     "Drive file metadata is not available to this project or token")
        if response.status_code in {401, 403}:
            code = "REVISION_METADATA_ACCESS_REQUIRED" if revision else "GOOGLE_ACCESS_REQUIRED"
            message = ("Read-only Drive file metadata access is required to establish source consistency"
                       if revision else "Google spreadsheet read access is required")
            raise IntakeCaptureError(code, message)
        if response.status_code != 200:
            raise IntakeCaptureError("GOOGLE_READ_FAILED", "Google could not complete the read-only capture")
        length = response.headers.get("Content-Length")
        if length is not None and int(length) > MAX_RESPONSE_BYTES:
            raise IntakeCaptureError("RESPONSE_TOO_LARGE", "The complete Google response exceeds 64 MiB")
        connection = _socket_for_response(response)

        def expire() -> None:
            expired.set()
            _abort_socket(connection)

        watchdog = threading.Timer(_remaining(deadline), expire)
        watchdog.daemon = True
        watchdog.start()
        chunks = bytearray()
        while True:
            # read1 returns available bytes instead of filling a 64 KiB chunk.
            # The socket watchdog also interrupts chunk-header/decompression
            # aggregation inside the pinned HTTP stack at the absolute deadline.
            remaining = _remaining(deadline)
            # At EOF urllib3 may have released/closed the socket while decoded
            # bytes remain buffered. Drain that local buffer without touching a
            # closed socket; read1 on a closed raw response cannot read network.
            if not getattr(response.raw, "closed", False):
                connection.settimeout(min(timeout, remaining))
            chunk = response.raw.read1(65536, decode_content=True)
            _remaining(deadline)
            if not chunk:
                break
            if len(chunks) + len(chunk) > MAX_RESPONSE_BYTES:
                raise IntakeCaptureError("RESPONSE_TOO_LARGE", "The complete Google response exceeds 64 MiB")
            chunks.extend(chunk)
        payload = json.loads(chunks)
        _remaining(deadline)
        if not isinstance(payload, dict):
            raise ValueError
        return payload
    except IntakeCaptureError:
        raise
    except Exception:
        if expired.is_set():
            raise IntakeCaptureError("CAPTURE_TIMEOUT", "The read-only capture exceeded its acquisition time budget") from None
        _remaining(deadline)
        raise IntakeCaptureError("GOOGLE_READ_FAILED", "Google returned no usable complete capture") from None
    finally:
        if watchdog is not None:
            watchdog.cancel()
        if response is not None:
            response.close()


def _revision(session: Any, spreadsheet_id: str, timeout: int, deadline: float) -> dict[str, Any]:
    value = _read_json(session, f"https://www.googleapis.com/drive/v3/files/{quote(spreadsheet_id, safe='')}",
                       {"fields": "id,version,modifiedTime,trashed", "supportsAllDrives": "true"},
                       timeout, deadline=deadline, revision=True)
    if (value.get("id") != spreadsheet_id or not isinstance(value.get("version"), str)
            or not value["version"] or not isinstance(value.get("modifiedTime"), str)
            or not value["modifiedTime"] or type(value.get("trashed")) is not bool):
        raise IntakeCaptureError("REVISION_METADATA_UNAVAILABLE", "Google returned no usable source revision metadata")
    if value["trashed"]:
        raise IntakeCaptureError("SOURCE_TRASHED", "The source spreadsheet is in Trash")
    return {"version": value["version"], "modifiedTime": value["modifiedTime"], "trashed": False}


def _revision_or_none(session: Any, spreadsheet_id: str, timeout: int, deadline: float) -> dict[str, Any] | None:
    try:
        return _revision(session, spreadsheet_id, timeout, deadline)
    except IntakeCaptureError as exc:
        if exc.code == "REVISION_METADATA_FORBIDDEN":
            return None
        raise


def _content_revision(payload: dict[str, Any]) -> dict[str, Any]:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return {"version": "content-sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
            "method": "DOUBLE_READ"}


def capture_google_intake(settings: Any, reference: str, *, header_row: int = 1,
                          sheet_id: int | None = None) -> dict[str, Any]:
    deadline = time.monotonic() + CAPTURE_TIMEOUT_SECONDS
    return _supervised(lambda: _capture_google_intake(settings, reference, header_row=header_row,
                                                     sheet_id=sheet_id, deadline=deadline), deadline)


def _capture_google_intake(settings: Any, reference: str, *, header_row: int,
                           sheet_id: int | None, deadline: float) -> dict[str, Any]:
    """Capture at most twice; an unstable attempt is discarded in its entirety.

    Existing credentials and verified account are reused. No scopes are added.
    Drive version checks detect edits; they do not claim to lock Google Sheets.
    Temporary fallback (owner decision 2026-11-01): while Drive metadata is
    forbidden (Drive API disabled), the same grid is read twice and accepted
    only if both reads are identical. An edit reverted between the reads goes
    unnoticed; the weaker method is recorded in the coherence proof.
    """
    if not settings.google_enabled:
        raise IntakeCaptureError("GOOGLE_DISABLED", "Google integration is disabled")
    if type(header_row) is not int or header_row < 1:
        raise IntakeCaptureError("INVALID_HEADER_ROW", "Header row must be a positive integer")
    if sheet_id is not None and (type(sheet_id) is not int or sheet_id < 0):
        raise IntakeCaptureError("INVALID_SHEET_ID", "Sheet ID must be a nonnegative integer")
    try:
        spreadsheet_id, preferred_sheet_id = _reference(reference)
    except (ValueError, AttributeError):
        raise IntakeCaptureError("INVALID_REFERENCE", "Provide a Google Sheets URL or spreadsheet ID") from None
    if sheet_id is not None and preferred_sheet_id is not None and sheet_id != preferred_sheet_id:
        raise IntakeCaptureError("CONFLICTING_SHEET_IDS", "The URL and explicit sheet ID disagree")
    selected_id = sheet_id if sheet_id is not None else preferred_sheet_id
    try:
        reader = _reader_from_credentials(settings, deadline=deadline)
    except IntakeCaptureError:
        raise
    except Exception:
        _remaining(deadline)
        raise IntakeCaptureError("GOOGLE_ACCESS_REQUIRED", "Verified Google read access is unavailable") from None
    try:
        with reader:
            for attempt in range(MAX_CAPTURE_ATTEMPTS):
                before = _revision_or_none(reader._session, spreadsheet_id, reader._timeout_seconds, deadline)
                grid_url = f"https://sheets.googleapis.com/v4/spreadsheets/{quote(spreadsheet_id, safe='')}"
                metadata = _read_json(reader._session, grid_url,
                                      {"includeGridData": "false", "fields": METADATA_FIELDS},
                                      reader._timeout_seconds, deadline=deadline)
                try:
                    if metadata["spreadsheetId"] != spreadsheet_id:
                        raise ValueError
                    sheets = [sheet["properties"] for sheet in metadata["sheets"]]
                    candidates = [sheet for sheet in sheets if not sheet.get("hidden")
                                  and sheet.get("sheetType", "GRID") == "GRID"]
                    if selected_id is None:
                        if len(candidates) != 1:
                            raise IntakeCaptureError("SHEET_SELECTION_REQUIRED", "Select the product sheet explicitly")
                        selected = candidates[0]
                    else:
                        matches = [sheet for sheet in sheets if sheet["sheetId"] == selected_id]
                        if len(matches) != 1:
                            raise IntakeCaptureError("SHEET_NOT_FOUND", "The selected sheet is unavailable")
                        selected = matches[0]
                    target = selected["sheetId"]
                    title = selected["title"]
                    if type(target) is not int or not isinstance(title, str) or not title:
                        raise ValueError
                    if selected.get("sheetType", "GRID") != "GRID":
                        raise IntakeCaptureError("UNSUPPORTED_SHEET", "A product grid sheet is required")
                except IntakeCaptureError:
                    raise
                except (TypeError, KeyError, ValueError, AttributeError):
                    raise IntakeCaptureError("INVALID_GRID_RESPONSE", "Google returned invalid sheet metadata") from None
                quoted_title = "'" + title.replace("'", "''") + "'"
                grid_error = None
                try:
                    payload = _read_json(reader._session, grid_url,
                                         {"includeGridData": "true", "fields": GRID_FIELDS,
                                          "ranges": quoted_title}, reader._timeout_seconds, deadline=deadline)
                except IntakeCaptureError as exc:
                    if exc.code != "GOOGLE_READ_FAILED":
                        raise
                    # A concurrent rename may invalidate the selected title.
                    # Check the revision before deciding whether to retry it.
                    grid_error = exc
                if before is None:
                    if grid_error is not None:
                        raise grid_error
                    second = _read_json(reader._session, grid_url,
                                        {"includeGridData": "true", "fields": GRID_FIELDS,
                                         "ranges": quoted_title}, reader._timeout_seconds, deadline=deadline)
                    after = _content_revision(second)
                    if _content_revision(payload) != after:
                        if attempt + 1 == MAX_CAPTURE_ATTEMPTS:
                            raise IntakeCaptureError("SOURCE_CHANGED", "The source changed during capture; read it again")
                        continue
                else:
                    after = _revision(reader._session, spreadsheet_id, reader._timeout_seconds, deadline)
                if before is not None and before != after:
                    if attempt + 1 == MAX_CAPTURE_ATTEMPTS:
                        raise IntakeCaptureError("SOURCE_CHANGED", "The source changed during capture; read it again")
                    continue
                if grid_error is not None:
                    raise grid_error
                result = build_intake_snapshot(payload, spreadsheet_id=spreadsheet_id,
                                               sheet_id=target, header_row=header_row, revision=after,
                                               captured_at=datetime.now(UTC).isoformat())
                _remaining(deadline)
                if result["source"]["title"] != title:
                    raise IntakeCaptureError("INVALID_GRID_RESPONSE", "The returned sheet does not match the selected metadata")
                loading = any(issue.get("retryable") for issue in result["issues"])
                if loading and attempt + 1 < MAX_CAPTURE_ATTEMPTS:
                    continue
                result["coherence"] = {"verified": True, "method": ("DRIVE_VERSION_BEFORE_AFTER" if before is not None
                                                                     else "DOUBLE_READ_CONTENT_MATCH"),
                                       "before": before, "after": after,
                                       "attempts": attempt + 1, "lockingClaimed": False}
                result["loadingRetryExhausted"] = loading
                return result
    except IntakeCaptureError:
        raise
    except Exception:
        raise IntakeCaptureError("GOOGLE_READ_FAILED", "Google could not complete the read-only capture") from None
    raise IntakeCaptureError("SOURCE_CHANGED", "No consistent source capture was obtained")
