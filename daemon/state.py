"""Daemon-side persistence: last-applied `GpuState` per GPU identity (for
crash recovery, docs/SAFETY.md S4), the profile store (reusing
`shared.profiles.ProfileStore`), auto-switch rule persistence, a bounded
history of re-apply events (which setting was put back, when, and why), and
the runtime-PM holds this daemon authored (docs/SAFETY.md S2/S7: a
`power/control=on` outlives the process that wrote it, so the next daemon
start needs a record of which ones were ours).

Everything here is atomic-write-then-rename JSON, matching
`shared.profiles.ProfileStore`'s approach, so a crash mid-write never
corrupts `state.json`.
"""

from __future__ import annotations

import json
import math
import os
import re
import tempfile

from shared.profiles import ProfileStore
from shared.protocol import AutoSwitchRule, GpuState, Limits
from shared.schema import SchemaRegistry, load_versioned_json, write_versioned_json

#: Name of the daemon state file inside --state-dir.
STATE_FILENAME = "state.json"
DAEMON_STATE_SCHEMA = SchemaRegistry(1, {0: lambda payload: payload})

#: Filename prefix for the per-GPU-identity cached-Limits files
#: (docs/SAFETY.md S2 / W3b): "<state_dir>/limits-<sanitized identity>.json".
LIMITS_FILE_PREFIX = "limits-"

#: Maximum number of re-apply history entries kept in `state.json`. Volatile
#: settings are re-applied on every wake, so without a cap the history would
#: grow without bound; the oldest entries are dropped once this many are on
#: disk, keeping the most recent ones.
MAX_REAPPLY_HISTORY = 200
MAX_STATUS_REAPPLY_HISTORY = 20
_PCI = re.compile(r"^[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]$")


