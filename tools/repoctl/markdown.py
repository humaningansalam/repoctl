from __future__ import annotations

import csv
import json
import re
import string
from dataclasses import dataclass
from typing import Any

from markdown_it import MarkdownIt
from markdown_it.rules_inline import html_inline
from markdown_it.rules_inline.state_inline import StateInline
from markdown_it.token import Token

from .io import RepoctlError, source_lines


def _record_comment_source(state: StateInline, silent: bool) -> bool:
    """Keep the parser's source span for real HTML comments."""
    start = state.pos
    matched = html_inline(state, silent)
    if matched and not silent and state.tokens[-1].content.startswith("<!--"):
        state.tokens[-1].meta["comment_source_range"] = (start, state.pos)
    return matched


_MARKDOWN = MarkdownIt("commonmark")
_MARKDOWN.inline.ruler.at("html_inline", _record_comment_source)


def escape_inline_text(text: str) -> str:
    """Escape punctuation for a plain-text Markdown inline."""
    # Every ASCII punctuation character is backslash-escapable in CommonMark.
    return "".join("\\" + character if character in string.punctuation else character for character in text)


def inline_plain_text(source: str) -> str:
    """Read the displayed text of an authored inline label; keep its source separately."""
    def contents(tokens: list[Token]) -> str:
        return "".join(
            contents(token.children) if token.children is not None
            else token.content if token.type in {"text", "code_inline"}
            else "\n" if token.type in {"softbreak", "hardbreak"}
            else ""
            for token in tokens
        )

    return contents(_MARKDOWN.parseInline(source)[0].children or [])


def plain_text_block(text: str) -> str:
    """Encode plain-text paragraphs without introducing indented code blocks."""
    result: list[str] = []
    for line in source_lines(text):
        indentation = line[:len(line) - len(line.lstrip(" \t"))]
        content = line[len(indentation):]
        if content.rstrip("\r\n"):
            indentation = "".join(f"&#{ord(character)};" for character in indentation)
        result.append(indentation + escape_inline_text(content))
    return "".join(result)


def _heading_label(inline: Token) -> str:
    """Omit parsed comments without reconstructing the authored inline markup."""
    label = inline.content
    for token in reversed(inline.children or []):
        if "comment_source_range" in token.meta:
            start, end = token.meta["comment_source_range"]
            label = label[:start] + label[end:]
    return label.strip()


@dataclass(frozen=True)
class SectionRange:
    heading: str
    start: int
    body_start: int
    end: int


def _frontmatter_bounds(text: str) -> tuple[int, int] | None:
    opening = re.match(r"\A---(?:\r\n?|\n)", text)
    if opening is None:
        return None
    closing = re.search(r"(?:\A|(?<=[\r\n]))---(?:\r\n?|\n|$)", text[opening.end():])
    if closing is None:
        raise RepoctlError("frontmatter closing delimiter missing", code="invalid_frontmatter")
    return opening.end(), opening.end() + closing.end()


def _parse_scalar(value: str) -> Any:
    value = value.strip()
    if not value:
        return ""
    try:
        return json.loads(value)
    except ValueError:
        pass
    if len(value) >= 2 and value[0] == value[-1] == "'":
        return value[1:-1].replace("''", "'")
    if value.startswith("[") and value.endswith("]"):
        return [part.strip().strip("'") for part in next(csv.reader([value[1:-1]], skipinitialspace=True)) if part.strip()]
    return value


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    bounds = _frontmatter_bounds(text)
    if bounds is None:
        return {}, text
    start, end = bounds
    data: dict[str, Any] = {}
    for line in source_lines(text[start:end])[:-1]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, separator, value = line.partition(":")
        key = key.strip()
        if not separator or not key:
            raise RepoctlError("expected a frontmatter key and value", code="invalid_frontmatter")
        if key in data:
            raise RepoctlError(f"duplicate frontmatter key: {key}", code="duplicate_frontmatter_key")
        data[key] = _parse_scalar(value)
    return data, text[end:]


def replace_frontmatter_line(text: str, key: str, value: str | None) -> str:
    """Set or remove one scalar field while preserving unrelated source text."""
    parse_frontmatter(text)
    bounds = _frontmatter_bounds(text)
    newline_match = re.search(r"\r\n?|\n", text)
    newline = newline_match.group() if newline_match else "\n"
    if bounds is None:
        if value is None:
            return text
        return f"---{newline}{key}: {value}{newline}---{newline}{text}"
    start, end = bounds
    offset = start
    lines = source_lines(text[start:end])
    for line in lines[:-1]:
        if line.partition(":")[0].strip() == key:
            if value is None:
                return text[:offset] + text[offset + len(line):]
            ending = line[len(line.rstrip("\r\n")):]
            return text[:offset] + f"{key}: {value}" + ending + text[offset + len(line):]
        offset += len(line)
    if value is None:
        return text
    closing_start = end - len(lines[-1])
    return text[:closing_start] + f"{key}: {value}{newline}" + text[closing_start:]


def _source_line_offsets(text: str) -> list[int]:
    """Map CommonMark line numbers to offsets without normalizing source text."""
    offsets = [0]
    for line in source_lines(text):
        offsets.append(offsets[-1] + len(line))
    return offsets


