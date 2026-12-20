from dataclasses import replace
from fractions import Fraction
from pathlib import Path

import pytest

from movierecap.contracts import (
    FrameInterval,
    MediaAsset,
    MediaTrack,
    ScriptBlock,
    SourceInterval,
    Take,
)
from movierecap.media import select_audio
from movierecap.project import ProjectStore
from movierecap.project.store import ScriptImportBlock
from movierecap.timeline import assemble
from movierecap.timeline.edit import apply_change, edit_clip


@pytest.fixture
def store(tmp_path):
    with ProjectStore.create(tmp_path, "Проект") as project:
        yield project


def _assemble_draft(store, *, output_rate=24, source_rate=24, sound=True, linked=True):
    version = store.create_version("Монтаж", frame_rate=Fraction(output_rate))
    if linked:
        tracks = (
            (MediaTrack(index=1, kind="audio"), MediaTrack(index=3, kind="audio")) if sound else ()
        )
        store.set_media(
            MediaAsset(
                path=Path("film.mkv"),
                fingerprint="film",
                duration_us=12_000_000,
                frame_rate=Fraction(source_rate),
                start_us=10_000_000,
                tracks=(MediaTrack(index=0, kind="video"), *tracks),
            )
        )
    for order, intervals in enumerate(
        ((SourceInterval(0, 1_000_000),), (SourceInterval(2_000_000, 3_000_000),), ())
    ):
        block = ScriptBlock(
            version_id=version.id, order=order, text=f"Абзац {order}", source_intervals=intervals
        )
        store.save_block(block)
        store.save_take(
            Take(
                version_id=version.id,
                block_id=block.id,
                number=1,
                original_path=Path(f"take-{order}.wav"),
                sample_count=48_000,
                sample_rate=48_000,
                selected=True,
            )
        )
    store.rebuild_timeline(version.id, lambda: assemble(store, version.id).snapshot)
    return version.id


def test_trim_preserves_neighbors_narration_and_silent_gaps_on_rebuild(store):
    version = _assemble_draft(store)
    before = tuple(store.list_clips(version))
    left, video, right = [clip for clip in before if clip.track == "V1"]
    audio = next(clip for clip in before if clip.track == "A2" and clip.block_id == video.block_id)

    change = edit_clip(store, version, video.id, trim_start_frames=3, trim_end_frames=6)

    assert change.before == before
    assert tuple(store.list_clips(version)) == change.after
    expected = replace(
        video,
        timeline=FrameInterval(27, 42),
        source=SourceInterval(2_125_000, 2_750_000),
        locked=True,
    )
    by_id = {clip.id: clip for clip in change.after}
    assert by_id[video.id] == expected
    assert by_id[audio.id] == replace(expected, id=audio.id, track="A2")
    assert all(by_id[clip.id] == clip for clip in before if clip.id not in (video.id, audio.id))
    gaps = [clip for clip in change.after if clip.id not in {item.id for item in before}]
    assert [gap.timeline for gap in gaps] == [FrameInterval(24, 27), FrameInterval(42, 48)]
    assert all(gap.track == "V1" and gap.source is None and gap.locked for gap in gaps)

    rebuilt = store.rebuild_timeline(version, lambda: assemble(store, version).snapshot)
    assert rebuilt.clips == change.after
    assert left in rebuilt.clips and right in rebuilt.clips


def test_unlocked_trim_does_not_block_rebuild_after_shorter_take(store):
    version = _assemble_draft(store)
    first = next(clip for clip in store.list_clips(version) if clip.track == "V1")
    edit_clip(store, version, first.id, trim_end_frames=6, locked=False)
    (take,) = store.list_takes(version, first.block_id)
    store.save_take(replace(take, id="shorter", number=2, sample_count=36_000))
    result = store.rebuild_timeline(version, lambda: assemble(store, version).snapshot)
    picture = next(clip for clip in result.clips if clip.track == "V1")
    assert picture.timeline == FrameInterval(0, 18)


def test_preview_replaces_gap_with_snapped_film_and_synchronized_audio(store):
    version = _assemble_draft(store, source_rate=25)
    before = tuple(store.list_clips(version))
    gap = next(clip for clip in before if clip.track == "V1" and clip.source is None)

    change = edit_clip(
        store, version, gap.id, source_start_us=5_021_000, trim_start_frames=1, commit=False
    )
    assert change.before == before == tuple(store.list_clips(version))
    replacement = next(clip for clip in change.after if clip.id == gap.id)
    assert replacement.source == SourceInterval(5_040_000, 6_000_000)
    assert replacement.timeline == FrameInterval(49, 72)
    assert replacement.locked
    assert replacement.media_id == store.get_media().id
    (audio,) = [
        clip for clip in change.after if clip.track == "A2" and clip.block_id == gap.block_id
    ]
    assert audio == replace(replacement, track="A2", id=audio.id)
    assert all(clip in change.after for clip in before if clip.id != gap.id)

    apply_change(store, change, undo=False)
    assert tuple(store.list_clips(version)) == change.after
    assert (
        store.rebuild_timeline(version, lambda: assemble(store, version).snapshot).clips
        == change.after
    )


def test_replace_with_no_audio_and_set_lock_independently(store):
    version = _assemble_draft(store, sound=False)
    video = next(clip for clip in store.list_clips(version) if clip.track == "V1")

    change = edit_clip(store, version, video.id, source_start_us=7_000_000, locked=False)
    replaced = replace(video, source=SourceInterval(7_000_000, 8_000_000))
    assert replaced in change.after
    assert not any(clip.track == "A2" for clip in change.after)

    locked = edit_clip(store, version, video.id, locked=True)
    assert locked.after == tuple(
        replace(clip, locked=True) if clip.id == video.id else clip for clip in change.after
    )
    unlocked = edit_clip(store, version, video.id, locked=False)
    assert unlocked.after == change.after


