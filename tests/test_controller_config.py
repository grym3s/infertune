"""Tests for the versioned controller configuration and typed workload rules.

These pin three things:

- a ``RuleSelector`` requires exactly the identity field for its kind,
- a legacy ``workload`` rule migrates to a ``workload-class`` selector
  without guessing an identity that was never recorded, and
- a future ``schema_version`` fails closed and leaves the file untouched.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from client.controller_config import (
    CONTROLLER_CONFIG_VERSION,
    ControllerConfig,
    RuleSelector,
    TypedWorkloadRule,
    UnsupportedConfigVersion,
    load_controller_config,
    migrate_controller_config,
    save_controller_config,
)


def write_json(path: Path, payload: dict) -> Path:
    path.write_text(json.dumps(payload))
    return path


# ---------------------------------------------------------------------------
# RuleSelector: the required field is a function of the kind.
# ---------------------------------------------------------------------------


def test_rule_selector_requires_fields_for_its_kind():
    with pytest.raises(ValueError, match="endpoint"):
        RuleSelector(kind="endpoint", endpoint=None)
    with pytest.raises(ValueError, match="model"):
        RuleSelector(kind="model", model=None)
    with pytest.raises(ValueError, match="application_id"):
        RuleSelector(kind="application", application_id=None)


def test_rule_selector_idle_needs_no_identity():
    assert RuleSelector(kind="idle").endpoint is None
    assert RuleSelector(kind="workload-class", workload_class="gaming").application_id is None


def test_workload_class_selector_requires_its_class():
    with pytest.raises(ValueError, match="workload_class"):
        RuleSelector(kind="workload-class")


def test_rule_selector_rejects_unknown_kind():
    with pytest.raises(ValueError):
        RuleSelector(kind="bogus")


# ---------------------------------------------------------------------------
# TypedWorkloadRule: id, selector, profile, enabled, priority.
# ---------------------------------------------------------------------------


def test_typed_workload_rule_defaults_priority_and_enabled():
    rule = TypedWorkloadRule(
        id="r1", selector=RuleSelector(kind="idle"), profile="Stock"
    )
    assert rule.enabled is True
    assert rule.priority == 0


def test_typed_workload_rule_requires_nonempty_id_and_profile():
    with pytest.raises(ValueError):
        TypedWorkloadRule(id="", selector=RuleSelector(kind="idle"), profile="Stock")
    with pytest.raises(ValueError):
        TypedWorkloadRule(id="r1", selector=RuleSelector(kind="idle"), profile="")


# ---------------------------------------------------------------------------
# Round-trip: save then load is identity.
# ---------------------------------------------------------------------------


def test_save_then_load_round_trips(tmp_path):
    config = ControllerConfig(
        schema_version=CONTROLLER_CONFIG_VERSION,
        rules=[
            TypedWorkloadRule(
                id="r1",
                selector=RuleSelector(kind="endpoint", endpoint="127.0.0.1:8012"),
                profile="AI",
                priority=1,
            ),
            TypedWorkloadRule(
                id="r2", selector=RuleSelector(kind="idle"), profile="Stock"
            ),
        ],
        idle_profile="Stock",
    )
    path = tmp_path / "controller.json"
    save_controller_config(config, path)
    loaded = load_controller_config(path)
    assert loaded.schema_version == CONTROLLER_CONFIG_VERSION
    assert [r.id for r in loaded.rules] == ["r1", "r2"]
    assert loaded.rules[0].selector.endpoint == "127.0.0.1:8012"
    assert loaded.rules[0].priority == 1
    assert loaded.idle_profile == "Stock"


def test_duplicate_rule_ids_are_rejected(tmp_path):
    path = write_json(
        tmp_path / "controller.json",
        {
            "schema_version": CONTROLLER_CONFIG_VERSION,
            "rules": [
                {"id": "r1", "selector": {"kind": "idle"}, "profile": "Stock"},
                {"id": "r1", "selector": {"kind": "idle"}, "profile": "Game"},
            ],
            "idle_profile": "Stock",
        },
    )
    with pytest.raises(ValueError, match="duplicate"):
        load_controller_config(path)


# ---------------------------------------------------------------------------
# Legacy migration: a workload-class rule with no identity.
# ---------------------------------------------------------------------------


def test_legacy_workload_rule_migrates_without_guessing_identity(tmp_path):
    path = write_json(
        tmp_path / "controller.json",
        {"rules": [{"workload": "gaming", "profile": "Game", "enabled": True}]},
    )
    config = load_controller_config(path)
    assert config.rules[0].selector.kind == "workload-class"
    assert config.rules[0].selector.workload_class == "gaming"
    assert config.rules[0].selector.application_id is None
    assert config.rules[0].profile == "Game"
    assert json.loads(path.read_text())["schema_version"] == 1
    assert json.loads((tmp_path / "controller.json.last-good").read_text()) == {
        "rules": [{"workload": "gaming", "profile": "Game", "enabled": True}]
    }


def test_controller_state_round_trips_with_override(tmp_path):
    path = tmp_path / "controller.json"
    config = ControllerConfig(
        schema_version=CONTROLLER_CONFIG_VERSION,
        controller_state={"mode": "gaming-active", "override": {"mode": "gaming-active", "profile": "Game"}},
    )

    save_controller_config(config, path)

    assert load_controller_config(path).controller_state == config.controller_state


def test_migrate_controller_config_is_idempotent_on_v1(tmp_path):
    path = write_json(
        tmp_path / "controller.json",
        {
            "schema_version": CONTROLLER_CONFIG_VERSION,
            "rules": [
                {"id": "r1", "selector": {"kind": "idle"}, "profile": "Stock"}
            ],
            "idle_profile": "Stock",
        },
    )
    once = migrate_controller_config(path)
    assert once.schema_version == CONTROLLER_CONFIG_VERSION
    twice = migrate_controller_config(path)
    assert [r.id for r in once.rules] == [r.id for r in twice.rules]


# ---------------------------------------------------------------------------
# Future versions fail closed and preserve the file byte-for-byte.
# ---------------------------------------------------------------------------


def test_future_config_fails_closed_and_preserves_file(tmp_path):
    path = write_json(tmp_path / "controller.json", {"schema_version": 99, "rules": []})
    before = path.read_bytes()
    with pytest.raises(UnsupportedConfigVersion):
        load_controller_config(path)
    assert path.read_bytes() == before
    assert not (tmp_path / "controller.json.last-good").exists()


def test_unknown_version_zero_is_not_a_valid_config(tmp_path):
    path = write_json(tmp_path / "controller.json", {"schema_version": 0, "rules": []})
    with pytest.raises(UnsupportedConfigVersion):
        load_controller_config(path)
