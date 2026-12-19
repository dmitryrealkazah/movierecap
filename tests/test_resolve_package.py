import json
import shutil
import struct
import subprocess
import wave
from dataclasses import replace
from fractions import Fraction
from itertools import pairwise
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from movierecap.contracts import (
    ExportSnapshot,
    FrameInterval,
    SampleInterval,
    ScriptBlock,
    SourceInterval,
    TimelineClip,
)
from movierecap.export import publish_resolve
from movierecap.media import MediaError, link_movie, probe_movie
from movierecap.project import ProjectStore
from movierecap.takes import import_wav

pytestmark = pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
    reason="Для проверки пакета нужны ffmpeg и ffprobe",
)

RATE = Fraction(24000, 1001)


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-n", *args], check=True, timeout=60)


def _stream(path: Path) -> dict:
    report = subprocess.check_output(
        ["ffprobe", "-v", "error", "-of", "json", "-show_streams", str(path)], timeout=15
    )
    (stream,) = json.loads(report)["streams"]
    return stream


def _pcm(path: Path) -> tuple[int, ...]:
    with wave.open(str(path), "rb") as wav:
        assert wav.getframerate() == 48000
        samples = wav.getnframes()
        return struct.unpack(f"<{samples}h", wav.readframes(samples))


@pytest.fixture(scope="module")
def film(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("Resolve") / "Фильм #1.mkv"
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=s=320x180:r={RATE}",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=220:sample_rate=48000:duration=3",
        "-itsoffset",
        "0.125",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=880:sample_rate=48000:duration=2",
        "-map",
        "0:v",
        "-map",
        "1:a",
        "-map",
        "2:a",
        "-frames:v",
        "72",
        "-c:v",
        "libx264",
        "-threads:v",
        "2",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "pcm_s16le",
        "-metadata:s:a:1",
        "language=rus",
        "-output_ts_offset",
        "5",
        str(path),
    )
    return path


def _snapshot(store: ProjectStore, film: Path, narration: Path) -> ExportSnapshot:
    movie = link_movie(store, probe_movie(film))
    version = store.create_version("Черновик", frame_rate=RATE)
    clips = []
    for index in range(3):
        block = ScriptBlock(version_id=version.id, order=index, text=f"Абзац {index + 1}")
        store.save_block(block)
        take = import_wav(store, version.id, block.id, narration)
        timeline = FrameInterval(12 * index, 12 * (index + 1))
        picture = TimelineClip(
            version_id=version.id, block_id=block.id, track="V1", timeline=timeline
        )
        clips.append(
            TimelineClip(
                version_id=version.id,
                block_id=block.id,
                track="A1",
                timeline=timeline,
                take_id=take.id,
                source_samples=SampleInterval(0, take.sample_count),
            )
        )
        if index != 1:
            # First start and last end are each one native frame from the source
            # edge. A three-frame handle must stop at that edge.
            start = 1 if index == 0 else 59
            source = SourceInterval(
                round(Fraction(start * 1_000_000) / RATE),
                round(Fraction((start + 12) * 1_000_000) / RATE),
            )
            picture = replace(picture, media_id=movie.id, source=source)
            clips.append(replace(picture, track="A2", id=f"a2-{index}"))
        clips.append(picture)
    return ExportSnapshot(
        version_id=version.id,
        frame_rate=RATE,
        clips=tuple(clips),
        settings={"warnings": ["Проверка"]},
    )


def _check_xml(package: Path, portable: bool) -> None:
    seq = ET.parse(package / "timeline.xml").find("sequence")
    assert seq is not None
    assert seq.findtext("rate/timebase") == "24"
    assert seq.findtext("rate/ntsc") == "TRUE"
    v1 = seq.findall("media/video/track/clipitem")
    a1, a2 = (track.findall("clipitem") for track in seq.findall("media/audio/track"))
    assert [clip.findtext("start") for clip in a1] == ["0", "12", "24"]
    assert [clip.findtext("end") for clip in a1] == ["12", "24", "36"]
    assert [clip.findtext("start") for clip in a2] == ["0", "24"]
    assert [clip.findtext("in") for clip in a2] == ["1", "3" if portable else "59"]
    assert [clip.findtext("out") for clip in a2] == ["13", "15" if portable else "71"]
    assert v1[1].findtext("name") == "ЗАМЕНИТЬ · АБЗАЦ 2.mov"
    assert v1[0].findtext("file/timecode/frame") == "0"
    assert not v1[1].findall("link")
    for picture, audio in zip([v1[0], v1[2]], a2, strict=True):
        assert {link.text for link in picture.findall("link/linkclipref")} == {
            picture.attrib["id"],
            audio.attrib["id"],
        }
        assert picture.findtext("in") == audio.findtext("in")
        gain = audio.findtext("filter/effect/parameter/value")
        assert gain is not None and float(gain) == pytest.approx(10 ** (-12 / 20))