def test_undo_redo_is_persistent_and_rejects_stale_timeline(store):
    version = _assemble_draft(store)
    before = tuple(store.list_clips(version))
    videos = [clip for clip in before if clip.track == "V1"]
    edit = edit_clip(store, version, videos[0].id, source_start_us=7_000_000, trim_end_frames=2)

    with ProjectStore.open(store.directory) as reopened:
        assert tuple(reopened.list_clips(version)) == edit.after
        apply_change(reopened, edit, undo=True)
        assert tuple(store.list_clips(version)) == before
        apply_change(reopened, edit, undo=False)
        assert tuple(store.list_clips(version)) == edit.after

        concurrent = edit_clip(reopened, version, videos[1].id, locked=True)
        with pytest.raises(ValueError, match="Монтаж изменился"):
            apply_change(store, edit, undo=True)
        assert tuple(store.list_clips(version)) == concurrent.after

        apply_change(reopened, concurrent, undo=True)
        apply_change(store, edit, undo=True)
        edit_clip(reopened, version, videos[1].id, locked=True)
        with pytest.raises(ValueError, match="Монтаж изменился"):
            apply_change(store, edit, undo=False)
        assert tuple(store.list_clips(version)) == tuple(reopened.list_clips(version))


@pytest.mark.parametrize(
    "changes, message",
    [
        ({"trim_end_frames": 60}, "хотя бы один кадр"),
        ({"trim_end_frames": 1}, "Длительность плана не поддерживается"),
        ({"source_start_us": -1}, "Начало источника выходит"),
        ({"source_start_us": 11_900_000}, "Интервал источника выходит"),
        ({"source_start_us": 12_000_000}, "Начало источника выходит"),
    ],
)
def test_invalid_edits_leave_timeline_unchanged(store, changes, message):
    version = _assemble_draft(store, output_rate=60)
    before = tuple(store.list_clips(version))
    video = next(clip for clip in before if clip.track == "V1")

    with pytest.raises(ValueError, match=message):
        edit_clip(store, version, video.id, **changes)
    assert tuple(store.list_clips(version)) == before


def test_requires_a_linked_film_to_fill_a_gap(store):
    version = _assemble_draft(store, linked=False)
    before = tuple(store.list_clips(version))
    gap = next(clip for clip in before if clip.track == "V1")
    with pytest.raises(ValueError, match="Подключите фильм"):
        edit_clip(store, version, gap.id, source_start_us=0)
    assert tuple(store.list_clips(version)) == before


def test_exchange_preserves_archives_and_rolls_back_a_failed_write(store):
    version = _assemble_draft(store)
    state = store.script_state(version)
    active = state.blocks[:1]
    store.write_script_import(
        state,
        Path("script.md"),
        active[0].text,
        active,
        tuple(ScriptImportBlock(block=block) for block in active),
    )
    archived = store.list_clips(version, archived=True)
    before = tuple(store.list_clips(version))
    video = next(clip for clip in before if clip.track == "V1")
    edit = edit_clip(store, version, video.id, trim_end_frames=2, commit=False)

    with pytest.raises(ValueError, match="архивные клипы"):
        store.exchange_timeline(version, before, (*edit.after, replace(video, id=archived[0].id)))
    invalid = replace(video, id="invalid", source=SourceInterval(12_000_000, 13_000_000))
    with pytest.raises(ValueError, match="film duration"):
        store.exchange_timeline(version, before, (*edit.after, invalid))
    assert tuple(store.list_clips(version)) == before
    assert store.list_clips(version, archived=True) == archived

    apply_change(store, edit, undo=False)
    apply_change(store, edit, undo=True)
    assert tuple(store.list_clips(version)) == before
    assert store.list_clips(version, archived=True) == archived


def test_rebuild_keeps_copied_locked_pair_ids_and_uses_new_audio_stream(store):
    version = _assemble_draft(store)
    _, video, _ = [clip for clip in store.list_clips(version) if clip.track == "V1"]
    edit_clip(store, version, video.id, trim_start_frames=4, trim_end_frames=2)
    copied = store.copy_version(version, "Копия").id
    before = tuple(store.list_clips(copied))
    pair = [clip for clip in before if clip.source is not None and clip.locked]
    assert {clip.track for clip in pair} == {"V1", "A2"}
    assert {clip.timeline for clip in pair} == {FrameInterval(28, 46)}

    rebuilt = store.rebuild_timeline(copied, lambda: assemble(store, copied).snapshot)
    assert rebuilt.settings["audio_streams"] == {video.media_id: 1}
    assert all(clip in rebuilt.clips for clip in pair)

    select_audio(store, 3)
    switched = store.rebuild_timeline(copied, lambda: assemble(store, copied).snapshot)
    assert switched.settings["audio_streams"] == {video.media_id: 3}
    assert switched.clips == rebuilt.clips

    # Lengthening the preceding narration shifts both clips without changing their IDs.
    first_block = store.list_blocks(copied)[0]
    (first_take,) = store.list_takes(copied, first_block.id)
    store.save_take(replace(first_take, id="longer-take", number=2, sample_count=72_000))
    shifted = store.rebuild_timeline(copied, lambda: assemble(store, copied).snapshot)
    assert shifted.settings["audio_streams"] == {video.media_id: 3}
    assert all(replace(clip, timeline=FrameInterval(40, 58)) in shifted.clips for clip in pair)
    assert len({clip.id for clip in shifted.clips}) == len(shifted.clips)
