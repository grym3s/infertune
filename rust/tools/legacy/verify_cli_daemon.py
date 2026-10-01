#!/usr/bin/env python3
"""E2E: infertune-cli set-cap --apply --via-daemon against fake sysfs daemon."""
import json, os, socket, subprocess, sys, tempfile, time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
tmp = tempfile.mkdtemp(prefix="cli-vd-"); fake = f"{tmp}/hw"; os.makedirs(fake)
for n, v in [("power1_cap", 300_000_000), ("power1_cap_min", 210_000_000), ("power1_cap_max", 330_000_000)]:
    open(f"{fake}/{n}", "w").write(str(v))
env = dict(os.environ, INFERUNTD_SOCKET=f"{tmp}/d.sock", INFERUNTD_FAKE_DIR=fake)
d = subprocess.Popen([f"{ROOT}/target/debug/infertuned"], env=env,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
for _ in range(50):
    if os.path.exists(f"{tmp}/d.sock"): break
    time.sleep(0.1)
# the fake dir must look like the GPU's hwmon — daemon uses INFERUNTD_FAKE_DIR regardless of gpu, ok.
cli = lambda *a: subprocess.run([f"{ROOT}/target/debug/infertune-cli"] + list(a), env=env,
                                capture_output=True, text=True)
fails = 0
def chk(name, cond, detail=""):
    global fails; print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"  [{detail}]")); fails += 0 if cond else 1

r = cli("set-cap", "card0", "250", "--apply", "--via-daemon")
chk("cli via daemon commit", r.returncode == 0 and '"committed_w":250' in r.stdout, (r.stdout + r.stderr).strip())
chk("fake cap now 250", open(f"{fake}/power1_cap").read().strip() == "250000000")
r = cli("set-cap", "card0", "100", "--apply", "--via-daemon")
chk("out-of-range rejected", r.returncode != 0, r.stdout + r.stderr)
chk("cap still 250", open(f"{fake}/power1_cap").read().strip() == "250000000")
d.terminate(); os.makedirs("/tmp/none", exist_ok=True)
env2 = dict(env, INFERUNTD_SOCKET="/tmp/none/absent.sock")
r = subprocess.run([f"{ROOT}/target/debug/infertune-cli", "set-cap", "card0", "250", "--apply", "--via-daemon"],
                   env=env2, capture_output=True, text=True)
chk("daemon down -> exit 1", r.returncode == 1 and "no daemon" in r.stderr, r.stderr)
print(f"---- {'ALL PASS' if fails == 0 else str(fails) + ' FAILED'} ----")
sys.exit(1 if fails else 0)