def test_real_resolve_packages(film: Path, tmp_path: Path) -> None:
    narration = tmp_path / "Дубль.wav"
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=330:sample_rate=48000",
        "-af",
        "atrim=end_sample=24024",
        "-c:a",
        "pcm_s16le",
        str(narration),
    )
    with ProjectStore.create(tmp_path / "Проект", "Демо") as store:
        snapshot = _snapshot(store, film, narration)
        working = tmp_path / "Рабочий пакет"
        portable = tmp_path / "Переносимый пакет"
        for directory in (working, portable):
            is_portable = directory == portable
            handles = 3 if is_portable else 0
            result = publish_resolve(
                store,
                snapshot,
                directory,
                portable=is_portable,
                handle_frames=handles,
            )
            assert (result.id, result.version_id, result.clips) == (
                snapshot.id,
                snapshot.version_id,
                snapshot.clips,
            )
            assert result.settings["warnings"] == snapshot.settings["warnings"]
            assert result.handle_frames == handles
            assert all(path.is_file() and path.is_relative_to(directory) for path in result.paths)
            _check_xml(directory, is_portable)
            assert _pcm(directory / "voice.wav") == _pcm(narration) * 3
            assert len(list((directory / "media" / "takes").glob("*.wav"))) == 3
            assert _stream(directory / "voice.wav")["duration_ts"] == 72_072
            (placeholder,) = (directory / "media" / "placeholders").glob("*.mov")
            assert _stream(placeholder)["nb_frames"] == "12"
            manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
            assert directory.name in manifest["sequence"]
            assert snapshot.id[:8] in manifest["sequence"]
            assert all((directory / item["path"]).is_file() for item in manifest["media"])
            assert str(film) not in (directory / "timeline.xml").read_text(encoding="utf-8")
            with pytest.raises(FileExistsError):
                publish_resolve(store, snapshot, directory)
        default_audio = tmp_path / "Первая звуковая дорожка"
        movie = store.get_media()
        assert movie is not None
        store.set_media(replace(movie, selected_audio_track=None))
        publish_resolve(store, snapshot, default_audio)
        assert store.list_exports(snapshot.version_id) == []

    (first_audio,) = (default_audio / "media" / "films").glob("*.wav")
    tone = _pcm(first_audio)[12_000:24_000]
    assert sum(a <= 0 < b for a, b in pairwise(tone)) == 55

    (full_picture,) = (working / "media" / "films").glob("*.mov")
    (full_audio,) = (working / "media" / "films").glob("*.wav")
    assert _stream(full_picture)["nb_frames"] == "72"
    assert _stream(full_picture)["r_frame_rate"] == str(RATE)
    assert _stream(full_audio)["duration_ts"] == 144_144
    samples = _pcm(full_audio)
    assert not any(samples[:5900])
    assert not any(samples[-10_000:])
    # 880 Hz, with no -12 dB applied to PCM.
    tone = samples[12_000:24_000]
    assert sum(a <= 0 < b for a, b in pairwise(tone)) == 220
    assert max(tone) >= 4000

    cuts = portable / "media" / "cuts"
    sizes = {path.stem: int(_stream(path)["nb_frames"]) for path in cuts.glob("*.mov")}
    assert sizes == {"clip-0001": 16, "clip-0003": 16}
    for wav in cuts.glob("*.wav"):
        assert _stream(wav)["duration_ts"] == 32_032
    assert _pcm(cuts / "clip-0001-a2.wav") == samples[:32_032]
    assert not any(_pcm(cuts / "clip-0003-a2.wav"))
    moved = portable.rename(tmp_path / "Перемещённый пакет")
    manifest = json.loads((moved / "manifest.json").read_text(encoding="utf-8"))
    assert all((moved / item["path"]).is_file() for item in manifest["media"])


def test_working_links_compatible_movie_with_embedded_timecode(tmp_path: Path) -> None:
    film = tmp_path / "Исходник #2.mov"
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=s=320x180:r={RATE}",
        "-frames:v",
        "24",
        "-threads:v",
        "2",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-timecode",
        "01:02:03:04",
        str(film),
    )
    with ProjectStore.create(tmp_path / "Проект", "Демо") as store:
        asset = link_movie(store, probe_movie(film))
        version = store.create_version("Черновик", frame_rate=Fraction(25))
        block = ScriptBlock(version_id=version.id, order=0, text="Проба")
        store.save_block(block)
        clip = TimelineClip(
            version_id=version.id,
            block_id=block.id,
            track="V1",
            media_id=asset.id,
            timeline=FrameInterval(0, 25),
            source=SourceInterval(0, 1_001_000),
        )
        snapshot = ExportSnapshot(
            version_id=version.id, frame_rate=version.frame_rate, clips=(clip,)
        )
        destination = tmp_path / "Пакет"
        publish_resolve(store, snapshot, destination)
    xml = ET.parse(destination / "timeline.xml")
    assert xml.findtext(".//clipitem/end") == "25"
    assert xml.findtext(".//clipitem/out") == "24"
    assert xml.findtext(".//clipitem/file/pathurl") == film.as_uri()
    assert xml.findtext(".//clipitem/file/timecode/string") == "01:02:03:04"
    assert not list(destination.rglob("*.mov"))


