#!/usr/bin/env bash
# Linux install script for RadeonTune / tunerd (docs/ARCHITECTURE.md
# "Packaging", docs/SAFETY.md S8). Installs into /opt/radeontune, creates a
# venv there, wires up the tunerd systemd service with correct socket group
# perms, and installs a desktop file + icon for the GUI. Must be run as root
# (installs a system service and creates a system group).
#
# Retiring the legacy `r9700-tunerd` daemon is a separate, explicitly opt-in
# transaction (`--handover-legacy`, docs/SAFETY.md S8). It exists because the
# 2026-09-12 OOM happened around exactly that step: the legacy unit's
# ExecStopPost runs `release-hold`, which rewrites the discrete GPU's
# `power/control` back to `auto`; the replacement daemon then failed to start
# and ~18 GB of resident VRAM had to be evicted into system RAM.
#
# The transaction, in this order:
#   1. install a temporary runtime drop-in that clears the legacy unit's
#      ExecStopPost, so stopping it cannot release the hold;
#   2. stop the legacy unit, and verify the dGPU is still held (`on`);
#   3. start tunerd and wait for *both* an active service and the daemon's own
#      eviction-guard readiness probe (daemon/readiness.py);
#   4. only then disable the legacy unit and remove the drop-in.
# Any failure (including an interrupted run) restores or keeps
# `power/control=on`, restarts and verifies the legacy daemon, leaves it
# enabled exactly as it was, removes the drop-in only after that verification,
# and exits non-zero. The rollback is armed on the script's exit path (plus
# INT/TERM/HUP/QUIT), so a Ctrl-C on any command, or a terminal that goes away,
# cannot leave the transaction half-applied. Without the flag, this script
# refuses to continue while a legacy daemon is actually running rather than
# stopping it silently.
#
# Usage: sudo ./packaging/install-linux.sh [--prefix DIR] [--handover-legacy]
#
# Overridable locations and commands (mainly for tests and unusual installs):
#   SYSTEMCTL, SYSTEMD_UNIT_DIR, RUN_SYSTEMD_DIR, STATE_DIR, DESKTOP_DIR,
#   ICON_DIR, SYSFS_ROOT, TUNERD_SOCKET, READINESS_CMD, READINESS_TIMEOUT_S,
#   HANDOVER_TIMEOUT_S, LEGACY_UNIT, NEW_UNIT, PYTHON_BIN

set -euo pipefail

PREFIX="/opt/radeontune"
HANDOVER_LEGACY=0

usage() {
    cat <<'USAGE'
Usage: sudo ./packaging/install-linux.sh [--prefix DIR] [--handover-legacy]

  --prefix DIR        install into DIR instead of /opt/radeontune
  --handover-legacy   retire a running legacy r9700-tunerd.service as a
                      transaction: suppress its release-hold stop hook, keep
                      power/control=on, start tunerd only after the sibling is
                      down, and wait for the replacement's eviction-guard
                      readiness before disabling the legacy unit
  -h, --help          show this help

Environment overrides (defaults in parentheses):
  SYSTEMCTL           (systemctl)          systemctl binary to invoke
  SYSTEMD_UNIT_DIR    (/etc/systemd/system) where tunerd's unit file goes
  RUN_SYSTEMD_DIR     (/run/systemd/system) where the temporary handover
                                            drop-in is written and removed
  STATE_DIR           (/var/lib/tunerd)     daemon state directory
  DESKTOP_DIR         (/usr/share/applications)
  ICON_DIR            (/usr/share/icons/hicolor/scalable/apps)
  SYSFS_ROOT          (/sys)               sysfs root used to read and, only
                                            on rollback, restore power/control
  TUNERD_SOCKET       (/run/tunerd/tunerd.sock) endpoint the readiness probe
                                            connects to
  READINESS_CMD       (<prefix>/venv/bin/python -m daemon.readiness --socket
                       <TUNERD_SOCKET>)    readiness command; exit 0 = ready
  READINESS_TIMEOUT_S (30)                 seconds to wait for readiness
  HANDOVER_TIMEOUT_S  (30)                 seconds to wait for the unit to
                                            become active
  LEGACY_UNIT         (r9700-tunerd.service)
  NEW_UNIT            (tunerd.service)
  PYTHON_BIN          (python3)            interpreter used to build the venv
USAGE
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --prefix)
            PREFIX="$2"
            shift 2
            ;;
        --handover-legacy)
            HANDOVER_LEGACY=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "unknown argument: $1" >&2
            usage >&2
            exit 1
            ;;
    esac
done

