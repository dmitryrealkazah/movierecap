import os
import re
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

from ._ffmpeg import MediaError, local_file, probe, run_tool, seconds
from ._movie import _metadata, _video_info


def frame_png(path: Path, time_us: int) -> bytes:
    """Return the displayed frame at a video-relative microsecond position."""
    path = local_file(path)
    video = _video_info(_metadata(path))
    if not 0 <= time_us < video.duration_us:
        raise ValueError("Метка кадра находится за пределами фильма.")
    target_us = video.start_us + time_us
    seek_us = max(video.start_us - 1, target_us - 1_000_000)
    intervals = f"{seconds(seek_us)}%{seconds(target_us + 1_000_000)}"
    args = (
        "-select_streams",
        str(video.index),
        "-show_frames",
        "-show_entries",
        "frame=best_effort_timestamp",
    )

    # Subtract exact timestamps before rounding the relative position to microseconds.
    # Absolute microseconds above are only seek hints.
    def relative_us(tick: int) -> int:
        return round((tick - video.start_pts) * video.time_base * 1_000_000)

    ticks = _frame_ticks(path, args, intervals)
    if not ticks or relative_us(min(ticks)) > time_us:
        # An absent or sparse seek index may require decoding from the beginning.
        seek_us = 0
        ticks = _frame_ticks(path, args, f"%{seconds(target_us + 1_000_000)}")
    if not ticks:
        raise MediaError("Не удалось прочитать временные метки кадров фильма.")
    eligible = [tick for tick in ticks if relative_us(tick) <= time_us]
    tick = max(eligible) if eligible else min(ticks)
    png = _extract_png(path, video.index, tick, seek_us)
    if not png and seek_us > 0:
        png = _extract_png(path, video.index, tick, 0)
    if not png.startswith(b"\x89PNG\r\n\x1a\n"):
        raise MediaError("Не удалось извлечь кадр фильма.")
    return png


def _frame_ticks(path: Path, args: tuple[str, ...], intervals: str) -> list[int]:
    frames = probe(path, *args, "-read_intervals", intervals).get("frames", [])
    return [
        int(frame["best_effort_timestamp"]) for frame in frames if "best_effort_timestamp" in frame
    ]


def _extract_png(path: Path, index: int, tick: int, seek_us: int) -> bytes:
    seek = (
        ("-seek_timestamp", "1", "-ss", seconds(seek_us), "-noaccurate_seek") if seek_us > 0 else ()
    )
    # Select by decoded PTS, then scale the entire image to square pixels. FFmpeg
    # applies display rotation before this filter, including swapping the SAR.
    filters = (
        f"select='eq(pts,{tick})',scale=w='max(1,round(iw*if(gt(sar,0),sar,1)))':h=ih,setsar=1"
    )
    return run_tool(
        "ffmpeg",
        "-v",
        "error",
        "-nostdin",
        "-copyts",
        *seek,
        "-protocol_whitelist",
        "file",
        "-i",
        str(path),
        "-map",
        f"0:{index}",
        "-vf",
        filters,
        "-frames:v",
        "1",
        "-fps_mode",
        "passthrough",
        "-c:v",
        "png",
        "-threads",
        "1",
        "-f",
        "image2pipe",
        "-",
    ).stdout


@dataclass(frozen=True, slots=True)
class IdetSample:
    """FFmpeg multi-frame field-order counts for a video-relative sample."""

    start_us: int
    top_field_first: int
    bottom_field_first: int
    progressive: int
    undetermined: int


