"""Build a playable preview from the same frozen edit as Resolve export."""

from collections.abc import Callable
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

from movierecap.contracts import ExportSnapshot, FrameInterval, TimelineClip
from movierecap.export.inputs import ExportInputs
from movierecap.export.resolve import _check_clips, _source_frames
from movierecap.export.resolve._media import (
    SAMPLE_RATE,
    Movie,
    file_input,
    frame_samples,
    read_movie,
)
from movierecap.media._ffmpeg import MediaError, probe
from movierecap.project import ProjectStore

from ._audio import assemble_track, pcm_input, render_film_audio, render_narration
from ._process import RenderProcess
from ._video import HEIGHT, NVENC, WIDTH, X264, render_picture, render_placeholder, write_playlist

__all__ = ["render_preview"]


def _overlaps(
    clips: list[TimelineClip], interval: FrameInterval
) -> list[tuple[TimelineClip, FrameInterval]]:
    result = []
    for clip in clips:
        start = max(interval.start_frame, clip.timeline.start_frame)
        end = min(interval.end_frame, clip.timeline.end_frame)
        if start < end:
            result.append((clip, FrameInterval(start, end)))
    return result


def _read_sources(
    process: RenderProcess,
    store: ProjectStore | ExportInputs,
    snapshot: ExportSnapshot,
    picture: list[tuple[TimelineClip, FrameInterval]],
    film_audio: list[tuple[TimelineClip, FrameInterval]],
) -> dict[str, Movie]:
    linked = {(c.block_id, c.timeline, c.media_id, c.source) for c, _ in picture}
    for clip, _ in film_audio:
        if (clip.block_id, clip.timeline, clip.media_id, clip.source) not in linked:
            raise ValueError(f"У клипа A2 нет соответствующего плана на V1: {clip.id}.")
    movies = {}
    audio_ids = {clip.media_id for clip, _ in film_audio}
    streams = snapshot.settings.get("audio_streams")
    for clip, _ in picture:
        media_id = clip.media_id
        if media_id is None or media_id in movies:
            continue
        process.check()
        reference = store.get_media(media_id)
        if reference is None:
            raise ValueError(f"Не найден исходный фильм: {media_id}.")
        stream = None
        if media_id in audio_ids:
            stream = streams.get(media_id) if isinstance(streams, dict) else None
            if type(stream) is not int:
                stream = reference.selected_audio_track
            if stream is None:
                stream = next(
                    (track.index for track in reference.tracks if track.kind == "audio"), None
                )
            if stream is None:
                raise ValueError(f"У клипа A2 нет выбранной звуковой дорожки: {media_id}.")
        movies[media_id] = read_movie(
            store.resolve_path(reference.path),
            reference,
            snapshot.frame_rate,
            stream,
            check=process.check,
        )
    return movies


def _render_video(
    process: RenderProcess,
    picture: list[tuple[TimelineClip, FrameInterval]],
    movies: dict[str, Movie],
    labels: dict[str, str],
    rate: Fraction,
    codec: tuple[str, ...],
    folder: Path,
) -> Path:
    cuts = []
    for index, (clip, overlap) in enumerate(picture):
        cut = folder / f"cut-{index}.mp4"
        count = overlap.end_frame - overlap.start_frame
        if clip.media_id is None:
            render_placeholder(process, labels[clip.block_id], count, rate, codec, cut)
        else:
            movie = movies[clip.media_id]
            source = _source_frames(clip, movie, rate)
            offset = overlap.start_frame - clip.timeline.start_frame
            render_picture(process, movie, source, offset, count, rate, codec, cut)
        cuts.append(cut)
    playlist = folder / "video.ffconcat"
    write_playlist(playlist, cuts)
    return playlist


def _mux(
    process: RenderProcess,
    playlist: Path,
    narration: Path,
    film: Path,
    rate: Fraction,
    output: Path,
) -> None:
    # The concat demuxer measures edit boundaries in microseconds. Replace its
    # packet timestamps with exact frame ticks; no B-frames means DTS = PTS.
    ticks = rate.denominator
    timestamps = f"setts=pts=N*{ticks}:dts=N*{ticks}:duration={ticks}"
    process.ffmpeg(
        "-f",
        "concat",
        "-safe",
        "1",
        *file_input(playlist),
        *pcm_input(1, narration),
        *pcm_input(2, film),
        "-filter_complex",
        "[1:a]pan=stereo|c0=c0|c1=c0[voice];"
        "[voice][2:a]amix=inputs=2:normalize=0:duration=first[audio]",
        "-map",
        "0:v:0",
        "-map",
        "[audio]",
        "-c:v",
        "copy",
        "-bsf:v",
        timestamps,
        "-c:a",
        "aac",
        "-b:a",
        "256k",
        "-video_track_timescale",
        str(rate.numerator),
        "-movie_timescale",
        str(SAMPLE_RATE),
        "-movflags",
        "+faststart",
        "-f",
        "mp4",
        str(output),
    )


