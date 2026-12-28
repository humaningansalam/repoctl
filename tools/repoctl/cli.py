from __future__ import annotations

import argparse
import json
import os
import sys
import time
import tomllib
from collections import Counter
from pathlib import Path
from typing import Any

from .io import Problem, RepoctlError, find_workspace_root, publish_text, repoctl_lock


class RepoctlArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        error = RepoctlError(message, code="argparse_error")
        error.command = self.prog.replace("repoctl", "", 1).strip().replace(" ", ".")
        raise error


def _problem(value: Any) -> dict[str, Any]:
    return value.to_dict() if hasattr(value, "to_dict") else dict(value)


def _emit(args: argparse.Namespace, data: Any, problems=(), warnings=(), *, text: str = "", verbatim: bool = False, exit_code: int | None = None) -> int:
    items = [_problem(p) for p in problems]
    errors = [p for p in items if p.get("severity", "error") == "error"]
    warnings = [*[_problem(p) for p in warnings], *[p for p in items if p.get("severity") == "warning"]]
    payload = {"ok": not errors, "command": args.command, "data": data, "problems": errors, "warnings": warnings}
    output_bytes = 0
    if args.json:
        rendered = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
        sys.stdout.write(rendered + "\n")
        output_bytes += len((rendered + "\n").encode("utf-8"))
    else:
        if verbatim:
            sys.stdout.write(text)
            output_bytes += len(text.encode("utf-8"))
        elif text:
            rendered = text.rstrip()
            sys.stdout.write(rendered + "\n")
            output_bytes += len((rendered + "\n").encode("utf-8"))
        elif data:
            rendered = json.dumps(data, ensure_ascii=False, indent=2, default=str)
            sys.stdout.write(rendered + "\n")
            output_bytes += len((rendered + "\n").encode("utf-8"))
        for p in [*errors, *warnings]:
            where = f" [{p['path']}]" if p.get("path") else ""
            line = f"{p.get('code', 'error')}{where}: {p['message']}"
            sys.stderr.write(line + "\n")
            output_bytes += len((line + "\n").encode("utf-8"))
    code = int(bool(errors)) if exit_code is None else exit_code
    if hasattr(args, "_started") and args.command != "debug.summary":
        try:
            from .debug import record_command
            duration_ms = round((time.monotonic() - args._started) * 1000)
            record_command(
                _root(args), payload, exit_code=code, duration_ms=duration_ms, argv=args._argv,
                output_bytes=output_bytes,
                session_id=getattr(args, "session_id", None) or os.environ.get("REPOCTL_SESSION_ID", ""),
                trigger=getattr(args, "trigger", None) or os.environ.get("REPOCTL_TRIGGER", "cli"),
                variant=getattr(args, "variant", None) or os.environ.get("REPOCTL_VARIANT", "default"),
            )
        except Exception:
            pass  # Diagnostics must preserve the command's result if the journal is unavailable.
    return code


def _root(args: argparse.Namespace) -> Path:
    return find_workspace_root(getattr(args, "workspace_root", None))


def _target(root: Path, args: argparse.Namespace):
    from .repositories import source_target
    return source_target(root, repo_id=getattr(args, "repo_id", None), workspace=getattr(args, "workspace", False))


def _version_data() -> dict[str, str]:
    if __package__ == "repoctl":
        from importlib.metadata import version
        return {"version": version("repoctl"), "runtime_root": str(Path(__file__).resolve().parent)}
    root = Path(__file__).resolve().parents[2]
    with (root / "pyproject.toml").open("rb") as handle:
        version = tomllib.load(handle)["project"]["version"]
    return {"version": version, "runtime_root": str(root)}


def cmd_version(args: argparse.Namespace) -> int:
    data = _version_data()
    return _emit(args, data, text=data["version"])


def cmd_debug_summary(args: argparse.Namespace) -> int:
    from .debug import debug_summary
    return _emit(args, debug_summary(_root(args)))


def cmd_check(args: argparse.Namespace) -> int:
    from .archive_index import read_archive_index
    from .context import authority_warnings
    from .docs_files import docs_file_warnings
    from .state_files import state_file_warnings
    from .repositories import repo_check_problems, repo_layout
    from .tasks import load_tasks, task_size_warnings, validate_tasks
    from .workspace_git import workspace_git_warnings
    root = _root(args)
    read_errors: list[Problem] = []
    tasks = load_tasks(root, problems=read_errors)
    try:
        repo_problems = repo_check_problems(root, repo_layout(root))
    except (RepoctlError, OSError, UnicodeError) as error:
        read_errors.append(Problem.from_error(error))
        repo_problems = []
    archive = read_archive_index(root)
    warnings: list[Problem] = [
        *authority_warnings(root),
        *archive.problems,
        *workspace_git_warnings(root),
        *docs_file_warnings(root),
        *state_file_warnings(root),
    ]
    for task in tasks:
        warnings.extend(task_size_warnings(task))
    problems = [*read_errors, *validate_tasks(tasks), *repo_problems]
    return _emit(args, {"task_count": len(tasks)}, problems, warnings, exit_code=2 if read_errors else None,
                 text=f"Checked {len(tasks)} Task documents.")


def cmd_template_sync(args: argparse.Namespace) -> int:
    from .template_sync import render_sync_text, sync_template
    root = _root(args)
    apply = bool(args.apply)
    if apply:
        with repoctl_lock(root):
            data, warnings = sync_template(root, source=Path(args.template_source), apply=True)
    else:
        data, warnings = sync_template(root, source=Path(args.template_source), apply=False)
    return _emit(args, data, warnings=warnings, text=render_sync_text(data))


