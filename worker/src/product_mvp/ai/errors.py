"""Shared AI draft, response-validation and reservation error identities."""


class AiDraftError(RuntimeError):
    """Base error for evidence-bound AI drafting."""


class AiBudgetExceeded(AiDraftError):
    """Raised before a request that could cross the configured hard stop."""


class AiResponseRejected(AiDraftError):
    """Raised when an API response cannot be parsed as the strict contract."""


# Exceptions remain compatible with historical pickles and qualified diagnostics.
AiDraftError.__module__ = "product_mvp.ai.draft"
AiBudgetExceeded.__module__ = "product_mvp.ai.draft"
AiResponseRejected.__module__ = "product_mvp.ai.draft"
