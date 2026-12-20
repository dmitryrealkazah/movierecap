import shutil
import time
from dataclasses import replace
from threading import Event

import pytest

from movierecap import application
from movierecap.contracts import FrameInterval
from movierecap.demo import create_demo
from movierecap.export.control import ExportCancelled
from movierecap.project import ProjectStore

pytestmark = pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
    reason="Проверка монтажа через Qt требует FFmpeg",
)


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    core = pytest.importorskip("PySide6.QtCore")
    widgets = pytest.importorskip("PySide6.QtWidgets")
    qt_test = pytest.importorskip("PySide6.QtTest")
    pytest.importorskip("PySide6.QtMultimediaWidgets", exc_type=ImportError)
    from movierecap.ui import MainWindow

    app = widgets.QApplication.instance() or widgets.QApplication([])
    directory = create_demo(tmp_path / "Демонстрационный проект")
    with ProjectStore.open(directory) as store:
        (version,) = store.list_versions()
        blocks = store.list_blocks(version.id)
        store.save_block(replace(blocks[0], source_intervals=()))
        store.save_block(replace(blocks[2], source_intervals=()))
    settings = core.QSettings(str(tmp_path / "editor.ini"), core.QSettings.Format.IniFormat)
    window = MainWindow(settings, restore=False)
    errors = []
    monkeypatch.setattr(window, "_failure", lambda title, exc: errors.append((title, str(exc))))
    window.open_project(directory)
    window.show()
    app.processEvents()

    def wait_for(condition, seconds=30):
        deadline = time.monotonic() + seconds
        while not condition() and time.monotonic() < deadline:
            qt_test.QTest.qWait(20)
        assert condition()
        assert not errors

    def key(name, modifier=core.Qt.KeyboardModifier.NoModifier):
        qt_test.QTest.keyClick(window.focusWidget() or window, getattr(core.Qt.Key, name), modifier)
        app.processEvents()

    try:
        yield window, blocks, wait_for, key, core.Qt
    finally:
        if window._task is not None:
            window._cancel_task()
            deadline = time.monotonic() + 30
            while window._task is not None and time.monotonic() < deadline:
                qt_test.QTest.qWait(20)
        window.close()


def test_editor_replaces_one_plan_and_exports_current_draft(workspace, tmp_path, monkeypatch):
    window, blocks, wait_for, key, qt = workspace
    editor = window.editor
    key("Key_F4")
    assert window.mode_pages.currentWidget() is editor
    editor.build_button.click()
    wait_for(lambda: window._task is None)
    assert editor.problem_filter.isChecked()
    assert window.block.id == blocks[0].id
    assert editor.queue.count() == 2
    editor.table.setFocus()
    key("Key_F7")
    assert window.block.id == blocks[2].id
    key("Key_F7", qt.KeyboardModifier.ShiftModifier)
    assert window.block.id == blocks[0].id

    editor.overview.setValue(49)
    assert window.block.id == blocks[1].id
    assert editor.table.rowCount() == 1
    assert "▁" in editor.wave_label.text() or "█" in editor.wave_label.text()
    original = window.store.list_clips(window.version_id)
    clip = editor.clip
    assert clip.source.start_us == 3_000_000
    wait_for(window.movie.player.isSeekable)
    window.movie.seek(9000)
    wait_for(lambda: window.movie.player.position() == 9000)
    editor.cursor_button.click()
    assert editor.source.text() == "00:00:09.000"

    render_calls = []
    preview_draft = application.preview_draft

    def record_preview(store, version_id, path, **options):
        assert options["interval"] == FrameInterval(24, 144)
        render_calls.append(options["edit"])
        return preview_draft(store, version_id, path, **options)

    monkeypatch.setattr(application, "preview_draft", record_preview)
    editor.audition_button.click()
    wait_for(lambda: window._task is None)
    assert render_calls[0]["source_start_us"] == 9_000_000
    assert editor.draft.path.is_file()
    assert window.store.list_clips(window.version_id) == original
    editor.draft.video.setFocus()
    key("Key_Escape")
    assert editor.draft.path is None
    assert window.movie.player.position() == 9000
    assert not editor.source.text()

    editor.cursor_button.click()
    editor.apply_button.click()
    edited = window.store.list_clips(window.version_id)
    assert editor.clip.locked
    assert editor.clip.source.start_us == 9_000_000
    assert [item for item in edited if item.block_id != clip.block_id] == [
        item for item in original if item.block_id != clip.block_id
    ]
    assert [item for item in edited if item.track == "A1"] == [
        item for item in original if item.track == "A1"
    ]
    editor.table.setFocus()
    key("Key_Backspace", qt.KeyboardModifier.AltModifier)
    assert window.store.list_clips(window.version_id) == original
    key("Key_Backspace", qt.KeyboardModifier.AltModifier | qt.KeyboardModifier.ShiftModifier)
    assert window.store.list_clips(window.version_id) == edited

    editor.trim_end.setValue(3)
    editor.apply_button.click()
    assert editor.clip.timeline.end_frame == clip.timeline.end_frame - 3
    assert editor.queue.count() == 3
    editor.undo_button.click()
    assert window.store.list_clips(window.version_id) == edited
    editor.lock_button.click()
    assert not editor.clip.locked
    editor.undo_button.click()
    assert editor.clip.locked

    editor.build_button.click()
    wait_for(lambda: window._task is None)
    assert window.store.list_clips(window.version_id) == edited

    key("Key_F5")
    export = window.export_page
    assert not export.handles.isEnabled()
    export.mode.setCurrentIndex(1)
    export.handles.setValue(5)
    export.preview.setChecked(True)
    destination = tmp_path / "Новый выпуск"
    export.destination.setText(str(destination))
    export.refresh()
    assert export.export.isEnabled()
    export.export.click()
    assert window.cancel_task.isVisible()
    wait_for(lambda: window._task is None, seconds=90)
    assert (destination / "timeline.xml").is_file()
    assert (destination / "preview.mp4").is_file()
    assert export.open_output.isEnabled()
    assert window.store.list_clips(window.version_id) == edited
    (result,) = window.store.list_exports(window.version_id)
    assert result.handle_frames == 5


