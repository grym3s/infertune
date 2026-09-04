"""tunerd: the privileged daemon that owns all hardware access for RadeonTune.

Exposes a JSON-RPC 2.0 server (UNIX socket on Linux, named pipe on Windows)
implementing the methods defined in `shared.protocol`. Only this process
ever touches sysfs or ADLX; see docs/SAFETY.md S5.
"""
