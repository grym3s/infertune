"""TrayController: an optional system tray presence for RadeonTune.

The tray shows the GPU's tuning state at a glance (a plain-text tooltip) and
lets the user switch profiles without opening the main window. It never
touches the daemon and never applies anything itself: every user action is
reported as a Qt signal, so the shell decides what to do (see rule 4 of the
tray brief).

Design notes:

* Availability is decided once, at construction, from an injectable source
  (`tray_available`), defaulting to `QSystemTrayIcon.isSystemTrayAvailable()`.
  The icon pixmap source is likewise injectable (`icon_factory`), defaulting
  to a function returning the running application's window icon.
* A missing tray is a normal, expected condition, never an error: `start()`
  returns False, `available` is False, and everything still works (status,
  profiles and tooltip are kept in memory) so the controller is useful and
  testable on a headless/offscreen machine.
* `start()` is idempotent and `stop()` is safe before start and safe twice.
* `tooltip_text()` is plain text only (no emoji, no colour, no markup),
  renders every unknown field as the word ``unknown`` rather than a zero or
  an empty string, and never raises.
"""

from __future__ import annotations

import logging
from typing import Callable, Iterable

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QAction, QIcon
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

log = logging.getLogger("client.tray")

#: Rendered in place of any field the controller has not been told about.
UNKNOWN = "unknown"

#: Hard ceiling for `tooltip_text()`. Tray tooltips vary wildly across
#: desktops; the summary is naturally far shorter than this, and the guard
#: only exists so an oddly long GPU id can never produce an unreadable blob.
TOOLTIP_MAX_CHARS = 384


def _application_icon() -> QIcon:
    """Default icon factory: the running application's window icon, or a
    null QIcon when there is no application (never raises)."""
    try:
        app = QApplication.instance()
        if app is None:
            return QIcon()
        getter = getattr(app, "windowIcon", None)
        icon = getter() if callable(getter) else None
        return icon if isinstance(icon, QIcon) else QIcon()
    except Exception:  # pragma: no cover - defensive; Qt must never crash us
        log.debug("could not read the application icon", exc_info=True)
        return QIcon()


def _profile_name(item: object) -> str:
    """The name to show for a profile entry, accepting either a plain name
    string or an object carrying a ``name`` attribute."""
    name = getattr(item, "name", item)
    return str(name)


