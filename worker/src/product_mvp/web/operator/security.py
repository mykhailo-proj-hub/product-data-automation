"""Operator cookie and CSRF checks shared by HTTP routes."""
from __future__ import annotations
import hashlib
import hmac
import re
import secrets
import time
from fastapi import Cookie, Header, HTTPException

SESSION_COOKIE = "product_mvp_operator_session"
SESSION_SECONDS = 8 * 60 * 60

class OperatorSessionSecurity:
    def __init__(self, secret: bytes | None = None):
        self.secret = secret or secrets.token_bytes(32)

    def issue(self) -> tuple[str, str]:
        payload = f"{secrets.token_urlsafe(24)}.{int(time.time()) + SESSION_SECONDS}"
        session = f"{payload}.{self._signature(payload)}"
        return session, self.csrf_for(session)

    def _signature(self, payload: str) -> str:
        return hmac.new(self.secret, b"operator-session:" + payload.encode("ascii"), hashlib.sha256).hexdigest()

    def valid(self, session: str | None) -> bool:
        if not session or not re.fullmatch(r"[A-Za-z0-9_-]{32}\.[0-9]{1,12}\.[0-9a-f]{64}", session):
            return False
        payload, signature = session.rsplit(".", 1)
        expires_at = int(payload.rsplit(".", 1)[1])
        return hmac.compare_digest(self._signature(payload), signature) and time.time() < expires_at

    def require_read(self, session: str | None = Cookie(default=None, alias=SESSION_COOKIE)) -> None:
        if not self.valid(session):
            raise HTTPException(status_code=403, detail="Operator session required")

    def require_csrf_read(self, session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
                          csrf: str | None = Header(default=None, alias="X-CSRF-Token")) -> None:
        self.validate(session, csrf)

    def csrf_for(self, session: str) -> str:
        return hmac.new(
            self.secret,
            session.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    def validate(self, session: str | None, csrf: str | None) -> None:
        self.require_read(session)
        if not csrf:
            raise HTTPException(status_code=403, detail="Operator session required")
        expected = self.csrf_for(session)
        if not hmac.compare_digest(expected, csrf):
            raise HTTPException(status_code=403, detail="Invalid operator CSRF token")


operator_security = OperatorSessionSecurity()
