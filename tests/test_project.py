import sqlite3
from contextlib import closing
from dataclasses import replace
from fractions import Fraction
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest

from movierecap.contracts import (
    ExportSnapshot,
    FrameInterval,
    Job,
    MediaAsset,
    MediaTrack,
    SampleInterval,
    ScriptBlock,
    Shot,
    SourceInterval,
    Take,
    TimelineClip,
    TranscriptSegment,
)
from movierecap.project import ProjectStore
from movierecap.project.paths import check_project_path


def test_project_round_trip_from_path_with_cyrillic_and_spaces(tmp_path):
    directory = tmp_path / "Проекты #1" / "Первый пересказ"
    fps = Fraction(24_000, 1_001)
    asset = MediaAsset(
        path=Path("исходники/Наш фильм.mkv"),
        fingerprint="demo-film",
        duration_us=12_000_000,
        start_us=-42_000,
        frame_rate=fps,
        variable_frame_rate=True,
        tracks=(
            MediaTrack(index=0, kind="video", codec="h264"),
            MediaTrack(index=1, kind="audio", language="eng"),
            MediaTrack(index=2, kind="audio", language="rus", title="Русская дорожка"),
        ),
        selected_audio_track=2,
    )
    first_interval = SourceInterval(9_000_000, 10_000_000)
    second_interval = SourceInterval(0, 2_000_000)
    with ProjectStore.create(directory, "Тестовый фильм") as store:
        assert store.get_media() is None
        store.set_media(asset)
        project = store.project
        version = store.create_version("Без юмора", frame_rate=fps)
        intro = ScriptBlock(
            version_id=version.id,
            order=0,
            text="Начинаем с конца.",
            notes="Показать кадры в исходном порядке подсказок.",
            source_intervals=(first_interval, second_interval),
            text_version=2,
            is_intro=True,
        )
        ending = ScriptBlock(version_id=version.id, order=1, text="Затем возвращаемся.")
        store.save_block(ending)
        store.save_block(intro)
        take = Take(
            version_id=version.id,
            block_id=intro.id,
            number=1,
            original_path=Path("записи/Вступление 1.wav"),
            processed_path=tmp_path / "Обработанный дубль.wav",
            sample_count=96_000,
            sample_rate=48_000,
            selected=True,
            recorded_text=intro.text,
            text_version=intro.text_version,
        )
        store.save_take(take)
        shot = Shot(
            film_id=asset.id,
            interval=first_interval,
            source="ручная разметка",
            thumbnail_path=Path("кэш/Кадр 001.png"),
        )
        segment = TranscriptSegment(
            film_id=asset.id, interval=second_interval, text="Здравствуйте!", source="субтитры"
        )
        store.save_shot(shot)
        store.save_transcript_segment(segment)
        video = TimelineClip(
            version_id=version.id,
            block_id=intro.id,
            track="V1",
            media_id=asset.id,
            source=first_interval,
            timeline=FrameInterval(0, 24),
            locked=True,
        )
        voice = TimelineClip(
            version_id=version.id,
            block_id=intro.id,
            track="A1",
            take_id=take.id,
            source_samples=SampleInterval(0, 96_000),
            timeline=FrameInterval(0, 48),
        )
        store.save_clip(video)
        store.save_clip(voice)
        exported = ExportSnapshot(
            version_id=version.id,
            frame_rate=fps,
            clips=(video, voice),
            paths=(Path("выпуски/Черновик.xml"),),
            handle_frames=24,
            settings={"режим": "рабочий"},
        )
        store.save_export(exported)
        job = Job(
            operation="shot-detection",
            inputs={"film": asset.id},
            parameters={"thresholds": [10, 20]},
            model_version="v1",
            progress=1.0,
            state="done",
            result={"shots": [shot.id]},
        )
        store.save_job(job)

    with ProjectStore.open(directory) as store:
        assert store.project == project
        assert store.project.film_id == asset.id
        assert store.get_media() == asset
        assert store.resolve_path(asset.path) == directory / asset.path
        assert store.resolve_path(take.processed_path) == take.processed_path
        assert store.list_versions() == [version]
        assert store.list_blocks(version.id) == [intro, ending]
        assert store.list_takes(version.id) == [take]
        assert store.list_shots(asset.id) == [shot]
        assert store.list_transcript_segments(asset.id) == [segment]
        assert store.list_clips(version.id) == [voice, video]
        assert store.list_exports(version.id) == [exported]
        assert store.list_jobs() == [job]


