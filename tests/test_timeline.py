from dataclasses import replace
from fractions import Fraction
from pathlib import Path

import pytest

from movierecap.contracts import (
    FrameInterval,
    MediaAsset,
    MediaTrack,
    SampleInterval,
    ScriptBlock,
    SourceInterval,
    Take,
    microseconds_to_frame,
)
from movierecap.project import ProjectStore
from movierecap.timeline import AssemblyError, assemble


@pytest.fixture
def store(tmp_path):
    with ProjectStore.create(tmp_path, "Фильм") as project:
        yield project


def _film(store, *, rate=Fraction(24), duration=12_000_000, audio=None, tracks=()):
    asset = MediaAsset(
        path=Path("film.mkv"),
        fingerprint="sample",
        frame_rate=rate,
        duration_us=duration,
        start_us=10_000_000,
        selected_audio_track=audio,
        tracks=(MediaTrack(index=0, kind="video"), *tracks),
    )
    store.set_media(asset)
    return asset


def _block(store, version, order, *ranges):
    block = ScriptBlock(
        version_id=version.id,
        order=order,
        text=f"Абзац {order + 1}",
        source_intervals=tuple(SourceInterval(*source) for source in ranges),
    )
    store.save_block(block)
    return block


def _take(store, block, *, samples=48_000, rate=48_000, selected=True, number=1):
    take = Take(
        version_id=block.version_id,
        block_id=block.id,
        original_path=Path(f"take-{block.order}-{number}.wav"),
        number=number,
        sample_count=samples,
        sample_rate=rate,
        selected=selected,
    )
    store.save_take(take)
    return take


def _track(result, track):
    return [clip for clip in result.snapshot.clips if clip.track == track]


def test_fractional_rate_uses_cumulative_narration_and_native_source_frames(store):
    film = _film(
        store,
        rate=Fraction(25),
        duration=100_000_000,
        audio=6,
        tracks=(MediaTrack(index=3, kind="audio"), MediaTrack(index=6, kind="audio")),
    )
    version = store.create_version("Монтаж", frame_rate=Fraction(24_000, 1_001))
    for order in reversed(range(25)):
        block = _block(store, version, order, (order * 2_000_000 + 1, (order * 2 + 2) * 1_000_000))
        rate = 44_100 if order % 2 else 48_000
        _take(store, block, rate=rate, samples=rate)

    outcome = assemble(store, version.id)
    assert outcome == assemble(store, version.id)
    assert store.list_clips(version.id) == []
    assert store.list_exports(version.id) == []
    assert outcome.warnings == ()
    assert outcome.snapshot.frame_rate == Fraction(24_000, 1_001)
    assert outcome.snapshot.settings["duration_frames"] == 599
    assert outcome.snapshot.settings["audio_streams"] == {film.id: 6}
    video = _track(outcome, "V1")
    voice = _track(outcome, "A1")
    audio = _track(outcome, "A2")
    assert len(voice) == len(video) == len(audio) == 25
    assert {clip.timeline.end_frame - clip.timeline.start_frame for clip in voice} == {23, 24}
    assert [clip.source_samples for clip in voice] == [
        SampleInterval(0, 44_100 if order % 2 else 48_000) for order in range(25)
    ]
    assert video[0].source == SourceInterval(40_000, 1_040_000)
    for order, (v, a, speech) in enumerate(zip(video, audio, voice, strict=True)):
        assert v.timeline == a.timeline == speech.timeline
        assert v.block_id == a.block_id == speech.block_id
        assert v.source == a.source
        assert v.source.start_us == order * 2_000_000 + 40_000
        assert v.source.end_us % 40_000 == 0


