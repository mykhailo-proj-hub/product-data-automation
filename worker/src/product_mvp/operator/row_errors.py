"""Shared negative-row refusal type; no reader or store dependencies."""

class NotFoundError(ValueError):
    def __init__(self, code, reason=None, status=409):
        super().__init__(code)
        self.code, self.reason, self.status = code, reason, status