def test_publication_never_replaces_racing_destination(tmp_path: Path, monkeypatch) -> None:
    from movierecap.export import resolve

    destination = tmp_path / "Пакет"
    with ProjectStore.create(tmp_path / "Проект", "Демо") as store:
        version = store.create_version("Черновик")
        snapshot = ExportSnapshot(version_id=version.id, frame_rate=version.frame_rate, clips=())
        write_xml = resolve.write_xml

        def reserve_destination(*args, **kwargs):
            write_xml(*args, **kwargs)
            destination.mkdir()

        monkeypatch.setattr(resolve, "write_xml", reserve_destination)
        with pytest.raises(FileExistsError):
            publish_resolve(store, snapshot, destination)
    assert not list(destination.iterdir())
    assert not list(tmp_path.glob(".resolve-*"))


def _pixel_colors(path: Path) -> list[tuple[int, int, int]]:
    rgb = subprocess.check_output(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(path),
            "-vf",
            "scale=1:1",
            "-frames:v",
            "4",
            "-pix_fmt",
            "rgb24",
            "-threads:v",
            "1",
            "-f",
            "rawvideo",
            "-",
        ],
        timeout=30,
    )
    return list(struct.iter_unpack("BBB", rgb))


def test_portable_seek_mixed_rate_and_original_fingerprint(tmp_path: Path) -> None:
    film = tmp_path / "Длинный фильм.mkv"
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "color=c=red:s=320x180:r=25:d=9",
        "-f",
        "lavfi",
        "-i",
        r"aevalsrc=if(gte(n\,345600)\,0.2\,0):s=48000:d=9",
        "-vf",
        "drawbox=c=green:t=fill:enable='gte(n,178)',drawbox=c=blue:t=fill:enable='gte(n,180)'",
        "-af",
        "asetnsamples=n=1920",
        "-g",
        "25",
        "-threads:v",
        "2",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "pcm_s16le",
        "-output_ts_offset",
        "5",
        str(film),
    )
    with ProjectStore.create(tmp_path / "Проект", "Демо") as store:
        asset = replace(probe_movie(film).asset, id="Исходник № 7")
        store.set_media(asset)
        version = store.create_version("Разная частота", frame_rate=RATE)
        block = ScriptBlock(version_id=version.id, order=0, text="Проба")
        store.save_block(block)
        picture = TimelineClip(
            version_id=version.id,
            block_id=block.id,
            track="V1",
            media_id=asset.id,
            timeline=FrameInterval(0, 10),
            source=SourceInterval(7_200_000, 7_600_000),
        )
        audio = replace(picture, track="A2", id="Связанный звук")
        snapshot = ExportSnapshot(
            version_id=version.id,
            frame_rate=version.frame_rate,
            clips=(picture, audio),
        )
        package = tmp_path / "Использованный диапазон"
        result = publish_resolve(store, snapshot, package, portable=True, handle_frames=2)
        assert all(
            path.is_relative_to(package) and asset.id not in str(path) for path in result.paths
        )

        invalid = replace(picture, timeline=FrameInterval(0, 12))
        invalid_snapshot = replace(
            snapshot,
            clips=(invalid, replace(audio, timeline=invalid.timeline)),
        )
        with pytest.raises(ValueError, match="Длительность плана"):
            publish_resolve(store, invalid_snapshot, tmp_path / "Неверная скорость", portable=True)
        assert not (tmp_path / "Неверная скорость").exists()

        with film.open("ab") as original:
            original.write(b"changed")
        with pytest.raises(MediaError, match="не совпадает"):
            publish_resolve(store, snapshot, tmp_path / "Подмена")
        assert not (tmp_path / "Подмена").exists()

    video = package / "media" / "cuts" / "clip-0001.mov"
    stream = _stream(video)
    assert stream["nb_frames"] == "14"
    assert stream["r_frame_rate"] == "25/1"
    assert [max(range(3), key=color.__getitem__) for color in _pixel_colors(video)] == [1, 1, 2, 2]
    samples = _pcm(video.with_name("clip-0001-a2.wav"))
    assert len(samples) == 26_880
    boundary = next(index for index, sample in enumerate(samples) if sample > 6000)
    assert boundary == 3840
    xml = ET.parse(package / "timeline.xml")
    assert xml.findtext(".//clipitem/in") == "2"
    assert xml.findtext(".//clipitem/out") == "12"
    assert xml.findtext(".//clipitem/end") == "10"
