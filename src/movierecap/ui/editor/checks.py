"""Issues shared by the review queue and the export page."""

import shutil
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryFile

from movierecap import application
from movierecap.contracts import ExportSnapshot, ScriptBlock, Take, TimelineClip
from movierecap.project import ProjectStore
from movierecap.takes import needs_review, playback_path


@dataclass(frozen=True, slots=True)
class Issue:
    text: str
    block_id: str | None = None
    clip_id: str | None = None
    blocking: bool = False
    review: bool = True
    destination: bool = False


def read_draft(store: ProjectStore, version_id: str) -> ExportSnapshot:
    return store.read_timeline_snapshot(lambda: application._exportable_snapshot(store, version_id))


def _readable(path: Path) -> bool:
    if not path.is_file():
        return False
    with path.open("rb") as stream:
        return bool(stream.read(1))


def issues_for(
    store: ProjectStore, blocks: list[ScriptBlock], takes: list[Take], clips: list[TimelineClip]
) -> list[Issue]:
    accepted = {take.block_id: take for take in takes if take.selected}
    video: dict[str, list[TimelineClip]] = {block.id: [] for block in blocks}
    for clip in clips:
        if clip.track == "V1":
            video[clip.block_id].append(clip)
    assets = {}
    issues = []
    for block in blocks:
        label = f"Абзац {block.order + 1}"
        take = accepted.get(block.id)
        if take is None or take.sample_count <= 0:
            issues.append(Issue(f"{label}: нет принятого дубля", block.id, blocking=True))
        else:
            try:
                available = _readable(playback_path(store, take))
            except (OSError, ValueError):
                available = False
            if not available:
                issues.append(Issue(f"{label}: файл дубля недоступен", block.id, blocking=True))
            elif needs_review(take, block):
                issues.append(
                    Issue(f"{label}: текст изменился, проверьте озвучку", block.id, review=False)
                )
        for clip in video[block.id]:
            media_id = clip.media_id
            if media_id is None:
                issues.append(Issue(f"{label}: нет плана, будет заглушка", block.id, clip.id))
                continue
            if media_id not in assets:
                try:
                    media = store.get_media(media_id)
                    assets[media_id] = (
                        None
                        if media and _readable(store.resolve_path(media.path))
                        else "файл фильма недоступен"
                    )
                except (KeyError, OSError, ValueError):
                    assets[media_id] = "файл фильма недоступен"
            if assets[media_id]:
                issues.append(Issue(f"{label}: {assets[media_id]}", block.id, clip.id, True))
    return issues


def destination_space(
    destination: Path, snapshot: ExportSnapshot | None
) -> tuple[int, Issue | None]:
    """Check that a new release can be created, with room for at least its PCM narration."""
    parent = destination.parent
    if destination.exists() or destination.is_symlink():
        return 0, Issue(
            "Выберите новую папку выпуска: эта уже существует.", blocking=True, destination=True
        )
    try:
        with TemporaryFile(dir=parent):
            pass
        free = shutil.disk_usage(parent).free
    except OSError as exc:
        return 0, Issue(
            f"Папка выпуска недоступна для записи: {exc}", blocking=True, destination=True
        )
    if snapshot is not None:
        frames = max((clip.timeline.end_frame for clip in snapshot.clips), default=0)
        # The package always contains the individual A1 clips and the joined voice.wav.
        voice_bytes = int(frames / snapshot.frame_rate * 48_000 * 2 * 2)
        if free < voice_bytes:
            return free, Issue(
                "На диске не хватает места даже для озвучки.", blocking=True, destination=True
            )
    return free, None
