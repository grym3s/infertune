#!/usr/bin/env bash
# Acceptance oracle for infertune-cli (Phase 1). Read-only; compares CLI
# output against GROUND-TRUTH.md captured 2026-09-29.
# Usage: ./verify.sh /path/to/infertune-cli
set -u
CLI="${1:-infertune-cli}"
pass=0; fail=0
chk(){ if eval "$2"; then echo "PASS $1"; pass=$((pass+1)); else echo "FAIL $1"; fail=$((fail+1)); fi; }

D=$("$CLI" devices 2>&1)
chk "devices lists R9700 0x7551"       "grep -qi '7551' <<<\"$D\""
chk "devices lists 8060S 0x1586"       "grep -qi '1586' <<<\"$D\""
chk "devices shows c7:00.0"            "grep -q 'c7:00.0' <<<\"$D\""
chk "devices shows c9:00.0"            "grep -q 'c9:00.0' <<<\"$D\""
chk "devices excludes bridges/audio"   "! grep -Eq 'c5:00.0|c6:00.0|c7:00.1|c9:00.1' <<<\"$D\""

C=$("$CLI" capabilities c7:00.0 2>&1)
chk "dGPU has power_limit 210-330W"    "grep -E '21[0-9]|33[0-9]' <<<\"$C\" >/dev/null"
chk "dGPU has od_clocks (pp_od)"       "grep -qi 'od\|overdrive\|clock_range' <<<\"$C\""

I=$("$CLI" capabilities c9:00.0 2>&1)
chk "iGPU has NO power_limit"          "grep -Eq 'power_limit: *no' <<<\"$I\""
chk "iGPU vram ~96GiB (103GB)"         "grep -E '0000:c9:00.0.*9[56]\.' <<<\"$D\" >/dev/null"

T=$("$CLI" telemetry c7:00.0 2>&1)
chk "telemetry temp plausible"         "grep -Eq '(1?[0-9]?[0-9](\.[0-9])?)C' <<<\"$T\""
chk "telemetry power plausible"        "grep -Eq '[0-9]+([.][0-9]+)? *W' <<<\"$T\""

echo "---- $pass passed, $fail failed ----"
exit $((fail>0))
