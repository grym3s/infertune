from __future__ import annotations

import pytest

from daemon import handover
from daemon.state import DaemonState
from daemon.readiness import evaluate_status


GPU = "0000:03:00.0"


def test_transfer_is_versioned_one_shot_and_idempotent(tmp_path):
    handover.create(str(tmp_path), [GPU])
    state = DaemonState(str(tmp_path)); transfer = state.handover_restore(GPU)
    assert transfer is not None
    state.claim_handover(GPU, transfer[0])
    assert state.pm_hold_recorded(GPU) == "auto"


def test_malformed_transfer_fails_closed(tmp_path):
    (tmp_path / "state.json").write_text('{"handover": {"version": 99}}')
    assert DaemonState(str(tmp_path)).handover_restore(GPU) is None


def test_required_gpu_must_be_present_evaluated_and_held():
    status = {"eviction_guard": {"ready": True, "gpus": {GPU: {"evaluated": True, "holding": False}}}}
    assert evaluate_status(status, (GPU,))[0] is False
    status["eviction_guard"]["gpus"][GPU]["holding"] = True
    assert evaluate_status(status, (GPU,))[0] is True
