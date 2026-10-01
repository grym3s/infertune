#!/usr/bin/env python3
"""E2E: daemon 'optimize' sweep against fake sysfs with a shell bench."""
import json, os, socket, subprocess, sys, tempfile, time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
tmp = tempfile.mkdtemp(prefix="opt-"); fake = f"{tmp}/hw"; os.makedirs(fake)
for n, v in [("power1_cap", 300_000_000), ("power1_cap_min", 210_000_000), ("power1_cap_max", 330_000_000)]:
    open(f"{fake}/{n}", "w").write(str(v))
# bench: score curve keyed off current fake cap — 330:100, 290:97, 250:92, 210:60
bench = f"awk 'BEGIN{{w=int({fake}/power1_cap_dummy)}}'"  # placeholder replaced below
bench = (f"w=$(awk '{{print int($1/1000000)}}' {fake}/power1_cap); "
         "case $w in 330) echo 100;; 290) echo 97;; 250) echo 92;; 210) echo 60;; *) echo fail 1>&2; exit 1;; esac")
env = dict(os.environ, INFERUNTD_SOCKET=f"{tmp}/d.sock", INFERUNTD_FAKE_DIR=fake,
           INFERUNTD_SETTLE_SECS="0")
d = subprocess.Popen([f"{ROOT}/target/debug/infertuned"], env=env,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
for _ in range(50):
    if os.path.exists(f"{tmp}/d.sock"): break
    time.sleep(0.1)

s = socket.socket(socket.AF_UNIX); s.settimeout(30); s.connect(f"{tmp}/d.sock")
s.sendall((json.dumps({"cmd": "optimize", "gpu": "c7:00.0", "bench_cmd": bench,
                       "step_w": 40, "floor_ratio": 0.9}) + "\n").encode())
r = json.loads(s.recv(65536))
s.close()
fails = 0
def chk(name, cond, detail=""):
    global fails; print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"  [{detail}]")); fails += 0 if cond else 1

chk("optimize ok", r.get("ok") is True, r)
data = r.get("data", {})
chk("best is 250 (peak score/W above 0.9 floor)", data.get("best_watts") == 250, data)
chk("4 points measured", len(data.get("points", [])) == 4 and all(p["err"] is None for p in data["points"]), data)
chk("cap restored to 330", open(f"{fake}/power1_cap").read().strip() == "330000000")
d.terminate()
print(f"---- {'ALL PASS' if fails == 0 else str(fails) + ' FAILED'} ----")
sys.exit(1 if fails else 0)
