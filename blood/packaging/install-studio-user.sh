#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BLOOD_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
TARGET_DIR="${BLOOD_DIR}/target"
ICON_DIR="${SCRIPT_DIR}/icons"

LIBEXEC="${HOME}/.local/libexec/infertune"
BIN_DIR="${HOME}/.local/bin"
APP_DIR="${HOME}/.local/share/applications"
HICOLOR="${HOME}/.local/share/icons/hicolor"

mkdir -p "${LIBEXEC}" "${BIN_DIR}" "${APP_DIR}"

rm -f "${LIBEXEC}/infertune-web-blood" "${LIBEXEC}/infertuned-blood" "${LIBEXEC}/infertune-tui-blood" "${LIBEXEC}/infertune-cli-blood"

for bin in infertune-web infertuned infertune-tui infertune-cli; do
  install -m 0755 "${TARGET_DIR}/${bin}" "${LIBEXEC}/${bin}"
done

install -m 0755 "${SCRIPT_DIR}/infertune-studio" "${BIN_DIR}/infertune-studio"
ln -sf "${LIBEXEC}/infertune-cli" "${BIN_DIR}/infertune-cli"
ln -sf "${LIBEXEC}/infertune-tui" "${BIN_DIR}/infertune-tui"

for sz in 48 64 128 256 512; do
  mkdir -p "${HICOLOR}/${sz}x${sz}/apps"
  install -m 0644 "${ICON_DIR}/infertune-studio-${sz}.png" "${HICOLOR}/${sz}x${sz}/apps/infertune-studio.png"
done

sed "s|@HOME@|${HOME}|g" "${SCRIPT_DIR}/infertune-studio.desktop" > "${APP_DIR}/infertune-studio.desktop"
chmod 0644 "${APP_DIR}/infertune-studio.desktop"

if command -v desktop-file-validate >/dev/null 2>&1; then
  desktop-file-validate "${APP_DIR}/infertune-studio.desktop"
fi
if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database "${APP_DIR}" >/dev/null 2>&1 || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
  gtk-update-icon-cache -f -t "${HICOLOR}" >/dev/null 2>&1 || true
fi

echo "INSTALLED_OK"
