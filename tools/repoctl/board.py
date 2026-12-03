from __future__ import annotations

import re
from dataclasses import dataclass
from hashlib import sha256

from .io import RepoctlError
from .markdown import find_section, list_item_ranges


@dataclass(frozen=True)
class BacklogItem:
    id: str
    title: str
    raw: str
    line_start: int
    line_end: int
    start: int
    end: int

    def to_dict(self) -> dict[str, str | int]:
        return {"id": self.id, "title": self.title, "raw": self.raw, "line_start": self.line_start, "line_end": self.line_end}


def _backlog_id(raw: str) -> str:
    return "BL-" + sha256(raw.encode("utf-8")).hexdigest()[:12]


def read_backlog_items(board_text: str) -> list[BacklogItem]:
    section = find_section(board_text, "Backlog")
    items: list[BacklogItem] = []
    for start, end in list_item_ranges(board_text):
        if not (section.body_start <= start < section.end) or not board_text.startswith("- ", start):
            continue
        end = min(end, section.end)
        raw = board_text[start:end].rstrip("\r\n")
        title = re.split(r"\r\n?|\n", raw, maxsplit=1)[0][2:].strip()
        line_start = len(re.findall(r"\r\n?|\n", board_text[:start])) + 1
        line_end = line_start + len(re.findall(r"\r\n?|\n", raw))
        items.append(BacklogItem(_backlog_id(raw), title, raw, line_start, line_end, start, end))
    return items


def resolve_backlog_item(board_text: str, backlog_id: str) -> BacklogItem:
    matches = [item for item in read_backlog_items(board_text) if item.id == backlog_id]
    if not matches:
        raise RepoctlError(f"backlog item not found: {backlog_id}", code="backlog_not_found")
    if len(matches) > 1:
        raise RepoctlError(f"backlog item id is ambiguous: {backlog_id}", code="duplicate_backlog_id")
    return matches[0]


def append_backlog_item(board_text: str, title: str, body: str = "") -> str:
    if not title.strip() or any(char in title for char in "\r\n\x00"):
        raise RepoctlError("Backlog title must be a nonempty single line", code="invalid_title")
    section = find_section(board_text, "Backlog")
    raw = f"- {title.strip()}"
    body = body.strip("\r\n")
    if body:
        lines = re.split(r"\r\n?|\n", body)
        raw += "\n" + "\n".join(f"  {line}" if line else "" for line in lines)
    newline_match = re.search(r"\r\n?|\n", board_text)
    newline = newline_match.group() if newline_match else "\n"
    insert = raw.replace("\n", newline) + newline
    prefix = board_text[: section.end]
    suffix = board_text[section.end :]
    if prefix and not prefix.endswith(("\r", "\n")):
        prefix += newline
    if prefix[section.body_start :] and not prefix.endswith(newline * 2):
        insert = newline + insert
    return prefix + insert + suffix


def remove_backlog_item(board_text: str, backlog_id: str) -> tuple[str, BacklogItem]:
    item = resolve_backlog_item(board_text, backlog_id)
    return board_text[: item.start] + board_text[item.end :], item