def test_version_copy_and_delete_isolate_edit_and_keep_shared_files(tmp_path):
    directory = tmp_path / "Один фильм"
    with ProjectStore.create(directory, "Фильм") as store:
        asset = MediaAsset(
            path=Path("Фильм.mkv"),
            fingerprint="film",
            duration_us=8_000_000,
            frame_rate=Fraction(24),
        )
        store.set_media(asset)
        shot = Shot(film_id=asset.id, interval=SourceInterval(0, 4_000_000), source="demo")
        store.save_shot(shot)
        first = store.create_version("Первый")
        block = ScriptBlock(version_id=first.id, order=0, text="Авторский текст")
        store.save_block(block)
        take = Take(
            version_id=first.id,
            block_id=block.id,
            number=1,
            original_path=Path("Первый дубль.wav"),
            sample_count=48_000,
            sample_rate=48_000,
            selected=True,
        )
        store.save_take(take)
        voice = TimelineClip(
            version_id=first.id,
            block_id=block.id,
            track="A1",
            take_id=take.id,
            source_samples=SampleInterval(0, 48_000),
            timeline=FrameInterval(0, 24),
        )
        video = TimelineClip(
            version_id=first.id,
            block_id=block.id,
            track="V1",
            media_id=asset.id,
            source=SourceInterval(0, 1_000_000),
            timeline=FrameInterval(0, 24),
        )
        store.save_clip(voice)
        store.save_clip(video)
        original_export = ExportSnapshot(
            version_id=first.id,
            frame_rate=first.frame_rate,
            clips=(video, voice),
            paths=(Path("Монтаж.xml"),),
        )
        store.save_export(original_export)

        second = store.copy_version(first.id, "Второй")
        assert second.source_version_id == first.id
        assert store.list_exports(second.id) == []
        assert store.list_blocks(second.id) == [replace(block, version_id=second.id)]
        assert store.list_takes(second.id) == [replace(take, version_id=second.id)]
        assert store.list_clips(second.id) == [
            replace(clip, version_id=second.id) for clip in (voice, video)
        ]
        store.save_block(replace(block, version_id=second.id, text="Другой текст"))
        replacement = replace(
            take,
            version_id=second.id,
            id="replacement",
            number=2,
            original_path=Path("Новый дубль.wav"),
        )
        store.save_take(replacement)
        store.save_clip(replace(voice, version_id=second.id, take_id=replacement.id))
        store.save_clip(
            replace(
                video,
                version_id=second.id,
                source=SourceInterval(2_000_000, 3_000_000),
                locked=True,
            )
        )
        assert [item.selected for item in store.list_takes(second.id)] == [False, True]
        assert store.list_blocks(first.id) == [block]
        assert store.list_takes(first.id) == [take]
        assert store.list_clips(first.id) == [voice, video]
        store.save_job(Job(operation="draft", version_id=second.id))
        shared_job = Job(operation="film-analysis")
        store.save_job(shared_job)
        files = (asset.path, take.original_path, replacement.original_path, *original_export.paths)
        for path in files:
            store.resolve_path(path).write_bytes(b"untouched")
        store.delete_version(second.id)

    with ProjectStore.open(directory) as store:
        assert store.list_versions() == [first]
        assert store.list_blocks(second.id) == store.list_takes(second.id) == []
        assert store.list_clips(second.id) == []
        assert store.list_blocks(first.id) == [block]
        assert store.list_takes(first.id) == [take]
        assert store.list_clips(first.id) == [voice, video]
        assert store.list_exports(first.id) == [original_export]
        assert store.list_jobs() == [shared_job]
        assert store.get_media() == asset
        assert store.list_shots(asset.id) == [shot]
        assert all(store.resolve_path(path).read_bytes() == b"untouched" for path in files)


