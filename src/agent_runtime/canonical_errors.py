"""Public diagnostics shared by canonical admission and execution."""


class RunValidationError(ValueError):
    """A client-safe validation diagnostic. Never include request or stored values."""


class SelectionReviewError(RunValidationError):
    """Nothing is wrong with the batch; the model is asked to check what it selected."""

    def __init__(self, notices):
        super().__init__(' '.join(notices))
        self.selections = [notice.selection for notice in notices]
