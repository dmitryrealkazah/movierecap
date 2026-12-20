"""Timeline selection, manual editing and film/draft playback."""

import re
import wave
from collections import defaultdict
from contextlib import suppress
from dataclasses import dataclass
from fractions import Fraction
from math import ceil, floor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from typing import TYPE_CHECKING
from uuid import uuid4

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QSpinBox,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from movierecap import application
from movierecap.contracts import FrameInterval, MediaAsset, TimelineClip
from movierecap.media import audio_ordinal
from movierecap.takes import playback_path

from ..playback import MoviePlayer, time_label
from ..widgets import OPERATION_ERRORS, button
from .checks import Issue, issues_for, read_draft
from .overview import Overview, envelope

if TYPE_CHECKING:
    from movierecap.timeline.edit import TimelineChange

    from ..window import MainWindow

_ROLE = Qt.ItemDataRole.UserRole


@dataclass(frozen=True, slots=True)
class _PlaybackPosition:
    path: Path | None
    interval: FrameInterval | None
    draft_frame: int
    film_ms: int
    using_draft: bool
    clips: tuple[TimelineClip, ...]


def _timestamp(text: str) -> int:
    match = re.fullmatch(r"(?:(\d+):)?([0-5]?\d):([0-5]?\d)(?:[.,](\d{1,6}))?", text.strip())
    if not match:
        raise ValueError("Введите начало в формате ЧЧ:ММ:СС.мс, например 00:01:23.450.")
    hours, minutes, seconds, micros = match.groups()
    return (int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds)) * 1_000_000 + int(
        (micros or "").ljust(6, "0")
    )


