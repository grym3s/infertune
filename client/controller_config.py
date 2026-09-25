"""Versioned, typed controller configuration for the mode controller.

The controller config is a small, self-describing JSON document:

    {
      "schema_version": 1,
      "rules": [
        {"id": "r1", "selector": {"kind": "endpoint", "endpoint": "127.0.0.1:8012"},
         "profile": "AI", "enabled": true, "priority": 1}
      ],
      "idle_profile": "Stock"
    }

Two rules of the road:

- **Fail closed on unknown versions.** A ``schema_version`` the loader does
  not understand is an error, and the file on disk is never modified.
- **Migrate, never guess.** A legacy ``workload`` rule (a bare workload
  class string) becomes a ``workload-class`` selector. We do not invent an
  identity the legacy rule never recorded.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from shared.schema import SchemaRegistry, UnsupportedSchemaVersion, load_versioned_json, write_versioned_json

#: The only schema version this build understands.
CONTROLLER_CONFIG_VERSION = 1

#: Selector kinds and the single identity field each one requires.
_SELECTOR_REQUIRED_FIELD = {
    "endpoint": "endpoint",
    "model": "model",
    "application": "application_id",
    "workload-class": "workload_class",
}


class UnsupportedConfigVersion(ValueError):
    """Raised when a config's schema_version is not one this build supports."""


@dataclass(frozen=True)
class RuleSelector:
    """A typed selector: exactly one identity field, per its kind.

    ``kind`` is one of ``endpoint``, ``model``, ``application``,
    ``workload-class`` or ``idle``. Every kind except ``idle`` requires
    its identity field.
    """

    kind: str

    endpoint: str | None = None
    model: str | None = None
    application_id: str | None = None
    workload_class: str | None = None

    def __post_init__(self) -> None:
        required = _SELECTOR_REQUIRED_FIELD.get(self.kind)
        if required is None and self.kind != "idle":
            raise ValueError(f"unknown selector kind: {self.kind!r}")
        if required is not None:
            value = getattr(self, required)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"selector kind {self.kind!r} requires {required!r}")
        # Only the field for this kind may be set.
        for name in ("endpoint", "model", "application_id", "workload_class"):
            if name != required and getattr(self, name) is not None:
                raise ValueError(
                    f"selector kind {self.kind!r} must not set {name!r}"
                )

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"kind": self.kind}
        for name in ("endpoint", "model", "application_id", "workload_class"):
            value = getattr(self, name)
            if value is not None:
                data[name] = value
        return data

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "RuleSelector":
        kind = value.get("kind")
        if not isinstance(kind, str):
            raise ValueError("selector kind must be a string")
        return cls(kind=kind, endpoint=value.get("endpoint"),
                   model=value.get("model"), application_id=value.get("application_id"),
                   workload_class=value.get("workload_class"))


@dataclass(frozen=True)
class TypedWorkloadRule:
    """A rule mapping a selector to a profile, with priority and enablement."""

    id: str
    selector: RuleSelector
    profile: str
    enabled: bool = True
    priority: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not self.id.strip():
            raise ValueError("rule id must be a non-empty string")
        if not isinstance(self.profile, str) or not self.profile.strip():
            raise ValueError("rule profile must be a non-empty string")
        if not isinstance(self.priority, int) or isinstance(self.priority, bool):
            raise TypeError("rule priority must be an int")

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "selector": self.selector.to_dict(),
            "profile": self.profile,
            "enabled": self.enabled,
            "priority": self.priority,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "TypedWorkloadRule":
        return cls(
            id=value["id"],
            selector=RuleSelector.from_dict(value["selector"]),
            profile=value["profile"],
            enabled=bool(value.get("enabled", True)),
            priority=int(value.get("priority", 0)),
        )


