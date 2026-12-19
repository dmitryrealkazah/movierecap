import sqlite3
import subprocess
from importlib import metadata

import pytest

from movierecap import diagnostics

FFMPEG = r"C:\Program Files\Медиа\ffmpeg.exe"
FFPROBE = r"C:\Program Files\Медиа\ffprobe.exe"
NVIDIA = r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe"
GPU_ARGS = (NVIDIA, "--query-gpu=name,driver_version", "--format=csv,noheader")
Responses = dict[tuple[str, ...], str | Exception]


@pytest.fixture
def commands(monkeypatch: pytest.MonkeyPatch) -> Responses:
    paths = {"ffmpeg": FFMPEG, "ffprobe": FFPROBE, "nvidia-smi": NVIDIA}
    responses: Responses = {
        (FFMPEG, "-version"): "ffmpeg version 7.1\r\nconfiguration: --enable-libx264",
        (FFMPEG, "-hide_banner", "-filters"): "Filters:\n T.C drawtext V->V Draw text",
        (FFMPEG, "-hide_banner", "-encoders"): (
            "Encoders:\n V....D libx264 H.264\n V....D h264_nvenc NVIDIA NVENC"
        ),
        (FFPROBE, "-version"): "ffprobe version 7.1",
        GPU_ARGS: "NVIDIA RTX 3060, 555.99\r\nNVIDIA RTX 3070, 555.99\r\n",
    }

    def run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert not kwargs.get("shell")
        assert kwargs["check"] is True
        timeout = kwargs["timeout"]
        assert isinstance(timeout, (float, int)) and timeout > 0
        result = responses[tuple(args)]
        if isinstance(result, Exception):
            raise result
        return subprocess.CompletedProcess(args, 0, stdout=result)

    monkeypatch.setattr(diagnostics.platform, "platform", lambda: "Windows-11")
    monkeypatch.setattr(diagnostics.metadata, "version", {"PySide6": "6.8.1"}.__getitem__)
    monkeypatch.setattr(diagnostics.shutil, "which", paths.get)
    monkeypatch.setattr(diagnostics.subprocess, "run", run)
    return responses


def test_windows_paths_and_multiple_gpus(
    commands: Responses, capsys: pytest.CaptureFixture[str]
) -> None:
    assert diagnostics.run_diagnostics() == 0
    report = capsys.readouterr().out
    assert "ОС: Windows-11" in report
    assert "Python: " in report
    assert sqlite3.sqlite_version in report
    assert "FTS5:" in report
    assert "PySide6: 6.8.1" in report
    assert FFMPEG in report and FFPROBE in report
    assert "ffmpeg version 7.1" in report and "ffprobe version 7.1" in report
    assert "configuration:" not in report
    assert "drawtext: есть" in report
    assert "libx264: есть" in report
    assert "h264_nvenc: есть" in report
    assert "работа кодировщиков не проверялась" in report
    assert "NVIDIA RTX 3060, 555.99" in report
    assert "NVIDIA RTX 3070, 555.99" in report


def test_missing_optional_components(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def missing_package(name: str) -> str:
        raise metadata.PackageNotFoundError(name)

    def unavailable_db(path: str) -> sqlite3.Connection:
        assert path == ":memory:"
        raise sqlite3.OperationalError("unable to open database")

    monkeypatch.setattr(diagnostics.metadata, "version", missing_package)
    monkeypatch.setattr(diagnostics.shutil, "which", lambda name: None)
    monkeypatch.setattr(sqlite3, "connect", unavailable_db)
    assert diagnostics.run_diagnostics() == 0
    report = capsys.readouterr().out
    assert "FTS5: недоступно" in report
    assert "PySide6: не установлен" in report
    assert "ffmpeg: не найден" in report
    assert "ffprobe: не найден" in report
    assert "nvidia-smi не найден" in report
    assert "h264_nvenc: не проверено" in report


def test_exact_feature_names_and_empty_gpu_list(
    commands: Responses, capsys: pytest.CaptureFixture[str]
) -> None:
    commands[FFMPEG, "-hide_banner", "-filters"] = " ... drawbox V->V Like drawtext"
    commands[FFMPEG, "-hide_banner", "-encoders"] = (
        " V....D libx264rgb H.264\n V....D hevc_nvenc Alternative to h264_nvenc"
    )
    commands[GPU_ARGS] = "\r\n"
    assert diagnostics.run_diagnostics() == 0
    report = capsys.readouterr().out
    for feature in ("drawtext", "libx264", "h264_nvenc"):
        assert f"{feature}: нет" in report
    assert "GPU NVIDIA: не обнаружены" in report


def test_probe_failures_are_independent(
    commands: Responses, capsys: pytest.CaptureFixture[str]
) -> None:
    commands[FFMPEG, "-version"] = "  "
    commands[FFMPEG, "-hide_banner", "-filters"] = subprocess.TimeoutExpired(FFMPEG, 5)
    commands[FFPROBE, "-version"] = PermissionError("access denied")
    commands[GPU_ARGS] = subprocess.CalledProcessError(9, NVIDIA)
    assert diagnostics.run_diagnostics() == 0
    captured = capsys.readouterr()
    assert not captured.err
    assert "Версия: не определена" in captured.out
    assert "превышено время ожидания" in captured.out
    assert "drawtext: не проверено" in captured.out
    assert "libx264: есть" in captured.out
    assert "ошибка запуска" in captured.out
    assert "код выхода 9" in captured.out
    assert "GPU NVIDIA: не удалось получить данные" in captured.out
