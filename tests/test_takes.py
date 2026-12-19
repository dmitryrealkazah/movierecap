import shutil
import sqlite3
import subprocess
import wave
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier

import pytest

from movierecap.contracts import ScriptBlock, Take
from movierecap.demo import create_demo
from movierecap.project import ProjectStore
from movierecap.takes import (
    accept_take,
    import_wav,
    needs_review,
    playback_path,
    total_voice_samples,
)

requires_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="Для импорта нужен FFmpeg")


@pytest.fixture
def project(tmp_path):
    with ProjectStore.create(tmp_path / "Проект с озвучкой", "Фильм") as store:
        version = store.create_version("Версия")
        first = ScriptBlock(version_id=version.id, order=0, text="Первый абзац.")
        second = ScriptBlock(version_id=version.id, order=1, text="Второй абзац.", text_version=4)
        store.save_block(first)
        store.save_block(second)
        yield store, first, second


def _write_wav(path: Path, rate: int, frames: int, *, channels: int = 1, width: int = 2):
    with wave.open(str(path), "wb") as audio:
        audio.setparams((channels, width, rate, 0, "NONE", "not compressed"))
        audio.writeframes(b"\x01" * (channels * width * frames))


@requires_ffmpeg
def test_import_and_replace_second_take(project, tmp_path):
    store, first, second = project
    version_id = first.version_id
    source = tmp_path / "Старая стереозапись 24 бит.wav"
    _write_wav(source, 44_100, 8_820, channels=2, width=3)
    original_bytes = source.read_bytes()

    intro = import_wav(store, version_id, first.id, source)
    assert not intro.selected
    assert total_voice_samples(store, version_id) == 0
    accept_take(store, intro)
    old = accept_take(store, import_wav(store, version_id, second.id, source))
    assert total_voice_samples(store, version_id) == 19_200

    replacement_path = tmp_path / "Новый дубль.wav"
    _write_wav(replacement_path, 32_000, 9_600)
    replacement_bytes = replacement_path.read_bytes()
    new = import_wav(store, version_id, second.id, replacement_path)
    assert (old.number, new.number) == (1, 2)
    assert (new.recorded_text, new.text_version) == (second.text, second.text_version)
    assert store.list_takes(version_id, second.id) == [old, new]
    assert total_voice_samples(store, version_id) == 19_200

    accepted = accept_take(store, new)
    assert accepted.selected
    assert total_voice_samples(store, version_id) == 24_000
    assert source.read_bytes() == original_bytes
    assert replacement_path.read_bytes() == replacement_bytes
    assert not old.original_path.is_absolute()
    assert store.resolve_path(old.original_path).read_bytes() == original_bytes
    assert store.resolve_path(new.original_path).read_bytes() == replacement_bytes

    with ProjectStore.open(store.directory) as reopened:
        assert reopened.list_takes(version_id, second.id) == [
            replace(old, selected=False),
            accepted,
        ]
        for take, frames in [(old, 9_600), (accepted, 14_400)]:
            with wave.open(str(playback_path(reopened, take)), "rb") as audio:
                assert (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) == (
                    1,
                    2,
                    48_000,
                )
                assert audio.getnframes() == take.sample_count == frames
                assert take.sample_rate == 48_000


@requires_ffmpeg
def test_a03_demo_takes_play_without_processed_path(tmp_path):
    directory = create_demo(tmp_path / "Демопроект")
    with ProjectStore.open(directory) as store:
        (version,) = store.list_versions()
        blocks = {block.id: block for block in store.list_blocks(version.id)}
        assert total_voice_samples(store, version.id) == 432_000
        for take in store.list_takes(version.id):
            assert take.processed_path is None
            assert playback_path(store, take) == directory / take.original_path
            assert playback_path(store, take).is_file()
            assert not needs_review(take, blocks[take.block_id])


def test_review_tracks_spoken_text_and_block_identity(project):
    store, first, second = project
    take = Take(
        version_id=first.version_id,
        block_id=first.id,
        number=1,
        original_path=Path("legacy.wav"),
        sample_count=4_410,
        sample_rate=44_100,
        recorded_text=first.text,
        text_version=first.text_version,
    )
    store.save_take(take)
    assert total_voice_samples(store, first.version_id) == 0
    accept_take(store, take)
    assert total_voice_samples(store, first.version_id) == 4_800
    assert not needs_review(take, replace(first, order=1, notes="Другие кадры"))
    assert needs_review(take, replace(first, text="Новый текст."))
    assert needs_review(take, replace(second, text=first.text))
    assert needs_review(replace(take, recorded_text=None), first)


def test_accept_take_preserves_metadata_updated_by_another_connection(project):
    store, first, _ = project
    stale = Take(
        version_id=first.version_id,
        block_id=first.id,
        number=1,
        original_path=Path("legacy.wav"),
        sample_count=4_800,
        sample_rate=48_000,
    )
    store.save_take(stale)
    updated = replace(stale, processed_path=Path("processed.wav"), sample_count=4_600)
    with ProjectStore.open(store.directory) as worker:
        worker.save_take(updated)
        assert accept_take(store, stale) == replace(updated, selected=True)
        assert worker.list_takes(first.version_id, first.id) == [replace(updated, selected=True)]


@requires_ffmpeg
@pytest.mark.parametrize("kind", ["invalid", "empty", "truncated"])
def test_bad_wav_leaves_no_take_or_files(project, tmp_path, kind):
    store, first, _ = project
    source = tmp_path / "Битая запись.wav"
    if kind == "invalid":
        source.write_bytes(b"not a WAV")
    else:
        _write_wav(source, 48_000, 0 if kind == "empty" else 4_800)
        if kind == "truncated":
            source.write_bytes(source.read_bytes()[:45])
    original_bytes = source.read_bytes()

    with pytest.raises(ValueError, match="WAV"):
        import_wav(store, first.version_id, first.id, source)
    assert store.list_takes(first.version_id) == []
    assert not list((store.directory / "takes").iterdir())
    assert source.read_bytes() == original_bytes


