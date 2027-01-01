"""Errors from the ASHP forecaster's Home Assistant connection."""


class HomeAssistantUnavailable(RuntimeError):
    """Home Assistant could not answer a request because of a connection or server failure."""
