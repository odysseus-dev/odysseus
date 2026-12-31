"""Errors whose message is written for the person using WhatsApp."""


class WhatsAppError(ValueError):
    def __init__(self, message: str, *, status: int = 400):
        super().__init__(message)
        self.status = status


class NotFound(WhatsAppError):
    def __init__(self, message: str):
        super().__init__(message, status=404)
