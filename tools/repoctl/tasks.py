"""Editable Task documents with status independent of file location."""

from __future__ import annotations

import difflib
import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from .io import Problem, RepoctlError, publish_text
from .markdown import (
    escape_inline_text, insert_document_block, parse_frontmatter, plain_text_block, record_section_entry,
    replace_frontmatter_line, section_body, section_ranges,
)

OPEN_STATUSES = {"todo", "doing", "blocked"}
CLOSED_STATUSES = {"done", "canceled"}
TASK_STATUSES = OPEN_STATUSES | CLOSED_STATUSES
HANDOFF_WARN_BYTES = 8 * 1024
TASK_WARN_BYTES = 16 * 1024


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


    def identity(self) -> dict[str, str]:
        return {"id": self.id, "title": self.title, "status": self.status,
                "path": self.rel_path, "repo_id": self.repo_id, "parent": self.parent}


def task_folders(root: Path) -> tuple[Path, Path]:
    return root / "docs/tasks", root / "docs/archive/tasks"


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


def load_task(path: Path, root: Path, *, require_id: bool = True) -> Task:
    _contained_path(root, path)
    text = _read_text(path)
    relative = path.relative_to(root).as_posix()
    try:
        fields, body = parse_frontmatter(text)
    except RepoctlError as exc:
        raise RepoctlError(str(exc), code=exc.code, path=relative) from exc
    task = Task(path, relative, fields, body, source_text=text)
    if require_id and not task.id:
        raise RepoctlError("Task has no id", code="missing_task_id", path=relative)
    return task


def load_tasks(root: Path, *, problems: list[Problem] | None = None) -> list[Task]:
    tasks: list[Task] = []
    for folder in task_folders(root):
        try:
            paths = sorted(path for path in folder.iterdir() if path.suffix == ".md")
        except FileNotFoundError:
            continue
        except OSError as error:
            if problems is None:
                raise
            problems.append(Problem.from_error(error, path=folder.relative_to(root).as_posix()))
            continue
        for path in paths:
            try:
                task = load_task(path, root, require_id=False)
            except (RepoctlError, OSError, UnicodeError) as error:
                if problems is None:
                    raise
                problems.append(Problem.from_error(error, path=path.relative_to(root).as_posix()))
                continue
            if task.id or path.name.startswith("T-"):
                tasks.append(task)
    return tasks


def _read_task_ids(path: Path, root: Path) -> set[str]:
    """Read identity fields only; the selected document is parsed in full."""
    _contained_path(root, path)
    identities: set[str] = set()
    # Surrogate escape lets unrelated invalid body bytes remain unparsed.
    with path.open(encoding="utf-8", errors="surrogateescape", newline="") as source:
        if source.readline() not in {"---\n", "---\r\n", "---\r"}:
            return identities
        while line := source.readline():
            if line.rstrip("\r\n") == "---":
                break
            key, separator, _value = line.partition(":")
            if separator and key.strip() == "id":
                line.encode("utf-8")  # Identity fields themselves must be valid UTF-8.
                fields, _body = parse_frontmatter("---\n" + line.rstrip("\r\n") + "\n---\n")
                if identity := str(fields.get("id") or ""):
                    identities.add(identity)
    return identities


def _task_not_found_message(root: Path, raw: str) -> str:
    choices: dict[str, str] = {}
    active: list[str] = []
    for folder in task_folders(root):
        if not folder.is_dir():
            continue
        for path in sorted(folder.glob("*.md")):
            try:
                task = load_task(path, root, require_id=False)
            except (RepoctlError, OSError, UnicodeError):
                continue
            identity = task.id or path.stem
            label = f"{identity} ({task.title})" if task.title else identity
            for value in (identity, path.name, path.stem, task.title):
                if value:
                    choices.setdefault(value.casefold(), label)
            if task.status in OPEN_STATUSES and len(active) < 5:
                active.append(label)
    close = difflib.get_close_matches(raw.casefold(), list(choices), n=3, cutoff=0.35)
    suggestions = list(dict.fromkeys(choices[item] for item in close))
    message = f"Task not found: {raw}"
    if suggestions:
        message += "; candidates: " + ", ".join(suggestions)
    elif active:
        message += "; active Tasks: " + ", ".join(active)
    return message


