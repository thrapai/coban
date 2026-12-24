"""Shared domain errors with messages suitable for callers and users."""


class UserInputError(ValueError):
    """Reject a user request with a message explaining what must be corrected."""


class StateError(UserInputError):
    """Reject an operation that the current workspace state does not allow."""
