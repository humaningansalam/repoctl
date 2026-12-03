from __future__ import annotations

import csv
import json
import re
from dataclasses import dataclass
from typing import Any

from .io import RepoctlError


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


def _without_comments(line: str, in_comment: bool) -> tuple[str, bool]:
    if in_comment:
        if "-->" not in line:
            return "", True
        line = line.split("-->", 1)[1]
        in_comment = False
    while "<!--" in line:
        before, after = line.split("<!--", 1)
        if "-->" in after:
            line = before + after.split("-->", 1)[1]
        else:
            return before, True
    return line, in_comment


def _paragraph_text(line: str) -> bool:
    """Whether a nonempty line can continue the current list paragraph."""
    return bool(line.strip()) and not (
        re.match(r"^ {0,3}(?:#{1,6}(?:[ \t]|$)|>|\x60{3,}|~{3,}|(?:[-+*]|[0-9]{1,9}[.)])(?:[ \t]|$))", line)
        or re.fullmatch(r" {0,3}(?:(?:\* *){3,}|(?:- *){3,}|(?:_ *){3,}|=+ *)", line)
    )


def _scan_ranges(text: str) -> tuple[list[tuple[str, int, int]], list[tuple[int, int]]]:
    """Find document H2 headings and outer list items using the same boundaries."""
    headings: list[tuple[str, int, int]] = []
    items: list[tuple[int, int]] = []
    offset = 0
    fence_char, fence_length = "", 0
    in_comment = False
    list_start: int | None = None
    list_indent = 0
    paragraph_open = False
    for line in text.splitlines(keepends=True):
        if fence_char:
            close = re.match(r"^ {0,3}(\x60{3,}|~{3,})(.*)$", line.rstrip("\r\n"))
            if close and close.group(1)[0] == fence_char and len(close.group(1)) >= fence_length and not close.group(2).strip():
                fence_char, fence_length = "", 0
            offset += len(line)
            continue
        visible, in_comment = _without_comments(line, in_comment)
        expanded = visible.expandtabs(4).rstrip("\r\n")
        indentation = len(expanded) - len(expanded.lstrip(" "))
        if list_start is not None and line.strip() and indentation < list_indent:
            if not (paragraph_open and _paragraph_text(expanded)):
                items.append((list_start, offset))
                list_start = None
                paragraph_open = False
        if list_start is None:
            item = re.match(r"^ {0,3}(?:[-+*]|[0-9]{1,9}[.)])( +|$)", expanded)
            rule = re.fullmatch(r" {0,3}(?:(?:\* *){3,}|(?:- *){3,})", expanded)
            if item and not rule:
                padding = len(item.group(1))
                list_start = offset
                list_indent = item.start(1) + (padding if 1 <= padding <= 4 else 1)
                content = expanded[item.end():]
            else:
                content = expanded
        else:
            content = expanded[list_indent:] if indentation >= list_indent else expanded
            child = re.match(r"^ {0,3}(?:[-+*]|[0-9]{1,9}[.)])( +|$)", content)
            if child:
                content = content[child.end():]
        if list_start is not None:
            paragraph_open = _paragraph_text(content) and (paragraph_open or not content.startswith("    "))
        marker = re.match(r"^ {0,3}(\x60{3,}|~{3,})(.*)$", visible.rstrip("\r\n"))
        if marker:
            sequence = marker.group(1)
            fence_char, fence_length = sequence[0], len(sequence)
            paragraph_open = False
            offset += len(line)
            continue
        if list_start is None:
            heading = re.match(r"^ {0,3}##[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$", visible.rstrip("\r\n"))
            if heading:
                headings.append(("## " + heading.group(1).strip(), offset, offset + len(line)))
        offset += len(line)
    if list_start is not None:
        items.append((list_start, len(text)))
    return headings, items


def section_ranges(text: str) -> list[SectionRange]:
    headings, _items = _scan_ranges(text)
    return [
        SectionRange(heading, start, body_start, headings[index + 1][1] if index + 1 < len(headings) else len(text))
        for index, (heading, start, body_start) in enumerate(headings)
    ]


def list_item_ranges(text: str) -> list[tuple[int, int]]:
    """Return source ranges for outer list items, including their continuations."""
    _headings, items = _scan_ranges(text)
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
