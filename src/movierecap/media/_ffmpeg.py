import json
import stat
import subprocess
from fractions import Fraction
from pathlib import Path
from typing import Any


class MediaError(RuntimeError):
    """A local media tool failed or could not read usable film data."""


def local_file(path: Path) -> Path:
    path = path.resolve(strict=True)
    if not stat.S_ISREG(path.stat().st_mode):
        raise MediaError(f"Фильм должен быть обычным файлом: «{path}».")
    return path


def run_tool(tool: str, *args: str, timeout: float = 30) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            [tool, "-hide_banner", *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise MediaError(f"{tool} не завершился за {timeout:g} с.") from exc
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode("utf-8", errors="replace").strip()
        raise MediaError(f"{tool}: {detail or f'код выхода {exc.returncode}'}") from exc
    except OSError as exc:
        raise MediaError(f"Не удалось запустить {tool}. Проверьте PATH: {exc}") from exc


def probe(path: Path, *args: str) -> dict[str, Any]:
    result = run_tool(
        "ffprobe",
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        "-of",
        "json",
        *args,
        "-i",
        str(path),
    )
    try:
        return json.loads(result.stdout)
    except ValueError as exc:
        raise MediaError("ffprobe вернул некорректные данные.") from exc


def fraction(value: str | None) -> Fraction | None:
    try:
        return Fraction(value.replace(":", "/")) if value else None
    except (ValueError, ZeroDivisionError):
        return None


def seconds(time_us: int) -> str:
    seconds, micros = divmod(abs(time_us), 1_000_000)
    sign = "-" if time_us < 0 else ""
    return f"{sign}{seconds}.{micros:06d}"
