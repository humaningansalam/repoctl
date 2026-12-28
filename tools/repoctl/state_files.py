"""Warn when derived .repoctl-state files accumulate past configured limits."""

from __future__ import annotations

from fnmatch import fnmatch
from pathlib import Path

from .io import Problem
from .repositories import load_workspace_settings


def _entry_size(path: Path) -> tuple[int, int]:
    if path.is_file() or path.is_symlink():
        return 1, path.lstat().st_size
    files = bytes_used = 0
    for item in path.rglob("*"):
        if item.is_file() or item.is_symlink():
            files += 1
            bytes_used += item.lstat().st_size
    return files, bytes_used


def _positive_int(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def state_file_warnings(root: Path) -> list[Problem]:
    settings = load_workspace_settings(root)
    policy = settings.get("state_files")
    if not isinstance(policy, dict):
        return []
    max_graph_bytes = _positive_int(policy.get("max_graph_bytes"))
    max_temp_bytes = _positive_int(policy.get("max_temp_bytes"))
    max_temp_files = _positive_int(policy.get("max_temp_files"))
    raw_patterns = policy.get("temp_paths")
    if (
        max_graph_bytes is None
        or max_temp_bytes is None
        or max_temp_files is None
        or not isinstance(raw_patterns, list)
        or any(not isinstance(value, str) or not value for value in raw_patterns)
    ):
        return []
    state = root / ".repoctl-state"
    if not state.is_dir():
        return []
    warnings: list[Problem] = []
    graph = state / "graph"
    if graph.is_dir():
        _, graph_bytes = _entry_size(graph)
        if graph_bytes > max_graph_bytes:
            warnings.append(Problem(
                "warning",
                "state_graph_oversized",
                f".repoctl-state/graph is {graph_bytes} bytes > {max_graph_bytes}; "
                "rebuild current graph state and remove obsolete derived files.",
                ".repoctl-state/graph",
            ))
    temp_files = temp_bytes = 0
    matched: list[str] = []
    for entry in sorted(state.iterdir()):
        if not any(fnmatch(entry.name, pattern) for pattern in raw_patterns):
            continue
        files, bytes_used = _entry_size(entry)
        temp_files += files
        temp_bytes += bytes_used
        matched.append(entry.name)
    if temp_files > max_temp_files or temp_bytes > max_temp_bytes:
        warnings.append(Problem(
            "warning",
            "state_temp_accumulated",
            f".repoctl-state temporary patterns hold {temp_files} files / {temp_bytes} bytes "
            f"(limits {max_temp_files} files / {max_temp_bytes} bytes: {', '.join(matched[:6])}); "
            "keep only current derived state and remove finished outputs.",
            ".repoctl-state",
        ))
    return warnings
