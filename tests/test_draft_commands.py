import shutil
import sqlite3
import wave
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname
from xml.etree import ElementTree

import pytest

from movierecap import application
from movierecap.cli import main
from movierecap.contracts import (
    ExportSnapshot,
    FrameInterval,
    MediaAsset,
    ScriptBlock,
    SourceInterval,
    TimelineClip,
)
from movierecap.project import ProjectStore


def test_rebuild_keeps_previous_draft_if_second_clip_is_invalid(tmp_path: Path):
    with ProjectStore.create(tmp_path, "Проект") as store:
        version = store.create_version("Черновик")
        block = ScriptBlock(version_id=version.id, order=0, text="Проба.")
        store.save_block(block)
        media = MediaAsset(
            path=Path("film.mkv"), fingerprint="test", duration_us=3_000_000, frame_rate=Fraction(24)
        )
        store.set_media(media)
        original = TimelineClip(
            version_id=version.id,
            block_id=block.id,
            track="V1",
            timeline=FrameInterval(0, 24),
            media_id=media.id,
            source=SourceInterval(0, 1_000_000),
        )
        store.save_clip(original)
        new = replace(original, id="replacement", source=SourceInterval(1_000_000, 2_000_000))
        invalid = replace(
            original,
            id="invalid",
            timeline=FrameInterval(24, 48),
            source=SourceInterval(3_000_000, 4_000_000),
        )
        snapshot = ExportSnapshot(
            version_id=version.id, frame_rate=version.frame_rate, clips=(new, invalid)
        )
        with pytest.raises(ValueError, match="film duration"):
            store.rebuild_timeline(version.id, lambda: snapshot)
        assert store.list_clips(version.id) == [original]

        locked = replace(original, locked=True)
        store.save_clip(locked)
        changed = replace(
            snapshot,
            clips=(replace(locked, source=SourceInterval(1_000_000, 2_000_000)),),
        )
        with pytest.raises(ValueError, match="закреплённый источник"):
            store.rebuild_timeline(version.id, lambda: changed)
        assert store.list_clips(version.id) == [locked]

        shifted = replace(locked, timeline=FrameInterval(24, 48))
        assert store.rebuild_timeline(
            version.id, lambda: replace(snapshot, clips=(shifted,))
        ).clips == (shifted,)
        assert store.list_clips(version.id) == [shifted]


def test_export_failure_does_not_replace_saved_timeline(tmp_path: Path, monkeypatch):
    from movierecap.export import resolve

    with ProjectStore.create(tmp_path / "Проект", "Проект") as store:
        version = store.create_version("Версия")
        block = ScriptBlock(version_id=version.id, order=0, text="Проба.")
        store.save_block(block)
        previous = TimelineClip(
            version_id=version.id, block_id=block.id, track="V1", timeline=FrameInterval(0, 24)
        )
        store.save_clip(previous)
        snapshot = ExportSnapshot(
            version_id=version.id,
            frame_rate=version.frame_rate,
            clips=(replace(previous, timeline=FrameInterval(0, 48)),),
        )
        monkeypatch.setattr(application, "_assemble_snapshot", lambda *_: snapshot)
        destination = tmp_path / "Пакет"

        def fail(*_args, **_kwargs):
            raise OSError("нет места")

        monkeypatch.setattr(resolve, "publish_resolve", fail)
        with pytest.raises(OSError, match="нет места"):
            application.export_resolve(store, version.id, destination)
        assert store.list_clips(version.id) == [previous]
        assert not store.list_exports(version.id)
        assert not destination.exists()

        def publish(*_args, **_kwargs):
            destination.mkdir()
            (destination / "timeline.xml").touch()
            return snapshot

        def fail_history(_snapshot):
            raise sqlite3.OperationalError("база занята")

        monkeypatch.setattr(resolve, "publish_resolve", publish)
        monkeypatch.setattr(store, "save_export", fail_history)
        with pytest.raises(RuntimeError, match="Пакет доступен"):
            application.export_resolve(store, version.id, destination)
        assert (destination / "timeline.xml").is_file()
        assert store.list_clips(version.id) == [previous]


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
    reason="Для сквозной сборки пакетов нужны ffmpeg и ffprobe",
)
def test_cli_saves_draft_and_both_resolve_packages(tmp_path: Path):
    project_dir = tmp_path / "Демо с пробелами"
    assert main(["demo", str(project_dir)]) == 0
    with ProjectStore.open(project_dir) as store:
        (version,) = store.list_versions()
        intro, _, _ = store.list_blocks(version.id)
        store.save_block(replace(intro, source_intervals=()))

    assert main(["timeline", str(project_dir)]) == 0
    working = tmp_path / "01 — рабочий"
    portable = tmp_path / "02 — переносимый"
    assert main(["export-resolve", str(project_dir), str(working)]) == 0
    assert (
        main(
            ["export-resolve", str(project_dir), str(portable), "--portable", "--handle-frames", "12"]
        )
        == 0
    )

    sequences = []
    for package in (working, portable):
        root = ElementTree.parse(package / "timeline.xml").getroot()
        assert root.tag == "xmeml"
        sequence = root.find(".//sequence")
        assert sequence is not None
        assert int(sequence.findtext("duration") or 0) == 216
        assert len(sequence.findall("./media/audio/track[1]/clipitem")) == 3
        picture = sequence.findall("./media/video/track/clipitem")
        film_sound = sequence.findall("./media/audio/track[2]/clipitem")
        assert [
            (clip.findtext("start"), clip.findtext("end"))
            for clip in picture
        ] == [("0", "48"), ("48", "120"), ("120", "216")]
        assert [
            (clip.findtext("start"), clip.findtext("end"))
            for clip in film_sound
        ] == [("48", "120"), ("120", "216")]
        sequences.append(sequence.findtext("name"))
        with wave.open(str(package / "voice.wav"), "rb") as voice:
            assert voice.getframerate() == 48_000
            assert voice.getnframes() == 432_000
    assert sequences[0] and sequences[1] and sequences[0] != sequences[1]

    with ProjectStore.open(project_dir) as store:
        assert len(store.list_exports(version.id)) == 2
        assert store.list_exports(version.id)[1].handle_frames == 12
        gaps = [clip for clip in store.list_clips(version.id) if clip.track == "V1" and not clip.source]
        assert [clip.timeline for clip in gaps] == [FrameInterval(0, 48)]

    preserved = (working / "timeline.xml").read_bytes()
    with pytest.raises(SystemExit) as error:
        main(["export-resolve", str(project_dir), str(working)])
    assert error.value.code == 1
    assert (working / "timeline.xml").read_bytes() == preserved

    urls = ElementTree.parse(portable / "timeline.xml").findall(".//pathurl")
    assert urls
    files = [
        Path(url2pathname(urlsplit(element.text or "").path)).relative_to(portable)
        for element in urls
    ]
    (project_dir / "film.mkv").rename(project_dir / "исходник недоступен.mkv")
    moved = portable.rename(tmp_path / "Экспорт переехал")
    assert all((moved / file).is_file() for file in files)
