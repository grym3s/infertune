# RadeonTune: hardware acceptance (A1)

## Current Linux 1.0 acceptance workflow (2026-09-25)

InferTune is the product goal. RadeonTune is its broader successor app and
`r9700-tunerd` is the earlier R9700-specific installed hardware owner. Their
daemons have separate source and runtime state. A shared product identity does
not permit them to run against the R9700 together.

The A1 card below is historical guidance from 2026-09-11. Its old repository
path, installation state, counts, and manual commands are **not current release
evidence**. The authoritative Linux 1.0 gates are in the [approved design](superpowers/specs/2026-09-23-radeontune-ai-first-1.0-design.md)
and [Plan 8](superpowers/plans/2026-09-23-08-linux-release-acceptance-and-reinstall.md).
All Linux 1.0 gates remain unproven until a single acceptance run contains
passing receipts at the required evidence class and hashed artifacts. Mock,
offscreen, isolated package, installed host, and physical R9700 evidence stay
distinct. A skipped or failed physical result blocks release.

Task 1 supplies the append-only ledger and the read-only preparation boundary.
It does **not** execute the physical matrix or host install. Start one run:

```sh
RUN_ROOT="$(python tools/live_acceptance.py begin --out-root build/acceptance)"
python tools/live_acceptance.py current --out-root build/acceptance
```

The printed absolute path is the only active lease. Every later command takes
`--run-root "$RUN_ROOT"`; a second `begin` fails while that lease is active.
The ledger is `acceptance.jsonl` in the run root. Each receipt records command,
time, exit status, source version and commit, evidence class, observations,
artifact SHA-256 hashes, a previous hash, and its own hash. Corrections append
a new receipt with `--supersedes RECEIPT_ID`; prior lines are never edited.
`record-command` saves and hashes its stdout and stderr transcripts inside the
run root, as well as any explicitly named artifact tree.
`verify-gates` checks the latest receipt per gate, and a pass requires a
nonempty artifact map and the gate's minimum evidence class.

Read-only maintenance preparation:

```sh
python tools/live_acceptance.py preflight --run-root "$RUN_ROOT" --out "$RUN_ROOT/preflight-physical.json"
python tools/physical_linux_matrix.py --run-root "$RUN_ROOT" --artifact build/release/1.0.0
python tools/final_host_lifecycle.py --run-root "$RUN_ROOT" --artifact build/release/1.0.0
```

The latter two commands write **pending** JSON and exit 3. They cannot satisfy
the physical or final host gates. Preflight reads service/process and PCI
identity only; it fails if the reversible `r9700-tunerd.service` owner cannot
be identified, the expected R9700 identity is absent, or RadeonTune already
appears installed. It does not stop services or open a GPU device.

For a later approved maintenance window, `maintenance` requires both the
preflight JSON and a separate operator approval JSON. The approval must have
`approved: true`, a nonempty `operator`, and
`owner_receipt_sha256` equal to the preflight file hash. It also pins the exact
child command and the artifact manifest and workload spec hashes, with a
short expiry. The wrapper confirms
the same systemd unit and PID, stops the owner, proves it stopped, runs one
child, and restores and health-checks the owner after success, failure, TERM,
or cancellation. It passes a signed, short lived exclusive-window receipt to
the child; the physical runner rejects mutation without it. The final host
handover also requires `ship_to_production: true` in the approval JSON. Only
the final host lifecycle child may retain the external service stopped after
successful completion. This approval is an operator decision, never produced
by the preparation commands.

### Stage the physical child before a maintenance window

The physical command imports the Binner's Qt runtime. `/usr/bin/python3` on
this host does not provide it, and the working user venv and T9 checkout are
mutable by a non-root user. Prepare a **root-owned, non-group-writable** source
clone, release copy, and locked Python environment before stopping
`r9700-tunerd.service`. These commands are a staging recipe, not an approval
or a completed hardware test. A root-owned Python 3.12 interpreter must be
provisioned first at `/opt/infertune-python/cpython-3.12-linux-x86_64-gnu/bin/python3.12`.
That provisioning is a separate privileged host-prep action, after operator
approval, using the root-owned `/usr/bin/uv`:

```sh
sudo /usr/bin/uv python install 3.12.14 --install-dir /opt/infertune-python --no-bin
test "$(stat -c %u /opt/infertune-python/cpython-3.12-linux-x86_64-gnu/bin/python3.12)" = 0
```

No provisioning or maintenance command has been run by this document.