def cmd_repo(args: argparse.Namespace) -> int:
    from .repositories import adopt_repositories, repo_check_problems, repo_layout, require_repo_target
    root = _root(args)
    action = args.command.split(".")[-1]
    if action == "show":
        target = require_repo_target(root, args.repo_id)
        return _emit(args, {"repository": target.to_dict()}, text=f"{target.id} {target.display_path}")
    if action == "adopt":
        with repoctl_lock(root):
            layout = adopt_repositories(root, all_candidates=args.all, path=args.path or "", repo_id=args.repo_id or "")
    else:
        layout = repo_layout(root)
    problems = repo_check_problems(root, layout) if action == "check" else []
    return _emit(args, layout.to_dict(), problems)


def _task_data(task: Any, *, full: bool = False) -> dict[str, Any]:
    data: dict[str, Any] = task.identity()
    if full:
        data.update(frontmatter=task.frontmatter, body=task.body)
    return data


def _task_row(task: Any) -> str:
    return f"{task.id} {task.status} {task.title}"


def cmd_task_list(args: argparse.Namespace) -> int:
    from .archive_index import archive_task_data, read_archive_index
    from .repositories import current_product
    from .tasks import CLOSED_STATUSES, load_tasks
    root = _root(args)
    read_errors: list[Problem] = []
    tasks = load_tasks(root, problems=read_errors)
    archive = read_archive_index(root)
    include_archive = args.all or args.status == "archived"
    if args.status == "archived":
        tasks = []
    elif args.status is not None:
        tasks = [task for task in tasks if task.status == args.status]
    elif not args.all:
        tasks = [task for task in tasks if task.status not in CLOSED_STATUSES]
    if args.repo_id is not None:
        tasks = [task for task in tasks if task.repo_id == args.repo_id]
        archived_entries = []
    elif (product := current_product(root)) is not None:
        tasks = [task for task in tasks if not task.repo_id or task.repo_id == product.id]
        archived_entries = archive.entries if include_archive else []
    else:
        archived_entries = archive.entries if include_archive else []
    rows = [_task_row(task) for task in tasks]
    rows.extend(
        f"{entry['id']} archived {entry['title']}" for entry in archived_entries
    )
    text = "\n".join(rows) or ("No readable Tasks." if read_errors else "No Tasks.")
    archived_data = [archive_task_data(entry, root) for entry in archived_entries]
    return _emit(args, {"tasks": [*[_task_data(task) for task in tasks], *archived_data]},
                 read_errors, warnings=archive.problems, text=text,
                 exit_code=2 if read_errors else None)


def cmd_task_search(args: argparse.Namespace) -> int:
    from .archive_index import archive_task_data, read_archive_index, result_summary
    from .tasks import load_tasks
    root = _root(args)
    query = args.query.strip()
    if not query:
        raise RepoctlError("Search query must not be empty", code="invalid_query")
    read_errors: list[Problem] = []
    tasks = load_tasks(root, problems=read_errors)
    archive = read_archive_index(root)
    needle = query.casefold()
    results: list[dict[str, Any]] = []
    for task in tasks:
        summary = result_summary(task.body)
        if needle in "\n".join((task.id, task.title, summary)).casefold():
            results.append({
                **_task_data(task),
                "archived": False,
                "result_summary": summary,
            })
    for entry in archive.entries:
        if needle in "\n".join((entry["id"], entry["title"], entry["result_summary"])).casefold():
            results.append(archive_task_data(entry, root))
    rows = [
        f"{row['id']} {'archived' if row.get('archived') else row['status']} {row['title']}"
        for row in results
    ]
    text = "\n".join(rows) or "No matching Tasks."
    return _emit(args, {"query": query, "results": results}, read_errors,
                 warnings=archive.problems, text=text, exit_code=2 if read_errors else None)


def cmd_task_archive(args: argparse.Namespace) -> int:
    from .archive_index import archive_task
    root = _root(args)
    with repoctl_lock(root):
        data, warnings = archive_task(root, args.task_id)
    entry = data["entry"]
    text = (
        f"Archived {entry['id']} -> {data['index_path']}"
        if data["deleted"] else f"Already archived {entry['id']}"
    )
    return _emit(args, data, warnings=warnings, text=text)


def cmd_archive(args: argparse.Namespace) -> int:
    from .archive_index import build_archive_index
    root = _root(args)
    with repoctl_lock(root):
        data, warnings = build_archive_index(root, delete=bool(args.delete))
    text = (
        f"Indexed {data['indexed']} archived Task(s) in {data['index_path']}"
        f"; deleted {data['deleted']} body file(s)."
    )
    return _emit(args, data, warnings=warnings, text=text)


def cmd_task_show(args: argparse.Namespace) -> int:
    from .archive_index import archive_task_data, find_archive_entry, read_archive_index
    from .markdown import section_body
    from .tasks import resolve_task
    root = _root(args)
    try:
        task = resolve_task(root, args.task_id)
    except RepoctlError as error:
        if error.code != "task_not_found":
            raise
        archive = read_archive_index(root)
        entry = find_archive_entry(archive, args.task_id)
        if entry is None:
            raise
        if args.section:
            raise RepoctlError(
                f"Archived Task has no body: {entry['id']}",
                code="archived_task_no_body", path=entry["deleted_path"],
            )
        data = archive_task_data(entry, root)
        text = f"{entry['id']} archived {entry['title']}"
        if not args.summary:
            text += f"\n{entry['result_summary']}\n\nRestore: {data['restore_command']}"
        return _emit(args, data, warnings=archive.problems, text=text)
    data = _task_data(task, full=not args.summary)
    text = _task_row(task) if args.summary else task.body
    if args.section:
        text = section_body(task.body, args.section)
        data = {"task": _task_data(task), "section": args.section, "body": text}
    return _emit(args, data, text=text, verbatim=bool(args.section) or not args.summary)


