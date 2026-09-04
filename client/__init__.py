"""RadeonTune: the unprivileged PySide6 GUI/CLI client for tunerd.

Talks to the daemon exclusively over the JSON-RPC protocol defined in
`shared.protocol`; never touches hardware directly, including in
`--mock` mode (docs/SAFETY.md S5).
"""