class TrayController(QObject):
    """Owns the optional system tray icon and its context menu.

    Signals (the module reports intent only; it never talks to the daemon):

    * ``profile_selected(str)``: the user picked a profile name.
    * ``show_window_requested()``: the user asked for the main window.
    * ``quit_requested()``: the user asked to quit RadeonTune.
    * ``error(str)``: the tray could not be created at start time.
    """

    profile_selected = Signal(str)
    show_window_requested = Signal()
    quit_requested = Signal()
    error = Signal(str)

    def __init__(
        self,
        *,
        icon_factory: Callable[[], QIcon] | None = None,
        tray_available: bool | Callable[[], bool] | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)

        self._icon_factory: Callable[[], QIcon] = icon_factory or _application_icon
        # Availability is decided once, here, and never re-evaluated.
        if tray_available is None:
            self._available = bool(QSystemTrayIcon.isSystemTrayAvailable())
        elif callable(tray_available):
            self._available = bool(tray_available())
        else:
            self._available = bool(tray_available)

        self._tray: QSystemTrayIcon | None = None
        self._profiles: list[str] = []
        self._status: dict[str, object] = {}
        # The context menu is built even without a tray so the controller is
        # fully usable (and drivable from tests) on a machine with no tray.
        # It needs a running QApplication (QMenu is a widget), so it is
        # created lazily and only when one exists, never crashing otherwise.
        self._menu: QMenu | None = None
        self._header_action: QAction | None = None
        self._profile_actions: dict[str, QAction] = {}
        self._show_action: QAction | None = None
        self._quit_action: QAction | None = None
        self._rebuild_menu()

    # -- availability ------------------------------------------------------

    @property
    def available(self) -> bool:
        """Whether a system tray is present (decided once, at construction)."""
        return self._available

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> bool:
        """Create and show the tray icon. Idempotent: a second call is a
        no-op that keeps the existing icon. Returns True only when a tray
        icon is now showing, and False when no tray is available."""
        if self._tray is not None:
            return True
        if not self._available:
            return False
        try:
            icon = self._icon_factory()
            if icon is None:
                icon = QIcon()
            tray = QSystemTrayIcon(icon, self)
            tray.setObjectName("RadeonTuneTrayIcon")
            menu = self._ensure_menu()
            if menu is not None:
                tray.setContextMenu(menu)
            tray.setToolTip(self.tooltip_text())
            tray.activated.connect(self._on_activated)
            tray.show()
        except Exception as exc:  # defensive: a broken tray must not kill the app
            self._tray = None
            log.warning("could not create the system tray icon: %s", exc)
            self.error.emit(f"could not create the system tray icon: {exc}")
            return False
        self._tray = tray
        return True

    def stop(self) -> None:
        """Hide and drop the tray icon. Safe before start() and safe twice."""
        tray = self._tray
        if tray is None:
            return
        self._tray = None
        try:
            tray.activated.disconnect(self._on_activated)
        except (RuntimeError, TypeError):
            pass
        try:
            tray.hide()
        except Exception:  # pragma: no cover - defensive
            log.debug("tray hide failed", exc_info=True)
        tray.deleteLater()

    def _on_activated(self, reason) -> None:
        """A left-click or double-click on the icon asks for the window."""
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.show_window_requested.emit()

    # -- status ------------------------------------------------------------

    def set_status(
        self,
        *,
        gpu: str | None = None,
        profile: str | None = None,
        power_cap_w: float | None = None,
        voltage_offset_mv: float | None = None,
        junction_c: float | None = None,
        fan_rpm: float | None = None,
        held_awake: bool | None = None,
    ) -> None:
        """Record the latest known tuning state.

        Each call is treated as the current full snapshot: an omitted or None
        field means "not known", and renders as ``unknown``. This stays valid
        and up to date with no tray present.
        """
        previous_profile = self._status.get("profile")
        self._status = {
            "gpu": gpu,
            "profile": profile,
            "power_cap_w": power_cap_w,
            "voltage_offset_mv": voltage_offset_mv,
            "junction_c": junction_c,
            "fan_rpm": fan_rpm,
            "held_awake": held_awake,
        }
        if profile != previous_profile:
            # The menu header names the current profile and ticks it.
            self._rebuild_menu()
        self._refresh_tray()

    def set_profiles(self, names: Iterable[object]) -> None:
        """Replace the offered profile list (not append) and rebuild the menu."""
        self._profiles = [_profile_name(name) for name in names]
        self._rebuild_menu()
        self._refresh_tray()

    # -- menu --------------------------------------------------------------

    @property
    def menu(self) -> QMenu | None:
        """The context menu, or None before a QApplication exists (a QMenu is
        a widget). The menu is available even when no tray is present."""
        return self._menu

    def profile_action(self, name: str) -> QAction | None:
        """The checkable menu action for `name`, or None if it is not offered."""
        return self._profile_actions.get(str(name))

    def _ensure_menu(self) -> QMenu | None:
        """Return the context menu, creating it on first use.

        A QMenu is a QWidget, so it can only exist once a QApplication does;
        before that (or on a machine where one never exists) this returns
        None and the controller simply keeps its state and tooltip.
        """
        if self._menu is None and QApplication.instance() is not None:
            self._menu = QMenu()
        return self._menu

    def _rebuild_menu(self) -> None:
        menu = self._ensure_menu()
        if menu is None:
            return
        menu.clear()
        self._profile_actions = {}

        header = menu.addAction(f"Profile: {self._current_profile_text()}")
        header.setEnabled(False)
        self._header_action = header

        for name in self._profiles:
            action = menu.addAction(name)
            action.setCheckable(True)
            action.setChecked(name == self._status.get("profile"))
            action.triggered.connect(lambda _checked=False, chosen=name: self.profile_selected.emit(chosen))
            self._profile_actions[name] = action

        menu.addSeparator()
        show = menu.addAction("Show RadeonTune")
        show.triggered.connect(lambda _checked=False: self.show_window_requested.emit())
        self._show_action = show

        quit_action = menu.addAction("Quit")
        quit_action.triggered.connect(lambda _checked=False: self.quit_requested.emit())
        self._quit_action = quit_action

        if self._tray is not None:
            self._tray.setContextMenu(menu)

    # -- tooltip -----------------------------------------------------------

    def tooltip_text(self) -> str:
        """A short, plain-text, multi-line summary of the last status.

        Unknown fields render as ``unknown``; nothing here raises, even
        before any status has been set.
        """
        try:
            status = self._status if isinstance(self._status, dict) else {}
            lines = [
                "RadeonTune",
                f"GPU: {self._text(status.get('gpu'))}",
                f"Profile: {self._current_profile_text(status.get('profile'))}",
                f"Power cap: {self._number(status.get('power_cap_w'), 'W')}",
                f"Voltage offset: {self._number(status.get('voltage_offset_mv'), 'mV')}",
                f"Junction temp: {self._number(status.get('junction_c'), 'C')}",
                f"Fan: {self._number(status.get('fan_rpm'), 'rpm')}",
                f"Runtime PM: {self._runtime_pm_text(status.get('held_awake'))}",
            ]
            text = "\n".join(lines)
        except Exception:  # pragma: no cover - a tooltip must never raise
            log.debug("tooltip rendering failed", exc_info=True)
            return UNKNOWN
        if len(text) > TOOLTIP_MAX_CHARS:
            text = text[:TOOLTIP_MAX_CHARS]
        return text

    def _current_profile_text(self, profile: object | None = None) -> str:
        value = self._status.get("profile") if profile is None and self._status else profile
        return self._text(value)

    @staticmethod
    def _text(value: object) -> str:
        if value is None:
            return UNKNOWN
        text = str(value)
        return text if text != "" else UNKNOWN

    @staticmethod
    def _number(value: object, unit: str) -> str:
        if value is None:
            return UNKNOWN
        try:
            number = float(str(value))
        except (TypeError, ValueError):
            text = str(value)
            return text if text != "" else UNKNOWN
        return f"{number:.0f} {unit}"

    @staticmethod
    def _runtime_pm_text(held_awake: object) -> str:
        if held_awake is True:
            return "the card is being held awake"
        if held_awake is False:
            return "the card can sleep"
        return UNKNOWN

    # -- internals ---------------------------------------------------------

    def _refresh_tray(self) -> None:
        if self._tray is not None:
            self._tray.setToolTip(self.tooltip_text())
