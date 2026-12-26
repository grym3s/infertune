#!/usr/bin/env python3
"""Stability verification gate for infertuned-blood (protocol v1.0).

Runs the daemon against BOTH --mock mode AND synthetic /tmp fake-sysfs mode,
spawning 16 concurrent IPC clients per wave that mix hello, list_gpus,
get_limits, get_state, get_telemetry, subscribe, and set_power_cap calls.
Injects faults every wave: mid-request partial JSON frames, oversized >1 MiB
frames, invalid JSON/UTF-8, and rapid subscribe/disconnect bursts.

Samples /proc/<pid>/status (VmRSS), /proc/<pid>/fd count, and /proc/<pid>/task
thread count at the end of every wave. Asserts post-warmup VmRSS drift <= 5%,
FD count returns to baseline (+/- 2), thread count flat, zero daemon crashes,
and clean SIGTERM exit with socket unlinked.

Usage:
  python3 blood/tools/verify_soak.py <infertuned-blood-bin> [--quick]
  python3 blood/tools/verify_soak.py <infertuned-blood-bin> --waves 5 --wave-secs 20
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
import threading
import time

DISCRETE_PCI = "0000:c7:00.0"
IGPU_PCI = "0000:c9:00.0"
POWER_CAP_UW = 250_000_000
MAX_FRAME_BYTES = 1_048_576  # 1 MiB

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
    """Minimal synthetic sysfs tree for soak testing (dGPU + iGPU)."""
    pci = root / "bus" / "pci" / "devices"
    d = pci / DISCRETE_PCI
    _write(d / "vendor", "0x1002\n")
    _write(d / "device", "0x7551\n")
    _write(d / "class", "0x030000\n")
    _write(d / "subsystem_vendor", "0x1043\n")
    _write(d / "subsystem_device", "0x0626\n")
    _write(d / "product_name", "AMD Radeon AI PRO R9700\n")
    _write(d / "power" / "control", "auto\n")
    _write(d / "power" / "runtime_status", "active\n")
    hwmon = d / "hwmon" / "hwmon0"
    _write(hwmon / "power1_cap", str(POWER_CAP_UW) + "\n")
    _write(hwmon / "power1_cap_min", "210000000\n")
    _write(hwmon / "power1_cap_max", "330000000\n")

    g = pci / IGPU_PCI
    _write(g / "vendor", "0x1002\n")
    _write(g / "device", "0x1586\n")
    _write(g / "class", "0x030000\n")
    _write(g / "subsystem_vendor", "0x1043\n")
    _write(g / "subsystem_device", "0x1234\n")
    _write(g / "product_name", "AMD Radeon Graphics (iGPU)\n")
    _write(g / "power" / "control", "on\n")
    _write(g / "power" / "runtime_status", "active\n")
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

    def close(self):
        try:
            self.s.close()
        except OSError:
            pass


def sample_proc(pid):
    """Read VmRSS (kB), FD count, and thread count from /proc."""
    status_path = pathlib.Path(f"/proc/{pid}/status")
    fd_path = pathlib.Path(f"/proc/{pid}/fd")
    task_path = pathlib.Path(f"/proc/{pid}/task")

    vm_rss = 0
    if status_path.exists():
        for line in status_path.read_text().splitlines():
            if line.startswith("VmRSS:"):
                vm_rss = int(line.split()[1])
                break

    fd_count = len(list(fd_path.iterdir())) if fd_path.exists() else 0
    thread_count = len(list(task_path.iterdir())) if task_path.exists() else 0
    return {"vm_rss_kb": vm_rss, "fd_count": fd_count, "thread_count": thread_count}


def run_wave(sock_path, wave_secs, client_count=16):
    """Run one wave: N concurrent clients + fault injection."""
    errors = []

    def client_worker(idx):
        try:
            r = Rpc(sock_path)
            r.call("hello", {"client": f"soak-{idx}", "version": "1.0"})
            r.call("list_gpus")
            r.call("get_limits", {"gpu": DISCRETE_PCI})
            r.call("get_state", {"gpu": DISCRETE_PCI})
            r.call("get_telemetry", {"gpu": DISCRETE_PCI})
            sub = r.call("subscribe", {"gpu": DISCRETE_PCI, "hz": 0.5})
            if "result" in sub:
                time.sleep(0.1)
            # Mock/fake-sysfs power cap write (if supported).
            r.call("set_power_cap", {"gpu": DISCRETE_PCI, "power_w": 250})
            r.close()
        except Exception as e:
            errors.append(f"client-{idx}: {e}")

    threads = [threading.Thread(target=client_worker, args=(i,)) for i in range(client_count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=wave_secs)

    # Fault injection: partial JSON frame + abrupt close.
    try:
        s = connect(sock_path)
        s.sendall(b'{"jsonrpc":"2.0","id":99,"method":"hello","par')
        s.close()
    except OSError:
        pass

    # Oversized frame (> 1 MiB).
    try:
        s = connect(sock_path)
        big = b'{"jsonrpc":"2.0","id":100,"method":"list_gpus","params":{"padding":"' + b"x" * (MAX_FRAME_BYTES + 1) + b'"}}\n'
        s.sendall(big)
        s.close()
    except OSError:
        pass

    # Invalid JSON / UTF-8.
    try:
        s = connect(sock_path)
        s.sendall(b"\xff\xfe not json\n")
        s.close()
    except OSError:
        pass

    # Rapid subscribe/disconnect bursts.
    for _ in range(5):
        try:
            r = Rpc(sock_path)
            r.call("subscribe", {"gpu": DISCRETE_PCI, "hz": 1.0})
            r.close()
        except Exception:
            pass

    return errors


def run_soak(bin_path, mode, waves, wave_secs, warmup_secs):
    """Run the full soak: warmup + N waves + baseline comparison."""
    tmpdir = pathlib.Path(tempfile.mkdtemp(prefix="blood-soak-"))
    sock_path = f"/tmp/rt-blood-soak-{os.getpid()}.sock"

    if mode == "fake-sysfs":
        sysfs_root = tmpdir / "sys"
        build_fake_sysfs(sysfs_root)
        cmd = [str(bin_path), "--socket", sock_path, "--sysfs-root", str(sysfs_root)]
    else:  # mock
        cmd = [str(bin_path), "--socket", sock_path, "--mock"]

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    time.sleep(0.5)
    if proc.poll() is not None:
        check(f"{mode}: daemon started", False, f"exit={proc.returncode}")
        return

    # Active warmup phase: exercise concurrent clients + fault paths before baseline.
    warm_errs = run_wave(sock_path, max(5, warmup_secs), client_count=16)
    if warm_errs:
        check(f"{mode}: warmup wave clients", False, "; ".join(warm_errs[:3]))
    time.sleep(0.25)
    baseline = sample_proc(proc.pid)
    print(f"  {mode} post-warmup baseline: rss={baseline['vm_rss_kb']}kB fd={baseline['fd_count']} thr={baseline['thread_count']}")

    # Run repeated post-warmup waves.
    wave_samples = []
    for i in range(waves):
        errors = run_wave(sock_path, wave_secs)
        if errors:
            check(f"{mode}: wave {i+1} clients", False, "; ".join(errors[:3]))
        time.sleep(0.2)
        s = sample_proc(proc.pid)
        wave_samples.append(s)
        print(f"  {mode} wave {i+1}/{waves}: rss={s['vm_rss_kb']}kB fd={s['fd_count']} thr={s['thread_count']}")

    # Post-soak assertions.
    final = sample_proc(proc.pid)

    # VmRSS drift <= 5% post-warmup.
    if baseline["vm_rss_kb"] > 0:
        drift_pct = abs(final["vm_rss_kb"] - baseline["vm_rss_kb"]) / baseline["vm_rss_kb"] * 100
        check(
            f"{mode}: VmRSS drift <= 5%",
            drift_pct <= 5.0,
            f"baseline={baseline['vm_rss_kb']}kB final={final['vm_rss_kb']}kB drift={drift_pct:.1f}%",
        )
    else:
        check(f"{mode}: VmRSS baseline valid", False, f"baseline={baseline['vm_rss_kb']}")

    # FD count returns to baseline (+/- 2).
    fd_delta = abs(final["fd_count"] - baseline["fd_count"])
    check(
        f"{mode}: FD count returns to baseline (+/- 2)",
        fd_delta <= 2,
        f"baseline={baseline['fd_count']} final={final['fd_count']} delta={fd_delta}",
    )

    # Thread count flat.
    check(
        f"{mode}: thread count flat",
        final["thread_count"] == baseline["thread_count"],
        f"baseline={baseline['thread_count']} final={final['thread_count']}",
    )

    # Zero crashes / panics / unexpected stderr errors.
    proc.send_signal(signal.SIGTERM)
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()

    stderr_text = proc.stderr.read().decode(errors="replace") if proc.stderr else ""
    crash_keywords = ["panic", "crash", "segfault", "fatal"]
    has_crash = any(kw in stderr_text.lower() for kw in crash_keywords)
    check(f"{mode}: zero crashes in stderr", not has_crash, stderr_text[:200])
    check(f"{mode}: clean SIGTERM exit", proc.returncode == 0, f"rc={proc.returncode}")
    check(f"{mode}: socket unlinked", not os.path.exists(sock_path), sock_path)

    shutil.rmtree(tmpdir, ignore_errors=True)
    if os.path.exists(sock_path):
        os.unlink(sock_path)


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("binary", help="Path to infertuned-blood executable")
    ap.add_argument("--quick", action="store_true", help="Smoke validation (1 wave, 5s)")
    ap.add_argument("--waves", type=int, default=5, help="Number of post-warmup waves (default 5)")
    ap.add_argument("--wave-secs", type=int, default=30, help="Seconds per wave (default 30)")
    args = ap.parse_args()

    bin_path = pathlib.Path(args.binary).resolve()
    if not bin_path.is_file() or not os.access(bin_path, os.X_OK):
        print(f"FAIL binary not executable :: {bin_path}")
        sys.exit(1)

    if args.quick:
        waves, wave_secs, warmup_secs = 1, 5, 2
    else:
        waves, wave_secs, warmup_secs = args.waves, args.wave_secs, 15

    print(f"Running soak: mode=mock+fake-sysfs waves={waves} wave_secs={wave_secs} warmup={warmup_secs}s")
    run_soak(bin_path, "mock", waves, wave_secs, warmup_secs)
    run_soak(bin_path, "fake-sysfs", waves, wave_secs, warmup_secs)

    print(("ALL PASS" if fails == 0 else f"{fails} FAIL(S)"))
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()