```sh
REPO="$(pwd -P)"
ARTIFACT="$(realpath build/release/1.0.0)"
COMMIT="$(/usr/bin/python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["commit"])' "$ARTIFACT/build-manifest.json")"
STAGE="/var/lib/radeontune-acceptance/$(basename "$RUN_ROOT")"
PY312=/opt/infertune-python/cpython-3.12-linux-x86_64-gnu/bin/python3.12
test -x "$PY312" || { echo 'Root-owned Python 3.12 is required'; exit 1; }
sudo install -d -m 0755 "$STAGE"
sudo install -d -m 0755 "$STAGE/release"
sudo git -c safe.directory="$REPO" clone --no-hardlinks --local "$REPO" "$STAGE/source"
sudo git -C "$STAGE/source" checkout --detach "$COMMIT"
sudo cp -r "$ARTIFACT" "$STAGE/release/1.0.0"
sudo install -d -m 0755 "$STAGE/models" "$STAGE/tools"
: "${SELECTED_MODEL_PATH:?Set the operator-reviewed absolute source GGUF path}"
sudo install -o root -g root -m 0644 "$SELECTED_MODEL_PATH" \
  "$STAGE/models/$(basename "$SELECTED_MODEL_PATH")"
sudo /usr/bin/env -i PATH=/usr/bin:/bin /usr/bin/cc \
  -std=c11 -O2 -Wall -Wextra -Werror -I/usr/include/libdrm \
  "$STAGE/source/tools/vram_pressure.c" -o "$STAGE/tools/vram-pressure" \
  -ldrm_amdgpu
if sudo /usr/bin/readelf -d "$STAGE/tools/vram-pressure" | grep -Eq 'RPATH|RUNPATH'; then
  echo 'Unexpected pressure helper runtime search path'; exit 1
fi
if [ -n "${SELECTED_SERVER_DIR:-}" ]; then
  sudo cp -a "$SELECTED_SERVER_DIR" "$STAGE/tools/model-server"
  sudo chown -R root:root "$STAGE/tools/model-server"
fi
sudo "$PY312" -m venv "$STAGE/source/.venv"
sudo "$STAGE/source/.venv/bin/python" -m pip install --require-hashes -r "$STAGE/source/requirements.lock"
sudo "$STAGE/source/.venv/bin/python" -c 'import PySide6; print(PySide6.__version__)'
test -f "$RUN_ROOT/workload-spec.json" || { echo 'Review and supply the workload spec first'; exit 1; }
sudo install -o root -g root -m 0644 "$RUN_ROOT/workload-spec.json" "$STAGE/workload-spec.json"
sudo chmod -R go-w "$STAGE"
"$STAGE/source/.venv/bin/python" "$STAGE/source/tools/live_acceptance.py" preflight \
  --run-root "$RUN_ROOT" --out "$RUN_ROOT/preflight-physical.json"
```

The last command refreshes the read-only preflight receipt from the clean
staged commit. Its source version and commit must match the release manifest;
the earlier preparation preflight from a working checkout is not release
evidence. Keep this file unchanged after the physical window. Use a distinct
`preflight-ship.json` for the later ship window.
If the operator selects the local llama-server build, set
`SELECTED_SERVER_DIR=/home/grymes/.local/opt/llama.cpp/llama-b10784` before
staging and use `$STAGE/tools/model-server/llama-server` as the direct ELF
`server_command[0]`. Review and copy its sibling libraries with the binary.
The selected model source and server command remain operator inputs; copying
them does not establish a live R9700 lane.

Run the maintenance wrapper and child **from that staged clone**, with the
staged release as `--artifact`. The physical child verifies its source commit
against the release manifest, a clean tracked `client/`, `shared/`, and runner,
all staged file ownership/modes, every release file hash against the accepted
provenance receipt, the signed exclusive window, and the selected workload
before starting the packaged daemon. Its workload JSON must name an explicit
loopback endpoint, model ID and absolute model path/mount, throughput source,
absolute load and pressure command argv, `pressure_limit_mb` (1–1024), and
`max_duration_s` (600–1200, per campaign). It also names explicit non-root
`workload_uid` and `workload_gid`. An optional absolute `server_command` argv
starts the selected model server after idle/guard checks, with
`server_start_timeout_s` (5–180). For the reviewed Vulkan server, the signed
spec may include `"server_environment": {"MESA_VK_DEVICE_SELECT": "1002:7551!"}`
to select the R9700; no other environment override is accepted. The runtime
still checks that the discovered server process holds the R9700 render node.
If no server command is given, the already
running endpoint must still prove a model process on the R9700; an iGPU lane
cannot satisfy it. A selected model server from a user installation must be
copied with its required sibling libraries to a root-owned, non-writable
`$STAGE/tools/` directory before approval. The workload spec must name the
staged model under `$STAGE/models/`, with `expected_mountpoint` set to the
actual covering mount from `findmnt -T "$STAGE/models/<model-file>" -no TARGET`
(often `/`, not the `$STAGE/models` directory). The pressure argv is exactly
`["$STAGE/tools/vram-pressure", "--pci", "0000:c7:00.0", "--max-mb", "{max_mb}", "--hold-seconds", "15"]`
(hold may be 1–30 seconds). The runner caps the VRAM allocation to 1,024 MiB
and 5% of measured GTT capacity, which is the guard threshold denominator.
The root-owned direct ELF bytes of pressure, load, and optional server
executables, plus the staged GGUF bytes, must appear in the signed approval
hashes. No endpoint or load command is invented. The signed maintenance command must use
`$STAGE/source/.venv/bin/python` and
`$STAGE/source/tools/physical_linux_matrix.py`, and its artifact argument is
`$STAGE/release/1.0.0`. Each case writes a hashed receipt under
`$RUN_ROOT/physical-linux/`; any failed or skipped case blocks the gate.

The guard case first records readiness and R9700 headroom at the production
90% GTT margin. It then restarts only the private candidate with an **earlier
hold margin** calculated from measured idle use, runs the bounded R9700 VRAM
pressure command, observes hold and release, and restores the 90% margin in
`finally`. The runner requires measured R9700 VRAM use to rise while the
pressure helper is alive, the helper to exit cleanly, and VRAM use and guard
hold to return near baseline afterward. This controlled threshold proves the
guard transition mechanism; it is not a claim that bounded pressure reached
the production 90% threshold. Staging the helper and model is preparation;
the gate remains pending until a live exclusive-window run records passing
measurements.

