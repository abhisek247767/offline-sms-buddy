class SmsBuddyError(Exception):
    """An error with a message that is safe to show to the user.

    `kind` is a short fixed label (never SMS content) used for crash reports.
    """

    def __init__(self, message: str, kind: str = "unknown"):
        super().__init__(message)
        self.kind = kind
