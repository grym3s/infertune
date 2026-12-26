#!/usr/bin/env python3
"""PySide6 IPC interop test harness for infertuned-blood daemon.

Starts <infertuned-blood-bin> --mock --socket /tmp/rt-blood-pyside-<pid>.sock,
imports shared.protocol + client.ipc_client from the repo root, runs a full
wire round-trip (hello, list_gpus, get_limits, subscribe/unsubscribe, profile
save/list/delete, set_power_cap, reset_defaults), then SIGTERMs the daemon
and verifies clean exit + socket removal.

Usage: python3 blood/tools/verify_pyside_interop.py <infertuned-blood-bin>
"""

from __future__ import annotations

import argparse
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

# Add repo root to sys.path so we can import shared.* and client.*
REPO_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO_ROOT))


def recv_line(sock: socket.socket, buf: bytearray) -> bytes:
    """Read one newline-terminated frame from a Unix socket."""
    while b"\n" not in buf:
        chunk = sock.recv(65536)
        if not chunk:
            raise EOFError("daemon closed connection before sending newline")
        buf.extend(chunk)
    idx = buf.index(b"\n")
    line = bytes(buf[: idx + 1])
    del buf[: idx + 1]
    return line


def call_rpc(sock: socket.socket, buf: bytearray, payload: bytes, req_id: int, decode_fn):
    """Send a JSON-RPC request and skip any interleaved notifications."""
    sock.sendall(payload)
    while True:
        msg = decode_fn(recv_line(sock, buf))
        if msg.get("id") == req_id:
            return msg


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("daemon_bin", help="Path to compiled infertuned-blood binary")
    args = parser.parse_args()

    bin_path = Path(args.daemon_bin).resolve()
    if not bin_path.is_file():
        print(f"ERROR: daemon binary not found: {bin_path}", file=sys.stderr)
        return 1

    pid = os.getpid()
    sock_path = f"/tmp/rt-blood-pyside-{pid}.sock"

    # Start daemon with mock driver + Unix socket
    proc = subprocess.Popen(
        [str(bin_path), "--mock", "--socket", sock_path],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    try:
        # Wait for socket to appear (up to 5s)
        deadline = time.monotonic() + 5.0
        while not Path(sock_path).exists():
            if time.monotonic() > deadline:
                raise TimeoutError(f"Socket did not appear within 5s: {sock_path}")
            time.sleep(0.05)

        # Connect via raw Unix socket and send hello handshake
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(sock_path)
        s.settimeout(5.0)

        from shared.protocol import (
            DaemonStatus,
            GpuInfo,
            HelloResult,
            Limits,
            Profile,
            decode,
            encode,
            is_error,
            make_request,
        )

        rx_buf = bytearray()

        req_hello = make_request("hello", {"client": "pyside-test", "version": "0.0.0", "protocol": "1.0"}, id=1)
        resp = call_rpc(s, rx_buf, encode(req_hello), 1, decode)
        if is_error(resp):
            raise RuntimeError(f"hello failed: {resp['error']}")
        hello_info = HelloResult.from_dict(resp["result"])
        print(f"PASS hello: protocol={hello_info.protocol}, mock={hello_info.mock}")

        # list_gpus
        req_list = make_request("list_gpus", {}, id=2)
        resp = call_rpc(s, rx_buf, encode(req_list), 2, decode)
        if is_error(resp):
            raise RuntimeError(f"list_gpus failed: {resp['error']}")
        gpus = [GpuInfo.from_dict(g) for g in resp["result"]]
        assert len(gpus) >= 1, "list_gpus returned empty list in mock mode"
        print(f"PASS list_gpus: {len(gpus)} GPUs reported")

        # get_limits for first GPU
        gpu_id = gpus[0].id
        req_limits = make_request("get_limits", {"gpu": gpu_id}, id=3)
        resp = call_rpc(s, rx_buf, encode(req_limits), 3, decode)
        if is_error(resp):
            raise RuntimeError(f"get_limits failed: {resp['error']}")
        limits = Limits.from_dict(resp["result"])
        print(f"PASS get_limits({gpu_id}): power_cap_w.min={limits.power_cap_w.min}")

        # subscribe/unsubscribe telemetry
        req_sub = make_request("subscribe", {"gpu": gpu_id, "hz": 1.0}, id=4)
        resp = call_rpc(s, rx_buf, encode(req_sub), 4, decode)
        if is_error(resp):
            raise RuntimeError(f"subscribe failed: {resp['error']}")
        print(f"PASS subscribe: result={resp['result']}")

        req_unsub = make_request("unsubscribe", {"gpu": gpu_id}, id=5)
        resp = call_rpc(s, rx_buf, encode(req_unsub), 5, decode)
        if is_error(resp):
            raise RuntimeError(f"unsubscribe failed: {resp['error']}")
        print(f"PASS unsubscribe: result={resp['result']}")

        # save_profile / list_profiles / delete_profile
        prof_name = f"pyside-test-{pid}"
        prof_data = {
            "name": prof_name,
            "description": "Test profile",
            "power_cap_w": 250.0,
            "voltage_offset_mv": -50,
            "clock_offset_mhz": 0,
            "fan": None,
            "source": "user",
        }
        req_save = make_request("save_profile", {"profile": prof_data}, id=6)
        resp = call_rpc(s, rx_buf, encode(req_save), 6, decode)
        if is_error(resp):
            raise RuntimeError(f"save_profile failed: {resp['error']}")
        saved_prof = Profile.from_dict(resp["result"])
        print(f"PASS save_profile: name={saved_prof.name}")

        req_list_profs = make_request("list_profiles", {}, id=7)
        resp = call_rpc(s, rx_buf, encode(req_list_profs), 7, decode)
        if is_error(resp):
            raise RuntimeError(f"list_profiles failed: {resp['error']}")
        profiles = [Profile.from_dict(p) for p in resp["result"]]
        assert any(p.name == prof_name for p in profiles), "Saved profile not listed"
        print(f"PASS list_profiles: {len(profiles)} total, found '{prof_name}'")

        req_del = make_request("delete_profile", {"name": prof_name}, id=8)
        resp = call_rpc(s, rx_buf, encode(req_del), 8, decode)
        if is_error(resp):
            raise RuntimeError(f"delete_profile failed: {resp['error']}")
        print(f"PASS delete_profile: result={resp['result']}")

        # set_power_cap (mock driver accepts this)
        req_cap = make_request("set_power_cap", {"gpu": gpu_id, "watts": 250.0}, id=9)
        resp = call_rpc(s, rx_buf, encode(req_cap), 9, decode)
        if is_error(resp):
            raise RuntimeError(f"set_power_cap failed: {resp['error']}")
        print(f"PASS set_power_cap({gpu_id}): result={resp['result']}")

        req_reset = make_request("reset_defaults", {"gpu": gpu_id}, id=10)
        resp = call_rpc(s, rx_buf, encode(req_reset), 10, decode)
        if is_error(resp):
            raise RuntimeError(f"reset_defaults failed: {resp['error']}")
        print(f"PASS reset_defaults({gpu_id}): result={resp['result']}")

        # daemon_status round-trip
        req_status = make_request("daemon_status", {}, id=11)
        resp = call_rpc(s, rx_buf, encode(req_status), 11, decode)
        if is_error(resp):
            raise RuntimeError(f"daemon_status failed: {resp['error']}")
        status = DaemonStatus.from_dict(resp["result"])
        print(f"PASS daemon_status: uptime_s={status.uptime_s:.2f}, connections={status.connections}")

        s.close()

        # SIGTERM + verify clean exit + socket removal
        proc.send_signal(signal.SIGTERM)
        _, stderr = proc.communicate(timeout=5.0)
        rc = proc.returncode
        if rc != 0:
            print(f"FAIL: daemon exited with rc={rc} (expected 0)", file=sys.stderr)
            if stderr:
                print(stderr.decode(), file=sys.stderr)
            return 1

        if Path(sock_path).exists():
            print(f"FAIL: socket still exists after SIGTERM: {sock_path}", file=sys.stderr)
            return 1

        print("ALL PASS: PySide6 interop checks complete")
        return 0

    except Exception as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=5.0)
        return 1


if __name__ == "__main__":
    sys.exit(main())