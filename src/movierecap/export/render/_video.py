"""Render short, independently decodable H.264 cuts on the output time base."""

from fractions import Fraction
from math import ceil, floor, lcm
from pathlib import Path

from movierecap.contracts import FrameInterval
from movierecap.export.resolve._media import Movie, _drawtext_font

from ._process import RenderProcess

WIDTH, HEIGHT = 1920, 1080

NVENC = ("-c:v", "h264_nvenc", "-preset", "p4", "-cq", "20")
X264 = ("-c:v", "libx264", "-preset", "medium", "-crf", "20")


def _output(rate: Fraction, count: int, codec: tuple[str, ...], path: Path) -> tuple[str, ...]:
    return (
        "-map_metadata",
        "-1",
        "-an",
        "-sn",
        "-dn",
        "-frames:v",
        str(count),
        "-r",
        str(rate),
        "-fps_mode",
        "cfr",
        *codec,
        "-bf",
        "0",
        "-threads:v",
        "2",
        "-pix_fmt",
        "yuv420p",
        "-video_track_timescale",
        str(rate.numerator),
        str(path),
    )


def render_picture(
    process: RenderProcess,
    movie: Movie,
    source: FrameInterval,
    offset: int,
    count: int,
    rate: Fraction,
    codec: tuple[str, ...],
    path: Path,
) -> None:
    # Keep the native frame immediately before the local preview start, if any.
    # Sample the unchanged source clock at output frame boundaries. Quantize
    # CFR timestamps first to undo coarse container ticks (e.g. Matroska ms).
    head = min(source.start_frame + floor(offset * movie.rate / rate), source.end_frame - 1)
    filters = []
    if movie.video.field_order not in {None, "unknown", "progressive"}:
        filters.append("bwdif=mode=send_frame")
    origin = movie.start
    if movie.video.variable_frame_rate or movie.rate != movie.video.frame_rate:
        filters.extend(
            (
                f"setpts=PTS-({movie.start})/TB",
                f"fps=fps={movie.rate}:start_time=0:eof_action=pass",
            )
        )
        origin = Fraction(0)
    clock = lcm(movie.rate.numerator, rate.numerator)
    native_ticks = int(clock / movie.rate)
    output_ticks = int(clock / rate)
    filters.extend(
        (
            f"settb=1/{clock}",
            f"setpts=round((PTS-({origin})/TB)*TB*({movie.rate}))*{native_ticks}",
            f"trim=start_pts={head * native_ticks}:end_pts={source.end_frame * native_ticks}",
            f"setpts=PTS-{source.start_frame * native_ticks + offset * output_ticks}",
            # A rounded timeline span can run slightly beyond the native edit.
            # Hold its last picture instead of taking a frame from the next shot.
            f"tpad=stop_mode=clone:stop={ceil(movie.rate / rate) + 1}",
            f"fps=fps={rate}:start_time=0:round=up",
            (
                f"scale=w='max(2,2*floor(min({WIDTH},{HEIGHT}*dar)/2))':"
                f"h='max(2,2*floor(min({HEIGHT},{WIDTH}/dar)/2))'"
            ),
            f"setsar=1,pad={WIDTH}:{HEIGHT}:(ow-iw)/2:(oh-ih)/2",
        )
    )
    process.ffmpeg(
        *movie.input_at(head),
        "-map",
        f"0:{movie.video.index}",
        "-filter_threads",
        "2",
        "-vf",
        ",".join(filters),
        *_output(rate, count, codec, path),
    )


def render_placeholder(
    process: RenderProcess,
    label: str,
    count: int,
    rate: Fraction,
    codec: tuple[str, ...],
    path: Path,
) -> None:
    process.ffmpeg(
        "-f",
        "lavfi",
        "-i",
        f"color=c=0x932B46:s={WIDTH}x{HEIGHT}:r={rate}",
        "-filter_threads",
        "2",
        "-vf",
        f"drawtext={_drawtext_font()}:text='{label}':fontcolor=white:"
        "fontsize=h/12:x=(w-text_w)/2:y=(h-text_h)/2",
        *_output(rate, count, codec, path),
    )


def write_playlist(path: Path, cuts: list[Path]) -> None:
    path.write_text(
        "ffconcat version 1.0\n" + "".join(f"file {cut.name}\n" for cut in cuts),
        encoding="ascii",
    )
