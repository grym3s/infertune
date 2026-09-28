# Transactional Delivery Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add versioned state/config migration, protocol capability negotiation, atomic Linux upgrades with rollback, locked release inputs, and reproducible provenance artifacts.

**Architecture:** Schema migration and protocol negotiation are pure Python boundaries with fail-closed future versions. A testable release coordinator stages immutable version directories and switches one `current` symlink only after validation; service health failure rolls the symlink and service back. One release builder derives version, lock, checksums, SBOM, changelog, and manifest from a clean checkout.

**Tech Stack:** Python 3.12+, JSON, systemd, shell entry scripts, PyInstaller, pytest, GitHub Actions

**Spec:** `docs/superpowers/specs/2026-09-23-radeontune-ai-first-1.0-design.md`

## Global Constraints

- State/config migrations are forward-only and preserve a last-known-good copy.
- Unknown future schemas fail closed without rewriting the source file.
- Protocol 1.x changes are additive; a major mismatch is explicit.
- Linux releases live under `/opt/radeontune/releases/${VERSION}` with an atomic `/opt/radeontune/current` link.
- Release installation uses hash-locked dependencies and artifacts carry version, checksums, SBOM, changelog, and build manifest.

## Review Focus

- A migration interrupted between backup and replace must leave a loadable old or new file, never a half-written file.
- A health-check timeout after symlink switch must restore both previous link and service state.
- A first install has no previous link and still removes a failed staged release safely.
- Client/daemon capability gaps remain visible as unsupported rather than disappearing from the UI.
- A dirty or untracked checkout must refuse a release build, including untracked generated artifacts outside ignored paths.

---

### Task 1: Add reusable versioned JSON migrations

**Files:**
- Create: `shared/schema.py`
- Modify: `daemon/state.py`
- Modify: `client/controller_config.py`
- Create: `tests/test_schema_migrations.py`
- Modify: `tests/test_volatility.py`
- Modify: `tests/test_controller_config.py`

**Interfaces:**
- Consumes: unversioned daemon state and controller config.
- Produces: `SchemaRegistry(current_version, migrations)`, `load_versioned_json(path, registry)`, `write_versioned_json(path, payload, version)`, `UnsupportedSchemaVersion`, and `.last-good` backups.

- [x] **Step 1: Write migration safety tests**

```python
def test_unversioned_state_migrates_to_one_and_keeps_backup(tmp_path):
    path = write_json(tmp_path / "state.json", {"applied": {}})
    loaded = load_versioned_json(path, DAEMON_STATE_SCHEMA)
    assert loaded["schema_version"] == 1
    assert json.loads((tmp_path / "state.json.last-good").read_text()) == {"applied": {}}


def test_future_schema_is_not_rewritten(tmp_path):
    path = write_json(tmp_path / "state.json", {"schema_version": 9, "applied": {}})
    before = path.read_bytes()
    with pytest.raises(UnsupportedSchemaVersion):
        load_versioned_json(path, DAEMON_STATE_SCHEMA)
    assert path.read_bytes() == before
```

- [x] **Step 2: Implement ordered, idempotent migration**

```python
@dataclass(frozen=True)
class SchemaRegistry:
    current_version: int
    migrations: Mapping[int, Callable[[dict[str, object]], dict[str, object]]]

    def migrate(self, payload: dict[str, object]) -> dict[str, object]:
        version = int(payload.get("schema_version", 0))
        if version > self.current_version:
            raise UnsupportedSchemaVersion(version, self.current_version)
        result = copy.deepcopy(payload)
        while version < self.current_version:
            result = self.migrations[version](result)
            version += 1
            result["schema_version"] = version
        return result
```

Backup the original bytes once, write/fsync a sibling temporary file, and replace atomically. A second load performs no write.

- [x] **Step 3: Integrate daemon and controller stores**

`DaemonState` reports an actionable startup error for unsupported schema; it does not silently start clean. Controller configuration uses the same loader and preserves its existing typed validation.

- [x] **Step 4: Run and commit**

