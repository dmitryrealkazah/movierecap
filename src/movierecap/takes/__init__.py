"""Import and select individual narration takes for script blocks."""

import shutil
import sqlite3
import subprocess
import wave
from contextlib import suppress
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from movierecap.contracts import ScriptBlock, Take
from movierecap.project import ProjectStore

__all__ = ["accept_take", "import_wav", "needs_review", "playback_path", "total_voice_samples"]

_SAMPLE_RATE = 48_000
_ORIGINAL = "original.wav"
_NORMALIZED = "normalized.wav"
_FFMPEG_TIMEOUT = 120
_SAVE_ATTEMPTS = 5


def _normalize(directory: Path, source: Path) -> int:
    command = [
        "ffmpeg",
        "-nostdin",
        "-loglevel",
        "error",
        "-xerror",
        "-n",
        "-f",
        "wav",
        "-i",
        _ORIGINAL,
        "-map",
        "0:a:0",
        "-map_metadata",
        "-1",
        "-ac",
        "1",
        "-ar",
        str(_SAMPLE_RATE),
        "-c:a",
        "pcm_s16le",
        _NORMALIZED,
    ]
    try:
        subprocess.run(
            command,
            cwd=directory,
            check=True,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            timeout=_FFMPEG_TIMEOUT,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"FFmpeg не успел обработать WAV «{source}» за {_FFMPEG_TIMEOUT} секунд."
        ) from exc
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.strip() or f"код выхода {exc.returncode}"
        raise ValueError(f"FFmpeg не смог обработать WAV «{source}»: {detail}") from exc
    except OSError as exc:
        raise RuntimeError(f"Не удалось запустить FFmpeg. Проверьте ffmpeg в PATH: {exc}") from exc

    with wave.open(str(directory / _NORMALIZED), "rb") as audio:
        sample_count = audio.getnframes()
    if not sample_count:
        raise ValueError(f"WAV «{source}» не содержит звуковых сэмплов.")
    return sample_count


def _save_new_take(store: ProjectStore, take: Take) -> Take:
    attempts_remaining = _SAVE_ATTEMPTS
    while True:
        existing = store.list_takes(take.version_id, take.block_id)
        number = max((item.number for item in existing), default=0) + 1
        take = replace(take, number=number)
        try:
            store.save_take(take)
        except sqlite3.IntegrityError as exc:
            # A concurrent import may have used this number while we saved.
            attempts_remaining -= 1
            if (
                not attempts_remaining
                or getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_CONSTRAINT_UNIQUE
            ):
                raise
        else:
            return take


def import_wav(store: ProjectStore, version_id: str, block_id: str, path: Path) -> Take:
    """Keep the original WAV and add an unaccepted mono 48 kHz PCM take.

    For background imports, open a separate ProjectStore in the calling thread.
    """
    block = next((item for item in store.list_blocks(version_id) if item.id == block_id), None)
    if block is None:
        raise KeyError(block_id)

    take_id = uuid4().hex
    relative_directory = Path("takes") / take_id
    destination = store.resolve_path(relative_directory)
    destination.parent.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix=".import-", dir=destination.parent) as scratch:
        staging = Path(scratch)
        shutil.copyfile(path, staging / _ORIGINAL)
        sample_count = _normalize(staging, path)
        take = Take(
            version_id=version_id,
            block_id=block_id,
            id=take_id,
            number=1,
            original_path=relative_directory / _ORIGINAL,
            processed_path=relative_directory / _NORMALIZED,
            sample_count=sample_count,
            sample_rate=_SAMPLE_RATE,
            recorded_text=block.text,
            text_version=block.text_version,
        )
        staging.rename(destination)
        try:
            return _save_new_take(store, take)
        except BaseException:
            # The save may have committed before it was interrupted. If the
            # database cannot confirm absence, keep the audio for recovery.
            with suppress(BaseException):
                if all(item.id != take_id for item in store.list_takes(version_id, block_id)):
                    shutil.rmtree(destination)
            raise


def accept_take(store: ProjectStore, take: Take) -> Take:
    """Select an existing take for its block without changing the other recordings."""
    return store.select_take(take.version_id, take.block_id, take.id)


def playback_path(store: ProjectStore, take: Take) -> Path:
    """Resolve the normalized copy, or the original for takes that predate normalization."""
    return store.resolve_path(take.processed_path or take.original_path)


def total_voice_samples(store: ProjectStore, version_id: str) -> int:
    """Return the accepted narration length in samples on the 48 kHz time scale."""
    samples = sum(
        Fraction(take.sample_count * _SAMPLE_RATE, take.sample_rate)
        for take in store.list_takes(version_id)
        if take.selected
    )
    # Older takes may use another rate; round the total once to avoid drift.
    return int(samples + Fraction(1, 2))


def needs_review(take: Take, block: ScriptBlock) -> bool:
    """Check that the recording still matches this paragraph's spoken text."""
    return (
        take.version_id != block.version_id
        or take.block_id != block.id
        or take.recorded_text != block.text
    )
