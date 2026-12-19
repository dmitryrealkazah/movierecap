"""Генерация синтетических исходников для демопроекта."""

import os
import subprocess
from pathlib import Path


def _video_filter() -> str:
    if os.name == "nt":
        fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        candidates = [fonts / "consolab.ttf", fonts / "arialbd.ttf"]
    else:
        candidates = [
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf"),
            Path("/usr/share/fonts/truetype/liberation2/LiberationMono-Bold.ttf"),
            Path("/usr/share/fonts/dejavu-sans-mono-fonts/DejaVuSansMono-Bold.ttf"),
        ]
    face = next((candidate for candidate in candidates if candidate.is_file()), None)
    if face is None:
        font = "font=monospace"
    else:
        # Кавычки сохраняют экранирование двоеточия диска до разбора опций drawtext.
        path = face.as_posix().replace(":", r"\:")
        font = f"fontfile='{path}'"

    return (
        "color=c=0x16478A:s=640x360:r=24:d=12,"
        "drawbox=c=0xB43828:t=fill:enable='gte(n,72)',"
        "drawbox=c=0x14734C:t=fill:enable='gte(n,144)',"
        "drawbox=c=0x74358F:t=fill:enable='gte(n,216)',"
        f"drawtext={font}:"
        "text='FRAME %{n}':fontsize=72:fontcolor=white:"
        "borderw=3:bordercolor=black:x=(w-text_w)/2:y=(h-text_h)/2[video]"
    )


def generate_media(directory: Path) -> None:
    """Создать film.mkv и три дубля WAV в подготовленной пустой папке."""
    filters = [
        _video_filter(),
        "sine=frequency=220:sample_rate=48000:duration=12[eng]",
        "sine=frequency=880:sample_rate=48000:duration=12[rus]",
    ]
    outputs = [
        "-map",
        "[video]",
        "-map",
        "[eng]",
        "-map",
        "[rus]",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "pcm_s16le",
        "-metadata:s:a:0",
        "language=eng",
        "-metadata:s:a:1",
        "language=rus",
        "film.mkv",
    ]
    for index, (frequency, seconds) in enumerate(((330, 2), (440, 3), (660, 4)), start=1):
        label = f"[take{index}]"
        filters.append(f"sine=frequency={frequency}:sample_rate=48000:duration={seconds}{label}")
        outputs.extend(["-map", label, "-c:a", "pcm_s16le", f"take-{index}.wav"])

    command = [
        "ffmpeg",
        "-nostdin",
        "-loglevel",
        "error",
        "-n",
        "-filter_complex",
        ";".join(filters),
        *outputs,
    ]
    try:
        subprocess.run(
            command,
            cwd=directory,
            check=True,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("FFmpeg не успел создать демофайлы за 60 секунд.") from exc
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.strip() or f"код выхода {exc.returncode}"
        raise RuntimeError(f"FFmpeg не смог создать демофайлы: {detail}") from exc
    except OSError as exc:
        raise RuntimeError(
            f"Не удалось запустить FFmpeg в папке «{directory}». "
            f"Проверьте доступность папки и ffmpeg в PATH: {exc}"
        ) from exc
