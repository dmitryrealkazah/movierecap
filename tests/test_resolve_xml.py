from fractions import Fraction
from pathlib import Path, PureWindowsPath
from xml.etree import ElementTree as ET

import pytest

from movierecap.contracts.models import TimelineClip
from movierecap.contracts.time import FrameInterval
from movierecap.export.resolve.xml import ResolveAsset, ResolveItem, write_xml

NTSC_24 = Fraction(24000, 1001)


def _item(track, asset, *, timeline, source, link_id=None):
    clip = TimelineClip(
        version_id="version",
        track=track,
        block_id="block",
        timeline=FrameInterval(*timeline),
        id="shared-id",  # File and XML clip IDs do not come from timeline IDs.
    )
    return ResolveItem(clip, asset, FrameInterval(*source), link_id)


def test_xml_tracks_links_names_and_gain(tmp_path):
    picture = ResolveAsset(tmp_path / "film.mov", NTSC_24, 200, "video")
    narration = ResolveAsset(tmp_path / "Блок 1 & дубль 2.wav", NTSC_24, 70, "audio")
    film_audio = ResolveAsset(tmp_path / "film.wav", NTSC_24, 200, "audio", channels=2)
    placeholder = ResolveAsset(tmp_path / "placeholder.mov", NTSC_24, 12, "video")
    items = [
        _item("V1", picture, timeline=(36, 60), source=(100, 124), link_id="second"),
        _item("A2", film_audio, timeline=(36, 60), source=(100, 124), link_id="second"),
        _item("A2", film_audio, timeline=(0, 24), source=(12, 36), link_id="first"),
        _item("A1", narration, timeline=(0, 70), source=(0, 70), link_id="first"),
        _item("V1", placeholder, timeline=(24, 36), source=(0, 12), link_id="placeholder"),
        _item("V1", picture, timeline=(0, 24), source=(12, 36), link_id="first"),
    ]
    path = tmp_path / "timeline.xml"
    write_xml(path, "Пересказ & монтаж", NTSC_24, iter(items), width=1280, height=720)

    assert b"<!DOCTYPE xmeml>" in path.read_bytes()
    root = ET.parse(path).getroot()
    assert (root.tag, root.get("version")) == ("xmeml", "5")
    assert root.findtext("sequence/name") == "Пересказ & монтаж"
    assert root.findtext("sequence/duration") == "70"
    assert root.findtext("sequence/rate/timebase") == "24"
    assert root.findtext("sequence/rate/ntsc") == "TRUE"
    assert root.findtext("sequence/timecode/frame") == "0"
    video = root.find("sequence/media/video")
    assert video.findtext("format/samplecharacteristics/width") == "1280"
    assert video.findtext("format/samplecharacteristics/height") == "720"
    (v1,) = video.findall("track")
    a1, a2 = root.findall("sequence/media/audio/track")
    assert [item.findtext("start") for item in v1.findall("clipitem")] == ["0", "24", "36"]
    assert [item.findtext("start") for item in a2.findall("clipitem")] == ["0", "36"]
    assert a1.find("name") is None
    assert a1.findtext("clipitem/name") == narration.path.name
    assert a1.findtext("clipitem/file/media/audio/samplecharacteristics/samplerate") == "48000"
    assert a1.findtext("clipitem/file/media/audio/channelcount") == "1"
    assert a1.findtext("clipitem/file/pathurl") == narration.path.as_uri()
    assert a2.findtext("clipitem/file/media/audio/channelcount") == "2"
    assert a2.findtext("clipitem/sourcetrack/trackindex") == "1"
    assert a1.find("clipitem/filter") is None
    assert v1.find("clipitem/filter") is None
    for level in a2.findall("clipitem/filter/effect"):
        assert level.findtext("name") == "Audio Levels"
        assert level.findtext("effectid") == "audiolevels"
        assert float(level.findtext("parameter[parameterid='level']/value")) == pytest.approx(
            10 ** (-12 / 20)
        )
    assert len(a2.findall("clipitem/filter/effect")) == 2

    clips = root.findall(".//clipitem")
    definitions = root.findall(".//file[pathurl]")
    ids = [node.get("id") for node in [root.find("sequence"), *clips, *definitions]]
    assert None not in ids
    assert len(ids) == len(set(ids))
    assert len(definitions) == 4
    for reference in root.findall(".//file"):
        assert reference.get("id") in {file.get("id") for file in definitions}
    assert v1.findall("clipitem/file")[0].get("id") == v1.findall("clipitem/file")[2].get("id")
    assert a1.find("clipitem/link") is None
    assert v1.findall("clipitem")[1].find("link") is None
    for video_index, audio_index in [(1, 1), (3, 2)]:
        video_item = v1.findall("clipitem")[video_index - 1]
        audio_item = a2.findall("clipitem")[audio_index - 1]
        assert video_item.find("file").get("id") != audio_item.find("file").get("id")
        for item in (video_item, audio_item):
            assert [
                (
                    link.findtext("linkclipref"),
                    link.findtext("trackindex"),
                    link.findtext("clipindex"),
                )
                for link in item.findall("link")
            ] == [
                (video_item.get("id"), "1", str(video_index)),
                (audio_item.get("id"), "2", str(audio_index)),
            ]


