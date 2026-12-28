"""Shared deadline state for finite supervisor work and database cleanup."""

from contextvars import ContextVar


SQL_DEADLINE = ContextVar('m02_sql_deadline', default=None)
IDLE_HTTP_PUBLICATION_DEADLINE = ContextVar('m02_idle_http_publication_deadline', default=None)


class FinalizationTimeout(BaseException):
    pass
