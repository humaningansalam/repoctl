"""Resolve configured authority documents from workspace settings."""
from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Any

from .io import Problem
from .repositories import load_workspace_settings

CONFIG_PATH = "docs/repoctl.json"
DEFAULT_AUTHORITY_PATHS = ("docs/PRD.md", "docs/specs", "docs/architecture", "docs/adr")


def _configured_values(settings: dict[str, Any]) -> tuple[list[Any], list[Problem], bool]:
    if "authority_paths" not in settings:
        return list(DEFAULT_AUTHORITY_PATHS), [], True
    raw = settings["authority_paths"]
    if not isinstance(raw, list):
        return [], [Problem(
            "warning", "authority_config_invalid",
            "docs/repoctl.json authority_paths must be an array", CONFIG_PATH,
        )], False
    return raw, [], False


def resolve_authority_files(
    root: Path, settings: dict[str, Any],
) -> tuple[list[Path], list[Problem]]:
    values, warnings, fallback = _configured_values(settings)
    root_resolved = root.resolve()
    files: list[Path] = []
    seen: set[Path] = set()

    def add(path: Path) -> None:
        if path.is_symlink() or not path.is_file():
            return
        resolved = path.resolve()
        try:
            resolved.relative_to(root_resolved)
        except ValueError:
            return
        if resolved in seen:
            return
        seen.add(resolved)
        files.append(resolved)

    for index, raw in enumerate(values):
        if not isinstance(raw, str) or not raw.strip():
            warnings.append(Problem(
                "warning", "authority_config_invalid",
                f"authority_paths[{index}] must be a non-empty workspace-relative path", CONFIG_PATH,
            ))
            continue
        value = raw.strip()
        if PurePosixPath(value).is_absolute() or Path(value).is_absolute():
            warnings.append(Problem(
                "warning", "authority_config_invalid",
                f"authority_paths[{index}] must be workspace-relative: {value}", CONFIG_PATH,
            ))
            continue
        candidate = root / value
        try:
            resolved = candidate.resolve()
            resolved.relative_to(root_resolved)
        except (OSError, ValueError):
            warnings.append(Problem(
                "warning", "authority_config_invalid",
                f"authority_paths[{index}] escapes the workspace: {value}", CONFIG_PATH,
            ))
            continue
        if not candidate.exists():
            if not fallback:
                warnings.append(Problem(
                    "warning", "authority_config_invalid",
                    f"authority_paths[{index}] does not exist: {value}", CONFIG_PATH,
                ))
            continue
        if candidate.is_dir():
            for path in sorted(candidate.rglob("*.md")):
                add(path)
        elif candidate.is_file():
            add(candidate)
        else:
            warnings.append(Problem(
                "warning", "authority_config_invalid",
                f"authority_paths[{index}] is not a file or directory: {value}", CONFIG_PATH,
            ))
    return files, warnings


def authority_files(
    root: Path, settings: dict[str, Any] | None = None,
) -> tuple[list[Path], list[Problem]]:
    if settings is None:
        settings = load_workspace_settings(root)
    return resolve_authority_files(root, settings)
