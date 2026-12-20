"""Small helpers shared by the workspace pages."""

import sqlite3
from collections.abc import Callable

from PySide6.QtWidgets import QPushButton

OPERATION_ERRORS = (OSError, ValueError, RuntimeError, sqlite3.Error)


def button(text: str, action: Callable, key: str = "") -> QPushButton:
    control = QPushButton(text)
    control.clicked.connect(action)
    if key:
        control.setToolTip(f"{text} ({key})")
    return control
