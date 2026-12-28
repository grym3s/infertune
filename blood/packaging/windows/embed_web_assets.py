#!/usr/bin/env python3
"""Embed the InferTune web assets into blood/pkgs/infertune_web/assets_gen.blood.

Windows-lane wrapper around the canonical generator at
blood/tools/embed_web_assets.py (the single source of truth for the
generated Blood source). This wrapper exists so the Windows build script can
run the embed step through one named entry point and verify its output.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
GENERATOR = REPO_ROOT / "blood" / "tools" / "embed_web_assets.py"
OUTPUT = REPO_ROOT / "blood" / "pkgs" / "infertune_web" / "assets_gen.blood"


def main() -> int:
    if not GENERATOR.is_file():
        print(f"error: generator not found: {GENERATOR}", file=sys.stderr)
        return 2
    result = subprocess.run([sys.executable, str(GENERATOR)], check=False)
    if result.returncode != 0:
        return result.returncode
    if not OUTPUT.is_file() or OUTPUT.stat().st_size == 0:
        print(f"error: expected generated file: {OUTPUT}", file=sys.stderr)
        return 1
    print(f"embedded web assets -> {OUTPUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())