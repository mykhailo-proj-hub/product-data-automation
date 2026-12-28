"""Interactive OAuth for a test copy allowed by the worker writeback policy.

Approval-Letter: 20261214-143045-cfb7bf

Neither this launcher nor its Picker constructs a Sheets write transport.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from html import escape
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
from secrets import token_urlsafe
from tempfile import NamedTemporaryFile
from time import monotonic

from product_mvp.config import Settings
from product_mvp.inputs.schema import column_letter

from .auth import (
    GOOGLE_TEST_MVP_SCOPES,
    require_test_mvp_scopes,
    verify_expected_account,
)
from .writeback_policy import TEST_MVP, TEST_TOKEN_FILE, configured_policy


FILE_FIELDS = 'id,mimeType,isAppAuthorized,capabilities(canEdit),trashed'
SHEET_MIME = 'application/vnd.google-apps.spreadsheet'
LOOPBACK = '127.0.0.1'


class OAuthRefusal(RuntimeError):
    """A refusal safe to print without any underlying provider or secret data."""


class _FileAccessRefusal(OAuthRefusal):
    """Drive diagnostics built exclusively from fixed labels and safe values."""


@dataclass(frozen=True)
class _PlanTarget:
    spreadsheet_id: str
    sheet_title: str
    grid_range: str
    changed_cells: int


def _plan_target(raw, policy):
    if policy.profile != TEST_MVP:
        raise OAuthRefusal('TEST_OAUTH_CONFIG_REFUSED')
    try:
        data = json.loads(raw)
        request = data['request']
        target, sheet_id = request['spreadsheetId'], request['sheetId']
        title = data['sheetTitle']
        first, last = data['headerRow'], data['lastRow']
        headers, cells = data['headers'], data['cells']
        if (not isinstance(target, str) or not target
                or type(sheet_id) is not int or sheet_id < 0
                or not isinstance(title, str) or not title.strip()
                or type(first) is not int or type(last) is not int or not 1 <= first <= last
                or not isinstance(headers, list) or not headers
                or not all(isinstance(header, str) for header in headers)
                or not isinstance(cells, list)):
            raise ValueError
        title.encode('utf-8')
        positions = set()
        changed = 0
        for cell in cells:
            row, column = cell['row'], cell['columnIndex']
            action = cell.get('scopeAction', 'WRITE')
            if (type(row) is not int or not first < row <= last
                    or type(column) is not int or not 1 <= column <= len(headers)
                    or (row, column) in positions or action not in ('WRITE', 'DIAGNOSTIC_ONLY')):
                raise ValueError
            positions.add((row, column))
            changed += action == 'WRITE'
    except (ValueError, KeyError, TypeError, RecursionError):
        raise OAuthRefusal('TEST_OAUTH_PLAN_REFUSED') from None
    if target not in policy.targets:
        raise OAuthRefusal('TEST_OAUTH_TARGET_REFUSED')
    return _PlanTarget(target, title, f'A{first}:{column_letter(len(headers))}{last}', changed)


def _private_destination(token_file):
    try:
        if (not token_file.is_absolute() or token_file.parts[-3:] != TEST_TOKEN_FILE.parts[-3:]
                or token_file.parent.resolve(strict=True) != token_file.parent
                or not token_file.parent.is_dir()
                or os.path.lexists(token_file)
                or (os.name != 'nt' and token_file.parent.stat().st_mode & 0o077)):
            raise OAuthRefusal('TEST_OAUTH_TOKEN_DESTINATION_REFUSED')
    except OSError:
        raise OAuthRefusal('TEST_OAUTH_TOKEN_DESTINATION_REFUSED') from None


def _save(token_file, credentials):
    temporary = None
    try:
        value = credentials.to_json() + '\n'
        with NamedTemporaryFile(mode='w', encoding='utf-8', dir=token_file.parent,
                                prefix='.google-test-', delete=False) as file:
            temporary = Path(file.name)
            file.write(value)
            file.flush()
            os.fsync(file.fileno())
        # Same-directory atomic publication only when the destination is absent.
        os.link(temporary, token_file)
    except Exception:
        raise OAuthRefusal('TEST_OAUTH_TOKEN_SAVE_REFUSED') from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def authorize(policy, expected_email, *, oauth_flow, select_file, file_access, plan):
    selection = _plan_target(plan, policy)
    target = selection.spreadsheet_id
    token_file = policy.token_file
    _private_destination(token_file)
    if not expected_email.strip():
        raise OAuthRefusal('TEST_OAUTH_ACCOUNT_REFUSED')
    try:
        credentials, granted = oauth_flow()
    except Exception:
        raise OAuthRefusal('TEST_OAUTH_FLOW_REFUSED') from None
    try:
        require_test_mvp_scopes(credentials)
        if isinstance(granted, str):
            granted = granted.split()
        if (not isinstance(granted, (list, tuple)) or set(granted) != set(GOOGLE_TEST_MVP_SCOPES)
                or not credentials.valid or not credentials.token or not credentials.refresh_token):
            raise ValueError
    except Exception:
        raise OAuthRefusal('TEST_OAUTH_GRANT_REFUSED') from None
    try:
        verify_expected_account(credentials, expected_email)
    except Exception:
        raise OAuthRefusal('TEST_OAUTH_ACCOUNT_REFUSED') from None
    try:
        if select_file(credentials.token, plan=selection) != target:
            raise ValueError
    except Exception:
        raise OAuthRefusal('TEST_OAUTH_PICKER_REFUSED') from None
    try:
        verified = file_access(credentials, target=target)
    except _FileAccessRefusal:
        raise
    except Exception:
        raise OAuthRefusal('TEST_OAUTH_FILE_ACCESS_REFUSED') from None
    if not isinstance(verified, dict):
        raise OAuthRefusal('TEST_OAUTH_FILE_ACCESS_REFUSED')
    failures = []
    if verified.get('id') != target:
        failures.append('idMatches=false')
    if verified.get('mimeType') != SHEET_MIME:
        failures.append('mimeTypeMatches=false')
    capabilities = verified.get('capabilities')
    for name, value, expected in (
        ('trashed', verified.get('trashed'), False),
        ('isAppAuthorized', verified.get('isAppAuthorized'), True),
        ('capabilities.canEdit', capabilities.get('canEdit') if isinstance(capabilities, dict) else None, True),
    ):
        if value is not expected:
            detail = str(value).lower() if isinstance(value, bool) else 'invalid'
            failures.append(f'{name}={detail}')
    if failures:
        raise _FileAccessRefusal('TEST_OAUTH_FILE_ACCESS_REFUSED ' + ' '.join(failures))
    _save(token_file, credentials)


def _safe_drive_error_reason(response):
    # Only known reason codes can reach stderr, even if the body is malformed.
    try:
        reason = response.json()['error']['errors'][0]['reason']
    except (ValueError, KeyError, IndexError, TypeError):
        return ''
    if isinstance(reason, str) and reason in {
        'accessNotConfigured', 'appNotAuthorizedToFile', 'authError', 'domainPolicy',
        'forbidden', 'insufficientFilePermissions', 'insufficientPermissions',
        'notFound', 'rateLimitExceeded', 'userRateLimitExceeded',
    }:
        return f' reason={reason}'
    return ''


def read_file_access(credentials, *, target, session=None):
    owned = session is None
    if owned:
        from google.auth.transport.requests import AuthorizedSession
        session = AuthorizedSession(credentials, max_refresh_attempts=0)
    try:
        response = session.get(
            'https://www.googleapis.com/drive/v3/files/' + target,
            params={'fields': FILE_FIELDS},
            timeout=(5, 15), max_allowed_time=20, allow_redirects=False,
        )
        if response.status_code != 200:
            status = response.status_code
            reason = _safe_drive_error_reason(response) if 400 <= status <= 599 else ''
            raise _FileAccessRefusal(f'TEST_OAUTH_FILE_ACCESS_REFUSED HTTP {status}{reason}')
        return response.json()
    finally:
        if owned:
            session.close()


def _grant(client_file, app_id, timeout):
    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_secrets_file(
        str(client_file), scopes=list(GOOGLE_TEST_MVP_SCOPES), autogenerate_code_verifier=True,
    )
    client_id = flow.client_config.get('client_id', '')
    if flow.client_type != 'installed' or not client_id.startswith(app_id + '-'):
        raise OAuthRefusal('TEST_OAUTH_CLIENT_PROJECT_REFUSED')
    credentials = flow.run_local_server(
        host=LOOPBACK, bind_addr=LOOPBACK, port=0, open_browser=False,
        timeout_seconds=timeout, access_type='offline', prompt='consent',
        authorization_prompt_message='Owner: open this consent link in your local browser:\n{url}',
        success_message='Consent was received. Return to the launcher for the file selection link.',
    )
    return credentials, flow.oauth2session.token.get('scope')


def _picker_html(token, developer_key, app_id, nonce, *, plan):
    settings = json.dumps({
        'token': token, 'developerKey': developer_key, 'appId': app_id,
        'target': plan.spreadsheet_id, 'mimeType': SHEET_MIME,
    }).replace('<', '\\u003c')
    return f"""<!doctype html><html lang="uk"><meta charset="utf-8">