```bash
.venv/bin/python -m pytest -q tests/test_schema_migrations.py tests/test_volatility.py tests/test_profiles.py tests/test_controller_config.py
git add shared/schema.py daemon/state.py client/controller_config.py tests/test_schema_migrations.py tests/test_volatility.py tests/test_controller_config.py
git commit -m "feat: migrate versioned state with last-known-good backups"
```

### Task 2: Negotiate protocol major version and capabilities

**Files:**
- Modify: `shared/protocol.py`
- Modify: `client/ipc_client.py`
- Modify: `daemon/ipc_server.py`
- Modify: `client/ui/main_window.py`
- Modify: `client/cli.py`
- Modify: `tests/test_protocol.py`
- Modify: `tests/test_ipc_client.py`
- Modify: `tests/test_daemon_ipc.py`
- Modify: `tests/test_cli.py`

**Interfaces:**
- Consumes: `hello` request/response.
- Produces: `PROTOCOL_VERSION = "1.0"`, `Capability(name, version)`, `HelloResult`, `ERROR_INCOMPATIBLE_PROTOCOL`, and `AsyncIpcClient.supports(name, min_version=1)`.

- [x] **Step 1: Write compatibility tests**

```python
def test_older_1x_client_accepts_additive_capabilities():
    result = HelloResult.from_dict({"name": "tunerd", "version": "1.4.0", "protocol": "1.1", "capabilities": {"runtime_evidence": 1}})
    assert result.protocol_major == 1
    assert result.supports("runtime_evidence")


async def test_protocol_major_mismatch_is_specific(client, daemon):
    client.protocol_version = "2.0"
    with pytest.raises(JsonRpcError) as exc:
        await client.connect()
    assert exc.value.code == ERROR_INCOMPATIBLE_PROTOCOL
```

- [x] **Step 2: Implement additive hello fields**

Old clients may omit protocol/capabilities and are treated as protocol 1 with no optional capabilities. New clients reject a different major before any mutation. UI and CLI show “unsupported by connected daemon” when a requested capability is absent.

- [x] **Step 3: Run and commit**

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_protocol.py tests/test_ipc_client.py tests/test_daemon_ipc.py tests/test_cli.py tests/test_full_app.py
git add shared/protocol.py client/ipc_client.py daemon/ipc_server.py client/ui/main_window.py client/cli.py tests/test_protocol.py tests/test_ipc_client.py tests/test_daemon_ipc.py tests/test_cli.py
git commit -m "feat: negotiate RadeonTune protocol capabilities"
```

### Task 3: Implement the atomic Linux release coordinator

**Files:**
- Create: `packaging/release/__init__.py`
- Create: `packaging/release/coordinator.py`
- Create: `tests/package_sandbox.py`
- Modify: `packaging/install-linux.sh`
- Modify: `packaging/uninstall-linux.sh`
- Modify: `packaging/install-user.sh`
- Modify: `packaging/tunerd.service`
- Create: `tests/test_release_coordinator.py`
- Modify: `tests/test_packaging_uninstall.py`

**Interfaces:**
- Consumes: staged release tree, version, `ServiceManager` abstraction, IPC health probe.
- Produces: `ReleaseCoordinator.install(stage, version)`, `.upgrade(stage, version)`, `.rollback()`, `.uninstall(keep_data)`, `ReleaseReceipt`, and the isolated `python -m tests.package_sandbox` lifecycle harness consumed by release acceptance.

- [x] **Step 1: Write fresh/upgrade/rollback tests under a temporary root**

```python
def test_successful_upgrade_switches_current_after_validation(layout, coordinator):
    layout.install_existing("1.0.0")
    receipt = coordinator.upgrade(layout.stage("1.1.0"), "1.1.0")
    assert layout.current_version == "1.1.0"
    assert receipt.health_confirmed is True
    assert coordinator.service.events == ["stop", "start", "health"]


