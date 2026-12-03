"""Editable Task documents with status independent of file location."""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from .io import Problem, RepoctlError, atomic_write
from .markdown import (
    append_section_entry, find_section, parse_frontmatter,
    replace_frontmatter_line, section_ranges,
)

OPEN_STATUSES = {"todo", "doing", "blocked"}
CLOSED_STATUSES = {"done", "canceled"}
TASK_STATUSES = OPEN_STATUSES | CLOSED_STATUSES
# Existing readers split Unicode line separators and scan documents for HTML comments.
_SCALAR_ESCAPES = str.maketrans({"\x85": r"\u0085", "\u2028": r"\u2028", "\u2029": r"\u2029", "<": r"\u003c"})


@dataclass(frozen=True)
class Task:
    path: Path
    rel_path: str
    frontmatter: dict[str, Any]
    body: str
    source_text: str

    @property
    def id(self) -> str:
        return str(self.frontmatter.get("id") or "")

    @property
    def title(self) -> str:
        return str(self.frontmatter.get("title") or "")

    @property
    def status(self) -> str:
        return str(self.frontmatter.get("status") or "")

    @property
    def blocked_reason(self) -> str | None:
        reason = self.frontmatter.get("blocked_reason")
        return reason if self.status == "blocked" and isinstance(reason, str) and reason.strip() else None

    @property
    def parent(self) -> str:
        return str(self.frontmatter.get("parent") or "")

    @property
    def repo_id(self) -> str:
        return str(self.frontmatter.get("repo_id") or "")


def _read_text(path: Path) -> str:
    with path.open(encoding="utf-8", newline="") as source:
        return source.read()


def _contained_path(root: Path, path: Path) -> None:
    try:
        path.resolve().relative_to(root.resolve())
    except (OSError, RuntimeError, ValueError) as exc:
        raise RepoctlError("Task path is outside the workspace", code="task_path_outside_workspace", path=str(path)) from exc
    if path.is_symlink():
        raise RepoctlError("Task files cannot be symlinks", code="invalid_task_path", path=str(path))


def load_task(path: Path, root: Path) -> Task:
    _contained_path(root, path)
    text = _read_text(path)
    fields, body = parse_frontmatter(text)
    return Task(path, path.relative_to(root).as_posix(), fields, body, source_text=text)


def load_tasks(root: Path) -> list[Task]:
    tasks: list[Task] = []
    for folder in (root / "docs/tasks", root / "docs/archive/tasks"):
        for path in sorted(folder.glob("*.md")):
            task = load_task(path, root)
            if task.id or path.name.startswith("T-"):
                tasks.append(task)
    return tasks


def _read_task_ids(path: Path, root: Path) -> set[str]:
    """Read identity fields only; the selected document is parsed in full."""
    _contained_path(root, path)
    identities: set[str] = set()
    with path.open("rb") as source:
        if source.readline() not in {b"---\n", b"---\r\n"}:
            return identities
        while line := source.readline():
            if line in {b"---\n", b"---\r\n", b"---"}:
                break
            key, separator, _value = line.partition(b":")
            if separator and key.strip() == b"id":
                fields, _body = parse_frontmatter("---\n" + line.decode("utf-8").rstrip("\r\n") + "\n---\n")
                if identity := str(fields.get("id") or ""):
                    identities.add(identity)
    return identities


