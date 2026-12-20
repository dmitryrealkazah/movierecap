"""Cancellable FFmpeg execution for staged preview files."""

from collections.abc import Callable

from movierecap.export.control import check_cancelled
from movierecap.export.resolve._media import ffmpeg


class RenderProcess:
    def __init__(self, cancel: Callable[[], bool] | None) -> None:
        self.cancel = cancel

    def check(self) -> None:
        check_cancelled(self.cancel)

    def ffmpeg(self, *args: str) -> None:
        self.check()
        ffmpeg(*args, cancel=self.cancel)
        self.check()