def test_failed_health_restores_link_and_service(layout, coordinator):
    layout.install_existing("1.0.0")
    coordinator.health.fail("socket timeout")
    with pytest.raises(UpgradeRolledBack):
        coordinator.upgrade(layout.stage("1.1.0"), "1.1.0")
    assert layout.current_version == "1.0.0"
    assert coordinator.service.events == ["stop", "start", "health", "stop", "start", "health"]
```

- [x] **Step 2: Implement stage-validate-switch-health transaction**

Validate manifest/checksums and create the complete venv before stopping the old service. Then stop, atomically replace `current`, start, and poll `hello` with a bounded timeout. On failure, stop, restore the previous link, restart, recheck, and retain a failure receipt. A first-install failure removes only its staged/version directory.

- [x] **Step 3: Make scripts thin guarded entry points**

System paths default to `/opt/radeontune/releases` and `/opt/radeontune/current`; tests override one explicit root. User uninstall stops/disables the controller service before deleting any executable. All uninstall paths remain idempotent and bounded.

Implement `tests.package_sandbox` with a temporary filesystem root, fake systemd state machine, real subprocess entry points, and real IPC health sockets inside the namespace. Before every write or removal, require `Path.resolve().is_relative_to(root.resolve())`; otherwise raise `UnsafeSandboxPath`.

- [x] **Step 4: Run and commit**

```bash
.venv/bin/python -m pytest -q tests/test_release_coordinator.py tests/test_packaging_uninstall.py tests/test_install_handover.py
bash -n packaging/install-linux.sh packaging/install-user.sh packaging/uninstall-linux.sh
git add packaging/release packaging/install-linux.sh packaging/uninstall-linux.sh packaging/install-user.sh packaging/tunerd.service tests/package_sandbox.py tests/test_release_coordinator.py tests/test_packaging_uninstall.py
git commit -m "feat: install Linux releases atomically with rollback"
```

### Task 4: Lock release dependencies and centralize version identity

**Files:**
- Create: `shared/version.py`
- Modify: `pyproject.toml`
- Create: `requirements.lock`
- Create: `tools/lock_release.py`
- Create: `tests/test_release_inputs.py`

**Interfaces:**
- Consumes: project dependencies and downloaded wheel metadata.
- Produces: `__version__`, a hash-locked requirements file, and `python tools/lock_release.py --python 3.12 --platform linux_x86_64`.

- [x] **Step 1: Write single-version and hash-lock tests**

```python
def test_project_and_runtime_share_one_version():
    project = tomllib.loads(Path("pyproject.toml").read_text())
    assert project["project"]["dynamic"] == ["version"]
    assert version_from_setuptools_config(project) == __version__


def test_every_locked_requirement_has_sha256_hash():
    entries = parse_requirements_lock(Path("requirements.lock"))
    assert entries
    assert all(entry.version_is_exact and entry.sha256_hashes for entry in entries)
