"""Single-file index for archived Tasks whose bodies live in workspace git."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .io import Problem, RepoctlError, atomic_write
from .markdown import section_content, section_ranges
from .tasks import CLOSED_STATUSES, Task, load_task, resolve_task

INDEX_REL = "docs/archive/index.jsonl"
FIELDS = ("id", "title", "finished_at", "result_summary", "deleted_path")
SUMMARY_LIMIT = 400
TASK_ID_DATE = re.compile(r"^T-(\d{8}T\d{6}Z)")


@dataclass(frozen=True)
class ArchiveIndex:
    entries: list[dict[str, str]]
    by_id: dict[str, dict[str, str]]
    problems: list[Problem]


def index_path(root: Path) -> Path:
    return root / INDEX_REL


def result_summary(body: str) -> str:
    values = [
        section_content(body, section)
        for section in section_ranges(body)
        if section.heading in {"## Result", "## 결과"}
    ]
    text = next((value for value in values if value.strip()), "")
    if not text:
        return ""
    paragraphs = re.split(r"\n\s*\n", text.strip())
    summary = paragraphs[0] if paragraphs else ""
    summary = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", summary)
    summary = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", summary)
    summary = re.sub(r"\s+", " ", summary).strip()
    if len(summary) > SUMMARY_LIMIT:
        summary = summary[:SUMMARY_LIMIT - 1].rstrip() + "…"
    return summary


def _finished_at(task: Task) -> str:
    for key in ("completed_at", "created"):
        value = task.frontmatter.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    match = TASK_ID_DATE.match(task.id)
    if match:
        return match.group(1)
    try:
        return datetime.fromtimestamp(task.path.stat().st_mtime, UTC).strftime("%Y-%m-%d")
    except OSError:
        return ""


def make_entry(task: Task) -> dict[str, str]:
    return {
        "id": task.id,
        "title": task.title,
        "finished_at": _finished_at(task),
        "result_summary": result_summary(task.body),
        "deleted_path": task.rel_path,
    }


def _valid_entry(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    if not all(isinstance(value.get(key), str) for key in FIELDS):
        return False
    if not value["id"].strip():
        return False
    deleted = value["deleted_path"]
    if not deleted.startswith("docs/") or not deleted.endswith(".md"):
        return False
    if ".." in Path(deleted).parts:
        return False
    return True


def read_archive_index(root: Path) -> ArchiveIndex:
    path = index_path(root)
    entries: list[dict[str, str]] = []
    by_id: dict[str, dict[str, str]] = {}
    problems: list[Problem] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return ArchiveIndex([], {}, [])
    except (OSError, UnicodeError) as error:
        problems.append(Problem("warning", "archive_index_invalid", str(error), INDEX_REL))
        return ArchiveIndex([], {}, problems)
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except (ValueError, RecursionError) as error:
            problems.append(Problem(
                "warning", "archive_index_invalid", f"line {number}: {error}", INDEX_REL,
            ))
            continue
        if not _valid_entry(value):
            problems.append(Problem(
                "warning", "archive_index_invalid",
                f"line {number}: expected string fields {', '.join(FIELDS)} and a docs/ Markdown deleted_path",
                INDEX_REL,
            ))
            continue
        entry = {key: value[key] for key in FIELDS}
        if entry["id"] in by_id:
            problems.append(Problem(
                "warning", "archive_index_duplicate",
                f"line {number}: duplicate archived Task id {entry['id']}", INDEX_REL,
            ))
            continue
        entries.append(entry)
        by_id[entry["id"]] = entry
    return ArchiveIndex(entries, by_id, problems)


def _write_index(root: Path, entries: list[dict[str, str]]) -> None:
    ordered = sorted(entries, key=lambda entry: entry["deleted_path"])
    text = "".join(
        json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
        for entry in ordered
    )
    atomic_write(index_path(root), text)


def find_archive_entry(archive: ArchiveIndex, reference: str) -> dict[str, str] | None:
    raw = str(reference).strip().replace("\\", "/").removeprefix("./")
    if raw in archive.by_id:
        return archive.by_id[raw]
    matches = [
        entry for entry in archive.entries
        if entry["deleted_path"] == raw
        or Path(entry["deleted_path"]).name == raw
        or Path(entry["deleted_path"]).stem == raw
    ]
    if len(matches) > 1:
        raise RepoctlError(
            f"Ambiguous archived Task reference {reference!r}; use a Task id",
            code="ambiguous_task_reference",
        )
    return matches[0] if matches else None


def archive_identity(entry: dict[str, str]) -> dict[str, Any]:
    return {
        "id": entry["id"],
        "title": entry["title"],
        "status": "archived",
        "path": entry["deleted_path"],
        "repo_id": "",
        "parent": "",
        "archived": True,
    }


def archive_task_data(entry: dict[str, str], root: Path) -> dict[str, Any]:
    return {
        **archive_identity(entry),
        "finished_at": entry["finished_at"],
        "result_summary": entry["result_summary"],
        "deleted_path": entry["deleted_path"],
        "restore_command": recovery_command(root, entry["deleted_path"]),
    }


def recovery_command(root: Path, deleted_path: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "log", "--diff-filter=D", "--format=%H", "-1", "--", deleted_path],
            capture_output=True, text=True, check=False,
        )
    except OSError:
        result = None
    if result is not None and result.returncode == 0:
        commit = result.stdout.strip().splitlines()
        if commit:
            return f"git show {commit[0]}^:{deleted_path}"
    return f"git show <기준커밋>:{deleted_path}"


def build_archive_index(root: Path, *, delete: bool = False) -> tuple[dict[str, Any], list[Problem]]:
    existing = read_archive_index(root)
    warnings = list(existing.problems)
    entries = {entry["id"]: entry for entry in existing.entries}
    scanned: list[Path] = []
    tasks_dir = root / "docs/archive/tasks"
    if tasks_dir.exists():
        for path in sorted(tasks_dir.rglob("*.md")):
            if not path.is_file():
                continue
            relative = path.relative_to(root).as_posix()
            try:
                task = load_task(path, root, require_id=False)
            except (RepoctlError, OSError, UnicodeError) as error:
                warnings.append(Problem.from_error(error, path=relative))
                continue
            if not task.id:
                warnings.append(Problem(
                    "warning", "archive_task_missing_id", "Archived Task has no id", relative,
                ))
                continue
            entries[task.id] = make_entry(task)
            scanned.append(path)
    _write_index(root, list(entries.values()))
    deleted = 0
    if delete:
        for path in scanned:
            try:
                path.unlink()
                deleted += 1
            except OSError as error:
                warnings.append(Problem.from_error(error, path=path.relative_to(root).as_posix()))
        for directory in sorted(
            (path for path in tasks_dir.rglob("*") if path.is_dir()) if tasks_dir.exists() else [],
            key=lambda path: len(path.parts), reverse=True,
        ):
            try:
                directory.rmdir()
            except OSError:
                pass
        if tasks_dir.exists():
            try:
                tasks_dir.rmdir()
            except OSError:
                pass
    data = {
        "index_path": INDEX_REL,
        "entry_count": len(entries),
        "indexed": len(scanned),
        "deleted": deleted,
        "delete": delete,
    }
    return data, warnings


def archive_task(root: Path, task_id: str) -> tuple[dict[str, Any], list[Problem]]:
    archive = read_archive_index(root)
    warnings = list(archive.problems)
    if existing := archive.by_id.get(task_id):
        return {
            "entry": existing,
            "index_path": INDEX_REL,
            "deleted": False,
            "already_archived": True,
        }, warnings
    task = resolve_task(root, task_id)
    if task.status not in CLOSED_STATUSES:
        raise RepoctlError(
            f"Task is not closed: {task.id}; finish or cancel it before archiving",
            code="task_not_closed", path=task.rel_path,
        )
    entry = make_entry(task)
    entries = list(archive.entries)
    entries.append(entry)
    _write_index(root, entries)
    try:
        task.path.unlink()
    except OSError as error:
        raise RepoctlError(str(error), code="archive_delete_failed", path=task.rel_path) from error
    return {
        "entry": entry,
        "index_path": INDEX_REL,
        "deleted": True,
        "already_archived": False,
    }, warnings
