"""Errors the library raises for problems the caller can fix (bad input, wrong state)."""


class LoaderError(Exception):
    """A command cannot run: the message says why. Database errors are raised as they are."""
