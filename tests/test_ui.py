import time
from dataclasses import replace

import pytest

from movierecap.contracts import ScriptBlock, SourceInterval
from movierecap.project import ProjectStore
from movierecap.script import apply_import, preview_import


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    core = pytest.importorskip("PySide6.QtCore")
    widgets = pytest.importorskip("PySide6.QtWidgets")
    pytest.importorskip("PySide6.QtMultimediaWidgets", exc_type=ImportError)
    from movierecap.ui import MainWindow

    app = widgets.QApplication.instance() or widgets.QApplication([])
    settings = core.QSettings(str(tmp_path / "layout.ini"), core.QSettings.Format.IniFormat)

    def create(*, restore=False):
        return MainWindow(settings, restore=restore)

    return app, settings, create


def test_restores_paragraph_by_id_and_clears_previous_fragment(tmp_path, workspace):
    _, settings, create = workspace
    directory = tmp_path / "project"
    interval = SourceInterval(0, 3_000_000)
    with ProjectStore.create(directory, "Фильм") as store:
        store.create_version("Первая версия")
        version = store.create_version("Вторая версия")
        for order, text in enumerate(("Первый абзац.", "Второй абзац.")):
            block = ScriptBlock(
                version_id=version.id, order=order, text=text, source_intervals=(interval,)
            )
            store.save_block(block)

    window = create()
    try:
        window.open_project(directory)
        window.versions.setCurrentIndex(1)
        window.movie._pending_range = interval
        window.block_list.setCurrentIndex(window.block_model.index(1, 0))
        assert window.movie._pending_range is None
        window.set_mode(1)
    finally:
        window.close()

    with ProjectStore.open(directory) as store:
        for existing in reversed(store.list_blocks(version.id)):
            store.save_block(replace(existing, order=existing.order + 1))
        store.save_block(ScriptBlock(version_id=version.id, order=0, text="Вступление."))
    assert settings.contains("layout/materials")

    reopened = create(restore=True)
    try:
        assert reopened.version_id == version.id
        assert reopened.block.id == block.id
        assert reopened.block_list.currentIndex().row() == 2
        assert reopened.mode_pages.currentIndex() == 1
    finally:
        reopened.close()


def test_failed_project_load_returns_to_welcome_and_preserves_last_good_project(
    tmp_path, workspace, monkeypatch
):
    _, settings, create = workspace
    good = tmp_path / "good"
    bad = tmp_path / "bad"
    with ProjectStore.create(good, "Первый"), ProjectStore.create(bad, "Второй"):
        pass

    window = create()
    try:
        window.open_project(good)

        def malformed_version():
            raise ValueError("Повреждённая версия")

        monkeypatch.setattr(window, "_refresh_movie", malformed_version)
        with pytest.raises(ValueError, match="Повреждённая версия"):
            window.open_project(bad)
        assert window.store is None
        assert window.pages.currentIndex() == 0
        assert settings.value("lastProject") == str(good)
    finally:
        window.close()


def test_reports_changed_source_without_importing_or_disabling_workspace(tmp_path, workspace):
    app, _, create = workspace
    directory = tmp_path / "project"
    with ProjectStore.create(directory, "Фильм") as store:
        version = store.create_version("Версия")
        script = directory / "Сценарий.md"
        script.write_text("Первый текст.", encoding="utf-8")
        apply_import(store, preview_import(store, version.id, script))
        script.write_text("Изменённый текст.", encoding="utf-8")

    window = create()
    try:
        window.open_project(directory)
        assert window.pages.isEnabled()
        deadline = time.monotonic() + 3
        while "Проверка снимка" in window.script_label.text() and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.01)
        assert "Изменён в Obsidian" in window.script_label.text()
        assert window.script_text.toPlainText() == "Первый текст."
    finally:
        window.close()


def test_video_copy_menu_passes_explicit_field_processing(tmp_path, workspace, monkeypatch):
    from PySide6.QtWidgets import QFileDialog, QMessageBox

    from movierecap import media

    app, _, create = workspace
    directory = tmp_path / "project"
    with ProjectStore.create(directory, "Фильм"):
        pass
    source = tmp_path / "film.mkv"
    target = tmp_path / "output"
    calls = []
    messages = []

    def create_copy(path, destination, *, deinterlace):
        calls.append((path, destination, deinterlace))
        return destination

    monkeypatch.setattr(media, "create_compatible_copy", create_copy)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_args: (str(target), "MP4"))
    monkeypatch.setattr(
        QMessageBox, "information", lambda _parent, _title, text: messages.append(text)
    )

    window = create()
    try:
        window.open_project(directory)
        window._media_path = source
        window.video_tools.setEnabled(True)
        window.video_tools.menu().actions()[-1].trigger()
        deadline = time.monotonic() + 3
        while window._task is not None and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.01)
        assert calls == [(source, target.with_suffix(".mp4"), True)]
        assert str(target.with_suffix(".mp4")) in messages[0]
        assert window.store.get_media() is None
    finally:
        window.close()
