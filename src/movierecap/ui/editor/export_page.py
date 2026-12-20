"""Resolve package options and preflight for the currently selected version."""

import shutil
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING

from PySide6.QtCore import QSignalBlocker, Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from movierecap import application

from ..playback import time_label
from ..widgets import OPERATION_ERRORS, button
from .checks import Issue, destination_space, issues_for, read_draft

if TYPE_CHECKING:
    from ..window import MainWindow

_ROLE = Qt.ItemDataRole.UserRole


class ExportPage(QWidget):
    def __init__(self, window: "MainWindow") -> None:
        super().__init__()
        self.window = window
        self._issues: list[Issue] = []
        self._output: Path | None = None
        self._version_id: str | None = None
        layout = QVBoxLayout(self)
        self.summary = QLabel()
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.summary)
        options = QFormLayout()
        self.mode = QComboBox()
        self.mode.addItem("Ссылки на фильм", False)
        self.mode.addItem("Переносимый пакет", True)
        self.mode.currentIndexChanged.connect(self._settings_changed)
        options.addRow("Режим", self.mode)
        self.handles = QSpinBox()
        self.handles.setRange(0, 100_000)
        self.handles.setSuffix(" кадр.")
        self.handles.valueChanged.connect(self._settings_changed)
        options.addRow("Запас до и после плана", self.handles)
        self.preview = QCheckBox("Проверочный MP4")
        self.preview.toggled.connect(self._settings_changed)
        options.addRow(self.preview)
        self.contents = QLabel()
        self.contents.setWordWrap(True)
        options.addRow("Состав пакета", self.contents)
        destination = QHBoxLayout()
        self.destination = QLineEdit()
        self.destination.setAccessibleName("Новая папка выпуска")
        self.destination.setPlaceholderText("Выберите путь к новой папке")
        self.destination.editingFinished.connect(self.refresh)
        destination.addWidget(self.destination, 1)
        destination.addWidget(button("Выбрать…", self._choose_directory))
        options.addRow("Папка выпуска", destination)
        self.space = QLabel()
        options.addRow("Свободно на диске", self.space)
        layout.addLayout(options)
        layout.addWidget(QLabel("Проверка перед экспортом"))
        self.checks = QListWidget()
        self.checks.setAccessibleName("Проверка перед экспортом")
        self.checks.itemClicked.connect(self._open_issue)
        self.checks.itemActivated.connect(self._open_issue)
        layout.addWidget(self.checks, 1)
        actions = QHBoxLayout()
        actions.addWidget(button("Проверить снова", self.refresh))
        self.export = button("Создать пакет для Resolve", self.publish)
        actions.addWidget(self.export)
        self.open_output = button("Открыть папку", self._open_output)
        actions.addWidget(self.open_output)
        layout.addLayout(actions)
        self.result = QLabel()
        self.result.setTextFormat(Qt.TextFormat.PlainText)
        self.result.setWordWrap(True)
        self.result.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.result)
        self.reset()

    def reset(self) -> None:
        self._version_id = None
        self._output = None
        self.destination.clear()
        self.result.clear()
        self.open_output.setEnabled(False)

    def _settings_changed(self) -> None:
        portable = bool(self.mode.currentData())
        self.handles.setEnabled(portable)
        media = "нарезанные фрагменты фильма" if portable else "ссылки на оригинал фильма"
        preview = ", preview.mp4" if self.preview.isChecked() else ""
        self.contents.setText(
            f"XML, голос, звук фильма, заглушки при необходимости, {media}{preview}"
        )
        if self._version_id is not None:
            settings = self.window.settings
            key = f"{self.window._project_key}/export"
            settings.setValue(f"{key}/portable", portable)
            settings.setValue(f"{key}/handles", self.handles.value())
            settings.setValue(f"{key}/preview", self.preview.isChecked())

    def _restore_options(self) -> None:
        settings = self.window.settings
        key = f"{self.window._project_key}/export"
        with QSignalBlocker(self.mode), QSignalBlocker(self.handles), QSignalBlocker(self.preview):
            self.mode.setCurrentIndex(int(settings.value(f"{key}/portable", False, type=bool)))
            self.handles.setValue(settings.value(f"{key}/handles", 0, type=int))
            self.preview.setChecked(settings.value(f"{key}/preview", False, type=bool))

    def _choose_directory(self) -> None:
        store = self.window.store
        suggested = self.destination.text() or str(store.directory / "Выпуск")
        filename, _ = QFileDialog.getSaveFileName(
            self, "Новая папка выпуска", suggested, "Папка выпуска (*)"
        )
        if filename:
            self.destination.setText(filename)
            self.refresh()

    def _destination(self) -> Path | None:
        text = self.destination.text().strip()
        return Path(text).expanduser().absolute() if text else None

    def refresh(self) -> None:
        store, version_id = self.window.store, self.window.version_id
        if version_id != self._version_id:
            self.reset()
            self._version_id = version_id
            self._restore_options()
        self._settings_changed()
        self._issues = []
        self.checks.clear()
        destination = self._destination()
        snapshot = None
        title = self.window.versions.currentText()
        taken = 0
        if store is not None and version_id is not None:
            blocks = store.list_blocks(version_id)
            takes = store.list_takes(version_id)
            taken = sum(take.selected and take.sample_count > 0 for take in takes)
            try:
                snapshot = read_draft(store, version_id)
            except (*OPERATION_ERRORS, KeyError) as exc:
                fallback = issues_for(store, blocks, takes, store.list_clips(version_id))
                self._issues.extend(fallback)
                if not any(issue.blocking and issue.clip_id is None for issue in fallback):
                    where = next((block.id for block in blocks if block.id in str(exc)), None)
                    self._issues.append(Issue(str(exc), where, blocking=True))
            else:
                self._issues = issues_for(store, blocks, takes, list(snapshot.clips))
                if snapshot.settings.get("needs_rebuild"):
                    self._issues.append(
                        Issue(
                            "Озвучка изменила границы абзацев. Пересоберите черновик.",
                            blocking=True,
                        )
                    )
        else:
            self._issues.append(Issue("Выберите версию пересказа.", blocking=True))
        if snapshot is not None and not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
            self._issues.append(
                Issue("FFmpeg и ffprobe должны быть доступны в PATH.", blocking=True)
            )

        duration_frames = snapshot.settings.get("duration_frames", 0) if snapshot else 0
        duration = (
            time_label(int(duration_frames * 1000 / snapshot.frame_rate)) if snapshot else "—"
        )
        self.summary.setText(
            f"{title} · {duration} · Принято дублей: {taken}" if title else "Нет версии"
        )
        self.space.setText("—")
        if destination is not None:
            free, problem = destination_space(destination, snapshot)
            if free:
                self.space.setText(f"{free / (1024**3):.2f} ГиБ")
            if problem is not None:
                self._issues.append(problem)
        elif version_id is not None:
            self._issues.append(
                Issue("Укажите новую папку выпуска.", blocking=True, destination=True)
            )
        for issue in self._issues:
            row = QListWidgetItem(f"{'Ошибка' if issue.blocking else 'Проверить'} · {issue.text}")
            row.setData(_ROLE, issue)
            row.setToolTip(issue.text)
            self.checks.addItem(row)
        if not self._issues:
            self.checks.addItem("Готово к экспорту")
        self.export.setEnabled(not any(issue.blocking for issue in self._issues))

    def _open_issue(self, row: QListWidgetItem) -> None:
        issue = row.data(_ROLE)
        if issue is None:
            return
        if issue.block_id is not None:
            self.window.set_mode(2)
            self.window.editor.open_issue(issue)
        elif issue.destination:
            self.destination.setFocus()

    def publish(self) -> None:
        self.refresh()
        version_id, destination = self.window.version_id, self._destination()
        if not self.export.isEnabled() or version_id is None or destination is None:
            return
        portable = bool(self.mode.currentData())
        handles = self.handles.value() if portable else 0
        include_preview = self.preview.isChecked()
        cancel = Event()
        self.window._run_task(
            "Создание пакета для Resolve…",
            lambda store: application.export_resolve(
                store,
                version_id,
                destination,
                portable=portable,
                handle_frames=handles,
                include_preview=include_preview,
                cancel=cancel.is_set,
            ),
            lambda _snapshot: self._published(destination),
            cancel=cancel,
        )

    def _published(self, destination: Path) -> None:
        self._output = destination
        self.open_output.setEnabled(True)
        self.result.setText(
            f"Пакет готов: {destination}\n"
            "В DaVinci Resolve Studio выберите File → Import Timeline и откройте timeline.xml. "
            "Если пакет перенесён, перепривяжите медиа к файлам пакета по manifest.json."
        )
        self.refresh()

    def _open_output(self) -> None:
        if self._output is not None:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._output)))