```

Define `version_from_setuptools_config`, `parse_requirements_lock`, and the `LockedRequirement` test parser in `tests/test_release_inputs.py`; they parse only the declared dynamic-version configuration and normalized lock grammar used by this task.

- [x] **Step 2: Implement one version source**

Set `__version__ = "1.0.0"` in `shared/version.py`; configure setuptools dynamic version lookup and import it for daemon/client/report/build metadata.

- [x] **Step 3: Implement deterministic lock generation**

The tool creates a temporary directory, asks pip to download the Linux CPython 3.12 wheel set for exact resolved versions, hashes every wheel, and writes normalized `name==version --hash=sha256:${DIGEST}` entries in sorted order. The release installer uses `pip install --require-hashes -r requirements.lock`.

- [x] **Step 4: Run and commit**

```bash
.venv/bin/python tools/lock_release.py --python 3.12 --platform linux_x86_64
.venv/bin/python -m pytest -q tests/test_release_inputs.py
git add shared/version.py pyproject.toml requirements.lock tools/lock_release.py tests/test_release_inputs.py
git commit -m "build: lock release dependencies and version identity"
```

### Task 5: Build release provenance and CI gates

**Files:**
- Create: `tools/build_release.py`
- Create: `tools/verify_release.py`
- Create: `.github/workflows/verify.yml`
- Create: `.github/workflows/release.yml`
- Create: `CHANGELOG.md`
- Modify: `packaging/radeontune.spec`
- Create: `tests/test_release_provenance.py`
- Modify: `docs/BUILD-REPORT-2026-09-05.md`

**Interfaces:**
- Consumes: clean Git checkout, `requirements.lock`, PyInstaller spec, test results.
- Produces: versioned archive/binaries, `SHA256SUMS`, CycloneDX `sbom.cdx.json`, `build-manifest.json`, changelog excerpt, and verification result. `tools/build_release.py --commit REV --out DIR --work-root DIR` exits 0 and writes `DIR/${VERSION}` plus the isolated checkout/venv under the work root; dirty checkout, invalid revision, test/build failure, or existing non-empty output exits 2 without publishing a partial version directory. `tools/verify_release.py RELEASE_DIR` exits 0 only when manifest, hashes, SBOM, version, frozen mock self-test, and required files all verify; any mismatch exits 1 and prints each failed check.

- [x] **Step 1: Write clean-tree and manifest tests**

```python
def test_release_builder_refuses_dirty_checkout(tmp_repo):
    (tmp_repo / "untracked.txt").write_text("dirty")
    with pytest.raises(DirtyCheckout):
        build_release(tmp_repo)


def test_manifest_matches_every_artifact(release_dir):
    verify_release(release_dir)
    manifest = json.loads((release_dir / "build-manifest.json").read_text())
    assert manifest["version"] == __version__
    assert set(manifest["artifacts"]) == artifact_files(release_dir)


def test_build_and_verify_cli_contract(clean_repo, tmp_path):
    work = tmp_path / "work"
    out = tmp_path / "release"
    built = run_tool("tools/build_release.py", "--commit", "HEAD", "--out", out, "--work-root", work, cwd=clean_repo)
    assert built.returncode == 0
    assert (out / __version__ / "build-manifest.json").is_file()
    assert run_tool("tools/verify_release.py", out / __version__).returncode == 0
```

- [x] **Step 2: Implement provenance generation**

Build from `git archive HEAD` extracted into a temporary directory, install locked dependencies, run PyInstaller, execute mock self-tests, hash artifacts, and emit an SBOM containing package name/version/hash/license/source for every locked wheel. Manifest records commit, dirty=false, Python/platform, commands, test counts, artifact hashes, and evidence class.

- [x] **Step 3: Add CI workflows**

Verify workflow runs unit/offscreen suites and packaging simulations on Linux. Release workflow triggers only on a matching signed version tag, rebuilds from a clean checkout, calls the release verifier, and uploads artifacts without deploying/installing them.

- [x] **Step 4: Run focused and full suites**

```bash
.venv/bin/python -m pytest -q tests/test_schema_migrations.py tests/test_protocol.py tests/test_release_coordinator.py tests/test_release_inputs.py tests/test_release_provenance.py tests/test_packaging_uninstall.py
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
git add tools/build_release.py tools/verify_release.py .github/workflows/verify.yml .github/workflows/release.yml CHANGELOG.md packaging/radeontune.spec tests/test_release_provenance.py docs/BUILD-REPORT-2026-09-05.md
git commit -m "build: produce verified RadeonTune release provenance"
```

## Ledger closure — 2026-09-28 (agent: halo/Hermes)

All five tasks landed (migrations/protocol/coordinator in `ec4a6fc`, version
identity + lock in `4e49571`). Every create/modify path verified present at HEAD
`a273aab`. Fresh evidence (this closure): `tests/test_protocol.py
test_schema_migrations.py test_release_inputs.py test_release_coordinator.py` →
**74 passed, exit 0**. CI workflows `.github/workflows/verify.yml` +
`release.yml` exist; note run 36201053736 failed to start on the GitHub
Actions billing/spending-limit error (infrastructure, not code) — CI-green on
a funded run is still outstanding. Full canonical suite green at `a273aab`.
