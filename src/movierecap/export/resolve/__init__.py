"""Create a working or portable DaVinci Resolve interchange package."""

import ctypes
import errno
import json
import os
import sys
import wave
from collections.abc import Callable
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

from movierecap.contracts import ExportSnapshot, FrameInterval, TimelineClip
from movierecap.contracts.time import microseconds_to_frame
from movierecap.project import ProjectStore

from ..control import check_cancelled
from ..inputs import ExportInputs
from ._media import (
    SAMPLE_RATE,
    Movie,
    read_movie,
    render_audio,
    render_picture,
    render_placeholder,
)
from ._voice import render_take
from .xml import ResolveAsset, ResolveItem, write_xml

__all__ = ["publish_resolve"]

_RELINK = """Импорт в DaVinci Resolve Studio

Откройте File → Import Timeline и выберите timeline.xml.
В XML используются абсолютные ссылки на медиа. После переноса пакета
найдите отсутствующие клипы в Media Pool, выберите Relink Selected Clips
и укажите соответствующие папки внутри пакета. В manifest.json указано,
какой путь из XML соответствует каждому относительному пути в пакете.
В рабочем пакете внешний оригинал нужно оставить доступным или перепривязать.

A1 — отдельные записи диктора; voice.wav — их сборка для сравнения.
A2 — выбранный звук фильма, без изменения уровня в WAV. Если Resolve не
перенёс уровень или связь с V1, установите −12 дБ на A2 в Fairlight и
используйте Link Clips для соответствующих пар V1/A2.
"""

_FORMAT = "resolve-xmeml"
_WIDTH, _HEIGHT = 1920, 1080


def _publish_directory(staging: Path, destination: Path) -> None:
    """Atomically publish on Windows/Linux, without replacing even an empty directory."""
    if os.name == "nt":
        staging.rename(destination)
        return
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "linux":
        rename = libc.renameat2
        rename.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        at_fdcwd, rename_noreplace = -100, 1
        result = rename(
            at_fdcwd,
            os.fsencode(staging),
            at_fdcwd,
            os.fsencode(destination),
            rename_noreplace,
        )
    elif sys.platform == "darwin":
        rename = libc.renamex_np
        rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        rename_excl = 4
        result = rename(os.fsencode(staging), os.fsencode(destination), rename_excl)
    else:
        raise OSError(errno.ENOTSUP, "Atomic directory publication is unavailable", destination)
    if result:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), destination)


def _check_clips(snapshot: ExportSnapshot) -> dict[str, list[TimelineClip]]:
    tracks: dict[str, list[TimelineClip]] = {"V1": [], "A1": [], "A2": []}
    ids = set()
    for clip in sorted(snapshot.clips, key=lambda clip: clip.timeline.start_frame):
        if clip.version_id != snapshot.version_id or clip.track not in tracks or clip.id in ids:
            raise ValueError("Снимок содержит недопустимый клип.")
        ids.add(clip.id)
        track = tracks[clip.track]
        previous_end = track[-1].timeline.end_frame if track else 0
        if clip.timeline.start_frame < previous_end:
            raise ValueError(f"Пересекающиеся клипы на дорожке {clip.track}.")
        if clip.track == "A1":
            if clip.timeline.start_frame != previous_end or clip.take_id is None:
                raise ValueError("Дорожка A1 должна состоять из непрерывных записей диктора.")
        elif clip.take_id is not None or (clip.track == "A2" and clip.media_id is None):
            raise ValueError(f"Неожиданный источник на дорожке {clip.track}.")
        track.append(clip)
    return tracks


def _source_frames(clip: TimelineClip, movie: Movie, timeline_rate: Fraction) -> FrameInterval:
    interval = clip.source
    assert interval is not None
    start = microseconds_to_frame(interval.start_us, movie.rate)
    end = microseconds_to_frame(interval.end_us, movie.rate)
    if start >= end or end > movie.frames:
        raise ValueError(f"Монтажный диапазон за пределами фильма: {clip.id}.")
    # Rounding two cumulative timeline boundaries can shift their difference
    # by less than one frame. A larger discrepancy would require a speed edit.
    timeline_seconds = Fraction(clip.timeline.end_frame - clip.timeline.start_frame) / timeline_rate
    source_seconds = Fraction(end - start) / movie.rate
    if abs(source_seconds - timeline_seconds) >= 1 / timeline_rate:
        raise ValueError(f"Длительность плана не совпадает с длительностью источника: {clip.id}.")
    return FrameInterval(start, end)


