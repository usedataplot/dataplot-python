"""Record what happens in your backend, for the person it happened to.

import usedataplot

usedataplot.initialize(api_key="dp_…", host="https://…")
usedataplot.person("user_123").track("invoice_paid", {"amount": 49})
"""

from __future__ import annotations

import logging
from typing import Any

from ._client import Client, Person
from ._version import __version__

__all__ = [
    "Client",
    "Person",
    "__version__",
    "configure",
    "debug",
    "flush",
    "initialize",
    "person",
    "shutdown",
]

_shared: Client | None = None
# Before `initialize` there is nowhere to send to. Then this one drops everything.
_nowhere = Client._closed_client()


def _client(method: str) -> Client:
    if _shared is None:
        logging.getLogger("usedataplot").warning("call initialize before %s", method)
        return _nowhere
    return _shared


def initialize(api_key: str, host: str, **options: Any) -> Client:
    """Start the shared client that `person` and the rest use. Do it once, where your app starts.

    `options` are those of `Client`.
    """
    global _shared
    if _shared is None:
        _shared = Client(api_key, host, **options)
    else:
        _shared.configure(api_key=api_key, host=host, **options)
    return _shared


def person(
    user_id: str | None = None,
    *,
    anonymous_id: str | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
) -> Person:
    """Who the next events are about: your own user ID, and what you know from their request."""
    return _client("person").person(
        user_id, anonymous_id=anonymous_id, ip=ip, user_agent=user_agent
    )


def flush() -> None:
    """Send every waiting event now, and wait for it."""
    _client("flush").flush()


def shutdown() -> None:
    """Send what is left and stop. Also done when Python exits normally."""
    _client("shutdown").shutdown()


def configure(**options: Any) -> None:
    """Change options after `initialize`."""
    _client("configure").configure(**options)


def debug(on: bool = True) -> None:
    """Log what the SDK does, to the logger `usedataplot`."""
    _client("debug").debug(on)
