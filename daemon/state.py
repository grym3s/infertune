"""Daemon-side persistence: last-applied `GpuState` per GPU identity (for
crash recovery, docs/SAFETY.md S4), the profile store (reusing
`shared.profiles.ProfileStore`), and auto-switch rule persistence.

Everything here is atomic-write-then-rename JSON, matching
`shared.profiles.ProfileStore`'s approach, so a crash mid-write never
corrupts `state.json`.
"""

from __future__ import annotations

import json
import os
import tempfile

from shared.profiles import ProfileStore
from shared.protocol import AutoSwitchRule, GpuState

#: Name of the daemon state file inside --state-dir.
STATE_FILENAME = "state.json"


def _atomic_write_json(path: str, data: dict) -> None:
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


class DaemonState:
    """Owns `state.json` (last-applied GpuState per gpu id + auto-switch
    rules) and the on-disk `ProfileStore`, both rooted at `state_dir`.

    `state.json` shape:
        {"applied": {<gpu_id>: <GpuState.to_dict()>, ...},
         "auto_switch": [<AutoSwitchRule.to_dict()>, ...]}
    """

    def __init__(self, state_dir: str):
        self.state_dir = state_dir
        os.makedirs(self.state_dir, exist_ok=True)
        self.profiles = ProfileStore(os.path.join(self.state_dir, "profiles"))
        self._path = os.path.join(self.state_dir, STATE_FILENAME)
        self._applied: dict[str, GpuState] = {}
        self._auto_switch: list[AutoSwitchRule] = []
        self._load()

    def _load(self) -> None:
        if not os.path.exists(self._path):
            return
        try:
            with open(self._path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except (OSError, json.JSONDecodeError):
            # A corrupt state file must never crash the daemon; start clean.
            return
        applied = raw.get("applied", {})
        for gpu_id, state_dict in applied.items():
            try:
                self._applied[gpu_id] = GpuState.from_dict(state_dict)
            except (KeyError, ValueError, TypeError):
                continue
        for rule_dict in raw.get("auto_switch", []):
            try:
                self._auto_switch.append(AutoSwitchRule.from_dict(rule_dict))
            except (KeyError, ValueError, TypeError):
                continue

    def _save(self) -> None:
        data = {
            "applied": {gpu_id: state.to_dict() for gpu_id, state in self._applied.items()},
            "auto_switch": [rule.to_dict() for rule in self._auto_switch],
        }
        _atomic_write_json(self._path, data)

    # -- last-applied GpuState (crash recovery, docs/SAFETY.md S4) -------

    def record_applied(self, state: GpuState) -> None:
        """Record `state` as the last-applied state for its `gpu` identity
        and persist immediately."""
        self._applied[state.gpu] = state
        self._save()

    def last_applied(self, gpu: str) -> GpuState | None:
        return self._applied.get(gpu)

    def all_applied(self) -> dict[str, GpuState]:
        return dict(self._applied)

    # -- auto-switch rules -------------------------------------------

    def get_auto_switch(self) -> list[AutoSwitchRule]:
        return list(self._auto_switch)

    def set_auto_switch(self, rules: list[AutoSwitchRule]) -> list[AutoSwitchRule]:
        self._auto_switch = list(rules)
        self._save()
        return self.get_auto_switch()
