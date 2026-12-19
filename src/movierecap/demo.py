"""Самодостаточный синтетический проект для проверки Studio."""

import hashlib
import wave
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

from .contracts import MediaAsset, MediaTrack, ScriptBlock, Shot, SourceInterval, Take
from .demo_media import generate_media
from .project import ProjectStore

_BLOCKS = (
    ("00:00:00", "Синий кадр открывает короткий тест.", 0, 3),
    ("00:00:03", "На третьей секунде цвет кадра меняется на красный.", 3, 6),
    ("00:00:06", "Затем появляются зелёный и фиолетовый планы.", 6, 12),
)


def create_demo(directory: Path) -> Path:
    """Создать демопроект в новой папке; пользовательские файлы не заменяются."""
    directory = directory.absolute()
    if directory.exists():
        raise FileExistsError(f"Папка уже существует: {directory}")
    directory.parent.mkdir(parents=True, exist_ok=True)

    with TemporaryDirectory(prefix=".movierecap-", dir=directory.parent) as scratch:
        staging = Path(scratch)
        generate_media(staging)
        _save_project(staging)
        # Публикуем базу последней: только с этого момента проект можно открыть.
        files = sorted(staging.iterdir(), key=lambda path: path.name == ProjectStore.DATABASE_NAME)
        directory.mkdir()
        published: list[Path] = []
        try:
            for path in files:
                published.append(path.rename(directory / path.name))
        except OSError:
            for path in published:
                path.unlink()
            directory.rmdir()
            raise
    return directory


def _save_project(staging: Path) -> None:
    script = "# Проверка склеек\n\n" + "\n\n".join(
        f"**{time}** {text}" for time, text, _, _ in _BLOCKS
    )
    (staging / "scenario.md").write_text(script + "\n", encoding="utf-8")
    film_path = Path("film.mkv")
    with (staging / film_path).open("rb") as stream:
        fingerprint = hashlib.file_digest(stream, "sha256").hexdigest()

    film = MediaAsset(
        path=film_path,
        fingerprint=fingerprint,
        duration_us=12_000_000,
        frame_rate=Fraction(24),
        tracks=(
            MediaTrack(index=0, kind="video", codec="h264"),
            MediaTrack(index=1, kind="audio", language="eng", codec="pcm_s16le"),
            MediaTrack(index=2, kind="audio", language="rus", codec="pcm_s16le"),
        ),
        selected_audio_track=2,
    )
    with ProjectStore.create(staging, "Контрольный фильм") as project:
        project.set_media(film)
        for start in range(0, 12, 3):
            project.save_shot(
                Shot(
                    film_id=film.id,
                    interval=SourceInterval(start * 1_000_000, (start + 3) * 1_000_000),
                    source="demo",
                )
            )
        version = project.create_version("Проверка склеек")
        for order, (_, text, start, end) in enumerate(_BLOCKS):
            block = ScriptBlock(
                version_id=version.id,
                order=order,
                text=text,
                source_intervals=(SourceInterval(start * 1_000_000, end * 1_000_000),),
            )
            project.save_block(block)
            path = Path(f"take-{order + 1}.wav")
            with wave.open(str(staging / path), "rb") as recording:
                take = Take(
                    version_id=version.id,
                    block_id=block.id,
                    number=1,
                    original_path=path,
                    sample_count=recording.getnframes(),
                    sample_rate=recording.getframerate(),
                    selected=True,
                    recorded_text=text,
                    text_version=block.text_version,
                )
            project.save_take(take)
