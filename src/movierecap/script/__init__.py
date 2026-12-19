"""Preview and apply explicit imports of Obsidian scripts."""

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from difflib import SequenceMatcher
from pathlib import Path, PurePath

from movierecap.contracts import ScriptBlock
from movierecap.project import ProjectStore
from movierecap.project.store import ScriptImportBlock, ScriptState

from .markdown import parse

__all__ = [
    "ImportAmbiguity",
    "ImportCandidate",
    "ImportPreview",
    "apply_import",
    "preview_import",
    "resolve_import",
    "script_path",
]


@dataclass(frozen=True, slots=True)
class ImportCandidate:
    block: ScriptBlock
    reason: str


@dataclass(frozen=True, slots=True)
class ImportAmbiguity:
    block_id: str
    reason: str
    candidates: tuple[ImportCandidate, ...]


@dataclass(frozen=True, slots=True)
class _Plan:
    state: ScriptState
    markdown: str
    path: PurePath
    source: tuple[ScriptImportBlock, ...]
    matches: tuple[tuple[str, str], ...]
    warnings: tuple[str, ...]
    ambiguities: tuple[ImportAmbiguity, ...]


@dataclass(frozen=True, slots=True)
class ImportPreview:
    blocks: tuple[ScriptBlock, ...]
    warnings: tuple[str, ...]
    changes: tuple[str, ...]
    ambiguities: tuple[ImportAmbiguity, ...]
    _plan: _Plan = field(repr=False)
    _choices: tuple[tuple[str, str | None], ...] = field(repr=False)


def script_path(store: ProjectStore, version_id: str) -> PurePath | None:
    """Return the stored path reference, relative to the project when possible."""
    return store.script_path(version_id)


def _speech(item: ScriptImportBlock) -> str:
    return " ".join(item.block.text.split())


def _legacy_source(block: ScriptBlock) -> ScriptImportBlock:
    return ScriptImportBlock(block, tuple(interval.start_us for interval in block.source_intervals))


def _neighbors(index: int, ids: list[str], matched: Mapping[str, str]) -> tuple[str | None, ...]:
    left = matched.get(ids[index - 1]) if index else None
    right = matched.get(ids[index + 1]) if index + 1 < len(ids) else None
    return left, right


def _matches(
    previous: tuple[ScriptImportBlock, ...],
    archived: tuple[ScriptImportBlock, ...],
    source: tuple[ScriptImportBlock, ...],
) -> dict[str, str]:
    old_texts = Counter(map(_speech, previous))
    new_texts = Counter(map(_speech, source))
    old_markers = Counter(item.anchors for item in previous)
    new_markers = Counter(item.anchors for item in source)
    archived_markers: dict[str, set[tuple[int, ...]]] = {}
    for item in archived:
        archived_markers.setdefault(_speech(item), set()).add(item.anchors)
    archive_anchors = {item.anchors for item in archived if item.anchors}
    old_ids = [item.block.id for item in previous]
    new_ids = [item.block.id for item in source]
    old_identity = {block_id: block_id for block_id in old_ids}
    old_unique = {text: item for item in previous if old_texts[text := _speech(item)] == 1}

    def competing_archive(old: ScriptImportBlock, new: ScriptImportBlock) -> bool:
        markers = archived_markers.get(_speech(new))
        if new.anchors in archive_anchors and new.anchors != old.anchors:
            return True
        return markers is not None and (
            not new.anchors or new.anchors != old.anchors or new.anchors in markers
        )

    matched = {
        item.block.id: old_unique[text].block.id
        for item in source
        if new_texts[text := _speech(item)] == 1
        and text in old_unique
        and not competing_archive(old_unique[text], item)
    }

    def evidence(old_index: int, new_index: int) -> tuple[bool, bool]:
        marker = previous[old_index].anchors
        same_marker = (
            bool(marker)
            and marker == source[new_index].anchors
            and old_markers[marker] == new_markers[marker] == 1
        )
        neighbors = _neighbors(new_index, new_ids, matched)
        old_neighbors = _neighbors(old_index, old_ids, old_identity)
        return same_marker, all(neighbors) and neighbors == old_neighbors

    # Match exact duplicates only if their context identifies one counterpart on both sides.
    # An edited paragraph can retain its ID at a unique time anchor or between two stable
    # neighbors; weaker evidence is shown to the author instead.
    for exact in (True, False):
        used = set(matched.values())
        proposals = {}
        for new_index, item in enumerate(source):
            if item.block.id in matched:
                continue
            text = _speech(item)
            if not exact and (
                old_texts[text]
                or text in archived_markers
                or item.anchors in archive_anchors
                or new_texts[text] != 1
            ):
                continue
            candidates = []
            for old_index, old in enumerate(previous):
                if old.block.id in used:
                    continue
                old_text = _speech(old)
                if (old_text == text) != exact:
                    continue
                if exact and competing_archive(old, item):
                    continue
                if not exact and (new_texts[old_text] or old_texts[old_text] != 1):
                    continue
                mark, between = evidence(old_index, new_index)
                if between and not exact:
                    between = SequenceMatcher(None, old_text, text, autojunk=False).ratio() >= 0.6
                if mark or between:
                    candidates.append(old.block.id)
            if len(candidates) == 1:
                proposals[item.block.id] = candidates[0]
        counts = Counter(proposals.values())
        matched.update((new, old) for new, old in proposals.items() if counts[old] == 1)
    return matched


