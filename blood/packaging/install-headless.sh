#!/usr/bin/env bash
# Ultra-lightweight headless installer for Linux/Ubuntu servers (~1.3 MiB on disk, ~1 MiB RAM, <0.05% idle CPU).
# Installs ONLY infertuned + infertune-cli + infertuned.service (zero GUI, zero web server, zero browser deps).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
# Works both from repo (blood/packaging/) and from extracted headless tarball (./)
if [[ -x "${SCRIPT_DIR}/infertuned" && -x "${SCRIPT_DIR}/infertune-cli" ]]; then
  BIN_DIR="${SCRIPT_DIR}"
else
  BIN_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)/target"
fi
UNIT_SRC="${SCRIPT_DIR}/infertuned-headless.service"
UNIT_DST="/etc/systemd/system/infertuned.service"
SOCK="/run/tunerd/tunerd.sock"

usage() {
  cat <<'EOF'
Usage:
  sudo ./install-headless.sh                  # Install headless infertuned + infertune-cli (swaps lactd for current boot)
  sudo ./install-headless.sh --enable-boot    # Install headless + disable lactd + enable infertuned at boot
  sudo ./install-headless.sh --rollback-lact  # Stop/disable infertuned and re-enable/start lactd.service
  ./install-headless.sh --status              # Show service state, RAM, CPU, and GPU summary (no sudo needed)
EOF
}

MODE="install"
case "${1:-}" in
  ""|--swap-from-lact) MODE="install" ;;
  --enable-boot)       MODE="enable-boot" ;;
  --rollback-lact)     MODE="rollback" ;;
  --status|status)     MODE="status" ;;
  -h|--help)           usage; exit 0 ;;
  *)                   usage; exit 2 ;;
esac

if [[ "${MODE}" == "status" ]]; then
  l_en="$(systemctl is-enabled lactd.service 2>/dev/null || true)"
  l_ac="$(systemctl is-active lactd.service 2>/dev/null || true)"
  i_en="$(systemctl is-enabled infertuned.service 2>/dev/null || true)"
  i_ac="$(systemctl is-active infertuned.service 2>/dev/null || true)"
  echo "lactd.service:      enabled=${l_en:-disabled} active=${l_ac:-inactive}"
  echo "infertuned.service: enabled=${i_en:-disabled} active=${i_ac:-inactive}"
  PID="$(systemctl show -p MainPID --value infertuned.service 2>/dev/null || true)"
  if [[ -n "${PID}" && "${PID}" != "0" ]]; then
    ps -o pid,rss,vsz,%cpu,etime,cmd -p "${PID}" || true
  fi
  if command -v infertune-cli >/dev/null 2>&1 && [[ -S "${SOCK}" ]]; then
    infertune-cli status || true
  fi
  exit 0
fi

if [[ "${EUID}" -ne 0 ]]; then
  echo "Run with sudo: sudo $0 $*" >&2
  exit 1
fi

if [[ "${MODE}" == "rollback" ]]; then
  systemctl stop infertuned.service 2>/dev/null || true
  systemctl disable infertuned.service 2>/dev/null || true
  systemctl enable lactd.service 2>/dev/null || true
  systemctl start lactd.service
  systemctl is-active --quiet lactd.service
  echo "Rolled back cleanly: lactd.service is enabled & active."
  exit 0
fi

for b in infertuned infertune-cli; do
  if [[ ! -x "${BIN_DIR}/${b}" ]]; then
    echo "Missing ${BIN_DIR}/${b}. Build or extract the headless bundle first." >&2
    exit 1
  fi
done

systemctl stop infertuned.service 2>/dev/null || true
systemctl stop infertuned-blood.service 2>/dev/null || true
rm -f /etc/systemd/system/infertuned-blood.service /usr/local/bin/infertuned-blood

# Atomic replace avoids Linux ETXTBSY ("Text file busy")
install -m 0755 "${BIN_DIR}/infertuned" "/usr/local/bin/infertuned.new"
mv -f "/usr/local/bin/infertuned.new" "/usr/local/bin/infertuned"
install -m 0755 "${BIN_DIR}/infertune-cli" "/usr/local/bin/infertune-cli.new"
mv -f "/usr/local/bin/infertune-cli.new" "/usr/local/bin/infertune-cli"
install -m 0644 "${UNIT_SRC}" "${UNIT_DST}"
systemctl daemon-reload

echo "Stopping lactd.service..."
systemctl stop lactd.service 2>/dev/null || true
for _ in $(seq 1 20); do
  [[ ! -e /run/lactd.sock ]] && break
  sleep 0.1
done

if [[ "${MODE}" == "enable-boot" ]]; then
  systemctl disable lactd.service 2>/dev/null || true
  systemctl enable infertuned.service
fi

systemctl restart infertuned.service
for _ in $(seq 1 30); do
  [[ -S "${SOCK}" ]] && break
  sleep 0.1
done
systemctl is-active --quiet infertuned.service

PID="$(systemctl show -p MainPID --value infertuned.service)"
echo "HEADLESS_INSTALLED_OK ($(du -ch /usr/local/bin/infertuned /usr/local/bin/infertune-cli | tail -n 1 | awk '{print $1}') on disk)"
ps -o pid,rss,vsz,%cpu,cmd -p "${PID}"
/usr/local/bin/infertune-cli --socket "${SOCK}" status
