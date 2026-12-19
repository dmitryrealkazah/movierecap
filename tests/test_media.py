import json
import shutil
import struct
import subprocess
from fractions import Fraction
from pathlib import Path

import pytest

from movierecap.demo import create_demo
from movierecap.media import (
    MediaError,
    audio_ordinal,
    create_compatible_copy,
    diagnose_interlace,
    frame_png,
    link_movie,
    probe_movie,
    select_audio,
)
from movierecap.media._movie import _video_info
from movierecap.project import ProjectStore

pytestmark = pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
    reason="Для проверки фильма нужны ffmpeg и ffprobe",
)


def _ffmpeg(*args: str) -> bytes:
    return subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-n", *args],
        check=True,
        stdout=subprocess.PIPE,
        timeout=30,
    ).stdout


@pytest.fixture(scope="module")
def sd_movie(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("Исходный фильм") / "Чересстрочное видео.mkv"
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=s=720x576:r=50:d=3",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=220:sample_rate=48000:duration=3",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=880:sample_rate=48000:duration=3",
        "-map",
        "1:a",
        "-map",
        "0:v",
        "-map",
        "2:a",
        "-vf",
        "tinterlace=interleave_top,setsar=16/15",
        "-c:v",
        "libx264",
        "-flags",
        "+ilme+ildct",
        "-x264-params",
        "tff=1",
        "-g",
        "25",
        "-c:a",
        "pcm_s16le",
        "-output_ts_offset",
        "5",
        str(path),
    )
    return path


def test_demo_fingerprint_and_russian_default(tmp_path: Path) -> None:
    directory = create_demo(tmp_path / "Демо")
    probe = probe_movie(directory / "film.mkv")
    with ProjectStore.open(directory) as store:
        asset = store.get_media()
        assert asset is not None
        assert probe.asset.fingerprint == asset.fingerprint
        assert probe.asset.selected_audio_track == asset.selected_audio_track == 2
        assert audio_ordinal(probe.asset, 2) == 1
        assert link_movie(store, probe) == asset


def test_link_move_and_manually_select_untagged_audio(tmp_path: Path, sd_movie: Path) -> None:
    first = tmp_path / "фильм.mkv"
    shutil.copyfile(sd_movie, first)
    directory = tmp_path / "Проект"
    with ProjectStore.create(directory, "Test") as store:
        asset = link_movie(store, probe_movie(first))
        assert asset.path == first
        assert asset.selected_audio_track == 0
        assert [audio_ordinal(asset, index) for index in (0, 2)] == [0, 1]
        with pytest.raises(ValueError):
            select_audio(store, 1)
        assert select_audio(store, 2).selected_audio_track == 2

    moved = directory / "медиа.mkv"
    first.rename(moved)
    with ProjectStore.open(directory) as store:
        relinked = link_movie(store, probe_movie(moved))
        assert relinked.id == asset.id
        assert relinked.path == Path("медиа.mkv")
        assert store.resolve_path(relinked.path) == moved
        assert relinked.selected_audio_track == 2

        different = tmp_path / "другое.mkv"
        _ffmpeg("-i", str(sd_movie), "-map", "0", "-c", "copy", "-t", "1", str(different))
        with pytest.raises(ValueError, match="не совпадает"):
            link_movie(store, probe_movie(different))
        assert store.get_media() == relinked

        stale = probe_movie(moved)
        with moved.open("ab") as stream:
            stream.write(b"changed")
        with pytest.raises(MediaError, match="после проверки"):
            link_movie(store, stale)
        assert store.get_media() == relinked


def test_frame_uses_video_pts_and_full_display_aspect(sd_movie: Path) -> None:
    probe = probe_movie(sd_movie)
    assert (probe.width, probe.height) == (720, 576)
    assert (probe.sar, probe.dar) == (Fraction(16, 15), Fraction(4, 3))
    assert probe.field_order in {"tt", "tb"}
    assert probe.frame_rate == 25
    assert probe.video_stream_index == 1
    assert probe.asset.start_us == 5_000_000
    assert probe.asset.duration_us == 3_000_000

    for frame_number, time_us in [(0, 0), (1, 40_000), (61, 2_459_999), (74, 2_999_999)]:
        expected = _ffmpeg(
            "-i",
            str(sd_movie),
            "-map",
            "0:1",
            "-vf",
            f"select='eq(n,{frame_number})',scale=768:576,setsar=1",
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
        )
        png = frame_png(sd_movie, time_us)
        assert struct.unpack_from(">II", png, 16) == (768, 576)
        assert png == expected

    with pytest.raises(ValueError, match="за пределами"):
        frame_png(sd_movie, probe.asset.duration_us)


