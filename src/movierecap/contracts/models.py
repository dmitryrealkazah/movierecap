"""Data shared by Studio modules, independent of persistence and UI."""

from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import PurePath
from typing import Literal, TypeAlias
from uuid import uuid4

from .time import FrameInterval, SampleInterval, SourceInterval

JSONValue: TypeAlias = "None | bool | int | float | str | list[JSONValue] | dict[str, JSONValue]"


def _new_id() -> str:
    return uuid4().hex


@dataclass(frozen=True, slots=True, kw_only=True)
class FilmProject:
    title: str
    film_id: str | None = None
    id: str = field(default_factory=_new_id)


@dataclass(frozen=True, slots=True, kw_only=True)
class RecapVersion:
    project_id: str
    title: str
    source_version_id: str | None = None
    frame_rate: Fraction = Fraction(24)
    id: str = field(default_factory=_new_id)


@dataclass(frozen=True, slots=True, kw_only=True)
class MediaTrack:
    index: int
    kind: str
    language: str | None = None
    codec: str | None = None
    title: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class MediaAsset:
    path: PurePath
    fingerprint: str
    duration_us: int
    frame_rate: Fraction
    start_us: int = 0
    variable_frame_rate: bool = False
    tracks: tuple[MediaTrack, ...] = ()
    selected_audio_track: int | None = None
    id: str = field(default_factory=_new_id)

    def __post_init__(self) -> None:
        if not isinstance(self.frame_rate, Fraction):
            raise TypeError("Media frame rate must be a Fraction")
        if self.duration_us <= 0 or self.frame_rate <= 0:
            raise ValueError("Expected positive media duration and frame rate")
        indexes = {track.index for track in self.tracks}
        if len(indexes) != len(self.tracks) or any(index < 0 for index in indexes):
            raise ValueError("Expected unique, non-negative stream indexes")
        audio_indexes = {track.index for track in self.tracks if track.kind == "audio"}
        if self.selected_audio_track is not None and self.selected_audio_track not in audio_indexes:
            raise ValueError("Selected audio track must be an audio stream in the asset")


@dataclass(frozen=True, slots=True, kw_only=True)
class ScriptBlock:
    version_id: str
    order: int
    text: str
    notes: str = ""
    source_intervals: tuple[SourceInterval, ...] = ()
    text_version: int = 1
    is_intro: bool = False
    id: str = field(default_factory=_new_id)


@dataclass(frozen=True, slots=True, kw_only=True)
class Take:
    version_id: str
    block_id: str
    number: int
    original_path: PurePath
    sample_count: int
    sample_rate: int
    processed_path: PurePath | None = None
    selected: bool = False
    recorded_text: str | None = None
    text_version: int | None = None
    id: str = field(default_factory=_new_id)


@dataclass(frozen=True, slots=True, kw_only=True)
class Shot:
    film_id: str
    interval: SourceInterval
    source: str
    thumbnail_path: PurePath | None = None
    id: str = field(default_factory=_new_id)


@dataclass(frozen=True, slots=True, kw_only=True)
class TranscriptSegment:
    film_id: str
    interval: SourceInterval
    text: str
    source: str
    id: str = field(default_factory=_new_id)


@dataclass(frozen=True, slots=True, kw_only=True)
class TimelineClip:
    version_id: str
    track: str
    block_id: str
    timeline: FrameInterval
    media_id: str | None = None
    source: SourceInterval | None = None
    take_id: str | None = None
    source_samples: SampleInterval | None = None
    locked: bool = False
    id: str = field(default_factory=_new_id)

    def __post_init__(self) -> None:
        if self.locked not in (False, True):
            raise ValueError("Clip lock must be true or false")
        if (self.media_id is None) != (self.source is None):
            raise ValueError("A film clip requires both a media ID and a source interval")
        if (self.take_id is None) != (self.source_samples is None):
            raise ValueError("A narration clip requires both a take ID and a sample interval")
        if self.media_id is not None and self.take_id is not None:
            raise ValueError("A clip cannot reference both a film and a take")


@dataclass(frozen=True, slots=True, kw_only=True)
class ExportSnapshot:
    version_id: str
    frame_rate: Fraction
    clips: tuple[TimelineClip, ...]
    paths: tuple[PurePath, ...] = ()
    handle_frames: int = 0
    settings: dict[str, JSONValue] = field(default_factory=dict)
    id: str = field(default_factory=_new_id)


JobState: TypeAlias = Literal[
    "queued", "running", "pausing", "paused", "done", "failed", "cancelled"
]


@dataclass(frozen=True, slots=True, kw_only=True)
class Job:
    operation: str
    inputs: dict[str, JSONValue] = field(default_factory=dict)
    parameters: dict[str, JSONValue] = field(default_factory=dict)
    model_version: str | None = None
    version_id: str | None = None
    progress: float = 0.0
    state: JobState = "queued"
    result: JSONValue = None
    error: str | None = None
    id: str = field(default_factory=_new_id)
