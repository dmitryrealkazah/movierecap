"""Write an editable Resolve timeline using Final Cut Pro 7 interchange XML."""

import math
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path, PurePath, PureWindowsPath
from typing import Literal
from xml.etree import ElementTree as ET

from movierecap.contracts.models import TimelineClip
from movierecap.contracts.time import FrameInterval


@dataclass(frozen=True, slots=True)
class ResolveAsset:
    path: Path
    frame_rate: Fraction
    duration_frames: int
    kind: Literal["video", "audio"]
    timecode_frame: int = 0
    width: int | None = None
    height: int | None = None
    sample_rate: int = 48000
    channels: int = 1


@dataclass(frozen=True, slots=True)
class ResolveItem:
    clip: TimelineClip
    asset: ResolveAsset
    source_frames: FrameInterval
    link_id: str | None = None


def _text(parent: ET.Element, tag: str, value: str | float) -> None:
    ET.SubElement(parent, tag).text = str(value)


def _rate(parent: ET.Element, fps: Fraction) -> int:
    ntsc = fps.denominator != 1
    timebase = fps * Fraction(1001, 1000) if ntsc else fps
    if timebase <= 0 or timebase.denominator != 1:
        raise ValueError(f"Frame rate {fps} cannot be represented in FCP 7 XML")
    rate = ET.SubElement(parent, "rate")
    _text(rate, "timebase", timebase.numerator)
    _text(rate, "ntsc", "TRUE" if ntsc else "FALSE")
    return timebase.numerator


def _timecode(parent: ET.Element, fps: Fraction, frame: int) -> None:
    timecode = ET.SubElement(parent, "timecode")
    timebase = _rate(timecode, fps)
    seconds, frames = divmod(frame, timebase)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    _text(timecode, "string", f"{hours % 24:02}:{minutes:02}:{seconds:02}:{frames:02}")
    _text(timecode, "frame", frame)
    _text(timecode, "displayformat", "NDF")


def _video_format(parent: ET.Element, fps: Fraction, width: int | None, height: int | None) -> None:
    characteristics = ET.SubElement(parent, "samplecharacteristics")
    _rate(characteristics, fps)
    if width is not None:
        _text(characteristics, "width", width)
    if height is not None:
        _text(characteristics, "height", height)
    _text(characteristics, "anamorphic", "FALSE")
    _text(characteristics, "pixelaspectratio", "square")
    _text(characteristics, "fielddominance", "none")


def _media_path(path: Path) -> PurePath:
    # Export jobs can carry Windows paths even when prepared on another platform.
    windows = PureWindowsPath(str(path))
    if windows.is_absolute():
        return windows
    return Path(path).absolute()


def _file(
    clipitem: ET.Element,
    item: ResolveItem,
    path: PurePath,
    file_ids: dict[ResolveAsset, str],
) -> None:
    asset = item.asset
    if asset in file_ids:
        ET.SubElement(clipitem, "file", id=file_ids[asset])
        return

    file_id = f"file-{len(file_ids) + 1}"
    file_ids[asset] = file_id
    file = ET.SubElement(clipitem, "file", id=file_id)
    _text(file, "name", path.name)
    _text(file, "pathurl", path.as_uri())
    _rate(file, asset.frame_rate)
    _text(file, "duration", asset.duration_frames)
    _timecode(file, asset.frame_rate, asset.timecode_frame)

    media = ET.SubElement(file, "media")
    if asset.kind == "video":
        _video_format(ET.SubElement(media, "video"), asset.frame_rate, asset.width, asset.height)
    else:
        audio = ET.SubElement(media, "audio")
        characteristics = ET.SubElement(audio, "samplecharacteristics")
        _text(characteristics, "samplerate", asset.sample_rate)
        _text(audio, "channelcount", asset.channels)


def _audio_level(clipitem: ET.Element, gain: float) -> None:
    audio_filter = ET.SubElement(clipitem, "filter")
    _text(audio_filter, "enabled", "TRUE")
    effect = ET.SubElement(audio_filter, "effect")
    _text(effect, "name", "Audio Levels")
    _text(effect, "effectid", "audiolevels")
    _text(effect, "effectcategory", "audiolevels")
    _text(effect, "effecttype", "filter")
    _text(effect, "mediatype", "audio")
    parameter = ET.SubElement(effect, "parameter")
    _text(parameter, "parameterid", "level")
    _text(parameter, "name", "Level")
    _text(parameter, "value", gain)


