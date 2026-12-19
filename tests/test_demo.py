import shutil
from pathlib import Path

import pytest

from movierecap import demo
from movierecap.cli import main
from movierecap.demo import create_demo
from movierecap.project import ProjectStore


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="Для демопроекта нужен FFmpeg")
def test_demo_creates_movable_project(tmp_path: Path):
    directory = tmp_path / "Проект с пробелами"
    assert main(["demo", str(directory)]) == 0
    directory = directory.rename(tmp_path / "Проект переехал")

    with ProjectStore.open(directory) as store:
        media = store.get_media()
        assert media is not None
        assert media.selected_audio_track == 2
        assert store.resolve_path(media.path).is_file()
        assert len(store.list_shots(media.id)) == 4
        (version,) = store.list_versions()
        blocks = store.list_blocks(version.id)
        takes = {take.block_id: take for take in store.list_takes(version.id)}
        assert len(blocks) == len(takes) == 3
        assert [takes[block.id].sample_count for block in blocks] == [96_000, 144_000, 192_000]
        assert all(
            take.selected and store.resolve_path(take.original_path).is_file()
            for take in takes.values()
        )
    assert "**00:00:06**" in (directory / "scenario.md").read_text(encoding="utf-8")


def test_existing_directory_is_untouched(tmp_path: Path):
    existing = tmp_path / "Мой проект"
    existing.mkdir()
    user_file = existing / "notes.md"
    user_file.write_text("Мои заметки", encoding="utf-8")
    with pytest.raises(FileExistsError):
        create_demo(existing)
    assert list(existing.iterdir()) == [user_file]
    assert user_file.read_text(encoding="utf-8") == "Мои заметки"


def test_generation_failure_does_not_publish_partial_project(tmp_path: Path, monkeypatch):
    def fail_after_first_file(staging: Path):
        (staging / "film.mkv").touch()
        raise RuntimeError("прерван FFmpeg")

    monkeypatch.setattr(demo, "generate_media", fail_after_first_file)
    with pytest.raises(RuntimeError, match="прерван FFmpeg"):
        create_demo(tmp_path / "Новый проект")
    assert not list(tmp_path.iterdir())
