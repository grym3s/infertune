"""Versioned JSON persistence shared by daemon state and client config."""

from __future__ import annotations

import copy
import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping


class UnsupportedSchemaVersion(ValueError):
    """A file was written by a newer build and must remain untouched."""

    def __init__(self, version: int, current_version: int):
        super().__init__(
            f"schema version {version} is newer than supported version "
            f"{current_version}; use a compatible RadeonTune build or restore a backup"
        )
        self.version = version
        self.current_version = current_version


@dataclass(frozen=True)
class SchemaRegistry:
    current_version: int
    migrations: Mapping[int, Callable[[dict[str, object]], dict[str, object]]]

    def migrate(self, payload: dict[str, object]) -> dict[str, object]:
        version = payload.get("schema_version", 0)
        if not isinstance(version, int) or isinstance(version, bool) or version < 0:
            raise ValueError(f"schema_version must be a non-negative integer, got {version!r}")
        if version > self.current_version:
            raise UnsupportedSchemaVersion(version, self.current_version)
        result = copy.deepcopy(payload)
        while version < self.current_version:
            try:
                migration = self.migrations[version]
            except KeyError as exc:
                raise ValueError(f"missing migration from schema version {version}") from exc
            result = migration(result)
            if not isinstance(result, dict):
                raise ValueError(f"migration from schema version {version} must return an object")
            version += 1
            result["schema_version"] = version
        return result


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def write_versioned_json(path: str | Path, payload: Mapping[str, object], version: int) -> None:
    """Atomically write an object with an explicit schema version."""
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise ValueError("schema version must be a positive integer")
    data = {**payload, "schema_version": version}
    encoded = json.dumps(data, indent=2, sort_keys=True).encode("utf-8")
    _atomic_write_bytes(Path(path), encoded)


def load_versioned_json(path: str | Path, registry: SchemaRegistry) -> dict[str, object]:
    """Load and, if needed, migrate a JSON object with a last-good backup."""
    path = Path(path)
    original = path.read_bytes()
    payload = json.loads(original)
    if not isinstance(payload, dict):
        raise ValueError(f"{path} must contain a JSON object")
    migrated = registry.migrate(payload)
    if payload.get("schema_version", 0) != registry.current_version:
        backup = path.with_name(path.name + ".last-good")
        _atomic_write_bytes(backup, original)
        if backup.read_bytes() != original:
            raise OSError(f"migration backup could not be verified: {backup}")
        write_versioned_json(path, migrated, registry.current_version)
    return migrated
