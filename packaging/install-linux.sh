#!/usr/bin/env bash
# Linux install script for RadeonTune / tunerd (docs/ARCHITECTURE.md
# "Packaging", docs/SAFETY.md S8). Installs a validated version under
# /opt/radeontune/releases, atomically switches current after creating its
# venv, and wires up the tunerd systemd service with correct socket group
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
# Usage: sudo ./packaging/install-linux.sh --release-stage DIR --version VERSION
#        [--prefix DIR] [--handover-legacy]
# Developer-only mutable source install: sudo ./packaging/install-linux.sh --source-dev
#
# Overridable locations and commands (mainly for tests and unusual installs):
#   SYSTEMCTL, SYSTEMD_UNIT_DIR, RUN_SYSTEMD_DIR, STATE_DIR, DESKTOP_DIR,
#   ICON_DIR, SYSFS_ROOT, TUNERD_SOCKET, READINESS_CMD, READINESS_TIMEOUT_S,
#   HANDOVER_TIMEOUT_S, LEGACY_UNIT, NEW_UNIT, PYTHON_BIN, COORDINATOR_PYTHON

set -euo pipefail

PREFIX="/opt/radeontune"
HANDOVER_LEGACY=0
RELEASE_STAGE=""
RELEASE_VERSION=""
SOURCE_DEV=0

