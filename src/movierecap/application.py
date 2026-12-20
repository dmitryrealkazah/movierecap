"""Use cases shared by the command line and the desktop editor."""

import sqlite3
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from .contracts import ExportSnapshot, FrameInterval, RecapVersion, TimelineClip
from .export.control import check_cancelled
from .export.inputs import ExportInputs
from .project import ProjectStore


def choose_version(store: ProjectStore, selector: str | None) -> RecapVersion:
    versions = store.list_versions()
    if not versions:
        raise ValueError("В проекте ещё нет версии пересказа.")
    if selector is None:
        if len(versions) == 1:
            return versions[0]
        labels = ", ".join(f"{version.title} ({version.id})" for version in versions)
        raise ValueError(f"Укажите --version: {labels}")
    for version in versions:
        if version.id == selector:
            return version
    matches = [version for version in versions if version.title == selector]
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise ValueError(f"Название «{selector}» неоднозначно. Укажите ID версии.")
    raise ValueError(f"Версия «{selector}» не найдена.")


def _assemble_snapshot(store: ProjectStore, version_id: str) -> ExportSnapshot:
    from .timeline import assemble

    result = assemble(store, version_id)
    return replace(
        result.snapshot,
        settings={**result.snapshot.settings, "warnings": list(result.warnings)},
    )


def build_draft(store: ProjectStore, version_id: str) -> ExportSnapshot:
    return store.rebuild_timeline(version_id, lambda: _assemble_snapshot(store, version_id))


def _voice_geometry(clips: tuple[TimelineClip, ...]) -> tuple[tuple[str, FrameInterval], ...]:
    return tuple((clip.block_id, clip.timeline) for clip in clips if clip.track == "A1")


def _with_voice(
    clips: tuple[TimelineClip, ...], source: tuple[TimelineClip, ...]
) -> tuple[TimelineClip, ...]:
    voice = {clip.block_id: clip for clip in source if clip.track == "A1"}
    return tuple(voice[clip.block_id] if clip.track == "A1" else clip for clip in clips)


def _exportable_snapshot(
    store: ProjectStore, version_id: str, *, require_current: bool = False
) -> ExportSnapshot:
    rebuilt = _assemble_snapshot(store, version_id)
    saved = tuple(store.list_clips(version_id))
    if not saved:
        return rebuilt
    if _voice_geometry(saved) != _voice_geometry(rebuilt.clips):
        if require_current:
            raise ValueError("Озвучка изменила границы абзацев. Сначала пересоберите черновик.")
        return replace(rebuilt, settings={**rebuilt.settings, "needs_rebuild": True})
    saved = _with_voice(saved, rebuilt.clips)

    block_numbers = {block.id: block.order + 1 for block in store.list_blocks(version_id)}
    gaps = [
        f"Абзац {block_numbers[clip.block_id]}: пробел V1 на кадрах "
        f"[{clip.timeline.start_frame}, {clip.timeline.end_frame})."
        for clip in saved
        if clip.track == "V1" and clip.source is None
    ]
    return replace(rebuilt, clips=saved, settings={**rebuilt.settings, "warnings": gaps})


def preview_draft(
    store: ProjectStore,
    version_id: str,
    destination: Path,
    *,
    interval: FrameInterval | None = None,
    cancel: Callable[[], bool] | None = None,
    edit: dict | None = None,
) -> Path:
    from .export.render import render_preview

    def snapshot() -> tuple[ExportSnapshot, ExportInputs]:
        draft = _exportable_snapshot(store, version_id)
        if edit is not None:
            from .timeline.edit import edit_clip

            trial = edit_clip(store, version_id, **edit, commit=False)
            if _voice_geometry(trial.before) != _voice_geometry(draft.clips):
                raise ValueError("Озвучка изменилась. Пересоберите черновик перед примеркой.")
            draft = replace(draft, clips=_with_voice(trial.after, draft.clips))
        return draft, ExportInputs.capture(store, draft)

    check_cancelled(cancel)
    draft, inputs = store.read_timeline_snapshot(snapshot)
    return render_preview(inputs, draft, destination, cancel=cancel, interval=interval)


def export_resolve(
    store: ProjectStore,
    version_id: str,
    destination: Path,
    *,
    portable: bool = False,
    handle_frames: int = 0,
    include_preview: bool = False,
    cancel: Callable[[], bool] | None = None,
) -> ExportSnapshot:
    from .export.resolve import publish_resolve

    if handle_frames < 0 or (handle_frames and not portable):
        raise ValueError("Запас кадров допустим только для переносимого пакета.")
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"Папка экспорта уже существует: {destination}")
    check_cancelled(cancel)

    def snapshot() -> tuple[ExportSnapshot, ExportInputs]:
        draft = replace(
            _exportable_snapshot(store, version_id, require_current=True), id=uuid4().hex
        )
        return draft, ExportInputs.capture(store, draft)

    draft, inputs = store.read_timeline_snapshot(snapshot)

    def preview(path: Path) -> Path:
        from .export.render import render_preview

        return render_preview(inputs, draft, path, cancel=cancel)

    exported = publish_resolve(
        inputs,
        draft,
        destination,
        portable=portable,
        handle_frames=handle_frames,
        preview=preview if include_preview else None,
        cancel=cancel,
    )
    try:
        store.save_export(exported)
    except sqlite3.Error as exc:
        raise RuntimeError(
            f"Пакет доступен в «{destination.absolute()}», "
            f"но не удалось добавить его в историю проекта: {exc}"
        ) from exc
    return exported