def _document_ranges(text: str) -> tuple[list[tuple[str, int, int]], list[tuple[int, int, int]]]:
    """Use parsed block structure only; all returned ranges address the source."""
    offsets = _source_line_offsets(text)
    tokens = _MARKDOWN.parse(text)
    headings: list[tuple[str, int, int]] = []
    items: list[tuple[int, int, int]] = []
    for index, token in enumerate(tokens):
        if token.map is None:
            continue
        start, end = (offsets[line] for line in token.map)
        if token.type == "heading_open" and token.tag == "h2" and token.level == 0:
            headings.append(("## " + _heading_label(tokens[index + 1]), start, end))
        elif token.type == "list_item_open" and token.level == 1 and token.markup in {"-", "+", "*"}:
            items.append((start, end, token.map[0] + 1))
    return headings, items


def section_ranges(text: str) -> list[SectionRange]:
    headings, _items = _document_ranges(text)
    return [
        SectionRange(heading, start, body_start, headings[index + 1][1] if index + 1 < len(headings) else len(text))
        for index, (heading, start, body_start) in enumerate(headings)
    ]


def bullet_item_ranges(text: str) -> list[tuple[int, int, int]]:
    """Return start offset, end offset, and first line for each document-level bullet."""
    _headings, items = _document_ranges(text)
    return items


def find_section(text: str, heading: str) -> SectionRange:
    wanted = heading if heading.startswith("## ") else f"## {heading}"
    matches = [section for section in section_ranges(text) if section.heading == wanted]
    if not matches:
        raise RepoctlError(f"section missing: {wanted}", code="missing_section")
    if len(matches) > 1:
        raise RepoctlError(f"duplicate section: {wanted}", code="duplicate_section")
    return matches[0]


def section_body(text: str, heading: str) -> str:
    """Read authored section content without stripping meaningful indentation."""
    return section_content(text, find_section(text, heading))


def section_content(text: str, section: SectionRange) -> str:
    lines = source_lines(text[section.body_start:section.end])
    start, end = 0, len(lines)
    while start < end and not lines[start].strip(" \t\r\n"):
        start += 1
    while end > start and not lines[end - 1].strip(" \t\r\n"):
        end -= 1
    return "".join(lines[start:end]).rstrip("\r\n")


def has_section(text: str, heading: str) -> bool:
    try:
        find_section(text, heading)
    except RepoctlError as exc:
        if exc.code == "missing_section":
            return False
        raise
    return True


def document_block_ranges(text: str) -> list[tuple[int, int]]:
    """Return only document-level block spans, in authored order."""
    offsets = _source_line_offsets(text)
    return [
        (offsets[token.map[0]], offsets[token.map[1]])
        for token in _MARKDOWN.parse(text) if token.level == 0 and token.map is not None
    ]


def insert_document_block(text: str, position: int, block: str) -> tuple[str, int]:
    """Insert a block between source ranges and return its exact start."""
    newline_match = re.search(r"\r\n?|\n", text)
    newline = newline_match.group() if newline_match else "\n"
    block = re.sub(r"\r\n?|\n", lambda _match: newline, block)
    prefix, suffix = text[:position], text[position:]
    if prefix and not prefix.endswith(newline * 2):
        prefix += newline if prefix.endswith(("\r", "\n")) else newline * 2
    start = len(prefix)
    if not block.endswith(newline):
        block += newline
    if suffix and not block.endswith(newline * 2):
        block += newline
    return prefix + block + suffix, start


def record_section_entry(text: str, heading: str, entry: str) -> str:
    """Record a document-level entry without appending inside an authored block."""
    newline_match = re.search(r"\r\n?|\n", text)
    newline = newline_match.group() if newline_match else "\n"
    entry = re.sub(r"\r\n?|\n", lambda _match: newline, entry).strip("\r\n")
    try:
        section = find_section(text, heading)
    except RepoctlError as exc:
        if exc.code != "missing_section":
            raise
        section = None
    if section is not None and not entry:
        return text
    heading_text = f"## {heading}{newline}{newline}" if section is None else ""
    block = heading_text + entry

    def record_at(position: int) -> str | None:
        updated, start = insert_document_block(text, position, block)
        try:
            recorded = find_section(updated, heading)
        except RepoctlError as exc:
            if exc.code == "missing_section":
                return None
            raise
        if section is None and recorded.start != start:
            return None
        if entry:
            entry_start = start + len(heading_text)
            offsets = _source_line_offsets(updated)
            if not any(
                token.type == "paragraph_open" and token.level == 0 and token.map is not None
                and offsets[token.map[0]] == entry_start
                for token in _MARKDOWN.parse(updated)
            ):
                return None
        return updated

    appended = record_at(section.end if section is not None else len(text))
    if appended is not None:
        return appended
    blocks = document_block_ranges(text)
    if section is not None:
        candidates = [start for start, _end in blocks if section.body_start <= start < section.end]
        position = candidates[-1] if candidates else section.body_start
    else:
        terminal_start = blocks[-1][0] if blocks else 0
        owners = [candidate for candidate in section_ranges(text) if candidate.start <= terminal_start < candidate.end]
        position = owners[-1].start if owners else 0
    recorded = record_at(position)
    if recorded is None:
        raise RepoctlError("Could not record the document section entry", code="section_entry_failed")
    return recorded
