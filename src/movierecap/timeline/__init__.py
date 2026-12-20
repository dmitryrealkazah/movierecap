"""Assemble an edit from selected narration and authored source ranges."""

from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, replace
from fractions import Fraction
from math import ceil, floor
from uuid import NAMESPACE_URL, uuid5

from movierecap.contracts import (
    ExportSnapshot,
    FrameInterval,
    MediaAsset,
    SampleInterval,
    ScriptBlock,
    SourceInterval,
    TimelineClip,
    microseconds_to_frame,
    seconds_to_frame,
)
from movierecap.project import ProjectStore

__all__ = ["AssemblyError", "AssemblyResult", "assemble"]

_US_PER_SECOND = 1_000_000
_RULES_VERSION = "C01-explicit-intervals-v2"


class AssemblyError(ValueError):
    """The edit cannot be assembled until an input or a lock is corrected."""


@dataclass(frozen=True, slots=True)
class AssemblyResult:
    snapshot: ExportSnapshot
    warnings: tuple[str, ...]


def _id(*parts: object) -> str:
    return uuid5(NAMESPACE_URL, f"movierecap/timeline/{parts!r}").hex


def _claim_id(preferred: str, occupied: set[str]) -> str:
    """Keep generated IDs stable unless a lock or another clip already owns one."""
    candidate = preferred
    attempt = 0
    while candidate in occupied:
        attempt += 1
        candidate = _id(preferred, attempt)
    occupied.add(candidate)
    return candidate


def _label(block: ScriptBlock) -> str:
    return f"Абзац {block.order + 1} ({block.id})"


def _source_us(frame: int, rate: Fraction) -> int:
    """Encode a native frame boundary at SourceInterval's microsecond precision."""
    return round(frame * _US_PER_SECOND / rate)


def _whole_source_frames(source: SourceInterval, media: MediaAsset) -> tuple[int, int]:
    """Keep only whole native frames inside the clamped author window."""
    rate = media.frame_rate
    start = floor(source.start_us * rate / _US_PER_SECOND)
    if _source_us(start, rate) < source.start_us:
        start += 1
    limit_us = min(source.end_us, media.duration_us)
    end = ceil(limit_us * rate / _US_PER_SECOND)
    if _source_us(end, rate) > limit_us:
        end -= 1
    return start, end


class _UsedFrames:
    """A sorted union of used native frame ranges for one asset."""

    def __init__(self) -> None:
        self.ranges: list[tuple[int, int]] = []

    def reserve(self, start: int, end: int) -> None:
        before = []
        after = []
        for left, right in self.ranges:
            if right < start:
                before.append((left, right))
            elif left > end:
                after.append((left, right))
            else:
                start = min(start, left)
                end = max(end, right)
        self.ranges = [*before, (start, end), *after]

    def available(self, start: int, end: int) -> Iterator[tuple[int, int]]:
        # reserve() replaces the list, so an active iterator keeps its original ranges.
        for left, right in self.ranges:
            if right <= start:
                continue
            if left >= end:
                break
            if left > start:
                yield start, left
            start = right
        if start < end:
            yield start, end


def _load_locks(
    previous: list[TimelineClip],
    narration: dict[str, TimelineClip],
    assets: dict[str, MediaAsset],
    used: dict[str, _UsedFrames],
    rate: Fraction,
) -> dict[str, list[TimelineClip]]:
    old_narration = defaultdict(list)
    for clip in previous:
        if clip.track == "A1" and clip.take_id is not None:
            old_narration[clip.block_id].append(clip.timeline)

    locked = defaultdict(list)
    for clip in previous:
        if clip.track != "V1" or not clip.locked:
            continue
        label = f"Закреплённый план {clip.id} (абзац {clip.block_id})"
        anchors = old_narration[clip.block_id]
        if len(anchors) != 1:
            raise AssemblyError(
                f"{label}: нет однозначной прежней позиции A1. Снимите закрепление "
                "или восстановите прежнюю склейку."
            )
        new_voice = narration[clip.block_id].timeline
        old_voice = anchors[0]
        offset = new_voice.start_frame - old_voice.start_frame
        start = clip.timeline.start_frame + offset
        end = clip.timeline.end_frame + offset
        if start < new_voice.start_frame or end > new_voice.end_frame:
            raise AssemblyError(
                f"{label} выходит за границы новой озвучки. Подрежьте или открепите "
                "план либо выберите более длинный дубль."
            )
        if locked[clip.block_id] and start < locked[clip.block_id][-1].timeline.end_frame:
            conflict = locked[clip.block_id][-1].id
            raise AssemblyError(
                f"{label} перекрывает закреплённый план {conflict}. "
                "Передвиньте, подрежьте или открепите один из планов."
            )
        if clip.take_id is not None:
            raise AssemblyError(
                f"{label} ссылается на дубль. Замените источник или открепите план."
            )
        if clip.media_id is not None and clip.source is not None:
            media = assets[clip.media_id]
            source_start = microseconds_to_frame(clip.source.start_us, media.frame_rate)
            source_end = microseconds_to_frame(clip.source.end_us, media.frame_rate)
            if (
                source_start >= source_end
                or clip.source.end_us > media.duration_us
                or _source_us(source_end, media.frame_rate) > media.duration_us
            ):
                raise AssemblyError(
                    f"{label}: неверные границы источника. Подрежьте или открепите план."
                )
            # Rounding absolute boundaries independently allows either adjacent
            # integer length for mixed rates, but requires an exact match at equal rates.
            native_length = (source_end - source_start) * rate / media.frame_rate
            if not floor(native_length) <= end - start <= ceil(native_length):
                raise AssemblyError(
                    f"{label}: длительность плана не совпадает с длительностью источника. "
                    "Скорректируйте границы или открепите план."
                )
            used[media.id].reserve(source_start, source_end)
        locked[clip.block_id].append(replace(clip, timeline=FrameInterval(start, end)))
    return locked


