#!/usr/bin/env bash
# Unprivileged Linux install for RadeonTune / tunerd (docs/ARCHITECTURE.md
# "Packaging"). No sudo, no system group, no system systemd unit -- installs
# entirely under $HOME (or $XDG_DATA_HOME / $XDG_CONFIG_HOME when set) for
# the invoking user only. Suitable for running the GUI against the mock
# driver, or against a per-user tunerd (packaging/tunerd-user.service,
# --mock only -- see that file's comments for why).
#
# Usage:
#   ./packaging/install-user.sh              # install
#   ./packaging/install-user.sh --uninstall  # remove exactly what was installed
#
# Idempotent: running the install twice succeeds and leaves the same
# result. Never requires or invokes sudo/pkexec.

set -euo pipefail

MODE="install"
while [[ $# -gt 0 ]]; do
    case "$1" in
        --uninstall)
            MODE="uninstall"
            shift
            ;;
        *)
            echo "unknown argument: $1" >&2
            exit 1
            ;;
    esac
done

if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
    echo "install-user.sh must NOT be run as root; it installs for the invoking user only. Use install-linux.sh for a system install." >&2
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
CONFIG_HOME="${XDG_CONFIG_HOME:-$HOME/.config}"

PREFIX="$DATA_HOME/radeontune"
DESKTOP_DIR="$DATA_HOME/applications"
ICON_DIR="$DATA_HOME/icons/hicolor/scalable/apps"
SYSTEMD_USER_DIR="$CONFIG_HOME/systemd/user"

ICON_NAME="io.github.radeontune.RadeonTune"
DESKTOP_NAME="io.github.radeontune.RadeonTune.desktop"
SERVICE_NAME="tunerd.service"

if [[ "$MODE" == "uninstall" ]]; then
    echo "==> removing RadeonTune user install"
    rm -rf -- "${PREFIX:?}"
    rm -f -- "${DESKTOP_DIR:?}/${DESKTOP_NAME:?}"
    rm -f -- "${ICON_DIR:?}/${ICON_NAME:?}.svg"
    rm -f -- "${SYSTEMD_USER_DIR:?}/${SERVICE_NAME:?}"
    command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$DESKTOP_DIR" >/dev/null 2>&1 || true
    echo "==> done. (if the tunerd user service was ever enabled, run:"
    echo "      systemctl --user disable --now tunerd"
    echo "    first, then re-run this uninstall)"
    exit 0
fi

echo "==> installing RadeonTune / tunerd (user install) from $REPO_ROOT into $PREFIX"

# -- install tree + venv -----------------------------------------------------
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

# -- user-session systemd unit (installed, NOT enabled/started) -------------
# The daemon this unit runs is always --mock (see packaging/tunerd-user.service
# comments: an unprivileged user session has no sysfs write access to amdgpu,
# so a real-hardware tunerd still requires the privileged system service in
# packaging/tunerd.service / install-linux.sh). We deliberately do not
# `systemctl --user enable --now` it here -- no live daemon from an install
# script -- the owner opts in explicitly.
echo "==> installing user-session systemd unit (not enabled/started)"
mkdir -p "$SYSTEMD_USER_DIR"
SERVICE_SRC="$REPO_ROOT/packaging/tunerd-user.service"
sed "s#%h/.local/share/radeontune#$PREFIX#g" "$SERVICE_SRC" > "$SYSTEMD_USER_DIR/$SERVICE_NAME"
chmod 0644 "$SYSTEMD_USER_DIR/$SERVICE_NAME"
command -v systemctl >/dev/null 2>&1 && systemctl --user daemon-reload >/dev/null 2>&1 || true

# -- desktop file + icon ------------------------------------------------------
# Same shipped .desktop file as install-linux.sh (packaging/
# io.github.radeontune.RadeonTune.desktop); only the Exec= placeholder and
# the launcher path differ between install types.
ICON_SRC="$REPO_ROOT/packaging/radeontune.svg"
if [[ -f "$ICON_SRC" ]]; then
    mkdir -p "$ICON_DIR"
    install -m 0644 "$ICON_SRC" "$ICON_DIR/$ICON_NAME.svg"
    command -v gtk-update-icon-cache >/dev/null 2>&1 && gtk-update-icon-cache -f "$DATA_HOME/icons/hicolor" >/dev/null 2>&1 || true
fi

DESKTOP_SRC="$REPO_ROOT/packaging/io.github.radeontune.RadeonTune.desktop"
mkdir -p "$DESKTOP_DIR"
sed "s#@RADEONTUNE_EXEC@#$PREFIX/venv/bin/python $PREFIX/run.py#" "$DESKTOP_SRC" > "$DESKTOP_DIR/$DESKTOP_NAME"
chmod 0644 "$DESKTOP_DIR/$DESKTOP_NAME"
command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$DESKTOP_DIR" >/dev/null 2>&1 || true

echo "==> done."
echo "    Launch with: $PREFIX/venv/bin/python $PREFIX/run.py --mock"
echo "    (or from the applications menu)"
echo "    To run tunerd --mock as a user-session service instead:"
echo "      systemctl --user enable --now tunerd"
echo "    To remove everything this script installed:"
echo "      $SCRIPT_DIR/install-user.sh --uninstall"
