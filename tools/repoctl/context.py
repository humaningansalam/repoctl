"""Compact workspace context shared by context and Task entrypoints."""
from __future__ import annotations

import re
from pathlib import Path, PurePosixPath
from typing import Any

from .board import read_backlog_items
from .component_projection import component_projection
from .graph_store import load_materialized_graph
from .io import Problem, RepoctlError
from .knowledge_records import related_knowledge
from .repositories import (
    RepoSelectorStatus,
    RepoTarget,
    default_repo_target,
    repo_layout,
    source_target,
)
from .source_search import search_sources
from .task_index import load_task_index, related_tasks
from .tasks import OPEN_STATUSES, Task, load_tasks, resolve_task, task_handoff_body, task_size_warnings

AUTHORITY_TASK_ID = re.compile(r"\bT-(?:\d{14}Z(?:-[A-Za-z0-9]+)?|[A-Za-z][A-Za-z0-9-]*)\b")
AUTHORITY_TASK_LINK = re.compile(r"\]\([^)]*tasks/[^)]*\)")
H2 = re.compile(r"^##\s+(.+?)\s*$")
PATH_TOKEN = re.compile(r"(?<![\w/.-])(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.[A-Za-z0-9]+")
H3_NEXT = re.compile(r"(?m)^###\s+Next\s*$(.*?)(?=^###?\s+|\Z)", re.S)
PREVIEW_LIMIT = 1600
NEXT_LIMIT = 320
POINTER_BUDGET_STEP = 80
MAX_POINTERS = 20


def _preview(value: str, limit: int = PREVIEW_LIMIT) -> tuple[str, bool]:
    value = value.strip()
    if len(value) <= limit:
        return value, False
    return value[:limit].rstrip(), True


def next_action(handoff: str | None) -> str:
    if not handoff:
        return ""
    match = H3_NEXT.search(handoff)
    source = match.group(1) if match else handoff
    for line in source.splitlines():
        text = line.strip().lstrip("-*+ ").strip()
        if text:
            return _preview(text, NEXT_LIMIT)[0]
    return ""


def authority_warnings(root: Path) -> list[Problem]:
    files = [root / "docs" / "PRD.md"]
    for folder in ("specs", "architecture", "adr"):
        base = root / "docs" / folder
        if base.exists():
            files.extend(sorted(base.rglob("*.md")))
    warnings: list[Problem] = []
    for path in files:
        if not path.exists() or path.is_symlink() or not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as error:
            warnings.append(Problem("warning", "authority_unreadable", str(error), relative))
            continue
        in_provenance = False
        in_fence = False
        for number, line in enumerate(text.splitlines(), 1):
            if line.lstrip().startswith("```"):
                in_fence = not in_fence
                continue
            heading = H2.match(line)
            if heading and not in_fence:
                in_provenance = heading.group(1).strip().casefold() == "provenance"
                continue
            if in_provenance or in_fence:
                continue
            if AUTHORITY_TASK_LINK.search(line) or AUTHORITY_TASK_ID.search(line):
                warnings.append(Problem(
                    "warning", "authority_task_reference",
                    f"Task reference in authority text at line {number}: {line.strip()[:240]}",
                    relative,
                ))
    return warnings


def _target_for_context(root: Path, *, repo_id: str, task: Task | None) -> tuple[RepoTarget | None, dict[str, Any] | None]:
    selected = repo_id or (task.repo_id if task is not None else "")
    try:
        if selected:
            return source_target(root, repo_id=selected), None
        if not repo_layout(root).targets:
            return None, {"status": "no_repository"}
        return default_repo_target(root), None
    except RepoctlError as error:
        return None, {"status": "unavailable", "reason": error.code, "message": str(error)}


def _component_map(snapshot: Any) -> tuple[dict[str, list[str]], set[str]]:
    if snapshot is None:
        return {}, set()
    try:
        projection = component_projection(snapshot)
    except Exception:
        return {}, set()
    paths = projection.get("paths") if isinstance(projection.get("paths"), dict) else {}
    components = projection.get("components") if isinstance(projection.get("components"), list) else []
    return paths, set(str(value) for value in components)


def _path_pointer(
    root: Path,
    target: RepoTarget,
    snapshot: Any,
    component_paths: dict[str, list[str]],
    *,
    path: str,
    line: int,
    kind: str,
    match_kind: str = "",
) -> dict[str, Any] | None:
    prefix = target.display_path.rstrip("/") + "/" if target.display_path != "." else ""
    relative = path.removeprefix(prefix) if prefix and path.startswith(prefix) else path
    if target.display_path == ".":
        relative = path
    candidate = target.root_path / relative
    if not candidate.is_file():
        candidate = root / path
        if not candidate.is_file():
            return None
        relative = ""
    if not line or line < 1:
        line = 1
    item: dict[str, Any] = {"path": path, "line": line, "kind": kind}
    if relative:
        item["repository_path"] = relative
        components = component_paths.get(relative, [])
        if components:
            item["component_ids"] = components
    if match_kind:
        item["match_kind"] = match_kind
    return item


