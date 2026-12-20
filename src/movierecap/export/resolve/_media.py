"""Render Resolve-compatible media on the original picture's time base."""

import os
import re
import subprocess
import wave
from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from movierecap.contracts import FrameInterval, MediaAsset, seconds_to_frame
from movierecap.media._ffmpeg import MediaError, local_file, probe, seconds
from movierecap.media._movie import _file_stamp, _metadata, _Video, _video_info, probe_movie

from ..control import run_ffmpeg
from .xml import ResolveAsset

SAMPLE_RATE = 48_000
TIMEOUT = 7200


def frame_samples(frame: int, rate: Fraction) -> int:
    return seconds_to_frame(Fraction(frame) / rate, Fraction(SAMPLE_RATE))


def ffmpeg(*args: str, timeout: float = TIMEOUT, cancel: Callable[[], bool] | None = None) -> None:
    command = ["ffmpeg", "-hide_banner", "-v", "error", "-nostdin", "-xerror", "-n", *args]
    try:
        run_ffmpeg(command, cancel=cancel, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise MediaError(f"FFmpeg не завершился за {timeout:g} с.") from exc
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode("utf-8", errors="replace").strip()
        raise MediaError(f"FFmpeg: {detail or f'код выхода {exc.returncode}'}") from exc
    except OSError as exc:
        raise MediaError(f"Не удалось запустить FFmpeg. Проверьте PATH: {exc}") from exc


def file_input(path: Path) -> tuple[str, ...]:
    return ("-protocol_whitelist", "file", "-i", str(path))


@dataclass(frozen=True, slots=True)
class Movie:
    path: Path
    video: _Video
    audio: dict[str, Any] | None
    rate: Fraction
    frames: int
    timecode_frame: int | None

    @property
    def start(self) -> Fraction:
        return self.video.start_pts * self.video.time_base

    def input_at(self, start_frame: int) -> tuple[str, ...]:
        # Seek to an earlier keyframe without rewriting the streams' original
        # PTS; both the picture and selected audio use the same video origin.
        elapsed = self.start + Fraction(start_frame) / self.rate
        lead = elapsed - Fraction(self.video.format_start_us, 1_000_000) - 5
        seek = ("-ss", seconds(round(lead * 1_000_000)), "-noaccurate_seek") if lead > 0 else ()
        return ("-copyts", *seek, *file_input(self.path))

    def asset(self) -> ResolveAsset:
        assert self.timecode_frame is not None
        return ResolveAsset(
            self.path,
            self.rate,
            self.frames,
            "video",
            self.timecode_frame,
            self.video.width,
            self.video.height,
        )


def read_movie(
    path: Path,
    reference: MediaAsset,
    timeline_rate: Fraction,
    audio_index: int | None,
    *,
    check: Callable[[], None] | None = None,
) -> Movie:
    path = local_file(path)
    stamp = _file_stamp(path)
    if probe_movie(path, check=check).asset.fingerprint != reference.fingerprint:
        raise MediaError(f"Файл не совпадает с исходным фильмом проекта: «{path}».")
    metadata = _metadata(path)
    if stamp != _file_stamp(path):
        raise MediaError(f"Фильм изменился во время проверки: «{path}».")
    video = _video_info(metadata)
    if (video.frame_rate, video.start_us) != (reference.frame_rate, reference.start_us):
        raise MediaError(f"Временная шкала фильма изменилась: «{path}».")
    streams = metadata["streams"]
    stream = next(item for item in streams if item["index"] == video.index)
    audio = next(
        (
            item
            for item in streams
            if item["index"] == audio_index and item["codec_type"] == "audio"
        ),
        None,
    )
    if audio_index is not None and audio is None:
        raise MediaError(f"В фильме больше нет выбранной звуковой дорожки: «{path}».")
    rate = video.frame_rate
    vfr = reference.variable_frame_rate or video.variable_frame_rate
    if vfr or not (rate.denominator == 1 or (rate * Fraction(1001, 1000)).denominator == 1):
        rate = timeline_rate
    frames = seconds_to_frame(Fraction(video.duration_us, 1_000_000), rate)
    if frames < 1:
        raise MediaError(f"Фильм короче одного кадра: «{path}».")
    tags = stream.get("tags", {})
    timecode = tags.get("timecode") or metadata.get("format", {}).get("tags", {}).get("timecode")
    if not timecode:
        timecode = next(
            (
                item.get("tags", {}).get("timecode")
                for item in streams
                if item.get("codec_tag_string") == "tmcd"
            ),
            None,
        )
    compatible = (
        not vfr
        and rate == video.frame_rate
        and video.start_us == 0
        and video.sar == 1
        and video.field_order in {None, "unknown", "progressive"}
        and not any("rotation" in data for data in stream.get("side_data_list", []))
        and len([item for item in streams if item["codec_type"] == "video"]) == 1
        and path.suffix.lower() in {".mov", ".mp4", ".m4v"}
        and "mov" in video.format_name.split(",")
        and (
            (stream.get("codec_name") == "h264" and stream.get("pix_fmt") == "yuv420p")
            or stream.get("codec_name") in {"dnxhd", "prores"}
        )
    )
    timecode_frame = _non_drop_timecode(timecode, rate) if compatible else None
    return Movie(path, video, audio, rate, frames, timecode_frame)


def _non_drop_timecode(timecode: str | None, rate: Fraction) -> int | None:
    if not timecode:
        return 0
    if not re.fullmatch(r"\d\d:\d\d:\d\d:\d\d", timecode):
        # Generate a zero-based compatible copy if xmeml cannot carry this TC.
        return None
    hours, minutes, seconds, frames = map(int, timecode.split(":"))
    nominal = round(rate)
    if minutes >= 60 or seconds >= 60 or frames >= nominal:
        return None
    return (hours * 3600 + minutes * 60 + seconds) * nominal + frames


def _video_codec(width: int, height: int) -> tuple[str, ...]:
    if width >= 256 and height >= 120:
        return ("-c:v", "dnxhd", "-profile:v", "dnxhr_sq", "-pix_fmt", "yuv422p")
    return ("-c:v", "libx264", "-crf", "15", "-preset", "fast", "-pix_fmt", "yuv420p")


def _video_output(
    path: Path,
    rate: Fraction,
    frames: int,
    width: int,
    height: int,
) -> tuple[str, ...]:
    return (
        "-an",
        "-sn",
        "-dn",
        "-map_metadata",
        "-1",
        "-write_tmcd",
        "0",
        "-frames:v",
        str(frames),
        "-fps_mode",
        "cfr",
        "-r",
        str(rate),
        *_video_codec(width, height),
        "-threads:v",
        "2",
        str(path),
    )


def _rendered_asset(path: Path, rate: Fraction, frames: int) -> ResolveAsset:
    data = _metadata(path)
    video = _video_info(data)
    stream = next(item for item in data["streams"] if item["index"] == video.index)
    if video.frame_rate != rate or int(stream.get("nb_frames", "0")) != frames:
        raise MediaError(f"FFmpeg не сохранил нужную частоту или число кадров: «{path}».")
    return ResolveAsset(path, rate, frames, "video", width=video.width, height=video.height)


def render_picture(
    movie: Movie, frames: FrameInterval, path: Path, *, cancel: Callable[[], bool] | None = None
) -> ResolveAsset:
    start = movie.start + Fraction(frames.start_frame) / movie.rate
    count = frames.end_frame - frames.start_frame
    filters = [f"setpts=PTS-({start})/TB"]
    if movie.video.field_order not in {None, "unknown", "progressive"}:
        filters.append("bwdif=mode=send_frame")
    filters += [
        f"fps=fps={movie.rate}:start_time=0:eof_action=pass",
        "scale=w='max(2,2*round(iw*if(gt(sar,0),sar,1)/2))':h='max(2,2*round(ih/2))'",
        "setsar=1",
    ]
    ffmpeg(
        *movie.input_at(frames.start_frame),
        "-map",
        f"0:{movie.video.index}",
        "-filter_threads",
        "2",
        "-vf",
        ",".join(filters),
        *_video_output(
            path, movie.rate, count, round(movie.video.width * movie.video.sar), movie.video.height
        ),
        cancel=cancel,
    )
    return _rendered_asset(path, movie.rate, count)


def render_audio(
    movie: Movie, frames: FrameInterval, path: Path, *, cancel: Callable[[], bool] | None = None
) -> ResolveAsset:
    assert movie.audio is not None
    start_sample = frame_samples(frames.start_frame, movie.rate)
    samples = frame_samples(frames.end_frame, movie.rate) - start_sample
    start = round(movie.start * SAMPLE_RATE) + start_sample
    channels = int(movie.audio["channels"])
    # Anchor audio timestamps to picture, then fill missing head/tail samples.
    # Changing the filter time base first avoids rounding the cut to e.g. a
    # Matroska millisecond tick. Gain belongs in XML, never in the sample data.
    filters = (
        f"[0:{movie.audio['index']}]asettb=1/{SAMPLE_RATE},asetpts=PTS-({start}),"
        f"aresample={SAMPLE_RATE}:async=1:first_pts=0,"
        f"atrim=end_sample={samples},apad=whole_len={samples},"
        f"atrim=end_sample={samples}[out]"
    )
    ffmpeg(
        *movie.input_at(frames.start_frame),
        "-filter_complex",
        filters,
        "-map",
        "[out]",
        "-map_metadata",
        "-1",
        "-ar",
        str(SAMPLE_RATE),
        "-ac",
        str(channels),
        "-c:a",
        "pcm_s16le",
        "-rf64",
        "auto",
        str(path),
        cancel=cancel,
    )
    actual = wav_samples(path)
    if actual == 0:
        # Some demuxers reach EOF on the selected stream before the seek point.
        # With no decoded frame at all, apad has no format to initialize from.
        path.unlink()
        write_silence(path, samples, channels)
    elif actual != samples:
        raise MediaError(f"Неверное число звуковых сэмплов: «{path}».")
    return ResolveAsset(
        path,
        movie.rate,
        frames.end_frame - frames.start_frame,
        "audio",
        channels=channels,
    )


def wav_samples(path: Path) -> int:
    (stream,) = probe(path, "-select_streams", "a:0", "-show_streams")["streams"]
    return int(
        int(stream.get("duration_ts", 0))
        * Fraction(stream["time_base"])
        * int(stream["sample_rate"])
    )


def write_silence(path: Path, samples: int, channels: int) -> None:
    with wave.open(str(path), "wb") as wav:
        wav.setparams((channels, 2, SAMPLE_RATE, samples, "NONE", "not compressed"))
        silence = bytes(65_536 * channels * 2)
        for start in range(0, samples, 65_536):
            wav.writeframesraw(silence[: min(65_536, samples - start) * channels * 2])


def _drawtext_font() -> str:
    if os.name == "nt":
        fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        candidates = [fonts / "consolab.ttf", fonts / "arialbd.ttf"]
    else:
        candidates = [
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
            Path("/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf"),
            Path("/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"),
            Path("/usr/share/fonts/dejavu-sans-fonts/DejaVuSans-Bold.ttf"),
        ]
    face = next((candidate for candidate in candidates if candidate.is_file()), None)
    if face is None:
        return "font=sans-serif"
    return "fontfile='" + face.as_posix().replace(":", r"\:") + "'"


def render_placeholder(
    path: Path,
    title: str,
    rate: Fraction,
    frames: int,
    width: int,
    height: int,
    *,
    cancel: Callable[[], bool] | None = None,
) -> ResolveAsset:
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        f"color=c=0x932B46:s={width}x{height}:r={rate}",
        "-filter_threads",
        "2",
        "-vf",
        f"drawtext={_drawtext_font()}:text='{title}':fontcolor=white:"
        "fontsize=h/12:x=(w-text_w)/2:y=(h-text_h)/2",
        *_video_output(path, rate, frames, width, height),
        cancel=cancel,
    )
    return _rendered_asset(path, rate, frames)