def test_missing_ffmpeg_leaves_no_take_or_files(project, tmp_path, monkeypatch):
    store, first, _ = project
    source = tmp_path / "input.wav"
    _write_wav(source, 48_000, 4_800)
    monkeypatch.setenv("PATH", str(tmp_path))

    with pytest.raises(RuntimeError, match="FFmpeg"):
        import_wav(store, first.version_id, first.id, source)
    assert store.list_takes(first.version_id) == []
    assert not list((store.directory / "takes").iterdir())


def test_ffmpeg_timeout_removes_partial_output(project, tmp_path, monkeypatch):
    store, first, _ = project
    source = tmp_path / "Долгая обработка.wav"
    _write_wav(source, 48_000, 4_800)

    def time_out(command, *, cwd, timeout, **kwargs):
        assert 0 < timeout <= 120
        (cwd / command[-1]).write_bytes(b"partial output")
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(subprocess, "run", time_out)
    with pytest.raises(RuntimeError, match=r"FFmpeg не успел.*Долгая обработка\.wav"):
        import_wav(store, first.version_id, first.id, source)
    assert store.list_takes(first.version_id) == []
    assert not list((store.directory / "takes").iterdir())


@requires_ffmpeg
def test_save_failure_removes_published_audio(project, tmp_path, monkeypatch):
    store, first, _ = project
    source = tmp_path / "input.wav"
    _write_wav(source, 48_000, 4_800)

    def fail_save(take):
        assert playback_path(store, take).is_file()
        raise sqlite3.OperationalError("save failed")

    monkeypatch.setattr(store, "save_take", fail_save)
    with pytest.raises(sqlite3.OperationalError, match="save failed"):
        import_wav(store, first.version_id, first.id, source)
    assert store.list_takes(first.version_id) == []
    assert not list((store.directory / "takes").iterdir())


@requires_ffmpeg
def test_interrupt_after_commit_preserves_audio(project, tmp_path, monkeypatch):
    store, first, _ = project
    source = tmp_path / "input.wav"
    _write_wav(source, 48_000, 4_800)
    save_take = store.save_take

    def interrupt_after_commit(take):
        save_take(take)
        raise KeyboardInterrupt("after commit")

    monkeypatch.setattr(store, "save_take", interrupt_after_commit)
    with pytest.raises(KeyboardInterrupt, match="after commit"):
        import_wav(store, first.version_id, first.id, source)
    with ProjectStore.open(store.directory) as reopened:
        (take,) = reopened.list_takes(first.version_id, first.id)
        assert reopened.resolve_path(take.original_path).read_bytes() == source.read_bytes()
        assert playback_path(reopened, take).is_file()


@requires_ffmpeg
def test_unconfirmed_save_preserves_audio_and_original_error(project, tmp_path, monkeypatch):
    store, first, _ = project
    source = tmp_path / "input.wav"
    _write_wav(source, 48_000, 4_800)
    save_error = sqlite3.OperationalError("save outcome unknown")

    def fail_list(*args):
        raise sqlite3.OperationalError("cannot read takes")

    def fail_save(take):
        monkeypatch.setattr(store, "list_takes", fail_list)
        raise save_error

    monkeypatch.setattr(store, "save_take", fail_save)
    with pytest.raises(sqlite3.OperationalError) as error:
        import_wav(store, first.version_id, first.id, source)
    assert error.value is save_error
    (published,) = (store.directory / "takes").iterdir()
    assert len(list(published.glob("*.wav"))) == 2


@requires_ffmpeg
def test_repeated_take_number_collisions_stop_and_remove_audio(project, tmp_path, monkeypatch):
    store, first, _ = project
    source = tmp_path / "input.wav"
    _write_wav(source, 48_000, 4_800)
    collision = sqlite3.IntegrityError("number already used")
    collision.sqlite_errorcode = sqlite3.SQLITE_CONSTRAINT_UNIQUE
    attempts = 0

    def collide(take):
        nonlocal attempts
        attempts += 1
        assert attempts <= 5, "Import did not stop retrying"
        raise collision

    monkeypatch.setattr(store, "save_take", collide)
    with pytest.raises(sqlite3.IntegrityError) as error:
        import_wav(store, first.version_id, first.id, source)
    assert error.value is collision
    assert attempts == 5
    assert store.list_takes(first.version_id) == []
    assert not list((store.directory / "takes").iterdir())


@requires_ffmpeg
def test_concurrent_imports_get_distinct_numbers(project, tmp_path, monkeypatch):
    store, first, _ = project
    source = tmp_path / "input.wav"
    _write_wav(source, 48_000, 4_800)
    both_ready = Barrier(2, timeout=10)
    save_take = ProjectStore.save_take

    def save_with_race(connection, take):
        if take.number == 1:
            both_ready.wait()
        save_take(connection, take)

    def import_in_background():
        with ProjectStore.open(store.directory) as connection:
            return import_wav(connection, first.version_id, first.id, source)

    monkeypatch.setattr(ProjectStore, "save_take", save_with_race)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(import_in_background) for _ in range(2)]
        imported = sorted((future.result() for future in futures), key=lambda take: take.number)
    assert [take.number for take in imported] == [1, 2]
    assert imported == store.list_takes(first.version_id, first.id)
    assert all(playback_path(store, take).is_file() for take in imported)