def _emit_with_knowledge(args, root, data, text, *, repo_id, context, warnings=(), task=None, include_knowledge=True):
    from .context import graph_context
    from .knowledge_records import related_knowledge
    from .tasks import task_size_warnings
    extra_warnings = list(warnings)
    if include_knowledge:
        try:
            knowledge, issues = related_knowledge(root, repo_id=repo_id, context=context)
        except (OSError, UnicodeError, RepoctlError) as error:
            knowledge = None
            extra_warnings.append(Problem("warning", "knowledge_unavailable", str(error)))
        else:
            data["knowledge"] = knowledge
            extra_warnings.extend(issues)
    else:
        knowledge = None
    try:
        graph, graph_issues = graph_context(root, query=context, task=task, repo_id=repo_id, budget=800)
    except (OSError, UnicodeError, RepoctlError) as error:
        graph = {"repository": None, "freshness": {"status": "unavailable"}, "pointers": []}
        graph_issues = [Problem("warning", "graph_context_unavailable", str(error))]
    graph.pop("task", None)
    data["graph"] = graph
    extra_warnings.extend(graph_issues)
    if task is not None:
        extra_warnings.extend(task_size_warnings(task))
    if not args.json:
        additions: list[str] = []
        if knowledge and knowledge["records"]:
            additions.append("Knowledge")
            for entry in knowledge["records"]:
                suffix = "…" if entry["claim_truncated"] else ""
                additions.append(f"- {entry['id']} ({entry['path']}): {entry['claim']}{suffix}")
                if entry.get("source_paths"):
                    additions.append("  Sources: " + ", ".join(entry["source_paths"]))
        if knowledge and knowledge.get("stale_records"):
            additions.append("Stale Knowledge")
            for entry in knowledge["stale_records"]:
                additions.append(f"- {entry['id']} ({entry['path']}): {entry['claim']}")
        repository = graph.get("repository") or {}
        if repository:
            freshness = graph.get("freshness") or {}
            additions.append(f"Graph {repository.get('id')}: {freshness.get('status', 'unavailable')}")
            if freshness.get("refresh_command"):
                additions.append(f"  Refresh: {freshness['refresh_command']}")
            for pointer in graph.get("pointers", []):
                components = pointer.get("component_ids") or []
                suffix = f" [{', '.join(components)}]" if components else ""
                additions.append(f"- {pointer['path']}:{pointer['line']}{suffix}")
        if additions:
            text += "\n\n" + "\n".join(additions)
    return _emit(args, data, warnings=extra_warnings, text=text)


def cmd_task_resume(args: argparse.Namespace) -> int:
    from .archive_index import archive_task_data
    from .markdown import section_ranges
    from .repositories import current_product
    from .task_index import load_task_index, related_tasks
    from .tasks import OPEN_STATUSES, load_task, resolve_task, task_handoff_body
    root = _root(args)
    index = load_task_index(root)
    warnings: list[Problem] = list(index.archive_problems)
    if args.task_id:
        try:
            task = resolve_task(root, args.task_id, identities=index.identities)
        except RepoctlError as error:
            if error.code != "task_not_found":
                raise
            entry = next((item for item in index.archived if item["id"] == args.task_id.strip()), None)
            if entry is None:
                raise
            data = archive_task_data(entry, root)
            payload = {
                "task": data,
                "handoff": None,
                "archived": True,
                "result_summary": entry["result_summary"],
                "restore_command": data["restore_command"],
            }
            text = (
                f"{entry['id']} archived {entry['title']}\n"
                f"{entry['result_summary']}\n\nRestore: {data['restore_command']}"
            )
            return _emit(args, payload, warnings=warnings, text=text)
        if args.repo_id is not None and task.repo_id != args.repo_id:
            raise RepoctlError("The selected Task belongs to a different scope", code="task_scope_mismatch", path=task.rel_path)
    else:
        read_errors = index.problems
        candidates = [row["task"] for row in index.tasks if row["task"]["status"] in OPEN_STATUSES]
        if args.repo_id is not None:
            candidates = [task for task in candidates if task["repo_id"] == args.repo_id]
        elif (product := current_product(root)) is not None:
            candidates = [task for task in candidates if not task["repo_id"] or task["repo_id"] == product.id]
        if len(candidates) != 1 or read_errors:
            text = "Could not read all Tasks." if read_errors else "No live Tasks."
            if candidates:
                text = "Select a Task by ID.\n" + "\n".join("{id} {status} {title}".format_map(task) for task in candidates)
            return _emit(args, {"task": None, "candidates": candidates},
                         read_errors, text=text, exit_code=2 if read_errors else None)
        task = load_task(root / candidates[0]["path"], root, require_id=False)
    try:
        handoff = task_handoff_body(task)
    except RepoctlError as error:
        if not args.full or error.code != "duplicate_section":
            raise
        handoff = None
        warnings.append(Problem("warning", error.code, str(error), task.rel_path))
    data = {"task": _task_data(task, full=args.full), "handoff": handoff}
    heading = f"{task.id} {task.title}"
    if task.status == "blocked":
        reason = task.blocked_reason
        data["blocked_reason"] = reason
        heading += f"\nBlocked: {reason}" if reason else "\nBlocked"
    if args.full and not args.json:
        return _emit(args, data, warnings=warnings, text=task.source_text, verbatim=True)
    if args.json and not args.full:
        headings = Counter(section.heading for section in section_ranges(task.body))
        data["sections"] = [name.removeprefix("## ") for name, count in headings.items()
                            if count == 1 and not (name == "## Handoff" and handoff)]
    context = f"{task.title}\n{handoff or ''}"
    text = f"{heading}\n\n{handoff or task.body}"
    related = related_tasks(index, task, context=context)
    data["related_tasks"] = {"records": related}
    if related and not args.json:
        text += "\n\nRelated Tasks\n" + "\n".join(
            "- {id} {title} ({path})".format_map(entry) for entry in related)
    text = _offer_knowledge_promotion(data, text, task.id, task.rel_path, task.body)
    warnings.extend(Problem("warning", problem.code, problem.message, problem.path) for problem in index.problems)
    return _emit_with_knowledge(args, root, data, text, repo_id=task.repo_id, context=context, warnings=warnings, task=task)


