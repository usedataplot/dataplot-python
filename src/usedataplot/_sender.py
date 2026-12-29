from __future__ import annotations

import json
import logging
import math
import os
import random
import threading
import time
import urllib.error
import urllib.request
import weakref
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, NamedTuple

from . import _event

logger = logging.getLogger("usedataplot")

# In seconds. The first retry comes after about one, and each one after it waits twice as long.
FIRST_DELAY = 1.0
LONGEST_DELAY = 60.0
# The longest `Retry-After` we honour, so a bad header cannot stop sending for good.
LONGEST_RETRY_AFTER = 600.0
# How long to wait after a `402`, unless the server says.
PAUSE = 300.0
LONGEST_WAIT = 24 * 60 * 60.0


class Waiting(NamedTuple):
    name: str
    body: bytes


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """The key goes to the host it was meant for, and nowhere else."""

    def redirect_request(self, *_: Any) -> None:
        return None


_opener = urllib.request.build_opener(_NoRedirect)


class Sender:
    """Holds events and gets them to the ingestion service: batches, retries and pauses."""

    def __init__(self) -> None:
        self.api_key = ""
        self.host = ""
        self.flush_at = 20
        self.flush_interval = 5.0
        self.max_queue_size = 1000
        self.timeout = 10.0
        self.is_debug = False
        self._closed = False
        self._refused = False
        self._start()
        if hasattr(os, "register_at_fork"):
            this = weakref.ref(self)
            os.register_at_fork(after_in_child=lambda: _restart(this))

    def _start(self) -> None:
        self._queue: list[Waiting] = []
        self._changed = threading.Condition()
        # Sends run one after another, so a batch is never sent twice at once.
        self._sending = threading.Lock()
        self._worker: threading.Thread | None = None
        # When to send next, or None if there is nothing to send.
        self._due: float | None = None
        self._retrying = False
        self._failures = 0
        self._paused_until = 0.0

    def log(self, message: str, *args: Any) -> None:
        if self.is_debug:
            logger.info(message, *args)

    def configure(self, options: dict[str, Any]) -> None:
        with self._changed:
            api_key, host = options.get("api_key"), options.get("host")
            if isinstance(api_key, str) and api_key.strip() != self.api_key:
                self.api_key = api_key.strip()
                self._refused = False
            if isinstance(host, str) and host:
                self.host = host.rstrip("/")
            self.flush_at = int(
                _within(options.get("flush_at"), 1, _event.BATCH_EVENTS, self.flush_at)
            )
            self.flush_interval = _within(
                options.get("flush_interval"), 0, LONGEST_WAIT, self.flush_interval
            )
            self.max_queue_size = int(
                _within(options.get("max_queue_size"), 1, 100_000, self.max_queue_size)
            )
            self.timeout = _within(options.get("timeout"), 0.001, LONGEST_WAIT, self.timeout)
            if isinstance(options.get("debug"), bool):
                self.is_debug = options["debug"]
            if self._queue:
                self._wake_in(self.flush_interval)

    # The queue

    def add(self, name: str, body: bytes) -> None:
        with self._changed:
            if self._closed:
                self.log("dropped %s: the client was shut down", name)
                return
            self._queue.append(Waiting(name, body))
            overflow = len(self._queue) - self.max_queue_size
            if overflow > 0:
                del self._queue[:overflow]
                self.log("dropped the %d oldest unsent events: the queue is full", overflow)
            self.log("queued %s", name)
            if len(self._queue) >= self.flush_at and not self._retrying:
                self._wake_in(0)
            elif self._due is None:
                self._wake_in(self.flush_interval)

    def _wake_in(self, delay: float) -> None:
        """Sends after this many seconds. Needs the lock."""
        if self._closed:
            return
        self._due = time.monotonic() + delay
        if self._worker is None or not self._worker.is_alive():
            # A daemon, so it does not keep Python alive.
            self._worker = threading.Thread(target=self._work, name="dataplot", daemon=True)
            self._worker.start()
        self._changed.notify_all()

    def _work(self) -> None:
        while True:
            with self._changed:
                while self._due is None or self._due > time.monotonic():
                    if self._closed:
                        return
                    left = None if self._due is None else self._due - time.monotonic()
                    self._changed.wait(left)
            self.flush()

    # Sending

    def flush(self) -> None:
        """Sends every waiting event now. Never raises."""
        with self._sending:
            try:
                self._send_queue()
            except Exception as error:  # Never the app's problem.
                self.log("could not send: %r", error)

    def close(self) -> None:
        with self._changed:
            self._closed = True
            self._changed.notify_all()
        self.flush()

    def _can_send(self) -> bool:
        is_ready = self.api_key != "" and self.host != ""
        return is_ready and not self._refused and self._paused_until <= time.monotonic()

    def _send_queue(self) -> None:
        with self._changed:
            self._due = None
            self._retrying = False
        while True:
            with self._changed:
                if not self._queue or not self._can_send():
                    break
                batch = self._next_batch()
            delay = self._deliver(batch)
            with self._changed:
                if delay is None:
                    self._failures = 0
                    continue
                self._retrying = True
                self._wake_in(delay)
                self.log("next attempt in %.1f s", delay)
                return
        with self._changed:
            # Flushing early does not end a pause: wake up when it does.
            pause = self._paused_until - time.monotonic()
            if self._queue and pause > 0:
                self._retrying = True
                self._wake_in(pause)

    def _next_batch(self) -> list[Waiting]:
        """The oldest events that fit in one request. Needs the lock."""
        size = _event.OVERHEAD_BYTES
        for count, waiting in enumerate(self._queue[: _event.BATCH_EVENTS]):
            size += len(waiting.body) + _event.OVERHEAD_BYTES
            if count > 0 and size > _event.BODY_BYTES:
                return self._queue[:count]
        return self._queue[: _event.BATCH_EVENTS]

    def _remove(self, batch: list[Waiting]) -> None:
        sent = {id(waiting) for waiting in batch}
        with self._changed:
            self._queue = [waiting for waiting in self._queue if id(waiting) not in sent]

    def _deliver(self, batch: list[Waiting]) -> float | None:
        """Sends one batch, and removes what must not be sent again.

        Answers how many seconds to wait before the next attempt, or None to go on.
        """
        try:
            status, headers, answer = self._post(batch)
        except Exception as error:
            self.log("could not reach %s, will retry: %r", self.host, error)
            return self._backoff()
        if 200 <= status < 300:
            self._remove(batch)
            self._log_sent(batch, answer)
            return None
        if status == 401:
            self._refused = True
            logger.warning("the API key was refused (401): stopped sending")
            return None
        if status == 402:
            self._remove(batch)
            pause = _retry_after(headers)
            self._paused_until = time.monotonic() + (PAUSE if pause is None else pause)
            self.log("dropped %d events: the allowance is used up (402), pausing", len(batch))
            return None
        if status == 413 and len(batch) > 1:
            self.log("batch too large (413): splitting %d events in two", len(batch))
            middle = (len(batch) + 1) // 2
            delay = self._deliver(batch[:middle])
            if delay is not None or not self._can_send():
                return delay
            return self._deliver(batch[middle:])
        if status in (408, 429) or status >= 500:
            self.log("the server answered %d, will retry", status)
            delay = _retry_after(headers) if status == 429 else None
            return self._backoff() if delay is None else delay
        # Anything else: sending the same request again cannot help.
        self._remove(batch)
        self.log("dropped %d events: the server answered %d %s", len(batch), status, answer)
        return None

    def _backoff(self) -> float:
        self._failures += 1
        ceiling: float = min(LONGEST_DELAY, FIRST_DELAY * 2.0 ** min(self._failures - 1, 10))
        # Half of it is random, so many servers do not retry at the same moment.
        return ceiling / 2 + random.random() * ceiling / 2

    def _post(self, batch: list[Waiting]) -> tuple[int, Any, bytes]:
        # So the server can correct the clock of this machine.
        sent_at = f',"sent_at":"{_event.now()}"}}'.encode()
        events = b",".join(waiting.body[:-1] + sent_at for waiting in batch)
        request = urllib.request.Request(
            self.host + "/v1/events",
            data=b'{"events":[' + events + b"]}",
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
        )
        try:
            with _opener.open(request, timeout=self.timeout) as response:
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.headers, error.read()

    def _log_sent(self, batch: list[Waiting], answer: bytes) -> None:
        """The server may accept a batch and still reject some of its events."""
        if not self.is_debug:
            return
        self.log("sent %d events", len(batch))
        try:
            for rejection in json.loads(answer).get("rejected") or []:
                name = batch[rejection["index"]].name
                self.log("rejected %s: %s, %s", name, rejection["code"], rejection["message"])
        except Exception:
            self.log("the server answered something else: %s", answer)


def _restart(this: weakref.ref[Sender]) -> None:
    """After a fork, as in Gunicorn: the parent sends its own events, and its thread is not here."""
    sender = this()
    if sender is not None:
        sender._start()


def _within(value: Any, least: float, most: float, fallback: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or math.isnan(value):
        return fallback
    return min(max(float(value), least), most)


def _retry_after(headers: Any) -> float | None:
    """What a `Retry-After` header asks for, in seconds from now. It holds seconds or a date."""
    header = headers.get("Retry-After")
    if not header:
        return None
    try:
        delay = float(header)
    except ValueError:
        try:
            date = parsedate_to_datetime(header)
            delay = (date - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError):
            return None
    if math.isnan(delay):
        return None
    return min(max(delay, 0.0), LONGEST_RETRY_AFTER)
