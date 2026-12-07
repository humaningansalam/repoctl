from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from .io import RepoctlError, publish_text
from .repository_git import observe_repo_git_state


REPO_ID_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
PRODUCT_REPO_DIRS = ("repos",)


class RepositoryIdentitySource(StrEnum):
    WORKSPACE = "workspace"
    RESERVED = "reserved"
    PINNED = "pinned"


@dataclass(frozen=True)
class RepoTarget:
    id: str
    root_path: Path
    display_path: str
    identity_source: RepositoryIdentitySource

    def __post_init__(self) -> None:
        object.__setattr__(self, "identity_source", RepositoryIdentitySource(self.identity_source))

    def to_dict(self) -> dict[str, str]:
        return {
            "id": self.id,
            "path": self.display_path,
            "identity_source": self.identity_source.value,
        }


class RepoSelectorStatus(StrEnum):
    RESOLVED = "resolved"
    NOT_FOUND = "not_found"
    INVALID = "invalid"
    AMBIGUOUS = "ambiguous"


@dataclass(frozen=True)
class RepoSelectorResolution:
    status: RepoSelectorStatus
    path: str = ""
    candidates: tuple[str, ...] = ()


@dataclass(frozen=True)
class RepoCandidate:
    display_path: str
    suggested_id: str
    git_toplevel: str

    def to_dict(self) -> dict[str, str]:
        return {
            "path": self.display_path,
            "suggested_id": self.suggested_id,
            "git_toplevel": self.git_toplevel,
        }


@dataclass(frozen=True)
class RepoLayout:
    placement: str
    targets: tuple[RepoTarget, ...]
    candidates: tuple[RepoCandidate, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "placement": self.placement,
            "targets": [target.to_dict() for target in self.targets],
            "candidates": [candidate.to_dict() for candidate in self.candidates],
        }


def _safe_rel(value: str) -> str:
    raw = value.strip().replace("\\", "/")
    if raw in {".", "./"}:
        return "."
    if Path(raw).is_absolute():
        raise RepoctlError(
            f"repository path must be workspace-relative: {value}",
            code="repository_topology_invalid",
            path=value,
        )
    while raw.startswith("./"):
        raw = raw[2:]
    raw = raw.strip("/")
    parts = [part for part in raw.split("/") if part not in {"", "."}]
    if not parts or any(part == ".." for part in parts):
        raise RepoctlError(f"invalid repository path: {value}", code="repository_topology_invalid", path=value)
    return "/".join(parts)


def resolve_repo_selector_path(
    value: str,
    *,
    repository_path: str = "",
    known_paths: set[str] | None = None,
    current_root: Path | None = None,
) -> RepoSelectorResolution:
    """Resolve repo-relative and selected workspace-relative selectors without guessing."""
    raw = value.strip()
    if not raw or "\\" in raw or Path(raw).is_absolute():
        return RepoSelectorResolution(RepoSelectorStatus.INVALID)
    while raw.startswith("./"):
        raw = raw[2:]
    raw = raw.strip("/")
    parts = [part for part in raw.split("/") if part not in {"", "."}]
    if not parts or any(part == ".." for part in parts):
        return RepoSelectorResolution(RepoSelectorStatus.INVALID)
    normalized = "/".join(parts)
    prefix = repository_path.strip().replace("\\", "/").strip("/")
    workspace_candidate = ""
    if prefix and normalized.startswith(prefix + "/"):
        workspace_candidate = normalized[len(prefix) + 1 :]
    candidates = tuple(dict.fromkeys(path for path in (normalized, workspace_candidate) if path))
    if known_paths is None:
        return RepoSelectorResolution(RepoSelectorStatus.RESOLVED, workspace_candidate or normalized)
    existing = tuple(
        path for path in candidates
        if path in known_paths or (current_root is not None and (current_root / path).is_file())
    )
    if len(existing) > 1:
        return RepoSelectorResolution(RepoSelectorStatus.AMBIGUOUS, candidates=existing)
    if existing:
        return RepoSelectorResolution(RepoSelectorStatus.RESOLVED, existing[0])
    return RepoSelectorResolution(RepoSelectorStatus.NOT_FOUND, workspace_candidate or normalized)


def _git_path(path: Path, option: str) -> Path | None:
    if not path.is_dir():
        return None
    result = subprocess.run(["git", "rev-parse", option], cwd=path, text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False)
    if result.returncode != 0 or not result.stdout.strip():
        return None
    try:
        return (path / result.stdout.strip()).resolve()
    except OSError:
        return None


