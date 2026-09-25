"""Profile manager widget: list/apply/save/delete/import/export Profiles,
plus an auto-switch rules editor, over the same `IpcBridge` used by the
rest of the client.

Follows docs/ARCHITECTURE.md: every control goes through an IPC call and
the widget only ever displays a daemon-confirmed read-back. Table rows are
sourced from `list_profiles` (builtins + user profiles, mirroring
`shared.profiles.builtin_profiles()` + the daemon's on-disk store) so the
widget never invents a parallel builtin list.
"""

from __future__ import annotations

import datetime
import json
import logging

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from shared.profiles import BUILTIN_PROFILE_NAMES
from shared.protocol import (
    AutoSwitchRule,
    FanState,
    METHOD_APPLY_PROFILE,
    METHOD_DELETE_PROFILE,
    METHOD_GET_STATE,
    METHOD_LIST_PROFILES,
    METHOD_SAVE_PROFILE,
    METHOD_SET_AUTO_SWITCH,
    Profile,
)

from ...ipc_client import IpcBridge
from ..accessibility import name_control, set_status_text, set_tab_chain

log = logging.getLogger("client.ui.profile_manager")

_NAME_COL, _SOURCE_COL, _DESC_COL = 0, 1, 2


class _SaveProfileDialog(QDialog):
    """Name/description prompt used by "Save current state as profile" and
    by the binner hand-off (`accept_profile`)."""

    def __init__(self, parent: QWidget | None = None, *, initial_name: str = "", initial_description: str = ""):
        super().__init__(parent)
        self.setWindowTitle("Save profile")
        layout = QFormLayout(self)
        self.name_edit = QLineEdit(initial_name)
        self.description_edit = QTextEdit(initial_description)
        self.description_edit.setFixedHeight(80)
        layout.addRow("Name:", self.name_edit)
        layout.addRow("Description:", self.description_edit)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)
        name_control(self.name_edit, "Profile name", "Name for the saved GPU profile")
        name_control(self.description_edit, "Profile description", "Optional description of the saved GPU profile")
        name_control(buttons.button(QDialogButtonBox.Ok), "Save profile", "Confirm the profile name and description")
        name_control(buttons.button(QDialogButtonBox.Cancel), "Cancel profile save", "Close without saving a profile")
        set_tab_chain(
            self.name_edit, self.description_edit,
            buttons.button(QDialogButtonBox.Ok), buttons.button(QDialogButtonBox.Cancel),
        )

    def values(self) -> tuple[str, str]:
        return self.name_edit.text().strip(), self.description_edit.toPlainText().strip()


