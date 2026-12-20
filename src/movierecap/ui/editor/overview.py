"""Compact timeline overview and an envelope of the accepted WAV take."""

import wave
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QSlider, QStyle, QStyleOptionSlider


class Overview(QSlider):
    def __init__(self) -> None:
        super().__init__(Qt.Orientation.Horizontal)
        self.markers: list[int] = []
        self.setAccessibleName("Весь ролик")
        self.setToolTip("Весь ролик: выберите позицию. Оранжевые отметки — проблемы.")

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            option = QStyleOptionSlider()
            self.initStyleOption(option)
            self.setFocus()
            self.setValue(
                QStyle.sliderValueFromPosition(
                    self.minimum(),
                    self.maximum(),
                    int(event.position().x()),
                    self.width(),
                    option.upsideDown,
                )
            )
            event.accept()
        else:
            super().mousePressEvent(event)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setPen(QPen(QColor("#d27724"), 2))
        for frame in self.markers:
            x = round((self.width() - 12) * frame / max(1, self.maximum())) + 6
            painter.drawLine(x, 0, x, 5)


def envelope(path: Path) -> str:
    """Sample short windows across a WAV, bounding I/O even for unusually long takes."""
    heights = "▁▂▃▄▅▆▇█"
    with wave.open(str(path), "rb") as audio:
        frames = audio.getnframes()
        count = min(54, frames)
        width = audio.getsampwidth()
        if width != 2 or not count:
            return ""
        peaks = []
        for index in range(count):
            start = index * frames // count
            end = (index + 1) * frames // count
            audio.setpos(start)
            samples = audio.readframes(min(end - start, 2048))
            peak = max(
                (
                    abs(int.from_bytes(samples[i : i + 2], "little", signed=True))
                    for i in range(0, len(samples), 2)
                ),
                default=0,
            )
            peaks.append(peak)
    maximum = max(1, max(peaks))
    return "".join(heights[round(peak * 7 / maximum)] for peak in peaks)
