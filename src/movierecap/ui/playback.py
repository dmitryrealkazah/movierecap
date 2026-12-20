"""Source playback. Qt sees the ordinal of an audio track, not its stream index."""

from pathlib import Path

from PySide6.QtCore import QSignalBlocker, Qt, QUrl, Signal
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QSlider, QVBoxLayout, QWidget

from movierecap.contracts import SourceInterval


def time_label(milliseconds: int) -> str:
    seconds, ms = divmod(milliseconds, 1000)
    minutes, sec = divmod(seconds, 60)
    hours, minute = divmod(minutes, 60)
    return f"{hours:02}:{minute:02}:{sec:02}.{ms:03}"


class MoviePlayer(QWidget):
    starting = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.video = QVideoWidget()
        self.video.setAspectRatioMode(Qt.AspectRatioMode.KeepAspectRatio)
        self.video.setMinimumSize(210, 120)
        self.remote_notice = QLabel("Видео выведено на второй экран.")
        self.remote_notice.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.remote_notice.hide()

        self.audio = QAudioOutput(self)
        self.player = QMediaPlayer(self)
        self.player.setAudioOutput(self.audio)
        self.player.setVideoOutput(self.video)
        self.path: Path | None = None
        self._audio_ordinal = -1
        self._range_end: int | None = None
        self._pending_range: SourceInterval | None = None
        self._pending_seek: tuple[int, bool] | None = None

        self.message = QLabel("Фильм не выбран")
        self.message.setWordWrap(True)
        self.button = QPushButton("Воспроизвести")
        self.button.setToolTip("Воспроизвести / пауза (Пробел в списке или плеере)")
        self.button.clicked.connect(self.toggle)
        self.position = QSlider(Qt.Orientation.Horizontal)
        self.position.setAccessibleName("Позиция в фильме")
        self.position.setRange(0, 0)
        self.position.valueChanged.connect(self._seek)
        self.clock = QLabel(time_label(0))

        controls = QHBoxLayout()
        controls.addWidget(self.button)
        controls.addWidget(self.position, 1)
        controls.addWidget(self.clock)
        layout = QVBoxLayout(self)
        layout.addWidget(self.video, 1)
        layout.addWidget(self.remote_notice, 1)
        layout.addLayout(controls)
        layout.addWidget(self.message)

        self.player.tracksChanged.connect(self._sync_audio)
        self.player.mediaStatusChanged.connect(self._media_status)
        self.player.durationChanged.connect(self.position.setMaximum)
        self.player.positionChanged.connect(self._position_changed)
        self.player.playbackStateChanged.connect(self._playback_state)
        self.player.errorOccurred.connect(self._error)
        self.button.setEnabled(False)
        self.position.setEnabled(False)

    def set_source(self, path: Path | None, ordinal: int = -1, *, reload: bool = False) -> None:
        self._audio_ordinal = ordinal
        if self.path != path or reload:
            self.stop()
            self.path = path
            self.message.setText(path.name if path else "Фильм недоступен")
            source = QUrl.fromLocalFile(str(path)) if path is not None else QUrl()
            if reload:
                self.player.setSource(QUrl())
            self.player.setSource(source)
        self.button.setEnabled(path is not None)
        self.position.setEnabled(path is not None)
        self._sync_audio()

    def set_secondary_video(self, video: QVideoWidget | None) -> None:
        self.player.setVideoOutput(video if video is not None else self.video)
        self.video.setVisible(video is None)
        self.remote_notice.setVisible(video is not None)

    def _sync_audio(self) -> None:
        tracks = self.player.audioTracks()
        if tracks:
            # Do not silently play another language if the backend omits the selected track.
            ordinal = self._audio_ordinal if self._audio_ordinal < len(tracks) else -1
            self.player.setActiveAudioTrack(ordinal)
            if ordinal != self._audio_ordinal:
                self.message.setText("Выбранная аудиодорожка недоступна в плеере")
            elif self.path is not None:
                self.message.setText(self.path.name)

    def _media_status(self, status: QMediaPlayer.MediaStatus) -> None:
        if status == QMediaPlayer.MediaStatus.LoadedMedia:
            self._sync_audio()
            if self._pending_range is not None:
                interval, self._pending_range = self._pending_range, None
                self.play_interval(interval)
            elif self._pending_seek is not None:
                position, play = self._pending_seek
                self._pending_seek = None
                self.seek(position, play=play)

    def _position_changed(self, position: int) -> None:
        if self._range_end is not None and position >= self._range_end:
            self._range_end = None
            self.player.pause()
        with QSignalBlocker(self.position):
            self.position.setValue(position)
        self.clock.setText(time_label(position))

    def _playback_state(self, state: QMediaPlayer.PlaybackState) -> None:
        playing = state == QMediaPlayer.PlaybackState.PlayingState
        self.button.setText("Пауза" if playing else "Воспроизвести")

    def _error(self, _error: QMediaPlayer.Error, message: str) -> None:
        self._pending_range = None
        self._pending_seek = None
        self.message.setText(f"Ошибка плеера: {message}")

    def _seek(self, position: int) -> None:
        self._range_end = None
        self._pending_range = None
        self._pending_seek = None
        self.player.setPosition(position)

    def seek(self, position: int, *, play: bool = False) -> None:
        if self.path is None:
            return
        self.clear_interval()
        if self.player.mediaStatus() in (
            QMediaPlayer.MediaStatus.NoMedia,
            QMediaPlayer.MediaStatus.LoadingMedia,
        ):
            self._pending_seek = (position, play)
            return
        self._seek(position)
        if play:
            self.starting.emit()
            self.player.play()
        else:
            self.pause()

    def toggle(self) -> None:
        if self.path is None:
            return
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.pause()
        else:
            self.starting.emit()
            self.player.play()

    def play_interval(self, interval: SourceInterval) -> None:
        if self.path is None:
            return
        self._pending_seek = None
        if self.player.mediaStatus() == QMediaPlayer.MediaStatus.LoadingMedia:
            self._pending_range = interval
            return
        self.starting.emit()
        self._range_end = None
        self.player.setPosition(interval.start_us // 1000)
        self._range_end = (interval.end_us + 999) // 1000
        self.player.play()

    def pause(self) -> None:
        self._pending_range = None
        self._pending_seek = None
        self.player.pause()

    def clear_interval(self) -> None:
        if self._range_end is not None or self._pending_range is not None:
            self._range_end = None
            self.pause()

    def stop(self) -> None:
        self._pending_range = None
        self._pending_seek = None
        self._range_end = None
        self.player.stop()
