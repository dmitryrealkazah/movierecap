import sqlite3
from contextlib import closing
from importlib.resources import files
from pathlib import Path

from movierecap.project import ProjectStore, migrations


def test_opening_first_wave_project_preserves_script_and_accepted_take(tmp_path: Path):
    database = tmp_path / ProjectStore.DATABASE_NAME
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.executescript(
            files(migrations).joinpath("001_initial.sql").read_text(encoding="utf-8")
        )
        connection.execute("PRAGMA user_version = 1")
        connection.execute("PRAGMA application_id = 0x4D525354")
        connection.execute("INSERT INTO film_project (id, title) VALUES ('film', 'Старый проект')")
        connection.execute(
            "INSERT INTO recap_versions (id, project_id, title, fps_num, fps_den)"
            " VALUES ('ver', 'film', 'Версия 1', 24, 1)"
        )
        connection.execute(
            "INSERT INTO script_blocks (version_id, id, position, text, notes, source_intervals,"
            " text_version, is_intro) VALUES ('ver', 'paragraph', 0, 'Старый текст.', '', '[]', 1, 0)"
        )
        connection.execute(
            "INSERT INTO takes (version_id, block_id, id, number, original_path, sample_count,"
            " sample_rate, selected) VALUES"
            " ('ver', 'paragraph', 'take', 1, 'записи/мой голос.wav', 48000, 48000, 1)"
        )

    with ProjectStore.open(tmp_path) as store:
        assert store.project.title == "Старый проект"
        (block,) = store.list_blocks("ver")
        (take,) = store.list_takes("ver", block.id)
        assert block.id == "paragraph" and block.text == "Старый текст."
        assert take.id == "take" and take.selected
        assert store.resolve_path(take.original_path) == tmp_path / "записи" / "мой голос.wav"
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] >= 2
