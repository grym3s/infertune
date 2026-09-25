"""Safety contracts for reusable on-disk JSON schema migrations."""

import json

import pytest

import shared.schema as schema
from shared.schema import (
    SchemaRegistry,
    UnsupportedSchemaVersion,
    load_versioned_json,
    write_versioned_json,
)


SCHEMA = SchemaRegistry(2, {
    0: lambda payload: {**payload, "first": True},
    1: lambda payload: {**payload, "second": True},
})


def test_migration_runs_in_order_and_keeps_original_bytes(tmp_path):
    path = tmp_path / "state.json"
    original = b'{"applied": {}}\n'
    path.write_bytes(original)

    loaded = load_versioned_json(path, SCHEMA)

    assert loaded == {"applied": {}, "first": True, "second": True, "schema_version": 2}
    assert path.with_name("state.json.last-good").read_bytes() == original
    assert json.loads(path.read_text()) == loaded


def test_current_schema_is_read_only_even_with_existing_backup(tmp_path):
    path = tmp_path / "state.json"
    original = b'{"schema_version": 2, "applied": {}}\n'
    path.write_bytes(original)

    assert load_versioned_json(path, SCHEMA)["schema_version"] == 2
    assert path.read_bytes() == original
    assert not path.with_name("state.json.last-good").exists()


def test_second_load_after_migration_does_not_rewrite_file_or_backup(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    path.write_bytes(b'{"applied": {}}\n')
    load_versioned_json(path, SCHEMA)
    migrated = path.read_bytes()
    backup = path.with_name("state.json.last-good").read_bytes()

    def fail_write(*args):
        raise AssertionError("current schema should not write")

    monkeypatch.setattr(schema, "_atomic_write_bytes", fail_write)

    load_versioned_json(path, SCHEMA)

    assert path.read_bytes() == migrated
    assert path.with_name("state.json.last-good").read_bytes() == backup


def test_future_schema_fails_closed_without_backup_or_rewrite(tmp_path):
    path = tmp_path / "state.json"
    original = b'{"schema_version": 9, "applied": {}}\n'
    path.write_bytes(original)

    with pytest.raises(UnsupportedSchemaVersion, match="9"):
        load_versioned_json(path, SCHEMA)

    assert path.read_bytes() == original
    assert not path.with_name("state.json.last-good").exists()


def test_failed_migration_leaves_original_untouched(tmp_path):
    path = tmp_path / "state.json"
    original = b'{"applied": {}}\n'
    path.write_bytes(original)
    broken = SchemaRegistry(1, {0: lambda payload: (_ for _ in ()).throw(ValueError("bad"))})

    with pytest.raises(ValueError, match="bad"):
        load_versioned_json(path, broken)

    assert path.read_bytes() == original


def test_replace_failure_after_backup_keeps_loadable_original(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    original = b'{"applied": {}}\n'
    path.write_bytes(original)
    replace = schema.os.replace

    def fail_main_replace(source, destination):
        if str(destination) == str(path):
            raise OSError("replace interrupted")
        replace(source, destination)

    monkeypatch.setattr(schema.os, "replace", fail_main_replace)

    with pytest.raises(OSError, match="replace interrupted"):
        load_versioned_json(path, SCHEMA)

    assert json.loads(path.read_text()) == {"applied": {}}
    assert path.with_name("state.json.last-good").read_bytes() == original


def test_unverified_backup_prevents_replacing_original(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    original = b'{"applied": {}}\n'
    path.write_bytes(original)
    write = schema._atomic_write_bytes

    def damage_backup(destination, data):
        if str(destination).endswith(".last-good"):
            data = b"damaged"
        write(destination, data)

    monkeypatch.setattr(schema, "_atomic_write_bytes", damage_backup)

    with pytest.raises(OSError, match="backup"):
        load_versioned_json(path, SCHEMA)

    assert path.read_bytes() == original


def test_writer_persists_explicit_version(tmp_path):
    path = tmp_path / "state.json"

    write_versioned_json(path, {"applied": {}}, 2)

    assert json.loads(path.read_text()) == {"applied": {}, "schema_version": 2}