def _clean_reapply_entry(entry: object) -> dict | None:
    """Validate one stored re-apply entry, returning a normalised dict, or
    None when it is malformed.

    Missing keys, non-numeric or non-finite timestamps, and empty settings
    or reasons are all rejected, and nothing here raises, matching the
    corruption tolerance of the rest of `DaemonState._load`.
    """
    if not isinstance(entry, dict):
        return None
    if "value" not in entry:
        return None
    setting = entry.get("setting")
    at = entry.get("at")
    reason = entry.get("reason")
    if not isinstance(setting, str) or not setting:
        return None
    if isinstance(at, bool) or not isinstance(at, (int, float)):
        return None
    if not math.isfinite(at):
        return None
    if not isinstance(reason, str) or not reason:
        return None
    cleaned = {"setting": setting, "value": entry.get("value"), "at": float(at), "reason": reason}
    gpu = entry.get("gpu")
    if gpu is not None:
        if not isinstance(gpu, str) or not gpu:
            return None
        cleaned["gpu"] = gpu
    return cleaned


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
    rules), the on-disk `ProfileStore`, and the per-GPU-identity cached
    `Limits` files (`LimitsCache`), all rooted at `state_dir`.

    `state.json` shape:
        {"applied": {<gpu_id>: <GpuState.to_dict()>, ...},
         "auto_switch": [<AutoSwitchRule.to_dict()>, ...],
         "pm_hold": {<gpu_id>: <power/control value to write back>},
         "reapply_history": [{"setting": str, "value": <json>,
                              "at": float, "reason": str}, ...]}
    """

    def __init__(self, state_dir: str):
        self.state_dir = state_dir
        os.makedirs(self.state_dir, exist_ok=True)
        self.profiles = ProfileStore(os.path.join(self.state_dir, "profiles"))
        self.limits_cache = LimitsCache(self.state_dir)
        self._path = os.path.join(self.state_dir, STATE_FILENAME)
        self._applied: dict[str, GpuState] = {}
        self._auto_switch: list[AutoSwitchRule] = []
        self._reapply_history: list[dict] = []
        #: Per GPU: the `power/control` value this daemon wrote `on` over, for
        #: the holds it authored and is still holding (docs/SAFETY.md S2/S7).
        #: Presence means "we wrote that `on`"; absence means the value on
        #: disk is not ours to write to. In-memory and on disk, because the
        #: record has to survive the process that made it.
        self._pm_hold: dict[str, str | dict[str, str]] = {}
        self._handover: dict | None = None
        #: How many times each GPU's last-applied state has been recorded in
        #: this process. Lets a reader (the watchdog's fan controller) tell a
        #: fresh apply from the state it already acted on: an apply wrote the
        #: hardware, so the controller's picture of the fan table is stale the
        #: moment the revision moves. In-process only; a restart starts at 0.
        self._applied_revisions: dict[str, int] = {}
        self._load()

    def _load(self) -> None:
        if not os.path.exists(self._path):
            return
        try:
            raw = load_versioned_json(self._path, DAEMON_STATE_SCHEMA)
        except json.JSONDecodeError:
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
        pm_hold = raw.get("pm_hold", {})
        if isinstance(pm_hold, dict):
            for gpu_id, restore in pm_hold.items():
                if isinstance(gpu_id, str) and gpu_id and ((isinstance(restore, str) and restore) or (isinstance(restore, dict) and restore.get("restore") == "auto" and isinstance(restore.get("transaction"), str))):
                    self._pm_hold[gpu_id] = restore
        handover = raw.get("handover")
        if isinstance(handover, dict) and handover.get("version") == 1 and isinstance(handover.get("id"), str) and isinstance(handover.get("holds"), dict): self._handover = handover
        for entry in raw.get("reapply_history", []):
            cleaned = _clean_reapply_entry(entry)
            if cleaned is not None:
                self._reapply_history.append(cleaned)

    def _save(self) -> None:
        data = {
            "applied": {gpu_id: state.to_dict() for gpu_id, state in self._applied.items()},
            "auto_switch": [rule.to_dict() for rule in self._auto_switch],
            "pm_hold": dict(self._pm_hold),
            "handover": self._handover,
            "reapply_history": list(self._reapply_history),
        }
        write_versioned_json(self._path, data, DAEMON_STATE_SCHEMA.current_version)

    # -- last-applied GpuState (crash recovery, docs/SAFETY.md S4) -------

    def record_applied(self, state: GpuState) -> None:
        """Record `state` as the last-applied state for its `gpu` identity
        and persist immediately."""
        self._applied[state.gpu] = state
        self._applied_revisions[state.gpu] = self._applied_revisions.get(state.gpu, 0) + 1
        self._save()

    def last_applied(self, gpu: str) -> GpuState | None:
        return self._applied.get(gpu)

    def applied_revision(self, gpu: str) -> int:
        """How many times `gpu`'s last-applied state has been recorded in
        this process, or 0 when it never has.

        A reader that mirrors the daemon's hardware writes (the watchdog's fan
        engage controller) keys on this: a revision it has not processed yet
        means a write happened since it last looked, so its picture of the
        fan table is stale. A revision loaded from disk does not count, which
        is correct: nothing was written this run for it yet.
        """
        return self._applied_revisions.get(gpu, 0)

    def all_applied(self) -> dict[str, GpuState]:
        return dict(self._applied)

    # -- runtime-PM holds this daemon authored (docs/SAFETY.md S2/S7) -----

    def record_pm_hold(self, gpu: str, restore: str) -> None:
        """Record that this daemon put `power/control=on` for `gpu` and owes
        it a write back of `restore`.

        The record is what tells a later daemon start that an `on` on disk is
        ours to release rather than an operator's or another daemon's pin it
        must leave alone (see `shared.safety.evaluate_pm_hold_startup`).
        Persisted immediately: the process that records it is exactly the one
        that may die before it releases it.
        """
        if not isinstance(gpu, str) or not gpu:
            raise ValueError("pm hold gpu must be a non-empty string")
        if not isinstance(restore, str) or not restore:
            raise ValueError("pm hold restore value must be a non-empty string")
        self._pm_hold[gpu] = restore
        self._save()

    def pm_hold_recorded(self, gpu: str) -> str | None:
        """The `power/control` value this daemon owes `gpu`, or None when the
        state file records no hold of ours on it."""
        value = self._pm_hold.get(gpu)
        return value if isinstance(value, str) else (value or {}).get("restore")

    def create_handover(self, transaction: str, gpus: list[str]) -> None:
        normalized = sorted(set(gpu.lower() for gpu in gpus if isinstance(gpu, str)))
        if not isinstance(transaction, str) or not transaction or not normalized or any(not _PCI.fullmatch(gpu) for gpu in normalized):
            raise ValueError("invalid handover")
        if self._handover is not None:
            raise ValueError("handover transaction already exists")
        if any(isinstance(record, dict) and isinstance(record.get("transaction"), str) for record in self._pm_hold.values()):
            raise ValueError("transaction-tagged PM ownership exists")
        self._handover = {"version": 1, "id": transaction, "holds": {gpu: "pending" for gpu in normalized}}
        self._save()

    def handover_restore(self, gpu: str) -> tuple[str, str] | None:
        if not self._handover: return None
        state = self._handover["holds"].get(gpu)
        return (self._handover["id"], "auto") if state == "pending" else None

    def claim_handover(self, gpu: str, transaction: str) -> None:
        if not self._handover or self._handover.get("id") != transaction:
            raise ValueError("unknown handover transaction")
        current = self._pm_hold.get(gpu)
        tagged = {"restore": "auto", "transaction": transaction}
        if self._handover["holds"].get(gpu) == "claimed" and current == tagged:
            return
        if self._handover["holds"].get(gpu) != "pending" or current is not None:
            raise ValueError("handover GPU cannot be claimed")
        self._pm_hold[gpu] = tagged
        self._handover["holds"][gpu] = "claimed"
        self._save()

    def revoke_handover(self, transaction: str) -> None:
        if not self._handover or self._handover.get("id") != transaction:
            raise ValueError("handover transaction does not match")
        self._pm_hold = {g: v for g, v in self._pm_hold.items() if not (isinstance(v, dict) and v.get("transaction") == transaction)}
        self._handover = None; self._save()

    def clear_pm_hold(self, gpu: str) -> None:
        """Drop `gpu`'s record: the hold is released, or it was never ours."""
        record = self._pm_hold.pop(gpu, None)
        if record is not None:
            # A normal release completes this device's transfer too.  Leaving
            # a claimed transaction behind would let a future retry mistake a
            # new operator pin for the already-released legacy hold.
            if isinstance(record, dict) and self._handover and record.get("transaction") == self._handover.get("id"):
                self._handover["holds"].pop(gpu, None)
                if not self._handover["holds"]:
                    self._handover = None
            self._save()

    # -- re-apply history (bounded) ---------------------------------------

    def record_reapply(self, setting: str, value: object, at: float, reason: str, *, gpu: str | None = None) -> None:
        """Append one durable re-apply event and persist immediately.

        `value` is whatever was applied (a number, a mode string, a curve
        list, or None when the value is genuinely unknown), `at` is the
        epoch time in seconds, and `reason` is a short note such as
        "wake from D3cold". The history is capped at
        `MAX_REAPPLY_HISTORY` entries, oldest first out.
        """
        if not isinstance(setting, str) or not setting:
            raise ValueError("re-apply setting must be a non-empty string")
        if not isinstance(reason, str) or not reason:
            raise ValueError("re-apply reason must be a non-empty string")
        if isinstance(at, bool) or not isinstance(at, (int, float)) or not math.isfinite(at):
            raise ValueError("re-apply time must be a finite number of epoch seconds")
        if gpu is not None and (not isinstance(gpu, str) or not gpu):
            raise ValueError("re-apply gpu must be a non-empty string or null")
        entry = {"setting": setting, "value": value, "at": float(at), "reason": reason}
        if gpu is not None:
            entry["gpu"] = gpu
        self._reapply_history.append(entry)
        if len(self._reapply_history) > MAX_REAPPLY_HISTORY:
            self._reapply_history = self._reapply_history[-MAX_REAPPLY_HISTORY:]
        self._save()

    def reapply_history(self) -> list[dict]:
        """Return a copy of the stored re-apply events, oldest first."""
        return [dict(entry) for entry in self._reapply_history]

    def recent_reapply_history(self, gpu: str, limit: int = MAX_STATUS_REAPPLY_HISTORY) -> list[dict]:
        """Return a response-bounded copy of newest events attributed to `gpu`.

        Legacy entries without an identity are deliberately omitted: assigning
        them to every card would invent attribution.
        """
        if not isinstance(gpu, str) or not gpu:
            raise ValueError("runtime history gpu must be a non-empty string")
        matching = [entry for entry in self._reapply_history if entry.get("gpu") == gpu]
        return [dict(entry) for entry in matching[-max(0, min(limit, MAX_STATUS_REAPPLY_HISTORY)):]]

    # -- auto-switch rules -------------------------------------------

    def get_auto_switch(self) -> list[AutoSwitchRule]:
        return list(self._auto_switch)

    def set_auto_switch(self, rules: list[AutoSwitchRule]) -> list[AutoSwitchRule]:
        self._auto_switch = list(rules)
        self._save()
        return self.get_auto_switch()


