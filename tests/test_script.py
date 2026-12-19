import sqlite3
from contextlib import closing
from dataclasses import replace
from importlib.resources import files
from pathlib import Path

import pytest

from movierecap.contracts import FrameInterval, SampleInterval, ScriptBlock, Take, TimelineClip
from movierecap.project import ProjectStore, migrations
from movierecap.project.schema import APPLICATION_ID
from movierecap.script import apply_import, preview_import, resolve_import, script_path


@pytest.fixture
def author(tmp_path):
    with ProjectStore.create(tmp_path, "Проект") as store:
        yield store, store.create_version("Версия").id, tmp_path / "Мой сценарий.md"


def _preview(author, markdown):
    store, version, path = author
    path.write_text(markdown, encoding="utf-8")
    return preview_import(store, version, path)


def _import(author, markdown):
    preview = _preview(author, markdown)
    apply_import(author[0], preview)
    return preview.blocks


def _take(store, block, *, number=1, selected=True):
    take = Take(
        version_id=block.version_id,
        block_id=block.id,
        number=number,
        original_path=Path(f"Дубль {number}.wav"),
        sample_count=48_000,
        sample_rate=48_000,
        selected=selected,
        recorded_text=block.text,
        text_version=block.text_version,
    )
    store.save_take(take)
    return take


def _seconds(block):
    return [(v.start_us / 1_000_000, v.end_us / 1_000_000) for v in block.source_intervals]


def test_parses_obsidian_blocks_and_keeps_source_file_unchanged(author):
    store, version, path = author
    markdown = """---
title: Блокнот
---
# Заголовок

**Режиссёр:** Режиссёр

| Имя | Роль |
|---|---|
| А | Б |

Текст ещё без отметки.

## Заход
> **Кадры:** 00:31–00:35 → 00:04-00:06 → пустая комната (с 00:20).

Первый **абзац** [[комната|захода]].

> **Реакция:** удивление | весь фильм

Второй абзац.

## 00:20–00:25 — Глава
Живой текст %% служебное %% здесь.

**00:21.** Врезка.

Ещё текст в главе.

## Другая глава
С **00:28** — пошёл дождь.

Идёт дождь.

## Новая глава
**00:31** Теперь сухо.

**00:35** Последний абзац.

> **Финал:** не читать эту подсказку.

**Для сверки:** [ссылка](https://example.com)
"""
    preview = _preview(author, markdown)
    assert script_path(store, version) is None
    assert store.list_blocks(version) == []
    assert [block.text for block in preview.blocks] == [
        "Текст ещё без отметки.",
        "Первый абзац захода.",
        "Второй абзац.",
        "Живой текст здесь.",
        "Врезка.",
        "Ещё текст в главе.",
        "пошёл дождь.",
        "Идёт дождь.",
        "Теперь сухо.",
        "Последний абзац.",
    ]
    assert [block.is_intro for block in preview.blocks] == [False, True, True] + [False] * 7
    assert [_seconds(block) for block in preview.blocks] == [
        [],
        [(31, 35), (4, 6), (20, 25)],
        [(31, 35), (4, 6), (20, 25)],
        [(20, 25)],
        [(21, 25)],
        [(20, 25)],
        [(28, 31)],
        [(28, 31)],
        [(31, 35)],
        [],
    ]
    assert "Реакция" in preview.blocks[2].notes
    assert "Реакция" not in preview.blocks[1].notes
    assert "Финал" in preview.blocks[-1].notes
    assert any("00:35" in warning for warning in preview.warnings)
    content = path.read_bytes()
    apply_import(store, preview)
    assert script_path(store, version) == Path(path.name)
    assert store.list_blocks(version) == list(preview.blocks)
    assert path.read_bytes() == content


def test_warns_about_invalid_intervals_and_in_phrase_markers(author):
    preview = _preview(author, "## 00:50–00:40\n\n**00:62** Тут на **00:20** пауза.\n")
    assert preview.blocks[0].text == "Тут на 00:20 пауза."
    assert not preview.blocks[0].source_intervals
    assert {warning.split(": ")[0] for warning in preview.warnings} == {"Строка 1", "Строка 3"}


def test_standalone_chained_marks_and_note_before_heading(author):
    preview = _preview(
        author,
        "> Юмор: короткая пауза\n\n"
        "## Сцена\n\n"
        "**00:10–00:12 → 00:04–00:05 → с 00:20**\n\n"
        "Три фрагмента.\n\n"
        "## 00:25 Следующая сцена\n\n"
        "Дальше.\n",
    )
    first, second = preview.blocks
    assert _seconds(first) == [(10, 12), (4, 5), (20, 25)]
    assert "Юмор: короткая пауза" in first.notes
    assert not _seconds(second)
    assert any("00:25" in warning for warning in preview.warnings)