def _clipitem(
    track: ET.Element, item: ResolveItem, clip_id: str, file_ids: dict[ResolveAsset, str]
) -> ET.Element:
    asset = item.asset
    timeline = item.clip.timeline
    source = item.source_frames
    path = _media_path(asset.path)
    clipitem = ET.SubElement(track, "clipitem", id=clip_id)
    _text(clipitem, "name", path.name)
    _text(clipitem, "enabled", "TRUE")
    # Source points and duration use the item's rate; timeline positions use the sequence rate.
    _rate(clipitem, asset.frame_rate)
    _text(clipitem, "duration", source.end_frame - source.start_frame)
    _text(clipitem, "start", timeline.start_frame)
    _text(clipitem, "end", timeline.end_frame)
    _text(clipitem, "in", source.start_frame)
    _text(clipitem, "out", source.end_frame)
    _file(clipitem, item, path, file_ids)
    if asset.kind == "audio":
        source_track = ET.SubElement(clipitem, "sourcetrack")
        _text(source_track, "mediatype", "audio")
        _text(source_track, "trackindex", 1)
    return clipitem


def write_xml(
    path: Path,
    title: str,
    frame_rate: Fraction,
    items: Iterable[ResolveItem],
    *,
    width: int = 1920,
    height: int = 1080,
    film_gain_db: float = -12.0,
) -> None:
    """Write V1 picture, A1 narration and A2 film audio at their timeline positions."""
    if not math.isfinite(film_gain_db):
        raise ValueError("Film audio gain must be finite")
    film_gain = 10 ** (film_gain_db / 20)
    by_track: dict[str, list[ResolveItem]] = {"V1": [], "A1": [], "A2": []}
    duration = 0
    for item in items:
        track_key = item.clip.track
        if track_key not in by_track:
            raise ValueError(f"Unsupported Resolve track: {track_key}")
        if item.asset.kind != ("video" if track_key == "V1" else "audio"):
            raise ValueError(f"Cannot put {item.asset.kind} on {track_key}")
        if item.source_frames.end_frame > item.asset.duration_frames:
            raise ValueError(f"Clip {item.clip.id} ends beyond its source file")
        by_track[track_key].append(item)
        duration = max(duration, item.clip.timeline.end_frame)

    root = ET.Element("xmeml", version="5")
    sequence = ET.SubElement(root, "sequence", id="sequence-1")
    _text(sequence, "name", title)
    _text(sequence, "duration", duration)
    _rate(sequence, frame_rate)
    _timecode(sequence, frame_rate, 0)
    media = ET.SubElement(sequence, "media")
    video = ET.SubElement(media, "video")
    _video_format(ET.SubElement(video, "format"), frame_rate, width, height)
    audio = ET.SubElement(media, "audio")

    tracks = {
        "V1": ET.SubElement(video, "track"),
        "A1": ET.SubElement(audio, "track"),
        "A2": ET.SubElement(audio, "track"),
    }
    file_ids: dict[ResolveAsset, str] = {}
    links: dict[str, list[tuple[str, int, ET.Element]]] = defaultdict(list)
    clip_number = 0
    for track_key, track in tracks.items():
        ordered = sorted(by_track[track_key], key=lambda item: item.clip.timeline.start_frame)
        for clip_index, item in enumerate(ordered, start=1):
            clip_number += 1
            clipitem = _clipitem(track, item, f"clipitem-{clip_number}", file_ids)
            if track_key == "A2":
                _audio_level(clipitem, film_gain)
            if track_key != "A1" and item.link_id is not None:
                links[item.link_id].append((track_key, clip_index, clipitem))
        _text(track, "enabled", "TRUE")
        _text(track, "locked", "FALSE")

    for pair in links.values():
        if [track_key for track_key, _, _ in pair] != ["V1", "A2"]:
            continue
        for _, _, clipitem in pair:
            for track_key, clip_index, member in pair:
                link = ET.SubElement(clipitem, "link")
                _text(link, "linkclipref", member.attrib["id"])
                _text(link, "mediatype", "video" if track_key == "V1" else "audio")
                _text(link, "trackindex", int(track_key[1:]))
                _text(link, "clipindex", clip_index)

    ET.indent(root, space="  ")
    with path.open("wb") as stream:
        stream.write(b'<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE xmeml>\n')
        ET.ElementTree(root).write(stream, encoding="utf-8", xml_declaration=False)
        stream.write(b"\n")