SYSTEMCTL="${SYSTEMCTL:-systemctl}"
SYSTEMD_UNIT_DIR="${SYSTEMD_UNIT_DIR:-/etc/systemd/system}"
RUN_SYSTEMD_DIR="${RUN_SYSTEMD_DIR:-/run/systemd/system}"
STATE_DIR="${STATE_DIR:-/var/lib/tunerd}"
DESKTOP_DIR="${DESKTOP_DIR:-/usr/share/applications}"
ICON_DIR="${ICON_DIR:-/usr/share/icons/hicolor/scalable/apps}"
SYSFS_ROOT="${SYSFS_ROOT:-/sys}"
TUNERD_SOCKET="${TUNERD_SOCKET:-/run/tunerd/tunerd.sock}"
READINESS_TIMEOUT_S="${READINESS_TIMEOUT_S:-30}"
HANDOVER_TIMEOUT_S="${HANDOVER_TIMEOUT_S:-30}"
LEGACY_UNIT="${LEGACY_UNIT:-r9700-tunerd.service}"
LEGACY_STATE_PATH="${LEGACY_STATE_PATH:-/run/r9700-tunerd/state}"
NEW_UNIT="${NEW_UNIT:-tunerd.service}"
HANDOVER_DROPIN_NAME="zz-radeontune-handover.conf"

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
    echo "install-linux.sh must be run as root (installs a systemd service and a system group)." >&2
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

warn() {
    echo "warning: $*" >&2
}

# -- shared unit helpers ------------------------------------------------------

unit_is_active() {
    "$SYSTEMCTL" is-active --quiet "$1"
}

unit_is_enabled() {
    "$SYSTEMCTL" is-enabled --quiet "$1" 2>/dev/null
}

# -- legacy handover state ----------------------------------------------------

legacy_was_active=0
legacy_was_enabled=0
new_was_active=0
new_was_enabled=0
handover_started=0
handover_done=0
handover_rollback_ran=0
handover_transaction_created=0
handover_transaction=""
interrupted=0
held_devices=()
handover_gpus=()
dropin_dir="$RUN_SYSTEMD_DIR/$LEGACY_UNIT.d"
dropin_file="$dropin_dir/$HANDOVER_DROPIN_NAME"

