"""GPU driver backends for tunerd: Linux sysfs, Windows ADLX, and a mock.

`select_driver(mock, platform)` picks the concrete `BaseDriver` implementation
appropriate for the running platform, or the dynamic mock emulator when
`--mock` is requested.
"""

from __future__ import annotations

from .base import BaseDriver
from .mock_driver import MockDriver


def select_driver(mock: bool, platform: str) -> BaseDriver:
    """Return the concrete `BaseDriver` for this run.

    `platform` is `"linux"` or `"windows"` (see `shared.protocol
    ._current_platform`). When `mock` is True, always returns a
    `MockDriver` regardless of platform, so `--mock` works identically on
    Linux and Windows dev machines with no real GPU. When `mock` is False,
    dispatches to the real per-platform driver.
    """
    if mock:
        return MockDriver()

    if platform == "linux":
        from .linux_sysfs import LinuxSysfsDriver

        return LinuxSysfsDriver()
    if platform == "windows":
        from .win_adlx import WinAdlxDriver

        return WinAdlxDriver()
    raise ValueError(f"unsupported platform for a real driver: {platform!r}")
