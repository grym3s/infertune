#!/usr/bin/env python3
"""Fake-sysfs transaction verifier for infertuned-blood (protocol v1.0).

Builds a synthetic /tmp sysfs tree for both the R9700 dGPU (0000:c7:00.0)
and the 8060S iGPU (0000:c9:00.0), launches the daemon with --sysfs-root,
and exercises five transaction scenarios over the UNIX socket:

  a) set_power_cap 250W succeeds (applied + readback = 250, no rollback,
     fake power1_cap file updated to 250000000).
  b) Corrupt-readback writer triggers automatic rollback (rolled_back=true
     or error + original power1_cap restored).
  c) Out-of-range 400W rejected (1002) without modifying the file.
  d) iGPU set_power_cap rejected (1003 Unsupported).
  e) Sleeping GPU (runtime_status=suspended, wake=false) rejected (1005).

Exits 0 and prints PASS lines when all five scenarios pass; prints FAIL
with detail otherwise. Never touches real /sys, /dev/dri, or lactd.

Usage: python3 blood/tools/verify_fake_sysfs_tx.py <infertuned-blood-bin>
"""
import argparse
import json
import os
import pathlib
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

DISCRETE_PCI = "0000:c7:00.0"
IGPU_PCI = "0000:c9:00.0"
SLEEPING_PCI = "0000:ca:00.0"
POWER_CAP_UW = 250_000_000
POWER_CAP_MIN_UW = 210_000_000
POWER_CAP_MAX_UW = 330_000_000

fails = 0


def check(name, ok, detail=""):
    global fails
    print(("PASS " if ok else "FAIL ") + name + (f" :: {detail}" if detail else ""))
    if not ok:
        fails += 1


def _write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


def build_fake_sysfs(root):
    """Synthetic sysfs tree matching the task card spec exactly."""
    pci = root / "bus" / "pci" / "devices"

    # R9700 dGPU: full hwmon + power cap + pp_od_clk_voltage, runtime active.
    d = pci / DISCRETE_PCI
    _write(d / "vendor", "0x1002\n")
    _write(d / "device", "0x7551\n")
    _write(d / "class", "0x030000\n")
    _write(d / "subsystem_vendor", "0x1043\n")
    _write(d / "subsystem_device", "0x0626\n")
    _write(d / "product_name", "AMD Radeon AI PRO R9700\n")
    _write(d / "power" / "control", "auto\n")
    _write(d / "power" / "runtime_status", "active\n")
    _write(d / "gpu_busy_percent", "17\n")
    _write(d / "mem_info_vram_used", str(2 * 1024**3) + "\n")
    _write(d / "mem_info_vram_total", str(32 * 1024**3) + "\n")
    hwmon = d / "hwmon" / "hwmon0"
    _write(hwmon / "temp1_input", "45000\n")
    _write(hwmon / "temp2_input", "52000\n")
    _write(hwmon / "power1_average", "180000000\n")
    _write(hwmon / "power1_cap", str(POWER_CAP_UW) + "\n")
    _write(hwmon / "power1_cap_min", str(POWER_CAP_MIN_UW) + "\n")
    _write(hwmon / "power1_cap_max", str(POWER_CAP_MAX_UW) + "\n")
    _write(hwmon / "fan1_input", "1850\n")
    _write(hwmon / "pwm1", "128\n")
    _write(d / "pp_od_clk_voltage", "OD_SCLK:\n0Mhz\nOD_VDDGFX_OFFSET:\n0mV\n")

    # 8060S iGPU: no power1_cap, no fan control.
    g = pci / IGPU_PCI
    _write(g / "vendor", "0x1002\n")
    _write(g / "device", "0x1586\n")
    _write(g / "class", "0x030000\n")
    _write(g / "subsystem_vendor", "0x1043\n")
    _write(g / "subsystem_device", "0x1234\n")
    _write(g / "product_name", "AMD Radeon Graphics (iGPU)\n")
    _write(g / "power" / "control", "on\n")
    _write(g / "power" / "runtime_status", "active\n")
    _write(g / "gpu_busy_percent", "3\n")
    _write(g / "mem_info_vram_used", str(256 * 1024**2) + "\n")
    _write(g / "mem_info_vram_total", str(512 * 1024**2) + "\n")
    ih = g / "hwmon" / "hwmon1"
    _write(ih / "temp1_input", "40000\n")
    _write(ih / "power1_input", "8000000\n")

    # Sleeping-card variant: same dGPU layout but runtime_status=suspended.
    s = pci / SLEEPING_PCI
    _write(s / "vendor", "0x1002\n")
    _write(s / "device", "0x7551\n")
    _write(s / "class", "0x030000\n")
    _write(s / "subsystem_vendor", "0x1043\n")
    _write(s / "subsystem_device", "0x0626\n")
    _write(s / "product_name", "AMD Radeon AI PRO R9700 (sleeping)\n")
    _write(s / "power" / "control", "auto\n")
    _write(s / "power" / "runtime_status", "suspended\n")
    sh = s / "hwmon" / "hwmon2"
    _write(sh / "temp1_input", "42000\n")
    _write(sh / "power1_cap", str(POWER_CAP_UW) + "\n")
    _write(sh / "power1_cap_min", str(POWER_CAP_MIN_UW) + "\n")
    _write(sh / "power1_cap_max", str(POWER_CAP_MAX_UW) + "\n")

    return pci