After reviewing the staged bytes and the exact child command, generate a
**draft** approval with all hashes. This command leaves approval disabled;
the operator must inspect the JSON, set `approved` to `true`, enter their
name in `operator`, and confirm that `expires_at` is still within one hour
when the maintenance wrapper runs. Recreate the draft if any staged input or
command changes. `ship_to_production` stays `false` for the physical matrix.

```sh
RUN_ROOT="$RUN_ROOT" STAGE="$STAGE" /usr/bin/python3 - <<'PY'
import datetime as dt
import hashlib
import json
import os
from pathlib import Path

run = Path(os.environ["RUN_ROOT"]).resolve(strict=True)
stage = Path(os.environ["STAGE"]).resolve(strict=True)
child = [
    str(stage / "source/.venv/bin/python"),
    str(stage / "source/tools/physical_linux_matrix.py"),
    "--run-root", str(run),
    "--artifact", str(stage / "release/1.0.0"),
    "--workload-spec", str(stage / "workload-spec.json"),
]
inputs = [
    stage / "source/tools/live_acceptance.py",
    stage / "source/.venv/bin/python",
    stage / "source/tools/physical_linux_matrix.py",
    stage / "release/1.0.0/build-manifest.json",
    stage / "workload-spec.json",
]
workload = json.loads((stage / "workload-spec.json").read_text())
inputs.append(Path(workload["model_path"]))
for field in ("pressure_command", "load_command", "server_command"):
    if workload.get(field) is not None:
        inputs.append(Path(workload[field][0]))
approved_hashes = {}
for input_path in inputs:
    resolved = input_path.resolve(strict=True)
    with resolved.open("rb") as source:
        approved_hashes[str(resolved)] = hashlib.file_digest(source, "sha256").hexdigest()
preflight = run / "preflight-physical.json"
draft = {
    "approved": False,
    "operator": "",
    "owner_receipt_sha256": hashlib.sha256(preflight.read_bytes()).hexdigest(),
    "child_command_sha256": hashlib.sha256(
        json.dumps(child, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest(),
    "input_sha256": approved_hashes,
    "expires_at": (dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=45)).isoformat(),
    "ship_to_production": False,
}
destination = run / "physical-approval.json"
destination.write_text(json.dumps(draft, sort_keys=True, indent=2) + "\n")
print(destination)
print("Draft only: operator review and explicit approval are still required.")
PY
```

The maintenance command uses that exact child list:

```sh
sudo /usr/bin/python3 "$STAGE/source/tools/live_acceptance.py" maintenance \
  --run-root "$RUN_ROOT" --owner-receipt "$RUN_ROOT/preflight-physical.json" \
  --approval-file "$RUN_ROOT/physical-approval.json" -- \
  "$STAGE/source/.venv/bin/python" "$STAGE/source/tools/physical_linux_matrix.py" \
  --run-root "$RUN_ROOT" --artifact "$STAGE/release/1.0.0" \
  --workload-spec "$STAGE/workload-spec.json"
```

After every required gate is backed by actual evidence:

```sh
python tools/live_acceptance.py verify-gates --run-root "$RUN_ROOT" --all --write-summary "$RUN_ROOT/final-summary.md"
python tools/live_acceptance.py end --run-root "$RUN_ROOT"
```

`end` releases the lease; it does not turn missing evidence into a pass. The
final summary must say **PASS** before making a release claim. The physical
mutation cases and host lifecycle actions are Plan 8 Tasks 5 and 6, after
automated, package, and operator approval gates. No live hardware or installed
system service was changed in Task 1.

---

**Card:** `radeontune` board `t_9564dc61`: *A1 Hardware acceptance: RadeonTune on the live R9700*.

**Status of every step below: NOT RUN**, unless a line says otherwise.
Nothing in this file was produced by an agent touching hardware. Section 1
records what *is* already proven without hardware; section 3 is the owner
script. Do not mark anything PASS that a person has not actually run.

**Repo:** `/home/grymes/Projects/AI Projects/radeontune` (branch `main`).
The card body's `~/src/radeontune` does not exist; only
`~/src/r9700-tunerd` is symlinked, and that points at the *other* project.

**Authoritative Step 4b evidence:** this canonical branch copy is the source
of truth for its measured timeline, poller warning, and 4b.1/4b.2 sub-steps.
The `[log]` rows identify artifact-backed evidence; `[reported]` rows are
operator observations and do not satisfy an acceptance criterion on their own.

---

## 1. Already verified without hardware (agent-side, 2026-09-11)

These are re-runnable by an agent and do not need the card awake.

| Check | Command | Result |
|---|---|---|
| Unit/acceptance suite | `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/` | **300 passed** |
| GUI builds and runs end to end, mock driver | `QT_QPA_PLATFORM=offscreen .venv/bin/python run.py --mock --selftest` | exit 0; `tunerd listening on …/tunerd.sock`; GUI window constructed; clean shutdown |
| System install present | `ls /opt/radeontune` | present (`client/ daemon/ shared/ docs/ run.py`) |
| Desktop entry present | `ls /usr/share/applications/io.github.radeontune.RadeonTune.desktop` | present |
| Icon present | `ls /usr/share/icons/hicolor/scalable/apps/io.github.radeontune.RadeonTune.svg` | present |
| Group membership | `getent group tunerd` / `id -nG grymes` | `tunerd:x:958:grymes`, owner is a member |
| CLI verbs + safety validation | see §2 | all confirmed against a mock daemon |

