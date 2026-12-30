<p align="center">
  <img src="docs/assets/infertune-hero-banner.png" alt="InferTune Studio — Native AMD GPU Instrument" width="100%" />
</p>

<h1 align="center">InferTune Studio</h1>

<p align="center">
  <strong>Native AMD RDNA GPU telemetry, thermal cutaway, and readback-verified tuning for local AI workstations.</strong><br/>
  Zero Electron · Zero <code>/dev/dri</code> wakes · Linux &amp; Windows x64
</p>

<p align="center">
  <a href="https://github.com/grym3s/infertune/releases/tag/v0.3.0-beta"><img src="https://img.shields.io/badge/Release-v0.3.0--beta-f59e0b?style=for-the-badge" alt="Beta Release" /></a>
  <a href="https://github.com/grym3s/infertune/releases/tag/v0.3.0-beta"><img src="https://img.shields.io/badge/Windows_Installer-InferTuneStudio--Setup--x64.exe_(3.36_MiB)-ff4f18?style=for-the-badge&logo=windows" alt="Windows Installer" /></a>
  <a href="https://github.com/grym3s/infertune/releases/tag/v0.3.0-beta"><img src="https://img.shields.io/badge/Linux_x64-Native_Suite-10b981?style=for-the-badge&logo=linux" alt="Linux Suite" /></a>
  <a href="https://github.com/grym3s/infertune/actions/workflows/windows-release.yml"><img src="https://img.shields.io/github/actions/workflow/status/grym3s/infertune/windows-release.yml?branch=main&label=Windows%20CI&style=for-the-badge" alt="Windows CI" /></a>
</p>

---

## Why InferTune

Most GPU utilities bundle 250–400 MiB of Electron or Qt, poll `/dev/dri/*` (keeping idle discrete GPUs awake and burning power), and fire-and-forget hardware writes.

**InferTune Studio** is a single-threaded, capability-isolated native instrument engineered for AMD GPUs and dual-GPU local inference workstations (RDNA 2/3/4, Radeon PRO, CDNA/Instinct, and Ryzen APUs):

- **Proves every write by readback:** Transactional `apply -> readback -> verify -> rollback` engine ([`infertune_core/tx.blood`](blood/pkgs/infertune_core/tx.blood)) rejects out-of-range inputs and rolls back mismatches automatically.
- **Never wakes a sleeping GPU:** Reads Linux `sysfs` / `hwmon` / `procfs` directly with **zero `/dev/dri` opens** (verified via `strace`).
- **Sibling-controller safe:** Detects active `lactd` on Linux and enforces `READ-ONLY GUARD` automatically so two daemons never fight over sysfs.
- **Tiny native footprint:** **`3.36 MiB`** single-file Windows installer (`InferTuneStudio-Setup-x64.exe`), **`3.8 MiB`** full 4-binary Linux suite, and **`2.9 MiB` flat live `VmRSS`** (`0.0%` drift across 5 soak waves).

---

## Obsidian Foundry & Titanium Lab Themes

Press **`T`** anytime to switch instantaneously between **Obsidian Foundry** (brushed gunmetal) and **Titanium Lab** (Braun / Teenage Engineering anodized silver daylight).

<p align="center">
  <img src="docs/assets/infertune-dual-theme-poster.png" alt="InferTune Studio Obsidian Foundry and Titanium Lab themes" width="100%" />
</p>

### Live Hardware, Inference Optimizer & 4-Lane Telemetry

| Live Host Hardware (R9700 + 8060S) | Inference Benchmark & Pareto Optimizer (`O`) |
|---|---|
| ![Live Hardware](docs/assets/studio-live.png) | ![Inference Optimizer](docs/assets/studio-optimize-obsidian.png) |

| Titanium Optimizer View (`O` + `T`) | 4-Lane Synchronized Telemetry Studio (`F`) |
|---|---|
| ![Titanium Optimizer](docs/assets/studio-optimize-titanium.png) | ![4-Lane Telemetry](docs/assets/studio-telemetry.png) |

| Live VRAM Process Monitor & Auto-Switch (`H`) | Multi-Language i18n (8 Built-In + Custom JSON) |
|---|---|
| ![Live VRAM Process Monitor](docs/assets/studio-v030-hardware-vram.png) | ![Multi-Language Studio](docs/assets/studio-v030-zhcn.png) |