def _explicit_paths(root: Path, target: RepoTarget, query: str) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    seen: set[str] = set()
    prefix = target.display_path.rstrip("/") + "/" if target.display_path != "." else ""
    for token in PATH_TOKEN.findall(query):
        token = token.strip().strip("`'\"()[]{}.,;:")
        if not token or token in seen:
            continue
        candidates: list[tuple[str, Path, str]] = []
        if prefix and token.startswith(prefix):
            relative = token[len(prefix):]
            candidates.append((token, target.root_path / relative, relative))
        candidates.append((token, target.root_path / token, token))
        candidates.append((token, root / token, ""))
        for display, path, relative in candidates:
            try:
                if path.is_file():
                    seen.add(token)
                    found.append((display, relative))
                    break
            except OSError:
                continue
    return found


def graph_context(
    root: Path,
    *,
    query: str = "",
    task: Task | None = None,
    repo_id: str = "",
    budget: int = 800,
) -> tuple[dict[str, Any], list[Problem]]:
    warnings: list[Problem] = []
    if task is None and query:
        try:
            task = resolve_task(root, query)
        except RepoctlError:
            task = None
    handoff = None
    if task is not None:
        try:
            handoff = task_handoff_body(task)
        except RepoctlError:
            handoff = None
        query_text = f"{task.title}\n{handoff or ''}"
    else:
        query_text = query
    target, unavailable = _target_for_context(root, repo_id=repo_id, task=task)
    limit = max(1, min(MAX_POINTERS, budget // POINTER_BUDGET_STEP))
    if target is None:
        return {
            "task": task.identity() if task else None,
            "repository": None,
            "freshness": unavailable or {"status": "unavailable"},
            "materialization": {},
            "pointers": [],
            "truncated": False,
            "budget": budget,
        }, warnings
    snapshot, graph_problems, meta = load_materialized_graph(root, target=target, with_freshness=True)
    materialization = meta.get("materialization") or {}
    raw_freshness = meta.get("freshness") or {}
    freshness = {
        key: raw_freshness[key]
        for key in ("status", "refresh_command", "stale_path_count", "changed_paths", "knowledge_input_changed")
        if key in raw_freshness
    }
    if not freshness:
        freshness = {"status": materialization.get("status", "unavailable")}
    if materialization.get("refresh_command") and "refresh_command" not in freshness:
        freshness = {**freshness, "refresh_command": materialization["refresh_command"]}
    for problem in graph_problems:
        if problem.code not in {"graph_snapshot_stale"}:
            warnings.append(problem)
    component_paths, _components = _component_map(snapshot)
    pointers: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()

    def add(item: dict[str, Any] | None) -> None:
        if item is None:
            return
        key = (item.get("repository_path") or item["path"], item["line"])
        if key in seen:
            return
        seen.add(key)
        pointers.append(item)

    if query_text.strip():
        for display, relative in _explicit_paths(root, target, query_text):
            add(_path_pointer(
                root, target, snapshot, component_paths,
                path=display, line=1, kind="file", match_kind="explicit_path",
            ))
        if len(pointers) < limit:
            try:
                search_data, search_problems = search_sources(
                    root, target=target, query=query_text[:2000], limit=max(limit * 2, 10)
                )
            except (RepoctlError, OSError, UnicodeError) as error:
                warnings.append(Problem("warning", "graph_context_search_unavailable", str(error)))
                search_data, search_problems = {}, []
            for problem in search_problems:
                if problem.code in {"source_index_unavailable", "source_unreadable", "source_changed_during_read"}:
                    warnings.append(problem)
            for result in search_data.get("results", []):
                if len(pointers) >= limit:
                    break
                add(_path_pointer(
                    root, target, snapshot, component_paths,
                    path=result["path"], line=result.get("line_start", 1),
                    kind=result.get("kind", "file"), match_kind=result.get("match_kind", ""),
                ))
    truncated = len(pointers) > limit
    pointers = pointers[:limit]
    return {
        "task": task.identity() if task else None,
        "repository": target.to_dict(),
        "freshness": freshness,
        "materialization": materialization,
        "pointers": pointers,
        "truncated": truncated,
        "budget": budget,
    }, warnings


def _backlog_items(root: Path, limit: int = 5) -> dict[str, Any]:
    board = root / "docs" / "BOARD.md"
    if not board.exists() or not board.is_file():
        return {"items": [], "total_count": 0, "truncated": False}
    try:
        items = read_backlog_items(board.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, RepoctlError):
        return {"items": [], "total_count": 0, "truncated": False}
    rows = [{"id": item.id, "title": item.title, "line_start": item.line_start} for item in items]
    return {"items": rows[:limit], "total_count": len(rows), "truncated": len(rows) > limit}


def build_context(
    root: Path,
    *,
    task_id: str | None = None,
    repo_id: str = "",
    workspace: bool = False,
    budget: int = 800,
) -> tuple[dict[str, Any], list[Problem]]:
    warnings: list[Problem] = []
    read_errors: list[Problem] = []
    tasks = load_tasks(root, problems=read_errors)
    warnings.extend(read_errors)
    task: Task | None = None
    candidates: list[dict[str, str]] = []
    if task_id:
        task = resolve_task(root, task_id)
    else:
        live = [item for item in tasks if item.status in OPEN_STATUSES]
        if repo_id:
            live = [item for item in live if not item.repo_id or item.repo_id == repo_id]
        if len(live) == 1:
            task = live[0]
        else:
            candidates = [item.identity() for item in live]
    effective_repo = "" if workspace else (repo_id or (task.repo_id if task else ""))
    handoff = None
    if task is not None:
        try:
            handoff = task_handoff_body(task)
        except RepoctlError as error:
            warnings.append(Problem("warning", error.code, str(error), task.rel_path))
    context_text = f"{task.title}\n{handoff or ''}" if task else ""
    knowledge, knowledge_warnings = related_knowledge(root, repo_id=effective_repo, context=context_text)
    warnings.extend(knowledge_warnings)
    related: list[dict[str, Any]] = []
    if task is not None:
        related = related_tasks(load_task_index(root), task, context=context_text)
    graph, graph_warnings = graph_context(
        root, query=context_text, task=task, repo_id=effective_repo, budget=budget
    )
    graph.pop("task", None)
    warnings.extend(graph_warnings)
    if task is not None:
        warnings.extend(task_size_warnings(task))
    handoff_preview, handoff_truncated = _preview(handoff or "")
    data = {
        "task": task.identity() if task else None,
        "candidates": candidates,
        "handoff": handoff_preview if handoff is not None else None,
        "handoff_truncated": handoff_truncated,
        "next_action": next_action(handoff),
        "knowledge": knowledge,
        "related_tasks": {"records": related},
        "graph": graph,
        "backlog": _backlog_items(root),
        "budget": budget,
    }
    return data, warnings


def render_context_text(data: dict[str, Any]) -> str:
    lines: list[str] = []
    task = data.get("task")
    if task:
        lines.append(f"Task {task['id']} {task['status']} {task['title']}")
    else:
        lines.append("No active Task selected.")
        for candidate in data.get("candidates", []):
            lines.append(f"- {candidate['id']} {candidate['status']} {candidate['title']}")
    if data.get("next_action"):
        lines.append(f"Next: {data['next_action']}")
    knowledge = data.get("knowledge") or {}
    records = knowledge.get("records") or []
    stale = knowledge.get("stale_records") or []
    lines.append(f"Knowledge: {len(records)} relevant; {len(stale)} stale")
    for record in records:
        lines.append(f"- {record['id']} {record['path']}: {record['claim']}")
    for record in stale:
        lines.append(f"- stale {record['id']} {record['path']}: {record['claim']}")
    graph = data.get("graph") or {}
    freshness = graph.get("freshness") or {}
    repository = graph.get("repository") or {}
    lines.append(f"Graph: {repository.get('id', 'none')} {freshness.get('status', 'unavailable')}")
    if freshness.get("refresh_command"):
        lines.append(f"Refresh: {freshness['refresh_command']}")
    for pointer in graph.get("pointers", []):
        components = pointer.get("component_ids") or []
        suffix = f" [{', '.join(components)}]" if components else ""
        lines.append(f"- {pointer['path']}:{pointer['line']}{suffix}")
    backlog = data.get("backlog") or {}
    if backlog.get("items"):
        lines.append("Backlog:")
        for item in backlog["items"]:
            lines.append(f"- {item['id']} {item['title']}")
    return "\n".join(lines)


def render_graph_context_text(data: dict[str, Any]) -> str:
    repository = data.get("repository") or {}
    freshness = data.get("freshness") or {}
    lines = [f"Graph context: {repository.get('id', 'none')} ({freshness.get('status', 'unavailable')})"]
    if freshness.get("refresh_command"):
        lines.append(f"Refresh: {freshness['refresh_command']}")
    for pointer in data.get("pointers", []):
        components = pointer.get("component_ids") or []
        suffix = f" [{', '.join(components)}]" if components else ""
        lines.append(f"- {pointer['path']}:{pointer['line']}{suffix}")
    if data.get("truncated"):
        lines.append(f"Truncated to {len(data.get('pointers', []))} pointers (budget {data.get('budget')}).")
    return "\n".join(lines)