Note the desktop entry's `Exec=` is
`/opt/radeontune/venv/bin/python /opt/radeontune/run.py`, i.e. it runs the
**installed** copy, not this repo. Editing the repo does not change the menu
entry until the install script is re-run.

## 2. Command surface, verified against a mock daemon

Every command in section 3 was exercised first against
`daemon.tunerd --mock --socket /tmp/rt-acc/tunerd.sock`, so the syntax and
the failure modes below are real, not assumed.

| Command | Observed |
|---|---|
| `set power-cap 210` | applied, `power_cap_w: 210.0` |
| `set voltage-offset -50` | applied, `voltage_offset_mv: -50` |
| `set voltage-offset -400` | **rejected**, exit 1: `[OutOfRange] voltage_offset_mv=-400 is out of range [-300, 0]`, prior config untouched |
| `fan curve-set 40:20,60:40,80:70,90:100` | applied, `mode=curve`, curve echoed back |
| `fan curve-set 40:10` | **rejected**, exit 1: `points=[[40.0, 10.0]] is out of range ['>= 2 points', None]` |
| `fan curve-set 80:50,60:60` | **rejected**, exit 1: `points[1].temp_c=60.0 is out of range ['> 80.0', 110]` |
| `fan curve-show` | `mode: curve` + the point list |
| `profile list` | builtins: `Stock`, `Efficiency`, `Balanced`, `Performance` |
| `profile apply Stock` | vendor defaults restored, `profile: Stock` |
| `status --json` | full machine-readable block (`applied`, `fan`, `runtime_pm`, `stock`) |

There is **no `reset` verb.** The card's step 5 "reset, confirm reset took"
is `profile apply Stock`; that is the mechanism that returns the card to
untouched vendor defaults.

## 3. Owner script

Run each step, paste the output into the PASS/FAIL line, and do not
continue past a FAIL. Close Mission Center / nvtop / amdgpu_top / LACT
first: each one defeats runtime PM on its own and manufactures a false
failure.

Environment for all steps: **R9700 = `0000:c7:00.0`** (AMD `1002:7551`,
Navi 48, driver `amdgpu`, OCuLink eGPU).

### Step 1: install, service, socket

```sh
sudo /home/grymes/Projects/AI Projects/radeontune/packaging/install-linux.sh
systemctl status tunerd --no-pager
ls -la /run/tunerd/tunerd.sock
stat -c '%a %U:%G' /run/tunerd/tunerd.sock
systemctl is-enabled tunerd
```

Expected: install completes; `tunerd.service` **active (running)**; socket
exists as `660 root:tunerd`; unit enabled.
The service was left `inactive` + `disabled` after the 2026-09-05 incident.
This step is what changes that, so know that you are re-enabling it.

PASS / FAIL: ______

### Step 2: the GUI opens from the applications menu

Launch **RadeonTune** from the applications menu (not from a terminal; the
point of the step is the menu entry).

Alternative, same thing:

```sh
/opt/radeontune/venv/bin/python /opt/radeontune/run.py
```

Expected: a window titled `RadeonTune` opens and the Dashboard renders.
This is the step that has never been proven on this machine.

Verify the window is actually mapped:

```sh
hyprctl clients | grep -A3 -i radeontune
```

PASS / FAIL: ______

### Step 3: telemetry is live, from the real card

With the GUI open, watch the HUD for ~30 s.

```sh
radeontune-cli status
radeontune-cli telemetry --follow --hz 2      # Ctrl-C to stop
```

Expected: junction temp, power, fan RPM and clocks **move** and match a
second opinion. Values frozen at zero, or matching the mock's numbers,
is a FAIL. The card must read `runtime_pm: active` while under load.

PASS / FAIL: ______

### Step 4: fan curve, and firmware fallback on every exit path

Apply a curve in the GUI's fan editor, or:

```sh
radeontune-cli fan curve-set 40:20,60:40,80:70,90:100
radeontune-cli fan curve-show
```

Read back from sysfs (this needs root), hence owner-only:

```sh
sudo cat /sys/bus/pci/devices/0000:c7:00.0/gpu_od/fan_ctrl/fan_curve
```

Expected: the file lists the points you just set, `fan curve-show` reports
`mode: curve`, and the fan RPM responds within a few seconds.

Then the three exit paths, each its own PASS/FAIL. After each one, the
firmware must own the fan again (`systemctl stop` path: the daemon restores
firmware mode on the way out):

**(a) clean stop**

```sh
sudo systemctl stop tunerd
sudo cat /sys/bus/pci/devices/0000:c7:00.0/gpu_od/fan_ctrl/fan_curve
```

PASS / FAIL: ______

**(b) SIGTERM**

```sh
sudo systemctl start tunerd
radeontune-cli fan curve-set 40:20,60:40,80:70,90:100
sudo pkill -TERM -f 'daemon.tunerd'
sudo cat /sys/bus/pci/devices/0000:c7:00.0/gpu_od/fan_ctrl/fan_curve
```

