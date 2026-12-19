"""Portable relative paths and lossless references to non-native volumes."""

import os
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath


def check_project_path(path: PurePath) -> None:
    drive = path.drive.upper()
    if drive.startswith("\\\\?\\UNC\\") or (
        drive.startswith("\\\\") and not drive.startswith("\\\\?\\")
    ):
        raise OSError(
            f"База SQLite не поддерживает UNC-папку проекта «{path}». "
            "Выберите папку на локальном диске."
        )


def stored_path(path: PurePath) -> str:
    # Keep Windows anchors (including UNC) distinguishable from POSIX roots.
    if path.anchor:
        return str(path)
    return path.as_posix()


def read_path(value: str) -> PurePath:
    windows_path = PureWindowsPath(value)
    if value.startswith("\\") or (windows_path.drive and not value.startswith("/")):
        return Path(value) if os.name == "nt" else windows_path
    if value.startswith("/") and os.name == "nt":
        return PurePosixPath(value)
    return Path(value)


def optional_path(value: str | None) -> PurePath | None:
    return None if value is None else read_path(value)


def resolve_path(directory: Path, path: PurePath) -> Path:
    local_path = read_path(stored_path(path))
    if not isinstance(local_path, Path) or (local_path.anchor and not local_path.is_absolute()):
        raise ValueError(f"Path {path!s} cannot be resolved on this system; relink it explicitly")
    return directory / local_path
