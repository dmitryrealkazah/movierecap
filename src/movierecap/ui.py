"""Стартовое окно для проверки нативного запуска Qt."""

from PySide6.QtWidgets import QApplication, QLabel, QMainWindow


def run() -> int:
    app = QApplication([])
    app.setApplicationName("MovieRecap Studio")
    window = QMainWindow()
    window.setWindowTitle(app.applicationName())
    welcome = QLabel("MovieRecap Studio\nСреда приложения готова.")
    welcome.setMargin(24)
    window.setCentralWidget(welcome)
    window.resize(640, 360)
    window.show()
    return app.exec()