PASS / FAIL: ______

**(c) SIGKILL: the one that matters**

```sh
sudo systemctl start tunerd
radeontune-cli fan curve-set 40:20,60:40,80:70,90:100
sudo pkill -KILL -f 'daemon.tunerd'
sudo cat /sys/bus/pci/devices/0000:c7:00.0/gpu_od/fan_ctrl/fan_curve
```

PASS / FAIL: ______

A card left on a manual curve with no process driving it is a release
blocker, not a follow-up.

### Step 4b: 0 RPM below 35 C (the owner's standing instruction, 2026-09-14)

True 0 RPM is the firmware's automatic mode. The OD table cannot express it:
the kernel rejects a curve containing pwm=0 with EINVAL, the table's own floor
is 30 %, and manual pwm is unsupported on this card. So the daemon owns the
*release* instead of a 0 point: below `FAN_ENGAGE_C` (35 C) it leaves the
table to the firmware, at/above it commits the configured curve, and it
releases again once the junction falls to `35 - FAN_HYSTERESIS_C` (32 C).

Read the fan RPM straight from the card (no root needed):

```sh
for f in /sys/class/drm/card*/device/hwmon/hwmon*/fan1_input; do echo "$f: $(cat $f)"; done
```

**(a) released while cool.** With the machine idle and the junction below 35 C:

```sh
radeontune-cli telemetry --follow     # note junction_c and fan_rpm
sudo cat /sys/bus/pci/devices/0000:c7:00.0/gpu_od/fan_ctrl/fan_curve
```

Expected: the file is in its firmware/auto form (not your point list) and a
single read of `fan1_input` gives **0 RPM with the card AWAKE**
(`runtime_status=active`, `power_state=D0`).

Do not look for that in the journal. The daemon's fan decisions are
*notifications to subscribed clients*, not log lines - `daemon/watchdog.py`
`_log()` calls `_safe_notify(NOTIFY_DAEMON_LOG, ...)` - so a journal or
`~/tunerd-dev.log` carries only startup lines and a `grep engage` there finds
nothing. The app's message strip is where they surface.

The card also reaches 0 RPM by a second, separate mechanism: suspending into
D3cold stops the fan, because a suspended card is not driving it. Measured on
this machine 2026-09-14 21:39-21:40, `power/control=auto`, table released,
nothing else touching the card (R9700 = `0000:c7:00.0`):

```
21:39:27  suspended  D3cold   fan n/a      (asleep)
21:40:12  active     D0       fan 223 rpm  temp 29 C  pwm 76   (waking)
21:40:42  suspended  D3cold   fan n/a
```

That is a property of the POWER STATE, not of the fan policy. It is not the
acceptance criterion and it must not be substituted for it: a released table
that only stops the fan once the card suspends is a fail of (a), not a pass.
`amdgpu` reaches that state on its own with no `power/control` pin, so the two
are easy to mistake for each other.

Reading `hwmon` is itself a wake event on this card, so take ONE reading after
the card has settled rather than polling; a poll loop, `radeontop` or
`amdgpu_top` will hold it awake. Check that nothing is polling before you take
the reading, because the monitor you opened to watch the fan is the thing
keeping the fan from stopping:

```sh
pgrep -af 'amdgpu_top|radeontop|lact|nvtop|missioncenter|btop'
fuser /dev/dri/renderD128          # who has the card open at all
```

A subscriber holds the card awake too, and that is measured, not theoretical:
2026-09-15 11:17, app open (daemon reporting 2 connections), junction 28 C,
table released, the fan sat at 2046 rpm / 29.8 % for as long as the app stayed
up. Same card, same table, nothing subscribed: the fan stops. The monitor you
open to check that the fan is off is the thing that turns it on.

Provenance of that reading: it is an operator reading from the live telemetry as
well - `2046` and `29.8` are in neither evidence log and in no harness script -
so it explains the mechanism (4b.1) rather than serving as an artifact of its
own. Capture it in the owner session if it has to carry weight.

Reported 2026-09-15 ~11:2x, at the machine, by the owner: with the daemon in
`fan mode auto` (table released, `0: 0C 0%`), junction 27-29 C and the card
idle, **the fan was at 0** - stopped, no airflow. The PM state at that moment
was `suspended`/`D3cold` with `power/control=auto` (no pin), and
`hwmon/fan1_input` cannot be read in that state (EBUSY), so no hwmon reading
exists for it.

**It is a human observation with no artifact, and it is not evidence for (a).**
Because the card was suspended, this is the power-state path the warning above
rules out: a released table that only stops the fan once the card sleeps is a
FAIL of (a), not a pass. (a) needs the fan at 0 with the card AWAKE (`active
D0`) and the table released - the `[log]` row in the timeline below, or the same
reading captured in the owner session.

The failing case this step exists to end - a fan running with the table released
at idle - was reproduced only while a read loop held the card awake in D0:

OPEN, measured 2026-09-15: with the table released and the card held awake in D0
at 27-28 C by a 5 s read loop, the fan read 2043 rpm / pwm 76 and did not move
for 75 s. That state is manufactured by the polling itself (see the warning
above), so it is not evidence of an idle-card failure; it is evidence that a
subscriber or a poll loop can hold this card out of the state where the fan
stops, which is worth its own look. Do not record a PASS on (a) from a polled
card either way: take the reading once, after the card has settled.

