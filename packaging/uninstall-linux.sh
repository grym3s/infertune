#!/usr/bin/env bash
# Linux uninstall script for a system install of RadeonTune / tunerd. It
# undoes exactly what packaging/install-linux.sh does: stop and disable
# tunerd.service, remove its systemd unit, the application tree under
# APP_PREFIX, the runtime directory, the shipped desktop entry and icon, and
# the state directory (unless --keep-data), then remove the invoking user
# from the tunerd group and the group itself when it is empty.
#
# Must be run as root (it removes a systemd service and a system group).
#
# Usage:
#   (as root) ./packaging/uninstall-linux.sh [--prefix DIR] [--dry-run] [--keep-data]
#
# Every system location can be overridden with an environment variable, each
# defaulting to the real path, so the script can be pointed at a throwaway
# tree without touching the real system:
#   APP_PREFIX        (default /opt/radeontune)
#   SYSTEMD_UNIT_DIR  (default /etc/systemd/system)
#   STATE_DIR         (default /var/lib/tunerd)
#   RUNTIME_DIR       (default /run/tunerd)
#   DESKTOP_DIR       (default /usr/share/applications)
#   ICON_DIR          (default /usr/share/icons/hicolor/scalable/apps)
#
# Idempotent: running it twice succeeds. It never invokes sudo, and never
# touches anything outside the paths derived from the settings above.

set -euo pipefail

APP_PREFIX="${APP_PREFIX:-/opt/radeontune}"
SYSTEMD_UNIT_DIR="${SYSTEMD_UNIT_DIR:-/etc/systemd/system}"
STATE_DIR="${STATE_DIR:-/var/lib/tunerd}"
RUNTIME_DIR="${RUNTIME_DIR:-/run/tunerd}"
DESKTOP_DIR="${DESKTOP_DIR:-/usr/share/applications}"
ICON_DIR="${ICON_DIR:-/usr/share/icons/hicolor/scalable/apps}"

SERVICE_NAME="tunerd.service"
GROUP_NAME="tunerd"
DESKTOP_NAME="io.github.radeontune.RadeonTune.desktop"
ICON_NAME="io.github.radeontune.RadeonTune.svg"

DRY_RUN=0
KEEP_DATA=0

REMOVED_ITEMS=()
KEPT_ITEMS=()
SKIPPED_ITEMS=()

mark_removed() { REMOVED_ITEMS+=("$1"); }
mark_kept() { KEPT_ITEMS+=("$1"); }
mark_skipped() { SKIPPED_ITEMS+=("$1"); }

usage() {
    cat <<'USAGE'
Uninstall a system install of RadeonTune / tunerd.

Usage:
  (as root) ./packaging/uninstall-linux.sh [OPTIONS]

Options:
  --prefix DIR   application tree to remove (same meaning as the installer;
                 default: /opt/radeontune, or $APP_PREFIX)
  --dry-run      print exactly what would be removed and change nothing
  --keep-data    keep the daemon state directory (default: /var/lib/tunerd)
  --help         show this help and exit

Environment overrides (each defaults to the real system path):
  APP_PREFIX, SYSTEMD_UNIT_DIR, STATE_DIR, RUNTIME_DIR, DESKTOP_DIR, ICON_DIR

This stops and disables tunerd.service, removes its systemd unit, the
application tree, the runtime and state directories, the desktop entry and
icon, and removes the invoking user (SUDO_USER) and, when it is empty, the
tunerd group.
USAGE
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --prefix)
            if [[ $# -lt 2 ]]; then
                echo "uninstall-linux.sh: --prefix requires a directory argument" >&2
                exit 1
            fi
            APP_PREFIX="$2"
            shift 2
            ;;
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        --keep-data)
            KEEP_DATA=1
            shift
            ;;
        --help|-h)
            usage
            exit 0
            ;;
        *)
            echo "uninstall-linux.sh: unknown argument: $1" >&2
            exit 1
            ;;
    esac
done

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
    echo "uninstall-linux.sh must be run as root (removes a systemd service and the tunerd group)." >&2
    exit 1
fi

