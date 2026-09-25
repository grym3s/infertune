"""PyInstaller build spec: one-dir bundles for both `radeontune` (the GUI)
and `tunerd` (the daemon), per docs/ARCHITECTURE.md "Packaging".

Build with: .venv/bin/pyinstaller packaging/radeontune.spec
Output:     dist/radeontune/radeontune[.exe]   (client/app.py entry point)
            dist/tunerd/tunerd[.exe]           (daemon/tunerd.py entry point)

Smoke test (docs body): dist/radeontune/radeontune --mock --selftest must
start offscreen and exit 0 within a few seconds:
    QT_QPA_PLATFORM=offscreen dist/radeontune/radeontune --mock --selftest
"""

import os

block_cipher = None

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(SPEC)))

# client/ui/styles.qss is loaded at runtime by client.app.load_stylesheet()
# via a path relative to the installed client package, not imported as
# Python source -- PyInstaller's import analysis can't see it, so it has
# to be added explicitly as a data file.
_client_datas = [
    (os.path.join(REPO_ROOT, "client", "ui", "styles.qss"), os.path.join("client", "ui")),
]

_hidden_imports_common = [
    "shared.protocol",
    "shared.version",
    "shared.schema",
    "shared.jsonline_transport",
    "shared.safety",
    "shared.profiles",
]

radeontune_a = Analysis(
    [os.path.join(REPO_ROOT, "packaging", "entrypoints", "radeontune_main.py")],
    pathex=[REPO_ROOT],
    binaries=[],
    datas=_client_datas,
    hiddenimports=_hidden_imports_common
    + [
        "client.cli",
        "client.ipc_client",
        "client.windows_pipe",
        "client.binner",
        "client.ui.main_window",
        "client.ui.widgets.telemetry_hud",
        "client.ui.widgets.fan_curve_editor",
        "client.ui.widgets.oc_sliders",
        "client.ui.widgets.profile_manager",
        "client.ui.widgets.binner_page",
        "pyqtgraph",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    cipher=block_cipher,
)
radeontune_pyz = PYZ(radeontune_a.pure, radeontune_a.zipped_data, cipher=block_cipher)
radeontune_exe = EXE(
    radeontune_pyz,
    radeontune_a.scripts,
    [],
    exclude_binaries=True,
    name="radeontune",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
radeontune_coll = COLLECT(
    radeontune_exe,
    radeontune_a.binaries,
    radeontune_a.zipfiles,
    radeontune_a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="radeontune",
)

tunerd_a = Analysis(
    [os.path.join(REPO_ROOT, "packaging", "entrypoints", "tunerd_main.py")],
    pathex=[REPO_ROOT],
    binaries=[],
    datas=[],
    hiddenimports=_hidden_imports_common
    + [
        "daemon.ipc_server",
        "daemon.windows_pipe",
        "daemon.state",
        "daemon.watchdog",
        "daemon.drivers",
        "daemon.drivers.base",
        "daemon.drivers.mock_driver",
        "daemon.drivers.linux_sysfs",
        "daemon.drivers.win_adlx",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    cipher=block_cipher,
)
tunerd_pyz = PYZ(tunerd_a.pure, tunerd_a.zipped_data, cipher=block_cipher)
tunerd_exe = EXE(
    tunerd_pyz,
    tunerd_a.scripts,
    [],
    exclude_binaries=True,
    name="tunerd",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
tunerd_coll = COLLECT(
    tunerd_exe,
    tunerd_a.binaries,
    tunerd_a.zipfiles,
    tunerd_a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="tunerd",
)