def test_foreign_keys_and_failed_selection_leave_state_unchanged(tmp_path):
    with ProjectStore.create(tmp_path, "Проект") as store:
        version = store.create_version("Версия")
        other = store.create_version("Другая версия")
        block = ScriptBlock(version_id=version.id, order=0, text="Привет")
        store.save_block(block)
        take = Take(
            version_id=version.id,
            block_id=block.id,
            number=1,
            original_path=Path("дубль.wav"),
            sample_count=48_000,
            sample_rate=48_000,
            selected=True,
        )
        store.save_take(take)

        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            store.save_take(replace(take, version_id=other.id))
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            store.save_take(replace(take, id="duplicate-number"))

        assert store.list_takes(version.id) == [take]
        assert store.list_takes(other.id) == []


def test_create_does_not_overwrite_existing_project(tmp_path):
    with pytest.raises(FileNotFoundError):
        ProjectStore.open(tmp_path)
    with ProjectStore.create(tmp_path, "Первый") as store:
        project = store.project
    with pytest.raises(FileExistsError):
        ProjectStore.create(tmp_path, "Второй")
    with ProjectStore.open(tmp_path) as store:
        assert store.project == project


def test_film_relink_preserves_identity_and_existing_shot_bounds(tmp_path):
    with ProjectStore.create(tmp_path, "Проект") as store:
        asset = MediaAsset(
            id="original-film",
            path=Path("Фильм.mkv"),
            fingerprint="original",
            duration_us=10_000_000,
            frame_rate=Fraction(24),
        )
        store.set_media(asset)
        shot = Shot(film_id=asset.id, interval=SourceInterval(0, 8_000_000), source="demo")
        store.save_shot(shot)

        with pytest.raises(ValueError, match="new media ID"):
            store.set_media(replace(asset, fingerprint="different"))
        with pytest.raises(ValueError, match="stored source interval"):
            store.set_media(replace(asset, duration_us=7_999_999))
        with pytest.raises(ValueError, match="film duration"):
            store.save_shot(replace(shot, interval=SourceInterval(0, 10_000_001)))
        assert store.get_media() == asset
        assert store.list_shots(asset.id) == [shot]

        relinked = replace(asset, path=Path("Перемещённый фильм.mkv"), duration_us=8_000_000)
        store.set_media(relinked)
        assert store.get_media() == relinked
        other = replace(asset, id="other-film", fingerprint="different")
        store.set_media(other)
        assert store.get_media() == other
        assert store.get_media(asset.id) == relinked
        assert store.list_shots(asset.id) == [shot]


def test_clip_source_and_take_updates_respect_stored_bounds(tmp_path):
    with ProjectStore.create(tmp_path, "Проект") as store:
        asset = MediaAsset(
            path=Path("Фильм.mkv"),
            fingerprint="demo",
            duration_us=10_000_000,
            frame_rate=Fraction(24),
        )
        store.set_media(asset)
        version = store.create_version("Версия")
        block = ScriptBlock(version_id=version.id, order=0, text="Привет")
        other_block = ScriptBlock(version_id=version.id, order=1, text="Пока")
        store.save_block(block)
        store.save_block(other_block)
        video = TimelineClip(
            version_id=version.id,
            block_id=block.id,
            track="V1",
            timeline=FrameInterval(0, 24),
            media_id=asset.id,
            source=SourceInterval(9_000_000, 10_000_000),
        )
        store.save_clip(video)
        with pytest.raises(ValueError, match="stored source interval"):
            store.set_media(replace(asset, duration_us=9_999_999))
        with pytest.raises(ValueError, match="film duration"):
            store.save_clip(replace(video, source=SourceInterval(9_000_000, 10_000_001)))
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            store.save_clip(replace(video, media_id="missing"))
        assert store.get_media() == asset
        assert store.list_clips(version.id) == [video]

        take = Take(
            version_id=version.id,
            block_id=block.id,
            number=1,
            original_path=Path("озвучка.wav"),
            sample_count=96_000,
            sample_rate=48_000,
        )
        store.save_take(take)
        selected = replace(take, id="selected", number=2, selected=True)
        store.save_take(selected)
        voice = TimelineClip(
            version_id=version.id,
            block_id=block.id,
            track="A1",
            timeline=video.timeline,
            take_id=take.id,
            source_samples=SampleInterval(0, 48_000),
        )
        store.save_clip(voice)
        with pytest.raises(ValueError, match="take sample count"):
            store.save_clip(replace(voice, source_samples=SampleInterval(0, 96_001)))
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            store.save_clip(replace(voice, block_id=other_block.id))
        with pytest.raises(ValueError, match="stored narration clip"):
            store.save_take(replace(take, sample_count=47_999, selected=True))
        assert store.list_clips(version.id) == [voice, video]
        assert store.list_takes(version.id) == [take, selected]

        trimmed = replace(take, sample_count=48_000)
        store.save_take(trimmed)
        assert store.list_takes(version.id) == [trimmed, selected]


