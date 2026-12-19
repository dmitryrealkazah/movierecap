import json
import shutil
import struct
import subprocess
import wave
from itertools import pairwise
from pathlib import Path

import pytest

from movierecap.demo_media import generate_media


def _run(*args: str) -> bytes:
    return subprocess.run(args, check=True, stdout=subprocess.PIPE, timeout=30).stdout


def _tone_hz(second: bytes) -> int:
    samples = (value for (value,) in struct.iter_unpack("<h", second))
    return sum(a <= 0 < b for a, b in pairwise(samples))


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
    reason="Для проверки демофайлов нужны ffmpeg и ffprobe",
)
def test_generate_media(tmp_path: Path) -> None:
    directory = tmp_path / "Демо с пробелами"
    directory.mkdir()
    generate_media(directory)

    film = str(directory / "film.mkv")
    probe = json.loads(
        _run(
            "ffprobe",
            "-v",
            "error",
            "-count_frames",
            "-show_streams",
            "-show_format",
            "-of",
            "json",
            film,
        )
    )
    assert float(probe["format"]["duration"]) == pytest.approx(12, abs=0.001)
    video, eng, rus = probe["streams"]
    assert video["codec_name"] == "h264"
    assert (video["width"], video["height"]) == (640, 360)
    assert video["avg_frame_rate"] == "24/1"
    assert int(video["nb_read_frames"]) == 288
    assert [track["tags"]["language"] for track in (eng, rus)] == ["eng", "rus"]

    decode = ("ffmpeg", "-v", "error", "-nostdin", "-i", film)
    # Цвет в углу позволяет проверить склейки независимо от шрифта и номера кадра.
    pixels = _run(
        *decode, "-vf", "crop=2:2:0:0,scale=1:1", "-pix_fmt", "rgb24", "-f", "rawvideo", "-"
    )
    colors = struct.iter_unpack("BBB", pixels)
    cuts = [
        frame
        for frame, (prev, curr) in enumerate(pairwise(colors), start=1)
        if max(abs(a - b) for a, b in zip(prev, curr, strict=True)) > 60
    ]
    assert cuts == [72, 144, 216]

    labels = _run(
        *decode,
        "-vf", "select='eq(n,7)+eq(n,8)',crop=320:96:160:132,format=gray",
        "-fps_mode", "passthrough", "-f", "rawvideo", "-",
    )
    size = 320 * 96
    assert len(labels) == 2 * size
    assert all(max(frame) > 224 for frame in (labels[:size], labels[size:]))
    assert labels[:size] != labels[size:]

    film_tones = []
    for index in range(2):
        pcm = _run(*decode, "-map", f"0:a:{index}", "-t", "1", "-ac", "1", "-f", "s16le", "-")
        film_tones.append(_tone_hz(pcm))
    assert film_tones == pytest.approx([220, 880], abs=1)

    take_tones = []
    for index, seconds in enumerate((2, 3, 4), start=1):
        with wave.open(str(directory / f"take-{index}.wav"), "rb") as wav:
            assert wav.getcomptype() == "NONE"
            assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (1, 2, 48000)
            assert wav.getnframes() == seconds * 48000
            take_tones.append(_tone_hz(wav.readframes(48000)))
    assert take_tones == pytest.approx([330, 440, 660], abs=1)