@dataclass
class ControllerConfig:
    """The versioned controller configuration."""

    schema_version: int
    rules: list[TypedWorkloadRule] = field(default_factory=list)
    idle_profile: str | None = None
    controller_state: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        ids = [rule.id for rule in self.rules]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate rule ids")
        if not isinstance(self.controller_state, dict):
            raise ValueError("controller_state must be an object")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "rules": [rule.to_dict() for rule in self.rules],
            "idle_profile": self.idle_profile,
            "controller_state": self.controller_state,
        }


def _check_version(version: Any) -> None:
    if not isinstance(version, int) or isinstance(version, bool):
        raise UnsupportedConfigVersion(
            f"schema_version must be an integer, got {version!r}"
        )
    if version > CONTROLLER_CONFIG_VERSION:
        raise UnsupportedConfigVersion(
            f"future controller schema {version} is unsupported"
        )
    if version != CONTROLLER_CONFIG_VERSION:
        raise UnsupportedConfigVersion(
            f"unsupported controller schema {version}"
        )


def _parse_rules(raw_rules: Any) -> list[TypedWorkloadRule]:
    if not isinstance(raw_rules, list):
        raise ValueError("rules must be a list")
    rules: list[TypedWorkloadRule] = []
    for entry in raw_rules:
        if not isinstance(entry, Mapping):
            raise ValueError("each rule must be an object")
        # Legacy form: a bare "workload" workload-class string.
        if "workload" in entry and "selector" not in entry:
            workload = entry["workload"]
            if not isinstance(workload, str):
                raise ValueError("legacy workload must be a string")
            rules.append(
                TypedWorkloadRule(
                    id=str(entry.get("id", f"legacy-{workload}")),
                    selector=RuleSelector(kind="workload-class", workload_class=workload),
                    profile=str(entry["profile"]),
                    enabled=bool(entry.get("enabled", True)),
                    priority=int(entry.get("priority", 0)),
                )
            )
            continue
        rules.append(TypedWorkloadRule.from_dict(entry))
    return rules


def _parse_config(raw: Mapping[str, Any]) -> ControllerConfig:
    version = raw.get("schema_version")
    if version is None:
        # No version key at all: treat as the current version (legacy file).
        version = CONTROLLER_CONFIG_VERSION
    _check_version(version)
    return ControllerConfig(
        schema_version=version,
        rules=_parse_rules(raw.get("rules", [])),
        idle_profile=raw.get("idle_profile"),
        controller_state=raw.get("controller_state", {}),
    )


def _migrate_legacy_config(raw: dict[str, object]) -> dict[str, object]:
    if "schema_version" in raw:
        raise UnsupportedConfigVersion(f"unsupported controller schema {raw['schema_version']}")
    return _parse_config({**raw, "schema_version": CONTROLLER_CONFIG_VERSION}).to_dict()


CONTROLLER_CONFIG_SCHEMA = SchemaRegistry(CONTROLLER_CONFIG_VERSION, {0: _migrate_legacy_config})


def load_controller_config(path: str | Path) -> ControllerConfig:
    """Load a controller config, failing closed on an unknown version.

    A legacy file is migrated atomically after saving a last-good copy.
    Future versions raise ``UnsupportedConfigVersion`` without a write.
    """
    try:
        raw = load_versioned_json(path, CONTROLLER_CONFIG_SCHEMA)
    except UnsupportedSchemaVersion as exc:
        raise UnsupportedConfigVersion(str(exc)) from exc
    return _parse_config(raw)


def migrate_controller_config(path: str | Path) -> ControllerConfig:
    """Load and migrate a controller config in place.

    A legacy file (no ``schema_version``, or bare ``workload`` rules) is
    rewritten as the current version. A file already at the current version
    is returned unchanged. A future version fails closed and is not
    rewritten.
    """
    return load_controller_config(path)


def save_controller_config(config: ControllerConfig, path: str | Path) -> None:
    """Atomically persist a controller config."""
    _check_version(config.schema_version)
    write_versioned_json(path, config.to_dict(), CONTROLLER_CONFIG_VERSION)
