"""Project, version and paragraph navigation for the manual workspace."""

from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from threading import Event

from PySide6.QtCore import (
    QByteArray,
    QObject,
    QRunnable,
    QSettings,
    QSignalBlocker,
    Qt,
    QThread,
    QThreadPool,
    QUrl,
    Signal,
    Slot,
)
from PySide6.QtGui import (
    QGuiApplication,
    QKeySequence,
    QPixmap,
    QShortcut,
    QStandardItem,
    QStandardItemModel,
)
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListView,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from movierecap.contracts import ScriptBlock, SourceInterval, Take
from movierecap.export.control import ExportCancelled
from movierecap.project import ProjectStore

from .editor.export_page import ExportPage
from .editor.page import EditorPage
from .playback import MoviePlayer, time_label
from .widgets import OPERATION_ERRORS as _OPERATION_ERRORS
from .widgets import button as _button

_USER_ROLE = Qt.ItemDataRole.UserRole


class _ProjectTask(QThread):
    """Run one user request using a connection owned by this thread."""

    def __init__(
        self,
        directory: Path,
        operation: Callable[[ProjectStore], object],
        on_result: Callable,
        parent: QWidget,
        cancel: Event | None,
    ) -> None:
        super().__init__(parent)
        self.directory = directory
        self.operation = operation
        self.on_result = on_result
        self.cancel = cancel
        self.result = None
        self.failure: Exception | None = None

    def run(self) -> None:
        try:
            with ProjectStore.open(self.directory) as store:
                self.result = self.operation(store)
        except Exception as exc:  # noqa: BLE001 - forward failures to the GUI thread
            self.failure = exc


class _ScriptCheckSignals(QObject):
    finished = Signal(int, str)


class _ScriptCheck(QRunnable):
    """Compare the Markdown snapshot without disabling workspace actions."""

    def __init__(self, directory: Path, version_id: str, path: Path, generation: int) -> None:
        super().__init__()
        self.directory = directory
        self.version_id = version_id
        self.path = path
        self.generation = generation
        self.signals = _ScriptCheckSignals()

    def run(self) -> None:
        path = self.path
        try:
            with ProjectStore.open(self.directory) as store:
                markdown = store.script_state(self.version_id).markdown
            changed = markdown is not None and path.read_bytes() != markdown.encode("utf-8")
            text = f"⚠ {path.name} · Изменён в Obsidian" if changed else path.name
        except (*_OPERATION_ERRORS, KeyError) as exc:
            text = f"⚠ Не удалось проверить сценарий: {exc}"
        self.signals.finished.emit(self.generation, text)


def _text_panel(name: str, *, size: int | None = None) -> QPlainTextEdit:
    panel = QPlainTextEdit()
    panel.setReadOnly(True)
    panel.setAccessibleName(name)
    if size is not None:
        font = panel.font()
        font.setPointSize(size)
        panel.setFont(font)
    return panel


