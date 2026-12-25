"""Forced template synchronization and authority-link migration."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from .io import Problem, RepoctlError, publish_text, source_lines

CONTRACT_PATH = "docs/template-contract.json"
CONTRACT_SCHEMA = "agent-handoff-template.contract"
BOARD_PATH = "docs/BOARD.md"
AUTHORITY_DIRS = ("specs", "architecture", "adr")
TASK_LINK = re.compile(r"\[([^\]]*)\]\(([^)]*tasks/[^)]*)\)")
TASK_ID = re.compile(r"\bT-(?:\d{14}Z(?:-[A-Za-z0-9]+)?|[A-Za-z][A-Za-z0-9-]*)\b")
H2 = re.compile(r"^##\s+(.+?)\s*$")


def _read_text(path: Path) -> str:
    with path.open(encoding="utf-8", newline="") as handle:
        return handle.read()


def _template_contract(template_root: Path) -> dict[str, Any]:
    path = template_root / CONTRACT_PATH
    try:
        contract = json.loads(_read_text(path))
    except FileNotFoundError as error:
        raise RepoctlError("Template contract is missing", code="template_contract_missing", path=CONTRACT_PATH) from error
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise RepoctlError(f"Template contract is invalid: {error}", code="template_contract_invalid", path=CONTRACT_PATH) from error
    if not isinstance(contract, dict) or contract.get("schema") != CONTRACT_SCHEMA:
        raise RepoctlError("Template contract schema is invalid", code="template_contract_invalid", path=CONTRACT_PATH)
    owned = contract.get("owned_paths")
    if not isinstance(owned, list) or not all(isinstance(item, str) and item and not item.startswith("/") and ".." not in Path(item).parts for item in owned):
        raise RepoctlError("Template contract owned_paths must be a list of relative paths",
                           code="template_contract_invalid", path=CONTRACT_PATH)
    return contract


def _merge_board(template_text: str, existing_text: str | None) -> str:
    if existing_text is None or not existing_text.strip():
        return template_text
    template = template_text.replace("\r\n", "\n").replace("\r", "\n").strip()
    existing = existing_text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if existing == template:
        return template_text
    template_lines = template.splitlines()
    intro_lines = template_lines[1:] if template_lines and template_lines[0].startswith("# ") else template_lines
    while intro_lines and not intro_lines[0].strip():
        intro_lines.pop(0)
    template_intro = "\n".join(intro_lines).strip()
    lines = existing.splitlines()
    if lines and lines[0].startswith("# "):
        lines = lines[1:]
    while lines and not lines[0].strip():
        lines.pop(0)
    remaining = "\n".join(lines)
    if template_intro and (remaining == template_intro or remaining.startswith(template_intro + "\n")):
        lines = remaining[len(template_intro):].splitlines()
        while lines and not lines[0].strip():
            lines.pop(0)
    elif lines and lines[0].lstrip().startswith("Optional links to current Tasks"):
        index = 0
        while index < len(lines) and lines[index].strip():
            index += 1
        lines = lines[index:]
        while lines and not lines[0].strip():
            lines.pop(0)
    body = "\n".join(lines).strip()
    if not body:
        return template_text
    return template_text.rstrip() + "\n\n" + body + "\n"


def _add_board_links(board_text: str, links: list[tuple[str, str]]) -> str:
    fresh: list[tuple[str, str]] = []
    for label, target in links:
        if f"]({target})" in board_text or any(target == seen for _label, seen in fresh):
            continue
        fresh.append((label, target))
    if not fresh:
        return board_text
    bullets = "\n".join(f"- [{label}]({target})" for label, target in fresh)
    heading = re.search(r"(?m)^##\s+Active\s*$", board_text)
    if heading:
        next_heading = re.search(r"(?m)^##\s+", board_text[heading.end():])
        position = heading.end() + (next_heading.start() if next_heading else len(board_text) - heading.end())
        prefix = board_text[:position].rstrip() + "\n\n" + bullets + "\n\n"
        suffix = board_text[position:].lstrip("\n")
        return prefix + suffix
    return board_text.rstrip() + "\n\n## Active\n\n" + bullets + "\n"


def _ensure_backlog_section(board_text: str) -> str:
    if re.search(r"(?m)^##\s+Backlog\s*$", board_text):
        return board_text
    return board_text.rstrip() + "\n\n## Backlog\n"


def _authority_paths(root: Path, files: dict[str, str]) -> list[str]:
    paths = [path for path in files if path == "docs/PRD.md"]
    for folder in AUTHORITY_DIRS:
        prefix = f"docs/{folder}/"
        paths.extend(sorted(path for path in files if path.startswith(prefix) and path.endswith(".md")))
    return sorted(set(paths))


def _migrate_authority_text(
    root: Path, relative: str, text: str,
) -> tuple[str, list[tuple[str, str]], list[tuple[str, str]], bool]:
    active: list[tuple[str, str]] = []
    archived: list[tuple[str, str]] = []
    lines: list[str] = []
    in_fence = False
    in_provenance = False
    changed = False
    source_path = root / relative
    for raw_line in source_lines(text):
        body = raw_line.rstrip("\r\n")
        ending = raw_line[len(body):]
        if body.lstrip().startswith("```"):
            in_fence = not in_fence
            lines.append(raw_line)
            continue
        heading = H2.match(body)
        if heading and not in_fence:
            in_provenance = heading.group(1).strip().casefold() == "provenance"
            lines.append(raw_line)
            continue
        if in_fence or in_provenance:
            lines.append(raw_line)
            continue
        updated = body
        for match in TASK_LINK.finditer(body):
            label = match.group(1).strip() or Path(match.group(2).split("#", 1)[0]).stem
            target = match.group(2).strip()
            target_path = target.split("#", 1)[0]
            resolved = (source_path.parent / target_path).resolve()
            try:
                workspace_relative = resolved.relative_to(root.resolve()).as_posix()
            except ValueError:
                workspace_relative = target_path
            if "archive/tasks/" in workspace_relative or "archive/tasks/" in target_path:
                archived.append((label, target))
            elif "tasks/" in workspace_relative or "tasks/" in target_path:
                try:
                    board_target = Path(os.path.relpath(resolved, (root / "docs").resolve())).as_posix()
                except ValueError:
                    board_target = target
                active.append((label, board_target))
            updated = updated.replace(match.group(0), label)
        updated = TASK_ID.sub("", updated)
        updated = re.sub(r"[ \t]{2,}", " ", updated)
        updated = re.sub(r"\(\s*\)", "", updated)
        if updated != body:
            changed = True
            if updated.strip() in {"", "-", "*", "+"} and body.strip():
                continue
        lines.append(updated + ending)
    updated_text = "".join(lines)
    if archived:
        bullets = [
            f"- [{label}]({target})"
            for label, target in dict.fromkeys(archived)
            if f"- [{label}]({target})" not in updated_text
        ]
        if bullets:
            changed = True
            block = "\n".join(bullets)
            heading = re.search(r"(?m)^##\s+Provenance\s*$", updated_text)
            if heading:
                next_heading = re.search(r"(?m)^##\s+", updated_text[heading.end():])
                position = heading.end() + (next_heading.start() if next_heading else len(updated_text) - heading.end())
                prefix = updated_text[:position].rstrip() + "\n\n" + block + "\n\n"
                suffix = updated_text[position:].lstrip("\n")
                updated_text = prefix + suffix
            else:
                updated_text = updated_text.rstrip() + "\n\n## Provenance\n\nNon-normative historical record.\n\n" + block + "\n"
    return updated_text, active, archived, changed


def sync_template(
    root: Path, *, source: Path, apply: bool = False,
) -> tuple[dict[str, Any], list[Problem]]:
    template_root = source.expanduser().resolve()
    if not template_root.is_dir():
        raise RepoctlError("Template directory does not exist", code="template_source_missing", path=str(source))
    contract = _template_contract(template_root)
    owned_paths = list(dict.fromkeys(contract["owned_paths"]))
    original: dict[str, str] = {}
    files: dict[str, str] = {}
    for relative in owned_paths:
        source_path = template_root / relative
        if not source_path.is_file():
            raise RepoctlError("Template-owned file is missing", code="template_file_missing", path=relative)
        destination = root / relative
        existing = _read_text(destination) if destination.is_file() else None
        if existing is not None:
            original[relative] = existing
        template_text = _read_text(source_path)
        if relative == BOARD_PATH:
            new_text = _merge_board(template_text, existing)
        else:
            new_text = template_text
        files[relative] = new_text
    authority = [path for path in (root / "docs" / "PRD.md",) if path.is_file()]
    for folder in AUTHORITY_DIRS:
        base = root / "docs" / folder
        if base.exists():
            for path in sorted(base.rglob("*.md")):
                relative = path.relative_to(root).as_posix()
                if relative not in files and path.is_file():
                    authority.append(path)
    for path in authority:
        relative = path.relative_to(root).as_posix()
        if relative not in original:
            original[relative] = _read_text(path)
        files.setdefault(relative, original[relative])
    migrated_active: list[dict[str, str]] = []
    migrated_archived: list[dict[str, str]] = []
    board_text = files.get(BOARD_PATH, original.get(BOARD_PATH, ""))
    for relative in _authority_paths(root, files):
        if relative not in files:
            continue
        updated, active, archived, changed = _migrate_authority_text(root, relative, files[relative])
        if changed:
            files[relative] = updated
        migrated_active.extend({"path": relative, "label": label, "target": target} for label, target in active)
        migrated_archived.extend({"path": relative, "label": label, "target": target} for label, target in archived)
    board_text = _add_board_links(board_text, [(item["label"], item["target"]) for item in migrated_active])
    board_text = _ensure_backlog_section(board_text)
    files[BOARD_PATH] = board_text
    changes: list[dict[str, Any]] = []
    unchanged = 0
    for relative in sorted(files):
        new_text = files[relative]
        previous = original.get(relative)
        if previous == new_text:
            unchanged += 1
            continue
        action = "create" if previous is None else "update"
        changes.append({"path": relative, "action": action, "bytes": len(new_text.encode("utf-8"))})
        if apply:
            destination = root / relative
            publish_text(
                destination, new_text, original_text=previous,
                changed_code="template_sync_conflict", display_path=relative,
            )
    data = {
        "template": {
            "path": str(template_root),
            "schema": contract.get("schema"),
            "version": contract.get("version"),
            "repoctl": contract.get("repoctl"),
        },
        "dry_run": not apply,
        "changed_count": len(changes),
        "unchanged_count": unchanged,
        "changes": changes,
        "migrated": {
            "active_task_links": migrated_active,
            "archived_task_links": migrated_archived,
        },
    }
    return data, []


def render_sync_text(data: dict[str, Any]) -> str:
    mode = "dry-run" if data.get("dry_run") else "applied"
    lines = [
        f"Template {data['template'].get('version')} sync ({mode}): "
        f"{data['changed_count']} changed, {data['unchanged_count']} unchanged"
    ]
    for item in data.get("changes", []):
        lines.append(f"- {item['action']} {item['path']} ({item['bytes']} bytes)")
    migrated = data.get("migrated") or {}
    if migrated.get("active_task_links"):
        lines.append(f"Active Task links moved to {BOARD_PATH}: {len(migrated['active_task_links'])}")
    if migrated.get("archived_task_links"):
        lines.append(f"Archived Task links moved to ## Provenance: {len(migrated['archived_task_links'])}")
    return "\n".join(lines)