def diagnose_interlace(
    path: Path, starts_us: tuple[int, ...] | None = None, *, frames_per_sample: int = 100
) -> tuple[IdetSample, ...]:
    """Explicitly sample the video with idet; the default is start, middle and end."""
    if frames_per_sample < 1:
        raise ValueError("Для пробы нужен хотя бы один кадр.")
    path = local_file(path)
    video = _video_info(_metadata(path))
    if starts_us is None:
        sample_us = round(frames_per_sample * 1_000_000 / video.frame_rate)
        starts_us = tuple(
            dict.fromkeys((0, video.duration_us // 2, max(0, video.duration_us - sample_us)))
        )
    if any(not 0 <= start < video.duration_us for start in starts_us):
        raise ValueError("Метка пробы находится за пределами фильма.")
    samples = []
    for start in starts_us:
        seek_us = max(0, video.start_us - video.format_start_us + start)
        result = run_tool(
            "ffmpeg",
            "-v",
            "info",
            "-nostdin",
            "-ss",
            seconds(seek_us),
            "-protocol_whitelist",
            "file",
            "-i",
            str(path),
            "-map",
            f"0:{video.index}",
            "-vf",
            "idet",
            "-frames:v",
            str(frames_per_sample),
            "-f",
            "null",
            "-",
        )
        counts = re.findall(
            rb"Multi frame detection:\s*TFF:\s*(\d+)\s*BFF:\s*(\d+)"
            rb"\s*Progressive:\s*(\d+)\s*Undetermined:\s*(\d+)",
            result.stderr,
        )
        totals = tuple(sum(map(int, column)) for column in zip(*counts))
        if not sum(totals):
            raise MediaError("FFmpeg не вернул результаты проверки полей.")
        samples.append(IdetSample(start, *totals))
    return tuple(samples)


def create_compatible_copy(
    path: Path,
    destination: Path,
    *,
    deinterlace: bool = False,
    frame_rate: Fraction | None = None,
    timeout: float = 7200,
) -> Path:
    """Explicitly create a full CFR H.264/AAC MP4 with all source audio tracks.

    The source is never edited. Supply a constant rate to override the source
    average and request deinterlacing after reviewing field-order diagnostics.
    """
    path = local_file(path)
    destination = destination.parent.resolve() / destination.name
    if os.path.lexists(destination):
        raise FileExistsError(destination)
    if destination.suffix.lower() != ".mp4":
        raise ValueError("Укажите файл .mp4 для монтажной копии.")
    metadata = _metadata(path)
    source = _video_info(metadata)
    if frame_rate is None:
        frame_rate = source.frame_rate
    if frame_rate <= 0 or timeout <= 0:
        raise ValueError("Частота кадров и время ожидания должны быть положительными.")
    filters = ["bwdif=mode=send_frame"] if deinterlace else []
    filters += [
        f"fps={frame_rate}:eof_action=pass",
        "scale=w='max(2,2*round(iw/2))':h='max(2,2*round(ih/2))'",
        "format=yuv420p",
    ]
    with TemporaryDirectory(prefix=".movierecap-", dir=destination.parent) as directory:
        output = Path(directory) / "copy.mp4"
        run_tool(
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            "-n",
            "-noautorotate",
            "-protocol_whitelist",
            "file",
            "-i",
            str(path),
            "-map",
            f"0:{source.index}",
            "-map",
            "0:a?",
            "-vf",
            ",".join(filters),
            "-fps_mode",
            "passthrough",
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "18",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-movflags",
            "+faststart",
            str(output),
            timeout=timeout,
        )
        copied_metadata = _metadata(output)
        copied = _video_info(copied_metadata)
        tolerance_us = max(1_000_000 / frame_rate, 1_000_000 / source.frame_rate) + 2_000
        if abs(source.duration_us - copied.duration_us) > tolerance_us:
            raise MediaError("Длительность монтажной копии отличается более чем на один кадр.")
        if copied.dar != source.dar:
            raise MediaError("Пропорции кадра изменились в монтажной копии.")
        audio_count = sum(stream["codec_type"] == "audio" for stream in metadata["streams"])
        copied_audio_count = sum(
            stream["codec_type"] == "audio" for stream in copied_metadata["streams"]
        )
        if audio_count != copied_audio_count:
            raise MediaError("В монтажной копии отсутствуют звуковые дорожки.")
        # A hard link publishes the verified file atomically without overwriting a
        # destination another process may have created while transcoding.
        os.link(output, destination)
    return destination