def _ambiguities(
    state: ScriptState,
    previous: tuple[ScriptImportBlock, ...],
    archived: tuple[ScriptImportBlock, ...],
    source: tuple[ScriptImportBlock, ...],
    matches: Mapping[str, str],
) -> tuple[ImportAmbiguity, ...]:
    active_ids = [item.block.id for item in previous]
    new_ids = [item.block.id for item in source]
    current = {block.id: block for block in (*state.blocks, *state.archived)}
    bound = set(matches.values())
    available = [item for item in previous if item.block.id not in bound]
    positions = {block_id: index for index, block_id in enumerate(active_ids)}
    result = []
    for index, item in enumerate(source):
        if item.block.id in matches:
            continue
        candidates = []
        text = _speech(item)
        marker = item.anchors
        left, right = _neighbors(index, new_ids, matches)
        for old in (*available, *archived):
            old_id = old.block.id
            old_text = _speech(old)
            position = positions.get(old_id)
            if old_text == text:
                reason = "Тот же текст" if position is not None else "Тот же текст в архиве"
                if marker and marker == old.anchors:
                    reason += ", совпадает временная метка"
            elif marker and marker == old.anchors:
                reason = "Совпадает временная метка"
                if position is None:
                    reason += " архивного абзаца"
            elif position is None:
                continue
            elif (
                item.block.source_intervals
                and item.block.source_intervals == old.block.source_intervals
            ):
                reason = "Тот же интервал эпизода"
            elif (
                left is not None
                and right is not None
                and positions[left] < position < positions[right]
            ):
                reason = "Между теми же соседними абзацами"
            else:
                similarity = SequenceMatcher(None, old_text, text, autojunk=False)
                if similarity.quick_ratio() < 0.75 or similarity.ratio() < 0.75:
                    continue
                reason = "Похожий текст"
            candidates.append(ImportCandidate(current[old_id], reason))
        if candidates:
            result.append(
                ImportAmbiguity(
                    item.block.id, "Не удалось однозначно определить абзац.", tuple(candidates)
                )
            )
    return tuple(result)


def _merged(
    old: ScriptBlock, incoming: ScriptBlock, baseline: ScriptBlock, *, restore: bool
) -> ScriptBlock:
    def merge(name: str):
        value = getattr(incoming, name)
        return getattr(old, name) if not restore and value == getattr(baseline, name) else value

    text = merge("text")
    return replace(
        incoming,
        id=old.id,
        text=text,
        text_version=old.text_version + (text != old.text),
        notes=merge("notes"),
        source_intervals=merge("source_intervals"),
        is_intro=merge("is_intro"),
    )


def _label(block: ScriptBlock) -> str:
    text = block.text[:65].rstrip()
    return f"абзац {block.order + 1} «{text}{'…' if len(block.text) > 65 else ''}»"