Measured 2026-09-15 11:11-11:20 on the live card, app open, curve staged as
`25:35,45:45,65:55,85:75,100:100`, load = vkcube. Temps below are the EDGE
sensor; the gate uses the junction, 2-3 C higher. Rows marked `[log]` are
row-for-row in `~/infertune-step4b-evidence-20260915-111110.log`, the only run
that produced readings: it starts at 11:11:10 and its last reading is at
11:14:38, and its lines carry no per-row clock, so the times inside the run are
that run's reading order. The `[reported]` row is an operator reading with no
artifact anywhere.

```
11:11:10  active D0   edge 29 C  fan    0 rpm   table 0/5   <- (a) by reading                              [log]
11:11:25  after curve-set: fan 2456 rpm, pwm 94, table 0/5 (apply commits, daemon releases it again)       [log]
11:12:10  active D0   edge 32 C  fan 2664 rpm   table 5/5   <- (b) engage as the junction crossed 35       [log]
11:14:00  active D0   edge 38 C  fan 2814 rpm   table 5/5   <- fan follows the curve, above the floor      [log]
11:15:00  active D0   edge 31 C  fan 2538 rpm   table 5/5   (the run's last reading)                       [log]
11:20:00  active D0   edge 28 C  fan 2045 rpm   table 0/5   <- (c) released, fan back on the firmware     [reported, no artifact]
```

The engage transition is corroborated: the table moved 0/5 -> 5/5 as the
junction crossed the gate and the fan then followed the curve. The release
transition is **not**: no artifact on this machine carries the 11:20:00 row (it
is in neither evidence log, in none of the harness scripts, and in no top-level
log, script or markdown file under `/home/grymes`), and it came from the live
telemetry after the run. Treat it as an operator report, so **criterion (c)
stays not evidenced until that transition is captured** - `table 5/5 -> 0/5`
with the junction at or below 32 C (the sysfs `fan_curve` readback needs root).

That run then stopped one step short of the release, and the cause is its own
harness, not the policy: `~/infertune-step4b-v2.sh` reads `hwmon/temp1_input`
(the EDGE sensor) and printed that value as `junction`, and it stops the
cooldown wait at edge 31 C. At edge 31 C the junction was still ~33-34 C, i.e.
ABOVE the 32 C release point, so the daemon was holding the table correctly
(`5/5`, `mode: curve` at the end of that log) when the script exited. A capture
has to wait on the JUNCTION, not the edge: `radeontune-cli telemetry --follow`
prints `junction=` (resolved from the sensor's own label), while
`hwmon/temp1_input` sits 2-3 C lower. What the fan reads *after* a genuine
release depends on whether anything is polling (see above): 0 with the card left
alone, the 30 % floor with a subscriber attached.

PASS / FAIL: ______

**(b) engaged above 35 C.** Bring the junction above 35 C (any sustained GPU
load). Expected: within a few seconds the daemon commits the curve
(`fan_curve` lists your points, RPM rises off 0), and the journal shows the
engage with the temperature that triggered it.

PASS / FAIL: ______

**(c) released again below 32 C.** Stop the load, let the junction fall to
32 C or lower. Expected: the daemon releases the table, `fan_curve` returns to
its firmware form, and RPM falls back to 0 while the card remains awake in D0;
record the runtime state so a later suspend-path stop is not substituted. Watch
the JUNCTION for this, not the edge (`radeontune-cli telemetry --follow` prints
`junction=`): the edge sits 2-3 C lower, so an edge reading of 31 C still has
the gate above the release point with the table correctly committed.

PASS / FAIL: ______

A committed table that keeps the fan above 0 RPM while the junction sits below
the engage gate is a FAIL for this step, and so is a *released* table that keeps
the fan spinning at that temperature: both are exactly the behaviour the owner
asked to end. `journalctl` is the primary evidence here, because the
sysfs readback needs root.

#### 4b.1 What the daemon itself was doing to hold the card awake (t_f9afb696)

The state above (released table, cool card, fan still spinning while the app is
open) had two daemon-side causes, both of them a read landing on an awake card
more often than the 5 s autosuspend window:

* `daemon_status` re-probed every card on every call (`driver.list_gpus()`),
  and the GUI's Daemon page polls it every 3 s for as long as the app is open
  (`DAEMON_STATUS_POLL_MS`). A probe of an awake card reads hwmon
  (`temp*_label`, `power1_cap*`, `power1_cap_default`), `pp_od_clk_voltage`,
  `gpu_od/fan_ctrl/fan_curve` and `mem_info_vram_total` — every one of those
  takes a runtime-PM reference. That is the app holding the card in D0.
* the subscriber telemetry loop read sensors on its 9 s idle floor, which is
  longer than the autosuspend window only for a card that is already asleep: on
  a card that is already awake, each read re-arms it, so the card sat in D0 for
  five seconds of every nine and the card never reached its D3cold path. That
  observation is not evidence for Step 4b(a): its authoritative criterion is
  the separately captured 0 RPM while awake in active D0.

Fixed in the daemon: `daemon_status` answers from the driver's cached
discovery (`BaseDriver.known_gpu_ids()`), and while the OD fan table is
released **and** the last reading is at or below the release point the
telemetry loop reads sensors at most once every 30 s
(`QUIET_SENSOR_INTERVAL_S`), polling only the PM files in between, and reports
the card as asleep (nulls, `read_deferred_reason` explaining why) the moment it
suspends. `docs/SAFETY.md` S2 carries the rule; the read sets are pinned by
`tests/test_pm_idle_safety.py`.

**Status on 2026-09-15 12:11-12:16: could not be exercised end to end on this
machine.** The R9700 was carrying the owner's own workload (llama.cpp router
`--models-max 1` plus a resident 26.5 GiB model, still loaded at the time of
writing), so the daemon's **eviction guard was holding the card awake on
purpose** (`power/control=on`, `holding: true`, 28 497 035 264 bytes held by 2
DRM clients) and the card never suspended. Paired measurement, 25 s apart,
150 s per window, `ss` for the socket, sysfs for the card — the fan is
identical with the app open and with the app closed, because in both windows
the card is awake for a reason that has nothing to do with telemetry:

