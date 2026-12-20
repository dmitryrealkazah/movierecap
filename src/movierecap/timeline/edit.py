"""Manual V1 edits and reversible changes to a stored timeline."""

from dataclasses import dataclass, replace
from fractions import Fraction
from math import ceil, floor

from movierecap.contracts import (
    FrameInterval,
    MediaAsset,
    SourceInterval,
    TimelineClip,
    microseconds_to_frame,
    seconds_to_frame,
)
from movierecap.project import ProjectStore

from . import _audio_stream, _claim_id, _id, _source_us

__all__ = ["TimelineChange", "apply_change", "edit_clip"]


@dataclass(frozen=True, slots=True)
class TimelineChange:
    version_id: str
    before: tuple[TimelineClip, ...]
    after: tuple[TimelineClip, ...]


def _edit_source(
    media: MediaAsset,
    original: SourceInterval | None,
    source_start_us: int | None,
    trim_start_frames: int,
    trim_end_frames: int,
    output_length: int,
    output_rate: Fraction,
) -> SourceInterval:
    if media.variable_frame_rate:
        raise ValueError("Для монтажа нужен источник с постоянной частотой кадров.")
    native_rate = media.frame_rate
    preferred_length = max(1, seconds_to_frame(Fraction(output_length) / output_rate, native_rate))
    if original is not None:
        old_start = microseconds_to_frame(original.start_us, native_rate)
        old_end = microseconds_to_frame(original.end_us, native_rate)
        available_length = old_end - old_start
        if source_start_us is None:
            preferred_length = min(available_length, preferred_length)
        elif not (trim_start_frames or trim_end_frames):
            # Preserve the exact number of native frames of an untrimmed replacement.
            preferred_length = available_length

    duration = preferred_length * output_rate / native_rate
    if preferred_length <= 0 or not floor(duration) <= output_length <= ceil(duration):
        raise ValueError("Длительность плана не поддерживается частотой кадров источника.")

    if source_start_us is not None:
        if not 0 <= source_start_us < media.duration_us:
            raise ValueError("Начало источника выходит за границы фильма.")
        start = microseconds_to_frame(source_start_us, native_rate)
    else:
        assert original is not None
        left_trim = seconds_to_frame(Fraction(trim_start_frames) / output_rate, native_rate)
        if trim_end_frames == 0:
            start = old_end - preferred_length
        else:
            start = min(old_start + left_trim, old_end - preferred_length)

    start_us = _source_us(start, native_rate)
    end_us = _source_us(start + preferred_length, native_rate)
    if end_us > media.duration_us or end_us <= start_us:
        raise ValueError("Интервал источника выходит за границы фильма.")
    return SourceInterval(start_us, end_us)


def edit_clip(
    store: ProjectStore,
    version_id: str,
    clip_id: str,
    *,
    source_start_us: int | None = None,
    trim_start_frames: int = 0,
    trim_end_frames: int = 0,
    locked: bool | None = None,
    commit: bool = True,
) -> TimelineChange:
    """Edit a V1 slot and its linked A2, leaving adjacent slots and narration in place.

    An explicit source start anchors the first retained frame after trimming.
    With ``commit=False`` the returned draft is ready for preview or later application.
    """
    version = store.get_version(version_id)
    before = tuple(store.list_clips(version_id))
    clip = next((clip for clip in before if clip.id == clip_id), None)
    if clip is None:
        raise KeyError(clip_id)
    if clip.track != "V1" or clip.take_id is not None:
        raise ValueError("Ручное редактирование доступно для планов и пробелов на V1.")
    if source_start_us is not None and type(source_start_us) is not int:
        raise TypeError("Начало источника должно быть целым числом микросекунд.")
    if any(type(frames) is not int for frames in (trim_start_frames, trim_end_frames)):
        raise TypeError("Подрезка должна задаваться целым числом кадров.")
    if trim_start_frames < 0 or trim_end_frames < 0:
        raise ValueError("Подрезка не может быть отрицательной.")
    if locked is not None and type(locked) is not bool:
        raise TypeError("Закрепление должно принимать значение true или false.")

    slot = clip.timeline
    start = slot.start_frame + trim_start_frames
    end = slot.end_frame - trim_end_frames
    if start >= end:
        raise ValueError("После подрезки в плане должен остаться хотя бы один кадр.")
    timeline = FrameInterval(start, end)
    source_edit = source_start_us is not None or timeline != slot
    if not source_edit and locked is None:
        return TimelineChange(version_id, before, before)

    # C01 generates A2 only where V1 carries source audio. The absence of
    # an A2 clip under a gap is silence, so no placeholder audio is needed.
    paired_audio = None
    for candidate in before:
        if (
            candidate.track != "A2"
            or candidate.timeline.end_frame <= slot.start_frame
            or candidate.timeline.start_frame >= slot.end_frame
        ):
            continue
        if (
            paired_audio is not None
            or candidate.block_id != clip.block_id
            or candidate.timeline != slot
            or candidate.media_id != clip.media_id
            or candidate.source != clip.source
        ):
            raise ValueError("На A2 есть перекрывающийся клип без связи с выбранным планом.")
        paired_audio = candidate

    edited = replace(clip, timeline=timeline, locked=True if locked is None else locked)
    has_audio = paired_audio is not None
    if source_edit:
        media = None
        if clip.media_id is not None or source_start_us is not None:
            media = store.get_media(clip.media_id)
        if source_start_us is not None and media is None:
            raise ValueError("Подключите фильм, чтобы выбрать источник для пробела.")
        has_audio = media is not None and _audio_stream(media) is not None
        if media is not None:
            source = _edit_source(
                media,
                clip.source,
                source_start_us,
                trim_start_frames,
                trim_end_frames,
                end - start,
                version.frame_rate,
            )
            edited = replace(edited, media_id=media.id, source=source)

    removed_ids = {clip.id}
    if paired_audio is not None:
        removed_ids.add(paired_audio.id)
    revised = [previous for previous in before if previous.id not in removed_ids]
    revised.append(edited)
    occupied = {previous.id for previous in before}
    occupied.update(previous.id for previous in store.list_clips(version_id, archived=True))

    if has_audio:
        audio_id = (
            paired_audio.id
            if paired_audio is not None
            else _claim_id(_id(version_id, clip.id, "A2"), occupied)
        )
        revised.append(replace(edited, id=audio_id, track="A2"))

    for left, right in ((slot.start_frame, start), (end, slot.end_frame)):
        if left < right:
            revised.append(
                TimelineClip(
                    id=_claim_id(_id(version_id, clip.id, "trim gap", left, right), occupied),
                    version_id=version_id,
                    block_id=clip.block_id,
                    track="V1",
                    timeline=FrameInterval(left, right),
                    locked=edited.locked,
                )
            )

    after = tuple(
        sorted(revised, key=lambda item: (item.timeline.start_frame, item.track, item.id))
    )
    change = TimelineChange(version_id, before, after)
    if commit:
        apply_change(store, change, undo=False)
    return change


def apply_change(store: ProjectStore, change: TimelineChange, *, undo: bool) -> None:
    """Restore or reapply a change atomically, rejecting a stale timeline."""
    expected, revised = (change.after, change.before) if undo else (change.before, change.after)
    store.exchange_timeline(change.version_id, expected, revised)
