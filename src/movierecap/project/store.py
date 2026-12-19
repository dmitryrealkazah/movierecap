"""One local SQLite database per film project."""

import json
import sqlite3
from dataclasses import asdict
from fractions import Fraction
from pathlib import Path, PurePath
from types import TracebackType
from typing import Self

from movierecap.contracts import (
    ExportSnapshot,
    FilmProject,
    FrameInterval,
    Job,
    MediaAsset,
    MediaTrack,
    RecapVersion,
    SampleInterval,
    ScriptBlock,
    Shot,
    SourceInterval,
    Take,
    TimelineClip,
    TranscriptSegment,
)

from . import paths
from .schema import migrate


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def _rate(row: sqlite3.Row) -> Fraction:
    return Fraction(row["fps_num"], row["fps_den"])


def _version(row: sqlite3.Row) -> RecapVersion:
    return RecapVersion(
        id=row["id"],
        project_id=row["project_id"],
        title=row["title"],
        source_version_id=row["source_version_id"],
        frame_rate=_rate(row),
    )


def _clip_values(clip: TimelineClip) -> dict[str, int | str | None]:
    source = clip.source
    samples = clip.source_samples
    return {
        "version_id": clip.version_id,
        "id": clip.id,
        "block_id": clip.block_id,
        "track": clip.track,
        "media_id": clip.media_id,
        "take_id": clip.take_id,
        "source_start_us": None if source is None else source.start_us,
        "source_end_us": None if source is None else source.end_us,
        "source_start_sample": None if samples is None else samples.start_sample,
        "source_end_sample": None if samples is None else samples.end_sample,
        "start_frame": clip.timeline.start_frame,
        "end_frame": clip.timeline.end_frame,
        "locked": int(clip.locked),
    }


def _clip(row: sqlite3.Row | dict) -> TimelineClip:
    source = None
    if row["source_start_us"] is not None:
        source = SourceInterval(row["source_start_us"], row["source_end_us"])
    samples = None
    if row["source_start_sample"] is not None:
        samples = SampleInterval(row["source_start_sample"], row["source_end_sample"])
    return TimelineClip(
        version_id=row["version_id"],
        id=row["id"],
        block_id=row["block_id"],
        track=row["track"],
        timeline=FrameInterval(row["start_frame"], row["end_frame"]),
        media_id=row["media_id"],
        take_id=row["take_id"],
        source=source,
        source_samples=samples,
        locked=bool(row["locked"]),
    )


