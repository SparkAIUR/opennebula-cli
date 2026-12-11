"""Common SDK models and helpers."""

from __future__ import annotations

import base64
import math
import xmlrpc.client
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import fields, is_dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

PYONE_INTERNAL_ATTRS = {
    "custom_attrs",
    "gds_collector_",
    "gds_elementtree_node_",
    "ns_prefix_",
    "original_tagname_",
    "parent_object_",
}


def object_get(raw: object, key: str, default: Any = None) -> Any:
    """Get a field from a mapping-like or object-like backend response."""

    if isinstance(raw, Mapping):
        return raw.get(key, default)
    return getattr(raw, key, default)


def ensure_list(value: object) -> list[object]:
    """Normalize a scalar or iterable response field to a list."""

    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    if isinstance(value, Iterable) and not isinstance(value, (str, bytes, Mapping)):
        return list(value)
    return [value]


def int_or_none(value: object) -> int | None:
    """Return an integer for numeric backend scalars and preserve absence."""

    if value in (None, ""):
        return None
    try:
        return int(str(object_get(value, "value", value)))
    except (TypeError, ValueError):
        return None


def state_pair(
    raw: object,
    *,
    state_key: str = "STATE",
    labels: Sequence[str] | None = None,
) -> tuple[str, int | None]:
    """Normalize a state label while always retaining its numeric ID when present."""

    state_id = int_or_none(object_get(raw, state_key))
    label = object_get(raw, f"{state_key}_STR")
    if label not in (None, ""):
        return (str(label), state_id)
    if state_id is not None:
        if labels is not None and 0 <= state_id < len(labels):
            return (labels[state_id], state_id)
        return (f"UNKNOWN_{state_id}", state_id)
    value = object_get(raw, state_key, "")
    return (str(value), None)


def enum_label(
    raw: object,
    *,
    key: str,
    labels: Sequence[str],
) -> str | None:
    """Normalize an OpenNebula numeric or string enum field to a canonical label."""

    explicit = object_get(raw, f"{key}_STR")
    if explicit not in (None, ""):
        return str(explicit)
    raw_value = object_get(raw, key)
    if raw_value in (None, ""):
        return None
    idx = int_or_none(raw_value)
    if idx is not None:
        if 0 <= idx < len(labels):
            return labels[idx]
        return f"UNKNOWN_{idx}"
    text = str(raw_value)
    return text or None


def _public_object_items(raw: object) -> list[tuple[str, object]]:
    """Return object items and skip known backend bookkeeping fields."""

    if not hasattr(raw, "__dict__"):
        return []
    return [
        (key, value)
        for key, value in vars(raw).items()
        if not key.startswith("_")
        and not key.endswith("_")
        and not key.endswith("_nsprefix_")
        and key not in PYONE_INTERNAL_ATTRS
    ]


def _normalize_decimal(raw: Decimal) -> int | float | str:
    if not raw.is_finite():
        return str(raw)
    exponent = raw.as_tuple().exponent
    if isinstance(exponent, int) and exponent >= 0:
        return int(raw)
    as_float = float(raw)
    return as_float if math.isfinite(as_float) else str(raw)


def normalize_mapping(
    raw: object,
    *,
    _seen: set[int] | None = None,
) -> dict[str, Any]:
    """Recursively normalize a backend object to plain Python structures."""

    if isinstance(raw, BaseModel):
        return raw.model_dump(mode="json")

    seen = _seen if _seen is not None else set()
    raw_id = id(raw)
    if raw_id in seen:
        return {}

    if isinstance(raw, Mapping):
        seen.add(raw_id)
        try:
            return {str(key): normalize_value(value, _seen=seen) for key, value in raw.items()}
        finally:
            seen.remove(raw_id)

    if is_dataclass(raw) and not isinstance(raw, type):
        seen.add(raw_id)
        try:
            return {
                field_info.name: normalize_value(getattr(raw, field_info.name), _seen=seen)
                for field_info in fields(raw)
            }
        finally:
            seen.remove(raw_id)

    object_items = _public_object_items(raw)
    if object_items:
        seen.add(raw_id)
        try:
            return {key: normalize_value(value, _seen=seen) for key, value in object_items}
        finally:
            seen.remove(raw_id)

    return {"value": normalize_value(raw, _seen=seen)}


def normalize_value(raw: object, *, _seen: set[int] | None = None) -> Any:
    """Recursively normalize arbitrary backend values."""

    if isinstance(raw, BaseModel):
        return raw.model_dump(mode="json")
    if isinstance(raw, Enum):
        return normalize_value(raw.value, _seen=_seen)
    if raw is None or isinstance(raw, (str, int, float, bool)):
        return raw
    if isinstance(raw, Decimal):
        return _normalize_decimal(raw)
    if isinstance(raw, (datetime, date)):
        return raw.isoformat()
    if isinstance(raw, Path):
        return str(raw)
    if isinstance(raw, xmlrpc.client.DateTime):
        return str(raw.value)
    if isinstance(raw, xmlrpc.client.Binary):
        return base64.b64encode(bytes(raw.data)).decode("ascii")
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw).decode("utf-8", errors="replace")

    seen = _seen if _seen is not None else set()
    raw_id = id(raw)
    if raw_id in seen:
        return None

    if is_dataclass(raw) and not isinstance(raw, type):
        return normalize_mapping(raw, _seen=seen)
    if isinstance(raw, Mapping):
        return normalize_mapping(raw, _seen=seen)
    if isinstance(raw, (list, tuple, set, frozenset)):
        seen.add(raw_id)
        try:
            return [normalize_value(item, _seen=seen) for item in raw]
        finally:
            seen.remove(raw_id)
    if _public_object_items(raw):
        return normalize_mapping(raw, _seen=seen)
    return str(raw)


class Ack(BaseModel):
    """Summary for a mutating action that returned immediately."""

    model_config = ConfigDict(frozen=True)

    resource: str
    id: int
    action: str
    message: str | None = None


class UpdatePreview(BaseModel):
    """Dry-run or diff preview for a template/config update."""

    model_config = ConfigDict(frozen=True)

    resource: str
    id: int
    action: str
    mode: str
    dry_run: bool = True
    payload: str
    diff: str = ""
    changes: dict[str, list[str]] = Field(default_factory=dict)


class WaitSpec(BaseModel):
    """Waiter settings."""

    model_config = ConfigDict(frozen=True)

    timeout: float = 300.0
    poll_interval: float = 2.0
    show_progress: bool = True


class WaitResult(BaseModel):
    """Result of a waiter operation."""

    model_config = ConfigDict(frozen=True)

    resource: str
    id: int
    state: str
    completed: bool = True
    detail: dict[str, Any] = Field(default_factory=dict)
