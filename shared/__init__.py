"""Shared protocol, safety, and profile definitions for RadeonTune / tunerd.

This package is the single source of truth for the JSON-RPC protocol
(`shared.protocol`), the hard safety limits (`shared.safety`), and the
profile model (`shared.profiles`). Both the daemon and the client import
from here; neither hand-writes a message shape or a safety limit.
"""
