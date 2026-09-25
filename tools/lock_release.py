"""Resolve exact Linux CPython 3.12 wheels and write a pip SHA-256 lock."""

from __future__ import annotations

import argparse
import re
import subprocess
import tempfile
import tomllib
from pathlib import Path
from typing import Any, Mapping


ROOT = Path(__file__).resolve().parents[1]
TARGET_PLATFORM = {"linux_x86_64": "x86_64-manylinux_2_28"}


def lock_from_pylock(pylock: Mapping[str, Any]) -> str:
    """Keep the one wheel selected for this target and its published hash."""
    entries: dict[str, tuple[str, str]] = {}
    for package in pylock["packages"]:
        name = re.sub(r"[-_.]+", "-", package["name"]).lower()
        wheels = package["wheels"]
        if len(wheels) != 1:
            raise ValueError(f"expected one target wheel for {name}, got {len(wheels)}")
        version = package["version"]
        digest = wheels[0]["hashes"]["sha256"]
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError(f"invalid SHA-256 for {name}")
        if name in entries:
            raise ValueError(f"duplicate package {name}")
        entries[name] = (version, digest)
    if not entries:
        raise ValueError("resolver returned no packages")
    return "".join(
        f"{name}=={entries[name][0]} --hash=sha256:{entries[name][1]}\n"
        for name in sorted(entries)
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python", required=True, choices=["3.12"])
    parser.add_argument("--platform", required=True, choices=sorted(TARGET_PLATFORM))
    parser.add_argument("--out", type=Path, default=ROOT / "requirements.lock")
    args = parser.parse_args(argv)
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    requirements = [
        *project["build-system"]["requires"],
        *project["project"]["dependencies"],
        *project["project"]["optional-dependencies"]["dev"],
    ]
    with tempfile.TemporaryDirectory(prefix="radeontune-lock-") as scratch:
        scratch_dir = Path(scratch)
        inputs = scratch_dir / "requirements.in"
        inputs.write_text("\n".join(requirements) + "\n", encoding="utf-8")
        resolved = scratch_dir / "pylock.radeontune.toml"
        subprocess.run(
            [
                "uv", "pip", "compile", str(inputs), "--quiet", "--only-binary", ":all:",
                "--python-version", args.python, "--python-platform", TARGET_PLATFORM[args.platform],
                "--format", "pylock.toml", "--output-file", str(resolved),
            ],
            check=True,
        )
        locked = lock_from_pylock(tomllib.loads(resolved.read_text(encoding="utf-8")))
    args.out.write_text(locked, encoding="utf-8")
    print(f"locked {len(locked.splitlines())} target wheels for Python {args.python} {args.platform}: {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
