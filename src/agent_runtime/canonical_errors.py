"""Public diagnostics shared by canonical admission and execution."""


class RunValidationError(ValueError):
    """A client-safe validation diagnostic. Never include request or stored values."""
