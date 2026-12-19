"""Qt Widgets entry point for MovieRecap Studio."""

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QGuiApplication, QPalette
from PySide6.QtWidgets import QApplication

from .window import MainWindow

__all__ = ["MainWindow", "run"]


def run() -> int:
    QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QApplication([])
    app.setOrganizationName("MovieRecap")
    app.setApplicationName("MovieRecap Studio")
    app.setStyle("Fusion")
    palette = QPalette()
    for role, color in (
        (QPalette.ColorRole.Window, "#191B1E"),
        (QPalette.ColorRole.Base, "#24272B"),
        (QPalette.ColorRole.AlternateBase, "#2c3035"),
        (QPalette.ColorRole.Button, "#24272B"),
        (QPalette.ColorRole.WindowText, "#E5E7EB"),
        (QPalette.ColorRole.Text, "#E5E7EB"),
        (QPalette.ColorRole.ButtonText, "#E5E7EB"),
        (QPalette.ColorRole.Highlight, "#245486"),
        (QPalette.ColorRole.HighlightedText, "#ffffff"),
        (QPalette.ColorRole.Link, "#8bc4ff"),
    ):
        palette.setColor(role, QColor(color))
    for role in (
        QPalette.ColorRole.WindowText,
        QPalette.ColorRole.Text,
        QPalette.ColorRole.ButtonText,
    ):
        palette.setColor(QPalette.ColorGroup.Disabled, role, QColor("#92969f"))
    app.setPalette(palette)
    window = MainWindow()
    window.show()
    return app.exec()
