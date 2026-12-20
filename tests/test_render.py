import math
import shutil
import struct
import subprocess
from dataclasses import replace
from fractions import Fraction
from pathlib import Path

import pytest

from movierecap.contracts import (
    ExportSnapshot,
    FrameInterval,
    SampleInterval,
    ScriptBlock,
    SourceInterval,
    TimelineClip,
)
from movierecap.export import ExportCancelled
from movierecap.export.inputs import ExportInputs
from movierecap.export.render import render_preview
from movierecap.export.render._process import RenderProcess
from movierecap.export.render._video import X264, render_picture
from movierecap.export.resolve._media import frame_samples, read_movie
from movierecap.media import MediaError, link_movie, probe_movie
from movierecap.media._ffmpeg import probe
from movierecap.project import ProjectStore
from movierecap.takes import import_wav, playback_path

pytestmark = pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
    reason="Для проверки MP4 нужны ffmpeg и ffprobe",
)

RATE = Fraction(24000, 1001)


def _ffmpeg(*args: str) -> bytes:
    return subprocess.check_output(["ffmpeg", "-v", "error", "-nostdin", "-n", *args], timeout=60)


@pytest.fixture(scope="module")
def sources(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    folder = tmp_path_factory.mktemp("Исходники")
    film, voice = folder / "Фильм #1.mkv", folder / "Дубль.wav"
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "nullsrc=s=160x90:r=15:d=3",
        "-f",
        "lavfi",
        "-i",
        "aevalsrc=0.25*sin(2*PI*220*t):s=48000:d=3",
        "-itsoffset",
        "0.12",
        "-f",
        "lavfi",
        "-i",
        "aevalsrc=0.25*sin(2*PI*880*t):s=48000:d=3",
        "-vf",
        "geq=lum='40+N*4':cb=128:cr=128,setsar=3/4",
        "-map",
        "0:v",
        "-map",
        "1:a",
        "-map",
        "2:a",
        "-c:v",
        "libx264",
        "-threads:v",
        "2",
        "-c:a",
        "pcm_s16le",
        "-output_ts_offset",
        "5",
        str(film),
    )
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "aevalsrc=0.125*sin(2*PI*330*t):s=48000:d=1",
        "-c:a",
        "pcm_s16le",
        str(voice),
    )
    return film, voice


def _snapshot(store: ProjectStore, sources: tuple[Path, Path]) -> ExportSnapshot:
    film, voice = sources
    movie = link_movie(store, probe_movie(film))
    version = store.create_version("Черновик", frame_rate=RATE)
    clips = []
    for index, timeline in enumerate(
        (FrameInterval(0, 8), FrameInterval(8, 12), FrameInterval(12, 20))
    ):
        block = ScriptBlock(version_id=version.id, order=index, text=f"Абзац {index + 1}")
        store.save_block(block)
        take = import_wav(store, version.id, block.id, voice)
        samples = frame_samples(timeline.end_frame - timeline.start_frame, RATE)
        clips.append(
            TimelineClip(
                version_id=version.id,
                block_id=block.id,
                track="A1",
                timeline=timeline,
                take_id=take.id,
                source_samples=SampleInterval(113, 113 + samples),
            )
        )
        picture = TimelineClip(
            version_id=version.id,
            block_id=block.id,
            track="V1",
            timeline=timeline,
        )
        if index != 1:
            start = 1 if index == 0 else 20
            picture = replace(
                picture,
                media_id=movie.id,
                source=SourceInterval(
                    round(start * 1_000_000 / 15), round((start + 5) * 1_000_000 / 15)
                ),
            )
            clips.append(replace(picture, track="A2", id=f"a2-{index}"))
        clips.append(picture)
    # The snapshotted selection wins over the movie's default 220 Hz stream.
    assert movie.selected_audio_track == 1
    return ExportSnapshot(
        version_id=version.id,
        frame_rate=RATE,
        clips=tuple(clips),
        settings={"audio_streams": {movie.id: 2}},
    )


