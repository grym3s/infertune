"""Resolve a CPython 3.12 win_amd64 wheel set into exact SHA-256 pins.

Run ``python -m tools.lock_windows_release`` with uv available on PATH.
The lock includes runtime dependencies, pywin32, and setuptools for the
installer's ``--no-build-isolation`` source package build.
"""

from __future__ import annotations

import argparse
import subprocess
import tempfile
import tomllib
from pathlib import Path

from tools.lock_release import lock_from_pylock


ROOT = Path(__file__).resolve().parents[1]


def windows_requirements(project: dict) -> list[str]:
    """Select current runtime requirements for the Windows target."""
    selected: list[str] = []
    for requirement in project["dependencies"]:
        name, separator, marker = requirement.partition(";")
        if separator:
            normalized = marker.strip().replace('"', "'")
            if normalized == "sys_platform == 'win32'":
                selected.append(name.strip())
            elif normalized != "sys_platform != 'win32'":
                raise ValueError(f"unsupported release marker: {marker.strip()}")
        else:
            selected.append(name.strip())
    if not any(item.lower().startswith("pywin32") for item in selected):
        raise ValueError("Windows release requires pywin32 in project dependencies")
    selected.append("setuptools>=68")
    return selected


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=ROOT / "requirements-windows.lock")
    args = parser.parse_args(argv)
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    requirements = windows_requirements(project)
    with tempfile.TemporaryDirectory(prefix="radeontune-winlock-") as scratch:
        scratch_dir = Path(scratch)
        inputs = scratch_dir / "requirements.in"
        inputs.write_text("\n".join(requirements) + "\n", encoding="utf-8")
        resolved = scratch_dir / "pylock.radeontune-windows.toml"
        subprocess.run(
            [
                "uv", "pip", "compile", str(inputs), "--quiet", "--only-binary", ":all:",
                "--python-version", "3.12", "--python-platform", "x86_64-pc-windows-msvc",
                "--format", "pylock.toml", "--output-file", str(resolved),
            ],
            check=True,
        )
        locked = lock_from_pylock(tomllib.loads(resolved.read_text(encoding="utf-8")))
    names = {line.partition("==")[0] for line in locked.splitlines()}
    if not {"numpy", "pyqtgraph", "pyside6", "pywin32", "setuptools"} <= names:
        raise ValueError("Windows wheel resolution omitted a runtime or build dependency")
    args.out.write_text(locked, encoding="utf-8")
    print(f"locked {len(names)} win_amd64 CPython 3.12 wheels: {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
