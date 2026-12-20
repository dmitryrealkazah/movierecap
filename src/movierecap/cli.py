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
    timeline = commands.add_parser("timeline", help="Собрать и сохранить черновой монтаж")
    resolve = commands.add_parser("export-resolve", help="Собрать пакет FCP 7 XML для Resolve")
    preview = commands.add_parser("render-preview", help="Вывести проверочный MP4")
    for command in (timeline, resolve, preview):
        command.add_argument("project", type=Path, help="Папка проекта")
        command.add_argument("--version", help="Название или ID версии")
    resolve.add_argument("destination", type=Path, help="Новая папка пакета")
    preview.add_argument("destination", type=Path, help="Путь к файлу MP4")
    resolve.add_argument("--portable", action="store_true", help="Включить переносимые клипы")
    resolve.add_argument("--include-preview", action="store_true", help="Добавить preview.mp4")
    resolve.add_argument(
        "--handle-frames", type=int, default=0, help="Запас кадров с каждой стороны"
    )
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
    if args.command in {"timeline", "export-resolve", "render-preview"}:
        return _run_editing_command(parser, args)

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


def _run_editing_command(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    from .application import build_draft, choose_version, export_resolve, preview_draft
    from .project import ProjectStore

    try:
        with ProjectStore.open(args.project) as store:
            version = choose_version(store, args.version)
            if args.command == "timeline":
                snapshot = build_draft(store, version.id)
            elif args.command == "render-preview":
                path = preview_draft(store, version.id, args.destination)
                print(f"Проверочный MP4: {path}")
                return 0
            else:
                snapshot = export_resolve(
                    store,
                    version.id,
                    args.destination,
                    portable=args.portable,
                    handle_frames=args.handle_frames,
                    include_preview=args.include_preview,
                )
    except (OSError, RuntimeError, ValueError, KeyError, sqlite3.Error) as exc:
        parser.exit(1, f"Операция не выполнена: {exc}\n")

    duration = max((clip.timeline.end_frame for clip in snapshot.clips), default=0)
    gaps = sum(clip.track == "V1" and clip.source is None for clip in snapshot.clips)
    print(
        f"«{version.title}»: {duration} кадров при {snapshot.frame_rate} кадр/с, пробелов: {gaps}."
    )
    warnings = snapshot.settings.get("warnings")
    if isinstance(warnings, list):
        for warning in warnings:
            print(f"  {warning}")
    if args.command == "export-resolve":
        print(f"Пакет Resolve: {args.destination.absolute()}")
    return 0
