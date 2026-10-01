#!/usr/bin/env python3
"""Phase-3 acceptance: thermal guard wired into infertuned.

Drives the daemon over the unix socket with INFERUNTD_GUARD=1, a fake sysfs
(INFERUNTD_FAKE_DIR) and a fake sensor (INFERUNTD_GUARD_TEMP_FILE). Verifies the
guard is idle at startup, then steps the power cap down once the temp goes hot,
and records the action in guard_status. No real sysfs, no /dev/dri.
"""
import json, os, socket, subprocess, sys, tempfile, time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DAEMON = os.environ.get("DAEMON_BIN", f"{ROOT}/target/debug/infertuned")
tmp = tempfile.mkdtemp(prefix="inferg-")
fake = os.path.join(tmp, "hw")
os.makedirs(fake)
# start at 300W, floor 210W, max 330W (guard defaults: hot=90C step=20W)
for name, val in [("power1_cap", 300_000_000), ("power1_cap_min", 210_000_000), ("power1_cap_max", 330_000_000)]:
    open(f"{fake}/{name}", "w").write(str(val))
sock = os.path.join(tmp, "g.sock")
temp_file = os.path.join(tmp, "temp")
open(temp_file, "w").write("60")  # cool at startup

def spawn(extra):
    open(temp_file, "w").write("60")
    open(f"{fake}/power1_cap", "w").write(str(300_000_000))
    if os.path.exists(sock):
        os.remove(sock)
    env = dict(os.environ, INFERUNTD_SOCKET=sock, INFERUNTD_FAKE_DIR=fake, **extra)
    p = subprocess.Popen([DAEMON], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                        start_new_session=True)
    for _ in range(50):
        if os.path.exists(sock):
            break
        time.sleep(0.1)
    else:
        sys.exit(f"daemon never created socket: {p.stderr.read().decode()}")
    return p

fails = 0
def rq(obj):
    s = socket.socket(socket.AF_UNIX); s.settimeout(5); s.connect(sock)
    s.sendall((json.dumps(obj) + "\n").encode())
    out = json.loads(s.recv(65536)); s.close(); return out

def chk(name, cond, detail=""):
    global fails
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"  [{detail}]"))
    fails += 0 if cond else 1

def cap_w():
    return int(open(f"{fake}/power1_cap").read().strip()) // 1_000_000

# Phase 1: plain daemon (no guard) just to discover a real card to target.
p1 = spawn({})
r = rq({"cmd": "devices"})
dev_by_card = {d["card"]: d for d in r["data"]}
cards = [c for c in dev_by_card if c != "-"]
needle = next((c for c in cards if "7551" in dev_by_card[c].get("device_id", "")), cards[0]) if cards else "card0"
p1.terminate(); time.sleep(0.3)

# Phase 2: the real test daemon with the guard on, targeting `needle`.
proc = spawn({"INFERUNTD_GUARD": "1", "INFERUNTD_GUARD_GPU": needle, "INFERUNTD_GUARD_TEMP_FILE": temp_file, "INFERUNTD_GUARD_INTERVAL_MS": "500"})

# 1. guard enabled at startup, idle (no action yet)
r = rq({"cmd": "guard_status"})
chk("guard enabled at startup", r["ok"] and r["data"]["enabled"] is True, r)
chk("guard idle (no action yet)", r["ok"] and r["data"]["last_action_new_w"] is None, r)
chk("initial cap 300W", cap_w() == 300, cap_w())

# 2. make the sensor hot (>= 90C default) and wait past one interval
open(temp_file, "w").write("95")
time.sleep(2.0)

# 3. cap dropped by the guard, floor respected
c = cap_w()
chk("cap dropped by guard", c < 300, c)
chk("cap at/above floor (210W)", c >= 210, c)

# 4. guard_status records the action
r = rq({"cmd": "guard_status"})
chk("guard_status shows action", r["ok"] and r["data"]["last_action_new_w"] is not None, r)
chk("last_action_new_w == current cap", r["data"]["last_action_new_w"] == c, (r["data"]["last_action_new_w"], c))
tc = r["data"]["last_action_temp_c"]
chk("last_action_temp_c == 95.0", isinstance(tc, (int, float)) and abs(tc - 95.0) < 1e-6, tc)
chk("last_action_at_ms set", isinstance(r["data"]["last_action_at_ms"], int), r["data"]["last_action_at_ms"])

proc.terminate()
print(f"---- {'ALL PASS' if fails==0 else str(fails)+' FAILED'} ----")
sys.exit(1 if fails else 0)