def _adjacent_source_windows(intervals: tuple[SourceInterval, ...]) -> Iterator[SourceInterval]:
    # A shared cut inside a native frame must not discard that frame from both windows.
    remaining = iter(intervals)
    pending = next(remaining, None)
    if pending is None:
        return
    for interval in remaining:
        if pending.end_us == interval.start_us:
            pending = SourceInterval(pending.start_us, interval.end_us)
        else:
            yield pending
            pending = interval
    yield pending


def _available_source(
    block: ScriptBlock, film: MediaAsset, used: _UsedFrames
) -> Iterator[tuple[int, int]]:
    for interval in _adjacent_source_windows(block.source_intervals):
        start, end = _whole_source_frames(interval, film)
        if start < end:
            yield from used.available(start, end)


def _unlocked_spans(
    timeline: FrameInterval, locked: list[TimelineClip]
) -> Iterator[tuple[int, int]]:
    start = timeline.start_frame
    for clip in locked:
        if start < clip.timeline.start_frame:
            yield start, clip.timeline.start_frame
        start = clip.timeline.end_frame
    if start < timeline.end_frame:
        yield start, timeline.end_frame


def _assemble_video(
    block: ScriptBlock,
    timeline: FrameInterval,
    rate: Fraction,
    film: MediaAsset | None,
    used: dict[str, _UsedFrames],
    locked: list[TimelineClip],
) -> list[TimelineClip]:
    video = list(locked)
    available = _available_source(block, film, used[film.id]) if film else iter(())
    source_start = source_end = 0
    for start, end in _unlocked_spans(timeline, locked):
        cursor = start
        if film is not None:
            source_rate = film.frame_rate
            goal_seconds = Fraction(end - start) / rate
            # Normal-speed mixed-rate playback: choose the nearest native duration
            # that still rounds inside the slot on the timeline.
            max_native = ceil((Fraction(end - start) + Fraction(1, 2)) * source_rate / rate) - 1
            goal_native = min(seconds_to_frame(goal_seconds, source_rate), max_native)
            consumed = 0
            while cursor < end and consumed < goal_native:
                if source_start == source_end:
                    source_start, source_end = next(available, (0, 0))
                    if source_start == source_end:
                        break
                length = min(source_end - source_start, goal_native - consumed)
                boundary = start + seconds_to_frame(Fraction(consumed + length) / source_rate, rate)
                if boundary == cursor:
                    # A zero-frame excerpt cannot appear on V1. Leave it unused.
                    source_start = source_end
                    continue
                trimmed_end = source_start + length
                video.append(
                    TimelineClip(
                        version_id=block.version_id,
                        block_id=block.id,
                        track="V1",
                        timeline=FrameInterval(cursor, boundary),
                        media_id=film.id,
                        source=SourceInterval(
                            _source_us(source_start, source_rate),
                            _source_us(trimmed_end, source_rate),
                        ),
                        id=_id(block.version_id, block.id, "V1", cursor - timeline.start_frame),
                    )
                )
                used[film.id].reserve(source_start, trimmed_end)
                source_start = trimmed_end
                consumed += length
                cursor = boundary
        if cursor < end:
            video.append(
                TimelineClip(
                    version_id=block.version_id,
                    block_id=block.id,
                    track="V1",
                    timeline=FrameInterval(cursor, end),
                    id=_id(block.version_id, block.id, "V1", cursor - timeline.start_frame),
                )
            )
    return sorted(video, key=lambda clip: clip.timeline.start_frame)


def _audio_stream(media: MediaAsset) -> int | None:
    if media.selected_audio_track is not None:
        return media.selected_audio_track
    return next((track.index for track in media.tracks if track.kind == "audio"), None)


def _locked_audio_ids(previous: list[TimelineClip]) -> dict[str, str]:
    """Match stored V1/A2 pairs before locks are moved with their narration."""
    audio = {
        (clip.block_id, clip.timeline, clip.media_id, clip.source): clip.id
        for clip in previous
        if clip.track == "A2" and clip.source is not None
    }
    pairs = {}
    for clip in previous:
        if clip.track == "V1" and clip.locked:
            audio_id = audio.get((clip.block_id, clip.timeline, clip.media_id, clip.source))
            if audio_id is not None:
                pairs[clip.id] = audio_id
    return pairs