def _verify(path: Path, rate: Fraction, count: int) -> None:
    streams = probe(path, "-show_streams")["streams"]
    if len(streams) != 2:
        raise MediaError("FFmpeg не сохранил обе дорожки предпросмотра.")
    video, audio = streams
    if (
        video["codec_name"] != "h264"
        or (video["width"], video["height"]) != (WIDTH, HEIGHT)
        or Fraction(video["avg_frame_rate"]) != rate
        or int(video["nb_frames"]) != count
        or Fraction(video["time_base"]) * int(video["duration_ts"]) != count / rate
        or audio["codec_name"] != "aac"
        or int(audio["sample_rate"]) != SAMPLE_RATE
        or int(audio["duration_ts"]) != frame_samples(count, rate)
    ):
        raise MediaError("FFmpeg не сохранил нужные параметры, число кадров или сэмплов.")


def render_preview(
    store: ProjectStore | ExportInputs,
    snapshot: ExportSnapshot,
    destination: Path,
    *,
    cancel: Callable[[], bool] | None = None,
    interval: FrameInterval | None = None,
) -> Path:
    """Render the whole edit or a half-open local interval rebased to zero.

    An existing destination is atomically replaced only after successful
    rendering and verification. Cancellation raises ``ExportCancelled``.
    """
    process = RenderProcess(cancel)
    process.check()
    tracks = _check_clips(snapshot)
    rate = snapshot.frame_rate
    duration = tracks["A1"][-1].timeline.end_frame if tracks["A1"] else 0
    if duration == 0 or rate <= 0:
        raise ValueError("Снимок не содержит озвученного монтажа.")
    if any(clips and clips[-1].timeline.end_frame > duration for clips in tracks.values()):
        raise ValueError("В снимке есть планы за пределами озвученного монтажа.")
    if interval is None:
        interval = FrameInterval(0, duration)
    elif interval.end_frame > duration:
        raise ValueError("Интервал предпросмотра выходит за границы ролика.")
    count = interval.end_frame - interval.start_frame
    picture = _overlaps(tracks["V1"], interval)
    narration = _overlaps(tracks["A1"], interval)
    film_audio = _overlaps(tracks["A2"], interval)
    if sum(span.end_frame - span.start_frame for _, span in picture) != count:
        raise ValueError("Снимок не заполняет V1 планами или явными заглушками.")
    takes = {take.id: take for take in store.list_takes(snapshot.version_id)}
    destination = destination.parent.resolve() / destination.name
    if destination.exists():
        sources = [store.get_media()]
        sources.extend(
            store.get_media(media_id)
            for media_id in {clip.media_id for clip in snapshot.clips if clip.media_id is not None}
        )
        protected = [asset.path for asset in sources if asset is not None]
        protected.extend(take.original_path for take in takes.values())
        protected.extend(
            take.processed_path for take in takes.values() if take.processed_path is not None
        )
        for path in protected:
            try:
                source = store.resolve_path(path)
            except ValueError:
                continue  # An absolute path on another OS cannot alias the local destination.
            if source.is_file() and destination.samefile(source):
                raise ValueError("Нельзя записать MP4 поверх фильма или исходной записи.")
    movies = _read_sources(process, store, snapshot, picture, film_audio)
    labels = {
        block.id: f"ЗАМЕНИТЬ · АБЗАЦ {block.order + 1}"
        for block in store.list_blocks(snapshot.version_id)
    }
    if any(clip.media_id is None and clip.block_id not in labels for clip, _ in picture):
        raise ValueError("Не найден абзац для заглушки.")

    def voice_cut(clip: TimelineClip, skip: int, samples: int, path: Path) -> None:
        render_narration(process, store, takes.get(clip.take_id), clip, skip, samples, path)

    def film_cut(clip: TimelineClip, skip: int, samples: int, path: Path) -> None:
        assert clip.media_id is not None
        movie = movies[clip.media_id]
        render_film_audio(process, movie, _source_frames(clip, movie, rate), skip, samples, path)

    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".preview-", dir=destination.parent) as scratch:
        staging = Path(scratch)
        voice_path, film_path = staging / "voice.pcm", staging / "film.pcm"
        assemble_track(process, narration, interval, rate, 1, voice_path, voice_cut)
        assemble_track(process, film_audio, interval, rate, 2, film_path, film_cut)
        try:
            playlist = _render_video(process, picture, movies, labels, rate, NVENC, staging)
        except MediaError:
            for cut in staging.glob("cut-*.mp4"):
                cut.unlink()
            playlist = _render_video(process, picture, movies, labels, rate, X264, staging)
        rendered = staging / "preview.mp4"
        _mux(process, playlist, voice_path, film_path, rate, rendered)
        _verify(rendered, rate, count)
        process.check()
        rendered.replace(destination)
    return destination