def resolve_task(root: Path, task_id: str) -> Task:
    raw = str(task_id).strip()
    if not raw or any(character in raw for character in "\x00\r\n"):
        raise RepoctlError("Task reference is empty or contains a control character", code="invalid_task_reference")
    folders = (root / "docs/tasks", root / "docs/archive/tasks")
    reference = raw.replace("\\", "/").removeprefix("./")

    if reference.endswith(".md"):
        if "/" in reference:
            path = Path(reference)
            path = path if path.is_absolute() else root / path
            if path.parent not in folders:
                raise RepoctlError("Task path is outside Task directories", code="invalid_task_path", path=reference)
            if not path.is_file() and not path.is_symlink():
                raise RepoctlError(f"Task not found: {raw}", code="task_not_found")
            return load_task(path, root)
        named = [folder / reference for folder in folders if (folder / reference).is_file() or (folder / reference).is_symlink()]
        if len(named) > 1:
            raise RepoctlError(f"Task reference is ambiguous: {raw}", code="duplicate_task_id")
        if named:
            return load_task(named[0], root)
    matches: list[Path] = []
    # Generated and human-authored filenames have equal standing. Inspect all
    # identities, then read the selected body; unrelated damage does not block it.
    for folder in folders:
        for path in sorted(folder.glob("*.md")):
            try:
                identities = _read_task_ids(path, root)
            except (RepoctlError, OSError, UnicodeError):
                continue
            if raw in identities:
                matches.append(path)
    if not matches:
        raise RepoctlError(f"Task not found: {raw}", code="task_not_found")
    if len(matches) > 1:
        raise RepoctlError(f"Task id is ambiguous: {raw}", code="duplicate_task_id")
    task = load_task(matches[0], root)
    if task.id != raw:
        raise RepoctlError("Task identity changed while it was being selected; retry", code="task_changed", path=task.rel_path)
    return task


@dataclass(frozen=True)
class TaskEdit:
    task_id: str
    path: str
    text: str
    original_text: str | None = None


def apply_task_edit(root: Path, edit: TaskEdit) -> None:
    path = root / edit.path
    _contained_path(root, path)
    if edit.original_text is None:
        if path.exists():
            raise RepoctlError("Task destination already exists", code="destination_exists", path=edit.path)
    elif path.read_bytes() != edit.original_text.encode("utf-8"):
        raise RepoctlError("Task changed after it was read; retry with the current document", code="task_changed", path=edit.path)
    if edit.text != edit.original_text:
        atomic_write(path, edit.text)


def utc_stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def prepare_task_create(
    *, title: str, slug: str | None = None, area: str = "",
    owner: str = "", parent: str = "", repo_ref: str = "",
    repo_id: str = "", depends_on: list[str] | tuple[str, ...] = (), body: str | None = None,
    start: bool = False,
) -> TaskEdit:
    """Prepare a new document; publishing it is the caller's single write."""
    title = title.strip()
    if not title or "\n" in title or "\r" in title:
        raise RepoctlError("Task title must be a non-empty line", code="invalid_title")
    if slug is None:
        slug = "-".join(re.findall(r"\w+", unicodedata.normalize("NFKC", title).casefold())).replace("_", "-").strip("-") or "task"
    if not slug or slug in {".", ".."} or any(character in slug for character in "/\\\x00\r\n"):
        raise RepoctlError("Task slug must be a filename component", code="invalid_slug")
    task_id = "T-" + datetime.now(UTC).strftime("%Y%m%d%H%M%SZ") + "-" + uuid4().hex[:8]
    fields: dict[str, Any] = {
        "id": task_id, "title": title, "status": "doing" if start else "todo", "created": utc_stamp(),
    }
    for field, value in (
        ("owner", owner), ("repo_id", repo_id), ("repo_ref", repo_ref),
        ("area", area), ("parent", parent),
    ):
        if value:
            fields[field] = value
    if start:
        fields["started_at"] = utc_stamp()
    if depends_on:
        fields["depends_on"] = list(depends_on)
    front = "---\n" + "".join(
        f"{key}: {json.dumps(value, ensure_ascii=False).translate(_SCALAR_ESCAPES)}\n"
        for key, value in fields.items()
    ) + "---\n"
    return TaskEdit(
        task_id, f"docs/tasks/{task_id}--{slug}.md",
        front + (f"\n# {title}\n" if body is None else body),
    )


def _open_task(root: Path, task_id: str) -> Task:
    task = resolve_task(root, task_id)
    if not task.id:
        raise RepoctlError("Task has no id", code="missing_task_id", path=task.rel_path)
    if task.status not in TASK_STATUSES:
        raise RepoctlError(f"Unknown Task status: {task.status}", code="invalid_task_status", path=task.rel_path)
    if task.status in CLOSED_STATUSES:
        raise RepoctlError("Task is already closed", code="task_not_live", path=task.rel_path)
    return task


