"""Explicit Sheets write transport, separate from the read-only M01 client.

No discovery, Drive, OAuth consent, account lookup or implicit retry occurs
here. The writeback service owns send intent and outcome reconciliation.
"""
import re
from urllib.parse import urlencode
from product_mvp.integrations.google.writeback_policy import (
    LEGACY, TEST_MVP, require_profile_scopes, validate_profile, validate_test_targets)


def grid_get_params(ranges, include_grid_data, fields):
    return {'ranges': ranges, 'includeGridData': 'true' if include_grid_data else 'false', 'fields': fields}


def grid_get_url(spreadsheet_id, ranges, include_grid_data, fields):
    return (f'https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}?'
            + urlencode(grid_get_params(ranges, include_grid_data, fields), doseq=True))


class GoogleWritebackTransportError(RuntimeError):
    def __init__(self, status_code=None):
        self.status_code = status_code
        super().__init__('WRITEBACK_GOOGLE_REQUEST_FAILED')


class GoogleWritebackTransport:
    def __init__(self, credentials, *, session=None, timeout_seconds=30, max_grid_read_cells=50000,
            profile=LEGACY, allowed_targets=()):
        validate_profile(profile)
        self.profile = profile
        self._test_allowed_targets = validate_test_targets(allowed_targets) if profile == TEST_MVP else ()
        require_profile_scopes(credentials, profile)
        self.credentials, self.session, self.timeout_seconds = credentials, session, timeout_seconds
        self.max_grid_read_cells = max_grid_read_cells

    def _call(self, method, spreadsheet_id, suffix='', **kwargs):
        # All direct get/batchUpdate calls, including reconciliation reads, pass
        # this gate before AuthorizedSession construction or any HTTP request.
        if self.profile == TEST_MVP:
            if spreadsheet_id not in self._test_allowed_targets:
                raise ValueError('WRITE_TARGET_NOT_ALLOWED')
            require_profile_scopes(self.credentials, self.profile)
        if not isinstance(spreadsheet_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,200}', spreadsheet_id):
            raise ValueError('INVALID_SPREADSHEET_ID')
        session = self.session
        owned = session is None
        if owned:
            from google.auth.transport.requests import AuthorizedSession
            session = AuthorizedSession(self.credentials, max_refresh_attempts=1,
                refresh_timeout=self.timeout_seconds)
        try:
            response = getattr(session, method)(
                f'https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}{suffix}',
                timeout=(5, self.timeout_seconds), max_allowed_time=self.timeout_seconds+5, **kwargs)
            if not 200 <= response.status_code < 300:
                raise GoogleWritebackTransportError(response.status_code)
            payload = response.json()
            if not isinstance(payload, dict): raise GoogleWritebackTransportError()
            return payload
        except GoogleWritebackTransportError:
            raise
        except Exception:
            # Never include response bodies, credentials or token-bearing HTTP
            # exceptions in logs or the public error chain.
            raise GoogleWritebackTransportError() from None
        finally:
            if owned: session.close()

    def get(self, *, spreadsheetId, ranges, includeGridData, fields):
        if len(grid_get_url(spreadsheetId, ranges, includeGridData, fields)) >= 8000:
            raise ValueError('WRITEBACK_READ_REQUEST_TOO_LARGE')
        return self._call('get', spreadsheetId, params=grid_get_params(ranges, includeGridData, fields))

    def batchUpdate(self, *, spreadsheetId, body):
        return self._call('post', spreadsheetId, ':batchUpdate', json=body)
