"""Точки входа MovieRecap Studio."""

import argparse
import io
import sqlite3
import sys
from pathlib import Path

from .diagnostics import run_diagnostics


def main(argv: list[str] | None = None) -> int:
    if isinstance(sys.stdout, io.TextIOWrapper) and not sys.stdout.isatty():
        sys.stdout.reconfigure(encoding="utf-8")
    if isinstance(sys.stderr, io.TextIOWrapper) and not sys.stderr.isatty():
        sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
    parser = argparse.ArgumentParser(prog="movierecap", description="MovieRecap Studio")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("doctor", help="Проверить окружение")
    demo = commands.add_parser("demo", help="Создать синтетический тестовый проект")
    demo.add_argument("directory", type=Path, help="Новая папка проекта")
    args = parser.parse_args(argv)
    if args.command == "doctor":
        return run_diagnostics()
    if args.command == "demo":
        from .demo import create_demo

        try:
            directory = create_demo(args.directory)
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
            parser.exit(1, f"Демопроект не создан: {exc}\n")
        print(f"Демопроект создан: {directory}")
        return 0

    try:
        from .ui import run
    except ImportError as exc:
        if exc.name == "PySide6" and isinstance(exc, ModuleNotFoundError):
            reason = "установите PySide6: uv sync --frozen --extra gui"
        elif (exc.name or "").startswith("PySide6.") or (
            exc.path and Path(exc.path).parent.name in {"PySide6", "shiboken6"}
        ):
            reason = f"не удалось загрузить компоненты Qt. Проверьте системные библиотеки: {exc}"
        else:
            raise
        print(f"Для окна MovieRecap Studio {reason}", file=sys.stderr)
        return 2
    return run()
