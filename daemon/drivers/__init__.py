"""GPU driver backends for tunerd: Linux sysfs, Windows ADLX, and a mock.

`select_driver(mock, platform)` picks the concrete `BaseDriver` implementation
appropriate for the running platform, or the dynamic mock emulator when
`--mock` is requested.
"""
