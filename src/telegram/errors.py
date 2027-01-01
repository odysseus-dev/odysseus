"""Errors of the Telegram feature. Their text is safe to show and to log."""


class TelegramError(Exception):
    def __init__(self, message: str, *, status: int = 400, kind: str = "error", retry_after: int = 0):
        super().__init__(message)
        self.status = status
        self.kind = kind
        self.retry_after = retry_after
