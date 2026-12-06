from __future__ import annotations

import re
from dataclasses import dataclass
from hashlib import sha256

from .io import RepoctlError, source_lines
from .markdown import (
    bullet_item_ranges, document_block_ranges, escape_inline_text, find_section,
    inline_plain_text, insert_document_block,
)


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
    for start, end, line_start in bullet_item_ranges(board_text):
        if not (section.body_start <= start < section.end):
            continue
        end = min(end, section.end)
        raw = board_text[start:end].rstrip("\r\n")
        first_line = source_lines(raw)[0].rstrip("\r\n")
        title = inline_plain_text(first_line.lstrip(" \t")[1:].strip())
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


def add_backlog_item(board_text: str, title: str, body: str = "") -> tuple[str, BacklogItem]:
    if not title.strip() or any(char in title for char in "\r\n\x00"):
        raise RepoctlError("Backlog title must be a nonempty single line", code="invalid_title")
    section = find_section(board_text, "Backlog")
    raw = f"-   {escape_inline_text(title.strip())}"
    if body:
        lines = re.split(r"\r\n?|\n", body)
        raw += "\n\n" + "\n".join(f"    {line}" if line else "" for line in lines)
    def insert_at(position: int) -> tuple[str, BacklogItem] | None:
        updated, inserted_start = insert_document_block(board_text, position, raw)
        items = read_backlog_items(updated)
        created = next((item for item in items if item.start == inserted_start), None)
        if created is not None and created.title == title.strip():
            if any(item.id == created.id and item.start != created.start for item in items):
                raise RepoctlError(f"Backlog item already exists: {created.id}", code="duplicate_backlog_id")
            return updated, created
        return None

    added = insert_at(section.end)
    if added is not None:
        return added
    blocks = [
        start for start, _end in document_block_ranges(board_text)
        if section.body_start <= start < section.end
    ]
    if blocks:
        added = insert_at(blocks[-1])
        if added is not None:
            return added
    raise RepoctlError("New Backlog item could not be represented in this document", code="backlog_add_failed")


def remove_backlog_item(board_text: str, backlog_id: str) -> tuple[str, BacklogItem]:
    item = resolve_backlog_item(board_text, backlog_id)
    return board_text[: item.start] + board_text[item.end :], item