def _offer_knowledge_promotion(data: dict[str, Any], text: str, task_id: str, path: str, body: str) -> str:
    from shlex import quote
    from .knowledge_records import knowledge_promotion
    if task_id and (promotion := knowledge_promotion(task_id, path, body)):
        data["promotion"] = promotion
        return text + f"\n\nPublish the Knowledge section with repoctl knowledge add --from-task {quote(task_id)}"
    return text


def _emit_task_edit(args, root, edit, status, text):
    from .markdown import parse_frontmatter, section_body
    from .tasks import load_task
    data = {"task_id": edit.task_id, "path": edit.path, "status": status}
    fields, body = parse_frontmatter(edit.text)
    task = load_task(root / edit.path, root)
    if status == "done":
        text = _offer_knowledge_promotion(data, text, edit.task_id, edit.path, body)
        return _emit(args, data, text=text)
    try:
        handoff = section_body(body, "Handoff")
    except RepoctlError as error:
        if error.code not in {"missing_section", "duplicate_section"}:
            raise
        handoff = ""
    include_knowledge = status == "doing"
    return _emit_with_knowledge(
        args, root, data, text, repo_id=fields.get("repo_id") or "",
        context=f"{fields.get('title') or ''}\n{handoff}", task=task,
        include_knowledge=include_knowledge,
    )


def _task_product_id(root: Path, repo_id: str | None) -> str:
    from .repositories import current_product, registered_repo_target
    if repo_id:
        return registered_repo_target(root, repo_id).id
    product = current_product(root)
    return product.id if product else ""


def cmd_task_create(args: argparse.Namespace) -> int:
    from .tasks import apply_task_edit, prepare_task_create
    root = _root(args)
    body = _read_authored_text(root, args.body_file) if args.body_file else None
    with repoctl_lock(root):
        repo_id = _task_product_id(root, args.repo_id)
        edit = prepare_task_create(title=args.title, slug=args.slug, area=args.area, owner=args.owner,
                                   parent=args.parent, repo_ref=args.repo_ref, repo_id=repo_id,
                                   depends_on=args.depends_on, body=body, start=args.start)
        apply_task_edit(root, edit)
    return _emit_task_edit(args, root, edit, "doing" if args.start else "todo", f"Created {edit.task_id}: {edit.path}")


def _read_authored_text(root: Path, file: str) -> str:
    path = Path(file)
    with (path if path.is_absolute() else root / path).open(encoding="utf-8", newline="") as handle:
        return handle.read()


def _read_note_arg(root: Path, value: str | None, file: str | None) -> str:
    return (_read_authored_text(root, file) if file else value or "").strip()


def cmd_task_handoff(args: argparse.Namespace) -> int:
    from .tasks import apply_task_edit, load_task, prepare_task_handoff, task_size_warnings
    root = _root(args)
    message = _read_authored_text(root, args.body_file) if args.body_file else args.body
    with repoctl_lock(root):
        edit, status = prepare_task_handoff(root, args.task_id, message)
        apply_task_edit(root, edit)
    task = load_task(root / edit.path, root)
    return _emit(args, {"task_id": edit.task_id, "path": edit.path, "status": status},
                 warnings=task_size_warnings(task), text=f"Updated Handoff in {edit.path}")


def cmd_task_transition(args: argparse.Namespace) -> int:
    from .tasks import (
        apply_task_edit, prepare_task_block, prepare_task_cancel, prepare_task_finish,
        prepare_task_reopen, prepare_task_start,
    )
    root = _root(args)
    operation = args.command.split(".")[-1]
    with repoctl_lock(root):
        if operation == "finish":
            edit = prepare_task_finish(root, args.task_id, summary=_read_note_arg(root, args.summary, args.summary_file))
        elif operation == "start":
            edit = prepare_task_start(root, args.task_id)
        elif operation == "reopen":
            reason = _read_note_arg(root, args.reason, args.reason_file)
            edit = prepare_task_reopen(root, args.task_id, reason=reason)
        else:
            reason = _read_note_arg(root, args.reason, args.reason_file)
            prepare = prepare_task_cancel if operation == "cancel" else prepare_task_block
            edit = prepare(root, args.task_id, reason=reason)
        apply_task_edit(root, edit)
    status = {"start": "doing", "finish": "done", "cancel": "canceled", "block": "blocked", "reopen": "doing"}[operation]
    return _emit_task_edit(args, root, edit, status, f"{edit.task_id}: {status}")


def _board_text(source: str | None) -> str:
    from .markdown import record_section_entry, has_section
    text = source if source is not None else "# Board\n"
    if not has_section(text, "Backlog"):
        text = record_section_entry(text, "Backlog", "")
    return text


def cmd_backlog(args: argparse.Namespace) -> int:
    from .board import add_backlog_item, read_backlog_items, remove_backlog_item, resolve_backlog_item
    root = _root(args)
    operation = args.command.split(".")[-1]
    path = root / "docs/BOARD.md"
    if operation in {"add", "remove"}:
        with repoctl_lock(root):
            original = path.read_bytes().decode("utf-8") if path.exists() else None
            source = _board_text(original)
            if operation == "add":
                body = _read_authored_text(root, args.body_file) if args.body_file else ""
                updated, item = add_backlog_item(source, args.title, body)
            else:
                updated, item = remove_backlog_item(source, args.backlog_id)
            publish_text(path, updated, original_text=original,
                         changed_code="board_changed", display_path="docs/BOARD.md")
        return _emit(args, {"item": item.to_dict()}, text=f"{operation}: {item.id}")
    source = _board_text(path.read_bytes().decode("utf-8") if path.exists() else None)
    if operation == "show":
        item = resolve_backlog_item(source, args.backlog_id)
        return _emit(args, {"item": item.to_dict()}, text=item.raw)
    items = read_backlog_items(source)
    return _emit(args, {"items": [item.to_dict() for item in items]},
                 text="\n\n".join(item.raw for item in items) or "Backlog is empty.")