def test_notes_and_timestamps_keep_accepted_take_after_reopen(author):
    store, version, path = author
    (old,) = _import(author, "# Заход\n\n**00:10–00:15** Открылась дверь.\n")
    take = _take(store, old)
    store.save_block(replace(old, is_intro=False))

    preview = _preview(author, "# Заход\n\n**00:11–00:16** Открылась дверь.\n\n> Тихий звук.\n")
    (new,) = preview.blocks
    assert new.id == old.id
    assert new.text_version == old.text_version
    assert new.is_intro is False
    assert _seconds(new) == [(11, 16)]
    assert "Тихий звук" in new.notes
    assert not any("озвучку" in change for change in preview.changes)
    apply_import(store, preview)

    with ProjectStore.open(store.directory) as reopened:
        assert reopened.list_blocks(version) == [new]
        assert reopened.list_takes(version) == [take]
        assert reopened.resolve_path(script_path(reopened, version)) == path
        assert not preview_import(reopened, version, path).changes


def test_moves_and_timed_text_revision_keep_block_ids_and_takes(author):
    store, version, _ = author
    first, second = _import(author, "**00:10–00:15** Старый текст.\n\n**00:20–00:25** Другой.")
    take = _take(store, first)

    preview = _preview(
        author,
        "Ещё один абзац.\n\n**00:20–00:25** Другой.\n\n**00:10–00:15** Новая реплика.",
    )
    new, moved_second, edited_first = preview.blocks
    assert new.id not in {first.id, second.id}
    assert moved_second == second
    assert edited_first.id == first.id and edited_first.text_version == first.text_version + 1
    assert any("Перенос" in change for change in preview.changes)
    assert any("Проверьте озвучку" in change for change in preview.changes)
    apply_import(store, preview)
    assert store.list_takes(version) == [take]


def test_archived_duplicate_cannot_be_confused_with_active_repeat(author):
    store, version, _ = author
    one = "**00:10–00:15** Одинаковая фраза.\n"
    two = "**00:20–00:25** Одинаковая фраза.\n"
    first, second = _import(author, f"{one}\n{two}")
    first_take, second_take = _take(store, first), _take(store, second, number=2)
    voice = TimelineClip(
        version_id=version,
        block_id=second.id,
        track="A1",
        timeline=FrameInterval(0, 24),
        take_id=second_take.id,
        source_samples=SampleInterval(0, 48_000),
    )
    store.save_clip(voice)
    assert _import(author, one) == (first,)
    assert store.list_blocks(version, archived=True) == [second]
    assert store.list_takes(version) == [first_take]
    assert store.list_takes(version, second.id) == [second_take]
    assert store.list_clips(version) == []
    assert store.list_clips(version, archived=True) == [voice]

    preview = _preview(author, two)
    (ambiguity,) = preview.ambiguities
    assert {candidate.block.id for candidate in ambiguity.candidates} == {first.id, second.id}
    assert preview.blocks[0].id not in {first.id, second.id}
    assert any(
        "совпадает временная метка" in candidate.reason for candidate in ambiguity.candidates
    )
    resolved = resolve_import(preview, {ambiguity.block_id: second.id})
    assert resolved.blocks == (replace(second, order=0),)
    apply_import(store, resolved)
    assert store.list_blocks(version, archived=True) == [first]
    assert store.list_takes(version) == [second_take]
    assert store.list_clips(version) == [voice]


def test_unresolved_duplicate_creates_new_block_and_preserves_old_take(author):
    store, version, _ = author
    original = "Повтор.\n\nПовтор.\n"
    first, second = _import(author, original)
    take = _take(store, first)
    assert _preview(author, original).blocks == (first, second)

    preview = _preview(author, "Повтор.\n")
    assert len(preview.ambiguities) == 1
    chosen_new = resolve_import(preview, {preview.ambiguities[0].block_id: None})
    assert not chosen_new.ambiguities
    apply_import(store, chosen_new)
    assert store.list_blocks(version)[0].id not in {first.id, second.id}
    assert store.list_takes(version) == []
    assert store.list_takes(version, first.id) == [take]


