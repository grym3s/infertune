"""No-hardware checks for the bounded VRAM pressure executable."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest


SOURCE = Path(__file__).resolve().parents[1] / "tools" / "vram_pressure.c"


@pytest.fixture(scope="module")
def pressure_binary(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if sys.platform != "linux":
        pytest.skip("AMDGPU VRAM pressure helper is Linux-only")
    output = tmp_path_factory.mktemp("vram-pressure") / "vram-pressure"
    flags = subprocess.check_output(
        ["pkg-config", "--cflags", "--libs", "libdrm_amdgpu"], text=True
    ).split()
    subprocess.run(
        ["cc", "-std=c11", "-Wall", "-Wextra", "-Werror", "-O2", str(SOURCE),
         "-o", str(output), *flags], check=True, capture_output=True, text=True
    )
    return output


def invoke(binary: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([str(binary), *args], capture_output=True, text=True, timeout=5)


def test_dry_run_validates_bounds_without_device_access(pressure_binary: Path) -> None:
    result = invoke(pressure_binary, "--pci", "0000:c7:00.0", "--max-mb", "1024",
                    "--hold-seconds", "30", "--dry-run")
    assert result.returncode == 0
    assert "0000:c7:00.0" in result.stdout
    assert "1024" in result.stdout
    assert "VRAM" in result.stdout
    assert "dry-run" in result.stdout


@pytest.mark.parametrize("args", [
    ("--pci", "0000:c7:00.0", "--max-mb", "0", "--hold-seconds", "1"),
    ("--pci", "0000:c7:00.0", "--max-mb", "1025", "--hold-seconds", "1"),
    ("--pci", "0000:c7:00.0", "--max-mb", "1", "--hold-seconds", "0"),
    ("--pci", "0000:c7:00.0", "--max-mb", "1", "--hold-seconds", "31"),
    ("--pci", "0000:c7:00.0", "--max-mb", "1x", "--hold-seconds", "1"),
    ("--pci", "0000:c7:00.0", "--max-mb", "1", "--hold-seconds", "1", "--max-mb", "2"),
    ("--pci", "0000:c7:00.0", "--max-mb", "1", "--hold-seconds", "1", "--unknown"),
    ("--pci", "0000:C7:00.0", "--max-mb", "1", "--hold-seconds", "1"),
    ("--pci", "0000:c9:00.0", "--max-mb", "1", "--hold-seconds", "1", "--dry-run"),
    ("--pci", "0000:c7:00.0", "--max-mb", "1", "--hold-seconds", "1", "--dry-run", "extra"),
])
def test_invalid_or_duplicate_arguments_fail_before_device_access(
    pressure_binary: Path, args: tuple[str, ...]
) -> None:
    result = invoke(pressure_binary, *args)
    assert result.returncode != 0
