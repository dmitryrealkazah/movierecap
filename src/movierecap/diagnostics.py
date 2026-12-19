"""Диагностика окружения без загрузки Qt и запуска кодирования."""

import platform
import shutil
import subprocess
from contextlib import closing
from importlib import metadata


def _show_sqlite() -> None:
    try:
        import sqlite3
    except ImportError:
        print("sqlite3: модуль недоступен")
        print("FTS5: не проверено")
        return

    print(f"sqlite3: SQLite {sqlite3.sqlite_version}")
    try:
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE VIRTUAL TABLE probe USING fts5(content)")
    except sqlite3.Error as exc:
        print(f"FTS5: недоступно ({exc})")
    else:
        print("FTS5: доступно")


def _run(path: str, *args: str) -> str | None:
    try:
        result = subprocess.run(
            [path, *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=True,
        )
    except subprocess.TimeoutExpired:
        reason = "превышено время ожидания"
    except subprocess.CalledProcessError as exc:
        reason = f"код выхода {exc.returncode}"
    except OSError as exc:
        reason = f"ошибка запуска: {exc}"
    else:
        return result.stdout.strip()

    print(f"  {path} {' '.join(args)}: {reason}")
    return None


def _show_version(name: str) -> str | None:
    path = shutil.which(name)
    if path is None:
        print(f"{name}: не найден в PATH")
        return None

    print(f"{name}: {path}")
    output = _run(path, "-version")
    version = output.splitlines()[0] if output else "не определена"
    print(f"  Версия: {version}")
    return path


def _show_features(path: str | None, option: str, *names: str) -> None:
    output = _run(path, "-hide_banner", option) if path else None
    # В обеих таблицах FFmpeg имя идёт после флагов, до описания.
    available: set[str] = set()
    for line in (output or "").splitlines():
        fields = line.split(maxsplit=2)
        if len(fields) >= 2 and fields[1] != "=":
            available.add(fields[1])
    for name in names:
        status = "не проверено"
        if available:
            status = "есть" if name in available else "нет"
        print(f"  {name}: {status}")


def _show_gpu() -> None:
    path = shutil.which("nvidia-smi")
    if path is None:
        print("GPU NVIDIA: nvidia-smi не найден в PATH")
        return

    output = _run(path, "--query-gpu=name,driver_version", "--format=csv,noheader")
    if output is None:
        print("GPU NVIDIA: не удалось получить данные")
    elif not output:
        print("GPU NVIDIA: не обнаружены")
    else:
        print("GPU NVIDIA (модель, версия драйвера):")
        for line in output.splitlines():
            print(f"  {line}")


def run_diagnostics() -> int:
    """Вывести отчёт в stdout; отсутствие опциональных компонентов допустимо."""
    print(f"ОС: {platform.platform()}")
    print(f"Python: {platform.python_version()}")
    _show_sqlite()
    try:
        version = metadata.version("PySide6")
    except metadata.PackageNotFoundError:
        version = "не установлен"
    except (OSError, UnicodeError):
        version = "не удалось прочитать метаданные"
    print(f"PySide6: {version}")

    ffmpeg = _show_version("ffmpeg")
    print("Возможности сборки FFmpeg (работа кодировщиков не проверялась):")
    _show_features(ffmpeg, "-filters", "drawtext")
    _show_features(ffmpeg, "-encoders", "libx264", "h264_nvenc")
    _show_version("ffprobe")
    _show_gpu()
    return 0