def _film_items(
    store: ProjectStore | ExportInputs,
    tracks: dict[str, list[TimelineClip]],
    staging: Path,
    snapshot: ExportSnapshot,
    *,
    portable: bool,
    handles: int,
    cancel: Callable[[], bool] | None = None,
) -> list[ResolveItem]:
    movies: dict[str, tuple[int, Movie]] = {}
    full_media: dict[str, tuple[ResolveAsset, ResolveAsset | None]] = {}
    order = {block.id: block.order + 1 for block in store.list_blocks(snapshot.version_id)}
    film_audio = {
        (clip.block_id, clip.timeline, clip.media_id, clip.source): clip for clip in tracks["A2"]
    }
    audio_streams = snapshot.settings.get("audio_streams")
    items = []
    placeholder_labels: set[str] = set()
    for index, clip in enumerate(tracks["V1"], 1):
        check_cancelled(cancel)
        if clip.media_id is None:
            try:
                label = f"ЗАМЕНИТЬ · АБЗАЦ {order[clip.block_id]}"
            except KeyError:
                raise ValueError(f"Не найден абзац для заглушки: {clip.block_id}.") from None
            directory = staging / "media" / "placeholders"
            directory.mkdir(parents=True, exist_ok=True)
            frames = clip.timeline.end_frame - clip.timeline.start_frame
            name = f"{label} ({index:04d})" if label in placeholder_labels else label
            placeholder_labels.add(label)
            picture = render_placeholder(
                directory / f"{name}.mov",
                label,
                snapshot.frame_rate,
                frames,
                _WIDTH,
                _HEIGHT,
                cancel=cancel,
            )
            items.append(ResolveItem(clip, picture, FrameInterval(0, frames)))
            continue

        media_id = clip.media_id
        if media_id not in movies:
            reference = store.get_media(media_id)
            if reference is None:
                raise ValueError(f"Не найден исходный фильм: {media_id}.")
            audio_index = audio_streams.get(media_id) if isinstance(audio_streams, dict) else None
            if type(audio_index) is not int:
                audio_index = reference.selected_audio_track
                if audio_index is None:
                    audio_index = next(
                        (track.index for track in reference.tracks if track.kind == "audio"),
                        None,
                    )
            movie = read_movie(
                store.resolve_path(reference.path),
                reference,
                snapshot.frame_rate,
                audio_index,
                check=lambda: check_cancelled(cancel),
            )
            movies[media_id] = (len(movies) + 1, movie)
        number, movie = movies[media_id]
        source = _source_frames(clip, movie, snapshot.frame_rate)
        audio_clip = film_audio.pop(
            (clip.block_id, clip.timeline, clip.media_id, clip.source), None
        )
        if audio_clip is not None and movie.audio is None:
            raise ValueError(f"У клипа A2 нет выбранной звуковой дорожки: {audio_clip.id}.")
        if portable:
            directory = staging / "media" / "cuts"
            directory.mkdir(parents=True, exist_ok=True)
            span = FrameInterval(
                max(0, source.start_frame - handles),
                min(movie.frames, source.end_frame + handles),
            )
            picture = render_picture(
                movie, span, directory / f"clip-{index:04d}.mov", cancel=cancel
            )
            audio = (
                render_audio(movie, span, directory / f"clip-{index:04d}-a2.wav", cancel=cancel)
                if audio_clip is not None
                else None
            )
            source = FrameInterval(
                source.start_frame - span.start_frame,
                source.end_frame - span.start_frame,
            )
        else:
            directory = staging / "media" / "films"
            name = f"film-{number:04d}"
            span = FrameInterval(0, movie.frames)
            if media_id not in full_media:
                if movie.timecode_frame is not None:
                    picture = movie.asset()
                else:
                    directory.mkdir(parents=True, exist_ok=True)
                    picture = render_picture(movie, span, directory / f"{name}.mov", cancel=cancel)
                full_media[media_id] = (picture, None)
            picture, audio = full_media[media_id]
            if audio_clip is not None and audio is None:
                directory.mkdir(parents=True, exist_ok=True)
                audio = render_audio(movie, span, directory / f"{name}-a2.wav", cancel=cancel)
                full_media[media_id] = (picture, audio)
        link_id = clip.id if audio_clip is not None else None
        items.append(ResolveItem(clip, picture, source, link_id))
        if audio_clip is not None:
            assert audio is not None
            items.append(ResolveItem(audio_clip, audio, source, link_id))
    if film_audio:
        raise ValueError("У клипа A2 нет соответствующего клипа с фильмом на V1.")
    return items


