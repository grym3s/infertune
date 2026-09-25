"""Release version and hash-lock input contracts."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from shared.version import __version__
from tools.lock_release import lock_from_pylock


ROOT = Path(__file__).resolve().parents[1]
LOCK_ENTRY = re.compile(r"^([a-z0-9][a-z0-9-]*)==([^\s]+) --hash=sha256:([0-9a-f]{64})$")


@dataclass(frozen=True)
class LockedRequirement:
    name: str
    version: str
    sha256_hashes: tuple[str, ...]

    @property
    def version_is_exact(self) -> bool:
        return bool(self.version and not any(char in self.version for char in "<>~*"))


def version_from_setuptools_config(project: dict) -> str:
    assert project["project"]["dynamic"] == ["version"]
    assert project["tool"]["setuptools"]["dynamic"]["version"] == {
        "attr": "shared.version.__version__"
    }
    return __version__


def parse_requirements_lock(path: Path) -> list[LockedRequirement]:
    entries: list[LockedRequirement] = []
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = LOCK_ENTRY.fullmatch(line)
        assert match is not None, f"not a normalized hashed requirement: {line}"
        entries.append(LockedRequirement(match[1], match[2], (match[3],)))
    return entries


def test_project_and_runtime_share_one_version():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert version_from_setuptools_config(project) == "1.0.0"
    assert project["project"]["scripts"]["radeontune-controller"] == "client.controller_service:main"
    assert project["project"]["scripts"]["tunerd-service"] == "daemon.windows_service:main"


def test_every_locked_requirement_has_sha256_hash():
    entries = parse_requirements_lock(ROOT / "requirements.lock")
    assert entries
    assert all(entry.version_is_exact and entry.sha256_hashes for entry in entries)
    names = [entry.name for entry in entries]
    assert names == sorted(set(names))
    assert {"pyside6", "pyqtgraph", "numpy", "pyinstaller", "pytest"} <= set(names)
    assert "pywin32" not in names


def test_lock_uses_resolved_target_wheel_hash():
    pylock = {"packages": [{
        "name": "Example_Pkg", "version": "1.2.3",
        "wheels": [{"url": "https://example.test/Example_Pkg-1.2.3-py3-none-any.whl",
                    "hashes": {"sha256": "a" * 64}}],
    }]}

    assert lock_from_pylock(pylock) == f"example-pkg==1.2.3 --hash=sha256:{'a' * 64}\n"