def test_nonstandard_cfr_can_render_one_frame_at_an_odd_position(tmp_path: Path):
    source = tmp_path / "Нестандартная частота.mkv"
    output = tmp_path / "План.mp4"
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=s=160x90:r=25/2:d=1",
        "-c:v",
        "libx264",
        str(source),
    )
    fps = Fraction(25)
    asset = probe_movie(source).asset
    movie = read_movie(source, asset, fps, None)
    assert asset.frame_rate == Fraction(25, 2) and movie.rate == fps
    render_picture(RenderProcess(None), movie, FrameInterval(1, 2), 0, 1, fps, X264, output)
    assert probe(output, "-show_streams")["streams"][0]["nb_frames"] == "1"


def test_can_cancel_during_source_hashing(sources: tuple[Path, Path]):
    calls = 0

    def check():
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ExportCancelled("Экспорт отменён.")

    with pytest.raises(ExportCancelled):
        probe_movie(sources[0], check=check)


def _markers(path: Path) -> list[tuple[int, int, int]]:
    data = _ffmpeg(
        "-i",
        str(path),
        "-an",
        "-vf",
        "scale=8:4:flags=neighbor,format=gray",
        "-f",
        "rawvideo",
        "-threads:v",
        "1",
        "pipe:1",
    )
    return [(data[i + 8], data[i + 9], data[i + 10]) for i in range(0, len(data), 32)]


def _samples(path: Path) -> tuple[int, ...]:
    data = _ffmpeg("-i", str(path), "-vn", "-af", "pan=mono|c0=c0", "-f", "s16le", "pipe:1")
    return struct.unpack(f"<{len(data) // 2}h", data)


def _level(samples: tuple[int, ...], start: int, end: int, frequency: int) -> float:
    omega = math.tau * frequency / 48_000
    sine = sum(samples[n] * math.sin(n * omega) for n in range(start, end))
    cosine = sum(samples[n] * math.cos(n * omega) for n in range(start, end))
    return 2 * math.hypot(sine, cosine) / (end - start) / 32768