class MainWindow(QMainWindow):
    """Shared UI state is keyed by project, version and paragraph ID."""

    def __init__(self, settings: QSettings | None = None, *, restore: bool = True) -> None:
        super().__init__()
        self.settings = (
            settings if settings is not None else QSettings("MovieRecap", "MovieRecap Studio")
        )
        self.store: ProjectStore | None = None
        self.version_id: str | None = None
        self.block: ScriptBlock | None = None
        self.blocks: dict[str, ScriptBlock] = {}
        self.takes: dict[str, list[Take]] = {}
        self._task: _ProjectTask | None = None
        self._secondary: QDialog | None = None
        self._secondary_text: QPlainTextEdit | None = None
        self._secondary_screen = None
        self._project_key = ""
        self._media_path: Path | None = None
        self._film_duration_us: int | None = None
        self._script_path: Path | None = None
        self._script_generation = 0
        self._materials_layout: QByteArray | None = None

        self.setWindowTitle("MovieRecap Studio")
        self.resize(1120, 770)
        self.dub = QMediaPlayer(self)
        self.dub_audio = QAudioOutput(self)
        self.dub.setAudioOutput(self.dub_audio)
        self.dub.errorOccurred.connect(
            lambda error, text: self.statusBar().showMessage(f"Ошибка озвучки: {text}", 9000)
        )
        self.dub.playbackStateChanged.connect(self._dub_state)
        self._build()
        self._refresh_recent()
        self._restore_layout()
        if restore and (directory := self.settings.value("lastProject", "", type=str)):
            try:
                self.open_project(Path(directory))
            except _OPERATION_ERRORS as exc:
                self.statusBar().showMessage(f"Не удалось открыть последний проект: {exc}")

    def _build(self) -> None:
        self.pages = QStackedWidget()
        self.pages.addWidget(self._build_welcome())
        self.pages.addWidget(self._build_workspace())
        self.setCentralWidget(self.pages)

        projects = self.menuBar().addMenu("Проекты")
        projects.addAction("Новый проект…", self._choose_project_to_create)
        projects.addAction("Открыть проект…", self._choose_project_to_open)
        self.recent_menu = projects.addMenu("Недавние проекты")
        self.close_action = projects.addAction("Закрыть проект", self.close_project)
        self.close_action.setEnabled(False)
        self.display_menu = self.menuBar().addMenu("2-й экран")
        self.display_menu.aboutToShow.connect(self._fill_display_menu)
        QGuiApplication.instance().screenRemoved.connect(self._screen_removed)
        help_menu = self.menuBar().addMenu("Справка")
        help_menu.addAction("Клавиши", QKeySequence("F1"), self._help)

        self._shortcut("F2", lambda: self.set_mode(0))
        self._shortcut("F3", lambda: self.set_mode(1))
        self._shortcut("F4", lambda: self.set_mode(2))
        self._shortcut("F5", lambda: self.set_mode(3))
        self._shortcut("F12", self._show_display_menu)
        for key, action in (
            ("F6", self.editor.toggle_source),
            ("F7", lambda: self.editor.go_problem(1)),
            ("Shift+F7", lambda: self.editor.go_problem(-1)),
            ("F9", self.editor.repeat_preview),
            ("F11", self.editor.fullscreen),
            ("Esc", self.editor.reset_edit),
            ("Alt+Backspace", lambda: self.editor.undo_redo(undo=True)),
            ("Alt+Shift+Backspace", lambda: self.editor.undo_redo(undo=False)),
        ):
            self._shortcut(key, lambda callback=action: self._editor_action(callback))
        for widget in (self.movie.video, self.editor.draft.video):
            for key, action in (
                ("Left", lambda: self.editor.step(-1)),
                ("Right", lambda: self.editor.step(1)),
                ("Shift+Left", lambda: self.editor.jump_cut(-1)),
                ("Shift+Right", lambda: self.editor.jump_cut(1)),
                ("Home", lambda: self.editor.mark_trim(start=True)),
                ("End", lambda: self.editor.mark_trim(start=False)),
                ("Up", lambda: self._move_block(-1)),
                ("Down", lambda: self._move_block(1)),
                ("Return", self.editor.apply_edit),
                ("Enter", self.editor.apply_edit),
            ):
                self._shortcut(key, lambda callback=action: self._editor_action(callback), widget)
        self._shortcut("Space", self._toggle_playback, self.block_list)
        self._shortcut(
            "Space",
            lambda: self._editor_action(self.editor.active_player.toggle),
            self.editor.table,
        )
        self._shortcut("Space", self.editor.draft.toggle, self.editor.draft.video)
        self._shortcut("Space", self._toggle_dub, self.take_box)
        self._shortcut("Return", self._accept_next, self.take_box)
        self._shortcut("Enter", self._accept_next, self.take_box)
        self._shortcut("Space", self.movie.toggle, self.movie.video)
        self.movie.video.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.summary = QLabel()
        self.cancel_task = _button("Отменить операцию", self._cancel_task)
        self.statusBar().addPermanentWidget(self.cancel_task)
        self.cancel_task.hide()
        self.statusBar().addPermanentWidget(self.summary)

    def _editor_action(self, action: Callable) -> None:
        if (
            self.store is not None
            and self._task is None
            and self.mode_pages.currentIndex() == 2
            and not isinstance(self.focusWidget(), (QLineEdit, QAbstractSpinBox, QComboBox))
        ):
            action()

    def _shortcut(self, key: str, action: Callable, widget: QWidget | None = None) -> None:
        shortcut = QShortcut(QKeySequence(key), self if widget is None else widget)
        shortcut.setAutoRepeat(False)
        if widget is not None:
            shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
        shortcut.activated.connect(action)

    def _build_welcome(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        title = QLabel("MovieRecap Studio")
        title_font = title.font()
        title_font.setPointSize(22)
        title.setFont(title_font)
        layout.addWidget(title)
        layout.addWidget(QLabel("Откройте папку проекта или создайте новый проект."))
        row = QHBoxLayout()
        row.addWidget(_button("Открыть проект…", self._choose_project_to_open))
        row.addWidget(_button("Новый проект…", self._choose_project_to_create))
        row.addStretch()
        layout.addLayout(row)
        layout.addWidget(QLabel("Недавние проекты"))
        self.recent_list = QComboBox()
        layout.addWidget(self.recent_list)
        self.recent_button = _button("Открыть недавний", self._open_recent)
        layout.addWidget(self.recent_button, alignment=Qt.AlignmentFlag.AlignLeft)
        layout.addStretch()
        return page

    def _build_workspace(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        self.workspace_header = QWidget()
        header = QHBoxLayout(self.workspace_header)
        header.setContentsMargins(0, 0, 0, 0)
        self.project_name = QLabel()
        self.project_name.setTextFormat(Qt.TextFormat.PlainText)
        self.project_name.setWordWrap(True)
        header.addWidget(self.project_name, 1)
        self.versions = QComboBox()
        self.versions.setAccessibleName("Версия пересказа")
        self.versions.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.versions.setMinimumContentsLength(12)
        self.versions.currentIndexChanged.connect(self._version_changed)
        header.addWidget(self.versions, 1)
        header.addWidget(_button("Новая версия…", self._new_version))
        self.copy_button = _button("Копировать…", self._copy_version)
        header.addWidget(self.copy_button)
        self.delete_button = _button("Удалить…", self._delete_version)
        header.addWidget(self.delete_button)
        layout.addWidget(self.workspace_header)

        self.workspace_modes = QWidget()
        modes = QHBoxLayout(self.workspace_modes)
        modes.setContentsMargins(0, 0, 0, 0)
        self.mode_buttons = []
        for index, text in enumerate(("Материалы", "Озвучка", "Монтаж", "Экспорт")):
            button = _button(text, lambda checked=False, i=index: self.set_mode(i))
            button.setCheckable(True)
            button.setToolTip(f"{text} (F{index + 2})")
            modes.addWidget(button)
            self.mode_buttons.append(button)
        modes.addStretch()
        layout.addWidget(self.workspace_modes)

        self.block_model = QStandardItemModel(self)
        self.block_list = QListView()
        self.block_list.setAccessibleName("Абзацы сценария")
        self.block_list.setModel(self.block_model)
        self.block_list.setEditTriggers(QListView.EditTrigger.NoEditTriggers)
        self.block_list.setUniformItemSizes(True)
        self.block_list.selectionModel().currentChanged.connect(self._block_changed)
        self._shortcut("Return", self._play_block, self.block_list)
        self._shortcut("Enter", self._play_block, self.block_list)
        self.block_list.doubleClicked.connect(self._play_block)

        self.mode_pages = QStackedWidget()
        self.mode_pages.addWidget(self._build_materials())
        self.mode_pages.addWidget(self._build_voice())
        self.editor = EditorPage(self)
        self.export_page = ExportPage(self)
        self.mode_pages.addWidget(self.editor)
        self.mode_pages.addWidget(self.export_page)
        self.horizontal = QSplitter()
        self.horizontal.addWidget(self.block_list)
        self.horizontal.addWidget(self.mode_pages)
        self.horizontal.setChildrenCollapsible(False)
        self.horizontal.setSizes([320, 780])

        self.vertical = QSplitter(Qt.Orientation.Vertical)
        self.vertical.addWidget(self.horizontal)
        self.context = self._build_context()
        self.vertical.addWidget(self.context)
        self.vertical.setChildrenCollapsible(False)
        self.vertical.setStretchFactor(0, 1)
        self.vertical.setStretchFactor(1, 0)
        layout.addWidget(self.vertical)
        self.mode_buttons[0].setChecked(True)
        return page

    def _build_materials(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        form = QFormLayout()
        self.film_label = QLabel()
        self.film_label.setTextFormat(Qt.TextFormat.PlainText)
        self.film_label.setWordWrap(True)
        self.film_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        film_row = QHBoxLayout()
        film_row.addWidget(self.film_label, 1)
        film_row.addWidget(_button("Выбрать фильм…", self._choose_movie))
        form.addRow("Фильм", film_row)
        self.audio_tracks = QComboBox()
        self.audio_tracks.currentIndexChanged.connect(self._select_audio)
        audio_row = QHBoxLayout()
        audio_row.addWidget(self.audio_tracks, 1)
        self.video_tools = QPushButton("Подготовка видео")
        menu = QMenu(self.video_tools)
        menu.addAction("Проверить поля…", self._diagnose_fields)
        menu.addAction("Сохранить CFR MP4…", lambda: self._save_copy(deinterlace=False))
        menu.addAction(
            "Сохранить CFR MP4 с обработкой полей…", lambda: self._save_copy(deinterlace=True)
        )
        self.video_tools.setMenu(menu)
        audio_row.addWidget(self.video_tools)
        form.addRow("Аудиодорожка", audio_row)
        self.script_label = QLabel()
        self.script_label.setTextFormat(Qt.TextFormat.PlainText)
        self.script_label.setWordWrap(True)
        script_row = QHBoxLayout()
        script_row.addWidget(self.script_label, 1)
        self.import_script = _button("Выбрать Markdown…", self._choose_script)
        self.update_script = _button("Обновить из Obsidian", self._update_script)
        script_row.addWidget(self.import_script)
        script_row.addWidget(self.update_script)
        form.addRow("Сценарий", script_row)
        layout.addLayout(form)
        self.script_text = _text_panel("Текст выбранного абзаца")
        self.movie = MoviePlayer()
        self.movie.starting.connect(self.dub.stop)
        self.material_splitter = QSplitter()
        self.material_splitter.setChildrenCollapsible(False)
        self.material_splitter.addWidget(self.script_text)
        self.material_splitter.addWidget(self.movie)
        self.material_splitter.setSizes([240, 520])
        layout.addWidget(self.material_splitter, 1)
        return page

    def _build_voice(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        self.voice_summary = QLabel()
        self.before = QLabel()
        self.after = QLabel()
        for label in (self.before, self.after):
            label.setWordWrap(True)
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setStyleSheet("color: #92969f")
        self.voice_text = _text_panel("Текст для озвучки", size=22)
        self.voice_text.verticalScrollBar().valueChanged.connect(self._sync_secondary_scroll)
        layout.addWidget(self.voice_summary)
        layout.addWidget(self.before)
        layout.addWidget(self.voice_text, 1)
        layout.addWidget(self.after)
        return page

    def _build_context(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        frame_row = QHBoxLayout()
        self.intervals = QComboBox()
        self.intervals.currentIndexChanged.connect(self._update_interval_controls)
        self.intervals.setAccessibleName("Интервалы фильма для абзаца")
        frame_row.addWidget(self.intervals, 1)
        self.fragment_button = _button("Смотреть фрагмент", self._play_block)
        frame_row.addWidget(self.fragment_button)
        self.frame_buttons = []
        for index, title in enumerate(("Начало", "Середина", "Конец")):
            button = _button(title, lambda checked=False, i=index: self._show_frame(i))
            frame_row.addWidget(button)
            self.frame_buttons.append(button)
        layout.addLayout(frame_row)

        dub_row = QHBoxLayout()
        self.take_box = QComboBox()
        self.take_box.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.take_box.setMinimumContentsLength(12)
        self.take_box.setAccessibleName("Дубли выбранного абзаца")
        self.take_box.currentIndexChanged.connect(self._take_changed)
        dub_row.addWidget(self.take_box, 1)
        self.wav_button = _button("Импорт WAV…", self._choose_wav)
        dub_row.addWidget(self.wav_button)
        self.listen_button = _button("Прослушать", self._toggle_dub)
        self.listen_button.setToolTip("Прослушать или остановить выбранный дубль (Пробел)")
        dub_row.addWidget(self.listen_button)
        self.accept_button = _button("Принять и дальше", self._accept_next)
        self.accept_button.setToolTip("Принять выбранный дубль, перейти дальше (Enter в списке)")
        dub_row.addWidget(self.accept_button)
        layout.addLayout(dub_row)
        return page

    def _restore_layout(self) -> None:
        geometry = self.settings.value("layout/window")
        if isinstance(geometry, QByteArray):
            self.restoreGeometry(geometry)
        if not any(
            screen.availableGeometry().contains(self.frameGeometry().center())
            for screen in QGuiApplication.screens()
        ):
            area = QGuiApplication.primaryScreen().availableGeometry()
            self.move(area.topLeft())
        for key, splitter in self._splitters():
            state = self.settings.value(f"layout/{key}")
            if isinstance(state, QByteArray):
                splitter.restoreState(state)

    def _splitters(self) -> tuple[tuple[str, QSplitter], ...]:
        return (
            ("horizontal", self.horizontal),
            ("vertical", self.vertical),
            ("materials", self.material_splitter),
        )

    def closeEvent(self, event) -> None:
        if self._task is not None:
            self.statusBar().showMessage("Дождитесь завершения текущей операции.")
            event.ignore()
            return
        if self.isFullScreen():
            self.editor.fullscreen()
        self.settings.setValue("layout/window", self.saveGeometry())
        for key, splitter in self._splitters():
            state = self._materials_layout if key == "materials" else None
            self.settings.setValue(
                f"layout/{key}", state if state is not None else splitter.saveState()
            )
        self.settings.sync()
        self._close_secondary()
        self._release_project()
        super().closeEvent(event)

    def _recent_paths(self) -> list[str]:
        return self.settings.value("recentProjects", [], type=list)

    def _refresh_recent(self) -> None:
        self.recent_list.clear()
        self.recent_menu.clear()
        for path in self._recent_paths():
            self.recent_list.addItem(Path(path).name, path)
            self.recent_list.setItemData(
                self.recent_list.count() - 1, path, Qt.ItemDataRole.ToolTipRole
            )
            self.recent_menu.addAction(path, lambda checked=False, p=path: self._try_open(Path(p)))
        self.recent_button.setEnabled(self.recent_list.count() > 0)
        self.recent_menu.setEnabled(self.recent_list.count() > 0)

    def _open_recent(self) -> None:
        if path := self.recent_list.currentData():
            self._try_open(Path(path))

    def _try_open(self, path: Path) -> None:
        try:
            self.open_project(path)
        except _OPERATION_ERRORS as exc:
            self._failure("Не удалось открыть проект", exc)

    def _choose_project_to_open(self) -> None:
        if directory := QFileDialog.getExistingDirectory(self, "Открыть папку проекта"):
            self._try_open(Path(directory))

    def _choose_project_to_create(self) -> None:
        directory = QFileDialog.getExistingDirectory(self, "Папка нового проекта")
        if not directory:
            return
        title, ok = QInputDialog.getText(
            self, "Новый проект", "Название:", text=Path(directory).name
        )
        if ok and title.strip():
            try:
                self.create_project(Path(directory), title.strip())
            except _OPERATION_ERRORS as exc:
                self._failure("Не удалось создать проект", exc)

    def create_project(self, directory: Path, title: str) -> None:
        if self._task is None:
            self._use_project(ProjectStore.create(directory, title))

    def open_project(self, directory: Path) -> None:
        if self._task is None:
            self._use_project(ProjectStore.open(directory))

    def _release_project(self) -> None:
        self._script_generation += 1
        self.editor.release()
        self.movie.set_source(None)
        self.export_page.reset()
        self.dub.stop()
        self.dub.setSource(QUrl())
        if self.store is not None:
            self.store.close()
        self.store = None

    def _use_project(self, store: ProjectStore) -> None:
        try:
            project = store.project
        except _OPERATION_ERRORS:
            store.close()
            raise
        self._release_project()
        self.store = store
        self._project_key = f"projects/{project.id}"
        self.version_id = None
        loaded = False
        try:
            self.project_name.setText(project.title)
            self.project_name.setToolTip(str(store.directory))
            self._refresh_movie()
            selected = self.settings.value(f"{self._project_key}/version", "", type=str)
            self._refresh_versions(selected)
            mode = self.settings.value(f"{self._project_key}/mode", 0, type=int)
            self.set_mode(mode if 0 <= mode < self.mode_pages.count() else 0)
            loaded = True
        finally:
            if not loaded:
                self._return_to_welcome()
        self.setWindowTitle(f"{project.title} — MovieRecap Studio")
        path = str(store.directory)
        self.settings.setValue("lastProject", path)
        recent = [item for item in self._recent_paths() if item != path]
        self.settings.setValue("recentProjects", [path, *recent[:7]])
        self._refresh_recent()
        self.pages.setCurrentIndex(1)
        self.close_action.setEnabled(True)

    def close_project(self) -> None:
        if self._task is not None:
            return
        self._return_to_welcome()
        self.settings.remove("lastProject")

    def _return_to_welcome(self) -> None:
        if self.isFullScreen():
            self.editor.fullscreen()
        self._close_secondary()
        self._release_project()
        self.pages.setCurrentIndex(0)
        self.close_action.setEnabled(False)
        self.summary.clear()
        self.setWindowTitle("MovieRecap Studio")

    def _refresh_versions(self, preferred: str | None = None) -> None:
        if self.store is None:
            return
        with QSignalBlocker(self.versions):
            self.versions.clear()
            for version in self.store.list_versions():
                self.versions.addItem(version.title, version.id)
            selected = self.versions.findData(preferred)
            self.versions.setCurrentIndex(max(0, selected) if self.versions.count() else -1)
        self._version_changed()

    def _version_changed(self) -> None:
        if self.store is None:
            return
        self.movie.clear_interval()
        self.movie.pause()
        self.dub.stop()
        self.version_id = self.versions.currentData()
        self.editor.reset_version()
        self.settings.setValue(f"{self._project_key}/version", self.version_id or "")
        self.copy_button.setEnabled(self.version_id is not None)
        self.delete_button.setEnabled(self.version_id is not None)
        self._refresh_script()
        self._refresh_blocks()
        self._check_script_source()

    def _new_version(self) -> None:
        if self.store is None:
            return
        title, ok = QInputDialog.getText(self, "Новая версия", "Название:")
        if ok and title.strip():
            try:
                self._refresh_versions(self.store.create_version(title.strip()).id)
                self.statusBar().showMessage("Версия создана", 4000)
            except _OPERATION_ERRORS as exc:
                self._failure("Не удалось создать версию", exc)

    def _copy_version(self) -> None:
        if self.version_id is None:
            return
        version_id = self.version_id
        suggested = f"{self.versions.currentText()} — копия"
        title, ok = QInputDialog.getText(self, "Копировать версию", "Название:", text=suggested)
        if ok and title.strip():
            self._run_task(
                "Копирование версии…",
                lambda store: store.copy_version(version_id, title.strip()),
                lambda version: self._refresh_versions(version.id),
            )

    def _delete_version(self) -> None:
        if self.store is None or self.version_id is None:
            return
        answer = QMessageBox.question(
            self,
            "Удалить версию",
            f"Удалить версию «{self.versions.currentText()}» и её правки из проекта?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            try:
                self.store.delete_version(self.version_id)
                self._refresh_versions()
                self.statusBar().showMessage("Версия удалена", 4000)
            except _OPERATION_ERRORS as exc:
                self._failure("Не удалось удалить версию", exc)

    def set_mode(self, index: int) -> None:
        if self.store is None or self._task is not None:
            return
        previous = self.mode_pages.currentIndex()
        if previous == 2 and index != 2:
            self.editor.deactivate()
        if index == 2:
            if self.material_splitter.indexOf(self.movie) != -1:
                self._materials_layout = self.material_splitter.saveState()
            self.editor.attach_movie()
        elif self.material_splitter.indexOf(self.movie) == -1:
            self.material_splitter.insertWidget(1, self.movie)
            if self._materials_layout is not None:
                self.material_splitter.restoreState(self._materials_layout)
                self._materials_layout = None
        self.mode_pages.setCurrentIndex(index)
        self.context.setVisible(index < 2)
        for position, button in enumerate(self.mode_buttons):
            button.setChecked(position == index)
        self.settings.setValue(f"{self._project_key}/mode", index)
        if index in (1, 3):
            self.movie.pause()
        if index != 1:
            self.dub.stop()
        if index == 3:
            self.export_page.refresh()

    def select_block(self, block_id: str | None) -> None:
        for row, key in enumerate(self.blocks):
            if key == block_id:
                self.block_list.setCurrentIndex(self.block_model.index(row, 0))
                return

    def _move_block(self, step: int) -> None:
        current = self.block_list.currentIndex().row()
        index = self.block_model.index(current + step, 0)
        if index.isValid():
            self.block_list.setCurrentIndex(index)

    def _block_key(self) -> str:
        return f"{self._project_key}/blocks/{self.version_id}"

    def _refresh_blocks(self) -> None:
        self.blocks = {}
        self.takes = defaultdict(list)
        if self.store is not None and self.version_id is not None:
            self.blocks = {block.id: block for block in self.store.list_blocks(self.version_id)}
            for take in self.store.list_takes(self.version_id):
                self.takes[take.block_id].append(take)

        preferred = self.settings.value(self._block_key(), "", type=str)
        row = 0
        voiced = 0
        selection = self.block_list.selectionModel()
        with QSignalBlocker(selection):
            self.block_model.clear()
            for number, block in enumerate(self.blocks.values(), 1):
                accepted = next((take for take in self.takes[block.id] if take.selected), None)
                status = self._block_status(block, accepted)
                voiced += status == "✓ Озвучен"
                frames = self._frame_status(block)
                excerpt = " ".join(block.text.split())[:82]
                item = QStandardItem(f"{number:02}  {status}{frames}  —  {excerpt}")
                item.setData(block.id, _USER_ROLE)
                item.setToolTip(f"{status}{frames}\n{block.text}")
                self.block_model.appendRow(item)
                if block.id == preferred:
                    row = number - 1
            self.block_list.setCurrentIndex(self.block_model.index(row, 0))
        self.voice_summary.setText(f"Озвучено {voiced} из {len(self.blocks)}")
        self.editor.invalidate()
        self._block_changed(self.block_list.currentIndex())
        self.editor.refresh()
        if self.mode_pages.currentIndex() == 3 and self.store is not None:
            self.export_page.refresh()

    def _block_status(self, block: ScriptBlock, accepted: Take | None) -> str:
        if accepted is None:
            return "○ Дубль не принят" if self.takes[block.id] else "○ Нет записи"
        if self._take_path(accepted) is None:
            return "⚠ Файл дубля недоступен"
        if self._needs_review(accepted, block):
            return "⚠ Проверить озвучку"
        return "✓ Озвучен"

    def _frame_status(self, block: ScriptBlock) -> str:
        if not block.source_intervals and not block.is_intro:
            return " · ⚠ Нет метки"
        if self._film_duration_us is not None and any(
            interval.end_us > self._film_duration_us for interval in block.source_intervals
        ):
            return " · ⚠ Метка вне фильма"
        return ""

    def _block_changed(self, current, previous=None) -> None:
        self.movie.clear_interval()
        self.block = self.blocks.get(current.data(_USER_ROLE))
        self.dub.stop()
        block = self.block
        if block is not None:
            self.settings.setValue(self._block_key(), block.id)
        placeholder = (
            "Выберите или создайте версию."
            if self.version_id is None
            else ("Импортируйте сценарий Markdown, чтобы увидеть абзацы.")
        )
        text = block.text if block is not None else placeholder
        notes = f"\n\nПометки:\n{block.notes}" if block is not None and block.notes else ""
        self.script_text.setPlainText(text + notes)
        self.voice_text.setPlainText(text)
        if self._secondary_text is not None:
            self._secondary_text.setPlainText(text)
        row = current.row()
        self.before.setText(self._context_excerpt(row - 1) if row >= 1 else "")
        self.after.setText(self._context_excerpt(row + 1) if row >= 0 else "")
        if block is None:
            self.summary.setText("Нет абзацев")
        else:
            self.summary.setText(f"Абзац {row + 1} из {len(self.blocks)} · Сохранено")
        self._refresh_intervals()
        self._refresh_takes()
        self.editor.select_block()

    def _context_excerpt(self, row: int) -> str:
        block_id = self.block_model.index(row, 0).data(_USER_ROLE)
        block = self.blocks.get(block_id)
        if block is None:
            return ""
        text = " ".join(block.text.split())
        return f"{text[:160]}…" if len(text) > 160 else text

    def _refresh_intervals(self) -> None:
        with QSignalBlocker(self.intervals):
            self.intervals.clear()
            if self.block is not None:
                for interval in self.block.source_intervals:
                    start = time_label(interval.start_us // 1000)
                    end = time_label((interval.end_us + 999) // 1000)
                    self.intervals.addItem(f"{start} → {end}", interval)
            self.intervals.setEnabled(self.intervals.count() > 0)
            if not self.intervals.count():
                self.intervals.addItem("Нет привязанных кадров")
        self._update_interval_controls()

    def _update_interval_controls(self) -> None:
        interval = self.intervals.currentData()
        playable = (
            interval is not None
            and self._media_path is not None
            and self._film_duration_us is not None
            and interval.end_us <= self._film_duration_us
        )
        for button in (self.fragment_button, *self.frame_buttons):
            button.setEnabled(playable)

    def _play_block(self, *_args) -> None:
        if self.mode_pages.currentIndex() == 2:
            self.editor.play_block()
            return
        interval = self.intervals.currentData()
        if interval is not None and self.fragment_button.isEnabled():
            self.set_mode(0)
            self.movie.play_interval(interval)

    def _show_frame(self, location: int) -> None:
        interval: SourceInterval | None = self.intervals.currentData()
        path = self._media_path
        if interval is None or path is None:
            return
        self.movie.pause()
        time_us = (
            interval.start_us,
            (interval.start_us + interval.end_us) // 2,
            interval.end_us - 1,
        )[location]

        def extract(store: ProjectStore) -> bytes:
            from movierecap.media import frame_png

            asset = store.get_media()
            if asset is None or time_us >= asset.duration_us:
                raise ValueError("Метка находится за пределами фильма.")
            return frame_png(path, time_us)

        self._run_task("Извлечение кадра…", extract, lambda data: self._show_image(data, time_us))

    def _show_image(self, data: bytes, time_us: int) -> None:
        image = QPixmap()
        if not image.loadFromData(data, "PNG"):
            raise ValueError("FFmpeg не вернул изображение PNG.")
        dialog = QDialog(self)
        dialog.setWindowTitle(f"Фильм · {time_label(time_us // 1000)}")
        area = self.screen().availableGeometry()
        label = QLabel()
        label.setPixmap(
            image.scaled(
                area.width() * 3 // 4,
                area.height() * 3 // 4,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        )
        QVBoxLayout(dialog).addWidget(label)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def _run_task(
        self, label: str, operation: Callable, on_result: Callable, *, cancel: Event | None = None
    ) -> None:
        if self.store is None or self._task is not None:
            return
        task = _ProjectTask(self.store.directory, operation, on_result, self, cancel)
        self._task = task
        self.pages.setEnabled(False)
        self.menuBar().setEnabled(False)
        self.cancel_task.setVisible(cancel is not None)
        self.cancel_task.setEnabled(cancel is not None)
        self.statusBar().showMessage(label)
        task.finished.connect(self._task_finished, Qt.ConnectionType.QueuedConnection)
        task.start()

    def _cancel_task(self) -> None:
        if self._task is not None and self._task.cancel is not None:
            self._task.cancel.set()
            self.cancel_task.setEnabled(False)
            self.statusBar().showMessage("Отмена операции…")

    @Slot()
    def _task_finished(self) -> None:
        task = self._task
        if task is None:
            return
        self._task = None
        self.pages.setEnabled(True)
        self.menuBar().setEnabled(True)
        self.cancel_task.hide()
        self.statusBar().clearMessage()
        task.deleteLater()
        if task.failure is not None:
            if isinstance(task.failure, ExportCancelled):
                self.statusBar().showMessage("Операция отменена", 4000)
            else:
                self._failure("Операция не выполнена", task.failure)
            return
        try:
            task.on_result(task.result)
        except _OPERATION_ERRORS as exc:
            self._failure("Операция не выполнена", exc)

    def _failure(self, title: str, error: Exception) -> None:
        QMessageBox.warning(self, title, str(error) or type(error).__name__)

    def _choose_movie(self) -> None:
        filename, _ = QFileDialog.getOpenFileName(
            self, "Выбрать фильм проекта", filter="Видео (*.mkv *.mp4);;Все файлы (*)"
        )
        if not filename:
            return
        self.movie.pause()

        def link(store: ProjectStore) -> None:
            from movierecap.media import link_movie, probe_movie

            link_movie(store, probe_movie(Path(filename)))

        def refresh(_: object) -> None:
            self._refresh_movie(reload=True)
            self._refresh_blocks()

        self._run_task("Проверка и подключение фильма…", link, refresh)

    def _refresh_movie(self, *, reload: bool = False) -> None:
        from movierecap.media import audio_ordinal

        asset = self.store.get_media() if self.store is not None else None
        self._film_duration_us = asset.duration_us if asset is not None else None
        self._media_path = None
        if asset is None:
            text = "Фильм не выбран"
        else:
            try:
                path = self.store.resolve_path(asset.path)
                if path.is_file():
                    self._media_path = path
            except (OSError, ValueError):
                pass
            text = (
                f"⚠ Фильм недоступен: {asset.path}"
                if self._media_path is None
                else f"{asset.path.name} · {time_label(asset.duration_us // 1000)}"
            )
            if asset.variable_frame_rate:
                text += " · ⚠ Переменная частота кадров"
        self.film_label.setText(text)
        self.film_label.setToolTip(str(self._media_path or asset.path) if asset else "")
        self.video_tools.setEnabled(self._media_path is not None)

        ordinal = -1
        with QSignalBlocker(self.audio_tracks):
            self.audio_tracks.clear()
            if asset is not None:
                tracks = [track for track in asset.tracks if track.kind == "audio"]
                for position, track in enumerate(tracks, 1):
                    description = " · ".join(
                        filter(None, (track.language, track.title, track.codec))
                    )
                    self.audio_tracks.addItem(
                        f"{position}. {description or 'Без метки'}", track.index
                    )
                if tracks:
                    selected = asset.selected_audio_track
                    ordinal = 0 if selected is None else audio_ordinal(asset, selected)
                    if selected is None:
                        self.audio_tracks.insertItem(0, "По умолчанию (первая дорожка)")
                    self.audio_tracks.setCurrentIndex(0 if selected is None else ordinal)
            if not self.audio_tracks.count():
                self.audio_tracks.addItem("Нет аудиодорожек")
        self.audio_tracks.setEnabled(self.audio_tracks.count() > 0 and ordinal >= 0)
        self.movie.set_source(self._media_path, ordinal, reload=reload)
        self._refresh_intervals()

    def _diagnose_fields(self) -> None:
        path = self._media_path
        if path is None:
            return

        def diagnose(_store: ProjectStore):
            from movierecap.media import diagnose_interlace

            return diagnose_interlace(path)

        def show(samples) -> None:
            lines = [
                f"{time_label(sample.start_us // 1000)}: верхнее первым — {sample.top_field_first}, "
                f"нижнее первым — {sample.bottom_field_first}, прогрессивных — {sample.progressive}, "
                f"не определено — {sample.undetermined}"
                for sample in samples
            ]
            QMessageBox.information(self, "Проверка полей", "\n".join(lines))

        self._run_task("Проверка полей видео…", diagnose, show)

    def _save_copy(self, *, deinterlace: bool) -> None:
        path = self._media_path
        if path is None:
            return
        suggested = path.with_name(f"{path.stem}-cfr.mp4")
        filename, _ = QFileDialog.getSaveFileName(
            self, "Сохранить монтажную копию", str(suggested), "MP4 (*.mp4)"
        )
        if not filename:
            return
        destination = Path(filename)
        if not destination.suffix:
            destination = destination.with_suffix(".mp4")

        def create(_store: ProjectStore) -> Path:
            from movierecap.media import create_compatible_copy

            return create_compatible_copy(path, destination, deinterlace=deinterlace)

        def show(output: Path) -> None:
            QMessageBox.information(
                self,
                "Монтажная копия",
                f"Копия сохранена: {output}\nФильм проекта: {path}",
            )

        self._run_task("Создание монтажной копии MP4…", create, show)

    def _select_audio(self) -> None:
        from movierecap.media import audio_ordinal, select_audio

        stream_id = self.audio_tracks.currentData()
        if self.store is None or stream_id is None:
            return
        try:
            asset = select_audio(self.store, stream_id)
            self.movie.set_source(self._media_path, audio_ordinal(asset, stream_id))
            self.editor.invalidate()
            if self.audio_tracks.itemData(0) is None:
                with QSignalBlocker(self.audio_tracks):
                    self.audio_tracks.removeItem(0)
        except _OPERATION_ERRORS as exc:
            self._refresh_movie()
            self._failure("Не удалось выбрать дорожку", exc)

    def _refresh_script(self) -> None:
        from movierecap.script import script_path

        self._script_generation += 1
        self._script_path = None
        if self.store is None or self.version_id is None:
            text = "Сначала создайте версию"
        else:
            try:
                reference = script_path(self.store, self.version_id)
                if reference is not None:
                    self._script_path = self.store.resolve_path(reference)
            except (OSError, ValueError) as exc:
                text = f"⚠ Сценарий недоступен: {exc}"
            else:
                path = self._script_path
                if path is None:
                    text = "Сценарий Markdown не связан"
                elif not path.is_file():
                    text = f"⚠ Сценарий недоступен: {path}"
                else:
                    text = path.name
        self.script_label.setText(text)
        self.script_label.setToolTip(str(self._script_path or ""))
        self.import_script.setEnabled(self.version_id is not None)
        self.update_script.setEnabled(self._script_path is not None and self._script_path.is_file())

    def _check_script_source(self) -> None:
        path, version_id = self._script_path, self.version_id
        if self.store is None or path is None or version_id is None or not path.is_file():
            return
        self.script_label.setText(f"{path.name} · Проверка снимка…")
        check = _ScriptCheck(self.store.directory, version_id, path, self._script_generation)
        check.signals.finished.connect(self._script_checked, Qt.ConnectionType.QueuedConnection)
        QThreadPool.globalInstance().start(check)

    @Slot(int, str)
    def _script_checked(self, generation: int, text: str) -> None:
        if generation == self._script_generation:
            self.script_label.setText(text)

    def _choose_script(self) -> None:
        filename, _ = QFileDialog.getOpenFileName(
            self, "Выбрать сценарий из Obsidian", filter="Markdown (*.md *.markdown)"
        )
        if filename:
            self._preview_script(Path(filename))

    def _update_script(self) -> None:
        if self._script_path is not None:
            self._preview_script(self._script_path)

    def _preview_script(self, path: Path) -> None:
        if self.version_id is None:
            return
        version_id = self.version_id

        def preview(store: ProjectStore):
            from movierecap.script import preview_import

            return preview_import(store, version_id, path)

        self._run_task("Сравнение сценариев…", preview, self._review_script)

    def _review_script(self, preview) -> None:
        from .script_review import review_import

        reviewed = review_import(self, preview, self.blocks)
        if reviewed is None:
            return

        def apply(store: ProjectStore) -> None:
            from movierecap.script import apply_import

            apply_import(store, reviewed)

        def refresh(_: object) -> None:
            self._refresh_script()
            self._refresh_blocks()
            self.statusBar().showMessage("Сценарий сохранён", 4000)

        self._run_task("Сохранение сценария…", apply, refresh)

    def _take_path(self, take: Take) -> Path | None:
        from movierecap.takes import playback_path

        if self.store is None:
            return None
        try:
            path = playback_path(self.store, take)
            return path if path.is_file() else None
        except (OSError, ValueError):
            return None

    @staticmethod
    def _needs_review(take: Take, block: ScriptBlock) -> bool:
        from movierecap.takes import needs_review

        return needs_review(take, block)

    def _refresh_takes(self, preferred: str | None = None) -> None:
        block = self.block
        takes = self.takes.get(block.id, []) if block is not None else []
        with QSignalBlocker(self.take_box):
            self.take_box.clear()
            for take in takes:
                state = "✓ принят" if take.selected else "не принят"
                missing = "" if self._take_path(take) is not None else " · ⚠ файл недоступен"
                review = " · ⚠ проверить озвучку" if self._needs_review(take, block) else ""
                duration = time_label(take.sample_count * 1000 // take.sample_rate)
                name = f"Дубль {take.number} · {state} · {duration}{missing}{review}"
                self.take_box.addItem(name, take)
            if not takes:
                self.take_box.addItem(
                    "Нет дублей" if block is not None else "Нет выбранного абзаца"
                )
            elif preferred is not None or any(take.selected for take in takes):
                index = next((i for i, take in enumerate(takes) if take.id == preferred), None)
                if index is None:
                    index = next((i for i, take in enumerate(takes) if take.selected), 0)
                self.take_box.setCurrentIndex(index)
        self.take_box.setEnabled(bool(takes))
        self.wav_button.setEnabled(block is not None)
        self._take_changed()

    def _take_changed(self) -> None:
        self.dub.stop()
        take = self.take_box.currentData()
        playable = take is not None and self._take_path(take) is not None
        self.listen_button.setEnabled(playable)
        self.accept_button.setEnabled(playable)

    def _choose_wav(self) -> None:
        if self.version_id is None or self.block is None:
            return
        filename, _ = QFileDialog.getOpenFileName(
            self, "Импортировать дубль", filter="Аудио WAV (*.wav)"
        )
        if not filename:
            return
        version_id, block_id = self.version_id, self.block.id

        def load(store: ProjectStore) -> Take:
            from movierecap.takes import import_wav

            return import_wav(store, version_id, block_id, Path(filename))

        def refresh(take: Take) -> None:
            self._refresh_blocks()
            self._refresh_takes(take.id)
            self.statusBar().showMessage("Дубль импортирован", 4000)

        self._run_task("Подготовка WAV…", load, refresh)

    def _toggle_playback(self) -> None:
        mode = self.mode_pages.currentIndex()
        if mode == 0:
            self.movie.toggle()
        elif mode == 1:
            self._toggle_dub()
        elif mode == 2:
            self.editor.active_player.toggle()

    def _toggle_dub(self) -> None:
        take = self.take_box.currentData()
        if take is None:
            return
        path = self._take_path(take)
        if path is None:
            self.statusBar().showMessage("Файл дубля недоступен", 4000)
            self._refresh_blocks()
        elif self.dub.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.dub.stop()
        else:
            self.movie.pause()
            self.editor.draft.pause()
            self.dub.setSource(QUrl.fromLocalFile(str(path)))
            self.dub.setPosition(0)
            self.dub.play()

    def _dub_state(self, state: QMediaPlayer.PlaybackState) -> None:
        playing = state == QMediaPlayer.PlaybackState.PlayingState
        self.listen_button.setText("Остановить" if playing else "Прослушать")

    def _accept_next(self) -> None:
        from movierecap.takes import accept_take, total_voice_samples

        take = self.take_box.currentData()
        if self.store is None or take is None or not self.accept_button.isEnabled():
            return
        try:
            accept_take(self.store, take)
            total = total_voice_samples(self.store, take.version_id)
        except (*_OPERATION_ERRORS, KeyError) as exc:
            self._failure("Не удалось принять дубль", exc)
            return
        row = self.block_list.currentIndex().row()
        self._refresh_blocks()
        next_index = self.block_model.index(row + 1, 0)
        if next_index.isValid():
            self.block_list.setCurrentIndex(next_index)
        self.statusBar().showMessage(f"Дубль принят · Озвучка {time_label(total // 48)}", 5000)

    def _show_display_menu(self) -> None:
        if self._task is None:
            self.display_menu.popup(
                self.menuBar().mapToGlobal(
                    self.menuBar().actionGeometry(self.display_menu.menuAction()).bottomLeft()
                )
            )

    def _fill_display_menu(self) -> None:
        self.display_menu.clear()
        self.display_menu.addAction("Отключить", self._close_secondary)
        for screen in QGuiApplication.screens():
            if screen == self.screen() or self.store is None:
                continue
            submenu = self.display_menu.addMenu(screen.name())
            submenu.addAction("Сценарий", lambda s=screen: self._show_secondary(s, False))
            submenu.addAction("Исходный фильм", lambda s=screen: self._show_secondary(s, True))
        if self.display_menu.actions()[-1].menu() is None:
            self.display_menu.addAction("Нет доступного второго экрана").setEnabled(False)

    def _show_secondary(self, screen, show_film: bool) -> None:
        self._close_secondary()
        dialog = QDialog(self)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setWindowTitle("Исходный фильм" if show_film else "Сценарий")
        layout = QVBoxLayout(dialog)
        if show_film:
            video = QVideoWidget()
            video.setAspectRatioMode(Qt.AspectRatioMode.KeepAspectRatio)
            layout.addWidget(video)
            self.movie.set_secondary_video(video)
        else:
            self._secondary_text = _text_panel("Сценарий", size=30)
            self._secondary_text.setPlainText(self.voice_text.toPlainText())
            layout.addWidget(self._secondary_text)
        self._secondary = dialog
        self._secondary_screen = screen
        dialog.finished.connect(self._secondary_closed)
        dialog.setGeometry(screen.availableGeometry())
        dialog.winId()
        dialog.windowHandle().setScreen(screen)
        dialog.showMaximized()

    def _sync_secondary_scroll(self, value: int) -> None:
        if self._secondary_text is not None:
            primary = self.voice_text.verticalScrollBar()
            secondary = self._secondary_text.verticalScrollBar()
            secondary.setValue(value * secondary.maximum() // max(1, primary.maximum()))

    def _close_secondary(self) -> None:
        if self._secondary is not None:
            self._secondary.close()

    def _secondary_closed(self) -> None:
        self.movie.set_secondary_video(None)
        self._secondary = None
        self._secondary_text = None
        self._secondary_screen = None

    def _screen_removed(self, screen) -> None:
        if screen == self._secondary_screen:
            self._close_secondary()

    def _help(self) -> None:
        QMessageBox.information(
            self,
            "Клавиши",
            "F2 — Материалы, F3 — Озвучка, F4 — Монтаж, F5 — Экспорт\n"
            "F6 — Фильм / Черновик, F7 / Shift+F7 — проблемы, F9 — повтор\n"
            "F11 — полноэкранный просмотр, F12 — второй экран\n"
            "↑ / ↓ — выбрать абзац в списке\n"
            "Пробел — воспроизвести фильм или выбранный дубль\n"
            "← / → — шаг по кадрам, Shift+← / → — склейки, Home / End — подрезка\n"
            "Alt+Backspace / Alt+Shift+Backspace — отменить / повторить правку\n"
            "Enter в списке дублей — принять дубль и перейти дальше\n"
            "Page Up / Page Down — прокрутить текст",
        )
