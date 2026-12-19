"""Use cases shared by the command line and the desktop editor."""

import sqlite3
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from .contracts import ExportSnapshot, RecapVersion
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


def export_resolve(
    store: ProjectStore,
    version_id: str,
    destination: Path,
    *,
    portable: bool = False,
    handle_frames: int = 0,
) -> ExportSnapshot:
    from .export.resolve import publish_resolve

    if handle_frames < 0 or (handle_frames and not portable):
        raise ValueError("Запас кадров допустим только для переносимого пакета.")
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"Папка экспорта уже существует: {destination}")
    draft = store.read_timeline_snapshot(lambda: _assemble_snapshot(store, version_id))
    draft = replace(draft, id=uuid4().hex)
    exported = publish_resolve(
        store, draft, destination, portable=portable, handle_frames=handle_frames
    )
    try:
        store.save_export(exported)
    except sqlite3.Error as exc:
        raise RuntimeError(
            f"Пакет доступен в «{destination.absolute()}», "
            f"но не удалось добавить его в историю проекта: {exc}"
        ) from exc
    return exported
