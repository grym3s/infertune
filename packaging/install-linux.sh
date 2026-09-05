#!/usr/bin/env bash
# Linux install script for RadeonTune / tunerd (docs/ARCHITECTURE.md
# "Packaging"). Installs into /opt/radeontune, creates a venv there, wires
# up the tunerd systemd service with correct socket group perms, and
# installs a desktop file + icon for the GUI. Must be run as root
# (installs a system service and creates a system group).
#
# Usage: sudo ./packaging/install-linux.sh [--prefix DIR]

set -euo pipefail

PREFIX="/opt/radeontune"
while [[ $# -gt 0 ]]; do
    case "$1" in
        --prefix)
            PREFIX="$2"
            shift 2
            ;;
        *)
            echo "unknown argument: $1" >&2
            exit 1
            ;;
    esac
done

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
    echo "install-linux.sh must be run as root (installs a systemd service and a system group)." >&2
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

echo "==> installing RadeonTune / tunerd from $REPO_ROOT into $PREFIX"

# -- tunerd group ------------------------------------------------------------
# docs/PROTOCOL.md: the production socket is 0660 root:tunerd; unprivileged
# GUI users must be in this group to talk to the daemon.
if ! getent group tunerd >/dev/null; then
    echo "==> creating group 'tunerd'"
    groupadd --system tunerd
else
    echo "==> group 'tunerd' already exists"
fi

if [[ -n "${SUDO_USER:-}" ]] && [[ "$SUDO_USER" != "root" ]]; then
    echo "==> adding $SUDO_USER to the 'tunerd' group (log out/in to take effect)"
    usermod -aG tunerd "$SUDO_USER"
fi

# -- install tree + venv -------------------------------------------------
mkdir -p "$PREFIX"
echo "==> copying application files"
for item in client daemon shared docs run.py pyproject.toml requirements.txt README.md LICENSE; do
    if [[ -e "$REPO_ROOT/$item" ]]; then
        rm -rf "${PREFIX:?}/$item"
        cp -a "$REPO_ROOT/$item" "$PREFIX/$item"
    fi
done

PYTHON_BIN="${PYTHON_BIN:-python3}"
echo "==> creating venv at $PREFIX/venv with $PYTHON_BIN"
"$PYTHON_BIN" -m venv "$PREFIX/venv"
"$PREFIX/venv/bin/pip" install --upgrade pip >/dev/null
"$PREFIX/venv/bin/pip" install -r "$PREFIX/requirements.txt"
"$PREFIX/venv/bin/pip" install "$PREFIX"

# -- runtime state dir ----------------------------------------------------
mkdir -p /var/lib/tunerd
chown root:tunerd /var/lib/tunerd
chmod 0750 /var/lib/tunerd

# -- systemd service --------------------------------------------------------
echo "==> installing systemd unit"
SERVICE_SRC="$REPO_ROOT/packaging/tunerd.service"
SERVICE_DST="/etc/systemd/system/tunerd.service"
sed "s#/opt/radeontune#$PREFIX#g" "$SERVICE_SRC" > "$SERVICE_DST"
chmod 0644 "$SERVICE_DST"

systemctl daemon-reload
systemctl enable tunerd.service
systemctl restart tunerd.service || {
    echo "warning: tunerd.service failed to start; check 'systemctl status tunerd' and 'journalctl -u tunerd'." >&2
}

# -- desktop file + icon ----------------------------------------------------
# packaging/io.github.radeontune.RadeonTune.desktop is the single source of
# truth for the shipped desktop entry (also used by install-user.sh and the
# flatpak manifest); we only substitute the Exec= placeholder for this
# install's launcher path so Icon/Name/Categories/etc. never drift.
ICON_SRC="$REPO_ROOT/packaging/radeontune.svg"
ICON_DIR="/usr/share/icons/hicolor/scalable/apps"
ICON_NAME="io.github.radeontune.RadeonTune"
if [[ -f "$ICON_SRC" ]]; then
    mkdir -p "$ICON_DIR"
    install -m 0644 "$ICON_SRC" "$ICON_DIR/$ICON_NAME.svg"
    command -v gtk-update-icon-cache >/dev/null 2>&1 && gtk-update-icon-cache -f /usr/share/icons/hicolor >/dev/null 2>&1 || true
fi

DESKTOP_SRC="$REPO_ROOT/packaging/io.github.radeontune.RadeonTune.desktop"
DESKTOP_DIR="/usr/share/applications"
DESKTOP_NAME="io.github.radeontune.RadeonTune.desktop"
mkdir -p "$DESKTOP_DIR"
sed "s#@RADEONTUNE_EXEC@#$PREFIX/venv/bin/python $PREFIX/run.py#" "$DESKTOP_SRC" > "$DESKTOP_DIR/$DESKTOP_NAME"
chmod 0644 "$DESKTOP_DIR/$DESKTOP_NAME"
command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$DESKTOP_DIR" >/dev/null 2>&1 || true

echo "==> done."
echo "    Launch with: $PREFIX/venv/bin/python $PREFIX/run.py"
echo "    (or from the applications menu, once your session picks up the 'tunerd' group)"
echo "    tunerd service: systemctl status tunerd"
