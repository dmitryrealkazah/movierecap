"""Export the selected takes and a sample-exact narration reference."""

import wave
from collections.abc import Callable
from fractions import Fraction
from pathlib import Path

from movierecap.contracts import FrameInterval, Take, TimelineClip, seconds_to_frame
from movierecap.media._ffmpeg import MediaError, local_file
from movierecap.project import ProjectStore
from movierecap.takes import playback_path

from ..control import check_cancelled
from ..inputs import ExportInputs
from ._media import SAMPLE_RATE, ffmpeg, file_input, wav_samples
from .xml import ResolveAsset


def _normalized_sample(sample: int, rate: int) -> int:
    return seconds_to_frame(Fraction(sample, rate), Fraction(SAMPLE_RATE))


def render_take(
    store: ProjectStore | ExportInputs,
    take: Take,
    clip: TimelineClip,
    path: Path,
    rate: Fraction,
    reference: wave.Wave_write,
    *,
    cancel: Callable[[], bool] | None = None,
) -> tuple[ResolveAsset, FrameInterval]:
    source = local_file(playback_path(store, take))
    if wav_samples(source) != take.sample_count:
        raise MediaError(f"Число сэмплов в записи изменилось: «{source}».")
    samples = _normalized_sample(take.sample_count, take.sample_rate)
    if samples <= 0:
        raise ValueError(f"Недостаточно сэмплов в записи: «{source}».")
    ffmpeg(
        *file_input(source),
        "-map",
        "0:a:0",
        "-map_metadata",
        "-1",
        "-af",
        f"aresample={SAMPLE_RATE},apad=whole_len={samples},atrim=end_sample={samples}",
        "-ac",
        "1",
        "-ar",
        str(SAMPLE_RATE),
        "-c:a",
        "pcm_s16le",
        str(path),
        cancel=cancel,
    )
    interval = clip.source_samples
    assert interval is not None
    with wave.open(str(path), "rb") as wav:
        if wav.getnframes() != samples:
            raise MediaError(f"Не удалось сохранить все сэмплы записи: «{source}».")
        start = _normalized_sample(interval.start_sample, take.sample_rate)
        remaining = _normalized_sample(interval.end_sample, take.sample_rate) - start
        wav.setpos(start)
        while remaining:
            check_cancelled(cancel)
            count = min(remaining, 65_536)
            reference.writeframesraw(wav.readframes(count))
            remaining -= count

    start_frame = seconds_to_frame(Fraction(interval.start_sample, take.sample_rate), rate)
    # Assembly rounds cumulative timeline boundaries. A clip's integer frame
    # span can differ from its own rounded sample duration by one frame, so use
    # the assembly span for the xmeml edit. The files retain all original audio.
    end_frame = start_frame + clip.timeline.end_frame - clip.timeline.start_frame
    duration = Fraction(take.sample_count, take.sample_rate) * rate
    duration_frames = max(-(-duration.numerator // duration.denominator), end_frame)
    asset = ResolveAsset(path, rate, duration_frames, "audio")
    return asset, FrameInterval(start_frame, end_frame)