class LimitsCache:
    """Persists `Limits` per GPU identity (vendor:device:subsystem, per
    docs/SAFETY.md S2) so a runtime-suspended card that has never been
    probed while awake -- or that the daemon restarted while asleep -- can
    still answer `get_limits` with real ranges instead of zeros.

    One JSON file per identity: `<state_dir>/limits-<sanitized id>.json`.
    Atomic write-then-rename, matching the rest of this module.
    """

    def __init__(self, state_dir: str):
        self.state_dir = state_dir
        os.makedirs(self.state_dir, exist_ok=True)

    @staticmethod
    def _sanitize(identity: str) -> str:
        return "".join(c if (c.isalnum() or c in ("-", "_")) else "_" for c in identity)

    def _path(self, identity: str) -> str:
        return os.path.join(self.state_dir, f"{LIMITS_FILE_PREFIX}{self._sanitize(identity)}.json")

    def load(self, identity: str) -> Limits | None:
        """Return the cached `Limits` for `identity`, or None if no cache
        exists yet or the cached file is corrupt (never crashes the caller)."""
        path = self._path(identity)
        if not os.path.exists(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            return Limits.from_dict(raw)
        except (OSError, json.JSONDecodeError, KeyError, ValueError, TypeError):
            return None

    def save(self, identity: str, limits: Limits) -> None:
        """Persist `limits` for `identity`, tagged `source="cached"` so a
        later `load()` (while the card is still asleep) is self-describing;
        callers that serve a fresh `live` read should keep using the
        `Limits` they built, not this cached copy."""
        import dataclasses as _dc

        from shared.protocol import LIMITS_SOURCE_CACHED

        cached = _dc.replace(limits, source=LIMITS_SOURCE_CACHED)
        _atomic_write_json(self._path(identity), cached.to_dict())

    def has(self, identity: str) -> bool:
        return os.path.exists(self._path(identity))