def test_stale_file_and_database_are_rejected_without_partial_changes(author):
    store, version, path = author
    first, second = _import(author, "Первая фраза.\n\nВторая фраза.")
    preview = _preview(author, "Вторая фраза.")
    path.write_text("Перезаписан", encoding="utf-8")
    with pytest.raises(ValueError, match="Файл сценария изменился"):
        apply_import(store, preview)
    assert store.list_blocks(version) == [first, second]

    preview = _preview(author, "Вторая фраза.")
    with ProjectStore.open(store.directory) as other:
        take = _take(other, first, selected=False)
    with pytest.raises(ValueError, match="Версия сценария изменилась"):
        apply_import(store, preview)
    assert store.list_takes(version) == [take]
    assert store.list_blocks(version, archived=True) == []

    preview = preview_import(store, version, path)
    with ProjectStore.open(store.directory) as other:
        other.select_take(version, first.id, take.id)
    with pytest.raises(ValueError, match="Версия сценария изменилась"):
        apply_import(store, preview)
    assert store.list_takes(version) == [replace(take, selected=True)]
    assert store.list_blocks(version) == [first, second]
    assert store.list_blocks(version, archived=True) == []


def test_copy_preserves_snapshot_and_archive_but_imports_are_version_local(author):
    store, version, path = author
    first, second = _import(author, "Один.\n\nДва.")
    take = _take(store, first)
    _import(author, "Два.")
    copy = store.copy_version(version, "Копия").id
    assert script_path(store, copy) == script_path(store, version)
    assert not preview_import(store, copy, path).changes
    assert store.list_blocks(copy, archived=True) == [replace(first, version_id=copy)]
    assert store.list_takes(copy, first.id) == [replace(take, version_id=copy)]

    path.write_text("Один.\n\nДва.", encoding="utf-8")
    preview = preview_import(store, copy, path)
    resolved = resolve_import(preview, {preview.ambiguities[0].block_id: first.id})
    apply_import(store, resolved)
    assert store.list_blocks(copy) == [replace(block, version_id=copy) for block in (first, second)]
    assert store.list_blocks(version) == [replace(second, order=0)]


def test_failed_apply_rolls_back_archiving_and_block_updates(author):
    store, version, path = author
    first, second = _import(author, "**00:10–00:12** Первый.\n\nВторой.")
    take = _take(store, second)
    preview = _preview(author, "**00:10–00:12** Исправленный.")
    with closing(sqlite3.connect(store.directory / ProjectStore.DATABASE_NAME)) as connection:
        connection.execute(
            """CREATE TRIGGER fail_binding BEFORE UPDATE ON script_imports
               BEGIN SELECT RAISE(ABORT, 'test binding error'); END"""
        )
        with pytest.raises(sqlite3.IntegrityError, match="test binding error"):
            apply_import(store, preview)
        assert store.list_blocks(version) == [first, second]
        assert store.list_blocks(version, archived=True) == []
        assert store.list_takes(version) == [take]
        assert script_path(store, version) == Path(path.name)
        connection.execute("DROP TRIGGER fail_binding")

    apply_import(store, preview)
    assert store.list_blocks(version) == list(preview.blocks)
    assert store.list_blocks(version, archived=True) == [second]


def test_migrates_a03_database_with_unbound_script(tmp_path):
    database = tmp_path / ProjectStore.DATABASE_NAME
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.executescript(
            files(migrations).joinpath("001_initial.sql").read_text(encoding="utf-8")
        )
        connection.execute(f"PRAGMA application_id = {APPLICATION_ID}")
        connection.execute("PRAGMA user_version = 1")
        connection.execute("INSERT INTO film_project (id, title) VALUES ('p', 'Project')")
        connection.execute("INSERT INTO recap_versions VALUES ('v', 'p', 'Version', NULL, 24, 1)")
        connection.execute(
            "INSERT INTO script_blocks VALUES ('v', 'b', 0, 'Реплика.', '', '[]', 3, 0)"
        )

    path = tmp_path / "script.md"
    with ProjectStore.open(tmp_path) as store:
        block = ScriptBlock(version_id="v", order=0, id="b", text="Реплика.", text_version=3)
        assert script_path(store, "v") is None
        assert store.list_blocks("v") == [block]
        take = _take(store, block)
        path.write_text("**00:12–00:16** Реплика.", encoding="utf-8")
        preview = preview_import(store, "v", path)
        apply_import(store, preview)
        assert store.list_blocks("v") == list(preview.blocks)
        assert preview.blocks[0].id == "b"
        assert preview.blocks[0].text_version == 3
        assert store.list_takes("v") == [take]
