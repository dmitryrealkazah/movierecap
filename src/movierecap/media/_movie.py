import hashlib
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from fractions import Fraction
from pathlib import Path
from threading import Lock
from typing import Any

from movierecap.contracts import MediaAsset, MediaTrack
from movierecap.project import ProjectStore

from ._ffmpeg import MediaError, fraction, local_file, probe

_media_write_lock = Lock()


@dataclass(frozen=True, slots=True)
class _Video:
    index: int
    width: int
    height: int
    sar: Fraction
    dar: Fraction
    field_order: str | None
    frame_rate: Fraction
    variable_frame_rate: bool
    time_base: Fraction
    start_pts: Fraction
    duration_us: int
    format_start_us: int
    format_name: str

    @property
    def start_us(self) -> int:
        return round(self.start_pts * self.time_base * 1_000_000)


@dataclass(frozen=True, slots=True)
class MovieProbe:
    """Film metadata; pixel dimensions are encoded, while SAR/DAR describe display."""

    asset: MediaAsset
    width: int
    height: int
    sar: Fraction
    dar: Fraction
    field_order: str | None
    frame_rate: Fraction
    format_name: str
    video_stream_index: int
    _file_stamp: tuple[int, ...] = field(repr=False, compare=False)


def _us(value: str | None) -> int | None:
    parsed = fraction(value)
    return round(parsed * 1_000_000) if parsed is not None else None


def _tag_duration(stream: dict[str, Any], start_us: int) -> int | None:
    # Matroska has no stream duration field; its DURATION tag is a timestamp from zero.
    timestamp = stream.get("tags", {}).get("DURATION", "")
    parts = timestamp.split(":")
    if len(parts) != 3:
        return None
    hours, minutes, seconds = map(fraction, parts)
    if hours is None or minutes is None or seconds is None:
        return None
    return round((hours * 3600 + minutes * 60 + seconds) * 1_000_000) - start_us


def _video_info(data: dict[str, Any]) -> _Video:
    stream = next(
        (
            stream
            for stream in data.get("streams", [])
            if stream["codec_type"] == "video"
            and not stream.get("disposition", {}).get("attached_pic")
        ),
        None,
    )
    if stream is None:
        raise MediaError("В файле нет видеодорожки.")
    width, height = stream.get("width", 0), stream.get("height", 0)
    average = fraction(stream.get("avg_frame_rate"))
    nominal = fraction(stream.get("r_frame_rate"))
    fps = average or nominal
    time_base = fraction(stream.get("time_base"))
    if width <= 0 or height <= 0 or not fps or fps < 0 or not time_base or time_base < 0:
        raise MediaError("Не удалось определить размер кадра, частоту или шкалу видео.")
    sar = fraction(stream.get("sample_aspect_ratio"))
    dar = fraction(stream.get("display_aspect_ratio"))
    if not sar or sar < 0:
        sar = dar * height / width if dar and dar > 0 else Fraction(1)
    container = data.get("format", {})
    format_start = _us(container.get("start_time"))
    format_start_us = format_start or 0
    raw_start_pts = stream.get("start_pts")
    if isinstance(raw_start_pts, int):
        start_pts = Fraction(raw_start_pts)
    else:
        start_time = fraction(stream.get("start_time"))
        if start_time is None:
            start_time = Fraction(format_start_us, 1_000_000)
        start_pts = start_time / time_base
    start_us = round(start_pts * time_base * 1_000_000)
    format_name = container.get("format_name", "")
    is_matroska = bool({"matroska", "webm"}.intersection(format_name.split(",")))
    duration_us = _us(stream.get("duration"))
    if (duration_us is None or duration_us <= 0) and is_matroska:
        duration_us = _tag_duration(stream, start_us)
    if duration_us is None or duration_us <= 0:
        # Matroska's segment duration is measured from PTS zero. Elsewhere,
        # format.duration is a span measured from the first stream's start.
        skipped_us = max(0, start_us - format_start) if format_start is not None else 0
        if is_matroska:
            skipped_us = start_us
        container_duration = _us(container.get("duration"))
        duration_us = (
            container_duration - skipped_us if container_duration and container_duration > 0 else 0
        )
    if duration_us <= 0:
        raise MediaError("Не удалось определить длительность видео.")
    return _Video(
        index=stream["index"],
        width=width,
        height=height,
        sar=sar,
        dar=Fraction(width, height) * sar,
        field_order=stream.get("field_order"),
        frame_rate=fps,
        variable_frame_rate=bool(average and nominal and average != nominal),
        time_base=time_base,
        start_pts=start_pts,
        duration_us=duration_us,
        format_start_us=format_start_us,
        format_name=format_name,
    )