class EditorPage(QWidget):
    def __init__(self, window: "MainWindow") -> None:
        super().__init__()
        self.window = window
        self.movie = window.movie
        self.draft = MoviePlayer()
        self.draft.position.setAccessibleName("Позиция в отрезке черновика")
        self.movie.starting.connect(self.draft.pause)
        self.draft.starting.connect(self.movie.pause)
        self.draft.starting.connect(window.dub.stop)
        self.draft.video.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.movie.player.positionChanged.connect(self._film_position)
        self.draft.player.positionChanged.connect(self._draft_position)
        self.players = QStackedWidget()
        self.players.addWidget(self.draft)
        self.rate = Fraction(25)
        self.total_frames = 0
        self.draft_frame = 0
        self.clips: dict[str, list[TimelineClip]] = defaultdict(list)
        self.voice: dict[str, TimelineClip] = {}
        self.issues: list[Issue] = []
        self.clip: TimelineClip | None = None
        self._history: dict[str, tuple[list[TimelineChange], list[TimelineChange]]] = {}
        self._scratch: TemporaryDirectory | None = None
        self._preview_interval: FrameInterval | None = None
        self._preview_clips: tuple[TimelineClip, ...] = ()
        self._before_audition: _PlaybackPosition | None = None
        self._wave: dict[tuple[str, Path, int], str] = {}
        self._using_draft = False
        self._alternate_film: MediaAsset | None = None
        self._layout()

    def _layout(self) -> None:
        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        self.build_button = button("Собрать черновик", self.build)
        self.movie_button = button("Фильм", self.show_film, "F6")
        self.draft_button = button("Черновик", self.show_draft, "F6")
        self.fullscreen_button = button("На весь экран", self.fullscreen, "F11")
        for control in (
            self.build_button,
            self.movie_button,
            self.draft_button,
            self.fullscreen_button,
        ):
            top.addWidget(control)
        for control in (self.movie_button, self.draft_button):
            control.setCheckable(True)
        top.addStretch()
        layout.addLayout(top)
        self.review_panel = QWidget()
        review = QVBoxLayout(self.review_panel)
        review.setContentsMargins(0, 0, 0, 0)
        review_row = QHBoxLayout()
        self.problem_filter = QCheckBox("Проблемы")
        self.problem_filter.toggled.connect(self._fill_queue)
        self.next_problem = button("Далее", lambda: self.go_problem(1), "F7")
        review_row.addWidget(self.problem_filter)
        review_row.addWidget(self.next_problem)
        review.addLayout(review_row)
        self.queue = QListWidget()
        self.queue.setAccessibleName("Очередь проверки")
        self.queue.currentItemChanged.connect(self._queue_selected)
        self.queue.itemDoubleClicked.connect(lambda _item: self.play_block())
        review.addWidget(self.queue)
        playback = QHBoxLayout()
        playback.addWidget(self.review_panel, 1)
        playback.addWidget(self.players, 3)
        layout.addLayout(playback, 1)

        transport = QHBoxLayout()
        self.clock = QLabel()
        self.clock.setTextFormat(Qt.TextFormat.RichText)
        self.prev_frame = button("−1 кадр", lambda: self.step(-1), "←")
        self.next_frame = button("+1 кадр", lambda: self.step(1), "→")
        self.repeat = button("Повтор", self.repeat_preview, "F9")
        for control in (self.clock, self.prev_frame, self.next_frame, self.repeat):
            transport.addWidget(control)
        layout.addLayout(transport)
        self.timeline_panel = QWidget()
        timeline = QVBoxLayout(self.timeline_panel)
        timeline.setContentsMargins(0, 0, 0, 0)
        self.overview = Overview()
        self.overview.valueChanged.connect(self._overview_selected)
        overview_row = QHBoxLayout()
        overview_row.addWidget(QLabel("Весь ролик"))
        overview_row.addWidget(self.overview, 1)
        timeline.addLayout(overview_row)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(("План", "Ролик", "Фильм", "Состояние"))
        self.table.setAccessibleName("Планы выбранного абзаца")
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.setMaximumHeight(108)
        self.table.currentCellChanged.connect(self._plan_selected)
        self.table.cellDoubleClicked.connect(lambda *_: self.play_block())
        timeline.addWidget(self.table)
        self.wave_label = QLabel()
        self.wave_label.setAccessibleName("Огибающая принятого дубля")
        timeline.addWidget(self.wave_label)

        edit = QGridLayout()
        self.source = QLineEdit()
        self.source.setAccessibleName("Начало плана в фильме")
        self.source.setPlaceholderText("ЧЧ:ММ:СС.мс")
        self.cursor_button = button("Из плеера", self.use_cursor)
        self.find_button = button("Найти в фильме", self.find_in_film)
        self.trim_start = QSpinBox()
        self.trim_end = QSpinBox()
        for control, name in (
            (self.trim_start, "Снять кадров с начала"),
            (self.trim_end, "Снять кадров с конца"),
        ):
            control.setAccessibleName(name)
        self.apply_button = button("Применить", self.apply_edit, "Enter")
        self.audition_button = button("Примерить с голосом", self.audition)
        self.reset_button = button("Сбросить", self.reset_edit, "Esc")
        self.lock_button = button("Закрепить", self.toggle_lock)
        self.undo_button = button(
            "Отменить правку", lambda: self.undo_redo(undo=True), "Alt+Backspace"
        )
        self.redo_button = button(
            "Повторить правку", lambda: self.undo_redo(undo=False), "Alt+Shift+Backspace"
        )
        self.source.textChanged.connect(self._edit_input_changed)
        self.trim_start.valueChanged.connect(self._edit_input_changed)
        self.trim_end.valueChanged.connect(self._edit_input_changed)
        edit.addWidget(QLabel("Начало в фильме"), 0, 0)
        edit.addWidget(self.source, 0, 1)
        edit.addWidget(self.cursor_button, 0, 2)
        edit.addWidget(self.find_button, 0, 3)
        edit.addWidget(self.audition_button, 0, 4)
        edit.addWidget(self.apply_button, 0, 5)
        edit.addWidget(self.reset_button, 0, 6)
        edit.addWidget(QLabel("Подрезка, кадры"), 1, 0)
        edit.addWidget(self.trim_start, 1, 1)
        edit.addWidget(self.trim_end, 1, 2)
        edit.addWidget(self.lock_button, 1, 3)
        edit.addWidget(self.undo_button, 1, 4, 1, 2)
        edit.addWidget(self.redo_button, 1, 6)
        timeline.addLayout(edit)
        layout.addWidget(self.timeline_panel)

    def attach_movie(self) -> None:
        if self.players.indexOf(self.movie) == -1:
            self.players.insertWidget(0, self.movie)
            if self.clip is not None and not self._using_draft:
                self._seek_source(self.clip)
        self.players.setCurrentWidget(self.draft if self._using_draft else self.movie)

    def deactivate(self) -> None:
        self.reset_edit()
        self.draft.pause()
        if self._alternate_film is not None:
            self.window._refresh_movie()
            self._alternate_film = None
        if self.window.isFullScreen():
            self.fullscreen()

    def release(self) -> None:
        self.reset_version()
        if self._scratch is not None:
            self._scratch.cleanup()
            self._scratch = None
        self._history.clear()
        self._wave.clear()

    def reset_version(self) -> None:
        self.invalidate()
        if self._alternate_film is not None and self.window.store is not None:
            self.window._refresh_movie()
        self._alternate_film = None
        self.clip = None
        self.draft_frame = 0
        self._using_draft = False
        self.problem_filter.setChecked(False)

    def invalidate(self) -> None:
        self._end_audition()
        if self._using_draft:
            self._set_view(False)
        self._discard_preview()

    def _discard_preview(self) -> None:
        path = self.draft.path
        self._preview_interval = None
        self._preview_clips = ()
        self.draft.set_source(None)
        if path is not None:
            # Qt may still be releasing the media file asynchronously on Windows.
            with suppress(PermissionError):
                path.unlink(missing_ok=True)

    def refresh(self, *, preferred: str | None = None) -> None:
        store, version_id = self.window.store, self.window.version_id
        self.clips = defaultdict(list)
        self.voice = {}
        self.issues = []
        if store is not None and version_id is not None:
            self.rate = store.get_version(version_id).frame_rate
            clips = store.list_clips(version_id)
            for clip in clips:
                if clip.track == "A1":
                    self.voice[clip.block_id] = clip
                elif clip.track == "V1":
                    self.clips[clip.block_id].append(clip)
            self.issues = issues_for(
                store,
                list(self.window.blocks.values()),
                [take for group in self.window.takes.values() for take in group],
                clips,
            )
        self.total_frames = max(
            (clip.timeline.end_frame for clip in self.voice.values()), default=0
        )
        with QSignalBlocker(self.overview):
            self.overview.setRange(0, max(0, self.total_frames - 1))
        self.overview.setEnabled(self.total_frames > 0)
        markers = []
        for issue in self.issues:
            clip = next(
                (clip for clip in self.clips.get(issue.block_id, ()) if clip.id == issue.clip_id),
                self.voice.get(issue.block_id),
            )
            if issue.review and clip is not None:
                markers.append(clip.timeline.start_frame)
        self.overview.markers = markers
        self.overview.update()
        self.select_block(preferred=preferred)
        self._fill_queue()

    def select_block(self, *, preferred: str | None = None) -> None:
        block = self.window.block
        clips = self.clips.get(block.id, ()) if block else ()
        clip = next((clip for clip in clips if clip.id == preferred), None)
        if clip is None and self.clip in clips:
            clip = self.clip
        with QSignalBlocker(self.table):
            self.table.setRowCount(len(clips))
            chosen = 0
            for row, item in enumerate(clips):
                source = (
                    self._range_text(item.source.start_us // 1000, item.source.end_us // 1000)
                    if item.source
                    else "—"
                )
                state = (
                    "Нет плана"
                    if item.source is None
                    else ("Закреплён" if item.locked else "Автоподбор")
                )
                for col, value in enumerate(
                    (
                        str(row + 1),
                        self._range_text(
                            self._ms(item.timeline.start_frame), self._ms(item.timeline.end_frame)
                        ),
                        source,
                        state,
                    )
                ):
                    self.table.setItem(row, col, QTableWidgetItem(value))
                if item == clip:
                    chosen = row
            if clips:
                self.table.setCurrentCell(chosen, 0)
        self._plan_selected(self.table.currentRow())
        self._show_wave()
        self._sync_queue()

    @staticmethod
    def _range_text(start: int, end: int) -> str:
        return f"{time_label(start)} – {time_label(end)}"

    def _show_wave(self) -> None:
        block, store = self.window.block, self.window.store
        text = "Голос: нет принятого дубля"
        take = (
            next((take for take in self.window.takes.get(block.id, ()) if take.selected), None)
            if block
            else None
        )
        if store is not None and take is not None:
            try:
                path = playback_path(store, take)
                key = (take.id, path, path.stat().st_mtime_ns)
                if key not in self._wave:
                    self._wave[key] = envelope(path)
                text = f"Голос: {self._wave[key] or 'дубль принят'}"
            except (OSError, ValueError, EOFError, wave.Error):
                text = "Голос: огибающая недоступна"
        self.wave_label.setText(text)

    def _plan_selected(self, row: int, *_args) -> None:
        block = self.window.block
        clips = self.clips.get(block.id, ()) if block else ()
        self.reset_edit()
        self.draft.pause()
        self.clip = clips[row] if 0 <= row < len(clips) else None
        if self.clip is not None:
            self.draft_frame = self.clip.timeline.start_frame
            if self._using_draft and self._contains(self.draft_frame):
                self._seek_draft(self.draft_frame)
            elif self._using_draft:
                self._discard_preview()
            elif self.isVisible() and not self._using_draft:
                self._seek_source(self.clip)
        elif self._using_draft:
            self._discard_preview()
        self.reset_edit()
        self._sync_queue()

    def _fill_queue(self) -> None:
        queue = [issue for issue in self.issues if issue.review]
        self.next_problem.setEnabled(bool(queue))
        self.problem_filter.setText(f"Проблемы ({len(queue)})")
        with QSignalBlocker(self.queue):
            self.queue.clear()
            if self.problem_filter.isChecked():
                for issue in queue:
                    self._queue_item(issue.text, issue)
            else:
                for block in self.window.blocks.values():
                    self._queue_item(
                        f"{block.order + 1:02} · {' '.join(block.text.split())}",
                        Issue(block.text, block.id),
                    )
        self._sync_queue()

    def _queue_item(self, text: str, issue: Issue) -> None:
        item = QListWidgetItem(text)
        item.setToolTip(text)
        item.setData(_ROLE, issue)
        self.queue.addItem(item)

    def _sync_queue(self) -> None:
        block, clip = self.window.block, self.clip
        rows = [
            row
            for row in range(self.queue.count())
            if block and self.queue.item(row).data(_ROLE).block_id == block.id
        ]
        match = next(
            (row for row in rows if clip and self.queue.item(row).data(_ROLE).clip_id == clip.id),
            None,
        )
        if self.queue.currentRow() in rows and match is None:
            return
        with QSignalBlocker(self.queue):
            self.queue.setCurrentRow(match if match is not None else (rows[0] if rows else -1))

    def _queue_selected(self, item, _previous) -> None:
        if item is not None:
            self.open_issue(item.data(_ROLE))

    def open_issue(self, issue: Issue) -> None:
        self.window.select_block(issue.block_id)
        if issue.clip_id:
            self.select_block(preferred=issue.clip_id)

    def go_problem(self, direction: int) -> None:
        queue = [issue for issue in self.issues if issue.review]
        if not queue:
            return
        if not self.problem_filter.isChecked():
            self.problem_filter.setChecked(True)
        row = self.queue.currentRow()
        self.queue.setCurrentRow(
            (row + direction) % len(queue) if row >= 0 else (0 if direction > 0 else len(queue) - 1)
        )

    def build(self) -> None:
        version_id = self.window.version_id
        if version_id is None:
            return
        missing = next(
            (issue for issue in self.issues if issue.blocking and not issue.clip_id), None
        )
        if missing is not None:
            self.problem_filter.setChecked(True)
            self.open_issue(missing)
            self.window.statusBar().showMessage(missing.text, 5500)
            return
        self.movie.pause()
        self.draft.pause()
        previous = self.window.store.list_clips(version_id)
        self.window._run_task(
            "Сборка черновика…",
            lambda store: application.build_draft(store, version_id),
            lambda snapshot: self._built(snapshot, previous),
        )

    def _built(self, snapshot, previous: list[TimelineClip]) -> None:
        if previous != self.window.store.list_clips(snapshot.version_id):
            self._history.pop(snapshot.version_id, None)
        self.invalidate()
        self.refresh()
        first = next((issue for issue in self.issues if issue.review), None)
        self.problem_filter.setChecked(first is not None)
        if first:
            self.open_issue(first)
        elif self.window.blocks:
            self.window.select_block(next(iter(self.window.blocks)))
        self.window.statusBar().showMessage("Черновик собран", 5000)

    def reset_edit(self) -> None:
        self._end_audition()
        clip = self.clip
        for control in (self.source, self.trim_start, self.trim_end):
            with QSignalBlocker(control):
                if control is self.source:
                    self.source.clear()
                    self.source.setPlaceholderText(
                        time_label(clip.source.start_us // 1000)
                        if clip and clip.source
                        else "ЧЧ:ММ:СС.мс"
                    )
                else:
                    control.setRange(
                        0, clip.timeline.end_frame - clip.timeline.start_frame - 1 if clip else 0
                    )
                    control.setValue(0)
        self._update_controls()

    def _edit_input_changed(self) -> None:
        self._end_audition()
        self._update_controls()

    def _history_for_version(self) -> "tuple[list[TimelineChange], list[TimelineChange]]":
        return self._history.setdefault(self.window.version_id, ([], []))

    def _update_controls(self) -> None:
        clip = self.clip
        has_source = bool(clip and clip.source)
        film = self.movie.path is not None
        changed = bool(
            self.source.text().strip() or self.trim_start.value() or self.trim_end.value()
        )
        can_apply = bool(clip and changed and (has_source or (film and self.source.text().strip())))
        self.build_button.setEnabled(bool(self.window.version_id and self.window.blocks))
        self.source.setEnabled(bool(clip and film))
        self.cursor_button.setEnabled(bool(clip and film))
        self.find_button.setEnabled(film)
        self.trim_start.setEnabled(bool(clip and (has_source or self.source.text().strip())))
        self.trim_end.setEnabled(self.trim_start.isEnabled())
        self.apply_button.setEnabled(can_apply)
        self.audition_button.setEnabled(can_apply and self.total_frames > 0)
        self.reset_button.setEnabled(changed)
        self.lock_button.setEnabled(bool(has_source or (clip and clip.locked)))
        self.lock_button.setText("Открепить" if clip and clip.locked else "Закрепить")
        undo, redo = self._history_for_version() if self.window.version_id else ([], [])
        self.undo_button.setEnabled(bool(undo))
        self.redo_button.setEnabled(bool(redo))
        self.movie_button.setEnabled(film or self._using_draft)
        self.draft_button.setEnabled(self.total_frames > 0)
        self.movie_button.setChecked(not self._using_draft)
        self.draft_button.setChecked(self._using_draft)
        self.repeat.setEnabled(self._preview_interval is not None)
        self.prev_frame.setEnabled(film or self._using_draft)
        self.next_frame.setEnabled(self.prev_frame.isEnabled())
        self._clock()

    def use_cursor(self) -> None:
        if self.movie.path is not None and self.clip is not None:
            if self._using_draft:
                self.show_film()
                self.window.statusBar().showMessage(
                    "Найдите кадр в фильме и снова нажмите «Из плеера».", 4000
                )
                return
            self.movie.pause()
            self.source.setText(time_label(self.movie.player.position()))

    def find_in_film(self) -> None:
        self.show_film()
        self.movie.position.setFocus()

    def apply_edit(self) -> None:
        if not self.apply_button.isEnabled() or self.clip is None:
            return
        try:
            self._edit(**self._edit_values())
        except (*OPERATION_ERRORS, KeyError) as exc:
            self.window._failure("Не удалось изменить план", exc)

    def _edit_values(self) -> dict:
        text = self.source.text().strip()
        return {
            "source_start_us": _timestamp(text) if text else None,
            "trim_start_frames": self.trim_start.value(),
            "trim_end_frames": self.trim_end.value(),
            "locked": True,
        }

    def audition(self) -> None:
        clip = self.clip
        if clip is None or not self.audition_button.isEnabled():
            return
        try:
            edit = {"clip_id": clip.id, **self._edit_values()}
        except ValueError as exc:
            self.window._failure("Не удалось примерить план", exc)
            return
        self._end_audition()
        before = _PlaybackPosition(
            self.draft.path,
            self._preview_interval,
            self.draft_frame,
            self.movie.player.position(),
            self._using_draft,
            self._preview_clips,
        )
        margin = ceil(self.rate)
        interval = FrameInterval(
            max(0, clip.timeline.start_frame - margin),
            min(self.total_frames, clip.timeline.end_frame + margin),
        )
        self._render_preview(interval, interval.start_frame, play=True, edit=edit, before=before)

    def _end_audition(self) -> None:
        saved = self._before_audition
        if saved is None:
            return
        self._before_audition = None
        self._discard_preview()
        self._preview_interval = saved.interval
        self._preview_clips = saved.clips
        self.draft.set_source(saved.path, 0)
        self.draft_frame = saved.draft_frame
        self._set_view(saved.using_draft)
        if saved.using_draft:
            self._seek_draft(saved.draft_frame)
        else:
            self.movie.seek(saved.film_ms)

    def toggle_lock(self) -> None:
        if self.clip is not None and self.lock_button.isEnabled():
            try:
                self._edit(locked=not self.clip.locked)
            except (*OPERATION_ERRORS, KeyError) as exc:
                self.window._failure("Не удалось изменить закрепление", exc)

    def _edit(self, **values) -> None:
        from movierecap.timeline.edit import edit_clip

        clip = self.clip
        if clip is None or self.window.store is None:
            return
        change = edit_clip(self.window.store, clip.version_id, clip.id, **values)
        if change.before != change.after:
            undo, redo = self._history_for_version()
            undo.append(change)
            redo.clear()
        self.invalidate()
        self.refresh(preferred=clip.id)

    def undo_redo(self, *, undo: bool) -> None:
        from movierecap.timeline.edit import apply_change

        store, version_id = self.window.store, self.window.version_id
        if store is None or version_id is None:
            return
        previous, following = self._history_for_version()
        source, target = (previous, following) if undo else (following, previous)
        if not source:
            return
        change = source[-1]
        try:
            apply_change(store, change, undo=undo)
        except (*OPERATION_ERRORS, KeyError) as exc:
            self.window._failure("Не удалось восстановить правку", exc)
            return
        target.append(source.pop())
        before = {clip.id: clip for clip in change.before if clip.track == "V1"}
        revised = next(
            (clip for clip in change.after if clip.id in before and clip != before[clip.id]), None
        )
        if revised is not None:
            self.window.select_block(revised.block_id)
        self.invalidate()
        self.refresh(preferred=revised.id if revised else None)

    def _ms(self, frame: int) -> int:
        return ceil(frame * 1000 / self.rate)

    def _contains(self, frame: int) -> bool:
        span = self._preview_interval
        return span is not None and span.start_frame <= frame < span.end_frame

    def _set_view(self, draft: bool) -> None:
        self._using_draft = draft
        self.players.setCurrentWidget(self.draft if draft else self.movie)
        self._update_controls()

    @property
    def active_player(self) -> MoviePlayer:
        return self.draft if self._using_draft else self.movie

    def toggle_source(self) -> None:
        if self._using_draft:
            self.show_film()
        else:
            self.show_draft()

    def show_film(self) -> None:
        if self._before_audition is not None:
            self._end_audition()
        if self._using_draft:
            self.draft.pause()
            clip = self._clip_at(self.draft_frame)
            if clip is not None:
                self._seek_source(clip, self.draft_frame)
        self._set_view(False)

    def _clip_at(self, frame: int) -> TimelineClip | None:
        if self._using_draft and self._preview_clips:
            return next(
                (
                    clip
                    for clip in self._preview_clips
                    if clip.timeline.start_frame <= frame < clip.timeline.end_frame
                ),
                None,
            )
        return next(
            (
                clip
                for group in self.clips.values()
                for clip in group
                if clip.timeline.start_frame <= frame < clip.timeline.end_frame
            ),
            None,
        )

    def _seek_source(self, clip: TimelineClip, frame: int | None = None) -> None:
        store = self.window.store
        if store is None:
            return
        if clip.media_id is not None and clip.media_id != store.project.film_id:
            self._alternate_film = store.get_media(clip.media_id)
            asset = self._alternate_film
            try:
                path = store.resolve_path(asset.path)
                path = path if path.is_file() else None
            except (OSError, ValueError):
                path = None
            selected = asset.selected_audio_track
            ordinal = 0 if selected is None else audio_ordinal(asset, selected)
            self.movie.set_source(path, ordinal)
        elif self._alternate_film is not None:
            self.window._refresh_movie()
            self._alternate_film = None
        if clip.source is None or self.movie.path is None:
            return
        offset = 0 if frame is None else frame - clip.timeline.start_frame
        position = clip.source.start_us + round(offset * 1_000_000 / self.rate)
        self.movie.seek(ceil(min(position, clip.source.end_us - 1) / 1000))

    def show_draft(self) -> None:
        if not self.total_frames:
            self._update_controls()
            return
        if self._using_draft:
            if not self._contains(self.draft_frame):
                self._play_draft(self.draft_frame, play=False)
            return
        clip = self.clip
        frame = self.draft_frame
        if clip and clip.source:
            position = self.movie.player.position() * 1000
            if clip.source.start_us <= position < clip.source.end_us:
                offset = floor((position - clip.source.start_us) * self.rate / 1_000_000)
                frame = min(clip.timeline.start_frame + offset, clip.timeline.end_frame - 1)
        self._play_draft(frame, play=False)

    def _play_draft(
        self, frame: int, *, play: bool, paragraph: FrameInterval | None = None
    ) -> None:
        version_id = self.window.version_id
        if version_id is None or not self.total_frames or self.window._task is not None:
            return
        self.movie.pause()
        self.draft.pause()
        if paragraph is None and self._contains(frame):
            self._set_view(True)
            self._seek_draft(frame, play=play)
            return
        span = paragraph or (self.clip.timeline if self.clip else FrameInterval(frame, frame + 1))
        margin = ceil(self.rate)
        interval = paragraph or FrameInterval(
            max(0, min(span.start_frame, frame) - margin),
            min(self.total_frames, max(span.end_frame, frame + 1) + margin),
        )
        self._end_audition()
        self._render_preview(interval, frame, play=play)

    def _render_preview(
        self,
        interval: FrameInterval,
        frame: int,
        *,
        play: bool,
        edit: dict | None = None,
        before: _PlaybackPosition | None = None,
    ) -> None:
        version_id = self.window.version_id
        self.movie.pause()
        self.draft.pause()
        if self._scratch is None:
            self._scratch = TemporaryDirectory(
                prefix="movierecap-preview-", ignore_cleanup_errors=True
            )
        destination = Path(self._scratch.name) / f"{uuid4().hex}.mp4"
        cancel = Event()

        def render(store):
            snapshot = read_draft(store, version_id)
            if snapshot.settings.get("needs_rebuild"):
                return None
            output = application.preview_draft(
                store, version_id, destination, interval=interval, cancel=cancel.is_set, edit=edit
            )
            picture = tuple(clip for clip in snapshot.clips if clip.track == "V1")
            return output, interval, frame, picture

        def finish(result):
            if cancel.is_set():
                destination.unlink(missing_ok=True)
                self.window.statusBar().showMessage("Операция отменена", 4000)
            elif result is None:
                self.invalidate()
                self.window.statusBar().showMessage(
                    "Озвучка изменила границы абзацев. Пересоберите черновик.", 6000
                )
            else:
                self._preview_ready(*result, play=play, before=before)

        self.window._run_task(
            "Подготовка примерки с голосом…" if edit else "Подготовка предпросмотра…",
            render,
            finish,
            cancel=cancel,
        )

    def _preview_ready(
        self,
        output: Path,
        interval: FrameInterval,
        frame: int,
        clips: tuple[TimelineClip, ...],
        *,
        play: bool,
        before: _PlaybackPosition | None,
    ) -> None:
        if before is None:
            self._discard_preview()
        else:
            self._before_audition = before
        self._preview_interval = interval
        self._preview_clips = clips
        self.draft.set_source(output, 0)
        self.draft.message.setText("Примерка с голосом" if before else "Черновик")
        self._set_view(True)
        self._seek_draft(frame, play=play)
        self.draft.video.setFocus()

    def _seek_draft(self, frame: int, *, play: bool = False) -> None:
        span = self._preview_interval
        if span is not None:
            self.draft_frame = frame
            self.draft.seek(self._ms(frame - span.start_frame), play=play)
            self._clock()

    def _overview_selected(self, frame: int) -> None:
        target = next(
            (
                block_id
                for block_id, clip in self.voice.items()
                if clip.timeline.start_frame <= frame < clip.timeline.end_frame
            ),
            None,
        )
        self.window.select_block(target)
        clip = next(
            (
                clip
                for clip in self.clips.get(target, ())
                if clip.timeline.start_frame <= frame < clip.timeline.end_frame
            ),
            None,
        )
        if clip is not None:
            self.select_block(preferred=clip.id)
        self.draft_frame = frame
        if self._using_draft:
            self._play_draft(frame, play=False)
        elif clip is not None:
            self._seek_source(clip, frame)
        self._clock()

    def _film_position(self, _position: int) -> None:
        if not self._using_draft:
            self._clock()

    def _draft_position(self, position: int) -> None:
        span = self._preview_interval
        if self._using_draft and span is not None:
            self.draft_frame = min(
                span.start_frame + floor(position * self.rate / 1000), span.end_frame - 1
            )
            self._clock()

    def _clock(self) -> None:
        if self._using_draft:
            active = self._clip_at(self.draft_frame)
            if active and active.source and self._before_audition is None:
                frame = self.draft_frame - active.timeline.start_frame
                film = time_label(active.source.start_us // 1000 + self._ms(frame))
            else:
                film = "—"
            text = f"Фильм {film} · <b>Ролик {time_label(self._ms(self.draft_frame))}</b>"
        else:
            position = self.movie.player.position()
            film = time_label(position) if self.movie.path else "—"
            text = f"<b>Фильм {film}</b> · Ролик {time_label(self._ms(self.draft_frame))}"
        self.clock.setText(text)
        with QSignalBlocker(self.overview):
            self.overview.setValue(self.draft_frame)

    def play_block(self) -> None:
        self._end_audition()
        block = self.window.block
        voice = self.voice.get(block.id) if block else None
        if voice is not None:
            self._play_draft(voice.timeline.start_frame, play=True, paragraph=voice.timeline)
        else:
            self.window.statusBar().showMessage("Сначала соберите черновик для просмотра.", 4000)

    def repeat_preview(self) -> None:
        if self._preview_interval is not None:
            self._set_view(True)
            self._seek_draft(self._preview_interval.start_frame, play=True)

    def step(self, direction: int) -> None:
        if self._using_draft:
            frame = min(max(0, self.draft_frame + direction), self.total_frames - 1)
            self._play_draft(frame, play=False)
        elif self.movie.path is not None:
            asset = self._alternate_film or self.window.store.get_media()
            frame = floor(self.movie.player.position() * asset.frame_rate / 1000) + direction
            limit = (asset.duration_us - 1) // 1000
            self.movie.seek(min(limit, ceil(max(0, frame) * 1000 / asset.frame_rate)))

    def jump_cut(self, direction: int) -> None:
        if not self._using_draft:
            return
        cuts = sorted(clip.timeline.start_frame for clips in self.clips.values() for clip in clips)
        if direction < 0:
            frame = next((cut for cut in reversed(cuts) if cut < self.draft_frame), None)
        else:
            frame = next((cut for cut in cuts if cut > self.draft_frame), None)
        if frame is not None:
            self._overview_selected(frame)

    def mark_trim(self, *, start: bool) -> None:
        clip = self.clip
        if self._using_draft or clip is None or clip.source is None:
            return
        position = self.movie.player.position() * 1000
        if clip.source.start_us <= position < clip.source.end_us:
            self.movie.pause()
            offset = floor((position - clip.source.start_us) * self.rate / 1_000_000)
            if start:
                self.trim_start.setValue(offset)
            else:
                self.trim_end.setValue(
                    clip.timeline.end_frame - clip.timeline.start_frame - 1 - offset
                )

    def fullscreen(self) -> None:
        expanded = not self.window.isFullScreen()
        for panel in (
            self.window.workspace_header,
            self.window.workspace_modes,
            self.window.block_list,
            self.review_panel,
            self.timeline_panel,
            self.window.menuBar(),
        ):
            panel.setVisible(not expanded)
        self.fullscreen_button.setText("Вернуться (F11)" if expanded else "На весь экран")
        if expanded:
            self.window.showFullScreen()
            self.active_player.video.setFocus()
        else:
            self.window.showNormal()
