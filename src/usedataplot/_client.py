from __future__ import annotations

import atexit
import uuid
import weakref
from collections.abc import Iterable, Mapping
from typing import Any

from . import _event
from ._sender import Sender, logger
from ._version import __version__

Properties = Mapping[str, Any]


class Person:
    """One person, for as long as you need them: usually one request."""

    def __init__(
        self,
        client: Client,
        user_id: str | None,
        anonymous_id: str | None,
        ip: str | None,
        user_agent: str | None,
    ) -> None:
        """Use `client.person(…)` instead."""
        self._client = client
        self._user_id = user_id if _event.is_id(user_id) else None
        self._anonymous_id = anonymous_id if _event.is_id(anonymous_id) else None
        if self._user_id is None and self._anonymous_id is None:
            self._anonymous_id = str(uuid.uuid4())
        self._request = {"ip": ip, "user_agent": user_agent}
        self._group: dict[str, Any] = {}

    def track(
        self,
        event: str | None = None,
        properties: Properties | None = None,
        *,
        name: str | None = None,
        description: str | None = None,
    ) -> None:
        """Record that they did something. Give it an ID, or a name and description for your team:

        person.track("invoice_paid", {"amount": 49})
        person.track(name="Invoice paid", description="The bank confirmed it")
        """
        name = _event.text(name, _event.NAME_LENGTH)
        details = {
            "event_name": name,
            "event_description": _event.text(description, _event.DESCRIPTION_LENGTH),
        }
        self._emit(event if event is not None else _event.to_id(name or ""), properties, details)

    def identify(self, user_id: str, traits: Properties | None = None) -> None:
        """Say who they are. What they did with this anonymous ID becomes theirs."""
        if not _event.is_id(user_id):
            self._client._sender.log("ignored identify with an invalid user ID: %r", user_id)
            return
        # An anonymous ID belongs to one person.
        if self._user_id not in (None, user_id):
            self.reset()
        self._user_id = user_id
        self._emit("$identify", traits)

    def group(self, group_id: str, traits: Properties | None = None) -> None:
        """Put them in a group, such as a company. Later events of this person carry it."""
        if not _event.is_id(group_id):
            self._client._sender.log("ignored group with an invalid group ID: %r", group_id)
            return
        self._group = {"group_id": group_id}
        known = traits if isinstance(traits, Mapping) else {}
        self._emit("$group", {**known, "group_id": group_id})

    def reset(self) -> None:
        """Forget them and start a new anonymous ID."""
        self._user_id = None
        self._anonymous_id = str(uuid.uuid4())
        self._group = {}

    def _emit(self, event: Any, properties: Any, details: Properties | None = None) -> None:
        who = {"user_id": self._user_id, "anonymous_id": self._anonymous_id}
        about = {**self._group, **(details or {})}
        self._client._emit(event, who, properties, self._request, about)


class Client:
    """Sends events for many people at once, from any thread.

    No method raises: analytics must never break or slow down the app that uses it.

    - `blocked`: properties with these names never leave your server, at any depth.
    - `context`: sent with every event, such as `{"app_version": "1.2.0"}`.
    - `flush_at`: send as soon as this many events are waiting. 20, and at most 500.
    - `flush_interval`: send waiting events after this many seconds. 5.
    - `max_queue_size`: most events kept while they cannot be sent; the oldest go first. 1000.
    - `timeout`: give up on a request after this many seconds and retry it. 10.
    - `debug`: log what the SDK does, to the logger `usedataplot`.
    """

    def __init__(
        self,
        api_key: str,
        host: str,
        *,
        blocked: Iterable[str] = (),
        context: Properties | None = None,
        flush_at: int | None = None,
        flush_interval: float | None = None,
        max_queue_size: int | None = None,
        timeout: float | None = None,
        debug: bool = False,
    ) -> None:
        self._sender = Sender()
        self._blocked: frozenset[str] = frozenset()
        self._context: dict[str, Any] = {}
        self.configure(
            api_key=api_key,
            host=host,
            blocked=blocked,
            context=context,
            flush_at=flush_at,
            flush_interval=flush_interval,
            max_queue_size=max_queue_size,
            timeout=timeout,
            debug=debug,
        )
        if not self._sender.api_key or not self._sender.host:
            logger.warning("initialize needs an api_key and a host: nothing will be sent")
        sender = weakref.ref(self._sender)
        self._at_exit = lambda: _close(sender)
        atexit.register(self._at_exit)

    @classmethod
    def _closed_client(cls) -> Client:
        client = cls("none", "none")
        client.shutdown()
        return client

    def person(
        self,
        user_id: str | None = None,
        *,
        anonymous_id: str | None = None,
        ip: str | None = None,
        user_agent: str | None = None,
    ) -> Person:
        """Who the next events are about: your own user ID, and what you know from their request.

        `anonymous_id` is for people who are not signed in: any ID you can repeat, such as one from
        your session. `ip` and `user_agent` are theirs, not your server's. Without any ID it is
        somebody new.
        """
        return Person(self, user_id, anonymous_id, ip, user_agent)

    def flush(self) -> None:
        """Send every waiting event now, and wait for it."""
        self._sender.flush()

    def shutdown(self) -> None:
        """Send what is left and stop. Also done when Python exits normally."""
        atexit.unregister(self._at_exit)
        self._sender.close()

    def configure(self, **options: Any) -> None:
        """Change options later. What is missing or makes no sense stays as it was."""
        try:
            self._sender.configure(options)
            blocked, context = options.get("blocked"), options.get("context")
            if blocked is not None:
                names = [blocked] if isinstance(blocked, str) else blocked
                self._blocked = frozenset(str(name).lower() for name in names)
            if context is not None:
                self._context = _event.copy_properties(context, frozenset()) or {}
        except Exception as error:
            logger.warning("ignored options that make no sense: %r", error)

    def debug(self, on: bool = True) -> None:
        """Log what the SDK does, to the logger `usedataplot`."""
        self._sender.configure({"debug": on})

    def _emit(
        self,
        name: Any,
        who: Properties,
        properties: Any,
        request: Properties,
        details: Properties,
    ) -> None:
        try:
            if not _event.is_id(name) or not name.strip():
                raise _event.CannotSend("an event needs a name of at most 200 characters")
            # The ingestion service turns the address and the user agent into a country and a
            # browser, and then only keeps what the project's data policy allows.
            context = {
                **request,
                **self._context,
                **details,
                "library": "dataplot-python",
                "library_version": __version__,
                "platform": "server",
            }
            event = {
                "event_id": str(uuid.uuid4()),
                "event": name,
                **who,
                "timestamp": _event.now(),
                "properties": _event.copy_properties(properties, self._blocked),
                "context": {key: value for key, value in context.items() if value is not None},
            }
            body = _event.encode({key: value for key, value in event.items() if value is not None})
            self._sender.add(name, body)
        except Exception as error:
            self._sender.log("dropped %r: %s", name, error)


def _close(sender: weakref.ref[Sender]) -> None:
    alive = sender()
    if alive is not None:
        alive.close()
