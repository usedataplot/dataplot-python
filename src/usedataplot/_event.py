from __future__ import annotations

import json
import math
import re
import uuid
from collections.abc import Mapping
from datetime import date, datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Any

# The same numbers as the ingestion service.
EVENT_BYTES = 32 * 1024
BODY_BYTES = 1024 * 1024
BATCH_EVENTS = 500
NAME_LENGTH = 200
DEPTH = 5
DESCRIPTION_LENGTH = 500
# Room for `sent_at` and the comma between events, when estimating a request's size.
OVERHEAD_BYTES = 64


class CannotSend(Exception):
    """Something that would only be refused by the server."""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def is_id(value: Any) -> bool:
    return isinstance(value, str) and 0 < len(value) <= NAME_LENGTH


def to_id(name: str) -> str:
    """`Checkout completed!` becomes `checkout_completed`. Letters of any language stay."""
    return re.sub(r"[\W_]+", "_", name.lower()).strip("_")


def text(value: Any, length: int) -> str | None:
    return (value.strip()[:length] or None) if isinstance(value, str) else None


_NOTHING = object()


def copy_properties(properties: Any, blocked: frozenset[str]) -> dict[str, Any] | None:
    """Copied now, so later changes by the caller are not sent. Without the blocked names."""
    if properties is None:
        return None
    if not isinstance(properties, Mapping):
        raise CannotSend("its properties are not a dict")
    copied: dict[str, Any] = _copy(properties, blocked, 1)
    return copied


def _copy(value: Any, blocked: frozenset[str], depth: int) -> Any:
    if isinstance(value, Enum):
        value = value.value
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Decimal):
        return float(value) if value.is_finite() else None
    if isinstance(value, datetime):
        # Without a zone it is the time of this machine.
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (Mapping, list, tuple, set, frozenset)):
        # Also what stops a dict that contains itself.
        if depth > DEPTH:
            raise CannotSend(f"its properties are nested more than {DEPTH} deep")
        if isinstance(value, Mapping):
            pairs = (
                (str(name), _copy(child, blocked, depth + 1))
                for name, child in value.items()
                if str(name).lower() not in blocked
            )
            return {name: child for name, child in pairs if child is not _NOTHING}
        children = (_copy(child, blocked, depth + 1) for child in value)
        return [child for child in children if child is not _NOTHING]
    return _NOTHING


def encode(event: dict[str, Any]) -> bytes:
    body = json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "replace")
    if len(body) + OVERHEAD_BYTES > EVENT_BYTES:
        raise CannotSend(f"it is larger than {EVENT_BYTES} bytes")
    return body