# Refuse obviously dangerous values: an override (or a --prefix) must not be
# empty or the filesystem root, so a bad value can never widen what is
# removed beyond what the caller asked for.
require_safe_path() {
    local name="$1" value="$2"
    if [[ -z "$value" || "$value" == "/" ]]; then
        echo "uninstall-linux.sh: refusing to operate on unsafe $name: '$value'" >&2
        exit 1
    fi
}
require_safe_path APP_PREFIX "$APP_PREFIX"
require_safe_path SYSTEMD_UNIT_DIR "$SYSTEMD_UNIT_DIR"
require_safe_path STATE_DIR "$STATE_DIR"
require_safe_path RUNTIME_DIR "$RUNTIME_DIR"
require_safe_path DESKTOP_DIR "$DESKTOP_DIR"
require_safe_path ICON_DIR "$ICON_DIR"

# Remove one path, reporting and classifying it. Tolerates the path already
# being absent (idempotent) and, in --dry-run, only prints what would happen.
rm_path() {
    local path="$1" what="$2"
    if [[ ! -e "$path" && ! -L "$path" ]]; then
        echo "    skipped ($what not present): $path"
        mark_skipped "$what: $path"
        return 0
    fi
    if [[ "$DRY_RUN" -eq 1 ]]; then
        echo "    would remove $what: $path"
        mark_removed "$what: $path"
        return 0
    fi
    rm -rf -- "$path"
    echo "    removed $what: $path"
    mark_removed "$what: $path"
}

echo "==> uninstalling RadeonTune / tunerd (system install)"
if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "    dry run: nothing will be changed"
fi

# -- systemd service ---------------------------------------------------------
UNIT_PATH="$SYSTEMD_UNIT_DIR/$SERVICE_NAME"
if [[ -e "$UNIT_PATH" || -L "$UNIT_PATH" ]]; then
    if [[ "$DRY_RUN" -eq 1 ]]; then
        echo "    would stop $SERVICE_NAME"
        echo "    would disable $SERVICE_NAME"
        echo "    would remove systemd unit: $UNIT_PATH"
        mark_removed "systemd unit: $UNIT_PATH"
    else
        # Guarded so a missing/never-loaded unit is not an error.
        if command -v systemctl >/dev/null 2>&1; then
            systemctl stop "$SERVICE_NAME" >/dev/null 2>&1 || true
            systemctl disable "$SERVICE_NAME" >/dev/null 2>&1 || true
        fi
        rm -f -- "$UNIT_PATH"
        echo "    removed systemd unit: $UNIT_PATH"
        mark_removed "systemd unit: $UNIT_PATH"
    fi
else
    echo "    skipped (systemd unit not present): $UNIT_PATH"
    mark_skipped "systemd unit: $UNIT_PATH"
fi

if [[ "$DRY_RUN" -eq 0 ]] && command -v systemctl >/dev/null 2>&1; then
    systemctl daemon-reload >/dev/null 2>&1 || true
fi

# -- application tree --------------------------------------------------------
rm_path "$APP_PREFIX" "application tree"

# -- runtime directory -------------------------------------------------------
rm_path "$RUNTIME_DIR" "runtime directory"

# -- desktop entry + icon ----------------------------------------------------
rm_path "$DESKTOP_DIR/$DESKTOP_NAME" "desktop entry"
rm_path "$ICON_DIR/$ICON_NAME" "icon"

if [[ "$DRY_RUN" -eq 0 ]]; then
    if command -v update-desktop-database >/dev/null 2>&1; then
        update-desktop-database "$DESKTOP_DIR" >/dev/null 2>&1 || true
    fi
    # ICON_DIR is <theme>/scalable/apps, and gtk-update-icon-cache wants the
    # theme root (<theme>), i.e. two levels up.
    ICON_THEME_DIR="$(dirname "$(dirname "$ICON_DIR")")"
    if command -v gtk-update-icon-cache >/dev/null 2>&1; then
        gtk-update-icon-cache -f "$ICON_THEME_DIR" >/dev/null 2>&1 || true
    fi
fi

# -- state directory ---------------------------------------------------------
if [[ "$KEEP_DATA" -eq 1 ]]; then
    if [[ -e "$STATE_DIR" || -L "$STATE_DIR" ]]; then
        echo "    kept state directory (--keep-data): $STATE_DIR"
        mark_kept "state directory: $STATE_DIR"
    else
        echo "    skipped (state directory not present): $STATE_DIR"
        mark_skipped "state directory: $STATE_DIR"
    fi