def assemble(store: ProjectStore, version_id: str) -> AssemblyResult:
    """Build V1, A1 and A2 from store records without saving the draft or inspecting files."""
    version = store.get_version(version_id)
    blocks = store.list_blocks(version_id)
    if not blocks:
        raise AssemblyError("Нет абзацев для монтажа. Добавьте сценарий и выберите дубли.")

    selected = {take.block_id: take for take in store.list_takes(version_id) if take.selected}
    narration = {}
    elapsed = Fraction(0)
    start = 0
    for block in blocks:
        take = selected.get(block.id)
        if take is None or take.sample_count <= 0:
            raise AssemblyError(f"{_label(block)}: нет озвучки. Запишите и выберите дубль.")
        elapsed += Fraction(take.sample_count, take.sample_rate)
        end = seconds_to_frame(elapsed, version.frame_rate)
        if end == start:
            raise AssemblyError(
                f"{_label(block)}: выбранный дубль короче одного кадра на шкале монтажа. "
                "Выберите более длинный дубль."
            )
        narration[block.id] = TimelineClip(
            id=_id(version_id, block.id, "A1"),
            version_id=version_id,
            block_id=block.id,
            track="A1",
            timeline=FrameInterval(start, end),
            take_id=take.id,
            source_samples=SampleInterval(0, take.sample_count),
        )
        start = end

    previous = store.list_clips(version_id)
    film = store.get_media()
    assets = {film.id: film} if film else {}
    for clip in previous:
        if (
            clip.track == "V1"
            and clip.locked
            and clip.media_id is not None
            and clip.media_id not in assets
        ):
            try:
                media = store.get_media(clip.media_id)
            except KeyError:
                media = None
            if media is None:
                raise AssemblyError(
                    f"Закреплённый план {clip.id}: источник не найден. "
                    "Восстановите источник или открепите план."
                )
            assets[media.id] = media
    used = {media_id: _UsedFrames() for media_id in assets}
    streams = {media_id: _audio_stream(media) for media_id, media in assets.items()}
    locked = _load_locks(previous, narration, assets, used, version.frame_rate)
    locked_audio_ids = _locked_audio_ids(previous)
    occupied_ids = {clip.id for block_locks in locked.values() for clip in block_locks}
    occupied_ids.update(locked_audio_ids.values())
    occupied_ids.update(clip.id for clip in store.list_clips(version_id, archived=True))

    clips = []
    warnings = []
    paths = {}
    for block in blocks:
        voice = narration[block.id]
        take = selected[block.id]
        paths[take.processed_path or take.original_path] = None
        clips.append(replace(voice, id=_claim_id(voice.id, occupied_ids)))
        if film is not None:
            for interval in block.source_intervals:
                if interval.end_us > film.duration_us:
                    warnings.append(
                        f"{_label(block)}: интервал {interval.start_us}–{interval.end_us} мкс "
                        "выходит за конец фильма и ограничен его длительностью."
                    )
        video = _assemble_video(
            block, voice.timeline, version.frame_rate, film, used, locked.get(block.id, [])
        )
        for clip in video:
            if not clip.locked:
                clip = replace(clip, id=_claim_id(clip.id, occupied_ids))
            clips.append(clip)
            if clip.media_id is None:
                action = "Подключите фильм." if film is None else "Выберите кадры вручную."
                warnings.append(
                    f"{_label(block)}: пробел V1 на кадрах "
                    f"[{clip.timeline.start_frame}, {clip.timeline.end_frame}). {action}"
                )
                continue
            media = assets[clip.media_id]
            if media.variable_frame_rate:
                raise AssemblyError(
                    f"Источник «{media.path}» имеет переменную частоту кадров. "
                    "Подготовьте монтажную копию с постоянной частотой кадров."
                )
            paths[media.path] = None
            if streams[media.id] is not None:
                audio_id = locked_audio_ids.get(clip.id)
                if audio_id is None:
                    audio_id = _claim_id(_id(version_id, clip.id, "A2"), occupied_ids)
                clips.append(replace(clip, id=audio_id, track="A2"))

    ordered = tuple(sorted(clips, key=lambda clip: (clip.timeline.start_frame, clip.track)))
    settings = {
        "title": version.title,
        "project_title": store.project.title,
        "duration_frames": start,
        "rules_version": _RULES_VERSION,
        "audio_streams": {
            media_id: stream for media_id, stream in streams.items() if stream is not None
        },
    }
    return AssemblyResult(
        snapshot=ExportSnapshot(
            id=_id(version_id, version.frame_rate, ordered, tuple(paths), settings, warnings),
            version_id=version_id,
            frame_rate=version.frame_rate,
            clips=ordered,
            paths=tuple(paths),
            settings=settings,
        ),
        warnings=tuple(warnings),
    )
