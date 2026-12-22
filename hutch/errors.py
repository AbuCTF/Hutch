"""Failures that Hutch words itself. Nothing a page wrote is in them, so an agent can be shown them as they are."""


class UsageError(ValueError):
    """The call is wrong: an argument is missing, or does not fit."""


class NotFound(KeyError):
    """There is no session or command of that name."""

    def __str__(self):
        return str(self.args[0]) if self.args else ""


class NotReady(RuntimeError):
    """The session cannot do it now: it is paused, closed, or somebody else has it."""
