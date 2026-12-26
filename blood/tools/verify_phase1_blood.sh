#!/usr/bin/env bash
# Acceptance oracle for infertune-cli-blood (Phase 1). Read-only; resolves GPU cards dynamically via BDF + device ID.
# Usage: ./verify_phase1_blood.sh /path/to/infertune-cli-blood
set -u
CLI="${1:-infertune-cli-blood}"
pass=0; fail=0
chk(){ if eval "$2"; then echo "PASS $1"; pass=$((pass+1)); else echo "FAIL $1"; fail=$((fail+1)); fi; }

D=$("$CLI" devices 2>&1)

# Dynamic resolution: find card names by BDF + device ID (handles card0/card1 swap across reboots)
R9700_LINE=$(grep -i 'c7:00.0.*7551\|7551.*c7:00.0' <<<"$D" || true)
IGPU_LINE=$(grep -i 'c9:00.0.*1586\|1586.*c9:00.0' <<<"$D" || true)
R9700_CARD=$(echo "$R9700_LINE" | grep -oE 'card[0-9]+' | head -n1 || true)
IGPU_CARD=$(echo "$IGPU_LINE" | grep -oE 'card[0-9]+' | head -n1 || true)

chk "devices lists R9700 (0x7551)"       "[ -n '$R9700_LINE' ]"
chk "devices lists 8060S iGPU (0x1586)"  "[ -n '$IGPU_LINE' ]"
chk "devices shows c7:00.0"              "grep -q 'c7:00.0' <<<\"$D\""
chk "devices shows c9:00.0"              "grep -q 'c9:00.0' <<<\"$D\""
chk "devices excludes bridges/audio"     "! grep -Eq 'c5:00.0|c6:00.0|c7:00.1|c9:00.1' <<<\"$D\""

if [ -n "$R9700_CARD" ]; then
  C=$("$CLI" capabilities "$R9700_CARD" 2>&1)
  chk "dGPU has power_limit 210-330W"    "grep -E '21[0-9]|33[0-9]' <<<\"$C\" >/dev/null"
  chk "dGPU has od_clocks (pp_od)"       "grep -qi 'od\\|overdrive\\|clock_range' <<<\"$C\""
  chk "dGPU has fan_speed_curve"         "grep -Eq 'fan_speed_curve: *yes' <<<\"$C\""
  chk "dGPU has gpu_metrics"             "grep -Eq 'gpu_metrics: *yes' <<<\"$C\""

  DT=$("$CLI" telemetry "$R9700_CARD" 2>&1)
  chk "dGPU telemetry temp plausible"    "grep -Eq '[0-9]+(\\.[0-9]+)? *C' <<<\"$DT\""
  chk "dGPU telemetry power plausible"   "grep -Eq '[0-9]+(\\.[0-9]+)? *W' <<<\"$DT\""
else
  echo "SKIP dGPU checks (no card resolved for c7:00.0)"
fi

if [ -n "$IGPU_CARD" ]; then
  I=$("$CLI" capabilities "$IGPU_CARD" 2>&1)
  chk "iGPU has NO power_limit"          "grep -Eq 'power1_cap: *no' <<<\"$I\""

  T=$("$CLI" telemetry "$IGPU_CARD" 2>&1)
  # Compare iGPU reported VRAM GiB dynamically against live sysfs mem_info_vram_total
  LIVE_IGPU_BYTES=$(cat /sys/bus/pci/devices/0000:c9:00.0/mem_info_vram_total 2>/dev/null || echo 0)
  LIVE_IGPU_GIB=$(awk "BEGIN { printf \"%.1f\", $LIVE_IGPU_BYTES / 1073741824.0 }")
  chk "iGPU vram matches live sysfs (${LIVE_IGPU_GIB} GiB)" "grep -Eq \"vram: *[0-9.]+ / ${LIVE_IGPU_GIB}\" <<<\"$T\""

  if command -v strace &>/dev/null; then
    STRACE_OUT=$(strace -f -e trace=openat "$CLI" devices 2>&1 || true)
    chk "zero /dev/dri opens"            "! grep -q '/dev/dri' <<<\"$STRACE_OUT\""
    chk "zero O_WRONLY/O_RDWR sysfs"     "! grep -Eq 'O_WRONLY|O_RDWR' <<<\"$STRACE_OUT\""
  else
    echo "SKIP strace checks (strace not installed)"
  fi
else
  echo "SKIP iGPU checks (no card resolved for c9:00.0)"
fi

echo "---- $pass passed, $fail failed ----"
exit $((fail>0))