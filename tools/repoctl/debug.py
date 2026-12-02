"""Read the existing repoctl journal and record opted-in CLI outcomes."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import re
import stat
from typing import Any

from .io import RepoctlError, _reject_symlinked_parent_chain, repoctl_lock
from .knowledge_records import RECORDS_DIR
from .repositories import REPO_ID_RE, load_workspace_settings


JOURNAL = Path("docs/tasks/.repoctl-state/debug/events.jsonl")
MAX_BYTES = 8 * 1024 * 1024
MAX_REFS = 32
SCHEMA = "repoctl.debug.event"
_OBSERVED_OPTIONS = {"--workspace-root", "--workspace", "--repo-id", "--json", "--full", "--limit",
                     "--file", "--in-file", "--symbol", "--route", "--section", "--summary", "--changed"}


def _enabled(root: Path) -> bool:
    value = load_workspace_settings(root).get("debug_mode", False)
    if not isinstance(value, bool):
        raise RepoctlError("debug_mode must be true or false", code="invalid_debug_mode")
    return value


def _journal(root: Path, *, write: bool):
    path = root / JOURNAL
    _reject_symlinked_parent_chain(path)
    if path.is_symlink():
        raise RepoctlError("debug journal is a symlink", code="unsafe_debug_path")
    flags = os.O_RDWR | os.O_CREAT | os.O_APPEND if write else os.O_RDONLY
    fd = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), 0o600)
    handle = os.fdopen(fd, "a+b" if write else "rb")
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or (write and info.st_nlink != 1):
            raise RepoctlError("unsafe debug journal", code="unsafe_debug_path")
        if os.name == "posix":
            # v0.16 also locks this descriptor while appending or rotating.
            import fcntl
            mode = fcntl.LOCK_EX if write else fcntl.LOCK_SH
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
        return handle
    except BaseException:
        handle.close()
        raise


def _result(command: str, data: dict[str, Any]) -> dict[str, Any] | None:
    if command == "graph.search":
        values = [item["path"] for item in data["results"]]
        status = "found" if data.get("match_count") else "not_found"
    elif command == "task.resume":
        task = data["task"]
        if task:
            values, status = [task["path"]], "selected"
        else:
            values, status = [], "ambiguous" if data["candidates"] else "no_live"
    elif command == "task.show":
        values, status = [(data.get("task") or data)["path"]], "found"
    elif command.startswith("task.") and "path" in data:
        values, status = [data["path"]], data["status"]
    elif command in {"graph.query", "graph.workflow"}:
        result = data.get("result") or {}
        entries = [*result.get("matches", []), *result.get("stages", {}).get("implementation", [])]
        values = [entry.get("path") or entry.get("importer_path") for entry in entries]
        status = data.get("query_status", "unavailable")
    elif command == "knowledge.query":
        values = [(RECORDS_DIR / (item["record"]["id"] + ".json")).as_posix() for item in data["results"]]
        status = "found" if data["matched_count"] else "not_found"
    else:
        return None
    refs = list(dict.fromkeys(path for path in values if path and len(path) <= 1024 and path.isprintable()
                              and not Path(path).is_absolute() and ".." not in Path(path).parts and "\\" not in path))
    return {"status": status, "returned_reference_count": len(refs), "references_truncated": len(refs) > MAX_REFS,
            "references": [{"path": value} for value in refs[:MAX_REFS]]}


def record_command(root: Path, payload: dict, *, exit_code: int, duration_ms: int, argv: list[str]) -> None:
    if not _enabled(root):
        return
    command, data = payload["command"], payload["data"]
    task = data.get("task") or (data if command == "task.show" else {})
    repo_id = (data.get("repository") or {}).get("id") or task.get("repo_id") or data.get("repo_id") or ""
    target = {"repo_id": repo_id} if len(repo_id) <= 64 and REPO_ID_RE.fullmatch(repo_id) else {}
    task_id = task.get("id") or data.get("task_id", "")
    # The v2 target accepts timestamp-only IDs. Other Tasks are identified by their returned path.
    if re.fullmatch(r"T-[0-9]{14}Z", task_id):
        target["task_id"] = task_id
    started = datetime.now(UTC) - timedelta(milliseconds=duration_ms)
    event = {
        "schema": SCHEMA, "schema_version": 2, "timestamp": started.isoformat(),
        "command": command, "duration_ms": duration_ms,
        "request": {"argument_count": len(argv),
                    "option_names": sorted(_OBSERVED_OPTIONS.intersection(arg.partition("=")[0] for arg in argv))},
        "target": target,
        "outcome": {"ok": exit_code == 0, "exit_code": exit_code,
                    "problem_codes": sorted({p["code"] for p in payload["problems"]})[:100],
                    "warning_codes": sorted({p["code"] for p in payload["warnings"]})[:100]},
    }
    if exit_code == 0:
        result = _result(command, data)
        if result is not None:
            event["result"] = result
    line = (json.dumps(event, ensure_ascii=True, separators=(",", ":")) + "\n").encode()
    if len(line) > 64 * 1024 and "result" in event:
        event["result"].update(references=[], references_truncated=True)
        line = (json.dumps(event, separators=(",", ":")) + "\n").encode()
    path = root / JOURNAL
    _reject_symlinked_parent_chain(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with repoctl_lock(root, resource="debug", timeout=1), _journal(root, write=True) as handle:
        if os.fstat(handle.fileno()).st_size + len(line) > MAX_BYTES:
            marker = path.with_name("capture-truncated")
            if not marker.exists():
                marker.touch(mode=0o600, exist_ok=False)
            handle.truncate(0)
        handle.write(line)


def debug_summary(root: Path) -> dict[str, Any]:
    enabled = _enabled(root)
    path = root / JOURNAL
    _reject_symlinked_parent_chain(path)
    counts: dict[str, dict[str, Any]] = {}
    invalid = 0
    first = last = None
    incomplete = path.with_name("capture-truncated").is_file()
    try:
        handle = _journal(root, write=False)
    except FileNotFoundError:
        handle = None
    if handle is not None:
        with handle:
            if os.fstat(handle.fileno()).st_size > MAX_BYTES:
                handle.seek(-MAX_BYTES, os.SEEK_END)
                handle.readline()
                incomplete = True
            for line in handle:
                try:
                    row = json.loads(line)
                    command, stamp, exit_code = row["command"], row["timestamp"], row["outcome"]["exit_code"]
                    if (row["schema"] != SCHEMA or type(row["schema_version"]) is not int or
                            row["schema_version"] not in (1, 2) or
                            not isinstance(stamp, str) or type(exit_code) is not int or
                            not re.fullmatch(r"[a-z][a-z0-9_-]*(?:\.[a-z][a-z0-9_-]*)*", command)):
                        raise ValueError
                except (KeyError, TypeError, ValueError, RecursionError):
                    invalid += 1
                    continue
                if command == "debug.summary":
                    continue
                stats = counts.setdefault(command, {"called": 0, "succeeded": 0, "failed": 0})
                stats["called"] += 1
                stats["succeeded" if exit_code == 0 else "failed"] += 1
                result = row.get("result")
                if isinstance(result, dict) and isinstance(result.get("status"), str):
                    statuses = stats.setdefault("result_statuses", {})
                    status = result["status"]
                    statuses[status] = statuses.get(status, 0) + 1
                first = min(first, stamp) if first else stamp
                last = max(last, stamp) if last else stamp
    return {
        "capture": {
            "enabled": enabled, "journal_path": JOURNAL.as_posix(), "journal_exists": handle is not None,
            "event_count": sum(count["called"] for count in counts.values()), "invalid_event_count": invalid,
            "incomplete": incomplete or bool(invalid), "first_timestamp": first, "last_timestamp": last,
        },
        "commands": dict(sorted(counts.items())),
    }