class ProfileManager(QWidget):
    """Profile list + apply/save/delete/import/export + auto-switch rules,
    talking to tunerd through an `IpcBridge`.

    Signals:
      - `applied(object)` -> emitted with the read-back `GpuState` after a
        successful `apply_profile`.
      - `profiles_changed()` -> emitted whenever the profile table is
        refreshed (save/delete/import/list).
    """

    applied = Signal(object)  # GpuState
    profiles_changed = Signal()

    def __init__(self, bridge: IpcBridge, gpu_id: str, parent: QWidget | None = None):
        super().__init__(parent)
        self.bridge = bridge
        self.gpu_id = gpu_id
        self._profiles: list[dict] = []
        self._auto_switch_rules: list[dict] = []

        self._build_ui()

    # -- UI construction ---------------------------------------------------

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["Name", "Source", "Description"])
        self.table.horizontalHeader().setSectionResizeMode(_DESC_COL, QHeaderView.Stretch)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setTabKeyNavigation(False)
        self.table.itemSelectionChanged.connect(self._update_action_descriptions)
        layout.addWidget(self.table, stretch=2)

        self.status_label = QLabel("")
        layout.addWidget(self.status_label)

        button_row = QHBoxLayout()
        self.apply_button = QPushButton("Apply")
        self.apply_button.clicked.connect(self._on_apply_clicked)
        self.save_button = QPushButton("Save current state as profile...")
        self.save_button.clicked.connect(self._on_save_clicked)
        self.delete_button = QPushButton("Delete")
        self.delete_button.clicked.connect(self._on_delete_clicked)
        self.export_button = QPushButton("Export...")
        self.export_button.clicked.connect(self._on_export_clicked)
        self.import_button = QPushButton("Import...")
        self.import_button.clicked.connect(self._on_import_clicked)
        for b in (self.apply_button, self.save_button, self.delete_button, self.export_button, self.import_button):
            button_row.addWidget(b)
        layout.addLayout(button_row)

        layout.addWidget(QLabel("Auto-switch rules (process name -> profile):"))
        self.rules_table = QTableWidget(0, 3)
        self.rules_table.setHorizontalHeaderLabels(["Process", "Profile", "Enabled"])
        self.rules_table.setTabKeyNavigation(False)
        self.rules_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.rules_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        layout.addWidget(self.rules_table, stretch=1)

        rules_row = QHBoxLayout()
        self.add_rule_button = QPushButton("Add rule")
        self.add_rule_button.clicked.connect(self._on_add_rule_clicked)
        self.remove_rule_button = QPushButton("Remove selected rule")
        self.remove_rule_button.clicked.connect(self._on_remove_rule_clicked)
        self.save_rules_button = QPushButton("Save rules")
        self.save_rules_button.clicked.connect(self._on_save_rules_clicked)
        rules_row.addWidget(self.add_rule_button)
        rules_row.addWidget(self.remove_rule_button)
        rules_row.addWidget(self.save_rules_button)
        layout.addLayout(rules_row)
        for widget, name, description in (
            (self.table, "Saved profiles", "Select a profile to inspect, apply, export, or delete"),
            (self.apply_button, "Apply selected profile", "Apply the selected profile to the target GPU"),
            (self.save_button, "Save current state as profile", "Save daemon-confirmed GPU settings as a named profile"),
            (self.delete_button, "Delete selected profile", "Delete the selected user profile"),
            (self.export_button, "Export selected profile", "Export the selected profile to a file"),
            (self.import_button, "Import profile", "Import a profile from a file"),
            (self.rules_table, "Automatic profile rules", "Edit process names, profiles, and enabled states"),
            (self.add_rule_button, "Add automatic profile rule", "Add a process-to-profile rule"),
            (self.remove_rule_button, "Remove selected profile rule", "Remove the selected automatic profile rule"),
            (self.save_rules_button, "Save automatic profile rules", "Save the current process-to-profile rules"),
        ):
            name_control(widget, name, description)
        self.status_label.setAccessibleName("Profile operation status")
        set_status_text(self.status_label, self.status_label.text())
        self._update_action_descriptions()
        set_tab_chain(
            self.table, self.apply_button, self.save_button, self.delete_button,
            self.export_button, self.import_button, self.rules_table,
            self.add_rule_button, self.remove_rule_button, self.save_rules_button,
        )

    def _update_action_descriptions(self) -> None:
        selected = self._selected_profile()
        profile = selected.get("name", "selected profile") if selected else "selected profile"
        self.apply_button.setAccessibleDescription(f"Apply {profile} to GPU {self.gpu_id}")
        self.save_button.setAccessibleDescription(f"Save daemon-confirmed state of GPU {self.gpu_id} as a profile")
        self.delete_button.setAccessibleDescription(f"Delete {profile} if it is a user profile")
        self.export_button.setAccessibleDescription(f"Export {profile} to a file")

    # -- loading -----------------------------------------------------------

    def refresh(self) -> None:
        """Reload the profile table from `list_profiles` (builtins + user).
        Errors surface via the status label rather than raising."""
        self.bridge.call(METHOD_LIST_PROFILES, {}, self._on_profiles_loaded, self._on_error)

    def set_gpu(self, gpu_id: str) -> None:
        """Switch which GPU Apply/Save operate on (docs body: "ensure the
        gpu selector switches every widget"). The profile list itself is
        gpu-agnostic (`list_profiles` is global) so only the target gpu
        changes."""
        self.gpu_id = gpu_id
        self._update_action_descriptions()

    def _on_profiles_loaded(self, profiles: list[dict]) -> None:
        self._profiles = list(profiles)
        self.table.setRowCount(len(self._profiles))
        for row, profile in enumerate(self._profiles):
            self.table.setItem(row, _NAME_COL, QTableWidgetItem(profile["name"]))
            self.table.setItem(row, _SOURCE_COL, QTableWidgetItem(profile["source"]))
            self.table.setItem(row, _DESC_COL, QTableWidgetItem(profile.get("description", "")))
        set_status_text(self.status_label, "")
        self.profiles_changed.emit()

    def _on_error(self, message: str) -> None:
        set_status_text(self.status_label, f"error: {message}")

    def _selected_profile(self) -> dict | None:
        rows = self.table.selectionModel().selectedRows() if self.table.selectionModel() else []
        if not rows:
            return None
        row = rows[0].row()
        if row < 0 or row >= len(self._profiles):
            return None
        return self._profiles[row]

    # -- the compact bar's entry points ------------------------------------
    #
    # The bar above the sliders is a save/load control, not a second
    # implementation of one: it reads the names this table already holds and
    # drives the same apply path the Apply button below drives, so there is one
    # place where a profile is applied and one sentence describing the
    # read-back.

    def profile_names(self) -> list[str]:
        """The names in the table, in table order (what the bar's combo shows)."""
        return [profile.get("name", "") for profile in self._profiles]

    def select_and_apply(self, name: str) -> bool:
        """Apply the profile called `name` through the table's own Apply path.

        Returns False (and says so in the status line) when there is no such
        profile, so a caller that names a profile cannot appear to have applied
        something it did not.
        """
        row = next((i for i, p in enumerate(self._profiles) if p.get("name") == name), None)
        if row is None:
            set_status_text(self.status_label, f"no such profile: {name}")
            return False
        self.table.selectRow(row)
        self._on_apply_clicked()
        return True

    def save_current_state(self) -> None:
        """Save the device's current state as a named profile: the same action
        as the table's own "Save current state as profile..." button."""
        self._on_save_clicked()

    # -- Apply / Save / Delete ----------------------------------------------

    def _on_apply_clicked(self) -> None:
        profile = self._selected_profile()
        if profile is None:
            set_status_text(self.status_label, "select a profile to apply")
            return
        self.bridge.call(
            METHOD_APPLY_PROFILE, {"gpu": self.gpu_id, "profile": profile}, self._on_apply_result, self._on_error
        )

    def _on_apply_result(self, state_dict: dict) -> None:
        set_status_text(self.status_label, f"applied {state_dict.get('profile')!r}: read-back confirmed")
        from shared.protocol import GpuState

        self.applied.emit(GpuState.from_dict(state_dict))

    def _on_save_clicked(self) -> None:
        dialog = _SaveProfileDialog(self)
        if dialog.exec() != QDialog.Accepted:
            return
        name, description = dialog.values()
        if not name:
            set_status_text(self.status_label, "profile name is required")
            return
        if name in BUILTIN_PROFILE_NAMES:
            set_status_text(self.status_label, f"cannot save over the builtin profile {name!r}")
            return
        self.bridge.call(
            METHOD_GET_STATE,
            {"gpu": self.gpu_id},
            lambda state: self._save_state_as_profile(state, name, description),
            self._on_error,
        )

    def _save_state_as_profile(self, state_dict: dict, name: str, description: str) -> None:
        fan = FanState.from_dict(state_dict["fan"]) if state_dict.get("fan") is not None else None
        profile = Profile(
            name=name,
            description=description,
            power_cap_w=state_dict["power_cap_w"],
            voltage_offset_mv=state_dict["voltage_offset_mv"],
            clock_offset_mhz=state_dict["clock_offset_mhz"],
            fan=fan,
            created=datetime.datetime.now(datetime.timezone.utc).isoformat(),
            source="user",
        )
        self.accept_profile(profile)

    def accept_profile(self, profile: Profile) -> None:
        """Public slot: save `profile` to the daemon's profile store.

        This is the "Save from binner" hook (docs/BUILDER-RULES card): the
        binner (`client/binner.py`) emits a `Profile(source="binner")` and
        hands it here to persist without the user re-typing name/values.
        """
        self.bridge.call(METHOD_SAVE_PROFILE, {"profile": profile.to_dict()}, self._on_save_result, self._on_error)

    def _on_save_result(self, saved: dict) -> None:
        set_status_text(self.status_label, f"saved profile {saved['name']!r}")
        self.refresh()

    def _on_delete_clicked(self) -> None:
        profile = self._selected_profile()
        if profile is None:
            set_status_text(self.status_label, "select a profile to delete")
            return
        if profile["name"] in BUILTIN_PROFILE_NAMES:
            set_status_text(self.status_label, f"cannot delete the builtin profile {profile['name']!r}")
            return
        confirm = QMessageBox.question(
            self,
            "Delete profile",
            f"Delete profile {profile['name']!r}? This cannot be undone.",
        )
        if confirm != QMessageBox.Yes:
            return
        self.delete_profile(profile["name"])

    def delete_profile(self, name: str) -> None:
        """Public, non-interactive delete (no confirmation dialog); used by
        `_on_delete_clicked` after the user confirms, and directly by
        tests/scripting. Refuses builtin profiles, matching the daemon."""
        if name in BUILTIN_PROFILE_NAMES:
            set_status_text(self.status_label, f"cannot delete the builtin profile {name!r}")
            return
        self.bridge.call(METHOD_DELETE_PROFILE, {"name": name}, self._on_delete_result, self._on_error)

    def _on_delete_result(self, result: dict) -> None:
        if result.get("deleted"):
            set_status_text(self.status_label, "profile deleted")
        else:
            set_status_text(self.status_label, "no such profile")
        self.refresh()

    # -- Export / Import -----------------------------------------------

    def _on_export_clicked(self) -> None:
        profile = self._selected_profile()
        if profile is None:
            set_status_text(self.status_label, "select a profile to export")
            return
        path, _filter = QFileDialog.getSaveFileName(self, "Export profile", f"{profile['name']}.json", "JSON (*.json)")
        if not path:
            return
        self.export_profile_to_path(profile, path)

    def export_profile_to_path(self, profile: dict, path: str) -> None:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(profile, f, indent=2, sort_keys=True)
        set_status_text(self.status_label, f"exported {profile['name']!r} to {path}")

    def _on_import_clicked(self) -> None:
        path, _filter = QFileDialog.getOpenFileName(self, "Import profile", "", "JSON (*.json)")
        if not path:
            return
        self.import_profile_from_path(path)

    def import_profile_from_path(self, path: str) -> None:
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except (OSError, json.JSONDecodeError) as exc:
            set_status_text(self.status_label, f"import failed: {exc}")
            return
        if raw.get("name") in BUILTIN_PROFILE_NAMES:
            set_status_text(self.status_label, f"cannot import over the builtin profile {raw.get('name')!r}")
            return
        self.bridge.call(METHOD_SAVE_PROFILE, {"profile": raw}, self._on_import_result, self._on_error)

    def _on_import_result(self, saved: dict) -> None:
        set_status_text(self.status_label, f"imported profile {saved['name']!r}")
        self.refresh()

    # -- Auto-switch rules ---------------------------------------------

    def _on_add_rule_clicked(self) -> None:
        row = self.rules_table.rowCount()
        self.rules_table.insertRow(row)
        self.rules_table.setItem(row, 0, QTableWidgetItem(""))
        self.rules_table.setItem(row, 1, QTableWidgetItem(""))
        enabled_box = QCheckBox()
        enabled_box.setChecked(True)
        name_control(enabled_box, f"Enable rule {row + 1}", "Enable or disable this process-to-profile rule")
        self.rules_table.setCellWidget(row, 2, enabled_box)

    def _on_remove_rule_clicked(self) -> None:
        rows = self.rules_table.selectionModel().selectedRows() if self.rules_table.selectionModel() else []
        for index in sorted((r.row() for r in rows), reverse=True):
            self.rules_table.removeRow(index)

    def _collect_rules(self) -> list[AutoSwitchRule]:
        rules: list[AutoSwitchRule] = []
        for row in range(self.rules_table.rowCount()):
            process_item = self.rules_table.item(row, 0)
            profile_item = self.rules_table.item(row, 1)
            enabled_widget = self.rules_table.cellWidget(row, 2)
            process = process_item.text().strip() if process_item else ""
            profile_name = profile_item.text().strip() if profile_item else ""
            if not process or not profile_name:
                continue
            enabled = enabled_widget.isChecked() if isinstance(enabled_widget, QCheckBox) else True
            rules.append(AutoSwitchRule(process=process, profile=profile_name, enabled=enabled))
        return rules

    def _on_save_rules_clicked(self) -> None:
        try:
            rules = self._collect_rules()
        except (KeyError, ValueError, TypeError) as exc:
            set_status_text(self.status_label, f"invalid auto-switch rule: {exc}")
            return
        self.bridge.call(
            METHOD_SET_AUTO_SWITCH,
            {"rules": [r.to_dict() for r in rules]},
            self._on_rules_saved,
            self._on_error,
        )

    def _on_rules_saved(self, result: dict) -> None:
        self._auto_switch_rules = list(result.get("rules", []))
        set_status_text(self.status_label, f"saved {len(self._auto_switch_rules)} auto-switch rule(s)")

    def load_auto_switch_rules(self, rules: list[dict]) -> None:
        """Populate the rules table from a `set_auto_switch`-shaped list
        (as returned by `daemon_status`/`set_auto_switch`, or restored from
        client-side state); public so `main_window.py` can seed it."""
        self._auto_switch_rules = list(rules)
        self.rules_table.setRowCount(len(rules))
        for row, rule in enumerate(rules):
            self.rules_table.setItem(row, 0, QTableWidgetItem(rule.get("process", "")))
            self.rules_table.setItem(row, 1, QTableWidgetItem(rule.get("profile", "")))
            enabled_box = QCheckBox()
            enabled_box.setChecked(bool(rule.get("enabled", True)))
            name_control(enabled_box, f"Enable rule {row + 1}", "Enable or disable this process-to-profile rule")
            self.rules_table.setCellWidget(row, 2, enabled_box)