def _metadata(path: Path) -> dict[str, Any]:
    return probe(path, "-show_streams", "-show_format")


def _file_stamp(path: Path) -> tuple[int, ...]:
    info = path.stat()
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def probe_movie(path: Path, *, check: Callable[[], None] | None = None) -> MovieProbe:
    """Read metadata and compute the demo's streaming SHA-256.

    The VFR flag is a metadata hint (average rate differs from nominal rate).
    Frame extraction always uses decoded timestamps.
    """
    if check is not None:
        check()
    path = local_file(path)
    stamp = _file_stamp(path)
    data = _metadata(path)
    video = _video_info(data)
    with path.open("rb") as stream:
        digest = hashlib.sha256()
        while chunk := stream.read(1024 * 1024):
            if check is not None:
                check()
            digest.update(chunk)
        fingerprint = digest.hexdigest()
    if _file_stamp(path) != stamp:
        raise MediaError(f"Файл изменился при проверке: «{path}».")
    tracks = tuple(
        MediaTrack(
            index=stream["index"],
            kind=stream["codec_type"],
            codec=stream.get("codec_name"),
            language=stream.get("tags", {}).get("language"),
            title=stream.get("tags", {}).get("title"),
        )
        for stream in data["streams"]
    )
    audio = [track for track in tracks if track.kind == "audio"]
    russian = next(
        (
            track
            for track in audio
            if (track.language or "").lower().replace("_", "-").split("-")[0]
            in {"ru", "rus", "russian"}
        ),
        None,
    )
    selected = russian or (audio[0] if audio else None)
    asset = MediaAsset(
        path=path,
        fingerprint=fingerprint,
        duration_us=video.duration_us,
        frame_rate=video.frame_rate,
        start_us=video.start_us,
        variable_frame_rate=video.variable_frame_rate,
        tracks=tracks,
        selected_audio_track=selected.index if selected is not None else None,
    )
    return MovieProbe(
        asset=asset,
        width=video.width,
        height=video.height,
        sar=video.sar,
        dar=video.dar,
        field_order=video.field_order,
        frame_rate=video.frame_rate,
        format_name=video.format_name,
        video_stream_index=video.index,
        _file_stamp=stamp,
    )


def link_movie(store: ProjectStore, probe: MovieProbe) -> MediaAsset:
    """Link the probed file; a move may update the path but never replace the film."""
    path = Path(probe.asset.path)
    if _file_stamp(path) != probe._file_stamp:
        raise MediaError(f"Файл изменился после проверки: «{path}». Проверьте его повторно.")
    reference = path.relative_to(store.directory) if path.is_relative_to(store.directory) else path
    with _media_write_lock:
        current = store.get_media()
        if current is None:
            asset = replace(probe.asset, path=reference)
        else:
            if current.fingerprint != probe.asset.fingerprint:
                raise ValueError("Этот файл не совпадает с фильмом проекта.")
            # A relink only changes the reference, so existing timing and edits stay valid.
            asset = replace(current, path=reference)
        store.set_media(asset)
    return asset


def select_audio(store: ProjectStore, stream_index: int) -> MediaAsset:
    """Persist an audio choice using the global ffprobe stream index."""
    with _media_write_lock:
        asset = store.get_media()
        if asset is None:
            raise ValueError("Сначала подключите фильм.")
        selected = replace(asset, selected_audio_track=stream_index)
        store.set_media(selected)
    return selected


def audio_ordinal(asset: MediaAsset, stream_index: int) -> int:
    """Convert a global ffprobe stream index to a zero-based Qt audio index."""
    indexes = [track.index for track in asset.tracks if track.kind == "audio"]
    return indexes.index(stream_index)