def is_git_repo_root(path: Path) -> bool:
    git_marker = path / ".git"
    if not git_marker.exists():
        return False
    top = _git_path(path, "--show-toplevel")
    try:
        return top == path.resolve()
    except OSError:
        return False


def _target(root: Path, repo_id: str, rel: str, *, identity_source: str, require_git: bool = True) -> RepoTarget:
    if not REPO_ID_RE.match(repo_id):
        raise RepoctlError(f"invalid repository id: {repo_id}")
    rel = _safe_rel(rel)
    path = root / rel
    try:
        resolved = path.resolve()
        root_resolved = root.resolve()
        resolved.relative_to(root_resolved)
    except (OSError, ValueError):
        raise RepoctlError(f"repository path must stay inside workspace: {rel}")
    if require_git and not is_git_repo_root(path):
        raise RepoctlError(f"repository path is not a git top-level: {rel}")
    return RepoTarget(repo_id, path, rel, identity_source)


def _configured_targets(root: Path, settings: dict[str, Any]) -> tuple[RepoTarget, ...] | None:
    raw = settings.get("repositories")
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise RepoctlError("docs/repoctl.json repositories must be an array")
    targets: list[RepoTarget] = []
    ids: set[str] = set()
    paths: set[str] = set()
    resolved_roots: set[str] = set()
    git_toplevels: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise RepoctlError("docs/repoctl.json repositories entries must be objects")
        repo_id = item.get("id")
        path = item.get("path")
        if not isinstance(repo_id, str) or not repo_id.strip():
            raise RepoctlError("repository id must be a non-empty string")
        if not isinstance(path, str) or not path.strip():
            raise RepoctlError("repository path must be a non-empty string")
        folded = repo_id.strip().casefold()
        if folded in ids:
            raise RepoctlError(f"duplicate repository id: {repo_id}")
        ids.add(folded)
        rel = _safe_rel(path)
        if rel in paths:
            raise RepoctlError(f"duplicate repository path: {rel}")
        paths.add(rel)
        target = _target(root, repo_id.strip(), rel, identity_source="pinned", require_git=False)
        resolved_root = target.root_path.resolve().as_posix()
        if resolved_root in resolved_roots:
            raise RepoctlError(f"duplicate repository real path: {rel}", code="repository_topology_invalid", path=rel)
        resolved_roots.add(resolved_root)
        git_top = _git_path(target.root_path, "--show-toplevel")
        git_top_key = git_top.as_posix() if git_top else resolved_root
        if git_top_key in git_toplevels:
            raise RepoctlError(f"duplicate repository git root: {rel}", code="repository_topology_invalid", path=rel)
        git_toplevels.add(git_top_key)
        targets.append(target)
    return tuple(targets)


def _discover_git_roots(root: Path) -> list[str]:
    candidates: list[str] = []
    for rel in PRODUCT_REPO_DIRS:
        path = root / rel
        if is_git_repo_root(path):
            candidates.append(rel)
    repos_dir = root / "repos"
    if repos_dir.is_dir():
        for child in sorted(repos_dir.iterdir()):
            if child.name.startswith(".") or not child.is_dir():
                continue
            rel = f"repos/{child.name}"
            if is_git_repo_root(child):
                candidates.append(rel)
    return candidates


def _default_repository_id(rel: str) -> str:
    name = "main" if rel in {".", "repos"} else rel.rsplit("/", 1)[-1]
    if REPO_ID_RE.fullmatch(name):
        return name
    slug = re.sub(r"[^a-z0-9_-]+", "-", name.lower()).strip("-_")
    if not slug:
        return "repo"
    return slug if slug[0].isalpha() else f"repo-{slug}"


def _available_repository_id(rel: str, used: set[str]) -> str:
    base = _default_repository_id(rel)
    candidate = base
    suffix = 2
    while candidate in used:
        candidate = f"{base}-{suffix}"
        suffix += 1
    return candidate


