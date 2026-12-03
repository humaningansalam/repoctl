from __future__ import annotations

import csv
import json
import re
from dataclasses import dataclass
from typing import Any

from markdown_it import MarkdownIt
from markdown_it.rules_inline import html_inline
from markdown_it.rules_inline.state_inline import StateInline
from markdown_it.token import Token

from .io import RepoctlError


def _record_comment_source(state: StateInline, silent: bool) -> bool:
    """Keep the parser's source span for real HTML comments."""
    start = state.pos
    matched = html_inline(state, silent)
    if matched and not silent and state.tokens[-1].content.startswith("<!--"):
        state.tokens[-1].meta["comment_source_range"] = (start, state.pos)
    return matched


_MARKDOWN = MarkdownIt("commonmark")
_MARKDOWN.inline.ruler.at("html_inline", _record_comment_source)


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
    opening = re.match(r"\A---\r?\n", text)
    if opening is None:
        return None
    closing = re.search(r"^---(?:\r?\n|$)", text[opening.end():], re.MULTILINE)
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
    for line in text[start:end].splitlines()[:-1]:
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
    newline = "\r\n" if "\r\n" in text else "\n"
    if bounds is None:
        if value is None:
            return text
        return f"---{newline}{key}: {value}{newline}---{newline}{text}"
    start, end = bounds
    offset = start
    lines = text[start:end].splitlines(keepends=True)
    for line in lines[:-1]:
        if line.partition(":")[0].strip() == key:
            if value is None:
                return text[:offset] + text[offset + len(line):]
            ending = "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""
            return text[:offset] + f"{key}: {value}" + ending + text[offset + len(line):]
        offset += len(line)
    if value is None:
        return text
    closing_start = end - len(lines[-1])
    return text[:closing_start] + f"{key}: {value}{newline}" + text[closing_start:]


def _source_line_offsets(text: str) -> list[int]:
    """Map CommonMark line numbers to offsets without normalizing source text."""
    offsets = [0, *(match.end() for match in re.finditer(r"\r\n?|\n", text))]
    if offsets[-1] != len(text):
        offsets.append(len(text))
    return offsets


def _document_ranges(text: str) -> tuple[list[tuple[str, int, int]], list[tuple[int, int]]]:
    """Use parsed block structure only; all returned ranges address the source."""
    offsets = _source_line_offsets(text)
    tokens = _MARKDOWN.parse(text)
    headings: list[tuple[str, int, int]] = []
    items: list[tuple[int, int]] = []
    for index, token in enumerate(tokens):
        if token.map is None:
            continue
        start, end = (offsets[line] for line in token.map)
        if token.type == "heading_open" and token.tag == "h2" and token.level == 0:
            headings.append(("## " + _heading_label(tokens[index + 1]), start, end))
        elif token.type == "list_item_open" and token.level == 1:
            items.append((start, end))
    return headings, items


def section_ranges(text: str) -> list[SectionRange]:
    headings, _items = _document_ranges(text)
    return [
        SectionRange(heading, start, body_start, headings[index + 1][1] if index + 1 < len(headings) else len(text))
        for index, (heading, start, body_start) in enumerate(headings)
    ]


def list_item_ranges(text: str) -> list[tuple[int, int]]:
    """Return source ranges for document-level list items and their contents."""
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


def has_section(text: str, heading: str) -> bool:
    try:
        find_section(text, heading)
    except RepoctlError as exc:
        if exc.code == "missing_section":
            return False
        raise
    return True


def append_section_entry(text: str, heading: str, entry: str) -> str:
    newline = "\r\n" if "\r\n" in text else "\n"
    entry = entry.replace("\r\n", "\n").replace("\n", newline).rstrip("\r\n") + newline
    try:
        section = find_section(text, heading)
    except RepoctlError as exc:
        if exc.code != "missing_section":
            raise
        separator = "" if text.endswith(newline * 2) else newline if text.endswith(newline) else newline * 2
        return text + separator + f"## {heading}{newline}{newline}" + entry
    prefix, suffix = text[:section.end], text[section.end:]
    if not prefix.endswith(newline):
        prefix += newline
    return prefix + entry + (newline if suffix else "") + suffix
