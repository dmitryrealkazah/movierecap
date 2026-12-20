import sys
from pathlib import Path

import pytest

from movierecap.export.control import ExportCancelled, run_ffmpeg


def test_cancellation_stops_running_child_and_releases_output(tmp_path: Path):
    output = tmp_path / "Незавершённый файл"
    program = (
        "import sys, threading\n"
        "with open(sys.argv[1], 'wb') as stream:\n"
        "    stream.write(b'started')\n"
        "    stream.flush()\n"
        "    threading.Event().wait()\n"
    )
    with pytest.raises(ExportCancelled):
        run_ffmpeg(
            [sys.executable, "-c", program, str(output)],
            cancel=lambda: output.is_file() and output.stat().st_size == 7,
            timeout=10,
        )
    moved = output.rename(tmp_path / "Файл закрыт")
    assert moved.read_bytes() == b"started"
