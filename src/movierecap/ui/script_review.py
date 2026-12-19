"""Review the stored and incoming scripts before applying an import."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QPlainTextEdit,
    QScrollArea,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from movierecap.contracts import ScriptBlock
from movierecap.script import ImportPreview, resolve_import


def _column(title: str) -> tuple[QWidget, QPlainTextEdit]:
    page = QWidget()
    text = QPlainTextEdit()
    text.setReadOnly(True)
    text.setAccessibleName(title)
    layout = QVBoxLayout(page)
    layout.addWidget(QLabel(title))
    layout.addWidget(text)
    return page, text


def _contents(blocks) -> str:
    return "\n\n".join(f"{block.order + 1:02}. {block.text}" for block in blocks)


def _summary(preview: ImportPreview, current: dict[str, ScriptBlock]) -> str:
    incoming = {block.id: block for block in preview.blocks}
    old_ids, new_ids = current.keys(), incoming.keys()
    shared = new_ids & old_ids
    modified = sum(
        (
            incoming[key].text,
            incoming[key].notes,
            incoming[key].source_intervals,
            incoming[key].is_intro,
        )
        != (
            current[key].text,
            current[key].notes,
            current[key].source_intervals,
            current[key].is_intro,
        )
        for key in shared
    )
    moved = sum(incoming[key].order != current[key].order for key in shared)
    return (
        f"Новых: {len(new_ids - old_ids)} · В архив: {len(old_ids - new_ids)}"
        f" · Изменено: {modified} · Перенесено: {moved}"
    )


def review_import(
    parent: QWidget, preview: ImportPreview, current: dict[str, ScriptBlock]
) -> ImportPreview | None:
    dialog = QDialog(parent)
    dialog.setWindowTitle("Импорт сценария · Было / Стало")
    dialog.resize(870, 605)
    layout = QVBoxLayout(dialog)
    counts = QLabel()
    layout.addWidget(counts)
    columns = QSplitter()
    before_page, before = _column("Было")
    after_page, after = _column("Стало")
    before.setPlainText(_contents(current.values()))
    columns.addWidget(before_page)
    columns.addWidget(after_page)
    layout.addWidget(columns, 2)
    details_page, details = _column("Изменения и предупреждения")
    layout.addWidget(details_page, 1)

    choices: dict[str, QComboBox] = {}
    if preview.ambiguities:
        layout.addWidget(QLabel("Выберите привязки для неоднозначных абзацев:"))
        area = QScrollArea()
        area.setWidgetResizable(True)
        content = QWidget()
        form = QFormLayout(content)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        blocks = {block.id: block for block in preview.blocks}
        for ambiguity in preview.ambiguities:
            block = blocks[ambiguity.block_id]
            combo = QComboBox()
            combo.addItem("Создать новый абзац")
            for candidate in ambiguity.candidates:
                old = candidate.block
                combo.addItem(f"{old.order + 1:02}. {old.text[:72]} — {candidate.reason}", old.id)
                combo.setItemData(combo.count() - 1, old.text, Qt.ItemDataRole.ToolTipRole)
            form.addRow(f"{block.order + 1:02}. {block.text[:72]}", combo)
            choices[block.id] = combo
        area.setWidget(content)
        layout.addWidget(area, 1)

    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
    apply = buttons.addButton("Применить", QDialogButtonBox.ButtonRole.AcceptRole)
    buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("Отмена")
    buttons.rejected.connect(dialog.reject)
    buttons.accepted.connect(dialog.accept)
    layout.addWidget(buttons)
    reviewed = preview

    def update() -> None:
        nonlocal reviewed
        try:
            reviewed = resolve_import(
                preview, {block_id: combo.currentData() for block_id, combo in choices.items()}
            )
        except ValueError as exc:
            counts.setText(str(exc))
            after.clear()
            details.clear()
            apply.setEnabled(False)
            return
        counts.setText(_summary(reviewed, current))
        after.setPlainText(_contents(reviewed.blocks))
        messages = [*reviewed.changes, *(f"⚠ {warning}" for warning in reviewed.warnings)]
        details.setPlainText("\n".join(messages) or "Изменений нет.")
        apply.setEnabled(True)

    for combo in choices.values():
        combo.currentIndexChanged.connect(update)
    update()
    try:
        return reviewed if dialog.exec() == QDialog.DialogCode.Accepted else None
    finally:
        dialog.deleteLater()