def test_preview_cancel_and_blocking_preflight(workspace, tmp_path, monkeypatch):
    window, blocks, wait_for, key, _ = workspace
    key("Key_F4")
    editor = window.editor
    editor.build_button.click()
    wait_for(lambda: window._task is None)

    entered = Event()

    def render(_store, _version, _path, *, interval, cancel, edit):
        assert interval == FrameInterval(0, 72)
        assert edit is None
        entered.set()
        deadline = time.monotonic() + 5
        while not cancel() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert cancel()
        raise ExportCancelled("Экспорт отменён.")

    monkeypatch.setattr(application, "preview_draft", render)
    editor.draft_button.click()
    wait_for(entered.is_set)
    assert window.cancel_task.isVisible()
    window.cancel_task.click()
    wait_for(lambda: window._task is None)
    assert not window.cancel_task.isVisible()
    assert "отменена" in window.statusBar().currentMessage()
    assert editor.draft.path is None

    entered.clear()
    late_outputs = []

    def finish_late(_store, _version, path, *, interval, cancel, edit):
        path.write_bytes(b"finished preview")
        late_outputs.append(path)
        entered.set()
        deadline = time.monotonic() + 5
        while not cancel() and time.monotonic() < deadline:
            time.sleep(0.01)
        return path

    monkeypatch.setattr(application, "preview_draft", finish_late)
    editor.draft_button.click()
    wait_for(entered.is_set)
    window.cancel_task.click()
    wait_for(lambda: window._task is None)
    assert editor.draft.path is None and not late_outputs[0].exists()

    saved = window.store.list_clips(window.version_id)
    (first_take,) = window.store.list_takes(window.version_id, blocks[0].id)
    (last_take,) = window.store.list_takes(window.version_id, blocks[-1].id)
    window.store.save_take(
        replace(
            last_take,
            id="shorter final take",
            number=2,
            original_path=first_take.original_path,
            sample_count=first_take.sample_count,
        )
    )
    window._refresh_blocks()
    window.select_block(blocks[-1].id)
    preview_calls = []

    def observe_preview(store, version_id, path, *, interval, cancel, edit):
        assert store.list_clips(version_id) == saved
        preview_calls.append(interval)
        return path

    monkeypatch.setattr(application, "preview_draft", observe_preview)
    editor.draft_button.click()
    wait_for(lambda: window._task is None)
    assert not preview_calls
    assert "Пересоберите черновик" in window.statusBar().currentMessage()
    assert window.store.list_clips(window.version_id) == saved

    (window.store.directory / "take-1.wav").rename(tmp_path / "missing-take.wav")
    key("Key_F5")
    export = window.export_page
    export.destination.setText(str(tmp_path / "Пакет"))
    export.refresh()
    assert not export.export.isEnabled()
    row = next(
        export.checks.item(i)
        for i in range(export.checks.count())
        if "файл дубля недоступен" in export.checks.item(i).text()
    )
    export.checks.itemActivated.emit(row)
    assert window.mode_pages.currentWidget() is editor
    assert window.block.order == 0