def _narration_items(
    store: ProjectStore | ExportInputs,
    clips: list[TimelineClip],
    staging: Path,
    snapshot: ExportSnapshot,
    cancel: Callable[[], bool] | None = None,
) -> list[ResolveItem]:
    takes = {take.id: take for take in store.list_takes(snapshot.version_id)}
    directory = staging / "media" / "takes"
    items = []
    with wave.open(str(staging / "voice.wav"), "wb") as voice:
        voice.setparams((1, 2, SAMPLE_RATE, 0, "NONE", "not compressed"))
        for index, clip in enumerate(clips, 1):
            check_cancelled(cancel)
            take = takes.get(clip.take_id)
            if (
                take is None
                or take.block_id != clip.block_id
                or clip.source_samples is None
                or clip.source_samples.end_sample > take.sample_count
            ):
                raise ValueError(f"Не найден диапазон записи диктора для клипа {clip.id}.")
            directory.mkdir(parents=True, exist_ok=True)
            asset, source = render_take(
                store,
                take,
                clip,
                directory / f"take-{index:04d}.wav",
                snapshot.frame_rate,
                voice,
                cancel=cancel,
            )
            items.append(ResolveItem(clip, asset, source))
    return items


def publish_resolve(
    store: ProjectStore | ExportInputs,
    snapshot: ExportSnapshot,
    directory: Path,
    *,
    portable: bool = False,
    handle_frames: int = 0,
    preview: Callable[[Path], Path] | None = None,
    cancel: Callable[[], bool] | None = None,
) -> ExportSnapshot:
    """Publish a complete package and return its snapshot for the caller to persist."""
    if type(handle_frames) is not int or handle_frames < 0:
        raise ValueError("Запас должен быть неотрицательным целым числом кадров.")
    if handle_frames and not portable:
        raise ValueError("Запас кадров допустим только для переносимого пакета.")
    destination = directory.parent.resolve() / directory.name
    if os.path.lexists(destination):
        raise FileExistsError(destination)
    check_cancelled(cancel)
    tracks = _check_clips(snapshot)
    title = store.get_version(snapshot.version_id).title
    title = f"{title} · {destination.name} · {snapshot.id[:8]}"
    mode = "portable" if portable else "working"
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".resolve-", dir=destination.parent) as scratch:
        staging = Path(scratch) / "package"
        staging.mkdir()
        items = _film_items(
            store,
            tracks,
            staging,
            snapshot,
            portable=portable,
            handles=handle_frames,
            cancel=cancel,
        )
        items.extend(_narration_items(store, tracks["A1"], staging, snapshot, cancel))

        media: dict[Path, str | None] = {}
        published_items = []
        for item in items:
            path = item.asset.path
            if path.is_relative_to(staging):
                relative = path.relative_to(staging)
                published = destination / relative
                media[published] = relative.as_posix()
                item = replace(item, asset=replace(item.asset, path=published))
            elif portable:
                raise ValueError("Переносимый пакет содержит ссылку на внешний файл.")
            else:
                media[path] = None
            published_items.append(item)
        write_xml(
            staging / "timeline.xml",
            title,
            snapshot.frame_rate,
            published_items,
            width=_WIDTH,
            height=_HEIGHT,
        )
        manifest = {
            "format": _FORMAT,
            "mode": mode,
            "snapshot_id": snapshot.id,
            "sequence": title,
            "frame_rate": str(snapshot.frame_rate),
            "handle_frames": handle_frames,
            "timeline": "timeline.xml",
            "voice": "voice.wav",
            "media": [
                {"xml_path": str(path), "path": relative} for path, relative in media.items()
            ],
        }
        check_cancelled(cancel)
        if preview is not None:
            expected = staging / "preview.mp4"
            if (
                preview(expected) != expected
                or not expected.is_file()
                or not expected.stat().st_size
            ):
                raise ValueError("Рендер не создал preview.mp4 в пакете.")
            manifest["preview"] = "preview.mp4"
        (staging / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        (staging / "RELINK.txt").write_text(_RELINK, encoding="utf-8")
        paths = tuple(
            destination / path.relative_to(staging)
            for path in sorted(staging.rglob("*"))
            if path.is_file()
        )
        check_cancelled(cancel)
        _publish_directory(staging, destination)
    return replace(
        snapshot,
        paths=paths,
        handle_frames=handle_frames,
        settings={"format": _FORMAT, "mode": mode, **snapshot.settings},
    )
