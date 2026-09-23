from __future__ import annotations

import pytest

from daemon import handover
from daemon.readiness import evaluate_status


GPU = "0000:03:00.0"


def test_transfer_is_versioned_one_shot_and_idempotent(tmp_path):
    handover.create(str(tmp_path), [GPU])
    assert handover.load(str(tmp_path)) == {GPU: "auto"}
    assert handover.consume(str(tmp_path), GPU) == "auto"
    assert handover.consume(str(tmp_path), GPU) is None


def test_malformed_transfer_fails_closed(tmp_path):
    (tmp_path / handover.FILENAME).write_text('{"version": 99, "holds": {}}')
    with pytest.raises(ValueError): handover.load(str(tmp_path))


def test_required_gpu_must_be_present_evaluated_and_held():
    status = {"eviction_guard": {"ready": True, "gpus": {GPU: {"evaluated": True, "holding": False}}}}
    assert evaluate_status(status, (GPU,))[0] is False
    status["eviction_guard"]["gpus"][GPU]["holding"] = True
    assert evaluate_status(status, (GPU,))[0] is True