def test_matroska_uses_segment_endpoint_when_track_has_no_duration_tag(tmp_path: Path) -> None:
    movie = tmp_path / "untagged.mkv"
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=s=128x72:r=25:d=3",
        "-c:v",
        "libx264",
        "-output_ts_offset",
        "5",
        "-write_crc32",
        "0",
        str(movie),
    )
    # Rename the generated Matroska TagName in place, keeping the EBML sizes intact.
    tag_name = b"\x45\xa3\x88DURATION"
    content = movie.read_bytes()
    assert tag_name in content
    movie.write_bytes(content.replace(tag_name, b"\x45\xa3\x88IGNORED_"))

    data = json.loads(
        subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(movie)],
            timeout=30,
        )
    )
    assert Fraction(data["format"]["duration"]) == 8
    assert "duration" not in data["streams"][0]
    assert "DURATION" not in data["streams"][0].get("tags", {})
    movie_probe = probe_movie(movie)
    assert movie_probe.asset.start_us == 5_000_000
    assert movie_probe.asset.duration_us == 3_000_000
    assert frame_png(movie, 2_999_999).startswith(b"\x89PNG")
    with pytest.raises(ValueError, match="за пределами"):
        frame_png(movie, 3_000_000)


@pytest.mark.parametrize(("format_start", "expected_us"), [("4.5", 2_500_000), (None, 3_000_000)])
def test_non_matroska_container_duration_is_a_span(
    format_start: str | None, expected_us: int
) -> None:
    video = _video_info(
        {
            "format": {"format_name": "mov,mp4", "start_time": format_start, "duration": "3"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "width": 128,
                    "height": 72,
                    "start_pts": 5000,
                    "time_base": "1/1000",
                    "avg_frame_rate": "25/1",
                }
            ],
        }
    )
    assert video.duration_us == expected_us


def test_frame_rounds_relative_pts_after_subtracting_fractional_start(tmp_path: Path) -> None:
    movie = tmp_path / "fractional-start.mp4"
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=s=128x72:r=24:d=1",
        "-vf",
        "setpts=PTS+2",
        "-fps_mode",
        "passthrough",
        "-c:v",
        "libx264",
        "-movie_timescale",
        "24000",
        "-video_track_timescale",
        "24000",
        str(movie),
    )
    assert probe_movie(movie).asset.start_us == 83_333
    third_frame = _ffmpeg(
        "-i",
        str(movie),
        "-vf",
        "select='eq(n,2)'",
        "-frames:v",
        "1",
        "-c:v",
        "png",
        "-threads",
        "1",
        "-f",
        "image2pipe",
        "-",
    )
    assert frame_png(movie, 83_332) != third_frame
    assert frame_png(movie, 83_333) == third_frame


def test_frame_uses_vfr_pts_with_audio_starting_before_video(tmp_path: Path) -> None:
    movie = tmp_path / "vfr.mp4"
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "sine=d=3",
        "-itsoffset",
        "1",
        "-f",
        "lavfi",
        "-i",
        "testsrc2=s=128x72:r=24:d=2",
        "-map",
        "0:a",
        "-map",
        "1:v",
        "-vf",
        "select='not(mod(n,5))'",
        "-fps_mode",
        "vfr",
        "-c:v",
        "libx264",
        "-c:a",
        "aac",
        str(movie),
    )
    probe = probe_movie(movie)
    assert probe.asset.start_us == 1_000_000
    assert probe.asset.variable_frame_rate
    first = frame_png(movie, 0)
    assert frame_png(movie, 208_332) == first
    second = frame_png(movie, 208_333)
    assert second != first
    assert second == frame_png(movie, 400_000)

    output = create_compatible_copy(movie, tmp_path / "cfr.mp4", frame_rate=Fraction(24))
    copied = probe_movie(output)
    assert copied.asset.start_us == probe.asset.start_us
    assert copied.asset.duration_us == probe.asset.duration_us
    assert copied.frame_rate == 24
    assert not copied.asset.variable_frame_rate


def test_explicit_interlace_probe_and_compatible_copy(tmp_path: Path, sd_movie: Path) -> None:
    original = probe_movie(sd_movie)
    output = tmp_path / "Для монтажа.mp4"
    samples = diagnose_interlace(sd_movie, frames_per_sample=12)
    assert 0 == samples[0].start_us < samples[1].start_us < samples[2].start_us
    assert all(sample.top_field_first + sample.bottom_field_first > 0 for sample in samples)
    assert not output.exists()

    assert create_compatible_copy(sd_movie, output, deinterlace=True) == output
    copied = probe_movie(output)
    assert copied.field_order == "progressive"
    assert copied.dar == original.dar
    assert copied.frame_rate == original.frame_rate
    assert copied.asset.duration_us == original.asset.duration_us
    assert [track.codec for track in copied.asset.tracks] == ["h264", "aac", "aac"]
    assert probe_movie(sd_movie).asset.fingerprint == original.asset.fingerprint
    with pytest.raises(FileExistsError):
        create_compatible_copy(sd_movie, output)
