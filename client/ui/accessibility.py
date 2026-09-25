"""Small, page-independent Qt accessibility helpers."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QWidget


def name_control(widget: QWidget, name: str, description: str) -> QWidget:
    """Give a control a spoken name and purpose without replacing existing help."""
    widget.setAccessibleName(name)
    widget.setAccessibleDescription(description)
    if not widget.toolTip():
        widget.setToolTip(description)
    return widget


def set_tab_chain(*widgets: QWidget) -> None:
    """Order focusable controls by the task sequence supplied by a page."""
    focusable = [widget for widget in widgets if widget.focusPolicy() & Qt.FocusPolicy.TabFocus]
    for first, second in zip(focusable, focusable[1:]):
        QWidget.setTabOrder(first, second)


def set_status_text(label: QLabel, text: str) -> None:
    """Keep a named status or receipt's spoken detail in sync with its text."""
    label.setText(text)
    label.setAccessibleDescription(text)