def _repository_candidates(root: Path, discovered: list[str], targets: tuple[RepoTarget, ...]) -> tuple[RepoCandidate, ...]:
    selected_paths = {target.display_path for target in targets}
    unbound = [rel for rel in discovered if rel not in selected_paths]
    if not unbound:
        return ()
    selected_git_dirs = {
        common_dir
        for target in targets
        if (target.root_path / ".git").exists()
        and (common_dir := _git_path(target.root_path, "--git-common-dir")) is not None
    }
    checkouts: list[tuple[str, Path | None, bool]] = []
    for rel in unbound:
        path = root / rel
        common_dir = _git_path(path, "--git-common-dir")
        if common_dir not in selected_git_dirs:
            # Linked worktrees have their own git directory inside the shared one.
            primary = common_dir is not None and _git_path(path, "--git-dir") == common_dir
            checkouts.append((rel, common_dir, primary))

    primary_dirs = {common_dir for _, common_dir, primary in checkouts if primary}
    paths = [rel for rel, common_dir, primary in checkouts if primary or common_dir not in primary_dirs]
    used = {target.id for target in targets}
    suggestions: dict[str, str] = {}
    # Give directories with an existing valid name first choice of that ID.
    for rel in sorted(paths, key=lambda path: not REPO_ID_RE.fullmatch(path.rsplit("/", 1)[-1])):
        suggestions[rel] = _available_repository_id(rel, used)
        used.add(suggestions[rel])
    return tuple(RepoCandidate(rel, suggestions[rel], (root / rel).resolve().as_posix()) for rel in paths)


def _layout_from_settings(root: Path, settings: dict[str, Any]) -> RepoLayout:
    configured = _configured_targets(root, settings)
    discovered = _discover_git_roots(root)
    if configured is not None:
        placement, targets = "collection", configured
    elif "repos" in discovered or (not discovered and is_git_repo_root(root)):
        rel = "repos" if "repos" in discovered else "."
        target = _target(root, _default_repository_id(rel), rel, identity_source="reserved")
        placement, targets = "direct", (target,)
    else:
        placement = "collection" if discovered else "empty"
        targets = ()
    return RepoLayout(placement, targets, _repository_candidates(root, discovered, targets))


def repo_layout(root: Path) -> RepoLayout:
    return _layout_from_settings(root, load_workspace_settings(root))


def owning_workspace(checkout: Path) -> Path | None:
    """Only a declared or direct product checkout belongs to an outer workspace."""
    for parent in checkout.parents:
        configured = (parent / "docs/repoctl.json").is_file()
        if not configured and not (parent / "docs/tasks").is_dir():
            continue
        settings = load_workspace_settings(parent)
        entries = settings.get("repositories")
        if entries is None:
            return parent if checkout == parent / "repos" else None
        if isinstance(entries, list) and any(
            isinstance(entry, dict) and isinstance(entry.get("path"), str)
            and (parent / _safe_rel(entry["path"])).resolve() == checkout
            for entry in entries
        ):
            return parent
        return None
    return None


def current_product(root: Path, *, layout: RepoLayout | None = None) -> RepoTarget | None:
    """Infer a product only from the innermost Git checkout below this workspace."""
    here = Path.cwd().resolve()
    for candidate in (here, *here.parents):
        if not candidate.is_relative_to(root):
            break
        if (candidate / ".git").exists():
            if candidate == root and layout is None:
                # A Git workspace may contain documents only. Associate work
                # with the root product only when that identity was adopted.
                entries = load_workspace_settings(root).get("repositories")
                if not isinstance(entries, list) or not any(
                    isinstance(entry, dict) and entry.get("path") in (".", "./") for entry in entries
                ):
                    return None
            return next((target for target in (layout or repo_layout(root)).targets
                         if target.root_path.resolve() == candidate
                         and (candidate != root or target.identity_source == RepositoryIdentitySource.PINNED)), None)
    return None


def default_repo_target(root: Path, *, layout: RepoLayout | None = None) -> RepoTarget | None:
    layout = layout or repo_layout(root)
    if not layout.targets:
        return None
    if len(layout.targets) == 1:
        return _require_git_target(layout.targets[0])
    selected = current_product(root, layout=layout)
    if selected is None:
        raise RepoctlError("multiple product repositories configured; pass --repo-id", code="repository_selector_required")
    return _require_git_target(selected)


def _require_git_target(target: RepoTarget) -> RepoTarget:
    state = observe_repo_git_state(target)
    if not state.available:
        raise RepoctlError(state.reason, code="repository_git_unavailable", path=state.repo_path or target.display_path)
    return target


def workspace_target(root: Path) -> RepoTarget:
    """Select documents at the workspace root."""
    return RepoTarget("", root, ".", RepositoryIdentitySource.WORKSPACE)


