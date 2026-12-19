import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from movierecap.demo_media import generate_media
from movierecap.media import frame_png, link_movie, probe_movie
from movierecap.project import ProjectStore
from movierecap.script import apply_import, preview_import
from movierecap.takes import accept_take, import_wav, needs_review, total_voice_samples


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
    reason="Проверка рабочих материалов требует FFmpeg и ffprobe",
)
def test_materials_can_be_imported_updated_and_reopened(tmp_path: Path):
    sources = tmp_path / "Исходные материалы"
    sources.mkdir()
    generate_media(sources)
    film = sources / "film.mkv"
    script = sources / "Пересказ.md"
    script.write_text(
        "# Вступление\n\nЭто вступление без метки.\n\n"
        "## 00:00:03–00:00:06 — Красный\n\nЭкран красный.\n",
        encoding="utf-8",
    )
    project_dir = tmp_path / "Рабочий проект"
    with ProjectStore.create(project_dir, "Входные материалы") as store:
        version = store.create_version("Без юмора")
        media = link_movie(store, probe_movie(film))
        assert media.selected_audio_track == 2
        assert frame_png(film, 3_000_000).startswith(b"\x89PNG\r\n\x1a\n")

        apply_import(store, preview_import(store, version.id, script))
        intro, body = store.list_blocks(version.id)
        assert intro.text == "Это вступление без метки."
        assert body.source_intervals[0].start_us == 3_000_000
        take = accept_take(store, import_wav(store, version.id, body.id, sources / "take-1.wav"))
        assert total_voice_samples(store, version.id) == 96_000
        assert not needs_review(take, body)

        script.write_text(
            "# Вступление\n\nЭто вступление без метки.\n\n"
            "## 00:00:03–00:00:06 — Красный\n\nЭкран стал красным.\n",
            encoding="utf-8",
        )
        apply_import(store, preview_import(store, version.id, script))
        copy = store.copy_version(version.id, "С юмором")
        replacement = import_wav(store, copy.id, body.id, sources / "take-2.wav")
        accept_take(store, replacement)
        assert total_voice_samples(store, version.id) == 96_000
        assert total_voice_samples(store, copy.id) == 144_000

    moved = film.rename(sources / "Фильм переехал.mkv")
    with ProjectStore.open(project_dir) as store:
        assert link_movie(store, probe_movie(moved)).id == media.id
        assert store.resolve_path(store.get_media().path) == moved
        updated = store.list_blocks(version.id)[1]
        assert updated.id == body.id and updated.text == "Экран стал красным."
        (old_take,) = store.list_takes(version.id, body.id)
        assert old_take.id == take.id and old_take.selected
        assert needs_review(old_take, updated)

        script.write_text("# Вступление\n\nЭто вступление без метки.\n", encoding="utf-8")
        apply_import(store, preview_import(store, version.id, script))
        with pytest.raises(ValueError, match="архив"):
            store.save_take(replace(old_take, id="late", number=2, selected=False))
        assert store.list_takes(version.id, body.id) == [old_take]
        assert total_voice_samples(store, version.id) == 0