def test_preview_picture_sound_cut_and_fallback(
    sources: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = RenderProcess.ffmpeg
    attempted_codecs = []

    def ffmpeg(process: RenderProcess, *args: str) -> None:
        if "-c:v" in args:
            codec = args[args.index("-c:v") + 1]
            attempted_codecs.append(codec)
            if codec == "h264_nvenc":
                # Installed/listed encoders can still fail when opening the device.
                Path(args[-1]).touch()
                raise MediaError("ffmpeg: Cannot load nvcuda.dll")
        original(process, *args)

    monkeypatch.setattr(RenderProcess, "ffmpeg", ffmpeg)
    with ProjectStore.create(tmp_path / "Проект", "Демо") as store:
        snapshot = _snapshot(store, sources)
        output = tmp_path / "Обзор.mp4"
        assert render_preview(store, snapshot, output) == output
        assert attempted_codecs[:2] == ["h264_nvenc", "libx264"]
        video, audio = probe(output, "-show_streams")["streams"]
        assert (video["codec_name"], video["width"], video["height"]) == ("h264", 1920, 1080)
        assert video["sample_aspect_ratio"] == "1:1"
        assert video["r_frame_rate"] == video["avg_frame_rate"] == str(RATE)
        assert int(video["nb_frames"]) == 20
        assert Fraction(video["time_base"]) * int(video["duration_ts"]) == 20 / RATE
        packets = probe(output, "-select_streams", "v:0", "-show_packets")["packets"]
        assert [packet["pts"] for packet in packets] == [1001 * n for n in range(20)]
        assert audio["codec_name"] == "aac"
        assert int(audio["duration_ts"]) == frame_samples(20, RATE)

        markers = _markers(output)
        assert len(markers) == 20
        # 4:3 picture occupies exactly the middle six columns, not a 16:9 stretch.
        assert all(left < 4 and right > 20 for left, right, _ in markers[:8] + markers[12:])
        assert all(left > 40 and abs(left - right) <= 2 for left, right, _ in markers[8:12])
        first = [marker[2] for marker in markers[:8]]
        last = [marker[2] for marker in markers[12:]]
        # 15 native fps sampled at 24000/1001 without changing its playback speed.
        # In particular the 8th frame holds the 5th native frame, not the next cut.
        assert first == pytest.approx([33, 33, 37, 37, 42, 47, 47, 51], abs=2)
        assert last == pytest.approx([121, 121, 126, 126, 130, 135, 135, 140], abs=2)
        samples = _samples(output)
        assert _level(samples, 500, 1400, 880) < 0.012  # selected stream starts later than V1
        assert _level(samples, 4800, 14400, 880) == pytest.approx(
            0.25 * 10 ** (-12 / 20), abs=0.005
        )
        assert _level(samples, 4800, 14400, 220) < 0.005
        assert _level(samples, 17_600, 22_400, 880) < 0.005
        assert _level(samples, 17_600, 22_400, 330) == pytest.approx(0.125, abs=0.005)
        assert _level(samples, 26_400, 38_400, 880) == pytest.approx(
            0.25 * 10 ** (-12 / 20), abs=0.005
        )
        head = render_preview(
            store, snapshot, tmp_path / "Первый кадр.mp4", interval=FrameInterval(0, 1)
        )
        assert _level(_samples(head), 200, 1800, 880) < 0.012

        # Processing the local crop keeps full-preview frame phase and does not
        # require a narration file outside its interval.
        first_take = next(c.take_id for c in snapshot.clips if c.track == "A1")
        take = next(t for t in store.list_takes(snapshot.version_id) if t.id == first_take)
        playback_path(store, take).unlink()
        inputs = ExportInputs.capture(store, snapshot)
    for start, end in [(10, 17), (14, 20)]:
        local = render_preview(
            inputs, snapshot, tmp_path / "Фрагмент.mp4", interval=FrameInterval(start, end)
        )
        local_markers = _markers(local)
        assert len(local_markers) == end - start
        for actual, expected in zip(local_markers, markers[start:end], strict=True):
            assert actual == pytest.approx(expected, abs=2)
        assert _level(_samples(local), 6500, 11_300, 880) == pytest.approx(
            0.25 * 10 ** (-12 / 20), abs=0.006
        )


def test_local_audio_rounds_its_duration_at_ntsc_rate(
    sources: tuple[Path, Path], tmp_path: Path
) -> None:
    rate = Fraction(30000, 1001)
    with ProjectStore.create(tmp_path / "Проект", "Демо") as store:
        version = store.create_version("Черновик", frame_rate=rate)
        block = ScriptBlock(version_id=version.id, order=0, text="Пробел")
        store.save_block(block)
        take = import_wav(store, version.id, block.id, sources[1])
        picture = TimelineClip(
            version_id=version.id, block_id=block.id, track="V1", timeline=FrameInterval(0, 3)
        )
        voice = replace(
            picture, id="a1", track="A1", take_id=take.id, source_samples=SampleInterval(0, 4805)
        )
        snapshot = ExportSnapshot(version_id=version.id, frame_rate=rate, clips=(picture, voice))
        output = render_preview(
            store, snapshot, tmp_path / "Однокадровый.mp4", interval=FrameInterval(1, 2)
        )
    video, audio = probe(output, "-show_streams")["streams"]
    assert int(video["nb_frames"]) == 1
    assert video["avg_frame_rate"] == str(rate)
    # Absolute frame boundaries are 1602 and 3203; rebased duration is 1602.
    assert int(audio["duration_ts"]) == 1602


def test_cancellation_keeps_previous_preview_and_cleans_staging(
    sources: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    output = tmp_path / "Предыдущий.mp4"
    output.write_bytes(b"previous")
    with ProjectStore.create(tmp_path / "Проект", "Демо") as store:
        snapshot = _snapshot(store, sources)
        with pytest.raises(ExportCancelled):
            render_preview(
                store,
                snapshot,
                output,
                cancel=lambda: any(tmp_path.glob(".preview-*/voice.cut")),
            )
    assert output.read_bytes() == b"previous"
    assert not list(tmp_path.glob(".preview-*"))
