import json
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from xml.etree import ElementTree

import pytest

from movierecap.application import build_draft, export_resolve, preview_draft
from movierecap.cli import main
from movierecap.contracts import FrameInterval
from movierecap.demo import create_demo
from movierecap.export import ExportCancelled
from movierecap.project import ProjectStore

pytestmark = pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
    reason="Сквозной тест проверочного MP4 требует FFmpeg",
)


def test_preview_is_published_with_its_xml_and_keeps_draft(tmp_path: Path):
    project_dir = create_demo(tmp_path / "Проект с озвучкой")
    assert main(["timeline", str(project_dir)]) == 0
    with ProjectStore.open(project_dir) as store:
        (version,) = store.list_versions()
        original = store.list_clips(version.id)

    package = tmp_path / "Оба формата"
    assert main(["export-resolve", str(project_dir), str(package), "--include-preview"]) == 0
    manifest = json.loads((package / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["preview"] == "preview.mp4"
    movie = package / manifest["preview"]
    metadata = json.loads(
        subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(movie)], timeout=15
        )
    )
    video, audio = metadata["streams"]
    sequence = ElementTree.parse(package / manifest["timeline"]).find("sequence")
    assert (video["codec_name"], video["width"], video["height"]) == ("h264", 1920, 1080)
    assert audio["codec_name"] == "aac"
    assert int(video["nb_frames"]) == int(sequence.findtext("duration")) == 216
    assert abs(float(video["duration"]) - float(audio["duration"])) <= 1 / 24
    with ProjectStore.open(project_dir) as store:
        assert store.list_clips(version.id) == original
        (saved,) = store.list_exports(version.id)
        assert saved.id == manifest["snapshot_id"]
        assert movie in saved.paths


def test_cancelled_preview_does_not_publish_partial_package(tmp_path: Path, monkeypatch):
    from movierecap.export import render

    def cancelled_after_writing(store, snapshot, path, **kwargs):
        assert (path.parent / "timeline.xml").is_file()
        path.write_bytes(b"partial output")
        raise ExportCancelled("Экспорт отменён.")

    monkeypatch.setattr(render, "render_preview", cancelled_after_writing)
    project_dir = create_demo(tmp_path / "Проект")
    with ProjectStore.open(project_dir) as store:
        (version,) = store.list_versions()
        destination = tmp_path / "Отменённый пакет"
        with pytest.raises(ExportCancelled):
            export_resolve(store, version.id, destination, include_preview=True)
        assert not destination.exists()
        assert not store.list_exports(version.id)
        assert all(not path.name.startswith(".resolve-") for path in tmp_path.iterdir())


def test_candidate_preview_uses_manual_source_without_saving_it(tmp_path: Path, monkeypatch):
    from movierecap.export import render
    from movierecap.timeline.edit import edit_clip

    snapshots = []

    def observe(store, snapshot, path, *, interval, cancel):
        assert interval == FrameInterval(0, 60)
        first = next(clip for clip in snapshot.clips if clip.track == "V1")
        assert first.source.start_us == 9_000_000
        assert first.locked
        snapshots.append(snapshot)
        return path

    monkeypatch.setattr(render, "render_preview", observe)
    with ProjectStore.open(create_demo(tmp_path / "Проект")) as store:
        (version,) = store.list_versions()
        draft = build_draft(store, version.id)
        previous = store.list_clips(version.id)
        first = next(clip for clip in draft.clips if clip.track == "V1")
        destination = tmp_path / "Примерка.mp4"
        rendered = preview_draft(
            store,
            version.id,
            destination,
            interval=FrameInterval(0, 60),
            edit={"clip_id": first.id, "source_start_us": 9_000_000},
        )
        assert rendered == destination
        assert store.list_clips(version.id) == previous

        edit_clip(store, version.id, first.id, source_start_us=9_000_000)
        preview_draft(store, version.id, destination, interval=FrameInterval(0, 60))
        assert snapshots[-1].clips == tuple(store.list_clips(version.id))


def test_xml_and_preview_keep_the_same_take_metadata(tmp_path: Path, monkeypatch):
    from movierecap.export import render, resolve

    project_dir = create_demo(tmp_path / "Проект")
    narration_items = resolve._narration_items
    with ProjectStore.open(project_dir) as store:
        (version,) = store.list_versions()
        block = store.list_blocks(version.id)[0]
        (original,) = store.list_takes(version.id, block.id)

        def finish_narration(*args, **kwargs):
            items = narration_items(*args, **kwargs)
            with ProjectStore.open(project_dir) as other:
                other.save_take(replace(original, processed_path=Path("novel.wav")))
            return items

        def capture(inputs, snapshot, path, **kwargs):
            (take,) = inputs.list_takes(version.id, block.id)
            assert take == original
            path.write_bytes(b"test MP4")
            return path

        monkeypatch.setattr(resolve, "_narration_items", finish_narration)
        monkeypatch.setattr(render, "render_preview", capture)
        export_resolve(store, version.id, tmp_path / "Пакет", include_preview=True)
        (updated,) = store.list_takes(version.id, block.id)
        assert updated.processed_path == Path("novel.wav")


def test_missing_preview_aborts_publication(tmp_path: Path, monkeypatch):
    from movierecap.export import render

    monkeypatch.setattr(render, "render_preview", lambda _inputs, _snapshot, path, **_kwargs: path)
    with ProjectStore.open(create_demo(tmp_path / "Проект")) as store:
        (version,) = store.list_versions()
        destination = tmp_path / "Неполный пакет"
        with pytest.raises(ValueError, match="preview.mp4"):
            export_resolve(store, version.id, destination, include_preview=True)
        assert not destination.exists()
        assert not store.list_exports(version.id)


def test_same_length_new_take_keeps_an_unlocked_manual_plan(tmp_path: Path, monkeypatch):
    from movierecap.export import render
    from movierecap.timeline.edit import edit_clip

    with ProjectStore.open(create_demo(tmp_path / "Проект")) as store:
        (version,) = store.list_versions()
        draft = build_draft(store, version.id)
        first = next(clip for clip in draft.clips if clip.track == "V1")
        edit_clip(store, version.id, first.id, source_start_us=9_000_000, locked=False)
        (old_take,) = store.list_takes(version.id, first.block_id)
        store.save_take(replace(old_take, id="new take", number=2))

        def verify(_inputs, snapshot, path, **_kwargs):
            clip = next(clip for clip in snapshot.clips if clip.id == first.id)
            assert not clip.locked and clip.source.start_us == 9_000_000
            assert next(clip for clip in snapshot.clips if clip.track == "A1").take_id == "new take"
            return path

        monkeypatch.setattr(render, "render_preview", verify)
        preview_draft(store, version.id, tmp_path / "preview.mp4")


def test_preview_never_overwrites_its_source_film(tmp_path: Path):
    with ProjectStore.open(create_demo(tmp_path / "Проект")) as store:
        (version,) = store.list_versions()
        source = store.resolve_path(store.get_media().path)
        data = source.read_bytes()
        with pytest.raises(ValueError, match="поверх фильма"):
            preview_draft(store, version.id, source)
        assert source.read_bytes() == data