### Key Instrument Controls
- **Zero-Config Inference Auto-Discovery & Pareto Optimizer (`O`):** Automatically discovers and connects to running local LLM servers (`Ferrite`, `llama-server`, `Ollama`, `vLLM`, `LM Studio`, `Lemonade`, `SGLang`, `KoboldCpp`) via a zero-CORS loopback bridge—including custom ports on Linux (`/proc/net/tcp`) and standard ports + env hints on Windows. Ranks generative chat models ahead of embed/rerank endpoints, counts both standard and thinking-model (`reasoning_content`) streams, samples live GPU Watts/°C at 10 Hz, plots the Pareto frontier, and offers review-first **Save / Save & Apply / Export JSON**.
- **Daily-Driver Daemon Safety (`infertuned`):** Active 1 Hz thermal emergency watchdog (`≥95°C` forces max fan & safe power), automatic boot profile re-apply, live `/proc` process auto-switch rules, double-locked `lactd` conflict guard, and reversible `swap-from-lact.sh`.
- **Live VRAM Process Monitor (`H`) + `MCLK` & AMD `COMPUTE` Profile:** Real-time per-process VRAM & GTT GiB attribution via `/proc/<pid>/fdinfo` (zero `/dev/dri` opens), plus `OD_MCLK` memory clock and `pp_power_profile_mode` (`AUTO / COMPUTE / 3D / POWER_SAVING`) controls.
- **8 Built-In Languages + Drop-In Community Packs:** Auto-detects locale (`EN`, `简体中文`, `日本語`, `한국어`, `Español`, `Deutsch`, `Français`, `Português`) and loads custom JSON packs from `~/.config/infertune/locales/` or `%APPDATA%\InferTune\locales\`.
- **2.5D Isometric Silicon Cutaway, Twin CNC Rotary Dials & Cubic-Bezier Fan Spline:** Real-time VRM/VRAM/die thermal visualization, power & undervolt dials, bidirectional SCLK ruler, smooth draggable fan curve, and keyboard-first `⌘K`.

---

## Install & Run

### Windows x64 (Beta — Single-File `.exe`)

Download **[`InferTuneStudio-Setup-x64.exe`](https://github.com/grym3s/infertune/releases/tag/v0.3.0-beta)** (`3.36 MiB`) from [GitHub Releases](https://github.com/grym3s/infertune/releases/tag/v0.3.0-beta) and double-click to install:

- Installs `infertune-studio.exe` (static-CRT GUI launcher, zero console flash), `infertune-web.exe`, `infertuned.exe`, `infertune-cli.exe`, and `infertune-tui.exe` with the custom machined-silicon icon.
- Creates Start Menu entries for **InferTune Studio**, **InferTune Studio (Mock Sandbox)**, and **InferTune Terminal TUI**.
- Portable ZIP (`infertune-studio-0.3.0-windows-x64.zip`) is also attached to every release.

> **Windows Beta Note:** Native Windows builds and all `135/135` unit tests pass on `windows-latest` CI. Physical AMD `amdadlx64.dll` hardware receipts are tracked in [`docs/acceptance/windows-beta.md`](docs/acceptance/windows-beta.md).

### Linux x64 (Build from Source with Blood `v0.0.23`)

```sh
git clone https://github.com/grym3s/infertune.git
cd infertune/blood

# Fetch package store deps & run full workspace tests
blood pkg fetch
blood test --all-reaching

# Build all 4 release binaries
blood build --release infertuned.main -o target/infertuned
blood build --release infertune_web.main -o target/infertune-web
blood build --release infertune_cli.main -o target/infertune-cli
blood build --release infertune_tui.main -o target/infertune-tui

# Install InferTune Studio desktop app, launcher & custom hicolor icons
./packaging/install-studio-user.sh
```

Launch from your application menu (**InferTune Studio**) or terminal:

```sh
infertune-studio          # Live read-only sysfs (auto-upgrades to writable if tunerd socket is present)
infertune-studio --mock   # Interactive mock sandbox (test dials, profiles & 85% simulated load)
infertune-studio --tui    # Native retained-frame terminal cockpit
infertune-cli devices     # Read-only PCI/sysfs hardware discovery
```

To test live writable hardware tuning on Linux with 1-command rollback to `lactd`:

```sh
sudo ./blood/packaging/swap-from-lact.sh test-enable
# Roll back anytime:
sudo ./blood/packaging/swap-from-lact.sh rollback-to-lact
```

### Headless Linux / Ubuntu Server Edition (`~1.3 MiB` on Disk, `~1 MiB` RAM)

For headless AI/compute nodes with zero browser, zero desktop icons, and zero web server:

```sh
# Installs ONLY infertuned (--headless, MemoryMax=32M) + infertune-cli
sudo ./blood/packaging/install-headless.sh --enable-boot

