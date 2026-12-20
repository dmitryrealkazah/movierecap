"""Place source samples at rounded, absolute timeline boundaries."""

from collections.abc import Callable
from fractions import Fraction
from pathlib import Path

from movierecap.contracts import FrameInterval, Take, TimelineClip
from movierecap.export.inputs import ExportInputs
from movierecap.export.resolve._media import SAMPLE_RATE, Movie, file_input, frame_samples
from movierecap.export.resolve._voice import _normalized_sample
from movierecap.media._ffmpeg import MediaError, local_file, probe
from movierecap.project import ProjectStore
from movierecap.takes import playback_path

from ._process import RenderProcess

FILM_GAIN_DB = -12


def _pcm_output(channels: int, path: Path) -> tuple[str, ...]:
    return "-ar", str(SAMPLE_RATE), "-ac", str(channels), "-f", "s16le", str(path)


def render_narration(
    process: RenderProcess,
    store: ProjectStore | ExportInputs,
    take: Take | None,
    clip: TimelineClip,
    skip: int,
    samples: int,
    path: Path,
) -> None:
    source = clip.source_samples
    if take is None or take.block_id != clip.block_id or source is None:
        raise ValueError(f"Не найден диапазон записи диктора для клипа {clip.id}.")
    if source.end_sample > take.sample_count:
        raise ValueError(f"Монтажный диапазон за пределами записи: {clip.id}.")
    audio = local_file(playback_path(store, take))
    (stream,) = probe(audio, "-select_streams", "a:0", "-show_streams")["streams"]
    sample_rate = int(stream["sample_rate"])
    sample_count = int(Fraction(stream["time_base"]) * int(stream["duration_ts"]) * sample_rate)
    if (sample_rate, sample_count) != (take.sample_rate, take.sample_count):
        raise MediaError(f"Временная шкала записи изменилась: «{audio}».")
    start = _normalized_sample(source.start_sample, take.sample_rate) + skip
    end = min(start + samples, _normalized_sample(source.end_sample, take.sample_rate))
    if start < end:
        process.ffmpeg(
            *file_input(audio),
            "-map",
            "0:a:0",
            "-af",
            f"aresample={SAMPLE_RATE},atrim=start_sample={start}:end_sample={end}",
            *_pcm_output(1, path),
        )


def render_film_audio(
    process: RenderProcess,
    movie: Movie,
    source: FrameInterval,
    skip: int,
    samples: int,
    path: Path,
) -> None:
    assert movie.audio is not None
    source_start = frame_samples(source.start_frame, movie.rate)
    offset = round(movie.start * SAMPLE_RATE)
    start = offset + source_start + skip
    end = min(start + samples, offset + frame_samples(source.end_frame, movie.rate))
    if start >= end:
        return
    seek_frame = source.start_frame + int(Fraction(skip, SAMPLE_RATE) * movie.rate)
    layout = (
        "pan=stereo|c0=c0|c1=c0"
        if int(movie.audio["channels"]) == 1
        else "aformat=channel_layouts=stereo:sample_fmts=fltp"
    )
    process.ffmpeg(
        *movie.input_at(seek_frame),
        "-map",
        f"0:{movie.audio['index']}",
        "-af",
        f"asettb=1/{SAMPLE_RATE},atrim=end_pts={end},asetpts=PTS-({start}),"
        f"aresample={SAMPLE_RATE}:async=1:first_pts=0,{layout},volume={FILM_GAIN_DB}dB,"
        f"atrim=end_sample={end - start}",
        *_pcm_output(2, path),
    )


def assemble_track(
    process: RenderProcess,
    clips: list[tuple[TimelineClip, FrameInterval]],
    interval: FrameInterval,
    rate: Fraction,
    channels: int,
    path: Path,
    render_cut: Callable[[TimelineClip, int, int, Path], None],
) -> None:
    size = channels * 2
    origin = frame_samples(interval.start_frame, rate)
    duration = frame_samples(interval.end_frame - interval.start_frame, rate)
    cut = path.with_suffix(".cut")
    silence = bytes(65_536)
    with path.open("wb") as track:

        def fill(position: int) -> None:
            while track.tell() < position:
                process.check()
                track.write(silence[: min(len(silence), position - track.tell())])

        for clip, overlap in clips:
            process.check()
            start = frame_samples(overlap.start_frame, rate)
            end = min(frame_samples(overlap.end_frame, rate), origin + duration)
            position, samples = start - origin, end - start
            if samples <= 0:
                continue
            skip = start - frame_samples(clip.timeline.start_frame, rate)
            fill(position * size)
            render_cut(clip, skip, samples, cut)
            if cut.is_file():
                with cut.open("rb") as audio:
                    while track.tell() < (position + samples) * size:
                        process.check()
                        data = audio.read(min(65_536, (position + samples) * size - track.tell()))
                        if not data:
                            break
                        track.write(data)
                cut.unlink()
        # If local and absolute rounding disagree, only the end of the local
        # render changes by one sample; all internal cut positions stay fixed.
        fill(duration * size)


def pcm_input(channels: int, path: Path) -> tuple[str, ...]:
    return "-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", str(channels), *file_input(path)
