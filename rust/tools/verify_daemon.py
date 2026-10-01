#!/usr/bin/env python3
"""Acceptance harness for the Rust infertuned daemon (BRIEF-DAEMON.md).

Run: python3 rust/tools/verify_daemon.py <socket>
Exits 0 and prints PASS lines when the daemon satisfies protocol v1.0
read-only behaviour; prints FAIL with detail otherwise.
"""
import json
import socket
import sys
import time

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
            # skip interleaved notifications
    def notify_frames(self, seconds):
        end = time.time() + seconds
        frames = []
        self.s.settimeout(max(0.1, end - time.time()))
        try:
            while time.time() < end:
                frames.append(self._line())
        except (socket.timeout, TimeoutError):
            pass
        return frames

fails = 0
def check(name, ok, detail=""):
    global fails
    print(("PASS " if ok else "FAIL ") + name + (f" :: {detail}" if detail else ""))
    if not ok:
        fails += 1

def main():
    path = sys.argv[1] if len(sys.argv) > 1 else "/tmp/rt-rust.sock"
    r = Rpc(path)
    hello = r.call("hello", {"client": "verify", "version": "1.0"})
    res = hello.get("result", {})
    check("hello.protocol == 1.0", res.get("protocol") == "1.0", json.dumps(res)[:160])

    lg = r.call("list_gpus").get("result", {})
    gpus = lg if isinstance(lg, list) else lg.get("gpus", [])
    ids = {g["id"] for g in gpus}
    check("list_gpus has both real cards", ids == {"0000:c7:00.0", "0000:c9:00.0"}, str(ids))
    by_id = {g["id"]: g for g in gpus}

    dgpu = by_id.get("0000:c7:00.0", {})
    sup = dgpu.get("supports", {})
    check(
        "R9700 supports match Python daemon",
        sup.get("power_cap") is True and sup.get("fan_control") is True,
        json.dumps(sup),
    )
    igpu = by_id.get("0000:c9:00.0", {})
    isup = igpu.get("supports", {})
    check(
        "8060S supports all-False like Python",
        not any(isup.get(k) for k in ("power_cap", "voltage_offset", "clock_offset", "fan_control")),
        json.dumps(isup),
    )
    check("vram_mb sane", (dgpu.get("vram_mb") or 0) > 30000 and (igpu.get("vram_mb") or 0) > 90000,
          f'{dgpu.get("vram_mb")}/{igpu.get("vram_mb")}')

    tel = r.call("get_telemetry", {"gpu": "0000:c7:00.0"}).get("result", {})
    need = {"gpu", "ts", "awake", "temp_c", "power_w", "fan_rpm", "fan_pwm_pct",
            "clock_mhz", "busy_pct", "vram_used_mb", "voltage_mv"}
    check("telemetry field set == protocol", need.issubset(tel.keys()), str(set(sorted(tel))))
    tc = tel.get("temp_c", {})
    junction = tc.get("junction")
    check("junction temp plausible", junction is None or 20 <= junction <= 105, str(junction))

    st = r.call("get_state", {"gpu": "0000:c7:00.0"})
    st = st.get("result", {})
    stneed = {"gpu", "power_cap_w", "voltage_offset_mv", "clock_offset_mhz",
              "fan", "profile", "runtime_pm", "stock", "ts"}
    check("get_state shape", stneed.issubset(st.keys()) and st.get("fan", {}).get("mode") in ("auto", "manual", "curve"), str(st)[:140])

    lim = r.call("get_limits", {"gpu": "0000:c7:00.0"})
    check("get_limits is not 1003 Unsupported", "error" not in lim, str(lim)[:160])
    limres = lim.get("result", {})
    limneed = {"gpu", "power_cap_w", "voltage_offset_mv", "clock_offset_mhz", "fan_pwm_pct", "temp_c"}
    check("get_limits shape", limneed.issubset(limres.keys()), str(limres)[:200])
    pcw = limres.get("power_cap_w", {})
    check(
        "R9700 power_cap_w range is real (awake card), not null",
        isinstance(pcw.get("min"), (int, float)) and isinstance(pcw.get("max"), (int, float)),
        str(pcw),
    )
    lim_err = r.call("get_limits", {"gpu": "nope"})
    check("get_limits bad gpu -> 1001", lim_err.get("error", {}).get("code") == 1001, str(lim_err)[:120])

    sub = r.call("subscribe", {"gpu": "0000:c7:00.0", "hz": 1.0})
    check("subscribe ok", "result" in sub, str(sub)[:100])
    frames = r.notify_frames(4.5)
    notes = [f for f in frames if f.get("method") == "telemetry"]
    check("received >=2 telemetry notifications in 4.5s", len(notes) >= 2, f"{len(notes)}")

    r2 = Rpc(path)
    err = r2.call("set_power_cap", {"gpu": "0000:c7:00.0", "power_w": 250})
    code = err.get("error", {}).get("code")
    check("set_power_cap -> 1003 Unsupported", code == 1003, str(err)[:120])
    err2 = r2.call("bogus_method")
    check("unknown -> -32601", err2.get("error", {}).get("code") == -32601, str(err2)[:120])
    err3 = r2.call("get_telemetry", {"gpu": "nope"})
    check("bad gpu -> 1001", err3.get("error", {}).get("code") == 1001, str(err3)[:120])

    print(("ALL PASS" if fails == 0 else f"{fails} FAIL(S)"))
    sys.exit(1 if fails else 0)

if __name__ == "__main__":
    main()
