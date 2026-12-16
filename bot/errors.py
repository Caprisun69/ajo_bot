class ServiceError(Exception):
    """A problem the user can understand and fix (bad input, not allowed, etc.).

    The message is written for the end user and is shown to them as-is.
    """
