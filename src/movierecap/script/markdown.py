"""Split Obsidian notes into spoken paragraphs and source-video guidance."""

import re
from collections import Counter
from dataclasses import dataclass, field

from markdown_it import MarkdownIt
from markdown_it.token import Token

from movierecap.contracts import ScriptBlock, SourceInterval
from movierecap.project.store import ScriptImportBlock

_TIME = r"(?<![\d:])\d{1,6}:\d{2}(?::\d{2})?(?:[.,]\d{1,6})?(?![\d:])"
_DASH = r"[-–—−]"
_MARK = rf"(?:(?<!\w)с\s+)?(?P<start>{_TIME})(?:\s*{_DASH}\s*(?P<end>{_TIME}))?"
_MARKS = re.compile(_MARK, re.IGNORECASE)
_CHAIN = re.compile(r"\s*(?:→|->)\s*")
_FRONTMATTER = re.compile(
    r"\A---[ \t]*\n.*?^(?:---|\.\.\.)[ \t]*(?=\n|$)", re.DOTALL | re.MULTILINE
)
_COMMENT = re.compile(r"%%.*?(?:%%|\Z)", re.DOTALL)
_INTRO = re.compile(r"^(?:заход|вступление)\b", re.IGNORECASE)
_VIDEO = re.compile(r"^(?:кадры|видеоряд)\s*:", re.IGNORECASE)
_NEXT_NOTE = re.compile(r"^(?:реакция|юмор|акцент|шутка|пометка|примечание)\s*:", re.IGNORECASE)
_NOTE = re.compile(
    r"^(?:режисс[её]р|продолжительность|жанр|год(?: выпуска)?|страна|акт[её]ры|"
    r"для сверки|источники|для монтажа|монтаж|для озвучки|финал|звук)\s*:"
    r"|^таймкоды (?:я |относятся |обозначают )|^далее — полный пересказ",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class _Mark:
    start: int
    end: int | None
    raw: str
    line: int


@dataclass(eq=False)
class _Moment:
    marks: tuple[_Mark, ...]
    parent: "_Moment | None" = None


@dataclass
class _Section:
    level: int = 0
    episode: _Moment | None = None
    intro: bool = False
    has_speech: bool = False
    notes: list[str] = field(default_factory=list)
    frames: tuple[_Mark, ...] = ()


@dataclass
class _Paragraph:
    text: str
    section: _Section
    moment: _Moment | None
    anchored: bool
    notes: list[str]
    frames: tuple[_Mark, ...]


def _plain(token: Token) -> str:
    pieces = []
    for child in token.children or ():
        if child.type in {"softbreak", "hardbreak"}:
            pieces.append("\n")
        elif child.type in {"text", "code_inline"}:
            pieces.append(child.content)
    text = "".join(pieces)
    # Obsidian links use their label or target; embeds and markup are not spoken.
    text = re.sub(r"!\[\[[^\]]+\]\]", "", text)
    return re.sub(r"\[\[([^]|]+)(?:\|([^]]+))?\]\]", lambda m: m[2] or m[1], text).strip()


def _microseconds(value: str) -> int:
    whole, _, fraction = value.replace(",", ".").partition(".")
    *lead, minutes, seconds = map(int, whole.split(":"))
    if seconds >= 60 or (lead and minutes >= 60):
        raise ValueError(value)
    hours = lead[0] if lead else 0
    return (hours * 3600 + minutes * 60 + seconds) * 1_000_000 + int(fraction.ljust(6, "0"))


def _mark(match: re.Match[str], line: int, warnings: list[str]) -> _Mark | None:
    try:
        start = _microseconds(match["start"])
        end = _microseconds(match["end"]) if match["end"] is not None else None
        if end is not None and end <= start:
            raise ValueError
    except ValueError:
        warnings.append(f"Строка {line}: некорректный таймкод «{match[0]}».")
        return None
    return _Mark(start, end, match[0], line)


def _leading(
    text: str, line: int, warnings: list[str], *, heading: bool = False
) -> tuple[tuple[_Mark, ...], str, tuple[str, ...]]:
    match = _MARKS.search(text) if heading else _MARKS.match(text)
    marks, invalid = [], []
    end = 0
    while match:
        mark = _mark(match, line, warnings)
        if mark is None:
            invalid.append(f"Таймкод: {match[0]}")
        else:
            marks.append(mark)
        end = match.end()
        arrow = _CHAIN.match(text, end)
        if arrow is None:
            break
        match = _MARKS.match(text, arrow.end())
        if match is None:
            warnings.append(f"Строка {line}: после стрелки ожидался таймкод.")
            break
    rest = text[end:].lstrip(" \t\n.:;–—-") if end else text
    return tuple(marks), rest, tuple(invalid)


class _Parser:
    def __init__(self) -> None:
        self.paragraphs: list[_Paragraph] = []
        self.moments: list[_Moment] = []
        self.sections = [_Section()]
        self.current: _Moment | None = None
        self.pending_moment: _Moment | None = None
        self.pending: list[str] = []
        self.pending_frames: tuple[_Mark, ...] = ()
        self.warnings: list[str] = []

    def _heading(self, token: Token, text: str, line: int) -> None:
        level = int(token.tag[1:])
        while self.sections[-1].level >= level:
            self.sections.pop()
        parent = self.sections[-1]
        marks, _, invalid = _leading(text, line, self.warnings, heading=True)
        episode = self._moment(marks) if marks else parent.episode
        intro = bool(_INTRO.match(text)) or parent.intro
        self.sections.append(_Section(level, episode, intro, notes=list(invalid)))
        self.current = episode
        self.pending_moment = None

    def _moment(self, marks: tuple[_Mark, ...], parent: _Moment | None = None) -> _Moment:
        moment = _Moment(marks, parent)
        self.moments.append(moment)
        return moment

    def _flush_notes(self) -> None:
        if self.pending:
            if self.paragraphs:
                self.paragraphs[-1].notes.extend(self.pending)
            if self.pending_frames or any(_NEXT_NOTE.match(note) for note in self.pending):
                self.warnings.append("После последней пометки нет абзаца для озвучки.")

    def _note(self, text: str, line: int) -> None:
        if not text:
            return
        # An Obsidian callout is still an editorial note; recognize its title.
        text = re.sub(r"^\[![\w-]+\][+-]?\s*", "", text)
        section = self.sections[-1]
        if _VIDEO.match(text):
            marks = tuple(
                mark
                for match in _MARKS.finditer(text)
                if (mark := _mark(match, line, self.warnings)) is not None
            )
            if not marks:
                self.warnings.append(f"Строка {line}: в подсказке для кадров нет таймкода.")
            if section.has_speech:
                self.pending.append(text)
                self.pending_frames += marks
            else:
                section.notes.append(text)
                section.frames += marks
        elif _NEXT_NOTE.match(text):
            self.pending.append(text)
        elif section.has_speech:
            self.paragraphs[-1].notes.append(text)
        else:
            section.notes.append(text)

    def _speech(self, text: str, line: int) -> None:
        if not text:
            return
        if _NOTE.match(text) or _NEXT_NOTE.match(text) or _VIDEO.match(text):
            self._note(text, line)
            return
        section = self.sections[-1]
        marks, rest, invalid = _leading(text, line, self.warnings)
        moment = self._moment(marks, section.episode) if marks else self.current
        if marks:
            self.current = moment if not rest or section.episode is None else section.episode
        self.pending.extend(invalid)
        if not rest:
            if marks:
                self.pending_moment = moment
            return
        if _MARKS.search(rest):
            self.warnings.append(f"Строка {line}: таймкод внутри фразы оставлен в тексте.")
        section.has_speech = True
        self.paragraphs.append(
            _Paragraph(
                " ".join(rest.split()),
                section,
                moment,
                bool(marks) or (moment is not None and moment is self.pending_moment),
                self.pending.copy(),
                self.pending_frames,
            )
        )
        self.pending.clear()
        self.pending_frames = ()
        self.pending_moment = None

    def parse(self, markdown: str) -> None:
        markdown = markdown.replace("\r\n", "\n").replace("\r", "\n")
        # Keep source line numbers while hiding frontmatter and Obsidian comments.
        markdown = _FRONTMATTER.sub(lambda m: "\n" * m[0].count("\n"), markdown)
        markdown = _COMMENT.sub(lambda m: "\n" * m[0].count("\n"), markdown)
        tokens = MarkdownIt("commonmark").enable("table").parse(markdown)
        quote = 0
        for index, token in enumerate(tokens):
            if token.type == "blockquote_open":
                quote += 1
            elif token.type == "blockquote_close":
                quote -= 1
            elif token.type == "inline":
                opener = tokens[index - 1]
                text = _plain(token)
                line = (token.map or opener.map or [0])[0] + 1
                if quote:
                    self._note(text, line)
                elif opener.type == "heading_open":
                    self._heading(opener, text, line)
                elif opener.type == "paragraph_open":
                    self._speech(text, line)
        self._flush_notes()

    def _ends(self) -> dict[_Moment, tuple[SourceInterval, ...]]:
        intervals = {}
        for index, moment in enumerate(self.moments):
            next_mark = next(
                (
                    other.marks[0]
                    for other in self.moments[index + 1 :]
                    if other.parent is not moment
                ),
                None,
            )
            parent_windows = intervals.get(moment.parent, ())
            windows = []
            for offset, mark in enumerate(moment.marks):
                following = next_mark
                if offset + 1 < len(moment.marks):
                    following = moment.marks[offset + 1]
                end = mark.end
                if end is None:
                    candidates = [
                        interval.end_us
                        for interval in parent_windows
                        if interval.start_us <= mark.start < interval.end_us
                    ]
                    if following is not None and following.start > mark.start:
                        candidates.append(following.start)
                    end = min(candidates, default=None)
                if end is not None:
                    windows.append(SourceInterval(mark.start, end))
            intervals[moment] = tuple(windows)
        return intervals

    def blocks(self, version_id: str) -> tuple[ScriptImportBlock, ...]:
        windows = self._ends()
        # Intro / explicit footage can point anywhere in the film. Prefer a known episode
        # beginning at that timestamp, then the next authored source boundary.
        boundaries: dict[int, int | None] = {}
        for moment in self.moments:
            for mark in moment.marks:
                if mark.start not in boundaries or mark.end is not None:
                    boundaries[mark.start] = mark.end
        starts = sorted(boundaries)
        warned = set()

        def warn(mark: _Mark) -> None:
            if mark not in warned:
                self.warnings.append(
                    f"Строка {mark.line}: не определён конец интервала «{mark.raw}»."
                )
                warned.add(mark)

        result = []
        counts = Counter(paragraph.moment for paragraph in self.paragraphs)
        for order, paragraph in enumerate(self.paragraphs):
            section = paragraph.section
            moment = paragraph.moment
            notes = [*section.notes, *paragraph.notes]
            frames = paragraph.frames or section.frames
            if frames:
                chosen = []
                for mark in frames:
                    end = mark.end or boundaries.get(mark.start)
                    if end is None:
                        end = next((start for start in starts if start > mark.start), None)
                    if end is None:
                        warn(mark)
                    else:
                        chosen.append(SourceInterval(mark.start, end))
                intervals = tuple(chosen)
            else:
                intervals = windows.get(moment, ())
                if moment is not None:
                    for mark in moment.marks:
                        if not any(window.start_us == mark.start for window in intervals):
                            warn(mark)
                            notes.append(f"Таймкод: {mark.raw}")
            result.append(
                ScriptImportBlock(
                    ScriptBlock(
                        version_id=version_id,
                        order=order,
                        text=paragraph.text,
                        notes="\n".join(notes),
                        source_intervals=intervals,
                        is_intro=section.intro,
                    ),
                    tuple(mark.start for mark in moment.marks)
                    if moment is not None and (paragraph.anchored or counts[moment] == 1)
                    else (),
                )
            )
        return tuple(result)


def parse(markdown: str, version_id: str) -> tuple[tuple[ScriptImportBlock, ...], tuple[str, ...]]:
    parser = _Parser()
    parser.parse(markdown)
    blocks = parser.blocks(version_id)
    if not blocks:
        parser.warnings.append("В сценарии не найдено абзацев для озвучки.")
    return blocks, tuple(parser.warnings)