```
APP OPEN (GUI pid 95864 connected)                     APP CLOSED (connection gone)
12:11:02  2052 rpm  43 C  busy 0   control=on  active   12:13:45  2050 rpm  38 C  busy 0   control=on  active
12:11:27  2051 rpm  42 C  busy 0   control=on  active   12:14:10  2049 rpm  35 C  busy 0   control=on  active
12:11:52  2049 rpm  39 C  busy 0   control=on  active   12:14:35  2172 rpm  62 C  busy 100 control=on  active
12:12:17  2116 rpm  50 C  busy 30  control=on  active   12:15:00  2662 rpm  46 C  busy 0   control=on  active
12:12:42  2783 rpm  54 C  busy 29  control=on  active   12:15:25  2050 rpm  41 C  busy 0   control=on  active
12:13:07  2092 rpm  43 C  busy 0   control=on  active   12:15:50  2050 rpm  37 C  busy 0   control=on  active
power/runtime_suspended_time: 1404981 s, unchanged across both windows (>= 20 min without a single suspend)
```

To finish this step, take the reading with the card free: no client holding
VRAM above the guard's margin (stop the model servers, or wait for the guard's
`holding` to read false), the daemon restarted from this checkout so the fix is
in the running process, and nothing else sampling the card
(`pgrep -af 'amdgpu_top|radeontop|nvtop'; fuser /dev/dri/renderD128`). Then
repeat the two windows above and expect: with the app open, `runtime_status`
going `suspended` about 5 s after the last read and `fan1_input` unavailable in
that state (the fan is not driven), `runtime_suspended_time` climbing; and the
app's telemetry showing `awake: false` with the daemon's `read_deferred_reason`
for the hold.

#### 4b.2 A stale runtime-PM pin (t_a6d2400e)

A card held awake (`power/control=on`) cannot runtime-suspend, so it prevents
the firmware's D3cold zero-RPM path. That path is distinct from Step 4b(a)'s
authoritative active-D0 0 RPM artifact and cannot substitute for it. A pin with
nobody behind it can still explain a fan that never stops on a cool, idle card.
Found live 2026-09-14: 25 C, 2043 RPM,
`power/control=on`, `runtime_status=active`, 41 MB of VRAM resident, while the
running daemon reported `holding: false`.

**Owner-run check, root** (the daemon must not be holding the card, and the
reading has to be free of pollers per 4b.1):

```sh
cat /sys/bus/pci/devices/0000:c7:00.0/power/control
cat /sys/bus/pci/devices/0000:c7:00.0/power/runtime_status
echo auto | sudo tee /sys/bus/pci/devices/0000:c7:00.0/power/control
# then watch fan1_input (or the HUD) for a minute
```

Expected if the premise holds: `suspended` within about 5 s, and the fan
falling toward 0 RPM. This is evidence only for the D3cold path, not for
Step 4b(a)'s awake-D0 criterion. If it does not, the firmware's suspend-path
zero-RPM behavior has another gate and this step stays open.

**Daemon-side, no root** (the code half, covered by
`tests/test_evict_guard.py::test_watchdog_adopts_the_hold_its_previous_life_left_and_releases_it`
and neighbours):

- a daemon that starts on a card its own previous life pinned says
  `runtime PM at startup: adopting ...`, writes nothing, and releases the hold
  to `auto` on the next guard poll once VRAM is below the release threshold;