# Every sysfs access goes through SYSFS_ROOT: in an install these are the real
# device files, in a test harness a synthetic tree.
snapshot_held_devices() {
    held_devices=()
    handover_gpus=()
    [[ -r "$LEGACY_STATE_PATH" ]] || return 1
    local gpu dev token
    local -a pci_tokens=()
    while IFS= read -r token; do
        [[ "$token" == pci=* ]] && pci_tokens+=("${token#pci=}")
    done < <(tr -s '[:space:]' '\n' < "$LEGACY_STATE_PATH")
    # A legacy state file names exactly one hardware writer.  Selecting the
    # first plausible ID from ambiguous or malformed data could transfer a
    # different GPU's operator hold, so fail before either daemon is touched.
    (( ${#pci_tokens[@]} == 1 )) || return 1
    gpu="${pci_tokens[0]}"
    [[ "$gpu" =~ ^[0-9A-Fa-f]{4}:[0-9A-Fa-f]{2}:[0-9A-Fa-f]{2}\.[0-7]$ ]] || return 1
    dev="$SYSFS_ROOT/bus/pci/devices/$gpu"
    [[ -r "$dev/vendor" && -r "$dev/class" && -r "$dev/power/control" ]] || return 1
    [[ "$(cat "$dev/vendor")" == "0x1002" && "$(cat "$dev/class")" == 0x03* ]] || return 1
    [[ "$(cat "$dev/power/control")" == "on" ]] || return 1
    held_devices=("$dev"); handover_gpus=("$gpu")
}

holds_still_on() {
    local dev
    for dev in "${held_devices[@]}"; do
        [[ "$(cat "$dev/power/control" 2>/dev/null)" == "on" ]] || return 1
    done
    return 0
}

# The only sysfs write this script can perform, and only for a device that was
# already held awake (`on`) before the handover began.
restore_holds() {
    local dev state
    for dev in "${held_devices[@]}"; do
        state="$(cat "$dev/power/control" 2>/dev/null || true)"
        if [[ "$state" != "on" ]]; then
            if printf 'on\n' > "$dev/power/control" 2>/dev/null; then
                warn "restored power/control=on for $(basename "$dev")"
            else
                warn "could not restore power/control=on for $(basename "$dev"): that card is not held awake"
            fi
        fi
    done
}

remove_handover_dropin() {
    if [[ -f "$dropin_file" ]]; then
        rm -f "$dropin_file"
        rmdir "$dropin_dir" 2>/dev/null || true
        "$SYSTEMCTL" daemon-reload || true
        echo "==> removed the temporary handover drop-in $dropin_file"
    fi
}

install_handover_dropin() {
    mkdir -p "$dropin_dir"
    cat > "$dropin_file" <<'DROPIN'
# Temporary drop-in written by radeontune's packaging/install-linux.sh during
# a daemon handover (docs/SAFETY.md S8). It clears this unit's ExecStopPost
# hook so that stopping it cannot run `/usr/local/sbin/r9700-tunerd
# release-hold` and rewrite power/control back to auto before the replacement
# daemon has established its own hold. It is removed when the handover
# finishes, on success or on failure.
[Service]
ExecStopPost=
DROPIN
    chmod 0644 "$dropin_file"
    "$SYSTEMCTL" daemon-reload
    echo "==> installed the temporary handover drop-in $dropin_file (ExecStopPost cleared)"
}

# Fail closed: the guard on the discrete GPU comes back first, then the legacy
# daemon, and only then the cleanup. Never reports a successful handover.
#
# This is the transaction's ONLY rollback body, and it runs at most once: the
# explicit abort below and the EXIT trap armed when the transaction starts both
# end up here, so no exit path can roll back twice, skip a step, or - the
# failure this trap exists for - skip the rollback entirely.
handover_rollback() {
    [[ "$handover_rollback_ran" -eq 0 ]] || return 0
    handover_rollback_ran=1
    # The rollback itself must not be cut short by a second Ctrl-C: ignore the
    # interrupts for its duration (SIGKILL stays available to the operator).
    trap '' INT TERM HUP QUIT
    warn "fail-closed rollback: keeping power/control=on, restoring the legacy daemon, then cleaning up"
    # Never let two hardware writers overlap: stop and verify the replacement
    # before restoring the legacy owner and its hold.
    if [[ "$new_was_active" -eq 0 ]]; then
        "$SYSTEMCTL" stop "$NEW_UNIT" >/dev/null 2>&1 || true
        if unit_is_active "$NEW_UNIT"; then
            warn "$NEW_UNIT is still active; refusing to restart $LEGACY_UNIT"
            return 1
        fi
    fi
    # Revoke only the generation this invocation created. A mismatch means
    # another owner changed state; preserve the hold and refuse to restart the
    # legacy writer rather than guessing which transaction to clear.
    if [[ "$handover_transaction_created" -eq 1 ]] && ! "$PREFIX/venv/bin/python" -m daemon.handover revoke --state-dir "$STATE_DIR" --transaction "$handover_transaction"; then
        warn "could not reconcile handover transaction $handover_transaction; leaving $LEGACY_UNIT stopped and the drop-in in place"
        return 1
    fi
    restore_holds
    if [[ "$legacy_was_active" -eq 1 ]]; then
        if "$SYSTEMCTL" start "$LEGACY_UNIT" >/dev/null 2>&1 && unit_is_active "$LEGACY_UNIT"; then
            echo "==> $LEGACY_UNIT is active again; its hold is restored"
            remove_handover_dropin
        else
            warn "$LEGACY_UNIT did not come back up; leaving $dropin_file in place so a later stop cannot release the hold"
        fi
    else
        remove_handover_dropin
    fi
    if [[ "$new_was_enabled" -eq 0 ]]; then
        "$SYSTEMCTL" disable "$NEW_UNIT" >/dev/null 2>&1 || true
    fi
    warn "no hold was handed over and $NEW_UNIT was not accepted; the legacy daemon is unchanged"
}

handover_abort() {
    warn "handover aborted: $1"
    handover_rollback
    exit 1
}

# The exit path is the interrupt path: a signal that lands anywhere in the
# transaction (Ctrl-C on any command, a terminal or SSH session that goes away,
# a command that fails outside an `if`) leaves through this handler. That is why
# the rollback no longer depends on a flag polled inside the two wait loops.
# `handover_done=1` disarms it; nothing else may end the script while the
# transaction is unfinished.
handover_rollback_on_exit() {
    local status=$?
    if [[ "$handover_started" -ne 1 ]] || [[ "$handover_done" -eq 1 ]]; then
        return 0
    fi
    if [[ "$handover_rollback_ran" -eq 0 ]]; then
        warn "handover did not complete (exit status $status); running the fail-closed rollback"
    fi
    handover_rollback
    if [[ "$status" -eq 0 ]]; then
        exit 1
    fi
    exit "$status"
}

on_signal() {
    interrupted=1
    # Outside the wait loops the flag alone would never be read, so abort here
    # as well: the EXIT trap is the backstop for the paths where this handler
    # does not get to run.
    if [[ "$handover_started" -eq 1 ]] && [[ "$handover_done" -eq 0 ]]; then
        handover_abort "interrupted by a signal"
    fi
}

check_interrupted() {
    [[ "$interrupted" -eq 0 ]] || handover_abort "interrupted by a signal"
}

wait_for_unit_active() {
    local unit="$1" timeout="$2" deadline
    deadline=$(( SECONDS + timeout ))
    while (( SECONDS < deadline )); do
        check_interrupted
        unit_is_active "$unit" && return 0
        sleep 0.5
    done
    return 1
}

wait_for_guard_ready() {
    local deadline out
    deadline=$(( SECONDS + READINESS_TIMEOUT_S ))
    while (( SECONDS < deadline )); do
        check_interrupted
        if out="$("${readiness_argv[@]}" 2>&1)"; then
            echo "==> $out"
            return 0
        fi
        readiness_last_error="$out"
        sleep 0.5
    done
    return 1
}

# -- refuse to stop a running legacy daemon without the opt-in ----------------

if [[ "$HANDOVER_LEGACY" -eq 0 ]] && unit_is_active "$LEGACY_UNIT"; then
    cat >&2 <<EOF
refusing to continue: $LEGACY_UNIT is running and manages the same GPU.

Stopping it without the handover transaction would run its ExecStopPost
release hook and drop the discrete GPU's runtime-PM hold (docs/SAFETY.md S8),
which is how the 2026-09-12 global OOM started. Re-run with
'--handover-legacy' to retire it as a transaction that preserves the hold and
waits for the replacement daemon's eviction-guard readiness.
EOF
    exit 1
fi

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
mkdir -p "$STATE_DIR"
chown root:tunerd "$STATE_DIR"
chmod 0750 "$STATE_DIR"

# -- systemd service --------------------------------------------------------
echo "==> installing systemd unit"
SERVICE_SRC="$REPO_ROOT/packaging/tunerd.service"
SERVICE_DST="$SYSTEMD_UNIT_DIR/$NEW_UNIT"
mkdir -p "$SYSTEMD_UNIT_DIR"
sed "s#/opt/radeontune#$PREFIX#g" "$SERVICE_SRC" > "$SERVICE_DST"
chmod 0644 "$SERVICE_DST"

"$SYSTEMCTL" daemon-reload

# -- legacy daemon handover --------------------------------------------------
READINESS_CMD="${READINESS_CMD:-$PREFIX/venv/bin/python -m daemon.readiness --socket $TUNERD_SOCKET}"
read -r -a readiness_argv <<<"$READINESS_CMD"
readiness_last_error=""

if [[ "$HANDOVER_LEGACY" -eq 1 ]]; then
    # Ctrl-C, a terminal that goes away (SIGHUP) and an explicit kill all take
    # the same route: the handler aborts, and the EXIT trap below catches every
    # other way out of the transaction.
    trap 'on_signal' INT TERM HUP QUIT
    echo "==> handover mode: retiring $LEGACY_UNIT in favour of $NEW_UNIT"
    if unit_is_active "$LEGACY_UNIT"; then legacy_was_active=1; fi
    if unit_is_enabled "$LEGACY_UNIT"; then legacy_was_enabled=1; fi
    if unit_is_active "$NEW_UNIT"; then new_was_active=1; fi
    if unit_is_enabled "$NEW_UNIT"; then new_was_enabled=1; fi
    if [[ "$new_was_active" -eq 1 ]]; then
        warn "$NEW_UNIT is already active; refusing an overlapping handover"
        exit 1
    fi
    if [[ "$legacy_was_active" -eq 1 ]] && ! snapshot_held_devices; then
        warn "active legacy daemon supplied no valid exact GPU evidence at $LEGACY_STATE_PATH"
        exit 1
    fi
    handover_started=1
    trap 'handover_rollback_on_exit' EXIT
    check_interrupted
    if (( ${#held_devices[@]} == 0 )); then
        echo "==> no device currently reports power/control=on; nothing to preserve through the swap"
    else
        echo "==> preserving the hold on: $(basename -a "${held_devices[@]}" | tr '\n' ' ')"
        handover_transaction="$("$PREFIX/venv/bin/python" -m daemon.handover create --state-dir "$STATE_DIR" $(printf ' --gpu %q' "${handover_gpus[@]}"))" || handover_abort "could not create handover transaction"
        [[ "$handover_transaction" =~ ^[0-9a-fA-F-]{36}$ ]] || handover_abort "handover create returned an invalid transaction ID"
        handover_transaction_created=1
    fi

    if [[ "$legacy_was_active" -eq 1 ]]; then
        install_handover_dropin
        if ! "$SYSTEMCTL" stop "$LEGACY_UNIT"; then
            handover_abort "$LEGACY_UNIT could not be stopped"
        fi
        if unit_is_active "$LEGACY_UNIT"; then
            handover_abort "$LEGACY_UNIT is still active after a stop"
        fi
        echo "==> $LEGACY_UNIT is stopped; verifying the dGPU hold survived"
        if holds_still_on; then
            echo "==> power/control is still on for every device that was held before the stop"
        else
            handover_abort "power/control went back to auto while $LEGACY_UNIT was stopped"
        fi
    else
        echo "==> $LEGACY_UNIT is not active; there is no hold to preserve"
    fi
fi

"$SYSTEMCTL" enable "$NEW_UNIT"

if [[ "$handover_started" -eq 1 ]]; then
    # The replacement is started only now, with the sibling inactive.
    if ! "$SYSTEMCTL" start "$NEW_UNIT"; then
        handover_abort "$NEW_UNIT failed to start"
    fi
    if ! wait_for_unit_active "$NEW_UNIT" "$HANDOVER_TIMEOUT_S"; then
        handover_abort "$NEW_UNIT did not become active within ${HANDOVER_TIMEOUT_S}s"
    fi
    echo "==> $NEW_UNIT is active; waiting for its eviction-guard readiness"
    for gpu in "${handover_gpus[@]}"; do readiness_argv+=(--require-gpu "$gpu"); done
    if ! wait_for_guard_ready; then
        handover_abort "$NEW_UNIT did not prove eviction-guard readiness within ${READINESS_TIMEOUT_S}s (${readiness_last_error:-no output})"
    fi
    echo "==> replacement health and eviction-guard readiness verified"

    if [[ "$legacy_was_active" -eq 1 ]] || [[ "$legacy_was_enabled" -eq 1 ]]; then
        if ! "$SYSTEMCTL" disable "$LEGACY_UNIT"; then
            warn "could not disable $LEGACY_UNIT; check 'systemctl status $LEGACY_UNIT'"
        else
            echo "==> $LEGACY_UNIT disabled (retired)"
        fi
    fi
    remove_handover_dropin
    # The transaction is finished only now: the legacy unit is retired and the
    # temporary drop-in is gone. Disarm the rollback before claiming success.
    handover_done=1
    trap - EXIT INT TERM HUP QUIT
    echo "==> handover complete: the hold was preserved and the replacement guard is ready"
else
    "$SYSTEMCTL" restart "$NEW_UNIT" || {
        warn "$NEW_UNIT failed to start; check 'systemctl status $NEW_UNIT' and 'journalctl -u $NEW_UNIT'."
    }
fi

# -- desktop file + icon ----------------------------------------------------
# packaging/io.github.radeontune.RadeonTune.desktop is the single source of
# truth for the shipped desktop entry (also used by install-user.sh and the
# flatpak manifest); we only substitute the Exec= placeholder for this
# install's launcher path so Icon/Name/Categories/etc. never drift.
ICON_SRC="$REPO_ROOT/packaging/radeontune.svg"
ICON_NAME="io.github.radeontune.RadeonTune"
if [[ -f "$ICON_SRC" ]]; then
    mkdir -p "$ICON_DIR"
    install -m 0644 "$ICON_SRC" "$ICON_DIR/$ICON_NAME.svg"
    command -v gtk-update-icon-cache >/dev/null 2>&1 && gtk-update-icon-cache -f /usr/share/icons/hicolor >/dev/null 2>&1 || true
fi

DESKTOP_SRC="$REPO_ROOT/packaging/io.github.radeontune.RadeonTune.desktop"
DESKTOP_NAME="io.github.radeontune.RadeonTune.desktop"
mkdir -p "$DESKTOP_DIR"
sed "s#@RADEONTUNE_EXEC@#$PREFIX/venv/bin/python $PREFIX/run.py#" "$DESKTOP_SRC" > "$DESKTOP_DIR/$DESKTOP_NAME"
chmod 0644 "$DESKTOP_DIR/$DESKTOP_NAME"
command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$DESKTOP_DIR" >/dev/null 2>&1 || true

echo "==> done."
echo "    Launch with: $PREFIX/venv/bin/python $PREFIX/run.py"
echo "    (or from the applications menu, once your session picks up the 'tunerd' group)"
echo "    tunerd service: systemctl status $NEW_UNIT"
