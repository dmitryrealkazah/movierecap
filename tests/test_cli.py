import os
import subprocess
import sys


def test_doctor_is_available_without_gui_and_writes_utf8():
    result = subprocess.run(
        [sys.executable, "-m", "movierecap", "doctor"],
        env={**os.environ, "PYTHONIOENCODING": "ascii"},
        capture_output=True,
        check=True,
        timeout=45,
    )
    assert "ОС:" in result.stdout.decode("utf-8")
