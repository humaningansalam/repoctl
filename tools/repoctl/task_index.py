"""Incremental summaries of the Markdown Task documents used during resume."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .archive_index import read_archive_index
from .io import Problem, RepoctlError, atomic_write, repoctl_lock
from .knowledge_records import context_terms
from .markdown import section_content, section_ranges
from .tasks import Task, _read_task_ids, load_task, task_folders


INDEX_PATH = Path(".repoctl-state/task-index/summary-v2")
RELATED_LIMIT = 5
PREVIEW_LIMIT = 400
IDENTITY_FIELDS = {"id", "title", "status", "path", "repo_id", "parent"}


@dataclass(frozen=True)
class TaskIndex:
    identities: dict[Path, list[str]]
    tasks: list[dict[str, Any]]
    problems: list[Problem]
    archived: list[dict[str, Any]] = field(default_factory=list)
    archive_problems: list[Problem] = field(default_factory=list)


def _text_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _valid_entry(relative: str, entry: Any) -> bool:
    if not isinstance(entry, dict) or not _text_list(entry.get("ids")):
        return False
    fingerprint = entry.get("fingerprint")
    if not isinstance(fingerprint, list) or len(fingerprint) != 6 or not all(isinstance(value, int) for value in fingerprint):
        return False
    if "problem" in entry:
        problem = entry["problem"]
        if (not isinstance(problem, dict) or set(problem) != {"severity", "code", "message", "path"}
                or not all(isinstance(value, str) for value in problem.values()) or problem["path"] != relative):
            return False
    if "summary" not in entry:
        return True
    summary = entry["summary"]
    identity = summary.get("task") if isinstance(summary, dict) else None
    return (isinstance(identity, dict) and set(identity) == IDENTITY_FIELDS
            and all(isinstance(value, str) for value in identity.values()) and identity["path"] == relative
            and _text_list(summary.get("references"))
            and all(key in summary and (summary[key] is None or isinstance(summary[key], str)) for key in ("decisions", "result"))
            and (identity["status"] != "done"
                 or (isinstance(summary.get("completed"), str) and _text_list(summary.get("terms")))))


def _read_cache(path: Path) -> dict[str, Any] | None:
    try:
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return None
            digest, _, content = stream.read().partition(b"\n")
        if digest != hashlib.sha256(content).hexdigest().encode("ascii"):
            return None
        records = json.loads(content)
        if isinstance(records, dict) and all(_valid_entry(key, entry) for key, entry in records.items()):
            return records
    except (OSError, UnicodeError, ValueError, RecursionError):
        pass
    return None


def _cache_path(root: Path) -> Path | None:
    try:
        if any((root / parent).is_symlink() for parent in (INDEX_PATH, *INDEX_PATH.parents)):
            return None
    except OSError:
        return None
    return root / INDEX_PATH


def _write_cache(path: Path, records: dict[str, Any]) -> None:
    content = json.dumps(records, ensure_ascii=True, separators=(",", ":"))
    digest = hashlib.sha256(content.encode("ascii")).hexdigest()
    path.parent.mkdir(mode=0o700, exist_ok=True)
    atomic_write(path, digest + "\n" + content)


def _fingerprint(path: Path) -> list[int]:
    info = path.lstat()
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_mode]


def _references(fields: dict[str, Any]) -> set[str]:
    dependencies = fields.get("depends_on")
    refs = set(value for value in dependencies if isinstance(value, str)) if isinstance(dependencies, list) else set()
    if parent := fields.get("parent"):
        refs.add(str(parent))
    return refs


def _task_summary(task: Task) -> dict[str, Any]:
    summary: dict[str, Any] = {"task": task.identity(), "decisions": None, "result": None,
                               "references": sorted(_references(task.frontmatter))}
    if task.status != "done":
        return summary
    ranges = section_ranges(task.body)
    for key, headings in (("decisions", {"## Decisions"}), ("result", {"## Result"})):
        values = [section_content(task.body, section) for section in ranges if section.heading in headings]
        section = "\n\n".join(value for value in values if value.strip())
        summary[key] = section[:PREVIEW_LIMIT] if section else None
    summary["completed"] = str(task.frontmatter.get("completed_at") or task.frontmatter.get("created") or "")
    summary["terms"] = sorted(context_terms("\n".join(value for value in
                             (task.title, summary["decisions"], summary["result"]) if value)))
    return summary


def _scan_file(path: Path, root: Path, fingerprint: list[int]) -> dict[str, Any]:
    relative = path.relative_to(root).as_posix()
    entry: dict[str, Any] = {"fingerprint": fingerprint, "ids": []}
    try:
        if not (stat.S_ISREG(fingerprint[-1]) or stat.S_ISLNK(fingerprint[-1])):
            raise RepoctlError("Task paths must be regular files", code="invalid_task_path")
        task = load_task(path, root, require_id=False)
        if task.id or path.name.startswith("T-"):
            entry["summary"] = _task_summary(task)
        if task.id:
            entry["ids"] = [task.id]
    except (RepoctlError, OSError, UnicodeError) as error:
        entry["problem"] = Problem.from_error(error, path=relative).to_dict()
        if stat.S_ISREG(fingerprint[-1]):
            try:
                entry["ids"] = sorted(_read_task_ids(path, root))
            except (RepoctlError, OSError, UnicodeError):
                pass
    return entry


def _scan(root: Path, cache: dict[str, Any]) -> tuple[TaskIndex, dict[str, Any]]:
    index = TaskIndex({}, [], [])
    current: dict[str, Any] = {}
    for folder in task_folders(root):
        try:
            paths = sorted(path for path in folder.iterdir() if path.suffix == ".md")
        except FileNotFoundError:
            continue
        except OSError as error:
            index.problems.append(Problem.from_error(error, path=folder.relative_to(root).as_posix()))
            continue
        for path in paths:
            relative = path.relative_to(root).as_posix()
            try:
                fingerprint = _fingerprint(path)
                entry = cache.get(relative)
                if entry is None or entry["fingerprint"] != fingerprint:
                    entry = _scan_file(path, root, fingerprint)
                    if fingerprint != _fingerprint(path):
                        raise RepoctlError("Task changed during the scan; retry", code="task_changed")
            except FileNotFoundError:
                continue
            except (RepoctlError, OSError) as error:
                index.problems.append(Problem.from_error(error, path=relative))
                continue
            if entry.get("problem", {}).get("code") != "io_error":
                current[relative] = entry
            if stat.S_ISREG(fingerprint[-1]) or stat.S_ISLNK(fingerprint[-1]):
                index.identities[path] = entry["ids"]
            if problem := entry.get("problem"):
                index.problems.append(Problem(**problem))
            if summary := entry.get("summary"):
                index.tasks.append(summary)
    return index, current


def _with_archive(root: Path, index: TaskIndex) -> TaskIndex:
    archive = read_archive_index(root)
    return TaskIndex(index.identities, index.tasks, index.problems, archive.entries, archive.problems)


def load_task_index(root: Path, *, persist: bool = True) -> TaskIndex:
    """Read current summaries and optionally save changed derived state."""
    path = _cache_path(root)
    if path is None:
        return _with_archive(root, _scan(root, {})[0])
    if not persist:
        return _with_archive(root, _scan(root, _read_cache(path) or {})[0])
    index = None
    try:
        with repoctl_lock(root, resource="task-index"):
            cache = _read_cache(path)
            index, current = _scan(root, cache or {})
            if current != cache and (current or path.exists()):
                _write_cache(path, current)
    except (RepoctlError, OSError):
        # A read-only workspace can still resolve the current Task documents.
        if index is None:
            index = _scan(root, _read_cache(path) or {})[0]
    return _with_archive(root, index)


def refresh_task_index_entry(root: Path, relative: str) -> None:
    """Refresh one entry when Markdown changed through a repoctl command."""
    try:
        cache_path = _cache_path(root)
        if cache_path is None or not cache_path.is_file():
            return
        with repoctl_lock(root, resource="task-index", timeout=0):
            records = _read_cache(cache_path)
            if records is None:
                return
            path = root / relative
            fingerprint = _fingerprint(path)
            if records.get(relative, {}).get("fingerprint") == fingerprint:
                return
            entry = _scan_file(path, root, fingerprint)
            if fingerprint != _fingerprint(path) or entry.get("problem", {}).get("code") == "io_error":
                records.pop(relative, None)
            else:
                records[relative] = entry
            _write_cache(cache_path, records)
    except (OSError, RepoctlError):
        # The document is already published. The next resume checks its stamp.
        pass


def related_tasks(index: TaskIndex, task: Task, *, context: str) -> list[dict[str, Any]]:
    terms = context_terms(context)
    references = _references(task.frontmatter)
    ranked = []
    for summary in index.tasks:
        prior = summary["task"]
        if (not prior["id"] or prior["id"] == task.id or prior["status"] != "done"
                or prior["repo_id"] != task.repo_id):
            continue
        linked = prior["id"] in references or task.id in summary["references"]
        overlap = len(terms.intersection(summary["terms"]))
        if linked or overlap:
            ranked.append(((linked, overlap, summary["completed"], prior["path"]), summary))
    for entry in index.archived:
        if not entry.get("id") or entry["id"] == task.id:
            continue
        summary = {
            "task": {
                "id": entry["id"], "title": entry["title"], "status": "archived",
                "path": entry["deleted_path"], "repo_id": "", "parent": "",
            },
            "decisions": None, "result": entry["result_summary"], "references": [],
            "completed": entry["finished_at"],
            "terms": sorted(context_terms("\n".join(value for value in
                                     (entry["title"], entry["result_summary"]) if value))),
            "archived": True,
        }
        linked = entry["id"] in references
        overlap = len(terms.intersection(summary["terms"]))
        if linked or overlap:
            ranked.append(((linked, overlap, summary["completed"], summary["task"]["path"]), summary))
    ranked.sort(key=lambda match: match[0], reverse=True)
    fields = ("id", "title", "path", "repo_id", "status")
    results = []
    for _rank, summary in ranked[:RELATED_LIMIT]:
        row = {**{key: summary["task"][key] for key in fields},
               "decisions": summary["decisions"], "result": summary["result"]}
        if summary.get("archived"):
            row["archived"] = True
        results.append(row)
    return results
