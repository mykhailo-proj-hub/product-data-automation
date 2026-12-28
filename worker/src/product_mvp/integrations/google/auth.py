from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any


SHEETS_READONLY_SCOPE = "https://www.googleapis.com/auth/spreadsheets.readonly"
USERINFO_EMAIL_SCOPE = "https://www.googleapis.com/auth/userinfo.email"
# File version/modifiedTime only, for M01's before/after capture coherence;
# no Drive content, listing or write access (owner decision 2026-11-01).
DRIVE_METADATA_READONLY_SCOPE = "https://www.googleapis.com/auth/drive.metadata.readonly"
GOOGLE_READ_SCOPES: tuple[str, ...] = (
    "openid",
    USERINFO_EMAIL_SCOPE,
    SHEETS_READONLY_SCOPE,
    DRIVE_METADATA_READONLY_SCOPE,
)
# Write capability stays separate from M01 credential loading and OAuth.
GOOGLE_WRITE_SCOPES: tuple[str, ...] = ("https://www.googleapis.com/auth/spreadsheets",)


# Explicit test-only grant; the M01 read scopes and legacy write grant stay unchanged.
DRIVE_FILE_SCOPE = "https://www.googleapis.com/auth/drive.file"
GOOGLE_TEST_MVP_SCOPES: tuple[str, ...] = GOOGLE_READ_SCOPES + (DRIVE_FILE_SCOPE,)


class GoogleWriteScopeMissing(RuntimeError):
    pass


def require_write_scopes(credentials: Any) -> None:
    if credentials is None or not credentials.has_scopes(GOOGLE_WRITE_SCOPES):
        raise GoogleWriteScopeMissing(
            "WRITE_SCOPE_MISSING: authorize spreadsheets write scope before explicit writeback"
        )


def require_test_mvp_scopes(credentials: Any) -> None:
    """Check saved grants, never scopes supplied to an OAuth/credential loader."""
    expected = set(GOOGLE_TEST_MVP_SCOPES)
    if credentials is None:
        raise GoogleWriteScopeMissing('WRITE_SCOPE_MISSING')
    # Google Credentials.scopes comes from the saved authorization because this
    # profile is loaded with scopes=None. If granted_scopes is supplied, both
    # views must agree with the exact narrow contract. Unknown/broad grants fail.
    scopes = getattr(credentials, 'scopes', None)
    granted = getattr(credentials, 'granted_scopes', None)
    if (not isinstance(scopes, (tuple, list, set, frozenset)) or set(scopes) != expected
            or (granted is not None and (not isinstance(granted, (tuple, list, set, frozenset))
                or set(granted) != expected))
            or not credentials.has_scopes(GOOGLE_TEST_MVP_SCOPES)):
        raise GoogleWriteScopeMissing('WRITE_SCOPE_MISSING')


USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo"


class GoogleAuthenticationError(RuntimeError):
    pass


