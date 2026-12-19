import shutil
import time
from pathlib import Path

import pytest

from movierecap.demo_media import generate_media
from movierecap.project import ProjectStore


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
    reason="Проверка рабочего окна требует ffmpeg и ffprobe",
)
def test_window_imports_materials_and_restores_selection(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    core = pytest.importorskip("PySide6.QtCore")
    widgets = pytest.importorskip("PySide6.QtWidgets")
    qt_test = pytest.importorskip("PySide6.QtTest")
    pytest.importorskip("PySide6.QtMultimedia", exc_type=ImportError)
    from movierecap.ui.window import MainWindow

    app = widgets.QApplication.instance() or widgets.QApplication([])
    source = tmp_path / "Исходники"
    source.mkdir()
    generate_media(source)
    script = source / "Сценарий из Obsidian.md"
    script.write_text(
        "**00:00:00** Начало.\n\n**00:00:03** Второй абзац.\n",
        encoding="utf-8",
    )
    project_dir = tmp_path / "Проект пересказа"
    with ProjectStore.create(project_dir, "Короткий пересказ") as store:
        version = store.create_version("Версия для проверки")

    settings = core.QSettings(str(tmp_path / "ui.ini"), core.QSettings.Format.IniFormat)
    window = MainWindow(settings=settings, restore=False)
    errors = []
    monkeypatch.setattr(window, "_failure", lambda title, exc: errors.append((title, str(exc))))
    window.open_project(project_dir)
    window.show()

    def choose(path):
        monkeypatch.setattr(
            widgets.QFileDialog, "getOpenFileName", lambda *_a, **_kw: (str(path), "")
        )

    def finish_task():
        deadline = time.monotonic() + 15
        while window._task is not None and time.monotonic() < deadline:
            qt_test.QTest.qWait(20)
        assert window._task is None, "Фоновый импорт не завершился"
        assert not errors

    def confirm_preview():
        dialog = app.activeModalWidget()
        if not isinstance(dialog, widgets.QDialog):
            return
        button_box = dialog.findChild(widgets.QDialogButtonBox)
        if button_box is None:
            return
        button = next(
            (button for button in button_box.buttons() if button.text() == "Применить"), None
        )
        if button is not None and button.isEnabled():
            button.click()

    timer = core.QTimer()
    timer.timeout.connect(confirm_preview)
    review_timeout = core.QTimer()
    review_timeout.setSingleShot(True)

    def reject_stuck_review():
        dialog = app.activeModalWidget()
        if isinstance(dialog, widgets.QDialog):
            dialog.reject()

    review_timeout.timeout.connect(reject_stuck_review)
    try:
        choose(source / "film.mkv")
        next(
            button
            for button in window.findChildren(widgets.QPushButton)
            if button.text() == "Выбрать фильм…"
        ).click()
        finish_task()
        assert window.audio_tracks.currentData() == 2
        window.audio_tracks.setCurrentIndex(0)
        assert window.store.get_media().selected_audio_track == 1

        choose(script)
        timer.start(20)
        review_timeout.start(12_000)
        window.import_script.click()
        finish_task()
        timer.stop()
        review_timeout.stop()
        assert len(window.blocks) == 2

        choose(source / "take-1.wav")
        window.wav_button.click()
        finish_task()
        window.accept_button.click()
        assert len(window.store.list_takes(version.id)) == 1
        assert window.store.list_takes(version.id)[0].selected
    finally:
        timer.stop()
        review_timeout.stop()
        window.close()

    reopened = MainWindow(settings=settings)
    try:
        assert reopened.version_id == version.id
        assert reopened.store.get_media().selected_audio_track == 1
        assert reopened.store.list_takes(version.id)[0].selected
    finally:
        reopened.close()