def test_clamped_short_footage_does_not_repeat_and_gaps_have_no_references(store):
    film = _film(
        store,
        rate=Fraction(24_000, 1_001),
        duration=1_001_000,
        tracks=(MediaTrack(index=2, kind="audio"),),
    )
    version = store.create_version("Монтаж", frame_rate=film.frame_rate)
    first = _block(store, version, 0, (500_500, 3_000_000), (0, 750_750))
    second = _block(store, version, 1, (0, 2_000_000))
    third = _block(store, version, 2)
    for block, samples in [(first, 60_060), (second, 48_048), (third, 24_024)]:
        _take(store, block, samples=samples)

    result = assemble(store, version.id)
    video = _track(result, "V1")
    assert [clip.timeline for clip in video] == [
        FrameInterval(0, 12),
        FrameInterval(12, 24),
        FrameInterval(24, 30),
        FrameInterval(30, 54),
        FrameInterval(54, 66),
    ]
    assert [clip.source for clip in video[:2]] == [
        SourceInterval(500_500, film.duration_us),
        SourceInterval(0, 500_500),
    ]
    for gap in video[2:]:
        assert gap.media_id is gap.source is gap.take_id is gap.source_samples is None
    assert len(_track(result, "A2")) == 2
    assert result.snapshot.settings["audio_streams"] == {film.id: 2}
    assert sum("пробел" in warning for warning in result.warnings) == 3
    assert any("конец фильма" in warning for warning in result.warnings)


def test_native_frame_boundaries_round_trip_without_adding_a_partial_frame(store):
    film = _film(store, rate=Fraction(24_000, 1_001), duration=125_124)
    version = store.create_version("Монтаж", frame_rate=film.frame_rate)
    block = _block(store, version, 0, (41_708, 999_999))
    _take(store, block, samples=6_006)

    result = assemble(store, version.id)
    video, gap = _track(result, "V1")
    assert video.source == SourceInterval(41_708, 83_417)
    assert microseconds_to_frame(video.source.start_us, film.frame_rate) == 1
    assert microseconds_to_frame(video.source.end_us, film.frame_rate) == 2
    assert gap.timeline == FrameInterval(1, 3)
    assert not _track(result, "A2")


def test_native_excerpts_conform_using_cumulative_duration_without_freeze_frames(store):
    _film(store)
    version = store.create_version("Монтаж", frame_rate=Fraction(60))
    block = _block(store, version, 0, (0, 41_667), (83_333, 125_000))
    _take(store, block, samples=4_800)

    initial = assemble(store, version.id)
    video = _track(initial, "V1")
    assert [clip.timeline for clip in video] == [
        FrameInterval(0, 3),
        FrameInterval(3, 5),
        FrameInterval(5, 6),
    ]
    assert [clip.source for clip in video] == [
        SourceInterval(0, 41_667),
        SourceInterval(83_333, 125_000),
        None,
    ]
    # One 24 fps source frame lasts 2.5 frames at 60 fps. The second excerpt
    # received two frames after cumulative rounding, which is valid for a lock.
    locked = replace(video[1], locked=True)
    for clip in initial.snapshot.clips:
        store.save_clip(locked if clip.id == locked.id else clip)
    assert _track(assemble(store, version.id), "V1") == [video[0], locked, video[2]]


def test_forward_adjacent_author_ranges_keep_a_frame_straddling_the_boundary(store):
    _film(store)
    version = store.create_version("Монтаж")
    block = _block(store, version, 0, (0, 510_000), (510_000, 1_000_000))
    _take(store, block)
    later = _block(store, version, 1, (1_500_000, 2_000_000), (1_000_000, 1_500_000))
    _take(store, later)

    outcome = assemble(store, version.id)
    video = _track(outcome, "V1")
    assert [(clip.timeline, clip.source) for clip in video] == [
        (FrameInterval(0, 24), SourceInterval(0, 1_000_000)),
        (FrameInterval(24, 36), SourceInterval(1_500_000, 2_000_000)),
        (FrameInterval(36, 48), SourceInterval(1_000_000, 1_500_000)),
    ]
    assert not outcome.warnings