def test_paths_keep_portable_relatives_and_require_relink_for_foreign_absolute_paths(tmp_path):
    foreign = (
        PurePosixPath("/медиа/Фильм.mkv")
        if isinstance(tmp_path, PureWindowsPath)
        else PureWindowsPath(r"C:\медиа\Фильм.mkv")
    )
    relative = PureWindowsPath(r"Записи\Первый дубль.wav")
    with ProjectStore.create(tmp_path, "Проект") as store:
        asset = MediaAsset(
            path=foreign,
            fingerprint="demo",
            duration_us=10_000_000,
            frame_rate=Fraction(24),
        )
        store.set_media(asset)
        version = store.create_version("Версия")
        block = ScriptBlock(version_id=version.id, order=0, text="Текст")
        store.save_block(block)
        take = Take(
            version_id=version.id,
            block_id=block.id,
            number=1,
            original_path=relative,
            processed_path=foreign,
            sample_count=48_000,
            sample_rate=48_000,
        )
        store.save_take(take)
        snapshot = ExportSnapshot(
            version_id=version.id,
            frame_rate=version.frame_rate,
            clips=(),
            paths=(relative, foreign),
        )
        store.save_export(snapshot)

    with closing(sqlite3.connect(tmp_path / ProjectStore.DATABASE_NAME)) as connection:
        assert connection.execute("SELECT original_path FROM takes").fetchone()[0] == (
            "Записи/Первый дубль.wav"
        )
    with ProjectStore.open(tmp_path) as store:
        assert store.get_media() == asset
        saved = store.list_takes(version.id)[0]
        assert saved.original_path == Path("Записи/Первый дубль.wav")
        assert saved.processed_path == foreign
        assert store.list_exports(version.id)[0].paths == (saved.original_path, foreign)
        assert store.resolve_path(saved.original_path) == tmp_path / "Записи" / "Первый дубль.wav"
        with pytest.raises(ValueError, match="relink"):
            store.resolve_path(foreign)
        with pytest.raises(ValueError, match="relink"):
            store.resolve_path(PureWindowsPath("C:relative.wav"))
        relinked = replace(asset, path=Path("Копия.mkv"))
        store.set_media(relinked)
        assert store.get_media() == relinked
        assert store.resolve_path(relinked.path) == tmp_path / "Копия.mkv"


@pytest.mark.parametrize(
    "unc",
    [
        PureWindowsPath(r"\\wsl.localhost\Debian\Проект"),
        PureWindowsPath(r"\\?\UNC\wsl.localhost\Debian\Проект"),
    ],
)
def test_unc_project_path_explains_local_disk_requirement(unc):
    with pytest.raises(OSError, match="локальном диске"):
        check_project_path(unc)
    if isinstance(Path(), PureWindowsPath):
        with pytest.raises(OSError, match="локальном диске"):
            ProjectStore.create(Path(unc), "Проект")
        with pytest.raises(OSError, match="локальном диске"):
            ProjectStore.open(Path(unc))