def resolve_task(root: Path, task_id: str, *, identities: dict[Path, list[str]] | None = None) -> Task:
    raw = str(task_id).strip()
    if not raw or any(character in raw for character in "\x00\r\n"):
        raise RepoctlError("Task reference is empty or contains a control character", code="invalid_task_reference")
    folders = task_folders(root)
    reference = raw.replace("\\", "/").removeprefix("./")

    is_document_path = reference.endswith(".md") and "/" in reference
    if is_document_path:
        requested_path = Path(reference)
        path = requested_path if requested_path.is_absolute() else root / requested_path
        if path.parent in folders:
            if not path.is_file() and not path.is_symlink():
                raise RepoctlError(f"Task not found: {raw}", code="task_not_found")
            return load_task(path, root)

    id_matches: set[Path] = set()
    filename_matches: set[Path] = set()
    # Generated and human-authored filenames have equal standing. Inspect all
    # identities, then read the selected body; unrelated damage does not block it.
    paths = (path for folder in folders for path in sorted(folder.glob("*.md"))) if identities is None else identities
    for path in paths:
        if path.name == reference and (path.is_file() or path.is_symlink()):
            filename_matches.add(path)
        if identities is None:
            try:
                path_ids = _read_task_ids(path, root)
            except (RepoctlError, OSError, UnicodeError):
                continue
        else:
            path_ids = identities[path]
        if raw in path_ids:
            id_matches.add(path)
    if len(id_matches) > 1:
        raise RepoctlError(f"Task id is ambiguous: {raw}", code="duplicate_task_id")
    matches = filename_matches | id_matches
    if not matches:
        if is_document_path:
            raise RepoctlError("Task path is outside Task directories", code="invalid_task_path", path=reference)
        raise RepoctlError(_task_not_found_message(root, raw), code="task_not_found")
    if len(matches) > 1:
        choices = ", ".join(sorted(path.relative_to(root).as_posix() for path in matches))
        raise RepoctlError(f"Ambiguous Task reference {raw!r}; use a document path: {choices}", code="ambiguous_task_reference")
    path = matches.pop()
    task = load_task(path, root)
    if path in id_matches and task.id != raw:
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
    publish_text(path, edit.text, original_text=edit.original_text,
                 changed_code="task_changed", display_path=edit.path)
    from .task_index import refresh_task_index_entry
    refresh_task_index_entry(root, edit.path)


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
    task_id = "T-" + datetime.now(UTC).strftime("%Y%m%d%H%M%SZ") + "-" + uuid4().hex[:8]
    if slug is None:
        slug = "-".join(re.findall(r"\w+", unicodedata.normalize("NFKC", title).casefold())).replace("_", "-").strip("-") or "task"
        # Keep the full title in the document. Only the generated filename needs
        # to fit the 255-byte component limit, including its identity and suffix.
        slug_bytes = 255 - len(f"{task_id}--.md")
        slug = slug.encode("utf-8")[:slug_bytes].decode("utf-8", errors="ignore").rstrip("-")
    if not slug or slug in {".", ".."} or any(character in slug for character in "/\\\x00\r\n"):
        raise RepoctlError("Task slug must be a filename component", code="invalid_slug")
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
        f"{key}: {json.dumps(value, ensure_ascii=False)}\n"
        for key, value in fields.items()
    ) + "---\n"
    return TaskEdit(
        task_id, f"docs/tasks/{task_id}--{slug}.md",
        front + (f"\n# {escape_inline_text(title)}\n" if body is None else body),
    )


def _require_open(task: Task) -> Task:
    if task.status not in TASK_STATUSES:
        raise RepoctlError(f"Unknown Task status: {task.status}", code="invalid_task_status", path=task.rel_path)
    if task.status in CLOSED_STATUSES:
        raise RepoctlError(
            f"Task is already closed: {task.id}; reopen with repoctl task reopen {task.id} --reason \"...\"",
            code="task_not_live", path=task.rel_path,
        )
    return task


def _open_task(root: Path, task_id: str) -> Task:
    return _require_open(resolve_task(root, task_id))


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
            scalar = json.dumps(note, ensure_ascii=False)
            text = replace_frontmatter_line(text, "blocked_reason", scalar)
        text = _record_lifecycle_note(text, note, status=status)
    return TaskEdit(task.id, task.rel_path, text, original)


def prepare_task_handoff(root: Path, task_id: str, message: str) -> tuple[TaskEdit, str]:
    """Replace the pending handoff without touching status or neighboring sections."""
    task = _open_task(root, task_id)
    if not message.strip():
        raise RepoctlError("A Handoff needs a next step or current state", code="empty_handoff")
    introduced = section_ranges(message)
    if introduced:
        first = introduced[0]
        line = message[:first.start].count("\n") + 1
        raise RepoctlError(
            f"Handoff cannot introduce a Task section at line {line}: {first.heading}; use ### subheadings or --body-file",
            code="invalid_handoff", path=task.rel_path,
        )
    body = task.body
    sections = section_ranges(body)
    matches = [section for section in sections if section.heading == "## Handoff"]
    if len(matches) > 1:
        raise RepoctlError("The Task has multiple Handoff sections", code="duplicate_section", path=task.rel_path)
    if matches:
        section = matches[0]
        original = body[:section.body_start] + body[section.end:]
        position = section.body_start
        block = message.strip("\r\n")
    else:
        original = body
        position = len(body)
        block = "## Handoff\n\n" + message.strip("\r\n")
    updated, _ = insert_document_block(original, position, block)
    expected = [section.heading for section in sections]
    if not matches:
        expected.append("## Handoff")
    if [section.heading for section in section_ranges(updated)] != expected:
        raise RepoctlError("Handoff would consume or introduce a Task section; check its headings and fences",
                           code="invalid_handoff", path=task.rel_path)
    text = _replace_task_body(task.source_text, body, updated)
    return TaskEdit(task.id, task.rel_path, text, task.source_text), task.status