def connect(path, timeout=5.0):
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(timeout)
    s.connect(path)
    return s


class Rpc:
    def __init__(self, path, timeout=5.0):
        self.s = connect(path, timeout)
        self.buf = b""
        self.n = 0

    def _line(self):
        while b"\n" not in self.buf:
            chunk = self.s.recv(65536)
            if not chunk:
                raise EOFError("daemon closed connection")
            self.buf += chunk
        line, self.buf = self.buf.split(b"\n", 1)
        return json.loads(line)

    def call(self, method, params=None):
        self.n += 1
        msg = {"jsonrpc": "2.0", "id": self.n, "method": method}
        if params is not None:
            msg["params"] = params
        self.s.sendall((json.dumps(msg) + "\n").encode())
        while True:
            reply = self._line()
            if reply.get("id") == self.n:
                return reply


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("binary", help="Path to infertuned-blood executable")
    args = ap.parse_args()

    bin_path = pathlib.Path(args.binary).resolve()
    if not bin_path.is_file() or not os.access(bin_path, os.X_OK):
        print(f"FAIL binary not executable :: {bin_path}")
        sys.exit(1)

    tmpdir = pathlib.Path(tempfile.mkdtemp(prefix="blood-fake-sysfs-"))
    sysfs_root = tmpdir / "sys"
    sock_path = f"/tmp/rt-blood-fake-{os.getpid()}.sock"
    cap_file = (
        sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI / "hwmon" / "hwmon0" / "power1_cap"
    )

    proc = None
    try:
        build_fake_sysfs(sysfs_root)

        # Launch daemon with fake sysfs root.
        proc = subprocess.Popen(
            [str(bin_path), "--socket", sock_path, "--sysfs-root", str(sysfs_root)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        time.sleep(0.5)
        if proc.poll() is not None:
            check("daemon started", False, f"exit={proc.returncode}")
            sys.exit(1)

        r = Rpc(sock_path)

        # Scenario a: successful 250W power cap write.
        res = r.call("set_power_cap", {"gpu": DISCRETE_PCI, "power_w": 250}).get("result", {})
        check(
            "a) set_power_cap 250W succeeds",
            res.get("applied_power_w") == 250
            and res.get("readback_power_w") == 250
            and res.get("rolled_back") is False,
            json.dumps(res)[:200],
        )
        cap_val = int(cap_file.read_text().strip())
        check("a) fake power1_cap updated to 250000000", cap_val == POWER_CAP_UW, str(cap_val))

        # Scenario b: corrupt-readback writer triggers rollback.
        _write(cap_file, str(POWER_CAP_UW) + "\n")
        res_b = r.call("set_power_cap", {"gpu": DISCRETE_PCI, "power_w": 280, "corrupt_readback": True})
        rb = res_b.get("result", {})
        err_b = res_b.get("error", {})
        rolled_back = rb.get("rolled_back") is True or (
            err_b and cap_file.read_text().strip() == str(POWER_CAP_UW)
        )
        check("b) corrupt-readback causes rollback", rolled_back, json.dumps(res_b)[:200])

        # Scenario c: out-of-range 400W rejected without file modification.
        _write(cap_file, str(POWER_CAP_UW) + "\n")
        res_c = r.call("set_power_cap", {"gpu": DISCRETE_PCI, "power_w": 400})
        code_c = res_c.get("error", {}).get("code")
        check("c) 400W rejected with 1002", code_c == 1002, str(res_c)[:160])
        cap_after_c = int(cap_file.read_text().strip())
        check("c) power1_cap unchanged after rejection", cap_after_c == POWER_CAP_UW, str(cap_after_c))

        # Scenario d: iGPU set_power_cap rejected (1003 Unsupported).
        res_d = r.call("set_power_cap", {"gpu": IGPU_PCI, "power_w": 250})
        code_d = res_d.get("error", {}).get("code")
        check("d) iGPU set_power_cap -> 1003", code_d == 1003, str(res_d)[:160])

        # Scenario e: sleeping GPU rejected (1005 GpuAsleep).
        res_e = r.call("set_power_cap", {"gpu": SLEEPING_PCI, "power_w": 250, "wake": False})
        code_e = res_e.get("error", {}).get("code")
        check("e) sleeping GPU -> 1005", code_e == 1005, str(res_e)[:160])

        # Clean shutdown.
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        check("daemon exited cleanly on SIGTERM", proc.returncode == 0, f"rc={proc.returncode}")
        check("socket unlinked", not os.path.exists(sock_path), sock_path)

    finally:
        if proc and proc.poll() is None:
            proc.kill()
            proc.wait()
        shutil.rmtree(tmpdir, ignore_errors=True)
        if os.path.exists(sock_path):
            os.unlink(sock_path)

    print(("ALL PASS" if fails == 0 else f"{fails} FAIL(S)"))
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()