"""Truthful, serialisable observations shared by client and daemon boundaries."""

from __future__ import annotations

import dataclasses
import math
from dataclasses import dataclass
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
        if self.availability != "available" and not _has_reason(self.reason):
            raise ValueError("non-available evidence requires a reason")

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
        return dataclasses.asdict(self)


def _has_reason(reason: str | None) -> bool:
    return isinstance(reason, str) and bool(reason.strip())