def test_xml_mixed_rates_and_source_timecode(tmp_path):
    source_rate = Fraction(30000, 1001)
    asset = ResolveAsset(
        tmp_path / "film.mov",
        source_rate,
        300,
        "video",
        timecode_frame=108005,
        width=3840,
        height=2160,
    )
    item = _item("V1", asset, timeline=(48, 72), source=(75, 105))
    path = tmp_path / "timeline.xml"
    write_xml(path, "Recap", NTSC_24, [item])

    sequence = ET.parse(path).getroot().find("sequence")
    assert sequence.findtext("duration") == "72"
    assert sequence.findtext("rate/timebase") == "24"
    assert sequence.findtext("rate/ntsc") == "TRUE"
    clip = sequence.find("media/video/track/clipitem")
    assert [clip.findtext(tag) for tag in ("start", "end", "in", "out", "duration")] == [
        "48",
        "72",
        "75",
        "105",
        "30",
    ]
    assert clip.findtext("rate/timebase") == "30"
    assert clip.findtext("rate/ntsc") == "TRUE"
    file = clip.find("file")
    assert file.findtext("duration") == "300"
    assert file.findtext("rate/timebase") == "30"
    assert file.findtext("rate/ntsc") == "TRUE"
    assert file.findtext("timecode/rate/timebase") == "30"
    assert file.findtext("timecode/rate/ntsc") == "TRUE"
    assert file.findtext("timecode/frame") == "108005"
    assert file.findtext("timecode/string") == "01:00:00:05"
    assert file.findtext("timecode/displayformat") == "NDF"
    assert file.findtext("media/video/samplecharacteristics/width") == "3840"


@pytest.mark.parametrize(
    ("asset_path", "url"),
    [
        (
            PureWindowsPath(r"D:\Фильмы\A & B #100%.mov"),
            "file:///D:/%D0%A4%D0%B8%D0%BB%D1%8C%D0%BC%D1%8B/A%20%26%20B%20%23100%25.mov",
        ),
        (
            PureWindowsPath(r"\\server\Mounted Share\A #100%.mov"),
            "file://server/Mounted%20Share/A%20%23100%25.mov",
        ),
    ],
)
def test_xml_windows_paths(tmp_path, asset_path, url):
    asset = ResolveAsset(Path(str(asset_path)), Fraction(25), 25, "video")
    path = tmp_path / "timeline.xml"
    write_xml(path, "Recap", Fraction(25), [_item("V1", asset, timeline=(0, 25), source=(0, 25))])

    root = ET.parse(path).getroot()
    assert root.findtext(".//file/pathurl") == url
    assert root.findtext(".//file/name") == asset_path.name
    assert root.findtext("sequence/rate/timebase") == "25"
    assert root.findtext("sequence/rate/ntsc") == "FALSE"