else
    rm_path "$STATE_DIR" "state directory"
fi

# -- tunerd group / invoking user -------------------------------------------
# Remove the invoking user (from SUDO_USER) from the tunerd group, then
# remove the group itself only when no members remain. We read the member
# list once and print what we found; groupdel independently refuses to
# delete a group that is still a user's primary group, so a group that is
# genuinely in use is never removed.
INVOKING_USER="${SUDO_USER:-}"
GROUP_LINE=""
if command -v getent >/dev/null 2>&1; then
    GROUP_LINE="$(getent group "$GROUP_NAME" 2>/dev/null || true)"
fi

if [[ -z "$GROUP_LINE" ]]; then
    echo "    skipped (group '$GROUP_NAME' does not exist)"
    mark_skipped "group: $GROUP_NAME (does not exist)"
else
    MEMBERS="$(printf '%s\n' "$GROUP_LINE" | cut -d: -f4 || true)"
    echo "    group '$GROUP_NAME' members: ${MEMBERS:-<none>}"

    if [[ -n "$INVOKING_USER" && "$INVOKING_USER" != "root" ]] \
        && printf '%s' ",$MEMBERS," | grep -qF ",$INVOKING_USER,"; then
        if [[ "$DRY_RUN" -eq 1 ]]; then
            echo "    would remove user '$INVOKING_USER' from group '$GROUP_NAME'"
        elif command -v gpasswd >/dev/null 2>&1; then
            gpasswd -d "$INVOKING_USER" "$GROUP_NAME" >/dev/null 2>&1 || true
            echo "    removed user '$INVOKING_USER' from group '$GROUP_NAME'"
        fi
    elif [[ -n "$INVOKING_USER" && "$INVOKING_USER" != "root" ]]; then
        echo "    user '$INVOKING_USER' is not a member of group '$GROUP_NAME'"
    fi

    # Members that would remain once the invoking user is gone.
    REMAINING=()
    IFS=',' read -r -a MEMBER_LIST <<< "$MEMBERS"
    for member in "${MEMBER_LIST[@]}"; do
        [[ -z "$member" ]] && continue
        if [[ -n "$INVOKING_USER" && "$member" == "$INVOKING_USER" ]]; then
            continue
        fi
        REMAINING+=("$member")
    done

    if [[ ${#REMAINING[@]} -eq 0 ]]; then
        if [[ "$DRY_RUN" -eq 1 ]]; then
            echo "    would remove group '$GROUP_NAME' (no members remain)"
            mark_removed "group: $GROUP_NAME"
        elif command -v groupdel >/dev/null 2>&1 && groupdel "$GROUP_NAME" >/dev/null 2>&1; then
            echo "    removed group '$GROUP_NAME'"
            mark_removed "group: $GROUP_NAME"
        else
            echo "    kept group '$GROUP_NAME' (groupdel failed or is unavailable; it may still be in use)"
            mark_kept "group: $GROUP_NAME (still in use)"
        fi
    else
        echo "    kept group '$GROUP_NAME' (still has members: ${REMAINING[*]})"
        mark_kept "group: $GROUP_NAME (members: ${REMAINING[*]})"
    fi
fi

# -- summary -----------------------------------------------------------------
echo "==> summary"
if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "    dry run: no changes were made"
fi
if [[ ${#REMOVED_ITEMS[@]} -gt 0 ]]; then
    if [[ "$DRY_RUN" -eq 1 ]]; then
        echo "    would remove:"
    else
        echo "    removed:"
    fi
    for item in "${REMOVED_ITEMS[@]}"; do
        echo "      - $item"
    done
else
    echo "    removed: (nothing)"
fi
if [[ ${#KEPT_ITEMS[@]} -gt 0 ]]; then
    echo "    kept:"
    for item in "${KEPT_ITEMS[@]}"; do
        echo "      - $item"
    done
else
    echo "    kept: (nothing)"
fi
if [[ ${#SKIPPED_ITEMS[@]} -gt 0 ]]; then
    echo "    skipped:"
    for item in "${SKIPPED_ITEMS[@]}"; do
        echo "      - $item"
    done
else
    echo "    skipped: (nothing)"
fi

if [[ "$KEEP_DATA" -eq 1 ]]; then
    echo "==> state directory kept at $STATE_DIR (--keep-data)"
fi

echo "==> done."