# Manage over SSH with zero --socket boilerplate (auto-detects /run/tunerd/tunerd.sock):
infertune-cli status
infertune-cli vram
infertune-cli state 0000:c7:00.0
infertune-cli set-power-cap 0000:c7:00.0 230
infertune-cli set-mclk 0000:c7:00.0 1450
infertune-cli set-profile-mode 0000:c7:00.0 COMPUTE
infertune-cli save-profile R9700-230W-LLM 230 -50 && infertune-cli apply 0000:c7:00.0 R9700-230W-LLM
```

---

## Custom App Icon & Installed Footprint

<p align="center">
  <img src="docs/assets/infertune-studio-icon-preview.png" alt="InferTune Studio custom machined-silicon icon on dark and light docks" width="72%" />
</p>

| Component | Linux x64 ELF | Windows x64 PE32+ | Role |
|---|---|---|---|
| `infertune-web` | `~970 KiB` | `~1.0 MiB` | Embedded Studio v3 UI + HTTP/SSE server + LLM bench bridge |
| `infertuned` | `~900 KiB` | `~660 KiB` | JSON-RPC v1.0 daemon (AF_UNIX / Named Pipes + SCM + watchdog) |
| `infertune-tui` | `~1.18 MiB` | `~1.2 MiB` | Retained-frame true-color terminal cockpit |
| `infertune-cli` | `~370 KiB` | `~407 KiB` | Hardware & daemon IPC CLI |
| `infertune-studio` launcher | `4 KiB` script | `284 KiB` GUI `.exe` | Desktop app entry + custom icon (`48–512px` / `.ico`) |
| **Total Suite / Installer** | **`~3.8 MiB`** installed | **`~3.4 MiB`** Setup `.exe` | Zero Electron, zero Python/Qt runtime required |

---

## Architecture & Capability Isolation

```text
blood/pkgs/
├── infertune_core/       caps: []                         Pure types, safety bounds, tx rollback, watchdog, protocol v1.0
├── infertune_amdgpu/     caps: [.Fs, .Clock]              PM-safe Linux sysfs/hwmon/OD/procfs driver + mock simulator
├── infertune_win_adlx/   caps: [] + Ffi.windows           Windows ADLX C FFI shim (amdadlx64.dll) + FakeBinding tests
├── infertuned/           Poll + Signals / Named Pipe+SCM  Single-threaded JSON-RPC v1.0 daemon & profile store
├── infertune_web/        Embedded HTML5/Canvas/SVG        Zero-dep HTTP/SSE server + InferTune Studio v3 cockpit
├── infertune_tui/        pkg/tui                          Retained-frame terminal cockpit (mouse + keyboard)
└── infertune_cli/        CLI                              Direct read-only sysfs + UNIX socket / Windows pipe client
```

Legacy Python/PySide6 (`daemon/`, `client/`) and Rust (`rust/`) reference implementations remain in the repository alongside protocol specs ([`docs/PROTOCOL.md`](docs/PROTOCOL.md), [`docs/SAFETY.md`](docs/SAFETY.md), [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)).

---

## Verified Gates

- **Test Suite:** `135/135` debug & release tests passing on Linux (`2` Windows-only FFI tests skipped) and `135/135` passing natively on GitHub Actions `windows-latest` (`2` POSIX AF_UNIX tests skipped).
- **Hardware Safety Proof:** `strace` confirmed `0` `/dev/dri` opens and `0` `/sys` writes in read-only mode; `verify_fake_sysfs_tx.py` `9/9` passed (readback, rollback, out-of-range `1002`, iGPU `1003`, sleeping GPU `1005`).
- **5-Wave Stability Soak Gate:** `infertuned` (`2904 kB` mock / `2908 kB` fake-sysfs) and `infertune-web` (`2.9 MiB` HTTP+SSE) held **`0.0%` post-warmup `VmRSS` drift**, `fd=6` (`0` leaks), `1` thread, and clean `SIGTERM` (`rc=0`).

## License

See [`LICENSE`](LICENSE) in this repository.
