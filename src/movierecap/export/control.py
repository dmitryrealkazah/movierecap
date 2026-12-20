import subprocess
from collections.abc import Callable, Sequence
from time import monotonic


class ExportCancelled(RuntimeError):
    """Stopped before the finished output was published."""


def check_cancelled(cancel: Callable[[], bool] | None) -> None:
    if cancel is not None and cancel():
        raise ExportCancelled("Экспорт отменён.")


def run_ffmpeg(
    command: Sequence[str], *, cancel: Callable[[], bool] | None, timeout: float
) -> subprocess.CompletedProcess[bytes]:
    if cancel is None:
        return subprocess.run(
            command, stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=timeout
        )
    check_cancelled(cancel)
    deadline = monotonic() + timeout
    with subprocess.Popen(
        command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    ) as process:
        try:
            while True:
                check_cancelled(cancel)
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command, timeout)
                try:
                    out, err = process.communicate(timeout=min(0.2, remaining))
                    break
                except subprocess.TimeoutExpired:
                    continue
        except BaseException:
            process.kill()
            process.communicate()
            raise
        result = subprocess.CompletedProcess(command, process.returncode, out, err)
        result.check_returncode()
        return result