def load_google_credentials(
    token_file: Path,
    *,
    refresh: bool = True,
    timeout_seconds: int = 30,
    required_scopes: tuple[str, ...] = GOOGLE_READ_SCOPES,
) -> Any:
    """Load a user token without logging or returning its serialized contents."""

    if not token_file.is_file():
        raise GoogleAuthenticationError(
            "Google token is missing; run the google-auth Compose tool first"
        )

    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    try:
        credentials = Credentials.from_authorized_user_file(
            str(token_file),
            # Writeback must inspect the scopes already granted in the saved
            # authorization, never label a read-only token with requested write
            # scopes. Keep the existing M01 read-only loading behavior intact.
            list(GOOGLE_READ_SCOPES) if required_scopes == GOOGLE_READ_SCOPES else None,
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise GoogleAuthenticationError("Google token file is invalid") from exc

    if required_scopes == GOOGLE_TEST_MVP_SCOPES:
        require_test_mvp_scopes(credentials)
    if not credentials.has_scopes(required_scopes):
        if required_scopes == GOOGLE_WRITE_SCOPES:
            raise GoogleWriteScopeMissing('WRITE_SCOPE_MISSING')
        raise GoogleAuthenticationError(
            "Google token does not contain the required read-only scopes"
        )
    if credentials.expired and credentials.refresh_token and refresh:
        try:
            request = Request()

            def bounded_request(*args: Any, **kwargs: Any) -> Any:
                kwargs.setdefault("timeout", timeout_seconds)
                return request(*args, **kwargs)

            credentials.refresh(bounded_request)
        except Exception as exc:
            raise GoogleAuthenticationError("Google token refresh failed") from exc
    refresh_can_happen_later = (
        not refresh and credentials.expired and bool(credentials.refresh_token)
    )
    if not credentials.valid and not refresh_can_happen_later:
        raise GoogleAuthenticationError("Google token is not valid")
    return credentials


def google_account_email(credentials: Any, *, timeout_seconds: int = 30) -> str:
    from google.auth.transport.requests import AuthorizedSession

    session = AuthorizedSession(
        credentials,
        max_refresh_attempts=1,
        refresh_timeout=timeout_seconds,
    )
    try:
        response = session.get(
            USERINFO_URL,
            timeout=(5, timeout_seconds),
            max_allowed_time=timeout_seconds + 5,
        )
        response.raise_for_status()
        email = str(response.json().get("email", "")).strip().casefold()
    except Exception as exc:
        raise GoogleAuthenticationError("Could not verify the Google account") from exc
    finally:
        session.close()
    if not email:
        raise GoogleAuthenticationError("Google account response did not include email")
    return email


def verify_expected_account(
    credentials: Any,
    expected_email: str,
    *,
    timeout_seconds: int = 30,
) -> str:
    expected = expected_email.strip().casefold()
    if not expected:
        raise GoogleAuthenticationError("GOOGLE_EXPECTED_EMAIL must be configured")
    actual = google_account_email(credentials, timeout_seconds=timeout_seconds)
    if actual != expected:
        raise GoogleAuthenticationError(
            f"Authorized Google account does not match GOOGLE_EXPECTED_EMAIL ({expected})"
        )
    return actual


def authorize_desktop_account(
    *,
    client_file: Path,
    token_file: Path,
    expected_email: str,
    host: str = "localhost",
    bind_addr: str = "0.0.0.0",
    port: int = 8090,
    timeout_seconds: int = 600,
    force_reauthorize: bool = False,
) -> str:
    if not client_file.is_file():
        raise GoogleAuthenticationError(
            "OAuth client JSON is missing from the local secrets directory"
        )

    if token_file.exists() and not force_reauthorize:
        credentials = load_google_credentials(
            token_file,
            timeout_seconds=timeout_seconds,
        )
        return verify_expected_account(credentials, expected_email)

    from google_auth_oauthlib.flow import InstalledAppFlow

    try:
        flow = InstalledAppFlow.from_client_secrets_file(
            str(client_file), scopes=list(GOOGLE_READ_SCOPES)
        )
        credentials = flow.run_local_server(
            host=host,
            bind_addr=bind_addr,
            port=port,
            open_browser=False,
            timeout_seconds=timeout_seconds,
            authorization_prompt_message=(
                "Open this URL in your browser and authorize only "
                f"{expected_email}:\n{{url}}"
            ),
            success_message=(
                "Google Sheets authorization completed. You may close this tab."
            ),
            access_type="offline",
            prompt="consent",
        )
    except Exception as exc:
        raise GoogleAuthenticationError("Google OAuth authorization failed") from exc

    actual_email = verify_expected_account(credentials, expected_email)
    token_file.parent.mkdir(parents=True, exist_ok=True)
    temporary = token_file.with_suffix(token_file.suffix + ".tmp")
    temporary.write_text(credentials.to_json() + "\n", encoding="utf-8")
    try:
        os.chmod(temporary, 0o600)
    except OSError:
        # Windows ACLs remain authoritative on the bind-mounted host directory.
        pass
    temporary.replace(token_file)
    return actual_email


def parser() -> argparse.ArgumentParser:
    command = argparse.ArgumentParser(
        description="Authorize the local read-only Google Sheets integration."
    )
    command.add_argument(
        "--client-file",
        type=Path,
        default=Path(
            os.getenv(
                "GOOGLE_OAUTH_CLIENT_FILE",
                "/run/secrets/google_oauth_client.json",
            )
        ),
    )
    command.add_argument(
        "--token-file",
        type=Path,
        default=Path(
            os.getenv(
                "GOOGLE_TOKEN_FILE",
                "/run/secrets/google-token/google_token.json",
            )
        ),
    )
    command.add_argument(
        "--expected-email",
        default=os.getenv("GOOGLE_EXPECTED_EMAIL", ""),
    )
    command.add_argument("--host", default="localhost")
    command.add_argument("--bind-addr", default="0.0.0.0")
    command.add_argument(
        "--port", type=int, default=int(os.getenv("GOOGLE_OAUTH_CALLBACK_PORT", "8090"))
    )
    command.add_argument("--timeout-seconds", type=int, default=600)
    command.add_argument("--force-reauthorize", action="store_true")
    return command


def main() -> None:
    args = parser().parse_args()
    try:
        email = authorize_desktop_account(
            client_file=args.client_file,
            token_file=args.token_file,
            expected_email=args.expected_email,
            host=args.host,
            bind_addr=args.bind_addr,
            port=args.port,
            timeout_seconds=args.timeout_seconds,
            force_reauthorize=args.force_reauthorize,
        )
    except GoogleAuthenticationError as exc:
        raise SystemExit(str(exc)) from exc

    print(
        json.dumps(
            {
                "status": "authorized",
                "account": email,
                "access": "read_only",
                "tokenFile": str(args.token_file),
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