def cmd_index_code(args: argparse.Namespace) -> int:
    from .code_index import build_code_index
    root = _root(args)
    entries, problems, data = build_code_index(root, changed=args.changed, limit=args.limit, target=_target(root, args))
    return _emit(args, {**data, "files": [entry.to_dict() for entry in entries]}, problems)


def _snapshot_summary(snapshot: Any) -> dict[str, Any]:
    return {"repository": snapshot.repository, "snapshot_digest": snapshot.snapshot_digest,
            "source_count": len(snapshot.sources), "node_count": len(snapshot.nodes),
            "edge_count": len(snapshot.edges), "completeness": snapshot.completeness}


def cmd_graph_build(args: argparse.Namespace) -> int:
    from .graph_store import materialize_graph
    root = _root(args)
    target = _target(root, args)
    with repoctl_lock(root, resource="graph-" + target.id):
        snapshot, problems, meta = materialize_graph(root, target=target, rebuild=args.rebuild)
    data = {"repository": target.to_dict(), "summary": _snapshot_summary(snapshot) if snapshot else None,
            "materialization": meta.get("materialization", {})}
    if args.full:
        data["snapshot"] = snapshot.to_dict() if snapshot else None
    return _emit(args, data, problems)


def _graph_for_query(args: argparse.Namespace):
    from .graph_store import load_materialized_graph
    root = _root(args)
    target = _target(root, args)
    snapshot, problems, meta = load_materialized_graph(root, target=target, with_freshness=True)
    for item in meta.pop("freshness_problems", []):
        problems.append(Problem(**item))
    freshness = meta.get("freshness", {})
    if freshness.get("status") == "stale":
        problems.append(Problem("warning", "graph_snapshot_stale",
                                f"Refresh the saved Graph with {freshness['refresh_command']}"))
    return root, target, snapshot, problems, meta


def cmd_graph_query(args: argparse.Namespace) -> int:
    from .graph import graph_query_selector, query_graph
    from .knowledge_records import observe_graph_knowledge
    selectors = ("file", "import_ref", "symbol", "callers_of", "callees_of", "impact_file", "impact_symbol")
    values = {key: getattr(args, key) for key in selectors}
    _, problem = graph_query_selector(values, depth=args.depth, in_file=args.in_file)
    if problem:
        return _emit(args, {"result": None}, [problem])
    root, _, snapshot, problems, meta = _graph_for_query(args)
    if snapshot is None or any(p.severity == "error" for p in problems):
        return _emit(args, {"result": None, "query_status": "unavailable", **meta}, problems)
    result, query_problems = query_graph(snapshot, in_file=args.in_file, depth=args.depth, **values)
    problems.extend(query_problems)
    if result:
        live_warnings = observe_graph_knowledge(root, result.get("nodes", []))
        result["warnings"] = [*result.get("warnings", []), *(issue.to_dict() for issue in live_warnings)]
    warnings = list((result or {}).get("warnings", []))
    data = {"result": result,
            "query_status": (result or {}).get("query_status", "unavailable"),
            "snapshot_digest": snapshot.snapshot_digest,
            "completeness": (result or {}).get("completeness", snapshot.completeness),
            **meta}
    return _emit(args, data, problems, warnings)


def cmd_graph_workflow(args: argparse.Namespace) -> int:
    from .graph_workflow import query_graph_workflow, workflow_selector_problem
    selector = {"route": args.route or "", "symbol": args.symbol or "", "in_file": args.in_file}
    if problem := workflow_selector_problem(**selector):
        result = {"status": "invalid", "problem": problem}
        return _emit(args, {"result": result, "query_status": "invalid"}, [Problem("error", "graph_workflow_invalid", problem)])
    _, target, snapshot, problems, meta = _graph_for_query(args)
    if snapshot is None or any(p.severity == "error" for p in problems):
        return _emit(args, {"result": None, "query_status": "unavailable", **meta}, problems)
    result = query_graph_workflow(snapshot, target=target, freshness=meta["freshness"], **selector)
    if result["status"] in {"invalid", "ambiguous"}:
        problems.append(Problem("error", "graph_workflow_" + result["status"],
                                result["problem"] if result["status"] == "invalid" else result["warnings"][0]))
    data = {"result": result, "query_status": result["status"], "completeness": snapshot.completeness, **meta}
    warnings = [{"code": "graph_workflow_partial", "message": message} for message in result.get("warnings", [])]
    return _emit(args, data, problems, warnings)


def cmd_graph_search(args: argparse.Namespace) -> int:
    from .source_search import search_sources, render_source_search_markdown, render_source_search_text
    root = _root(args)
    data, problems = search_sources(root, target=_target(root, args), query=args.query, limit=args.limit)
    render = render_source_search_markdown if args.format == "markdown" else render_source_search_text
    return _emit(args, data, problems, text="" if args.json or not data else render(data))


def cmd_context(args: argparse.Namespace) -> int:
    from .context import build_context, render_context_text
    root = _root(args)
    data, warnings = build_context(
        root, task_id=args.task_id, repo_id=args.repo_id or "",
        workspace=args.workspace, budget=args.budget,
    )
    return _emit(args, data, warnings=warnings, text=render_context_text(data))


def cmd_graph_context(args: argparse.Namespace) -> int:
    from .context import graph_context, render_graph_context_text
    root = _root(args)
    data, warnings = graph_context(
        root, query=args.query, repo_id=args.repo_id or "", budget=args.budget,
    )
    return _emit(args, data, warnings=warnings, text=render_graph_context_text(data))