def source_target(root: Path, *, repo_id: str | None = None, workspace: bool = False) -> RepoTarget:
    return workspace_target(root) if workspace else require_repo_target(root, repo_id=repo_id)


def registered_repo_target(root: Path, repo_id: str, *, layout: RepoLayout | None = None) -> RepoTarget:
    for target in (layout or repo_layout(root)).targets:
        if target.id == repo_id:
            return target
    raise RepoctlError(f"repository not found: {repo_id}", code="repository_not_found")


def require_repo_target(root: Path, repo_id: str | None = None, *, layout: RepoLayout | None = None) -> RepoTarget:
    layout = layout or repo_layout(root)
    if not layout.targets:
        raise RepoctlError("product repository is missing", code="repository_not_found")
    if repo_id:
        return _require_git_target(registered_repo_target(root, repo_id, layout=layout))
    return default_repo_target(root, layout=layout)


def repo_check_problems(root: Path, layout: RepoLayout) -> list[dict[str, str]]:
    problems: list[dict[str, str]] = []
    for target in layout.targets:
        state = observe_repo_git_state(target)
        if not state.available:
            problems.append(
                {
                    "severity": "error",
                    "code": "repository_git_unavailable",
                    "message": state.reason,
                    "repo_id": state.repo_id or target.id,
                    "path": state.repo_path or target.display_path,
                    "reason": state.reason,
                }
            )
    if layout.candidates:
        for candidate in layout.candidates:
            problems.append(
                {
                    "severity": "warning",
                    "code": "repository_identity_unbound",
                    "message": f"repository candidate has no pinned stable id: {candidate.display_path}",
                    "path": candidate.display_path,
                }
            )
    return problems


def adopt_repositories(root: Path, *, all_candidates: bool = False, path: str = "", repo_id: str = "") -> RepoLayout:
    if all_candidates and (path or repo_id):
        raise RepoctlError("--all cannot be combined with a path or --id")
    if not all_candidates and not path:
        raise RepoctlError("select a repository path or use --all")
    original, settings = _read_workspace_settings(root)
    layout = _layout_from_settings(root, settings)
    inferred = [
        (target.id, target.display_path) for target in layout.targets
        if target.identity_source == RepositoryIdentitySource.RESERVED
    ]
    if all_candidates:
        selected = inferred + [(candidate.suggested_id, candidate.display_path) for candidate in layout.candidates]
    else:
        rel = _safe_rel(path)
        suggested = {candidate.display_path: candidate.suggested_id for candidate in layout.candidates}
        suggested.update({target.display_path: target.id for target in layout.targets})
        identity = repo_id or suggested.get(rel) or _available_repository_id(rel, set(suggested.values()))
        selected = [(inferred_id, inferred_path) for inferred_id, inferred_path in inferred if inferred_path != rel]
        selected.append((identity, rel))
    if not selected:
        if settings.get("repositories"):
            return layout
        raise RepoctlError("no repository candidates to adopt")
    entries = list(settings.get("repositories") or [])
    pinned = {
        (target.id, target.display_path) for target in layout.targets
        if target.identity_source == RepositoryIdentitySource.PINNED
    }
    for identity, rel in selected:
        _target(root, identity, rel, identity_source="pinned")
        if (identity, rel) not in pinned:
            entries.append({"id": identity, "path": rel})
    if entries == settings.get("repositories"):
        return layout
    new_settings = {**settings, "repositories": entries}
    validated = _layout_from_settings(root, new_settings)
    publish_text(
        root / "docs/repoctl.json", json.dumps(new_settings, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        original_text=original, changed_code="workspace_settings_changed", display_path="docs/repoctl.json",
    )
    return validated


def _read_workspace_settings(root: Path) -> tuple[str | None, dict[str, Any]]:
    path = root / "docs/repoctl.json"
    try:
        source = path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return None, {}
    try:
        data = json.loads(source)
    except json.JSONDecodeError as exc:
        raise RepoctlError(f"invalid docs/repoctl.json: {exc.msg}", code="invalid_repoctl_settings", path="docs/repoctl.json") from exc
    if not isinstance(data, dict):
        raise RepoctlError("docs/repoctl.json must contain a JSON object", code="invalid_repoctl_settings", path="docs/repoctl.json")
    return source, data


def load_workspace_settings(root: Path) -> dict[str, Any]:
    return _read_workspace_settings(root)[1]