class ProjectStore:
    """Persist metadata and references; the store never edits media files.

    Relative paths are resolved against ``directory``. IDs of author data
    such as blocks and takes are scoped to a version.
    """

    DATABASE_NAME = "project.sqlite3"

    def __init__(self, directory: Path, connection: sqlite3.Connection) -> None:
        self.directory = directory
        self._connection = connection

    @staticmethod
    def _project_directory(directory: Path) -> Path:
        directory = Path(directory)
        paths.check_project_path(directory)
        directory = directory.resolve()
        paths.check_project_path(directory)
        return directory

    @classmethod
    def _connect(cls, directory: Path) -> sqlite3.Connection:
        uri = (directory / cls.DATABASE_NAME).as_uri()
        connection = sqlite3.connect(f"{uri}?mode=rw", uri=True, isolation_level="IMMEDIATE")
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    @classmethod
    def create(cls, directory: Path, title: str) -> Self:
        """Create a new project in a new or existing directory."""
        directory = cls._project_directory(directory)
        directory.mkdir(parents=True, exist_ok=True)
        database = directory / cls.DATABASE_NAME
        database.touch(exist_ok=False)
        try:
            connection = cls._connect(directory)
            try:
                project = FilmProject(title=title)
                with connection:
                    connection.execute("BEGIN IMMEDIATE")
                    migrate(connection, creating=True)
                    connection.execute(
                        "INSERT INTO film_project (id, title) VALUES (?, ?)",
                        (project.id, project.title),
                    )
            except BaseException:
                connection.close()
                raise
        except BaseException:
            database.unlink(missing_ok=True)
            raise
        return cls(directory, connection)

    @classmethod
    def open(cls, directory: Path) -> Self:
        directory = cls._project_directory(directory)
        if not (directory / cls.DATABASE_NAME).is_file():
            raise FileNotFoundError(directory / cls.DATABASE_NAME)
        connection = cls._connect(directory)
        try:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                migrate(connection)
                store = cls(directory, connection)
                _ = store.project  # Reject a database whose project row is missing.
        except BaseException:
            connection.close()
            raise
        return store

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        self._connection.close()

    def resolve_path(self, path: PurePath) -> Path:
        """Resolve a local reference; foreign absolute paths require an explicit relink."""
        return paths.resolve_path(self.directory, path)

    @property
    def project(self) -> FilmProject:
        row = self._connection.execute("SELECT id, title, film_id FROM film_project").fetchone()
        if row is None:
            raise ValueError("MovieRecap project record is missing")
        return FilmProject(**dict(row))

    def create_version(self, title: str, *, frame_rate: Fraction = Fraction(24)) -> RecapVersion:
        if not isinstance(frame_rate, Fraction):
            raise TypeError("Timeline frame rate must be a Fraction")
        version = RecapVersion(project_id=self.project.id, title=title, frame_rate=frame_rate)
        with self._connection:
            self._connection.execute(
                """INSERT INTO recap_versions (id, project_id, title, fps_num, fps_den)
                   VALUES (?, ?, ?, ?, ?)""",
                (
                    version.id,
                    version.project_id,
                    title,
                    frame_rate.numerator,
                    frame_rate.denominator,
                ),
            )
        return version

    def get_version(self, version_id: str) -> RecapVersion:
        row = self._connection.execute(
            "SELECT * FROM recap_versions WHERE id = ?", (version_id,)
        ).fetchone()
        if row is None:
            raise KeyError(version_id)
        return _version(row)

    def list_versions(self) -> list[RecapVersion]:
        rows = self._connection.execute("SELECT * FROM recap_versions ORDER BY rowid")
        return [_version(row) for row in rows]

    def copy_version(self, version_id: str, title: str) -> RecapVersion:
        """Create a draft from the script, takes and edit, sharing analysis and media files.

        Export snapshots and jobs belong to their original version.
        """
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            source = self.get_version(version_id)
            version = RecapVersion(
                project_id=source.project_id,
                title=title,
                source_version_id=source.id,
                frame_rate=source.frame_rate,
            )
            self._connection.execute(
                """INSERT INTO recap_versions (id, project_id, title, source_version_id, fps_num,
                                               fps_den)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    version.id,
                    source.project_id,
                    title,
                    source.id,
                    source.frame_rate.numerator,
                    source.frame_rate.denominator,
                ),
            )
            params = (version.id, source.id)
            self._connection.execute(
                """INSERT INTO script_blocks
                       (version_id, id, position, text, notes, source_intervals, text_version,
                        is_intro)
                   SELECT ?, id, position, text, notes, source_intervals, text_version, is_intro
                   FROM script_blocks WHERE version_id = ?""",
                params,
            )
            self._connection.execute(
                """INSERT INTO takes
                       (version_id, block_id, id, number, original_path, processed_path,
                        sample_count, sample_rate, selected, recorded_text, text_version)
                   SELECT ?, block_id, id, number, original_path, processed_path, sample_count,
                          sample_rate, selected, recorded_text, text_version
                   FROM takes WHERE version_id = ?""",
                params,
            )
            self._connection.execute(
                """INSERT INTO timeline_clips
                       (version_id, block_id, id, track, media_id, take_id, source_start_us,
                        source_end_us, source_start_sample, source_end_sample,
                        start_frame, end_frame, locked)
                   SELECT ?, block_id, id, track, media_id, take_id, source_start_us, source_end_us,
                          source_start_sample, source_end_sample, start_frame, end_frame, locked
                   FROM timeline_clips WHERE version_id = ?""",
                params,
            )
        return version

    def delete_version(self, version_id: str) -> None:
        """Delete version-owned records, leaving all referenced files in place."""
        with self._connection:
            self._connection.execute("DELETE FROM recap_versions WHERE id = ?", (version_id,))

    def set_media(self, asset: MediaAsset) -> None:
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            existing = self._connection.execute(
                "SELECT fingerprint, duration_us FROM media_assets WHERE id = ?", (asset.id,)
            ).fetchone()
            if existing is not None:
                if existing["fingerprint"] != asset.fingerprint:
                    raise ValueError("A different film fingerprint requires a new media ID")
                if asset.duration_us < existing["duration_us"]:
                    beyond_end = self._connection.execute(
                        """SELECT 1 FROM shots WHERE film_id = :id AND end_us > :end
                           UNION ALL
                           SELECT 1 FROM timeline_clips WHERE media_id = :id AND source_end_us > :end
                           UNION ALL
                           SELECT 1 FROM transcript_segments WHERE film_id = :id AND end_us > :end
                           LIMIT 1""",
                        {"id": asset.id, "end": asset.duration_us},
                    ).fetchone()
                    if beyond_end is not None:
                        raise ValueError("Film duration cannot end before a stored source interval")
            self._connection.execute(
                """INSERT INTO media_assets
                       (id, path, fingerprint, duration_us, start_us, fps_num, fps_den,
                        variable_frame_rate, tracks, selected_audio_track)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (id) DO UPDATE SET
                       path = excluded.path, fingerprint = excluded.fingerprint,
                       duration_us = excluded.duration_us, start_us = excluded.start_us,
                       fps_num = excluded.fps_num, fps_den = excluded.fps_den,
                       variable_frame_rate = excluded.variable_frame_rate, tracks = excluded.tracks,
                       selected_audio_track = excluded.selected_audio_track""",
                (
                    asset.id,
                    paths.stored_path(asset.path),
                    asset.fingerprint,
                    asset.duration_us,
                    asset.start_us,
                    asset.frame_rate.numerator,
                    asset.frame_rate.denominator,
                    asset.variable_frame_rate,
                    _json([asdict(track) for track in asset.tracks]),
                    asset.selected_audio_track,
                ),
            )
            self._connection.execute("UPDATE film_project SET film_id = ?", (asset.id,))

    def get_media(self, media_id: str | None = None) -> MediaAsset | None:
        if media_id is None:
            media_id = self.project.film_id
            if media_id is None:
                return None
        row = self._connection.execute(
            "SELECT * FROM media_assets WHERE id = ?", (media_id,)
        ).fetchone()
        if row is None:
            raise KeyError(media_id)
        return MediaAsset(
            id=row["id"],
            path=paths.read_path(row["path"]),
            fingerprint=row["fingerprint"],
            duration_us=row["duration_us"],
            frame_rate=_rate(row),
            start_us=row["start_us"],
            variable_frame_rate=bool(row["variable_frame_rate"]),
            tracks=tuple(MediaTrack(**track) for track in json.loads(row["tracks"])),
            selected_audio_track=row["selected_audio_track"],
        )

    def save_block(self, block: ScriptBlock) -> None:
        with self._connection:
            self._connection.execute(
                """INSERT INTO script_blocks
                       (version_id, id, position, text, notes, source_intervals, text_version,
                        is_intro)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (version_id, id) DO UPDATE SET
                       position = excluded.position, text = excluded.text, notes = excluded.notes,
                       source_intervals = excluded.source_intervals,
                       text_version = excluded.text_version, is_intro = excluded.is_intro""",
                (
                    block.version_id,
                    block.id,
                    block.order,
                    block.text,
                    block.notes,
                    _json([asdict(interval) for interval in block.source_intervals]),
                    block.text_version,
                    block.is_intro,
                ),
            )

    def list_blocks(self, version_id: str) -> list[ScriptBlock]:
        rows = self._connection.execute(
            "SELECT * FROM script_blocks WHERE version_id = ? ORDER BY position, id",
            (version_id,),
        )
        return [
            ScriptBlock(
                version_id=version_id,
                id=row["id"],
                order=row["position"],
                text=row["text"],
                notes=row["notes"],
                source_intervals=tuple(
                    SourceInterval(**item) for item in json.loads(row["source_intervals"])
                ),
                text_version=row["text_version"],
                is_intro=bool(row["is_intro"]),
            )
            for row in rows
        ]

    def save_take(self, take: Take) -> None:
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            beyond_end = self._connection.execute(
                """SELECT 1 FROM timeline_clips
                   WHERE version_id = ? AND take_id = ? AND source_end_sample > ? LIMIT 1""",
                (take.version_id, take.id, take.sample_count),
            ).fetchone()
            if beyond_end is not None:
                raise ValueError("Take sample count cannot end before a stored narration clip")
            if take.selected:
                self._connection.execute(
                    "UPDATE takes SET selected = 0 WHERE version_id = ? AND block_id = ?",
                    (take.version_id, take.block_id),
                )
            self._connection.execute(
                """INSERT INTO takes
                       (version_id, block_id, id, number, original_path, processed_path,
                        sample_count, sample_rate, selected, recorded_text, text_version)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (version_id, id) DO UPDATE SET
                       block_id = excluded.block_id, number = excluded.number,
                       original_path = excluded.original_path, processed_path = excluded.processed_path,
                       sample_count = excluded.sample_count, sample_rate = excluded.sample_rate,
                       selected = excluded.selected, recorded_text = excluded.recorded_text,
                       text_version = excluded.text_version""",
                (
                    take.version_id,
                    take.block_id,
                    take.id,
                    take.number,
                    paths.stored_path(take.original_path),
                    None if take.processed_path is None else paths.stored_path(take.processed_path),
                    take.sample_count,
                    take.sample_rate,
                    take.selected,
                    take.recorded_text,
                    take.text_version,
                ),
            )

    def list_takes(self, version_id: str, block_id: str | None = None) -> list[Take]:
        sql = "SELECT * FROM takes WHERE version_id = ?"
        params = (version_id,)
        if block_id is not None:
            sql += " AND block_id = ?"
            params += (block_id,)
        rows = self._connection.execute(sql + " ORDER BY block_id, number", params)
        return [
            Take(
                version_id=version_id,
                block_id=row["block_id"],
                id=row["id"],
                number=row["number"],
                original_path=paths.read_path(row["original_path"]),
                processed_path=paths.optional_path(row["processed_path"]),
                sample_count=row["sample_count"],
                sample_rate=row["sample_rate"],
                selected=bool(row["selected"]),
                recorded_text=row["recorded_text"],
                text_version=row["text_version"],
            )
            for row in rows
        ]

    def _check_media_end(self, media_id: str, end_us: int) -> None:
        media = self._connection.execute(
            "SELECT duration_us FROM media_assets WHERE id = ?", (media_id,)
        ).fetchone()
        # A missing asset is reported by the foreign key when the row is saved.
        if media is not None and end_us > media["duration_us"]:
            raise ValueError("Source interval ends beyond the film duration")

    def save_shot(self, shot: Shot) -> None:
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            self._check_media_end(shot.film_id, shot.interval.end_us)
            self._connection.execute(
                """INSERT INTO shots (id, film_id, start_us, end_us, source, thumbnail_path)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT (id) DO UPDATE SET
                       film_id = excluded.film_id,
                       start_us = excluded.start_us, end_us = excluded.end_us,
                       source = excluded.source, thumbnail_path = excluded.thumbnail_path""",
                (
                    shot.id,
                    shot.film_id,
                    shot.interval.start_us,
                    shot.interval.end_us,
                    shot.source,
                    None if shot.thumbnail_path is None else paths.stored_path(shot.thumbnail_path),
                ),
            )

    def list_shots(self, film_id: str) -> list[Shot]:
        rows = self._connection.execute(
            "SELECT * FROM shots WHERE film_id = ? ORDER BY start_us, id", (film_id,)
        )
        return [
            Shot(
                id=row["id"],
                film_id=film_id,
                interval=SourceInterval(row["start_us"], row["end_us"]),
                source=row["source"],
                thumbnail_path=paths.optional_path(row["thumbnail_path"]),
            )
            for row in rows
        ]

    def save_transcript_segment(self, segment: TranscriptSegment) -> None:
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            self._check_media_end(segment.film_id, segment.interval.end_us)
            self._connection.execute(
                """INSERT INTO transcript_segments (id, film_id, start_us, end_us, text, source)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT (id) DO UPDATE SET
                       film_id = excluded.film_id,
                       start_us = excluded.start_us, end_us = excluded.end_us,
                       text = excluded.text, source = excluded.source""",
                (
                    segment.id,
                    segment.film_id,
                    segment.interval.start_us,
                    segment.interval.end_us,
                    segment.text,
                    segment.source,
                ),
            )

    def list_transcript_segments(self, film_id: str) -> list[TranscriptSegment]:
        rows = self._connection.execute(
            "SELECT * FROM transcript_segments WHERE film_id = ? ORDER BY start_us, id",
            (film_id,),
        )
        return [
            TranscriptSegment(
                id=row["id"],
                film_id=film_id,
                interval=SourceInterval(row["start_us"], row["end_us"]),
                text=row["text"],
                source=row["source"],
            )
            for row in rows
        ]

    def save_clip(self, clip: TimelineClip) -> None:
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            if clip.media_id is not None and clip.source is not None:
                self._check_media_end(clip.media_id, clip.source.end_us)
            if clip.take_id is not None and clip.source_samples is not None:
                take = self._connection.execute(
                    "SELECT sample_count FROM takes WHERE version_id = ? AND block_id = ? AND id = ?",
                    (clip.version_id, clip.block_id, clip.take_id),
                ).fetchone()
                if take is not None and clip.source_samples.end_sample > take["sample_count"]:
                    raise ValueError("Narration clip ends beyond the take sample count")
            self._connection.execute(
                """INSERT INTO timeline_clips
                       (version_id, block_id, id, track, media_id, take_id, source_start_us,
                        source_end_us, source_start_sample, source_end_sample,
                        start_frame, end_frame, locked)
                   VALUES (:version_id, :block_id, :id, :track, :media_id, :take_id, :source_start_us,
                           :source_end_us, :source_start_sample, :source_end_sample,
                           :start_frame, :end_frame, :locked)
                   ON CONFLICT (version_id, id) DO UPDATE SET
                       block_id = excluded.block_id, track = excluded.track,
                       media_id = excluded.media_id, take_id = excluded.take_id,
                       source_start_us = excluded.source_start_us,
                       source_end_us = excluded.source_end_us,
                       source_start_sample = excluded.source_start_sample,
                       source_end_sample = excluded.source_end_sample,
                       start_frame = excluded.start_frame, end_frame = excluded.end_frame,
                       locked = excluded.locked""",
                _clip_values(clip),
            )

    def list_clips(self, version_id: str) -> list[TimelineClip]:
        rows = self._connection.execute(
            "SELECT * FROM timeline_clips WHERE version_id = ? ORDER BY start_frame, track, id",
            (version_id,),
        )
        return [_clip(row) for row in rows]

    def save_export(self, snapshot: ExportSnapshot) -> None:
        if any(clip.version_id != snapshot.version_id for clip in snapshot.clips):
            raise ValueError("An export snapshot cannot contain clips from another version")
        if not isinstance(snapshot.frame_rate, Fraction):
            raise TypeError("Export frame rate must be a Fraction")
        with self._connection:
            self._connection.execute(
                """INSERT INTO exports
                       (version_id, id, fps_num, fps_den, clips, paths, handle_frames, settings)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    snapshot.version_id,
                    snapshot.id,
                    snapshot.frame_rate.numerator,
                    snapshot.frame_rate.denominator,
                    _json([_clip_values(clip) for clip in snapshot.clips]),
                    _json([paths.stored_path(path) for path in snapshot.paths]),
                    snapshot.handle_frames,
                    _json(snapshot.settings),
                ),
            )

    def list_exports(self, version_id: str) -> list[ExportSnapshot]:
        rows = self._connection.execute(
            "SELECT * FROM exports WHERE version_id = ? ORDER BY rowid", (version_id,)
        )
        return [
            ExportSnapshot(
                version_id=version_id,
                id=row["id"],
                frame_rate=_rate(row),
                clips=tuple(_clip(clip) for clip in json.loads(row["clips"])),
                paths=tuple(paths.read_path(path) for path in json.loads(row["paths"])),
                handle_frames=row["handle_frames"],
                settings=json.loads(row["settings"]),
            )
            for row in rows
        ]

    def save_job(self, job: Job) -> None:
        with self._connection:
            self._connection.execute(
                """INSERT INTO jobs
                       (id, version_id, operation, inputs, parameters, model_version,
                        progress, state, result, error)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (id) DO UPDATE SET
                       version_id = excluded.version_id, operation = excluded.operation,
                       inputs = excluded.inputs, parameters = excluded.parameters,
                       model_version = excluded.model_version, progress = excluded.progress,
                       state = excluded.state, result = excluded.result, error = excluded.error""",
                (
                    job.id,
                    job.version_id,
                    job.operation,
                    _json(job.inputs),
                    _json(job.parameters),
                    job.model_version,
                    job.progress,
                    job.state,
                    _json(job.result),
                    job.error,
                ),
            )

    def list_jobs(self) -> list[Job]:
        rows = self._connection.execute("SELECT * FROM jobs ORDER BY rowid")
        return [
            Job(
                id=row["id"],
                version_id=row["version_id"],
                operation=row["operation"],
                inputs=json.loads(row["inputs"]),
                parameters=json.loads(row["parameters"]),
                model_version=row["model_version"],
                progress=row["progress"],
                state=row["state"],
                result=json.loads(row["result"]),
                error=row["error"],
            )
            for row in rows
        ]
