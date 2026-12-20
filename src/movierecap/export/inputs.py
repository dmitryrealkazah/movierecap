"""Metadata frozen with a timeline so two output formats use the same inputs."""

from dataclasses import dataclass
from pathlib import Path, PurePath

from movierecap.contracts import ExportSnapshot, MediaAsset, RecapVersion, ScriptBlock, Take
from movierecap.project import ProjectStore
from movierecap.project.paths import resolve_path


@dataclass(frozen=True, slots=True)
class ExportInputs:
    directory: Path
    version: RecapVersion
    blocks: tuple[ScriptBlock, ...]
    takes: tuple[Take, ...]
    media: tuple[MediaAsset, ...]

    @classmethod
    def capture(cls, store: ProjectStore, snapshot: ExportSnapshot) -> "ExportInputs":
        ids = dict.fromkeys(
            media_id
            for media_id in (store.project.film_id, *(clip.media_id for clip in snapshot.clips))
            if media_id is not None
        )
        media = tuple(store.get_media(media_id) for media_id in ids)
        if any(asset is None for asset in media):
            raise ValueError("Фильм одного из планов недоступен.")
        return cls(
            store.directory,
            store.get_version(snapshot.version_id),
            tuple(store.list_blocks(snapshot.version_id)),
            tuple(store.list_takes(snapshot.version_id)),
            tuple(asset for asset in media if asset is not None),
        )

    def get_version(self, version_id: str) -> RecapVersion:
        if version_id != self.version.id:
            raise KeyError(version_id)
        return self.version

    def list_blocks(self, version_id: str) -> tuple[ScriptBlock, ...]:
        self.get_version(version_id)
        return self.blocks

    def list_takes(self, version_id: str, block_id: str | None = None) -> tuple[Take, ...]:
        self.get_version(version_id)
        if block_id is None:
            return self.takes
        return tuple(take for take in self.takes if take.block_id == block_id)

    def get_media(self, media_id: str | None = None) -> MediaAsset | None:
        if media_id is None:
            return self.media[0] if self.media else None
        return next((asset for asset in self.media if asset.id == media_id), None)

    def resolve_path(self, path: PurePath) -> Path:
        return resolve_path(self.directory, path)