def _prepare_status_change(task: Task, status: str, *, note: str = "") -> TaskEdit:
    original = task.source_text
    text = replace_frontmatter_line(original, "status", status)
    if status == "doing" and not task.frontmatter.get("started_at"):
        text = replace_frontmatter_line(text, "started_at", json.dumps(utc_stamp()))
    if status in CLOSED_STATUSES:
        text = replace_frontmatter_line(text, "completed_at", json.dumps(utc_stamp()))
    if "blocked_reason" in task.frontmatter and (status != "blocked" or task.status != "blocked"):
        text = replace_frontmatter_line(text, "blocked_reason", None)
    if note.strip() and (status != "blocked" or note != task.blocked_reason):
        if status == "blocked":
            scalar = json.dumps(note, ensure_ascii=False).translate(_SCALAR_ESCAPES)
            text = replace_frontmatter_line(text, "blocked_reason", scalar)
        text = _append_lifecycle_note(text, note)
    return TaskEdit(task.id, task.rel_path, text, original)


def prepare_task_start(root: Path, task_id: str) -> TaskEdit:
    return _prepare_status_change(_open_task(root, task_id), "doing")


def prepare_task_finish(root: Path, task_id: str, *, summary: str = "") -> TaskEdit:
    return _prepare_status_change(_open_task(root, task_id), "done", note=summary)


def prepare_task_cancel(root: Path, task_id: str, *, reason: str = "") -> TaskEdit:
    return _prepare_status_change(_open_task(root, task_id), "canceled", note=reason)


def prepare_task_block(root: Path, task_id: str, *, reason: str = "") -> TaskEdit:
    return _prepare_status_change(_open_task(root, task_id), "blocked", note=reason)


def _append_lifecycle_note(text: str, message: str) -> str:
    lines = message.replace("<!--", "&lt;!--").strip("\r\n").splitlines()
    entry = f"- {utc_stamp()}: {lines[0]}" + "".join("\n    " + line for line in lines[1:])
    _, body = parse_frontmatter(text)
    return text[:len(text) - len(body)] + append_section_entry(body, "Execution Log", entry)


def task_handoff_body(task: Task) -> str | None:
    try:
        section = find_section(task.body, "Handoff")
    except RepoctlError as exc:
        if exc.code == "missing_section":
            return None
        raise
    return task.body[section.body_start:section.end].strip()


def validate_tasks(tasks: list[Task]) -> list[Problem]:
    """Diagnose document identity and relations without deciding work readiness."""
    problems: list[Problem] = []
    by_id: dict[str, Task] = {}
    for task in tasks:
        if not task.id:
            problems.append(Problem("error", "missing_task_id", "Task has no id", task.rel_path))
            continue
        if task.id in by_id:
            problems.append(Problem("error", "duplicate_task_id", f"Duplicate Task id: {task.id}", task.rel_path))
        by_id[task.id] = task
        if task.status not in TASK_STATUSES:
            problems.append(Problem("warning", "unknown_status", f"Unknown Task status: {task.status}", task.rel_path))
        headings: dict[str, int] = {}
        for section in section_ranges(task.body):
            headings[section.heading] = headings.get(section.heading, 0) + 1
        for heading, count in headings.items():
            if count > 1 and heading in {"## Handoff", "## Execution Log"}:
                problems.append(Problem("error", "duplicate_section", f"Duplicate section: {heading}", task.rel_path))
    for task in tasks:
        if task.parent and task.parent not in by_id:
            problems.append(Problem("warning", "missing_parent", f"Parent Task not found: {task.parent}", task.rel_path))
        path: list[str] = []
        current = task.id
        while current in by_id:
            if current in path:
                if current == task.id:
                    problems.append(Problem("warning", "parent_cycle", "Parent relation is cyclic: " + " -> ".join([*path, current]), task.rel_path))
                break
            path.append(current)
            current = by_id[current].parent
    return problems