def _preview(plan: _Plan, choices: Mapping[str, str | None]) -> ImportPreview:
    current = {block.id: block for block in (*plan.state.blocks, *plan.state.archived)}
    archived = {block.id for block in plan.state.archived}
    imported = {item.block.id: item.block for item in plan.state.imported}
    matches = dict(plan.matches)
    matches.update((new, old) for new, old in choices.items() if old is not None)
    unresolved = tuple(item for item in plan.ambiguities if item.block_id not in choices)
    ambiguous_ids = {item.block_id for item in unresolved}
    warnings = list(plan.warnings)
    changes, blocks = [], []
    for item in plan.source:
        incoming = item.block
        old_id = matches.get(incoming.id)
        if old_id is None:
            blocks.append(incoming)
            changes.append(f"Добавлен {_label(incoming)}.")
            if incoming.id in ambiguous_ids:
                warnings.append(
                    f"Неоднозначное совпадение: {_label(incoming)}. "
                    "Без выбора будет создан новый абзац."
                )
            continue
        old = current[old_id]
        restore = old_id in archived
        block = _merged(old, incoming, imported.get(old_id, old), restore=restore)
        blocks.append(block)
        if restore:
            changes.append(f"Восстановлен из архива {_label(block)} вместе с дублями и клипами.")
        elif block.order != old.order:
            changes.append(f"Перенос: абзац {old.order + 1} → {block.order + 1}.")
        if block.text != old.text:
            changes.append(f"Изменён текст: {_label(old)} → {_label(block)}. Проверьте озвучку.")
        if (block.source_intervals, block.is_intro) != (old.source_intervals, old.is_intro):
            changes.append(f"Изменены подсказки для видеоряда: {_label(block)}.")
        if block.notes != old.notes:
            changes.append(f"Изменены пометки: {_label(block)}.")
    used = set(matches.values())
    for old in plan.state.blocks:
        if old.id not in used:
            changes.append(f"В архив: {_label(old)}. Дубли и клипы сохранены.")
    return ImportPreview(
        tuple(blocks), tuple(warnings), tuple(changes), unresolved, plan, tuple(choices.items())
    )


def preview_import(store: ProjectStore, version_id: str, path: Path) -> ImportPreview:
    """Read the selected file and compare it with the version, without saving anything."""
    path = Path(path).absolute()
    markdown = path.read_bytes().decode("utf-8")
    state = store.script_state(version_id)
    source, warnings = parse(markdown.removeprefix("\ufeff"), version_id)
    imported = {item.block.id: item for item in state.imported}
    previous = tuple(imported.get(block.id, _legacy_source(block)) for block in state.blocks)
    previous = tuple(sorted(previous, key=lambda item: item.block.order))
    archived = tuple(imported.get(block.id, _legacy_source(block)) for block in state.archived)
    if (
        state.markdown == markdown
        and len(previous) == len(source)
        and all(
            old.block.id in imported and _speech(old) == _speech(new)
            for old, new in zip(previous, source, strict=True)
        )
    ):
        # A byte-for-byte unchanged note is the saved sequence, even with repeated prose.
        matches = {new.block.id: old.block.id for old, new in zip(previous, source, strict=True)}
    else:
        matches = _matches(previous, archived, source)
    reference = path.relative_to(store.directory) if path.is_relative_to(store.directory) else path
    plan = _Plan(
        state,
        markdown,
        reference,
        source,
        tuple(matches.items()),
        warnings,
        _ambiguities(state, previous, archived, source, matches),
    )
    return _preview(plan, {})


def resolve_import(preview: ImportPreview, choices: Mapping[str, str | None]) -> ImportPreview:
    """Recalculate the preview after explicit old-block or create-new selections."""
    selections = dict(preview._choices)
    allowed = {
        item.block_id: {candidate.block.id for candidate in item.candidates}
        for item in preview._plan.ambiguities
    }
    for new_id, old_id in choices.items():
        if new_id not in allowed or (old_id is not None and old_id not in allowed[new_id]):
            raise ValueError("Недопустимый выбор абзаца для импорта")
        selections[new_id] = old_id
    bound = [old_id for old_id in selections.values() if old_id is not None]
    if len(bound) != len(set(bound)):
        raise ValueError("Старый абзац можно привязать только один раз")
    return _preview(preview._plan, selections)


def apply_import(store: ProjectStore, preview: ImportPreview) -> None:
    """Commit this preview atomically if its file and version still match."""
    plan = preview._plan
    path = store.resolve_path(plan.path)
    try:
        unchanged = path.read_bytes() == plan.markdown.encode("utf-8")
    except OSError as error:
        raise ValueError("Файл сценария недоступен. Откройте предпросмотр заново.") from error
    if not unchanged:
        raise ValueError("Файл сценария изменился. Откройте предпросмотр заново.")
    imported = tuple(
        replace(item, block=replace(item.block, id=block.id))
        for block, item in zip(preview.blocks, plan.source, strict=True)
    )
    store.write_script_import(plan.state, plan.path, plan.markdown, preview.blocks, imported)
