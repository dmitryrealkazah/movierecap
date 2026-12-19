"""Time on the source, narration and output timeline scales."""

from dataclasses import dataclass
from fractions import Fraction


def _validate_interval(start: int, end: int) -> None:
    if type(start) is not int or type(end) is not int:
        raise TypeError("Interval boundaries must be integers")
    if not 0 <= start < end:
        raise ValueError("Expected a non-empty interval [start, end)")


@dataclass(frozen=True, slots=True)
class SourceInterval:
    start_us: int
    end_us: int

    def __post_init__(self) -> None:
        _validate_interval(self.start_us, self.end_us)

    @property
    def duration_us(self) -> int:
        return self.end_us - self.start_us


@dataclass(frozen=True, slots=True)
class FrameInterval:
    start_frame: int
    end_frame: int

    def __post_init__(self) -> None:
        _validate_interval(self.start_frame, self.end_frame)


@dataclass(frozen=True, slots=True)
class SampleInterval:
    start_sample: int
    end_sample: int

    def __post_init__(self) -> None:
        _validate_interval(self.start_sample, self.end_sample)


def seconds_to_frame(seconds: Fraction, frame_rate: Fraction) -> int:
    """Round an absolute elapsed boundary to the nearest frame (ties round up)."""
    if not isinstance(seconds, Fraction) or not isinstance(frame_rate, Fraction):
        raise TypeError("Time and frame rate must be Fraction instances")
    if seconds < 0 or frame_rate <= 0:
        raise ValueError("Expected non-negative elapsed time and a positive frame rate")
    frames = seconds * frame_rate
    whole, remainder = divmod(frames.numerator, frames.denominator)
    return whole + (2 * remainder >= frames.denominator)


def samples_to_frame(total_samples: int, sample_rate: int, frame_rate: Fraction) -> int:
    """Convert cumulative samples, never independently rounded clip durations."""
    if sample_rate <= 0:
        raise ValueError("Sample rate must be positive")
    return seconds_to_frame(Fraction(total_samples, sample_rate), frame_rate)


def microseconds_to_frame(total_us: int, frame_rate: Fraction) -> int:
    """Convert an elapsed boundary relative to the source start."""
    return seconds_to_frame(Fraction(total_us, 1_000_000), frame_rate)
