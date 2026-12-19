"""Inputs and decisions exchanged by the matching and assembly modules (§5.6)."""

from dataclasses import dataclass
from typing import Literal

from .time import FrameInterval, SampleInterval, SourceInterval


@dataclass(frozen=True, slots=True, kw_only=True)
class ShotObservation:
    shot_id: str
    action_interval: SourceInterval
    basis: str
    keyframes_us: tuple[int, ...] = ()
    participants: tuple[tuple[str, bool], ...] = ()
    action: str = ""
    location: str = ""
    reaction: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class SpeechAlignment:
    take_id: str
    words: tuple[tuple[str, SampleInterval], ...] = ()
    pauses: tuple[SampleInterval, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class StoryBeat:
    id: str
    take_id: str
    speech: SampleInterval
    key_phrase: str
    allowed_sources: tuple[SourceInterval, ...]
    participants: tuple[str, ...] = ()
    negated: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class EditProfile:
    name: str
    version: str
    target_shot_frames: int
    prefer_phrase_boundaries: bool = True
    lead_frames: int = 0
    suggest_ironic_reactions: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class ShotCandidate:
    beat_id: str
    shot_id: str
    source: SourceInterval
    score: float
    reasons_for: tuple[str, ...]
    reasons_against: tuple[str, ...] = ()
    action_us: int | None = None
    match_status: Literal["direct", "indirect", "weak", "rejected"] = "direct"
    needs_review: bool = False

    @property
    def available_duration_us(self) -> int:
        return self.source.duration_us


@dataclass(frozen=True, slots=True, kw_only=True)
class AssemblyDecision:
    beat_id: str
    timeline: FrameInterval
    rules_version: str
    profile_version: str
    candidate: ShotCandidate | None = None
    source: SourceInterval | None = None
    alternatives: tuple[ShotCandidate, ...] = ()
    locked_clip_id: str | None = None
    marker: str | None = None
