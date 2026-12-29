#!/usr/bin/env bash
# Reversible live hardware test helper: swaps lactd.service <-> infertuned.service
# without uninstalling LACT, so you can roll back in one second at any time.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
BLOOD_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
UNIT_SRC="${SCRIPT_DIR}/infertuned.service"
UNIT_DST="/etc/systemd/system/infertuned.service"
BIN_SRC="${BLOOD_DIR}/target/infertuned"
BIN_DST="/usr/local/bin/infertuned"
SOCK="/run/tunerd/tunerd.sock"

usage() {
  cat <<'EOF'
Usage:
  sudo ./swap-from-lact.sh test-enable      # Install infertuned, stop (not remove) lactd, start live writable daemon
  sudo ./swap-from-lact.sh rollback-to-lact # Stop infertuned and restart lactd.service immediately
  ./swap-from-lact.sh status                # Show active controller and socket writability (no sudo needed)
EOF
}

cmd="${1:-}"
case "${cmd}" in
  test-enable)
    if [[ "${EUID}" -ne 0 ]]; then
      echo "Run with sudo: sudo $0 test-enable" >&2
      exit 1
    fi
    if [[ ! -x "${BIN_SRC}" ]]; then
      echo "Missing ${BIN_SRC}. Build first: (cd ${BLOOD_DIR} && blood build --release infertuned.main -o target/infertuned)" >&2
      exit 1
    fi
    # Stop running daemon(s) before replacing the binary to avoid Linux ETXTBSY ("Text file busy").
    systemctl stop infertuned.service 2>/dev/null || true
    systemctl stop infertuned-blood.service 2>/dev/null || true
    rm -f /etc/systemd/system/infertuned-blood.service /usr/local/bin/infertuned-blood

    install -m 0755 "${BIN_SRC}" "${BIN_DST}.new"
    mv -f "${BIN_DST}.new" "${BIN_DST}"
    install -m 0644 "${UNIT_SRC}" "${UNIT_DST}"
    systemctl daemon-reload
    echo "Stopping lactd.service (LACT stays installed for 1-command rollback)..."
    systemctl stop lactd.service || true
    # Wait briefly for /run/lactd.sock to vanish so infertuned starts writable immediately.
    for _ in $(seq 1 20); do
      [[ ! -e /run/lactd.sock ]] && break
      sleep 0.1
    done
    systemctl restart infertuned.service
    for _ in $(seq 1 30); do
      [[ -S "${SOCK}" ]] && break
      sleep 0.1
    done
    systemctl is-active --quiet infertuned.service
    echo "infertuned.service is ACTIVE on ${SOCK}"
    python3 - "${SOCK}" <<'PY'
import json, socket, sys
s = socket.socket(socket.AF_UNIX)
s.settimeout(3)
s.connect(sys.argv[1])
s.sendall(b'{"jsonrpc":"2.0","id":1,"method":"hello","params":{"protocol":"1.0"}}\n')
print("HELLO:", s.recv(4096).decode().strip())
s.close()
PY
    echo "Now launch InferTune Studio (or restart infertune-web --socket ${SOCK}) — it will connect in LIVE DAEMON writable mode."
    echo "To restore LACT anytime: sudo $0 rollback-to-lact"
    ;;
  rollback-to-lact)
    if [[ "${EUID}" -ne 0 ]]; then
      echo "Run with sudo: sudo $0 rollback-to-lact" >&2
      exit 1
    fi
    systemctl stop infertuned.service 2>/dev/null || true
    systemctl stop infertuned-blood.service 2>/dev/null || true
    systemctl start lactd.service
    systemctl is-active --quiet lactd.service
    echo "Rolled back cleanly: lactd.service is ACTIVE."
    ;;
  status)
    l_st="$(systemctl is-active lactd.service 2>/dev/null || true)"
    i_st="$(systemctl is-active infertuned.service 2>/dev/null || true)"
    echo "lactd.service:      ${l_st:-inactive}"
    echo "infertuned.service: ${i_st:-inactive}"
    ls -la /run/lactd.sock "${SOCK}" 2>/dev/null || true
    ;;
  *)
    usage
    exit 2
    ;;
esac