<title>Вибір тестової таблиці</title>
<button type="button" id="choose" disabled>Вибрати тестову таблицю</button>
<dl>
<dt>Аркуш</dt><dd>{escape(plan.sheet_title)}</dd>
<dt>Діапазон</dt><dd>{escape(plan.grid_range)}</dd>
<dt>Заплановано змінити клітинок</dt><dd id="changed-cells">{escape(str(plan.changed_cells))}</dd>
</dl>
<p id="result" role="status"></p>
<script src="https://apis.google.com/js/api.js" nonce="{nonce}"></script>
<script nonce="{nonce}">
const settings = {settings};
const choose = document.getElementById('choose');
const result = document.getElementById('result');
gapi.load('picker', () => {{ choose.disabled = false; }});
choose.onclick = () => {{
  const view = new google.picker.DocsView(google.picker.ViewId.SPREADSHEETS)
    .setMimeTypes(settings.mimeType);
  new google.picker.PickerBuilder().addView(view).setAppId(settings.appId)
    .setDeveloperKey(settings.developerKey).setOAuthToken(settings.token)
    .setOrigin(window.location.origin).setCallback(async (event) => {{
      if (![google.picker.Action.PICKED, google.picker.Action.CANCEL].includes(event.action)) return;
      const selection = event.action === google.picker.Action.PICKED && event.docs?.length === 1
        && event.docs[0].id === settings.target ? settings.target : null;
      const response = await fetch(window.location.pathname, {{
        method: 'POST', headers: {{'Content-Type': 'application/json'}},
        body: JSON.stringify({{selection}}), redirect: 'error'
      }});
      choose.disabled = true;
      result.textContent = response.ok && selection
        ? 'Файл вибрано. Результат перевірки доступу буде в консолі.'
        : 'Вибір скасовано або вибрано інший файл.';
    }}).build().setVisible(true);
}};
</script></html>""".encode('utf-8')


def _select_file(token, developer_key, app_id, timeout, *, plan):
    target = plan.spreadsheet_id
    nonce = token_urlsafe(32)
    path = '/' + nonce
    html = _picker_html(token, developer_key, app_id, nonce, plan=plan)
    selection = []
    served = False

    class PickerRequest(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(3)
            super().setup()

        def log_message(self, *args):
            pass

        def reply(self, status, body=b''):
            self.send_response(status)
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Referrer-Policy', 'strict-origin')
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Content-Security-Policy',
                f"default-src 'none'; script-src 'nonce-{nonce}' https://apis.google.com https://www.gstatic.com; style-src 'unsafe-inline'; "
                "connect-src 'self' https://apis.google.com https://www.googleapis.com; "
                "frame-src https://docs.google.com https://drive.google.com https://accounts.google.com; "
                "frame-ancestors 'none'; base-uri 'none'")
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def matches_page(self):
            return self.path == path and self.headers.get('Host') == host

        def do_GET(self):
            nonlocal served
            if not self.matches_page() or served:
                self.reply(404)
                return
            served = True
            self.reply(200, html)

        def do_POST(self):
            length = self.headers.get('Content-Length', '')
            if (not self.matches_page() or not served or self.headers.get('Origin') != origin
                    or self.headers.get('Content-Type') != 'application/json'
                    or not re.fullmatch(r'[1-9][0-9]{0,2}', length) or int(length) > 200):
                self.reply(403)
                return
            try:
                result = json.loads(self.rfile.read(int(length)))
                if result not in ({'selection': target}, {'selection': None}):
                    raise ValueError
            except (ValueError, TimeoutError):
                self.reply(400)
                return
            selection.append(result['selection'])
            self.reply(204)

    with HTTPServer((LOOPBACK, 0), PickerRequest) as server:
        host = f'{LOOPBACK}:{server.server_port}'
        origin = f'http://{host}'
        print(f'Owner: open the local Picker page: {origin}{path}', flush=True)
        deadline = monotonic() + timeout
        while not selection and (remaining := deadline - monotonic()) > 0:
            server.timeout = remaining
            server.handle_request()
    return selection[0] if selection else None


def main():
    parser = argparse.ArgumentParser(description='Authorize a configured test copy.', allow_abbrev=False)
    parser.add_argument('--plan', type=Path, required=True, help='Writeback plan JSON file')
    parser.add_argument('--client-file', type=Path, required=True)
    parser.add_argument('--token-file', type=Path, help='Must match the configured test token path')
    parser.add_argument('--app-id', required=True, help='Picker Google Cloud project number')
    parser.add_argument('--timeout-seconds', type=int, default=600, choices=range(1, 601),
                        metavar='1..600')
    args = parser.parse_args()
    expected_email = os.environ.get('GOOGLE_EXPECTED_EMAIL', '')
    developer_key = os.environ.get('GOOGLE_PICKER_DEVELOPER_KEY', '')
    if not developer_key or not re.fullmatch(r'[0-9]{1,20}', args.app_id):
        raise SystemExit('TEST_OAUTH_PICKER_CONFIG_REFUSED')
    try:
        try:
            plan = args.plan.read_bytes()
        except OSError:
            raise OAuthRefusal('TEST_OAUTH_PLAN_REFUSED') from None
        try:
            # Validate worker settings without touching other integrations' token files.
            settings = Settings(_env_file=None, google_enabled=False, ai_enabled=False, search_enabled=False)
            policy = configured_policy(settings)
        except (ValueError, OSError, RuntimeError):
            raise OAuthRefusal('TEST_OAUTH_CONFIG_REFUSED') from None
        if policy.profile != TEST_MVP or (args.token_file is not None and args.token_file != policy.token_file):
            raise OAuthRefusal('TEST_OAUTH_CONFIG_REFUSED')
        authorize(
            policy, expected_email, plan=plan,
            oauth_flow=lambda: _grant(args.client_file, args.app_id, args.timeout_seconds),
            select_file=lambda token, *, plan: _select_file(
                token, developer_key, args.app_id, args.timeout_seconds, plan=plan),
            file_access=read_file_access,
        )
    except OAuthRefusal as error:
        raise SystemExit(str(error)) from None
    print('TEST_OAUTH_FILE_AUTHORIZED')


if __name__ == '__main__':
    main()
