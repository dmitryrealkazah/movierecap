from fractions import Fraction
from itertools import pairwise

import pytest

from movierecap.contracts import (
    FrameInterval,
    SampleInterval,
    ShotCandidate,
    SourceInterval,
    TimelineClip,
    microseconds_to_frame,
    samples_to_frame,
    seconds_to_frame,
)


@pytest.mark.parametrize("interval", [SourceInterval, FrameInterval, SampleInterval])
def test_time_intervals_use_integer_half_open_boundaries(interval):
    assert interval(0, 1) != interval(1, 2)
    with pytest.raises(ValueError):
        interval(1, 1)
    with pytest.raises(ValueError):
        interval(-1, 1)
    with pytest.raises(TypeError):
        interval(0, 1.5)


def test_fractional_frame_rate_uses_cumulative_boundaries_without_drift():
    fps = Fraction(24_000, 1_001)
    boundaries = [samples_to_frame(48_000 * seconds, 48_000, fps) for seconds in range(101)]
    clip_lengths = [end - start for start, end in pairwise(boundaries)]

    assert set(clip_lengths) == {23, 24}
    assert sum(clip_lengths) == boundaries[-1] == 2398
    assert 100 * samples_to_frame(48_000, 48_000, fps) == 2400
    assert microseconds_to_frame(1_001_000, fps) == 24
    assert samples_to_frame(1001, 48_000, fps) == 1  # Exactly half a frame.
    assert samples_to_frame(1000, 48_000, fps) == 0
    assert seconds_to_frame(Fraction(1001, 48_000), fps) == 1


def test_example_candidates_for_two_story_beats():
    # The first beat can use either shot; only shot B works for the second.
    shot_a = SourceInterval(0, 2_000_000)
    shot_b = SourceInterval(2_000_000, 4_000_000)
    first_a = ShotCandidate(
        beat_id="first", shot_id="A", source=shot_a, score=0.8, reasons_for=("Подходящее место",)
    )
    first_b = ShotCandidate(
        beat_id="first", shot_id="B", source=shot_b, score=0.9, reasons_for=("Прямое совпадение",)
    )
    second_b = ShotCandidate(
        beat_id="second", shot_id="B", source=shot_b, score=0.95, reasons_for=("Ключевое действие",)
    )
    candidates = {"first": (first_b, first_a), "second": (second_b,)}
    assert candidates["first"][1].available_duration_us == 2_000_000
    assert candidates["second"][0].shot_id == candidates["first"][0].shot_id


@pytest.mark.parametrize(
    "source_fields",
    [
        {"media_id": "film"},
        {"source": SourceInterval(0, 1)},
        {"take_id": "take"},
        {"source_samples": SampleInterval(0, 1)},
        {
            "media_id": "film",
            "source": SourceInterval(0, 1),
            "take_id": "take",
            "source_samples": SampleInterval(0, 1),
        },
        {"locked": 2},
    ],
)
def test_clip_rejects_invalid_source_combinations_before_it_can_enter_a_snapshot(source_fields):
    with pytest.raises(ValueError):
        TimelineClip(
            version_id="version",
            block_id="block",
            track="V1",
            timeline=FrameInterval(0, 1),
            **source_fields,
        )


def test_clip_can_describe_a_gap_without_media_or_take():
    gap = TimelineClip(
        version_id="version", block_id="block", track="V1", timeline=FrameInterval(0, 1)
    )
    assert gap.media_id is gap.source is gap.take_id is gap.source_samples is None