usage() {
    cat <<'USAGE'
Usage: sudo ./packaging/install-linux.sh --release-stage DIR --version VERSION [--prefix DIR] [--handover-legacy]

  --prefix DIR        install into DIR instead of /opt/radeontune
  --release-stage DIR verified release source tree with build-manifest.json
  --version VERSION   version declared in the release manifest
  --source-dev        explicitly use the old mutable source-tree developer install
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
  READINESS_CMD       (<prefix>/current/venv/bin/python -m daemon.readiness --socket
                       <TUNERD_SOCKET>)    readiness command; exit 0 = ready
  READINESS_TIMEOUT_S (30)                 seconds to wait for readiness
  HANDOVER_TIMEOUT_S  (30)                 seconds to wait for the unit to
                                            become active
  LEGACY_UNIT         (r9700-tunerd.service)
  NEW_UNIT            (tunerd.service)
  PYTHON_BIN          (python3.12 for releases) interpreter used to build the venv
  COORDINATOR_PYTHON  (python3)            interpreter used to run release coordinator
  SANDBOX_ROOT        (unset)              require every overridden path below this root
USAGE
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --prefix)
            PREFIX="$2"
            shift 2
            ;;
        --handover-legacy)
            # Ship-path decision 2026-10-01: the Python tunerd is deprecated
            # as a hardware writer; handover against a live box requires an
            # explicit opt-in. See docs/SAFETY.md (Ship-path decision).
            [[ "${LEGACY_PYTHON_TUNERD:-}" == "1" ]] || {
                echo "--handover-legacy requires LEGACY_PYTHON_TUNERD=1 (the Python tunerd is deprecated for hardware writes; the ship daemon is Rust infertuned)" >&2; exit 1; }
            HANDOVER_LEGACY=1
            shift
            ;;
        --release-stage)
            [[ $# -ge 2 ]] || { echo "--release-stage requires a directory" >&2; exit 1; }
            RELEASE_STAGE="$2"
            shift 2
            ;;
        --version)
            [[ $# -ge 2 ]] || { echo "--version requires a value" >&2; exit 1; }
            RELEASE_VERSION="$2"
            shift 2
            ;;
        --source-dev)
            SOURCE_DEV=1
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

if [[ "$SOURCE_DEV" -eq 1 ]]; then
    [[ -z "$RELEASE_STAGE" && -z "$RELEASE_VERSION" ]] || { echo "--source-dev cannot be combined with release options" >&2; exit 1; }
else
    [[ -n "$RELEASE_STAGE" && -n "$RELEASE_VERSION" ]] || { echo "release install requires --release-stage and --version" >&2; exit 1; }
fi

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
if [[ -z "$PREFIX" || "$PREFIX" == "/" ]]; then
    echo "unsafe install prefix: '$PREFIX'" >&2
    exit 1
fi

if [[ -n "${SANDBOX_ROOT:-}" ]]; then
    sandbox_base="$(realpath -m -- "$SANDBOX_ROOT")"
    if [[ "$sandbox_base" != /tmp/* && "$sandbox_base" != /var/tmp/* ]]; then
        echo "SANDBOX_ROOT must name an isolated test root under /tmp or /var/tmp" >&2
        exit 1
    fi
    for target in "$PREFIX" "$SYSTEMD_UNIT_DIR" "$RUN_SYSTEMD_DIR" "$STATE_DIR" "$DESKTOP_DIR" "$ICON_DIR" "$SYSFS_ROOT" "$LEGACY_STATE_PATH" "$TUNERD_SOCKET"; do
        resolved="$(realpath -m -- "$target")"
        if [[ "$resolved" != "$sandbox_base" && "$resolved" != "$sandbox_base/"* ]]; then
            echo "sandbox path escapes root: $target" >&2
            exit 1
        fi
    done
fi

# The lock contains CPython 3.12 manylinux_2_28 x86_64 wheels. Resolve the
# release interpreter before even querying either service or reading sysfs.
trusted_root_executable() {
    local path="$1" parent owner mode
    path="$(realpath -e -- "$path" 2>/dev/null)" || return 1
    [[ -f "$path" && -x "$path" ]] || return 1
    parent="$path"
    while :; do
        owner="$(stat -Lc '%u' -- "$parent")" || return 1
        mode="$(stat -Lc '%a' -- "$parent")" || return 1
        [[ "$owner" == "0" ]] || return 1
        (( (8#$mode & 8#022) == 0 )) || return 1
        [[ "$parent" == "/" ]] && break
        parent="$(dirname -- "$parent")"
    done
}

if [[ "$SOURCE_DEV" -eq 1 ]]; then
    PYTHON_BIN="${PYTHON_BIN:-python3}"
else
    selected_python=""
    if [[ -n "${PYTHON_BIN:-}" ]]; then
        selected_python="$(command -v -- "$PYTHON_BIN" 2>/dev/null)" || {
            echo "PYTHON_BIN is not executable: $PYTHON_BIN" >&2
            exit 1
        }
        selected_python="$(realpath -e -- "$selected_python")" || exit 1
        if [[ -n "${SANDBOX_ROOT:-}" && "$selected_python" == "$sandbox_base/"* ]]; then
            : # An isolated fake-system test may inject its own interpreter.
        elif ! trusted_root_executable "$selected_python"; then
            echo "Untrusted PYTHON_BIN: select a root-owned interpreter whose path is not group- or world-writable" >&2
            exit 1
        fi
    else
        system_python="$(command -v python3.12 2>/dev/null || true)"
        [[ -z "$system_python" ]] || system_python="$(realpath -e -- "$system_python" 2>/dev/null || true)"
        if [[ -n "$system_python" ]] && trusted_root_executable "$system_python"; then
            selected_python="$system_python"
        else
            uv_bin="$(command -v uv 2>/dev/null || true)"
            [[ -z "$uv_bin" ]] || uv_bin="$(realpath -e -- "$uv_bin" 2>/dev/null || true)"
            if [[ -n "$uv_bin" ]] && trusted_root_executable "$uv_bin"; then
                uv_python="$("$uv_bin" python find 3.12 2>/dev/null || true)"
                [[ -z "$uv_python" ]] || uv_python="$(realpath -e -- "$uv_python" 2>/dev/null || true)"
                if [[ -n "$uv_python" ]] && trusted_root_executable "$uv_python"; then
                    selected_python="$uv_python"
                fi
            fi
        fi
        if [[ -z "$selected_python" ]]; then
            echo "No trusted system CPython 3.12 found. Install Python 3.12 in a root-owned runtime, or set PYTHON_BIN explicitly to a reviewed CPython 3.12 interpreter." >&2
            exit 1
        fi
    fi
    identity="$("$selected_python" -c 'import platform,sys; libc,version=platform.libc_ver(); print(sys.implementation.name, f"{sys.version_info.major}.{sys.version_info.minor}", sys.platform, platform.machine().lower(), libc, version)' 2>/dev/null)" || {
        echo "Cannot run selected release interpreter: $selected_python" >&2
        exit 1
    }
    read -r implementation py_version py_platform machine libc libc_version extra <<< "$identity"
    if [[ "$implementation" != "cpython" || "$py_version" != "3.12" || "$py_platform" != "linux" || "$machine" != "x86_64" || "$libc" != "glibc" || -n "${extra:-}" || ! "$libc_version" =~ ^([0-9]+)\.([0-9]+)$ ]]; then
        echo "Release lock requires CPython 3.12 on Linux x86_64 with glibc >= 2.28; selected interpreter reported: $identity" >&2
        exit 1
    fi
    libc_major="${BASH_REMATCH[1]}"
    libc_minor="${BASH_REMATCH[2]}"
    if (( libc_major < 2 || (libc_major == 2 && libc_minor < 28) )); then
        echo "Release lock requires CPython 3.12 on Linux x86_64 with glibc >= 2.28; selected interpreter reported: $identity" >&2
        exit 1
    fi
    PYTHON_BIN="$selected_python"
fi

if [[ "$SOURCE_DEV" -eq 0 ]]; then
    COORDINATOR_PYTHON="${COORDINATOR_PYTHON:-python3}"
    coordinator_python_path="$(command -v -- "$COORDINATOR_PYTHON" 2>/dev/null)" || {
        echo "COORDINATOR_PYTHON is not executable: $COORDINATOR_PYTHON" >&2
        exit 1
    }
    coordinator_python_path="$(realpath -e -- "$coordinator_python_path")" || exit 1
    if [[ -n "${SANDBOX_ROOT:-}" && "$coordinator_python_path" == "$sandbox_base/"* ]]; then
        : # An isolated fake-system test may inject its own interpreter.
    elif ! trusted_root_executable "$coordinator_python_path"; then
        echo "Untrusted COORDINATOR_PYTHON: select a root-owned interpreter whose path is not group- or world-writable" >&2
        exit 1
    fi
    COORDINATOR_PYTHON="$coordinator_python_path"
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
release_unit_backup=""
release_unit_had=0
release_unit_restored=0
release_new_was_enabled=0
release_done=0
release_activation_attempted=0
release_activation_succeeded=0
release_prepared=0
release_unit_written=0
release_assets_backup=""
release_assets_restored=0
release_icon_had=0
release_desktop_had=0
release_icon_written=0
release_desktop_written=0

backup_release_assets() {
    release_assets_backup="$(mktemp -d "$SYSTEMD_UNIT_DIR/.radeontune-assets.XXXXXX")"
    if [[ -e "$ICON_DST" || -L "$ICON_DST" ]]; then
        [[ ! -d "$ICON_DST" ]] || { echo "icon destination is a directory: $ICON_DST" >&2; return 1; }
        cp -a -- "$ICON_DST" "$release_assets_backup/icon"
        release_icon_had=1
    fi
    if [[ -e "$DESKTOP_DST" || -L "$DESKTOP_DST" ]]; then
        [[ ! -d "$DESKTOP_DST" ]] || { echo "desktop destination is a directory: $DESKTOP_DST" >&2; return 1; }
        cp -a -- "$DESKTOP_DST" "$release_assets_backup/desktop"
        release_desktop_had=1
    fi
}

restore_release_assets() {
    [[ "$SOURCE_DEV" -eq 0 && "$release_assets_restored" -eq 0 && -n "$release_assets_backup" ]] || return 0
    if [[ "$release_activation_attempted" -eq 1 && -f "$PREFIX/last-receipt.json" ]] && grep -q '"status": "recovery_failed"' "$PREFIX/last-receipt.json"; then
        warn "release recovery failed; preserving installed assets and their backups for operator recovery"
        return 1
    fi
    release_assets_restored=1
    local failed=0
    if [[ "$release_icon_written" -eq 1 ]]; then
        if ! rm -f -- "$ICON_DST"; then
            warn "could not remove failed icon $ICON_DST"
            failed=1
        elif [[ "$release_icon_had" -eq 1 ]] && ! cp -a -- "$release_assets_backup/icon" "$ICON_DST"; then
            warn "could not restore prior icon $ICON_DST from $release_assets_backup"
            failed=1
        fi
        command -v gtk-update-icon-cache >/dev/null 2>&1 && gtk-update-icon-cache -f /usr/share/icons/hicolor >/dev/null 2>&1 || true
    fi
    if [[ "$release_desktop_written" -eq 1 ]]; then
        if ! rm -f -- "$DESKTOP_DST"; then
            warn "could not remove failed desktop entry $DESKTOP_DST"
            failed=1
        elif [[ "$release_desktop_had" -eq 1 ]] && ! cp -a -- "$release_assets_backup/desktop" "$DESKTOP_DST"; then
            warn "could not restore prior desktop entry $DESKTOP_DST from $release_assets_backup"
            failed=1
        fi
        command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$DESKTOP_DIR" >/dev/null 2>&1 || true
    fi
    if [[ "$failed" -eq 0 ]]; then
        rm -rf -- "$release_assets_backup"
        release_assets_backup=""
    fi
    return "$failed"
}

discard_unactivated_release() {
    [[ "$SOURCE_DEV" -eq 0 && "$release_prepared" -eq 1 && "$release_activation_attempted" -eq 0 ]] || return 0
    local release_dir="$PREFIX/releases/$RELEASE_VERSION"
    if [[ -L "$PREFIX/current" && "$(readlink -- "$PREFIX/current")" == "releases/$RELEASE_VERSION" ]]; then
        warn "refusing to discard the release selected by current"
        return 1
    fi
    rm -rf -- "$release_dir"
    release_prepared=0
}

restore_release_unit() {
    [[ "$SOURCE_DEV" -eq 0 && "$release_unit_restored" -eq 0 ]] || return 0
    if [[ "$release_unit_written" -eq 0 ]]; then
        [[ -z "$release_unit_backup" ]] || rm -f -- "$release_unit_backup"
        return 0
    fi
    if [[ "$release_activation_attempted" -eq 1 && -f "$PREFIX/last-receipt.json" ]] && grep -q '"status": "recovery_failed"' "$PREFIX/last-receipt.json"; then
        warn "release recovery failed; preserving the current unit and release files for operator recovery"
        return 1
    fi
    release_unit_restored=1
    if [[ "$release_unit_had" -eq 1 ]]; then
        cp -a "$release_unit_backup" "$SERVICE_DST"
    else
        rm -f -- "$SERVICE_DST"
    fi
    [[ -z "$release_unit_backup" ]] || rm -f -- "$release_unit_backup"
    "$SYSTEMCTL" daemon-reload >/dev/null 2>&1 || true
    if [[ "$release_new_was_enabled" -eq 0 ]]; then
        "$SYSTEMCTL" disable "$NEW_UNIT" >/dev/null 2>&1 || true
    fi
}

release_rollback_on_exit() {
    local status=$?
    if [[ "$SOURCE_DEV" -eq 0 && "$release_done" -eq 0 ]]; then
        warn "release install did not complete (exit status $status); restoring the prior state"
        restore_release_assets || true
        restore_release_unit
        discard_unactivated_release
        [[ "$status" -ne 0 ]] || exit 1
    fi
}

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
    if [[ "$handover_transaction_created" -eq 1 ]] && ! "$HANDOVER_PYTHON" -m daemon.handover revoke --state-dir "$STATE_DIR" --transaction "$handover_transaction"; then
        warn "could not reconcile handover transaction $handover_transaction; leaving $LEGACY_UNIT stopped and the drop-in in place"
        return 1
    fi
    if [[ "$SOURCE_DEV" -eq 0 && "$release_activation_succeeded" -eq 1 ]]; then
        if ! "$COORDINATOR_PYTHON" "$RELEASE_COORDINATOR" abort-handover "${release_args[@]}" --reason "required handover guard was not ready"; then
            warn "could not restore the previous current link; keeping $LEGACY_UNIT stopped"
            restore_holds
            return 1
        fi
    fi
    restore_release_assets || true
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
    restore_release_unit
    discard_unactivated_release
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

if [[ "$SOURCE_DEV" -eq 1 ]]; then
    echo "==> installing mutable RadeonTune source from $REPO_ROOT into $PREFIX"
else
    echo "==> installing RadeonTune release $RELEASE_VERSION from $RELEASE_STAGE into $PREFIX"
fi

RELEASE_COORDINATOR="$REPO_ROOT/packaging/release/coordinator.py"
release_args=(--prefix "$PREFIX" --version "$RELEASE_VERSION" --systemctl "$SYSTEMCTL" --unit "$NEW_UNIT" --socket "$TUNERD_SOCKET" --python "$PYTHON_BIN" --health-timeout "$READINESS_TIMEOUT_S")
if [[ -n "${SANDBOX_ROOT:-}" ]]; then release_args+=(--sandbox-root "$SANDBOX_ROOT"); fi
if [[ -n "${READINESS_CMD:-}" ]]; then release_args+=(--readiness-command "$READINESS_CMD"); fi
if [[ "$SOURCE_DEV" -eq 0 ]]; then
    # Bootstrap scripts run with root privileges. Require this checkout's
    # installer, verifier, and prepare coordinator to match the staged release
    # byte for byte before executing either Python delivery script.
    for bootstrap_file in packaging/install-linux.sh tools/verify_release.py packaging/release/coordinator.py; do
        staged_bootstrap="$RELEASE_STAGE/$bootstrap_file"
        if [[ ! -f "$staged_bootstrap" || -L "$staged_bootstrap" ]] || ! cmp -s -- "$REPO_ROOT/$bootstrap_file" "$staged_bootstrap"; then
            echo "release stage differs from trusted installer checkout: $bootstrap_file" >&2
            exit 1
        fi
    done
    echo "==> verifying complete release stage $RELEASE_STAGE"
    if [[ -n "${SANDBOX_ROOT:-}" && -n "${RELEASE_VERIFY_CMD:-}" ]]; then
        # Fake-system tests use a small stage and an injected verifier. A real
        # install always runs the trusted full verifier below.
        verifier_path="$(realpath -e -- "$RELEASE_VERIFY_CMD")"
        [[ "$verifier_path" == "$sandbox_base/"* && -x "$verifier_path" ]] || {
            echo "sandbox release verifier must be an executable inside SANDBOX_ROOT" >&2
            exit 1
        }
        "$verifier_path" "$RELEASE_STAGE"
    else
        "$COORDINATOR_PYTHON" "$REPO_ROOT/tools/verify_release.py" --no-selftest "$RELEASE_STAGE"
    fi
    echo "==> validating and preparing release $RELEASE_VERSION before touching the old service"
    "$COORDINATOR_PYTHON" "$RELEASE_COORDINATOR" prepare --stage "$RELEASE_STAGE" "${release_args[@]}"
    release_prepared=1
    trap 'release_rollback_on_exit' EXIT
    prepared_release="$PREFIX/releases/$RELEASE_VERSION"
    for delivery_file in packaging/release/coordinator.py packaging/tunerd.service packaging/radeontune.svg packaging/io.github.radeontune.RadeonTune.desktop; do
        [[ -f "$prepared_release/$delivery_file" && ! -L "$prepared_release/$delivery_file" ]] || {
            echo "verified release is missing delivery file: $delivery_file" >&2
            exit 1
        }
    done
    RELEASE_COORDINATOR="$prepared_release/packaging/release/coordinator.py"
    HANDOVER_PYTHON="$PREFIX/releases/$RELEASE_VERSION/venv/bin/python"
else
    echo "warning: --source-dev uses a mutable, non-release install" >&2
    HANDOVER_PYTHON="$PREFIX/venv/bin/python"
fi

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

# -- source developer install only ---------------------------------------
if [[ "$SOURCE_DEV" -eq 1 ]]; then
    mkdir -p "$PREFIX"
    echo "==> copying application files"
    for item in client daemon shared docs run.py pyproject.toml requirements.txt README.md LICENSE; do
        if [[ -e "$REPO_ROOT/$item" ]]; then
            rm -rf "${PREFIX:?}/$item"
            cp -a "$REPO_ROOT/$item" "$PREFIX/$item"
        fi
    done
    echo "==> creating venv at $PREFIX/venv with $PYTHON_BIN"
    "$PYTHON_BIN" -m venv "$PREFIX/venv"
    "$PREFIX/venv/bin/pip" install --upgrade pip >/dev/null
    "$PREFIX/venv/bin/pip" install -r "$PREFIX/requirements.txt"
    "$PREFIX/venv/bin/pip" install "$PREFIX"
fi

# -- runtime state dir ----------------------------------------------------
mkdir -p "$STATE_DIR"
chown root:tunerd "$STATE_DIR"
chmod 0750 "$STATE_DIR"

# -- systemd service --------------------------------------------------------
echo "==> installing systemd unit"
if [[ "$SOURCE_DEV" -eq 0 ]]; then
    SERVICE_SRC="$prepared_release/packaging/tunerd.service"
else
    SERVICE_SRC="$REPO_ROOT/packaging/tunerd.service"
fi
SERVICE_DST="$SYSTEMD_UNIT_DIR/$NEW_UNIT"
mkdir -p "$SYSTEMD_UNIT_DIR"
if [[ "$SOURCE_DEV" -eq 0 ]]; then
    if unit_is_enabled "$NEW_UNIT"; then release_new_was_enabled=1; fi
    release_unit_backup="$(mktemp "$SYSTEMD_UNIT_DIR/.radeontune-unit.XXXXXX")"
    if [[ -e "$SERVICE_DST" ]]; then
        cp -a "$SERVICE_DST" "$release_unit_backup"
        release_unit_had=1
    fi
fi
release_unit_written=1
if [[ "$SOURCE_DEV" -eq 1 ]]; then
    sed "s#/opt/radeontune/current#$PREFIX#g" "$SERVICE_SRC" > "$SERVICE_DST"
else
    sed "s#/opt/radeontune/current#$PREFIX/current#g" "$SERVICE_SRC" > "$SERVICE_DST"
fi
chmod 0644 "$SERVICE_DST"

"$SYSTEMCTL" daemon-reload

# -- desktop file + icon ----------------------------------------------------
# Finish fallible asset writes before switching current or stopping either
# hardware owner. These launch through current once the release is activated.
ICON_NAME="io.github.radeontune.RadeonTune"
DESKTOP_NAME="io.github.radeontune.RadeonTune.desktop"
ICON_DST="$ICON_DIR/$ICON_NAME.svg"
DESKTOP_DST="$DESKTOP_DIR/$DESKTOP_NAME"
if [[ "$SOURCE_DEV" -eq 0 ]]; then
    backup_release_assets
fi
if [[ "$SOURCE_DEV" -eq 0 ]]; then
    ICON_SRC="$prepared_release/packaging/radeontune.svg"
else
    ICON_SRC="$REPO_ROOT/packaging/radeontune.svg"
fi
if [[ -f "$ICON_SRC" ]]; then
    mkdir -p "$ICON_DIR"
    if [[ "$SOURCE_DEV" -eq 0 ]]; then release_icon_written=1; fi
    install -m 0644 "$ICON_SRC" "$ICON_DST"
    command -v gtk-update-icon-cache >/dev/null 2>&1 && gtk-update-icon-cache -f /usr/share/icons/hicolor >/dev/null 2>&1 || true
fi

if [[ "$SOURCE_DEV" -eq 0 ]]; then
    DESKTOP_SRC="$prepared_release/packaging/io.github.radeontune.RadeonTune.desktop"
else
    DESKTOP_SRC="$REPO_ROOT/packaging/io.github.radeontune.RadeonTune.desktop"
fi
mkdir -p "$DESKTOP_DIR"
if [[ "$SOURCE_DEV" -eq 1 ]]; then
    DESKTOP_EXEC="$PREFIX/venv/bin/python $PREFIX/run.py"
else
    DESKTOP_EXEC="$PREFIX/current/venv/bin/python $PREFIX/current/run.py"
fi
if [[ "$SOURCE_DEV" -eq 0 ]]; then release_desktop_written=1; fi
sed "s#@RADEONTUNE_EXEC@#$DESKTOP_EXEC#" "$DESKTOP_SRC" > "$DESKTOP_DST"
chmod 0644 "$DESKTOP_DST"
command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$DESKTOP_DIR" >/dev/null 2>&1 || true

# -- legacy daemon handover --------------------------------------------------
if [[ "$SOURCE_DEV" -eq 1 ]]; then
    READINESS_CMD="${READINESS_CMD:-$PREFIX/venv/bin/python -m daemon.readiness --socket $TUNERD_SOCKET}"
else
    READINESS_CMD="${READINESS_CMD:-$PREFIX/current/venv/bin/python -m daemon.readiness --socket $TUNERD_SOCKET}"
fi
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
        handover_transaction="$("$HANDOVER_PYTHON" -m daemon.handover create --state-dir "$STATE_DIR" $(printf ' --gpu %q' "${handover_gpus[@]}"))" || handover_abort "could not create handover transaction"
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
    if [[ "$SOURCE_DEV" -eq 1 ]]; then
        "$SYSTEMCTL" start "$NEW_UNIT" || handover_abort "$NEW_UNIT failed to start"
    else
        release_activation_attempted=1
        if ! "$COORDINATOR_PYTHON" "$RELEASE_COORDINATOR" activate "${release_args[@]}"; then
            handover_abort "$NEW_UNIT failed to start"
        fi
        release_activation_succeeded=1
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
            handover_abort "could not disable $LEGACY_UNIT"
        fi
        if unit_is_enabled "$LEGACY_UNIT"; then
            handover_abort "$LEGACY_UNIT remains enabled after disable"
        fi
        echo "==> $LEGACY_UNIT disabled (retired)"
    fi
    remove_handover_dropin
    # The transaction is finished only now: the legacy unit is retired and the
    # temporary drop-in is gone. Disarm the rollback before claiming success.
    handover_done=1
    trap - EXIT INT TERM HUP QUIT
    echo "==> handover complete: the hold was preserved and the replacement guard is ready" || true
else
    if [[ "$SOURCE_DEV" -eq 1 ]]; then
        "$SYSTEMCTL" restart "$NEW_UNIT" || {
            warn "$NEW_UNIT failed to start; check 'systemctl status $NEW_UNIT' and 'journalctl -u $NEW_UNIT'."
        }
    else
        release_activation_attempted=1
        "$COORDINATOR_PYTHON" "$RELEASE_COORDINATOR" activate "${release_args[@]}" || {
            warn "$NEW_UNIT failed release health; current link and service were restored."
            exit 1
        }
    fi
fi

release_done=1
if [[ "$SOURCE_DEV" -eq 0 ]]; then
    if [[ -n "$release_unit_backup" ]] && ! rm -f -- "$release_unit_backup"; then
        warn "could not remove temporary unit backup $release_unit_backup" || true
    fi
    if [[ -n "$release_assets_backup" ]] && ! rm -rf -- "$release_assets_backup"; then
        warn "could not remove temporary asset backup $release_assets_backup" || true
    fi
    trap - EXIT
fi
echo "==> done." || true
echo "    Launch with: $DESKTOP_EXEC" || true
echo "    (or from the applications menu, once your session picks up the 'tunerd' group)" || true
echo "    tunerd service: systemctl status $NEW_UNIT" || true