def prepare_task_start(root: Path, task_id: str) -> TaskEdit:
    task = resolve_task(root, task_id)
    if task.status == "doing":
        return TaskEdit(task.id, task.rel_path, task.source_text, task.source_text)
    return _prepare_status_change(_require_open(task), "doing")


def prepare_task_finish(root: Path, task_id: str, *, summary: str = "") -> TaskEdit:
    task = resolve_task(root, task_id)
    if task.status == "done":
        message = summary.strip("\r\n")
        if not message:
            return TaskEdit(task.id, task.rel_path, task.source_text, task.source_text)
        try:
            current = section_body(task.body, "Result")
        except RepoctlError:
            current = None
        expected = plain_text_block(message)
        if current is not None and current.replace("\r\n", "\n") == expected.replace("\r\n", "\n"):
            return TaskEdit(task.id, task.rel_path, task.source_text, task.source_text)
        raise RepoctlError(
            f"Task is already done: {task.id}; reopen with repoctl task reopen {task.id} --reason \"...\" before changing the Result",
            code="task_not_live", path=task.rel_path,
        )
    return _prepare_status_change(_require_open(task), "done", note=summary)


def prepare_task_reopen(root: Path, task_id: str, *, reason: str = "") -> TaskEdit:
    task = resolve_task(root, task_id)
    if task.status not in CLOSED_STATUSES:
        return TaskEdit(task.id, task.rel_path, task.source_text, task.source_text)
    if not reason.strip():
        raise RepoctlError("Reopen requires a reason", code="empty_reason")
    text = replace_frontmatter_line(task.source_text, "status", "doing")
    text = replace_frontmatter_line(text, "completed_at", None)
    text = _record_lifecycle_note(text, reason, status="doing")
    return TaskEdit(task.id, task.rel_path, text, task.source_text)


def prepare_task_cancel(root: Path, task_id: str, *, reason: str = "") -> TaskEdit:
    return _prepare_status_change(_open_task(root, task_id), "canceled", note=reason)


def prepare_task_block(root: Path, task_id: str, *, reason: str = "") -> TaskEdit:
    return _prepare_status_change(_open_task(root, task_id), "blocked", note=reason)


def _replace_task_body(text: str, body: str, updated: str) -> str:
    prefix = text[:len(text) - len(body)]
    if not re.search(r"\r\n?|\n", body) and (line_end := re.search(r"\r\n?|\n", prefix)):
        newline = line_end.group()
        updated = updated.replace("\n", newline)
        if not prefix.endswith(("\r", "\n")):
            prefix += newline
    return prefix + updated


def _record_lifecycle_note(text: str, message: str, *, status: str) -> str:
    message = re.sub(r"\r\n?|\n", "\n", message.strip("\r\n"))
    heading = "Result" if status == "done" else "Execution Log"
    entry = plain_text_block(message)
    if status != "done":
        entry = f"{utc_stamp()}: {entry}"
    _, body = parse_frontmatter(text)
    return _replace_task_body(text, body, record_section_entry(body, heading, entry))


def task_handoff_body(task: Task) -> str | None:
    try:
        return section_body(task.body, "Handoff")
    except RepoctlError as exc:
        if exc.code == "missing_section":
            return None
        raise


def task_size_warnings(task: Task) -> list[Problem]:
    warnings: list[Problem] = []
    task_bytes = len(task.source_text.encode("utf-8"))
    if task_bytes > TASK_WARN_BYTES:
        warnings.append(Problem(
            "warning", "task_large",
            f"Task document is {task_bytes} bytes; keep the Task concise and put temporary output in /tmp or an ignored run folder",
            task.rel_path,
        ))
    try:
        handoff = task_handoff_body(task)
    except RepoctlError:
        handoff = None
    if handoff:
        handoff_bytes = len(handoff.encode("utf-8"))
        if handoff_bytes > HANDOFF_WARN_BYTES:
            warnings.append(Problem(
                "warning", "handoff_large",
                f"Handoff is {handoff_bytes} bytes; keep it concise and record the verified conclusion in one line",
                task.rel_path,
            ))
    return warnings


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
    checked: set[str] = set()
    for task in tasks:
        if task.parent and task.parent not in by_id:
            problems.append(Problem("warning", "missing_parent", f"Parent Task not found: {task.parent}", task.rel_path))
        positions: dict[str, int] = {}
        current = task.id
        while current in by_id and current not in checked and current not in positions:
            positions[current] = len(positions)
            current = by_id[current].parent
        if current in positions:
            cycle = list(positions)[positions[current]:]
            message = "Parent relation is cyclic: " + " -> ".join([*cycle, current])
            for member in cycle:
                problems.append(Problem("warning", "parent_cycle", message, by_id[member].rel_path))
        checked.update(positions)
    return problems
