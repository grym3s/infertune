"""Truthful, serialisable observations shared by client and daemon boundaries."""

from __future__ import annotations

import math
from dataclasses import dataclass, fields
from typing import Literal


Availability = Literal["available", "partial", "unavailable", "blocked", "stale"]
_AVAILABILITIES = frozenset(("available", "partial", "unavailable", "blocked", "stale"))


@dataclass(frozen=True)
class EvidenceDatum:
    """One observation without conflating absence with a measured zero."""

    value: object | None
    availability: Availability
    source: str
    observed_at: float
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.availability not in _AVAILABILITIES:
            raise ValueError(f"availability must be one of {sorted(_AVAILABILITIES)}")
        if not isinstance(self.source, str) or not self.source.strip():
            raise ValueError("source must be a non-empty string")
        if (
            isinstance(self.observed_at, bool)
            or not isinstance(self.observed_at, (int, float))
            or not math.isfinite(self.observed_at)
        ):
            raise ValueError("timestamp must be a finite number")
        if self.availability == "available":
            if self.value is None or self.reason is not None:
                raise ValueError("available evidence requires a value and no reason")
        elif self.availability in {"unavailable", "blocked"}:
            if self.value is not None or not _has_reason(self.reason):
                raise ValueError(f"{self.availability} evidence requires no value and a reason")
        elif not _has_reason(self.reason):
            raise ValueError("partial and stale evidence require a reason")
        _validate_value(self.value)

    @classmethod
    def available(cls, value: object, *, source: str, at: float) -> "EvidenceDatum":
        return cls(value=value, availability="available", source=source, observed_at=at)

    @classmethod
    def partial(cls, value: object | None, *, source: str, reason: str, at: float) -> "EvidenceDatum":
        return cls(value=value, availability="partial", source=source, observed_at=at, reason=reason)

    @classmethod
    def unavailable(cls, *, source: str, reason: str, at: float) -> "EvidenceDatum":
        return cls(value=None, availability="unavailable", source=source, observed_at=at, reason=reason)

    @classmethod
    def blocked(cls, *, source: str, reason: str, at: float) -> "EvidenceDatum":
        return cls(value=None, availability="blocked", source=source, observed_at=at, reason=reason)

    @classmethod
    def stale(cls, value: object | None, *, source: str, reason: str, at: float) -> "EvidenceDatum":
        return cls(value=value, availability="stale", source=source, observed_at=at, reason=reason)

    def to_dict(self) -> dict[str, object]:
        return {
            "value": _json_safe(self.value),
            "availability": self.availability,
            "source": self.source,
            "observed_at": self.observed_at,
            "reason": self.reason,
        }


def _has_reason(reason: str | None) -> bool:
    return isinstance(reason, str) and bool(reason.strip())


def _validate_value(value: object | None) -> None:
    if value is None or isinstance(value, (str, bool)):
        return
    if isinstance(value, int):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("numbers must be finite")
        return
    if isinstance(value, tuple):
        for item in value:
            _validate_value(item)
        return
    if _is_frozen_typed_value(value):
        for field in fields(value):
            _validate_value(getattr(value, field.name))
        try:
            _validate_json_value(value.to_dict())
        except (TypeError, ValueError) as error:
            raise TypeError("typed evidence values must provide JSON-safe to_dict output") from error
        return
    raise TypeError("evidence values must be immutable and JSON-serializable")


def _is_frozen_typed_value(value: object) -> bool:
    params = getattr(type(value), "__dataclass_params__", None)
    return bool(params and params.frozen and callable(getattr(value, "to_dict", None)))


def _validate_json_value(value: object) -> None:
    if isinstance(value, dict):
        if not all(isinstance(key, str) for key in value):
            raise TypeError("JSON object keys must be strings")
        for item in value.values():
            _validate_json_value(item)
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            _validate_json_value(item)
        return
    _validate_value(value)


def _json_safe(value: object | None) -> object | None:
    if isinstance(value, tuple):
        return [_json_safe(item) for item in value]
    if _is_frozen_typed_value(value):
        return _json_safe(value.to_dict())
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_safe(item) for item in value]
    return value