- an `on` the daemon cannot prove is its own (an operator's, the sibling
  daemon's) is reported and never written to;
- stopping the daemon gives its own hold back, unless the card is still inside
  the eviction band, in which case the hold and its record stay for the next
  start to adopt and release.

### Step 5: undervolt and power cap

```sh
radeontune-cli set power-cap 190
radeontune-cli set voltage-offset -25
radeontune-cli status
sudo cat /sys/bus/pci/devices/0000:c7:00.0/pp_od_clk_voltage
```

Expected: both land and read back. Then the rejection case (this is
agent-verified above, but confirm it on real hardware):

```sh
radeontune-cli set voltage-offset -400     # expect exit 1, OutOfRange
radeontune-cli status                      # -25 must still be in place
```

Then restore:

```sh
radeontune-cli profile apply Stock
radeontune-cli status                      # voltage_offset_mv: 0
```

PASS / FAIL: ______

### Step 6: runtime PM: the card must actually reach D3cold, and the GUI must not stop it

This machine has already shown a card that *can* reach D3cold and still does
not take it. A single `suspended` sample is therefore not a result: measure
the split between `runtime_active_time` and `runtime_suspended_time`, and
record the tuner's own guard state alongside it so a hold the tuner is
deliberately applying is not mistaken for a fault.

Close the GUI. First record what the tuner itself is doing:

```sh
radeontune-cli status --json | grep -A4 eviction_guard   # note holding true/false and the margin
```

Then open the GUI's **Sleep** page (sidebar) and press Refresh once, with the
card idle and nothing else sampling it (no Mission Center / nvtop / amdgpu_top
/ LACT). The page maps the DRM nodes to the PCI address, reads
`power/control`, `power/runtime_status`, `power_state` and
`power/autosuspend_delay_ms`, shows the active/suspended split as a
percentage, and lists every process holding `/dev/dri/cardN` or
`/dev/dri/renderDN` open, by pid and command. Copy what it shows (holders,
blockers, verdict, reason) into the PASS/FAIL line.

Cross-check by hand:

```sh
cat /sys/bus/pci/devices/0000:c7:00.0/power/runtime_status          # expect: suspended
cat /sys/bus/pci/devices/0000:c7:00.0/power_state                   # expect: D3cold
cat /sys/bus/pci/devices/0000:c7:00.0/power/runtime_active_time     # cumulative ms
cat /sys/bus/pci/devices/0000:c7:00.0/power/runtime_suspended_time  # cumulative ms
```

Expected: the card reaches `suspended` / `D3cold`, **and**
`runtime_suspended_time` is a real fraction of the total, not a rounding
error against hours of `runtime_active_time`. The GUI may be open while it
sleeps; what must not happen is the GUI or the daemon reading sensors or
`mem_info_*` during the suspended window (check the journal). Then wake it
and confirm the applied settings survived.

If `runtime_suspended_time` is effectively zero against a large
`runtime_active_time`:

- If the Sleep page names a cause, that is the finding: a process holding the
  render node (the page gives its pid and command), a connected and enabled
  display, `power/control` reading `on` (an operator/program set it), or the
  tuner's eviction guard holding the card (which is intentional and
  protective, not a fault). Record it, fix or accept it, and re-measure.
- If the Sleep page finds **no** blocker, that is **not** a PASS. It is an
  open question: the card is capable of D3cold (it has done it before), no
  cause was found in a single sample, and a process that opens and closes the
  device faster than the autosuspend delay is invisible to one sample. Record
  the exact readings, the autosuspend delay and the observation window, and
  leave the step FAIL until the cause is found or the behaviour is explained.

PASS / FAIL: ______

### Step 7: binner sweep is abortable

GUI → Binner page → start a sweep, then abort it mid-run.
Expected: the sweep stops promptly, and the GPU is left at safe defaults
(no half-applied offset). `radeontune-cli status` afterwards must show a
coherent state, not a partial one.

PASS / FAIL: ______

### Step 8: uninstall / rollback

**Gap: the system install has no uninstall script.**
`packaging/install-linux.sh` accepts only `--prefix`; only
`install-user.sh` implements `--uninstall`. So this step is manual today:

```sh
sudo systemctl disable --now tunerd
sudo rm -f /etc/systemd/system/tunerd.service
sudo systemctl daemon-reload
sudo rm -rf /opt/radeontune /run/tunerd /var/lib/tunerd
sudo rm -f /usr/share/applications/io.github.radeontune.RadeonTune.desktop
sudo rm -f /usr/share/icons/hicolor/scalable/apps/io.github.radeontune.RadeonTune.svg
sudo gpasswd -d grymes tunerd && sudo groupdel tunerd
```

Expected: the machine returns to its prior state, the R9700 keeps its
current tuning, and nothing is left referring to `/opt/radeontune`.

PASS / FAIL: ______

---

## 4. What an agent can verify from logs and artifacts, without hardware

These do **not** need the owner, and can be checked on evidence the owner
produces:

- Step 1: `systemctl status` output, socket mode/ownership, unit enable state.
- Step 3: `radeontune-cli status` / `telemetry --follow` transcripts.
- Step 5: CLI transcripts, including the non-zero exit on the rejection case.
- Step 6: `runtime_status` / `power_state` readings and the daemon journal
  for the suspended window.
- Step 8: the removal commands and a `find / -name '*radeontune*'` sweep.

Owner-only, no substitute exists: step 2 (the menu click), step 4 (real fan
response, and the SIGKILL path on live hardware), step 7 (watching the
sweep abort).

## 5. Known gaps found while writing this

1. **No `--uninstall` for the system install**: step 8 is manual. Worth a
   follow-up card; `install-user.sh --uninstall` is the model to copy.
2. **The card's "reset" step has no verb.** It is `profile apply Stock`.
3. **`~/src/radeontune` does not exist.** The card body points at it; the
   real path is `/home/grymes/Projects/AI Projects/radeontune`.
4. **The desktop entry runs `/opt/radeontune`, not the repo.** A repo fix
   only reaches the menu after re-running `install-linux.sh`.
5. **`/sys/.../gpu_od/fan_ctrl/fan_curve` is root-readable only**, so the
   sysfs readback in step 4 cannot be scripted by an unprivileged agent.