def test_rebuild_reserves_later_lock_and_preserves_its_block_relative_placement(store):
    film = _film(store, tracks=(MediaTrack(index=2, kind="audio"),))
    version = store.create_version("Монтаж")
    first = _block(store, version, 0, (1_500_000, 2_000_000), (0, 1_500_000))
    second = _block(store, version, 1, (1_500_000, 4_000_000))
    third = _block(store, version, 2, (4_000_000, 6_000_000))
    for block in (first, second, third):
        _take(store, block)
    initial = assemble(store, version.id)
    for clip in initial.snapshot.clips:
        store.save_clip(clip)
    previous_video = next(clip for clip in _track(initial, "V1") if clip.block_id == second.id)
    lock = replace(
        previous_video,
        locked=True,
        timeline=FrameInterval(30, 42),
        source=SourceInterval(1_500_000, 2_000_000),
    )
    store.save_clip(lock)
    saved = store.list_clips(version.id)
    _take(store, first, samples=72_000, number=2)

    rebuilt = assemble(store, version.id)
    voice = _track(rebuilt, "A1")
    assert [clip.timeline for clip in voice] == [
        FrameInterval(0, 36),
        FrameInterval(36, 60),
        FrameInterval(60, 84),
    ]
    video = _track(rebuilt, "V1")
    assert video[0].source == SourceInterval(0, 1_500_000)
    assert video[0].timeline == FrameInterval(0, 36)
    assert next(clip for clip in video if clip.locked) == replace(
        lock, timeline=FrameInterval(42, 54)
    )
    synced = next(clip for clip in _track(rebuilt, "A2") if clip.timeline == FrameInterval(42, 54))
    assert synced.media_id == film.id and synced.source == lock.source
    # Moving the old first V1 of the block leaves its old position available for
    # another generated V1/A2 pair. Those entries must get different IDs.
    replacement = next(clip for clip in video if clip.timeline == FrameInterval(36, 42))
    assert replacement.id != lock.id
    assert len({clip.id for clip in rebuilt.snapshot.clips}) == len(rebuilt.snapshot.clips)
    assert rebuilt == assemble(store, version.id)
    assert store.list_clips(version.id) == saved

    _take(store, second, samples=24_000, number=2)
    with pytest.raises(AssemblyError, match=rf"{lock.id}.*за границы новой озвучки"):
        assemble(store, version.id)
    assert store.list_clips(version.id) == saved


def test_locked_source_duration_must_match_placement_at_normal_speed(store):
    _film(store)
    version = store.create_version("Монтаж")
    block = _block(store, version, 0, (0, 1_000_000))
    _take(store, block)
    initial = assemble(store, version.id)
    (voice,) = _track(initial, "A1")
    (video,) = _track(initial, "V1")
    store.save_clip(voice)
    store.save_clip(replace(video, locked=True, source=SourceInterval(0, 500_000)))
    saved = store.list_clips(version.id)

    with pytest.raises(AssemblyError, match=rf"{video.id}.*длительность плана не совпадает"):
        assemble(store, version.id)
    assert store.list_clips(version.id) == saved


def test_conflicting_locked_placements_block_rebuild(store):
    _film(store)
    version = store.create_version("Монтаж")
    block = _block(store, version, 0, (0, 1_000_000))
    _take(store, block)
    initial = assemble(store, version.id)
    (voice,) = _track(initial, "A1")
    (video,) = _track(initial, "V1")
    store.save_clip(voice)
    store.save_clip(replace(video, locked=True))
    store.save_clip(replace(video, id="second-lock", locked=True, timeline=FrameInterval(12, 24)))
    saved = store.list_clips(version.id)
    with pytest.raises(AssemblyError, match=rf"second-lock.*перекрывает.*{video.id}"):
        assemble(store, version.id)
    assert store.list_clips(version.id) == saved


@pytest.mark.parametrize(("selected", "samples"), [(False, 48_000), (True, 0)])
def test_missing_narration_is_blocking(store, selected, samples):
    version = store.create_version("Монтаж")
    first = _block(store, version, 0)
    second = _block(store, version, 1)
    _take(store, first)
    _take(store, second, selected=selected, samples=samples)
    with pytest.raises(AssemblyError, match=rf"{second.id}.*нет озвучки.*выберите дубль"):
        assemble(store, version.id)
    assert store.list_clips(version.id) == []


def test_without_a_linked_film_v1_is_a_gap_under_the_full_take(store):
    version = store.create_version("Монтаж")
    block = _block(store, version, 0)
    take = _take(store, block)
    result = assemble(store, version.id)
    (voice,) = _track(result, "A1")
    (gap,) = _track(result, "V1")
    assert voice.take_id == take.id
    assert voice.timeline == gap.timeline == FrameInterval(0, 24)
    assert gap.media_id is gap.source is None
    assert len(result.warnings) == 1 and "Подключите фильм" in result.warnings[0]
