"""Warn when docs/ contains non-document or oversized files."""

from __future__ import annotations

from pathlib import Path

from .io import Problem
from .repositories import load_workspace_settings


def docs_file_warnings(root: Path) -> list[Problem]:
    settings = load_workspace_settings(root)
    policy = settings.get("docs_files")
    if not isinstance(policy, dict):
        return []
    raw_extensions = policy.get("allowed_extensions")
    max_bytes = policy.get("max_bytes")
    if not isinstance(raw_extensions, list) or any(not isinstance(value, str) for value in raw_extensions):
        return []
    if not isinstance(max_bytes, int) or isinstance(max_bytes, bool) or max_bytes < 1:
        return []
    allowed = {value.lower() for value in raw_extensions}
    docs = root / "docs"
    if not docs.is_dir():
        return []
    warnings: list[Problem] = []
    for path in sorted(docs.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        extension = path.suffix.lower()
        size = path.lstat().st_size
        reasons: list[str] = []
        if extension not in allowed:
            reasons.append(f"extension {extension or '<none>'}")
        if size > max_bytes:
            reasons.append(f"size {size} > {max_bytes}")
        if reasons:
            warnings.append(Problem(
                "warning",
                "docs_non_document",
                "Non-document or oversized file in docs ("
                + ", ".join(reasons)
                + "); keep documents in docs and move temporary outputs to /tmp or an ignored run folder.",
                relative,
            ))
    return warnings