def cmd_knowledge(args: argparse.Namespace) -> int:
    from .knowledge_records import (
        add_knowledge_record, check_knowledge_records, deprecate_knowledge_record,
        knowledge_status, query_knowledge_records, resolve_knowledge_record,
        show_knowledge_record, stale_knowledge_records, verify_knowledge_record,
    )
    root = _root(args)
    repo_id = args.repo_id or ""
    operation = args.command.split(".")[-1]
    query_scope = repo_id if args.repo_id or args.workspace else None
    warnings: list[Any] = []
    if operation == "add":
        if args.section is not None and args.from_task is None:
            raise RepoctlError("--section requires --from-task", code="argparse_error")
        claim = _read_note_arg(root, args.claim, args.claim_file)
        reason = _read_note_arg(root, args.reason, args.reason_file)
        with repoctl_lock(root):
            from .repositories import current_product, registered_repo_target
            task = None
            if args.from_task is not None:
                from .tasks import resolve_task
                task = resolve_task(root, args.from_task)
                if not args.workspace and args.repo_id is None:
                    product = current_product(root)
                    repo_id = product.id if product else task.repo_id
                if repo_id != task.repo_id:
                    raise RepoctlError("The Task belongs to a different scope", code="task_scope_mismatch", path=task.rel_path)
                if repo_id:
                    registered_repo_target(root, repo_id)
            elif repo_id:
                registered_repo_target(root, repo_id)
            elif not args.workspace:
                product = current_product(root)
                repo_id = product.id if product else ""
            data, problems, warnings = add_knowledge_record(
                root, repo_id=repo_id, kind=args.kind, claim=claim, reason=reason,
                sources=args.source, applies_to=args.applies_to, replaces=args.replaces, author=args.author,
                from_task=task, section=args.section if args.section is not None else "Knowledge",
                dry_run=args.dry_run)
    elif operation == "show":
        data, problems = show_knowledge_record(root, record_id=args.record_id, repo_id=query_scope)
    elif operation == "check":
        data, problems = check_knowledge_records(root, repo_id=query_scope, include_superseded=args.include_superseded)
    elif operation == "query":
        data, problems, warnings = query_knowledge_records(root, repo_id=query_scope, query=args.query,
                include_superseded=args.include_superseded, limit=args.limit)
    elif operation == "stale":
        data, problems = stale_knowledge_records(root, repo_id=query_scope)
    elif operation == "verify":
        with repoctl_lock(root):
            data, problems, warnings = verify_knowledge_record(
                root, record_id=args.record_id, repo_id=query_scope, accept=args.accept)
    elif operation == "deprecate":
        with repoctl_lock(root):
            reason = _read_note_arg(root, args.reason, args.reason_file)
            data, problems = deprecate_knowledge_record(
                root, record_id=args.record_id, repo_id=query_scope, reason=reason)
    elif operation == "replace":
        if args.section is not None and args.from_task is None:
            raise RepoctlError("--section requires --from-task", code="argparse_error")
        claim = _read_note_arg(root, args.claim, args.claim_file)
        reason = _read_note_arg(root, args.reason, args.reason_file)
        with repoctl_lock(root):
            target, target_problems = resolve_knowledge_record(root, record_id=args.record_id, repo_id=query_scope)
            if target is None:
                data, problems = {}, target_problems
            else:
                target_repo = str(target.get("repo_id") or "")
                task = None
                if args.from_task is not None:
                    from .tasks import resolve_task
                    task = resolve_task(root, args.from_task)
                    if target_repo != task.repo_id:
                        raise RepoctlError("The Task belongs to a different scope", code="task_scope_mismatch", path=task.rel_path)
                data, problems, warnings = add_knowledge_record(
                    root, repo_id=target_repo, kind=args.kind, claim=claim, reason=reason,
                    sources=args.source, applies_to=args.applies_to, replaces=[args.record_id],
                    author=args.author, from_task=task,
                    section=args.section if args.section is not None else "Knowledge",
                    dry_run=args.dry_run)
                if data:
                    data["replaced"] = args.record_id
    else:
        data = knowledge_status(root, repo_id=query_scope)
        problems = data.pop("problems", [])
    return _emit(args, data, problems, warnings)


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be a positive integer") from error
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def build_parser() -> argparse.ArgumentParser:
    parser = RepoctlArgumentParser(prog="repoctl", description="Task documents, repository observations and source search.")
    parser.add_argument("--version", action="store_true", help="show runtime version")
    parser.add_argument("--json", action="store_true", help="return a JSON result")
    parser.add_argument("--workspace-root", help="workspace directory; defaults to REPOCTL_WORKSPACE_ROOT or cwd")
    parser.add_argument("--session-id", help="session ID recorded in the debug journal")
    parser.add_argument("--trigger", help="invocation trigger recorded in the debug journal")
    parser.add_argument("--variant", help="experiment variant recorded in the debug journal")
    parser.set_defaults(command="")
    groups = parser.add_subparsers(dest="group")

    def command(sub, name: str, identity: str, func, help: str):
        child = sub.add_parser(name, help=help, description=help)
        child.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="return a JSON result")
        child.add_argument("--workspace-root", default=argparse.SUPPRESS, help="workspace directory")
        child.add_argument("--session-id", default=argparse.SUPPRESS, help="session ID recorded in the debug journal")
        child.add_argument("--trigger", default=argparse.SUPPRESS, help="invocation trigger recorded in the debug journal")
        child.add_argument("--variant", default=argparse.SUPPRESS, help="experiment variant recorded in the debug journal")
        child.set_defaults(command=identity, func=func)
        return child

    def group(name: str, help: str):
        child = groups.add_parser(name, help=help, description=help)
        return child.add_subparsers(dest=f"{name}_command", required=True)

    def scope(child, *, workspace: bool = True):
        selected = child.add_mutually_exclusive_group()
        selected.add_argument("--repo-id", help="repository ID")
        if workspace:
            selected.add_argument("--workspace", action="store_true", help="select workspace documents")

    def full(child):
        child.add_argument("--full", action="store_true", help="include full source data and diagnostics")

    def text_input(child, name: str, *, required: bool = False):
        pair = child.add_mutually_exclusive_group(required=required)
        pair.add_argument(f"--{name}", default="", help=f"{name.replace('-', ' ')} text")
        pair.add_argument(f"--{name}-file", default="", help=f"UTF-8 file containing {name.replace('-', ' ')}")
        return pair

    command(groups, "version", "version", cmd_version, "Show runtime version.")
    debug = group("debug", "Inspect workspace command diagnostics.")
    command(debug, "summary", "debug.summary", cmd_debug_summary, "Summarize the local command journal.")
    command(groups, "check", "check", cmd_check, "Check all Task documents and repository registration.")
    context = command(groups, "context", "context", cmd_context,
                      "Show compact Task, Knowledge, Graph and Backlog context.")
    context.add_argument("task_id", nargs="?", help="Task ID or document path")
    scope(context)
    context.add_argument("--budget", type=_positive_int, default=800, help="approximate token budget for pointers")

    repo = group("repo", "Select and register repositories.")
    command(repo, "list", "repo.list", cmd_repo, "List repositories and unregistered candidates.")
    show = command(repo, "show", "repo.show", cmd_repo, "Show a repository.")
    show.add_argument("repo_id", help="registered repository ID")
    command(repo, "check", "repo.check", cmd_repo, "Check repository registration.")
    adopt = command(repo, "adopt", "repo.adopt", cmd_repo, "Register a repository without generating indexes.")
    adopt.add_argument("path", nargs="?", help="workspace-relative repository path")
    adopt.add_argument("--all", action="store_true", help="register all detected candidates")
    adopt.add_argument("--id", dest="repo_id", help="repository ID")

    task = group("task", "Create and update independent Task documents.")
    create = command(task, "create", "task.create", cmd_task_create, "Create one Task.")
    create.add_argument("title", help="Task title")
    create.add_argument("--slug", help="optional filename stem")
    create.add_argument("--body-file", help="UTF-8 Markdown body, preserved as supplied")
    create.add_argument("--area", default="", help="free-form area label")
    create.add_argument("--owner", default="", help="Task owner")
    create.add_argument("--parent", default="", help="parent Task ID; lifecycle remains independent")
    create.add_argument("--repo-id", default="", help="registered repository ID")
    create.add_argument("--repo-ref", default="", help="optional descriptive repository reference")
    create.add_argument("--depends-on", action="append", default=[], help="advisory Task dependency; repeat as needed")
    create.add_argument("--start", action="store_true", help="create in doing status")
    listing = command(task, "list", "task.list", cmd_task_list, "List open Task documents.")
    selection = listing.add_mutually_exclusive_group()
    selection.add_argument("--all", action="store_true", help="include completed and canceled Tasks")
    selection.add_argument("--status", help="select one status, regardless of document location")
    listing.add_argument("--repo-id", help="filter by repository ID")
    search = command(task, "search", "task.search", cmd_task_search, "Search active and indexed archived Tasks.")
    search.add_argument("query", help="search text")
    show = command(task, "show", "task.show", cmd_task_show, "Read one Task.")
    show.add_argument("task_id", help="Task ID or document path")
    show.add_argument("--summary", action="store_true", help="omit body and frontmatter")
    show.add_argument("--section", help="read one named Markdown section")
    resume = command(task, "resume", "task.resume", cmd_task_resume, "Read the Handoff and current blocker, or list available Tasks. Use --full for the entire selected document.")
    resume.add_argument("task_id", nargs="?", help="Task ID or document path")
    resume.add_argument("--repo-id", help="filter unselected Task candidates by product")
    full(resume)
    handoff = command(task, "handoff", "task.handoff", cmd_task_handoff, "Save the current next step without changing Task status.")
    handoff.add_argument("task_id", help="Task ID or document path")
    text_input(handoff, "body", required=True)
    for name, help in (
        ("start", "Set a Task to doing."),
        ("finish", "Mark a Task done and optionally record its Result."),
        ("cancel", "Mark a Task canceled without moving its document."),
        ("block", "Set a Task to blocked."),
        ("reopen", "Reopen a closed Task and record why."),
    ):
        child = command(task, name, f"task.{name}", cmd_task_transition, help)
        child.add_argument("task_id", help="Task ID or document path")
        if name in {"cancel", "block", "reopen"}:
            text_input(child, "reason")
        if name == "finish":
            text_input(child, "summary")
    archive_task = command(task, "archive", "task.archive", cmd_task_archive, "Index a closed Task and delete its body.")
    archive_task.add_argument("task_id", help="Task ID or document path")
    archive_group = group("archive", "Inspect and maintain the archived Task index.")
    archive_build = command(archive_group, "build", "archive.build", cmd_archive, "Build docs/archive/index.jsonl from archived Task bodies.")
    archive_build.add_argument("--delete", action="store_true", help="delete archived Task bodies after writing the index")
    backlog = group("backlog", "Edit optional Board backlog entries.")
    command(backlog, "list", "backlog.list", cmd_backlog, "List backlog entries.")
    add = command(backlog, "add", "backlog.add", cmd_backlog, "Add a backlog entry.")
    add.add_argument("title", help="entry title")
    add.add_argument("--body-file", help="UTF-8 file containing the entry")
    for name in ("show", "remove"):
        child = command(backlog, name, f"backlog.{name}", cmd_backlog, f"{name.title()} a backlog entry.")
        child.add_argument("backlog_id", help="backlog entry ID")

    index = group("index", "Inspect source files.")
    code = command(index, "code", "index.code", cmd_index_code, "Read syntax and import facts.")
    scope(code, workspace=False)
    code.add_argument("--changed", action="store_true", help="inspect Git changes")
    code.add_argument("--limit", type=int, default=200, help="maximum files; -1 means all")

    graph = group("graph", "Build and query a derived source index.")
    build = command(graph, "build", "graph.build", cmd_graph_build, "Build or refresh Graph from source files.")
    scope(build, workspace=False)
    full(build)
    build.add_argument("--rebuild", action="store_true", help="regenerate the Graph and text index")
    query = command(graph, "query", "graph.query", cmd_graph_query, "Read files, symbols and relationships from the saved Graph.")
    scope(query, workspace=False)
    for name in ("file", "symbol", "callers-of", "callees-of", "impact-file", "impact-symbol", "in-file"):
        query.add_argument(f"--{name}", default="", help=f"{name.replace('-', ' ')} selector")
    query.add_argument("--import", dest="import_ref", default="", help="import selector")
    query.add_argument("--depth", type=int, default=1, help="relationship traversal depth")
    workflow = command(graph, "workflow", "graph.workflow", cmd_graph_workflow, "Locate route or symbol implementation and tests using the saved Graph.")
    scope(workflow, workspace=False)
    selector = workflow.add_mutually_exclusive_group(required=True)
    selector.add_argument("--route", help="HTTP route literal")
    selector.add_argument("--symbol", help="symbol name")
    workflow.add_argument("--in-file", default="", help="entrypoint file relative to the repository or its workspace")
    search = command(graph, "search", "graph.search", cmd_graph_search,
                     "Search project source and documents outside workspace Task and Knowledge records. "
                     "Long lines show a clipped preview.")
    scope(search)
    search.add_argument("query", help="search text")
    search.add_argument("--limit", type=int, default=20, help="maximum results; -1 means all")
    search.add_argument("--format", choices=("text", "markdown"), default="text", help="human-readable format")
    graph_context_command = command(
        graph, "context", "graph.context", cmd_graph_context,
        "Show compact component and file pointers for a Task or query.",
    )
    scope(graph_context_command, workspace=False)
    graph_context_command.add_argument("query", help="Task ID/path or search text")
    graph_context_command.add_argument("--budget", type=_positive_int, default=800, help="approximate token budget for pointers")

    template = group("template", "Update template-owned workspace documents.")
    sync = command(template, "sync", "template.sync", cmd_template_sync,
                   "Force-update template-owned documents and migrate authority Task links.")
    sync.add_argument("--from", dest="template_source", required=True, help="template checkout directory")
    sync.add_argument("--dry-run", action="store_true", help="preview changes without writing (default)")
    sync.add_argument("--apply", action="store_true", help="write the previewed changes")

    knowledge = group("knowledge", "Store and query reusable claims with source citations.")
    for name in ("add", "show", "query", "check", "status", "stale", "verify", "replace", "deprecate"):
        child = command(knowledge, name, f"knowledge.{name}", cmd_knowledge, f"{name.title()} Knowledge records.")
        scope(child)
        if name == "add":
            child.add_argument("--kind", default="", help="optional free-form record kind")
            claim = text_input(child, "claim", required=True)
            claim.add_argument("--from-task", help="promote an authored Task section by ID or document path")
            child.add_argument("--section", help="exact Task section heading to promote (default: Knowledge)")
            text_input(child, "reason")
            child.add_argument("--source", action="append", default=[], help="workspace-relative source; repeat as needed")
            child.add_argument("--applies-to", action="append", default=[], help="repository-relative file; repeat as needed")
            child.add_argument("--replaces", action="append", default=[], help="replaced record ID; repeat as needed")
            child.add_argument("--author", default="", help="record author")
            child.add_argument("--dry-run", action="store_true", help="preview without writing")
        elif name == "show":
            child.add_argument("record_id", help="Knowledge record ID")
        elif name == "check":
            child.add_argument("--include-superseded", action="store_true", help="also check historical citations")
        elif name == "query":
            child.add_argument("query", help="search text")
            child.add_argument("--include-superseded", action="store_true", help="include replaced and deprecated records")
            child.add_argument("--limit", type=int, default=10, help="maximum returned records; -1 means all, 0 returns counts only")
        elif name == "verify":
            child.add_argument("record_id", help="Knowledge record ID")
            child.add_argument("--accept", action="store_true", help="refresh changed source hashes after confirming the claim")
        elif name == "deprecate":
            child.add_argument("record_id", help="Knowledge record ID")
            text_input(child, "reason")
        elif name == "replace":
            child.add_argument("record_id", help="Knowledge record ID to replace")
            child.add_argument("--kind", default="", help="optional free-form record kind")
            claim = text_input(child, "claim")
            claim.add_argument("--from-task", help="promote an authored Task section by ID or document path")
            child.add_argument("--section", help="exact Task section heading to promote (default: Knowledge)")
            text_input(child, "reason")
            child.add_argument("--source", action="append", default=[], help="workspace-relative source; repeat as needed")
            child.add_argument("--applies-to", action="append", default=[], help="repository-relative file; repeat as needed")
            child.add_argument("--author", default="", help="record author")
            child.add_argument("--dry-run", action="store_true", help="preview without writing")
    return parser


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    args = argparse.Namespace(command="", json="--json" in raw)
    started = time.monotonic()
    try:
        args = parser.parse_args(raw)
        args._started = started
        args._argv = raw
        if args.version:
            args.command = "version"
            return cmd_version(args)
        if not hasattr(args, "func"):
            parser.print_help()
            return 0
        return args.func(args)
    except ModuleNotFoundError as error:
        if error.name not in {"markdown_it", "mdurl"}:
            raise
        runtime = Path(__file__).resolve().parents[2]
        repair = ("Reinstall the repoctl package with its dependencies." if __package__ == "repoctl" else
                  f"Run 'uv sync --locked --no-dev' in {runtime}.")
        message = f"Missing runtime dependency {error.name}. {repair}"
        return _emit(args, {}, [Problem("error", "runtime_dependency_missing", message)], exit_code=2)
    except (RepoctlError, OSError, UnicodeError, ValueError) as error:
        args.command = getattr(error, "command", "") or args.command
        return _emit(args, {}, [Problem.from_error(error)], exit_code=2)
