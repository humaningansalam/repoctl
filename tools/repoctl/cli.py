from __future__ import annotations

import argparse
from contextlib import nullcontext
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from .action_guidance import prioritize_next_actions
from .board import append_backlog_item, backlog_warnings, parse_board, read_backlog_items, remove_backlog_item, render_board, resolve_backlog_item, check_board
from .code_index import build_code_index
from .completion_catalogue import CompletionCatalogueUnavailable, CompletionCatalogueUnavailableReason, audit_completion_catalogue, completion_catalogue_namespaces, completion_catalogue_status, rebuild_completion_catalogue
from .context import build_graph_source_evidence, compact_graph_source_evidence, render_graph_source_markdown, render_graph_source_text
from .context_benchmark import materialize_context_benchmark_corpus, run_context_benchmark
from .debug import begin_debug, bind_debug_command, debug_capture, debug_summary, finish_debug, observe_context, observe_envelope, observe_problem
from .git import repo_changed_entries, repo_commit_range_entries, repo_evidence_fingerprint, repo_git_head, repo_is_ancestor
from .graph import compact_relationship_candidates, query_graph
from .graph_workflow import query_graph_workflow, evaluate_workflow_benchmark
from .graph_model import digest_data
from .graph_store import compact_graph_freshness, graph_materialization_freshness, graph_stale_paths, load_materialized_graph, materialize_graph
from .graph_structured_relations import STRUCTURED_EDGE_KIND
from .io import RepoctlError, atomic_write, find_workspace_root, repoctl_lock, repoctl_command_prefix
from .knowledge_records import (
    KnowledgeArtifactErrorCode,
    add_knowledge_record,
    check_knowledge_records,
    knowledge_status,
    prepare_knowledge_record,
    query_knowledge_records,
    show_knowledge_record,
)
from .knowledge_projection import (
    initialize_empty_knowledge_projection,
    knowledge_projection_path,
    load_knowledge_projection,
    rebuild_knowledge_projection,
)
from .meta import check_meta, ensure_store, exclude_path, init_store, meta_query, meta_status, meta_suggest, move_annotation, remove_annotation, set_annotation, show_annotation
from .markdown import find_section, parse_labeled_list_section, section_ranges
from .repositories import evidence_target, workspace_target, RepoLayout, RepoTarget, adopt_repositories, default_repo_target, repo_check_problems, repo_layout, repository_state_namespaces, require_repo_target, resolve_task_repo_target, unbound_repository_state_namespaces
from .settings import debug_mode
from .task_history_migration import prepare_history_witness, receipt_witness
from .template_contract import require_compatible_template_contract
from .tasks import LIVE, Problem, _completion_receipt_path, archive_locator_path, archive_locator_text, attribute_acknowledged_committed_changes, completion_receipt_artifact_for_task, REPO_REQUIRED_AREAS, TaskResumeSelectionStatus, _entry_mutation_paths, _require_no_integrity_problems, append_task_log, bind_task_handoff, block_task, cancel_task, collect_completion_receipt_collection, committed_range_baseline_conflicts, create_task_file, discovery_recorded, discovery_scope_delta, finish_task, load_task_resume_binding, load_tasks, live_chosen_overlaps, live_tasks, repo_changes_since_task_start, resolve_task, resolve_task_baseline_ownerships, select_task_for_resume, start_task, task_content_audit, migrate_task_slop_text, task_baseline_ownership_evidence, task_chosen_matches_start, task_discovery_values, task_worktree_history_is_disjoint, task_handoff_is_generated_template, task_handoff_observation, task_repo_head_at_start, update_task_discovery, validate_live_task_states, validate_tasks, validate_workspace_write_path
from .upgrade import apply_upgrade, plan_upgrade, require_upgrade_target, upgrade_status, write_plan


class RepoctlArgparseError(RuntimeError):
    def __init__(self, message: str, *, command: str = "repoctl") -> None:
        super().__init__(message)
        self.command = command


def _parser_command_identity(prog: str) -> str:
    return ".".join(prog.split()[1:]) or "repoctl"


class RepoctlSubParsersAction(argparse._SubParsersAction):
    def add_parser(self, name: str, **kwargs: Any) -> argparse.ArgumentParser:
        internal = bool(kwargs.pop("internal", False))
        command = _parser_command_identity(f"{self._prog_prefix} {name}")
        subject, _, verb = command.rpartition(".")
        purpose = str(kwargs.get("help") or (f"{verb.capitalize()} {subject.replace('.', ' ')}." if subject else f"Manage {verb} operations."))
        kwargs.setdefault("help", purpose)
        kwargs.setdefault("description", purpose)
        parser = super().add_parser(name, **kwargs)
        if internal:
            self._choices_actions = [action for action in self._choices_actions if action.dest != name]
        self.metavar = "{" + ",".join(action.dest for action in self._choices_actions) + "}"
        parser.set_defaults(command_id=command)
        return parser


class RepoctlDataError(RepoctlError):
    def __init__(self, message: str, *, data: dict[str, Any], **kwargs: Any) -> None:
        super().__init__(message, **kwargs)
        self.data = data


class GraphQueryIntent(StrEnum):
    FILE = "file"
    SYMBOL = "symbol"
    TASK = "task"
    GENERIC = "generic"


class ResultScope(StrEnum):
    TASK = "task"
    WORKSPACE_CONTROL_PLANE = "workspace_control_plane"


class ProductReadiness(StrEnum):
    NOT_EVALUATED = "not_evaluated"


class UpgradePostflightStatus(StrEnum):
    READY = "ready"
    READY_WITH_MAINTENANCE = "ready_with_maintenance"
    RECOVERY_REQUIRED = "recovery_required"


class NextActionKind(StrEnum):
    BASELINE_OWNERSHIP_RESOLUTION = "baseline_ownership_resolution"
    TASK_SCOPE_REVIEW = "task_scope_review"
    GRAPH_BUILD = "graph_build"
    GRAPH_REBUILD = "graph_rebuild"
    GRAPH_REFRESH = "graph_refresh"
    COMPLETION_CATALOGUE_REBUILD = "completion_catalogue_rebuild"
    KNOWLEDGE_REBUILD = "knowledge_rebuild"
    GRAPH_SEARCH_RESUME = "graph_search_resume"
    TASK_HANDOFF_BIND = "task_handoff_bind"
    DISCOVERY_INPUT = "discovery_input"
    METADATA_INPUT = "metadata_input"


class BaselineOwnership(StrEnum):
    TASK = "task"
    PREEXISTING = "preexisting"
    DELTA = "delta"
    EXTERNAL = "external"


class TaskScopeResolution(StrEnum):
    ADD_TO_CHOSEN = "add_to_chosen"
    REVERT_CHANGE = "revert_change"
    MOVE_TO_FOLLOW_UP = "move_to_follow_up"


class WorkspaceBaselineResolution(StrEnum):
    RESTORE_TASK_START = "restore_task_start"
    MOVE_TO_REPO_CHILD = "move_to_repo_child"


COMPACT_PATH_LIMIT = 20
RESUME_PROBLEM_SAMPLE_LIMIT = 3
COMPLETION_CATALOGUE_UNAVAILABLE_CODES = frozenset(
    reason.value for reason in CompletionCatalogueUnavailableReason
)


@dataclass(frozen=True)
class TaskHealth:
    """Repository lifecycle health, independent from Handoff freshness."""

    status: str
    problems: tuple[Problem, ...]

    @property
    def executable(self) -> bool:
        return self.status == "healthy"

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "executable": self.executable,
            "codes": sorted({problem.code for problem in self.problems}),
        }


def _task_health_problem_summary(problems: tuple[Problem, ...]) -> list[dict[str, Any]]:
    grouped: dict[str, list[Problem]] = {}
    for problem in problems:
        grouped.setdefault(problem.code, []).append(problem)
    summary: list[dict[str, Any]] = []
    for code in sorted(grouped):
        items = grouped[code]
        paths = sorted({problem.path for problem in items if problem.path})
        summary.append(
            {
                "code": code,
                "count": len(items),
                "sample_paths": paths[:RESUME_PROBLEM_SAMPLE_LIMIT],
                "paths_truncated": len(paths) > RESUME_PROBLEM_SAMPLE_LIMIT,
            }
        )
    return summary


def _compact_task_health_problems(problems: tuple[Problem, ...]) -> list[Problem]:
    first_by_code: dict[str, Problem] = {}
    for problem in problems:
        first_by_code.setdefault(problem.code, problem)
    compact: list[Problem] = []
    for item in _task_health_problem_summary(problems):
        first = first_by_code[item["code"]]
        count = int(item["count"])
        compact.append(
            Problem(
                first.severity,
                first.code,
                (
                    first.message
                    if count == 1
                    else f"{count} repository lifecycle problems have code {first.code}; inspect task doctor or task resume --full for complete paths"
                ),
                (item["sample_paths"] or [first.path])[0],
                first.cause_code,
            )
        )
    return compact


class RepoctlArgumentParser(argparse.ArgumentParser):
    def add_argument(self, *args: str, **kwargs: Any) -> argparse.Action:
        positional = bool(args) and not args[0].startswith("-")
        if "help" not in kwargs and (positional or kwargs.get("required", False)):
            dest = str(kwargs.get("dest") or (args[0] if positional else args[0].lstrip("-").replace("-", "_")))
            label = dest.replace("_", " ")
            qualifier = "optional" if kwargs.get("nargs") in {"?", "*"} else "required"
            source = " from the matching list command" if dest.endswith("_id") or dest in {"repo_id", "task"} else ""
            artifact = " artifact path" if dest in {"baseline", "candidate", "plan_file"} else ""
            kwargs["help"] = f"{qualifier} {label}{source}{artifact}; constrained values appear in usage"
        return super().add_argument(*args, **kwargs)

    def add_subparsers(self, **kwargs: Any) -> Any:
        kwargs.setdefault("action", RepoctlSubParsersAction)
        return super().add_subparsers(**kwargs)

    def parse_args(self, args: list[str] | None = None, namespace: argparse.Namespace | None = None) -> argparse.Namespace:
        parsed, extras = self.parse_known_args(args, namespace)
        if extras:
            raise RepoctlArgparseError(f"unrecognized arguments: {' '.join(extras)}", command=parsed.command_id)
        return parsed

    def _check_value(self, action: argparse.Action, value: Any) -> None:
        if isinstance(action, RepoctlSubParsersAction) and value not in action.choices:
            raise argparse.ArgumentError(action, f"invalid choice: {value!r} (choose from {', '.join(repr(choice.dest) for choice in action._choices_actions)})")
        super()._check_value(action, value)

    def error(self, message: str) -> None:
        raise RepoctlArgparseError(message, command=_parser_command_identity(self.prog))

    def exit(self, status: int = 0, message: str | None = None) -> None:
        if status:
            raise RepoctlArgparseError((message or "argument parsing failed").strip(), command=_parser_command_identity(self.prog))
        super().exit(status, message)


def _json(data: Any, *, compact: bool = False) -> None:
    _complete_json_envelope(data)
    observe_envelope(data)
    if compact:
        print(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    else:
        print(json.dumps(data, ensure_ascii=False, indent=2))


def _complete_json_envelope(data: Any) -> None:
    if isinstance(data, dict) and "ok" in data:
        envelope_keys = {"ok", "command", "data", "warnings", "problems", "next_actions"}
        unknown_keys = sorted(set(data) - envelope_keys)
        if unknown_keys:
            raise RepoctlError(
                f"JSON envelope contains command-specific top-level fields: {', '.join(unknown_keys)}",
                code="invalid_json_envelope",
            )
        if not str(data.get("command") or ""):
            raise RepoctlError("JSON envelope is missing command identity", code="invalid_json_envelope")
        if not isinstance(data.get("data"), dict):
            raise RepoctlError("JSON envelope data must be an object", code="invalid_json_envelope")
        data.setdefault("warnings", [])
        data.setdefault("problems", [])
        data.setdefault("next_actions", _next_actions_for_problems([*data.get("problems", []), *data.get("warnings", [])], data=data.get("data", data)))
        data["next_actions"] = prioritize_next_actions(data)
        _validate_targeted_next_actions(data)


def _validate_targeted_next_actions(envelope: dict[str, Any]) -> None:
    actions = envelope.get("next_actions")
    if not isinstance(actions, list):
        raise RepoctlError("JSON envelope next_actions must be a list", code="invalid_json_envelope")
    for action in actions:
        if not isinstance(action, dict) or "target_ref" not in action:
            continue
        target_ref = str(action.get("target_ref") or "")
        source_value: Any = envelope
        for segment in target_ref.split(".") if target_ref else []:
            if not isinstance(source_value, dict) or segment not in source_value:
                source_value = None
                break
            source_value = source_value[segment]
        if not isinstance(source_value, list) or not source_value or any(not isinstance(target, str) or not target for target in source_value):
            raise RepoctlError(
                "targeted next_action target_ref must resolve to a non-empty string list",
                code="invalid_json_envelope",
            )


def _workspace_root_or_cwd() -> Path:
    try:
        return find_workspace_root()
    except Exception:
        return Path.cwd()


def _version_data(root: Path) -> dict[str, Any]:
    runtime_root = Path(__file__).resolve().parents[2]
    identity_root = runtime_root if (runtime_root / "pyproject.toml").is_file() else root
    pyproject_version = _read_pyproject_version(identity_root / "pyproject.toml")
    manifest_version = ""
    manifest_path = identity_root / "repoctl-upgrade-manifest.json"
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(manifest, dict):
                manifest_version = str(manifest.get("version") or "")
        except (OSError, json.JSONDecodeError):
            manifest_version = ""
    return {
        "version": pyproject_version or manifest_version or "unknown",
        "pyproject_version": pyproject_version,
        "manifest_version": manifest_version,
        "workspace_root": root.as_posix(),
        "manifest_path": "repoctl-upgrade-manifest.json" if manifest_path.exists() else "",
    }


def _read_pyproject_version(path: Path) -> str:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    in_project = False
    for line in lines:
        stripped = line.strip()
        if stripped == "[project]":
            in_project = True
            continue
        if in_project and stripped.startswith("[") and stripped.endswith("]"):
            return ""
        if in_project and stripped.startswith("version"):
            _key, _sep, value = stripped.partition("=")
            return value.strip().strip('"')
    return ""


def _workspace_output_path(root: Path, output: str, *, code: str) -> tuple[Path | None, Problem | None]:
    path = Path(output)
    if not path.is_absolute():
        path = root / path
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return None, Problem("error", code, "output artifact must stay inside the workspace", output)
    return path, None


def _invalidate_output_artifact(path: Path | None) -> None:
    if path is not None and (path.is_file() or path.is_symlink()):
        path.unlink()


def _problem_code(problem: Any) -> str:
    if isinstance(problem, Problem):
        return problem.code
    if isinstance(problem, dict):
        return str(problem.get("code") or "")
    return ""


def _problem_path(problem: Any) -> str:
    if isinstance(problem, Problem):
        return problem.path or ""
    if isinstance(problem, dict):
        return str(problem.get("path") or "")
    return ""


def _problem_cause_code(problem: Any) -> str:
    if isinstance(problem, Problem):
        return problem.cause_code or ""
    if isinstance(problem, dict):
        return str(problem.get("cause_code") or "")
    return ""


def _mapping_at(data: dict[str, Any] | None, *keys: str) -> dict[str, Any]:
    current: Any = data or {}
    for key in keys:
        if not isinstance(current, dict):
            return {}
        current = current.get(key)
    return current if isinstance(current, dict) else {}


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if isinstance(item, str) and item]


def _selected_repo_id(data: dict[str, Any] | None) -> str:
    payload = data or {}
    for owner in (payload.get("repository"), _mapping_at(payload, "result", "repository")):
        if isinstance(owner, dict) and owner.get("id") is not None:
            return str(owner["id"])
    return str(payload.get("repo_id") or "")


def _recovery_action(kind: NextActionKind, *, repo_id: str, source: str) -> dict[str, Any] | None:
    if kind is NextActionKind.COMPLETION_CATALOGUE_REBUILD:
        selector = f" --repo-id {repo_id}" if repo_id else " --workspace"
        return {
            "label": "Rebuild completion history from validated cold receipts",
            "command": f"{repoctl_command_prefix()} history rebuild{selector} --json",
            "kind": kind,
            "source": source,
        }
    if not repo_id:
        return None
    label, leaf = {
        NextActionKind.KNOWLEDGE_REBUILD: ("Rebuild the derived Knowledge projection from saved records", "knowledge rebuild"),
        NextActionKind.GRAPH_BUILD: ("Build the materialized Graph and evidence index", "graph build"),
        NextActionKind.GRAPH_REBUILD: ("Rebuild the materialized Graph and evidence index", "graph build"),
        NextActionKind.GRAPH_REFRESH: ("Refresh the materialized Graph and evidence index", "graph build"),
    }[kind]
    rebuild = " --rebuild" if kind is NextActionKind.GRAPH_REBUILD else ""
    return {
        "label": label,
        "command": f"{repoctl_command_prefix()} {leaf} --repo-id {repo_id}{rebuild} --json",
        "kind": kind,
        "source": source,
    }


def _next_actions_for_problems(problems: list[Any], *, data: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    actions: list[dict[str, Any]] = []
    seen: set[str] = set()
    context_resume_requested = False

    def add(action: dict[str, Any] | None) -> None:
        if action is None:
            return
        key = str(action.get("command") or json.dumps(action, ensure_ascii=False, sort_keys=True))
        if key not in seen:
            seen.add(key)
            actions.append(action)

    graph_recoveries = {
        "graph_snapshot_missing": NextActionKind.GRAPH_BUILD,
        "graph_snapshot_stale": NextActionKind.GRAPH_REFRESH,
        "graph_materialization_incomplete": NextActionKind.GRAPH_REBUILD,
        "graph_materialization_invalid": NextActionKind.GRAPH_REBUILD,
        "graph_materialization_repository_mismatch": NextActionKind.GRAPH_REBUILD,
        "graph_materialization_schema_mismatch": NextActionKind.GRAPH_REBUILD,
        "graph_materialization_unavailable": NextActionKind.GRAPH_REBUILD,
        "evidence_index_missing": NextActionKind.GRAPH_REBUILD,
        "evidence_index_unavailable": NextActionKind.GRAPH_REBUILD,
        "evidence_index_schema_invalid": NextActionKind.GRAPH_REBUILD,
        "evidence_index_query_failed": NextActionKind.GRAPH_REBUILD,
        "evidence_index_input_mismatch": NextActionKind.GRAPH_REBUILD,
        "evidence_index_snapshot_mismatch": NextActionKind.GRAPH_REBUILD,
    }
    knowledge_codes = {
        "knowledge_projection_unavailable",
        "knowledge_projection_schema_mismatch",
        "knowledge_projection_digest_mismatch",
    }
    for problem in problems:
        code = _problem_code(problem)
        cause = _problem_cause_code(problem)
        path = _problem_path(problem)
        source = "problems_or_warnings[].code"
        catalogue_reason = code if code in COMPLETION_CATALOGUE_UNAVAILABLE_CODES else cause if cause in COMPLETION_CATALOGUE_UNAVAILABLE_CODES else ""
        if catalogue_reason:
            history = _mapping_at(data, "completion_history")
            matched_entries = False
            for key in ("catalogues", "audited_catalogues"):
                entries = history.get(key, []) if isinstance(history.get(key), list) else []
                for entry in entries:
                    if isinstance(entry, dict) and str(entry.get("problem_code") or "") == catalogue_reason:
                        matched_entries = True
                        add(
                            _recovery_action(
                                NextActionKind.COMPLETION_CATALOGUE_REBUILD,
                                repo_id=str(entry.get("repo_id") or ""),
                                source=f"data.completion_history.{key}[].problem_code",
                            )
                        )
            if not matched_entries:
                source = "problems_or_warnings[].code" if code == catalogue_reason else "problems_or_warnings[].cause_code"
                add(_recovery_action(NextActionKind.COMPLETION_CATALOGUE_REBUILD, repo_id=_selected_repo_id(data), source=source))
            context_resume_requested = True
        if code in knowledge_codes or cause in knowledge_codes:
            knowledge_source = source if code in knowledge_codes else "problems_or_warnings[].cause_code"
            add(_recovery_action(NextActionKind.KNOWLEDGE_REBUILD, repo_id=_selected_repo_id(data), source=knowledge_source))
        recovery = graph_recoveries.get(code)
        recovery_source = source
        if recovery is None:
            recovery = graph_recoveries.get(cause)
            recovery_source = "problems_or_warnings[].cause_code"
        if recovery is not None:
            add(_recovery_action(recovery, repo_id=_selected_repo_id(data), source=recovery_source))
        if code == "context_graph_seed_identity_unavailable":
            context_resume_requested = True
            result = _mapping_at(data, "result")
            repo_id = _selected_repo_id(data)
            identity_coverage = _mapping_at(result, "completeness", "graph_anchor", "identity_coverage")
            selectors = identity_coverage.get("recovery_selectors") if isinstance(identity_coverage.get("recovery_selectors"), list) else []
            for selector in selectors:
                if not isinstance(selector, dict):
                    continue
                selector_kind = str(selector.get("kind") or "")
                selector_value = str(selector.get("value") or "")
                if selector_kind == "file" and selector_value:
                    command = f"{repoctl_command_prefix()} graph query --repo-id {repo_id} --file {shlex.quote(selector_value)} --json"
                elif selector_kind == "symbol" and selector_value and str(selector.get("in_file") or ""):
                    command = (
                        f"{repoctl_command_prefix()} graph query --repo-id {repo_id} --symbol {shlex.quote(selector_value)} "
                        f"--in-file {shlex.quote(str(selector['in_file']))} --json"
                    )
                else:
                    continue
                add(
                    {
                        "label": "Continue from the unresolved typed Graph seed",
                        "command": command,
                        "source": "data.result.completeness.graph_anchor.identity_coverage.recovery_selectors",
                    }
                )
        if code == "task_not_found":
            add({"label": "List live tasks", "command": f"{repoctl_command_prefix()} task list --json"})
            add({"label": "Open Board task registry", "path": "docs/BOARD.md"})
        elif code == "repository_not_found":
            add({"label": "Inspect configured repositories", "command": f"{repoctl_command_prefix()} repo list --json"})
            add({"label": "Adopt detected product repositories", "command": f"{repoctl_command_prefix()} repo adopt --all --json"})
        elif code in {"repository_selector_required", "repository_identity_unbound"}:
            candidates = (data or {}).get("repository_candidates")
            if isinstance(candidates, list):
                for candidate in candidates:
                    if not isinstance(candidate, dict):
                        continue
                    repo_id = str(candidate.get("suggested_id") or candidate.get("id") or "")
                    candidate_path = str(candidate.get("path") or "")
                    if code == "repository_identity_unbound" and repo_id and candidate_path:
                        add({"label": f"Adopt repository {repo_id}", "command": f"{repoctl_command_prefix()} repo adopt {shlex.quote(candidate_path)} --id {shlex.quote(repo_id)} --json"})
                    elif repo_id:
                        add({"label": f"Inspect repository {repo_id}", "command": f"{repoctl_command_prefix()} repo show {shlex.quote(repo_id)} --json"})
            if not candidates:
                add({"label": "Inspect repository identities", "command": f"{repoctl_command_prefix()} repo list --json"})
        elif code in {"repo_git_unavailable", "repository_git_unavailable"}:
            repo_path = path or str(_mapping_at(data, "repository").get("path") or "repos")
            add({"label": f"Initialize {repo_path} as an independent git repository", "command": f"git init {shlex.quote(repo_path)}"})
        elif code == "stale_lock":
            add({"label": "Inspect repoctl lock before removing it", "path": _problem_path(problem) or "docs/tasks/.repoctl.lock.d"})
        elif code == "missing_repometa_policy":
            repo_id = _selected_repo_id(data)
            add({"label": "Initialize repository metadata", "command": f"{repoctl_command_prefix()} meta init --repo-id {shlex.quote(repo_id)} --json"})
        elif code == "annotation_required":
            repository = _mapping_at(data, "repository")
            repo_path = str(repository.get("path") or "").rstrip("/")
            repo_id = str(repository.get("id") or "")
            rel = path[len(repo_path) + 1 :] if repo_path and path.startswith(f"{repo_path}/") else path
            add(
                {
                    "label": "Add required metadata annotation",
                    "command": f"{repoctl_command_prefix()} meta show {shlex.quote(rel)} --repo-id {shlex.quote(repo_id)} --json",
                    "path": path,
                    "kind": NextActionKind.METADATA_INPUT,
                    "source": "problems[].path",
                }
            )
        elif code == "move_candidate":
            add({"label": "Review the reported metadata move candidate", "path": path, "kind": NextActionKind.METADATA_INPUT})
        elif code == "inline_meta_residue":
            add({"label": "Choose equivalent sparse metadata for this source file", "path": path, "kind": NextActionKind.METADATA_INPUT})
            add({"label": "Remove inline @meta/frontmatter metadata from the source file", "path": path})
        elif code in {"invalid_frontmatter", "missing_frontmatter", "invalid_status"}:
            task_id = str((data or {}).get("task_id") or "")
            add({"label": "Open and fix task frontmatter", "path": path or (f"docs/tasks/{task_id}.md" if task_id else "docs/tasks/")})
        elif code in {"invalid_task_id", "invalid_task_id_format"}:
            add({"label": "Use task id format T-YYYYMMDDHHMMSSZ", "command": f"{repoctl_command_prefix()} task list --json"})
        elif code == "invalid_area":
            add({"label": "Choose one of the area values shown by task create --help", "command": f"{repoctl_command_prefix()} task create --help"})
        elif code == "invalid_repo_ref":
            add({"label": "Inspect stable repository identities before creating the task", "command": f"{repoctl_command_prefix()} repo list --json"})
        elif code == "repo_ref_non_repo_area":
            add({"label": "Review task create repository and area inputs", "command": f"{repoctl_command_prefix()} task create --help"})
        elif code == "metadata_coverage_empty":
            add({"label": "Choose the first sparse metadata path and values", "path": "docs/workflows/repo-metadata.md", "kind": NextActionKind.METADATA_INPUT})
        elif code == "board_missing_live_task":
            add({"label": "Repair Board registry", "command": f"{repoctl_command_prefix()} check --fix-board --json"})
        elif code in {"missing_upgrade_manifest", "invalid_upgrade_source", "missing_upgrade_plan", "upgrade_plan_stale", "upgrade_plan_workspace_mismatch"}:
            add({"label": "Review or regenerate the upgrade plan from an existing release checkout", "command": f"{repoctl_command_prefix()} upgrade plan --help"})
        elif code == "upgrade_plan_has_conflicts":
            add({"label": "Inspect plan conflicts before applying", "path": path})
        elif code in {"graph_retrieval_corpus_file_missing", "graph_retrieval_corpus_file_digest_drift"}:
            add({"label": "Apply the declared benchmark corpus before running this gate", "path": "tests/fixtures/context-benchmark/corpus.json"})

    result = _mapping_at(data, "result")
    completeness = _mapping_at(result, "completeness")
    if str(_mapping_at(completeness, "graph_freshness").get("status") or "") == "stale":
        add(_recovery_action(NextActionKind.GRAPH_REFRESH, repo_id=_selected_repo_id(data), source="data.result.completeness.graph_freshness.status"))
    recovery_kinds = {
        NextActionKind.COMPLETION_CATALOGUE_REBUILD,
        NextActionKind.KNOWLEDGE_REBUILD,
        NextActionKind.GRAPH_BUILD,
        NextActionKind.GRAPH_REBUILD,
        NextActionKind.GRAPH_REFRESH,
    }
    query_data = _mapping_at(result, "query")
    query = str(query_data.get("text") or "").strip()
    repo_id = _selected_repo_id(data)
    if query and repo_id and (context_resume_requested or any(action.get("kind") in recovery_kinds for action in actions)):
        command = f"{repoctl_command_prefix()} graph search {shlex.quote(query)}"
        mode = str(query_data.get("mode") or "")
        if mode and mode != "auto":
            command += f" --mode {shlex.quote(mode.replace('_', '-'))}"
        command += f" --repo-id {shlex.quote(repo_id)}"
        if query_data.get("explain"):
            command += " --explain"
        add(
            {
                "label": "Repeat the same Graph source search after recovery",
                "command": f"{command} --json",
                "kind": NextActionKind.GRAPH_SEARCH_RESUME,
                "source": "data.result.query",
            }
        )
    return actions


def _task_next_actions(problems: list[Any], data: dict[str, Any]) -> list[dict[str, Any]]:
    task_id = str(data.get("task_id") or "")
    task = _mapping_at(data, "task")
    task_path = str(task.get("path") or "")
    generated_handoff = _mapping_at(data, "resume_guidance", "handoff").get("generated_template") is True
    repository_path = str(_mapping_at(data, "repository").get("path") or "")
    actions: list[dict[str, Any]] = []

    def add(action: dict[str, Any]) -> None:
        if action not in actions:
            actions.append(action)

    context_changes = _mapping_at(data, "resume_guidance", "handoff").get("context_doc_changes")
    if context_changes and task_id:
        add({
            "label": "Review changed Context Docs before trusting the bound Handoff",
            "command": f"{repoctl_command_prefix()} task show {task_id} --section 'Context Docs' --json",
            "kind": "context_doc_review",
            "source": "data.resume_guidance.handoff.context_doc_changes",
        })

    for problem in problems:
        code = _problem_code(problem)
        path = _problem_path(problem) or task_path
        inputs = _mapping_at(data, "action_inputs")
        if code in {"missing_discovery_evidence", "placeholder_discovery"}:
            add({"label": "Record the task's Chosen scope", "path": path, "kind": NextActionKind.DISCOVERY_INPUT})
        elif code in {"actual_changes_outside_chosen", "task_chosen_scope_drift"}:
            if _string_list(inputs.get("unchosen_actual_paths")):
                add({"label": "Review repository changes outside the active Chosen scope", "kind": NextActionKind.TASK_SCOPE_REVIEW, "source": "data.action_inputs.unchosen_actual_paths", "choices": [TaskScopeResolution.ADD_TO_CHOSEN, TaskScopeResolution.REVERT_CHANGE, TaskScopeResolution.MOVE_TO_FOLLOW_UP], "target_ref": "data.action_inputs.unchosen_actual_paths"})
            add({"label": "Inspect task repo changes", "command": f"{repoctl_command_prefix()} task show {task_id} --summary --json"})
        elif code == "baseline_conflict":
            if _string_list(inputs.get("baseline_conflicts")):
                add({"label": "Preview baseline ownership resolutions", "kind": NextActionKind.BASELINE_OWNERSHIP_RESOLUTION, "source": "data.action_inputs.baseline_conflicts", "choices": list(BaselineOwnership), "target_ref": "data.action_inputs.baseline_conflicts"})
            add({"label": "Inspect task repo changes", "command": f"{repoctl_command_prefix()} task show {task_id} --summary --json"})
        elif code == "workspace_baseline_conflict":
            if _string_list(inputs.get("baseline_conflicts")):
                add({"label": "Restore task-start product state or move ownership to a repo-scoped child task", "kind": NextActionKind.TASK_SCOPE_REVIEW, "source": "data.action_inputs.baseline_conflicts", "choices": [WorkspaceBaselineResolution.RESTORE_TASK_START, WorkspaceBaselineResolution.MOVE_TO_REPO_CHILD], "target_ref": "data.action_inputs.baseline_conflicts"})
            add({"label": "Inspect workspace task repository state", "command": f"{repoctl_command_prefix()} task show {task_id} --summary --json"})
        elif code == "repo_history_rewritten":
            repo_path = repository_path or (path if path == "repos" or path.startswith("repos/") else "repos")
            add({"label": "Inspect repository history before creating a fresh task baseline", "command": f"git -C {shlex.quote(repo_path)} log --oneline --decorate -20"})
        elif code in {"task_handoff_unbound", "task_handoff_stale", "task_resume_binding_invalid"}:
            if not generated_handoff:
                add({"label": "Bind the reviewed Handoff to the current task and repository inputs", "command": f"{repoctl_command_prefix()} task handoff bind {task_id} --json", "kind": NextActionKind.TASK_HANDOFF_BIND, "source": "data.resume_guidance.handoff.status"})
        elif code == "task_handoff_generated_template":
            add({"label": "Replace the generated Handoff with task-specific restart instructions", "path": path})
        elif code == "repo_head_changed_since_start":
            add({"label": "Preflight committed range", "command": f"{repoctl_command_prefix()} task doctor {task_id} --use-committed-diff --json"})
            add({"label": "Finish using recorded start-to-HEAD diff", "command": f"{repoctl_command_prefix()} task finish {task_id} --use-committed-diff --json"})
        elif code == "repo_changes_on_cancel":
            repo_path = repository_path or "repos"
            add({"label": f"Revert or finish {repo_path} changes before canceling", "command": f"git -C {shlex.quote(repo_path)} status --short"})
        elif code == "task_resume_observation_unavailable":
            add({"label": "Inspect current task and repository state", "command": f"{repoctl_command_prefix()} task show {task_id} --summary --json"})
        elif code == "task_already_blocked":
            add({"label": "Inspect the existing blocker before resuming or canceling", "command": f"{repoctl_command_prefix()} task show {task_id} --summary --json"})
        elif code == "task_not_live":
            add({"label": "Inspect the terminal or archived task", "command": f"{repoctl_command_prefix()} task show {task_id} --summary --json"})
    return actions

def _repoctl_release_field_gates(root: Path, *, repo_id: str = "main") -> list[dict[str, Any]]:
    gates: list[dict[str, Any]] = []

    def add(name: str, label: str, *, command: str, requires: list[str] | None = None) -> None:
        gates.append(
            {
                "name": name,
                "label": label,
                "command": command,
                "mutates_workspace": False,
                "requires": requires or [],
            }
        )

    add("workspace_check", "Check workspace lifecycle", command=f"{repoctl_command_prefix()} check --json")
    add("repository_check", "Check repository registry", command=f"{repoctl_command_prefix()} repo check --json")
    add(
        "knowledge_records_check",
        "Check Knowledge",
        command=f"{repoctl_command_prefix()} knowledge check --repo-id {repo_id} --json",
    )
    if _fixture_has_repository(root / "tests/fixtures/context-benchmark", repo_id):
        add(
            "graph_search_retrieval_fixture",
            "Materialize Graph search retrieval benchmark corpus",
            command=f"{repoctl_command_prefix()} field-gate run repoctl-release --repo-id {repo_id} --json",
            requires=["tests/fixtures/context-benchmark/corpus.json"],
        )
        add(
            "graph_search_retrieval",
            "Run Graph search retrieval benchmark gate",
            command=f"{repoctl_command_prefix()} field-gate run repoctl-release --repo-id {repo_id} --json",
            requires=["tests/fixtures/context-benchmark/questions.jsonl", "tests/fixtures/context-benchmark/expected-sources.json"],
        )
    if _has_configured_repositories(root, {"web", "api"}) and (root / "tests/fixtures/context-benchmark-multirepo/corpus.json").exists():
        add(
            "graph_search_multirepo_fixture",
            "Materialize multi-repo Graph search retrieval benchmark corpus",
            command=f"{repoctl_command_prefix()} field-gate run repoctl-release --repo-id {repo_id} --json",
            requires=["tests/fixtures/context-benchmark-multirepo/corpus.json"],
        )
        add(
            "graph_search_multirepo_isolation",
            "Run multi-repo isolation benchmark gate",
            command=f"{repoctl_command_prefix()} field-gate run repoctl-release --repo-id {repo_id} --json",
            requires=["tests/fixtures/context-benchmark-multirepo/questions.jsonl", "tests/fixtures/context-benchmark-multirepo/expected-sources.json"],
        )
    return gates


def _has_configured_repositories(root: Path, repo_ids: set[str]) -> bool:
    try:
        layout = repo_layout(root)
    except (OSError, RepoctlError):
        return False
    if not layout.registry_ready:
        return False
    configured = {target.id for target in layout.targets}
    return repo_ids.issubset(configured)


def _fixture_has_repository(fixture: Path, repo_id: str) -> bool:
    corpus_path = fixture / "corpus.json"
    if not corpus_path.is_file():
        return False
    try:
        payload = json.loads(corpus_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return False
    repositories = payload.get("repositories") if isinstance(payload, dict) else None
    return isinstance(repositories, dict) and repo_id in repositories


def _problem_dicts(problems: list[Problem]) -> list[dict[str, str]]:
    return [problem.to_dict() for problem in problems]


def _dedupe_problems(problems: list[Problem]) -> list[Problem]:
    unique = {
        (problem.severity, problem.code, problem.path or "", problem.cause_code or ""): problem
        for problem in problems
    }
    return [unique[key] for key in sorted(unique)]


def _problem_code_counts(problems: list[Problem]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for problem in problems:
        counts[problem.code] = counts.get(problem.code, 0) + 1
    return dict(sorted(counts.items()))


def _item_code_counts(items: Any) -> dict[str, int]:
    counts: dict[str, int] = {}
    if not isinstance(items, list):
        return counts
    for item in items:
        code = _problem_code(item)
        if code:
            counts[code] = counts.get(code, 0) + 1
    return dict(sorted(counts.items()))


def _problems_from_dicts(items: list[dict[str, str]]) -> list[Problem]:
    return [
        Problem(
            str(item.get("severity") or "error"),
            str(item.get("code") or "repoctl_error"),
            str(item.get("message") or ""),
            str(item.get("path")) if item.get("path") is not None else None,
        )
        for item in items
    ]


def _file_digest(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _cleanup_entry(root: Path, path: Path, *, stop_at: Path) -> dict[str, str] | None:
    if not path.is_file():
        return None
    try:
        root_resolved = root.resolve()
        path.resolve().relative_to(root_resolved)
        stop_at.resolve().relative_to(root_resolved)
        rel = path.relative_to(root).as_posix()
        stop_rel = stop_at.relative_to(root).as_posix()
    except ValueError:
        return None
    return {
        "kind": "created_file",
        "path": rel,
        "content_sha256": _file_digest(path),
        "stop_at": stop_rel,
    }


def _context_materialize_cleanup_entries(root: Path, data: dict[str, Any]) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    repositories = data.get("repositories") if isinstance(data.get("repositories"), dict) else {}
    for repo_id, result in sorted(repositories.items()):
        if not isinstance(result, dict):
            continue
        try:
            target = require_repo_target(root, repo_id=str(repo_id))
        except RepoctlError:
            continue
        created = result.get("created") if isinstance(result.get("created"), list) else []
        for rel in created:
            if not isinstance(rel, str) or not rel:
                continue
            entry = _cleanup_entry(root, target.root_path / rel, stop_at=target.root_path)
            if entry is not None:
                entries.append(entry)
    return entries



def _temporary_benchmark_metadata(root: Path, *, repo_id: str, enabled: bool) -> tuple[dict[str, Any], list[dict[str, str]]]:
    if not enabled:
        return {}, []
    target = require_repo_target(root, repo_id=repo_id)
    metadata_root = target.root_path / ".repometa"
    if metadata_root.exists() or any(path.name != ".git" for path in target.root_path.iterdir()):
        return {}, []

    data = init_store(root, target=target)
    entries: list[dict[str, str]] = []
    for rel in data.get("created", []):
        if not isinstance(rel, str) or not rel:
            continue
        entry = _cleanup_entry(root, root / rel, stop_at=target.root_path)
        if entry is not None:
            entries.append(entry)
    return data, entries


def _cleanup_materialized_entries(root: Path, entries: list[dict[str, str]]) -> tuple[dict[str, Any], list[Problem]]:
    removed: list[str] = []
    problems: list[Problem] = []
    for entry in entries:
        rel = str(entry.get("path") or "")
        expected_digest = str(entry.get("content_sha256") or "")
        stop_rel = str(entry.get("stop_at") or "")
        path = root / rel
        stop_at = root / stop_rel
        if not rel or not expected_digest or not stop_rel:
            problems.append(Problem("error", "field_gate_materialized_entry_invalid", "field gate materialized entry is invalid", rel))
            continue
        if not path.is_file():
            continue
        if _file_digest(path) != expected_digest:
            problems.append(Problem("error", "field_gate_materialized_file_changed", "field gate materialized file changed before automatic removal", rel))
            continue
        path.unlink()
        removed.append(rel)
        _remove_empty_parents(path.parent, stop_at=stop_at, root=root)
    return {
        "materialized_count": len(entries),
        "removed_count": len(removed),
        "removed": removed,
    }, problems


def _repoctl_release_gate_result(
    *,
    name: str,
    command: str,
    mutates_workspace: bool,
    data: dict[str, Any],
    problems: list[Problem],
    warnings: list[dict[str, str]] | None = None,
    summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "name": name,
        "command": command,
        "ok": not _has_errors(problems),
        "mutates_workspace": mutates_workspace,
        "summary": summary or {},
        "data_digest": digest_data(data) if data else "",
        "problems": _problem_dicts(problems),
        "warnings": warnings or [],
    }


def _is_json_scalar(value: Any) -> bool:
    return value is None or isinstance(value, (str, int, float, bool))


def _compact_field_gate_summary(summary: Any) -> dict[str, Any]:
    if not isinstance(summary, dict):
        return {}
    compact: dict[str, Any] = {}
    for key, value in summary.items():
        if _is_json_scalar(value):
            compact[str(key)] = value
        elif isinstance(value, dict) and all(_is_json_scalar(child) for child in value.values()):
            compact[str(key)] = value
    return compact


_KNOWLEDGE_RECORDS_BENCHMARK_SUMMARY_FIELDS = {
    "knowledge_expected_questions",
    "knowledge_result_questions",
    "knowledge_score_breakdown_integrity",
    "knowledge_source_ref_integrity",
    "knowledge_source_status_current",
    "knowledge_stale_record_excluded",
    "knowledge_superseded_record_excluded",
    "mean_knowledge_recall_at_5",
}


def _context_retrieval_field_gate_summary(summary: Any) -> dict[str, Any]:
    if not isinstance(summary, dict):
        return {}
    projected = {
        str(key): value
        for key, value in summary.items()
        if key not in _KNOWLEDGE_RECORDS_BENCHMARK_SUMMARY_FIELDS and key != "by_category"
    }
    categories = summary.get("by_category") if isinstance(summary.get("by_category"), dict) else {}
    if categories:
        projected["by_category"] = {
            str(category): {
                str(key): value
                for key, value in values.items()
                if key not in _KNOWLEDGE_RECORDS_BENCHMARK_SUMMARY_FIELDS
            }
            for category, values in categories.items()
            if isinstance(values, dict)
        }
    return projected


def _compact_repoctl_release_data(data: dict[str, Any]) -> dict[str, Any]:
    compact = {
        key: data[key]
        for key in (
            "schema",
            "schema_version",
            "repo_id",
            "scope",
            "applicability",
            "product_readiness",
            "gate_count",
            "passed_count",
            "failed_count",
            "run_digest",
            "artifact",
        )
        if key in data
    }
    compact_gates: list[dict[str, Any]] = []
    for gate in data.get("gates", []):
        if not isinstance(gate, dict):
            continue
        problems = gate.get("problems") if isinstance(gate.get("problems"), list) else []
        warnings = gate.get("warnings") if isinstance(gate.get("warnings"), list) else []
        summary = gate.get("summary") if isinstance(gate.get("summary"), dict) else {}
        compact_summary = _compact_field_gate_summary(summary)
        compact_gates.append(
            {
                "name": str(gate.get("name") or ""),
                "ok": bool(gate.get("ok")),
                "mutates_workspace": bool(gate.get("mutates_workspace")),
                "summary": compact_summary,
                "problem_count": len(problems),
                "warning_count": len(warnings),
                "problem_codes": _item_code_counts(problems),
                "warning_codes": _item_code_counts(warnings),
                "details_omitted": compact_summary != summary
                or any(key in gate for key in ("command", "data_digest")),
            }
        )
    compact["gates"] = compact_gates
    return compact


def _isolated_benchmark_workspace(root: Path) -> tuple[tempfile.TemporaryDirectory[str], Path]:
    temporary = tempfile.TemporaryDirectory(prefix="repoctl-field-gate-")
    isolated = Path(temporary.name) / "workspace"
    shutil.copytree(
        root,
        isolated,
        symlinks=True,
        ignore=shutil.ignore_patterns(".git", "repos", ".repoctl-state", ".venv", "__pycache__", "generated"),
    )
    for rel in ("docs/tasks", "docs/archive/tasks", "docs/knowledge/records", "docs/knowledge/events", "docs/knowledge/generated"):
        path = isolated / rel
        if path.exists():
            shutil.rmtree(path)
        path.mkdir(parents=True, exist_ok=True)
    source_targets = {target.id: target for target in repo_layout(root).targets}
    benchmark_repos = (
        [isolated / target.display_path for target in source_targets.values()]
        if source_targets
        else [isolated / "repos"]
    )
    for repo in benchmark_repos:
        repo.mkdir(parents=True, exist_ok=True)
        result = subprocess.run(["git", "init", "-q"], cwd=repo, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
        if result.returncode != 0:
            temporary.cleanup()
            raise RepoctlError(
                f"cannot initialize isolated benchmark repository: {result.stderr.strip()}",
                code="field_gate_benchmark_workspace_unavailable",
                path=repo.relative_to(isolated).as_posix(),
            )
    for target in repo_layout(isolated).targets:
        repo = isolated / target.display_path
        repo.mkdir(parents=True, exist_ok=True)
        if not (repo / ".git").is_dir():
            result = subprocess.run(["git", "init", "-q"], cwd=repo, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
            if result.returncode != 0:
                temporary.cleanup()
                raise RepoctlError(
                    f"cannot initialize isolated benchmark repository: {result.stderr.strip()}",
                    code="field_gate_benchmark_workspace_unavailable",
                    path=target.display_path,
                )
        source_target = source_targets.get(target.id)
        source_metadata = source_target.root_path / ".repometa" if source_target is not None else None
        if source_metadata is not None and (source_metadata / "policy.json").is_file():
            shutil.copytree(source_metadata, repo / ".repometa", dirs_exist_ok=True)
        _projection, projection_problems = initialize_empty_knowledge_projection(
            isolated,
            repo_id=target.id,
        )
        if projection_problems:
            temporary.cleanup()
            raise RepoctlError(
                "cannot initialize isolated benchmark knowledge projection",
                code="field_gate_benchmark_workspace_unavailable",
                path=target.id,
            )
    return temporary, isolated


def _run_repoctl_release_field_gates(root: Path, *, repo_id: str) -> dict[str, Any]:
    gates: list[dict[str, Any]] = []
    release_gate_specs = {
        gate["name"]: gate
        for gate in _repoctl_release_field_gates(root, repo_id=repo_id)
    }

    def gate_identity(name: str) -> dict[str, Any]:
        spec = release_gate_specs[name]
        return {
            "name": name,
            "command": spec["command"],
            "mutates_workspace": spec["mutates_workspace"],
        }

    check_payload, check_problems, _live_paths = _check_payload(root)
    gates.append(
        _repoctl_release_gate_result(
            **gate_identity("workspace_check"),
            data=check_payload,
            problems=check_problems,
            warnings=check_payload.get("warnings", []) if isinstance(check_payload.get("warnings"), list) else [],
            summary={"board_stale": bool(check_payload.get("data", {}).get("board", {}).get("stale")) if isinstance(check_payload.get("data"), dict) else False},
        )
    )
    if _has_errors(check_problems):
        return _repoctl_release_payload(repo_id=repo_id, gates=gates)

    try:
        layout = repo_layout(root)
        repo_problems = _problems_from_dicts(repo_check_problems(root, layout))
        repo_data = layout.to_dict()
    except RepoctlError as exc:
        repo_problems = [Problem("error", exc.code, str(exc), exc.path)]
        repo_data = {}
    gates.append(
        _repoctl_release_gate_result(
            **gate_identity("repository_check"),
            data=repo_data,
            problems=repo_problems,
            summary={
                "registry_ready": bool(repo_data.get("registry_ready")) if repo_data else False,
                "target_count": len(repo_data.get("targets", [])) if isinstance(repo_data.get("targets"), list) else 0,
                "candidate_count": len(repo_data.get("candidates", [])) if isinstance(repo_data.get("candidates"), list) else 0,
            },
        )
    )
    if _has_errors(repo_problems):
        return _repoctl_release_payload(repo_id=repo_id, gates=gates)

    knowledge_data, knowledge_problems = check_knowledge_records(root, repo_id=repo_id)
    gates.append(
        _repoctl_release_gate_result(
            **gate_identity("knowledge_records_check"),
            data=knowledge_data,
            problems=knowledge_problems,
            summary={
                "record_count": int(knowledge_data.get("record_count") or 0),
                "migration_required_count": int(knowledge_data.get("legacy_record_count") or 0),
                "record_error_count": len([problem for problem in knowledge_problems if problem.severity == "error"]),
                "record_problem_codes": _problem_code_counts([problem for problem in knowledge_problems if problem.severity == "error"]),
            },
        )
    )

    benchmark_temporary, benchmark_root = _isolated_benchmark_workspace(root)
    context_fixture = benchmark_root / "tests/fixtures/context-benchmark"
    context_enabled = "graph_search_retrieval" in release_gate_specs
    benchmark_metadata, benchmark_metadata_entries = _temporary_benchmark_metadata(
        benchmark_root,
        repo_id=repo_id,
        enabled=context_enabled,
    )
    benchmark_metadata_cleanup: dict[str, Any] = {}
    benchmark_metadata_cleanup_problems: list[Problem] = []

    def cleanup_benchmark_metadata() -> None:
        nonlocal benchmark_metadata_cleanup, benchmark_metadata_cleanup_problems, benchmark_metadata_entries
        if not benchmark_metadata_entries:
            return
        benchmark_metadata_cleanup, benchmark_metadata_cleanup_problems = _cleanup_materialized_entries(benchmark_root, benchmark_metadata_entries)
        benchmark_metadata_entries = []

    if context_enabled:
        try:
            context_materialize, context_materialize_problems = materialize_context_benchmark_corpus(benchmark_root, fixture=context_fixture, repo_id=repo_id, force=False)
            context_cleanup_entries = _context_materialize_cleanup_entries(benchmark_root, context_materialize)
            context_cleanup: dict[str, Any] = {}
            context_benchmark: dict[str, Any] = {}
            context_benchmark_problems: list[Problem] = []
            try:
                if not _has_errors(context_materialize_problems):
                    context_benchmark, context_benchmark_problems = run_context_benchmark(
                        benchmark_root,
                        fixture=context_fixture,
                        repo_id=repo_id,
                        min_recall_at_5=0.85,
                        min_precision_at_5=0.50,
                        min_visible_recall=0.90,
                        min_category_graph_edge_recall={
                            "anchor-coherence": 1.0,
                            "multi-owner-impact": 1.0,
                        },
                        min_category_visible_recall={
                            "authority": 1.0,
                            "contract": 1.0,
                            "anchor-coherence": 1.0,
                            "area-isolation": 1.0,
                            "integrated-owner-test": 1.0,
                            "multi-owner-impact": 1.0,
                            "typed-consumer-closure": 1.0,
                            "typed-structured-dependency-closure": 1.0,
                        },
                        require_source_integrity=True,
                        require_fixture_corpus=True,
                        require_no_forbidden=True,
                        max_output_estimated_tokens=3000,
                    )
            finally:
                context_cleanup, context_cleanup_problems = _cleanup_materialized_entries(benchmark_root, context_cleanup_entries)
                context_materialize_problems.extend(context_cleanup_problems)
            gates.append(
                _repoctl_release_gate_result(
                    **gate_identity("graph_search_retrieval_fixture"),
                    data=context_materialize,
                    problems=context_materialize_problems,
                    warnings=[{"code": "graph_search_retrieval_isolated_workspace", "message": "benchmark corpus was materialized only inside an isolated temporary workspace"}],
                    summary={**(context_materialize.get("totals", {}) if context_materialize else {}), "auto_cleanup": context_cleanup},
                )
            )
            if not _has_errors(context_materialize_problems):
                gates.append(
                    _repoctl_release_gate_result(
                        **gate_identity("graph_search_retrieval"),
                        data=context_benchmark,
                        problems=context_benchmark_problems,
                        warnings=[{"code": "graph_search_retrieval_only", "message": "Graph search retrieval benchmark measures retrieval quality only; it does not validate generated answers"}],
                        summary={
                            "question_count": context_benchmark.get("question_count", 0),
                            **_context_retrieval_field_gate_summary(context_benchmark.get("summary")),
                        },
                    )
                )
        except BaseException:
            cleanup_benchmark_metadata()
            raise

    cleanup_benchmark_metadata()

    if benchmark_metadata:
        materialize_gate = next(
            (gate for gate in gates if gate.get("name") in {"graph_search_retrieval_fixture"}),
            None,
        )
        if materialize_gate is not None:
            summary = materialize_gate.get("summary") if isinstance(materialize_gate.get("summary"), dict) else {}
            summary["temporary_repometa"] = {
                "created_count": int(benchmark_metadata.get("created_count") or 0),
                "auto_cleanup": benchmark_metadata_cleanup,
            }
            materialize_gate["summary"] = summary
            if benchmark_metadata_cleanup_problems:
                materialize_gate["problems"].extend(_problem_dicts(benchmark_metadata_cleanup_problems))
                materialize_gate["ok"] = False

    multi_fixture = benchmark_root / "tests/fixtures/context-benchmark-multirepo"
    if "graph_search_multirepo_isolation" in release_gate_specs:
        multi_materialize, multi_materialize_problems = materialize_context_benchmark_corpus(benchmark_root, fixture=multi_fixture, repo_id="", force=False)
        multi_cleanup_entries = _context_materialize_cleanup_entries(benchmark_root, multi_materialize)
        multi_cleanup: dict[str, Any] = {}
        multi_benchmark: dict[str, Any] = {}
        multi_benchmark_problems: list[Problem] = []
        try:
            if not _has_errors(multi_materialize_problems):
                multi_benchmark, multi_benchmark_problems = run_context_benchmark(
                    benchmark_root,
                    fixture=multi_fixture,
                    min_category_visible_recall={"multi-repo-isolation": 1.0},
                    require_fixture_corpus=True,
                    require_no_cross_repo=True,
                    require_no_forbidden=True,
                )
        finally:
            multi_cleanup, multi_cleanup_problems = _cleanup_materialized_entries(benchmark_root, multi_cleanup_entries)
            multi_materialize_problems.extend(multi_cleanup_problems)
        gates.append(
            _repoctl_release_gate_result(
                **gate_identity("graph_search_multirepo_fixture"),
                data=multi_materialize,
                problems=multi_materialize_problems,
                warnings=[{"code": "graph_search_retrieval_isolated_workspace", "message": "benchmark corpus was materialized only inside an isolated temporary workspace"}],
                summary={**(multi_materialize.get("totals", {}) if multi_materialize else {}), "auto_cleanup": multi_cleanup},
            )
        )
        if not _has_errors(multi_materialize_problems):
            gates.append(
                _repoctl_release_gate_result(
                    **gate_identity("graph_search_multirepo_isolation"),
                    data=multi_benchmark,
                    problems=multi_benchmark_problems,
                    warnings=[{"code": "graph_search_retrieval_only", "message": "Graph search retrieval benchmark measures retrieval quality only; it does not validate generated answers"}],
                    summary={
                        "question_count": multi_benchmark.get("question_count", 0),
                        **_context_retrieval_field_gate_summary(multi_benchmark.get("summary")),
                    },
                )
            )

    benchmark_temporary.cleanup()

    return _repoctl_release_payload(repo_id=repo_id, gates=gates)


def _repoctl_release_payload(*, repo_id: str, gates: list[dict[str, Any]]) -> dict[str, Any]:
    error_count = sum(1 for gate in gates if not gate.get("ok"))
    data = {
        "schema": "repoctl.field_gate.repoctl_release",
        "schema_version": 1,
        "repo_id": repo_id,
        "scope": ResultScope.WORKSPACE_CONTROL_PLANE,
        "applicability": "repoctl_release",
        "product_readiness": ProductReadiness.NOT_EVALUATED,
        "gate_count": len(gates),
        "passed_count": len(gates) - error_count,
        "failed_count": error_count,
        "gates": gates,
    }
    data["run_digest"] = digest_data(data)
    return data


def _read_field_gate_artifact(path: Path, problems: list[Problem], *, label: str, allow_failed: bool = False) -> dict[str, Any]:
    if not path.is_file():
        problems.append(Problem("error", "field_gate_artifact_missing", f"{label} field gate artifact is missing", path.as_posix()))
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        problems.append(Problem("error", "field_gate_artifact_invalid_json", f"{label} field gate artifact is not valid JSON", path.as_posix()))
        return {}
    if not isinstance(payload, dict):
        problems.append(Problem("error", "field_gate_artifact_invalid", f"{label} field gate artifact must be an object", path.as_posix()))
        return {}
    if str(payload.get("command") or "") == "field-gate.run" and payload.get("ok") is False and not allow_failed:
        problems.append(Problem("error", "field_gate_artifact_failed", f"{label} field gate artifact was produced by a failed command", path.as_posix()))
        return {}
    data = payload.get("data") if str(payload.get("command") or "") == "field-gate.run" else payload
    if not isinstance(data, dict):
        problems.append(Problem("error", "field_gate_artifact_missing_data", f"{label} field gate artifact is missing data", path.as_posix()))
        return {}
    if str(data.get("schema") or "") != "repoctl.field_gate.repoctl_release":
        problems.append(Problem("error", "field_gate_artifact_wrong_schema", f"{label} artifact is not a repoctl-release field gate run", path.as_posix()))
        return {}
    gates = data.get("gates")
    if not isinstance(gates, list) or not all(isinstance(gate, dict) for gate in gates):
        problems.append(Problem("error", "field_gate_artifact_invalid_data", f"{label} field gate artifact is missing gates", path.as_posix()))
        return {}
    expected_digest = str(data.get("run_digest") or "")
    actual_digest = digest_data({key: value for key, value in data.items() if key not in {"run_digest", "artifact"}})
    if expected_digest != actual_digest:
        problems.append(Problem("error", "field_gate_artifact_digest_mismatch", f"{label} field gate artifact digest does not match its content", path.as_posix()))
        return {}
    return data


def _compare_field_gate_runs(
    *,
    baseline_path: Path,
    candidate_path: Path,
    max_failed_count_increase: int | None = None,
    require_same_gates: bool = False,
    require_no_gate_regressions: bool = False,
) -> tuple[dict[str, Any], list[Problem]]:
    problems: list[Problem] = []
    baseline = _read_field_gate_artifact(baseline_path, problems, label="baseline", allow_failed=True)
    candidate = _read_field_gate_artifact(candidate_path, problems, label="candidate", allow_failed=True)
    if not baseline or not candidate:
        return {}, problems
    baseline_gates = _field_gates_by_name(baseline)
    candidate_gates = _field_gates_by_name(candidate)
    missing_gates = sorted(set(baseline_gates) - set(candidate_gates))
    new_gates = sorted(set(candidate_gates) - set(baseline_gates))
    gate_deltas = []
    for name in sorted(set(baseline_gates) | set(candidate_gates)):
        baseline_gate = baseline_gates.get(name, {})
        candidate_gate = candidate_gates.get(name, {})
        baseline_ok = bool(baseline_gate.get("ok")) if baseline_gate else None
        candidate_ok = bool(candidate_gate.get("ok")) if candidate_gate else None
        gate_deltas.append(
            {
                "name": name,
                "present_in_baseline": bool(baseline_gate),
                "present_in_candidate": bool(candidate_gate),
                "ok": {"baseline": baseline_ok, "candidate": candidate_ok, "regressed": baseline_ok is True and candidate_ok is False},
                "summary_deltas": _summary_deltas(
                    baseline_gate.get("summary", {}) if isinstance(baseline_gate.get("summary"), dict) else {},
                    candidate_gate.get("summary", {}) if isinstance(candidate_gate.get("summary"), dict) else {},
                ),
                "problem_count": {
                    "baseline": len(baseline_gate.get("problems", [])) if isinstance(baseline_gate.get("problems"), list) else 0,
                    "candidate": len(candidate_gate.get("problems", [])) if isinstance(candidate_gate.get("problems"), list) else 0,
                },
            }
        )
    failed_delta = int(candidate.get("failed_count") or 0) - int(baseline.get("failed_count") or 0)
    if max_failed_count_increase is not None and failed_delta > max_failed_count_increase:
        problems.append(Problem("error", "field_gate_failed_count_regressed", "candidate field gate failed_count increased more than allowed"))
    if require_same_gates and (missing_gates or new_gates):
        problems.append(Problem("error", "field_gate_gate_set_changed", "candidate field gate set differs from baseline"))
    if require_no_gate_regressions:
        for delta in gate_deltas:
            if delta["ok"]["regressed"]:
                problems.append(Problem("error", "field_gate_gate_regressed", f"field gate regressed from ok to failed: {delta['name']}"))
    data = {
        "schema": "repoctl.field_gate.compare",
        "schema_version": 1,
        "baseline": _field_gate_identity(baseline_path, baseline),
        "candidate": _field_gate_identity(candidate_path, candidate),
        "failed_count_delta": {"baseline": int(baseline.get("failed_count") or 0), "candidate": int(candidate.get("failed_count") or 0), "delta": failed_delta},
        "missing_gates": missing_gates,
        "new_gates": new_gates,
        "gate_deltas": gate_deltas,
        "gates": {
            "max_failed_count_increase": max_failed_count_increase,
            "require_same_gates": require_same_gates,
            "require_no_gate_regressions": require_no_gate_regressions,
        },
    }
    data["compare_digest"] = digest_data(data)
    return data, problems


def _remove_empty_parents(path: Path, *, stop_at: Path, root: Path) -> None:
    try:
        stop = stop_at.resolve()
        current = path.resolve()
        root_resolved = root.resolve()
        current.relative_to(root_resolved)
        stop.relative_to(root_resolved)
    except ValueError:
        return
    while current != stop and current != root_resolved:
        try:
            current.rmdir()
        except OSError:
            return
        current = current.parent


def _field_gates_by_name(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    gates: dict[str, dict[str, Any]] = {}
    for gate in data.get("gates", []):
        if not isinstance(gate, dict):
            continue
        name = str(gate.get("name") or "")
        if name:
            gates[name] = gate
    return gates


def _field_gate_identity(path: Path, data: dict[str, Any]) -> dict[str, Any]:
    return {
        "path": path.as_posix(),
        "run_digest": str(data.get("run_digest") or ""),
        "repo_id": str(data.get("repo_id") or ""),
        "gate_count": int(data.get("gate_count") or 0),
        "failed_count": int(data.get("failed_count") or 0),
    }


def _summary_deltas(baseline: dict[str, Any], candidate: dict[str, Any]) -> dict[str, dict[str, float]]:
    baseline_values = _flatten_numeric_summary(baseline)
    candidate_values = _flatten_numeric_summary(candidate)
    deltas: dict[str, dict[str, float]] = {}
    for key in sorted(set(baseline_values) | set(candidate_values)):
        baseline_value = baseline_values.get(key)
        candidate_value = candidate_values.get(key)
        if baseline_value is None or candidate_value is None:
            continue
        deltas[key] = {
            "baseline": round(baseline_value, 6),
            "candidate": round(candidate_value, 6),
            "delta": round(candidate_value - baseline_value, 6),
        }
    return deltas


def _flatten_numeric_summary(value: Any, *, prefix: str = "") -> dict[str, float]:
    results: dict[str, float] = {}
    if isinstance(value, dict):
        for key, child in value.items():
            child_prefix = f"{prefix}.{key}" if prefix else str(key)
            results.update(_flatten_numeric_summary(child, prefix=child_prefix))
    elif isinstance(value, bool):
        results[prefix] = 1.0 if value else 0.0
    elif isinstance(value, (int, float)):
        results[prefix] = float(value)
    return results


def _repo_scoped_frontmatter(task: Any) -> bool:
    area = str(task.frontmatter.get("area") or "")
    return bool(str(task.frontmatter.get("repo_id") or "").strip()) or area in REPO_REQUIRED_AREAS


def _discovery_guidance_actions(task_path: str) -> list[dict[str, Any]]:
    return [
        {
            "label": "Choose the canonical product paths in scope",
            "kind": NextActionKind.DISCOVERY_INPUT,
            "source": f"{task_path}#Discovery",
            "path": task_path,
        },
    ]


def _with_task_safety_prerequisite(
    actions: list[dict[str, str]],
    prerequisite: dict[str, str],
) -> list[dict[str, str]]:
    """Keep the proposed action visible; the envelope determines priority."""

    return [*actions, prerequisite]


def _has_errors(problems: list[Problem]) -> bool:
    return any(problem.severity == "error" for problem in problems)


def _warnings(problems: list[Problem]) -> list[dict[str, str]]:
    return [problem.to_dict() for problem in problems if problem.severity == "warning"]


def _task_health(
    root: Path,
    task: Any,
    *,
    delta: dict[str, Any] | None = None,
    observation_error: RepoctlError | None = None,
) -> TaskHealth:
    """Evaluate whether a live task can safely continue on current evidence."""
    if task.archived or task.status not in {"todo", "doing", "blocked"}:
        return TaskHealth("historical", ())
    state_path = root / "docs/tasks/.repoctl-state" / f"{task.id}.json"
    if not state_path.is_file() and delta is None and observation_error is None:
        return TaskHealth("healthy", ())
    problems: list[Problem] = []
    if observation_error is not None:
        problems.append(
            Problem(
                "error",
                observation_error.code or "repoctl_error",
                str(observation_error),
                observation_error.path or task.rel_path,
                observation_error.cause_code,
            )
        )
    elif delta is None:
        try:
            delta = repo_changes_since_task_start(root, task.id)
        except RepoctlError as exc:
            problems.append(
                Problem(
                    "error",
                    exc.code or "repoctl_error",
                    str(exc),
                    exc.path or task.rel_path,
                    exc.cause_code,
                )
            )
    if delta is not None:
        problems.extend(
            problem
            for problem in delta.get("integrity_problems", ())
            if isinstance(problem, Problem) and problem.severity == "error"
        )
    ordered = tuple(_dedupe_problems(problems))
    return TaskHealth("healthy" if not ordered else "unhealthy", ordered)


def _repo_target_from_args(root: Path, args: argparse.Namespace) -> RepoTarget | None:
    repo_id = getattr(args, "repo_id", None)
    if repo_id:
        return require_repo_target(root, repo_id=repo_id)
    return default_repo_target(root)


def _error_data(args: argparse.Namespace, error: RepoctlError | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {}
    task_id = str(getattr(args, "task_id", "") or getattr(args, "task", "") or "")
    repo_id = str(getattr(args, "repo_id", "") or "")
    if task_id:
        data["task_id"] = task_id
        if not repo_id:
            try:
                task = resolve_task(_workspace_root_or_cwd(), task_id)
            except (OSError, RepoctlError):
                pass
            else:
                data["task"] = task.to_list_dict()
                data["repo_id"] = str(task.frontmatter.get("repo_id") or "")
                try:
                    target = _repo_target_for_task_command(_workspace_root_or_cwd(), task)
                except (OSError, RepoctlError):
                    pass
                else:
                    if target is not None:
                        data["repository"] = target.to_dict()
    if repo_id:
        data["repo_id"] = repo_id
    if error is not None and error.code in {"repository_identity_unbound", "repository_selector_required"}:
        try:
            layout = repo_layout(_workspace_root_or_cwd())
        except (OSError, RepoctlError):
            pass
        else:
            candidates = layout.candidates if error.code == "repository_identity_unbound" else layout.targets
            data["repository_candidates"] = [candidate.to_dict() for candidate in candidates]
    return data


def _completion_catalogue_problem(
    repo_id: str,
    exc: CompletionCatalogueUnavailable,
) -> Problem:
    namespace = repo_id or "workspace"
    return Problem(
        "error",
        exc.code,
        f"completion history projection is unavailable for {namespace}: {exc}",
        exc.path,
        exc.cause_code,
    )


def _completion_catalogue_summary(repo_id: str, status: Any) -> dict[str, Any]:
    return {
        "repo_id": repo_id,
        "status": status.status,
        "head_sequence": status.head_sequence,
        "checkpoint_sequence": status.checkpoint_sequence,
        "retained_event_count": status.retained_event_count,
        "history_complete": status.history_complete,
    }


def _bounded_completion_history_check(
    root: Path,
) -> tuple[list[dict[str, Any]], list[Problem], tuple[str, ...]]:
    """Validate fixed-size completion projections without reading cold receipts."""

    layout = repo_layout(root)
    repo_ids = ("", *sorted({target.id for target in layout.targets}))
    catalogues: list[dict[str, Any]] = []
    problems: list[Problem] = []
    for repo_id in repo_ids:
        try:
            status = completion_catalogue_status(root, repo_id)
        except CompletionCatalogueUnavailable as exc:
            catalogues.append(
                {
                    "repo_id": repo_id,
                    "status": "unavailable",
                    "problem_code": exc.code,
                }
            )
            problems.append(_completion_catalogue_problem(repo_id, exc))
            continue
        if status.status != "empty":
            catalogues.append(_completion_catalogue_summary(repo_id, status))
    return catalogues, problems, repo_ids


def _full_completion_history_audit(
    root: Path,
    *,
    repo_ids: tuple[str, ...],
) -> tuple[list[dict[str, Any]], list[Problem]]:
    """Audit cold authority once, then verify every catalogue namespace."""

    collection = collect_completion_receipt_collection(root)
    problems = list(collection.problems)
    artifacts_by_repo: dict[str, list[Any]] = {}
    for artifact in collection.artifacts:
        repo_id = str(artifact.receipt.get("repo_id") or "")
        artifacts_by_repo.setdefault(repo_id, []).append(artifact)

    audited: list[dict[str, Any]] = []
    try:
        persisted_namespaces = completion_catalogue_namespaces(root)
    except CompletionCatalogueUnavailable as exc:
        problems.append(_completion_catalogue_problem("", exc))
        persisted_namespaces = ()
    namespaces = sorted(
        set(repo_ids) | set(artifacts_by_repo) | set(persisted_namespaces),
        key=lambda value: (value != "", value),
    )
    for repo_id in namespaces:
        try:
            status = completion_catalogue_status(root, repo_id)
        except CompletionCatalogueUnavailable as exc:
            problems.append(_completion_catalogue_problem(repo_id, exc))
            continue
        artifacts = artifacts_by_repo.get(repo_id, [])
        if status.status == "empty" and not artifacts:
            if repo_id in persisted_namespaces:
                problems.append(
                    Problem(
                        "error",
                        CompletionCatalogueUnavailableReason.SOURCE_MISMATCH,
                        f"persisted completion catalogue namespace has no auditable state for {repo_id or 'workspace'}",
                        "docs/tasks/.repoctl-state/completion-catalogue",
                    )
                )
            continue
        if status.status == "empty":
            problems.append(
                Problem(
                    "error",
                    CompletionCatalogueUnavailableReason.SOURCE_MISMATCH,
                    f"completion receipt authority has no catalogue for {repo_id or 'workspace'}",
                    "docs/tasks/.repoctl-state/completions",
                )
            )
            continue
        try:
            audit = audit_completion_catalogue(
                root,
                repo_id,
                receipt_artifacts=artifacts,
            )
        except CompletionCatalogueUnavailable as exc:
            audited.append(
                {
                    "repo_id": repo_id,
                    "status": "unavailable",
                    "problem_code": exc.code,
                }
            )
            problems.append(_completion_catalogue_problem(repo_id, exc))
            continue
        audited.append(
            {
                "repo_id": repo_id,
                "status": "audited",
                "event_count": audit.event_count,
                "last_sequence": audit.last_sequence,
                "source_checked": audit.source_checked,
            }
        )
    return audited, problems


def _check_payload(
    root: Path,
    *,
    include_archived_warnings: bool = False,
    full: bool = False,
    audit_history: bool = False,
) -> tuple[dict[str, Any], list[Problem], list[str]]:
    tasks = load_tasks(root, include_archived=include_archived_warnings)
    board_path = root / "docs/BOARD.md"
    board_text = board_path.read_text(encoding="utf-8")
    board_paths = parse_board(board_text)
    catalogues, catalogue_problems, repo_ids = _bounded_completion_history_check(root)
    history_problems: list[Problem] = []
    audited_catalogues: list[dict[str, Any]] = []
    if audit_history:
        audited_catalogues, history_problems = _full_completion_history_audit(
            root,
            repo_ids=repo_ids,
        )
    problems = _dedupe_problems(
        validate_tasks(tasks, include_archived_warnings=include_archived_warnings)
        + validate_live_task_states(root, tasks)
        + check_board(root, board_paths, tasks, board_text)
        + catalogue_problems
        + history_problems
    )
    live_paths = [task.rel_path for task in live_tasks(tasks)]
    release_gates = _repoctl_release_field_gates(root)
    release_gate_data: dict[str, Any] = {
        "scope": ResultScope.WORKSPACE_CONTROL_PLANE,
        "applicability": "repoctl_release",
        "product_readiness": ProductReadiness.NOT_EVALUATED,
        "details_included": full,
        "gate_count": len(release_gates),
        "mutating_gate_count": sum(1 for gate in release_gates if gate.get("mutates_workspace")),
        "run_command": f"{repoctl_command_prefix()} field-gate run repoctl-release --repo-id main --json",
    }
    if full:
        release_gate_data["gates"] = release_gates
    payload = {
        "ok": not _has_errors(problems),
        "command": "check",
        "data": {
            "field_gates": {
                "repoctl_release": release_gate_data,
            },
            "board": {
                "stale": set(board_paths) != set(live_paths),
                "missing": sorted(set(live_paths) - set(board_paths)),
                "extra": sorted(set(board_paths) - set(live_paths)),
            },
            "completion_history": {
                "mode": "full_archive_audit" if audit_history else "bounded_catalogue",
                "catalogues": catalogues,
                **({"audited_catalogues": audited_catalogues} if audit_history else {}),
            },
        },
        "problems": [problem.to_dict() for problem in problems],
        "warnings": _warnings(problems),
    }
    return payload, problems, live_paths


def cmd_check(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    payload, problems, live_paths = _check_payload(
        root,
        include_archived_warnings=args.include_archived_warnings,
        full=args.full,
        audit_history=args.audit_history and not args.fix_board,
    )
    if args.fix_board:
        with repoctl_lock(root):
            _locked_payload, _locked_problems, live_paths = _check_payload(root, include_archived_warnings=args.include_archived_warnings, full=args.full)
            board_path = root / "docs/BOARD.md"
            board_text = board_path.read_text(encoding="utf-8")
            fixed = render_board(board_text, live_paths, repair=True)
            if fixed != board_text:
                atomic_write(board_path, fixed)
        payload, problems, _ = _check_payload(
            root,
            include_archived_warnings=args.include_archived_warnings,
            full=args.full,
            audit_history=args.audit_history,
        )
    if args.json:
        _json(payload)
    else:
        if payload["ok"]:
            print("repoctl check: ok")
        else:
            print("repoctl check: problems found")
            for problem in problems:
                location = f" {problem.path}" if problem.path else ""
                print(f"[{problem.severity}] {problem.code}{location}: {problem.message}")
        if payload["data"]["board"]["stale"]:
            print(f"BOARD is stale. Run: {repoctl_command_prefix()} check --fix-board")
    return 1 if _has_errors(problems) else 0


def cmd_field_gate_run(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    output: Path | None = None
    if args.output:
        output, output_problem = _workspace_output_path(root, args.output, code="field_gate_output_outside_workspace")
        if output_problem is not None:
            payload = {
                "ok": False,
                "command": "field-gate.run",
                "data": {},
                "problems": [output_problem.to_dict()],
                "warnings": [],
            }
            if args.json:
                _json(payload)
            else:
                print(output_problem.message)
            return 1
    data = _run_repoctl_release_field_gates(root, repo_id=args.repo_id)
    problems = [
        Problem("error", "field_gate_failed", f"field gate failed: {gate.get('name', '')}")
        for gate in data.get("gates", [])
        if not gate.get("ok")
    ]
    warnings = [
        {
            "code": "field_gate_benchmarks_isolated",
            "message": "repoctl-release benchmarks run in an isolated temporary workspace and do not materialize fixtures in product repositories",
        }
    ]
    full_payload = {
        "ok": not problems,
        "command": "field-gate.run",
        "data": data,
        "problems": [problem.to_dict() for problem in problems],
        "warnings": warnings,
    }
    if output is not None:
        data["artifact"] = {
            "path": output.relative_to(root).as_posix(),
            "run_digest": data.get("run_digest", ""),
        }
        _complete_json_envelope(full_payload)
        atomic_write(output, json.dumps(full_payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    payload = {
        "ok": not problems,
        "command": "field-gate.run",
        "data": data if args.full else _compact_repoctl_release_data(data),
        "problems": [problem.to_dict() for problem in problems],
        "warnings": warnings,
    }
    if args.json:
        _json(payload)
    else:
        print(f"field gate {args.gate} passed={data.get('passed_count', 0)} failed={data.get('failed_count', 0)} digest={data.get('run_digest', '')}")
        for gate in data.get("gates", []):
            status = "ok" if gate.get("ok") else "failed"
            print(f"[{status}] {gate.get('name', '')}")
    return 1 if problems else 0


def cmd_field_gate_compare(args: argparse.Namespace) -> int:
    data, problems = _compare_field_gate_runs(
        baseline_path=Path(args.baseline),
        candidate_path=Path(args.candidate),
        max_failed_count_increase=args.max_failed_count_increase,
        require_same_gates=args.require_same_gates,
        require_no_gate_regressions=args.require_no_gate_regressions,
    )
    payload = {
        "ok": not _has_errors(problems),
        "command": "field-gate.compare",
        "data": data,
        "problems": [problem.to_dict() for problem in problems],
        "warnings": [],
    }
    if args.json:
        _json(payload)
    else:
        delta = data.get("failed_count_delta", {}) if data else {}
        print(f"field gate compare failed_count_delta={delta.get('delta', 0)} missing={len(data.get('missing_gates', [])) if data else 0} new={len(data.get('new_gates', [])) if data else 0}")
        for problem in problems:
            print(problem.message)
    return 1 if _has_errors(problems) else 0


def cmd_repo_list(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    layout = repo_layout(root)
    next_actions = [
        {
            "label": f"Adopt detected repository as {candidate.suggested_id}",
            "command": f"{repoctl_command_prefix()} repo adopt {shlex.quote(candidate.display_path)} --id {shlex.quote(candidate.suggested_id)} --json",
        }
        for candidate in layout.candidates
        if candidate.validation_status == "valid"
    ]
    payload = {"ok": True, "command": "repo.list", "data": layout.to_dict(), "problems": [], "warnings": [], "next_actions": next_actions}
    if args.json:
        _json(payload)
    else:
        for target in layout.targets:
            print(f"{target.id} {target.display_path} {target.identity_source}")
        for candidate in layout.candidates:
            print(f"{candidate.display_path} suggested_id={candidate.suggested_id} {candidate.identity_status}")
    return 0


def cmd_repo_show(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    target = require_repo_target(root, args.repo_id)
    payload = {"ok": True, "command": "repo.show", "data": {"repository": target.to_dict()}, "problems": [], "warnings": []}
    if args.json:
        _json(payload)
    else:
        print(f"{target.id} {target.display_path} {target.identity_source}")
    return 0


def cmd_repo_check(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    layout = repo_layout(root)
    problems = repo_check_problems(root, layout)
    payload = {"ok": not problems, "command": "repo.check", "data": layout.to_dict(), "problems": problems, "warnings": []}
    if args.json:
        _json(payload)
    else:
        print(f"repoctl repo check: {layout.placement} ({len(layout.targets)} repositories)")
        for problem in problems:
            print(f"[{problem['severity']}] {problem['code']}: {problem['message']}")
    return 1 if problems else 0


def cmd_repo_adopt(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    before = repo_layout(root)
    existing_ids = {target.id for target in before.targets}
    with repoctl_lock(root):
        layout = adopt_repositories(root, all_candidates=args.all, path=args.path or "", repo_id=args.repo_id or "")
        initialized: list[dict[str, Any]] = []
        problems: list[Problem] = []
        for target in layout.targets:
            if target.id in existing_ids:
                continue
            metadata = ensure_store(root, target=target)
            snapshot, graph_problems, graph_meta = materialize_graph(root, target=target, rebuild=True)
            problems.extend(graph_problems)
            initialized.append(
                {
                    "repository": target.to_dict(),
                    "metadata": metadata,
                    "graph": {
                        "status": "ready" if snapshot is not None and not _has_errors(graph_problems) else "failed",
                        "summary": _graph_snapshot_summary(snapshot) if snapshot is not None else None,
                        "materialization": _compact_graph_materialization(graph_meta.get("materialization", {})),
                    },
                }
            )
    data = layout.to_dict()
    data["initialization"] = initialized
    payload = {
        "ok": not _has_errors(problems),
        "command": "repo.adopt",
        "data": data,
        "problems": [problem.to_dict() for problem in problems if problem.severity == "error"],
        "warnings": [problem.to_dict() for problem in problems if problem.severity == "warning"],
    }
    if args.json:
        _json(payload)
    else:
        print("repoctl repo adopt: ok")
    return 1 if _has_errors(problems) else 0


def cmd_task_list(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    tasks = load_tasks(root, include_archived=False)
    board_text = (root / "docs/BOARD.md").read_text(encoding="utf-8")
    board_paths = parse_board(board_text)
    live_paths = [task.rel_path for task in live_tasks(tasks)]
    problems = validate_tasks(tasks) + check_board(root, board_paths, tasks, board_text)
    payload = {
        "ok": not _has_errors(problems),
        "command": "task.list",
        "data": {
            "tasks": [task.to_list_dict() for task in sorted(live_tasks(tasks), key=lambda task: task.rel_path)],
            "board": {
                "stale": set(board_paths) != set(live_paths),
                "missing": sorted(set(live_paths) - set(board_paths)),
                "extra": sorted(set(board_paths) - set(live_paths)),
            },
        },
        "problems": [problem.to_dict() for problem in problems],
        "warnings": _warnings(problems),
    }
    if args.json:
        _json(payload)
    else:
        for task in payload["data"]["tasks"]:
            print(f"{task['id']} [{task['area'] or 'unspecified'}] {task['title']} {task['status']} {task['path']}")
        if payload["data"]["board"]["stale"]:
            print(f"BOARD is stale. Run: {repoctl_command_prefix()} check --fix-board")
    return 1 if _has_errors(problems) else 0


def build_task_resume_projection(
    root: Path,
    *,
    full: bool = False,
    task_id: str | None = None,
    compact: bool = False,
) -> dict[str, Any]:
    require_compatible_template_contract(root)
    tasks = load_tasks(root, include_archived=False)
    selection = select_task_for_resume(tasks)
    selected_task = None
    if task_id is not None:
        selected_task = resolve_task(root, task_id)
        if selected_task.archived or selected_task.status not in {"todo", "doing", "blocked"}:
            raise RepoctlError(
                "only a live task can be selected for resume",
                code="task_not_live",
                path=selected_task.rel_path,
            )
    selection_data = {
        "status": "selected_live" if selected_task is not None else selection.status.value,
        "live_task_count": selection.live_task_count,
    }
    if selected_task is not None:
        selection_data["selected_task_id"] = selected_task.id
    data: dict[str, Any] = {
        "selection": selection_data,
        "task": None,
        "resume_guidance": None,
        "candidates": [] if selected_task is not None else [task.to_list_dict(compact=True) for task in selection.candidates],
    }
    if selected_task is None and selection.status is TaskResumeSelectionStatus.NO_LIVE:
        return {
            "ok": True,
            "command": "task.resume",
            "data": data,
            "problems": [],
            "warnings": [],
            "next_actions": [
                {"label": "Review deferred backlog", "command": f"{repoctl_command_prefix()} backlog list --json"},
                {"label": "Open the Board", "path": "docs/BOARD.md"},
            ],
        }
    if selected_task is None and selection.status is TaskResumeSelectionStatus.AMBIGUOUS:
        problem = Problem(
            "error",
            "task_resume_ambiguous",
            "multiple live tasks exist; select a task explicitly before resuming",
        )
        return {
            "ok": False,
            "command": "task.resume",
            "data": data,
            "problems": [problem.to_dict()],
            "warnings": [],
            "next_actions": [
                {
                    "label": f"Resume live task {task.id}",
                    "command": f"{repoctl_command_prefix()} task resume {task.id} --json",
                }
                for task in selection.candidates
            ],
        }

    task = selected_task or selection.task
    if task is None:  # pragma: no cover - closed by TaskResumeSelectionStatus
        raise RepoctlError("single-live resume selection is missing its task", code="task_resume_selection_invalid")
    repository_observation_available = True
    resume_delta = None
    try:
        layout = repo_layout(root)
    except RepoctlError as exc:
        layout = None
        target = None
        health = _task_health(root, task, observation_error=exc)
        repository_observation_available = False
    else:
        target, resume_delta, health = _task_lifecycle_observation(root, task, layout=layout)
    guidance, warnings, guidance_problems = _task_resume_guidance(
        root,
        task,
        target=target,
        layout=layout,
        repository_observation_available=repository_observation_available,
    )
    projected_health_problems = list(health.problems) if full else _compact_task_health_problems(health.problems)
    problems = _dedupe_problems([*guidance_problems, *projected_health_problems])
    handoff = dict(guidance.get("handoff") or {})
    handoff_body = handoff.pop("body", "")
    readable_handoff = (
        handoff_body
        if guidance.get("status") == "current" and handoff.get("active") is True
        else None
    )
    blocked_by_health = not health.executable
    executable_handoff = readable_handoff if not blocked_by_health else None
    health_data = {
        **health.to_dict(),
        "problem_count": len(health.problems),
        "problem_summary": _task_health_problem_summary(health.problems),
        "details_included": full,
        "details_command": f"{repoctl_command_prefix()} task doctor {task.id} --json",
        "full_command": (
            f"{repoctl_command_prefix()} task resume {task.id} --full --json"
            if selected_task is not None
            else f"{repoctl_command_prefix()} task resume --full --json"
        ),
    }
    guidance = {
        **guidance,
        "health": health_data,
        "handoff": handoff,
        "readable_handoff": readable_handoff,
        "blocked_by_health": blocked_by_health,
        "executable_handoff": executable_handoff,
    }
    if compact:
        # Preserve the complete reviewed section once; never rank prose by age.
        guidance["view"] = "compact"
        # Exact source navigation, not an inferred summary or execution authority.
        text = task.path.read_text(encoding="utf-8")
        sections = section_ranges(text)
        guidance["task_context"] = {
            "path": task.rel_path,
            **{
                key: next((text[section.body_start:section.end].strip() for section in sections if section.heading == heading), None)
                for key, heading in (("goal", "## Goal"), ("context_docs", "## Context Docs"))
            },
            "sections": [
                {"name": section.heading[3:], "line": text.count("\n", 0, section.start) + 1}
                for section in sections
            ],
        }
        chosen, chosen_count, chosen_truncated = _project_string_collection(
            task_discovery_values(task).get("Chosen files", []), compact=not full,
        )
        guidance["task_context"]["scope"] = {
            "chosen_files": chosen,
            "chosen_file_count": chosen_count,
            "chosen_files_truncated": chosen_truncated,
            "details_command": f"{repoctl_command_prefix()} task show {task.id} --section Discovery --json",
        }
        if resume_delta is not None:
            guidance["task_context"]["repository_changes"] = _repo_change_summary(resume_delta, compact=not full)
        guidance["handoff_source"] = {
            "path": task.rel_path,
            "section": "Handoff",
            "command": f"{repoctl_command_prefix()} task show {task.id} --section Handoff --json",
        }
        guidance["handoff_interpretation"] = (
            "The four current fields are restart instructions only when status and health are current. "
            "Read cited sources for constraints; historical prose is not made current by binding."
        )
        if executable_handoff is not None:
            fields = parse_labeled_list_section(
                task.body, "Handoff",
                ("Next exact step", "First file to open", "First command to run", "Done when"),
            )
            guidance["executable_handoff"] = fields
        # Do not transmit a second full copy of the same instruction. A
        # stale/blocked Handoff is inspectable by the explicit source command.
        guidance["readable_handoff"] = None
    chosen_overlaps, overlap_problems = _chosen_overlap_projection(
        task,
        live_chosen_overlaps(root, task, layout=layout) if target is not None and layout is not None else [],
    )
    warnings.extend(problem.to_dict() for problem in overlap_problems)
    data.update({
        "task": task.to_list_dict(),
        "resume_guidance": guidance,
        "chosen_overlaps": chosen_overlaps,
    })
    payload = {
        "ok": not _has_errors(problems),
        "command": "task.resume",
        "data": data,
        "problems": [problem.to_dict() for problem in problems],
        "warnings": warnings,
    }
    task_data = {**data, "task_id": task.id}
    task_problems = [*payload["problems"], *payload["warnings"]]
    payload["next_actions"] = [
        *_task_next_actions(task_problems, task_data),
        *_next_actions_for_problems(task_problems, data=task_data),
    ]
    return payload


def cmd_task_resume(args: argparse.Namespace) -> int:
    payload = build_task_resume_projection(
        find_workspace_root(),
        full=bool(args.full),
        task_id=args.task_id,
        compact=True,
    )
    _complete_json_envelope(payload)
    if not args.json:
        observe_envelope(payload)
    if args.json:
        _json(payload)
    else:
        selection = payload["data"]["selection"]
        task = payload["data"].get("task")
        if task is not None:
            guidance = payload["data"]["resume_guidance"]
            print(f"{task['id']} {task['status']} {task['path']} handoff={guidance['status']}")
            for change in guidance["handoff"].get("context_doc_changes", [])[:5]:
                print(f"Context Docs {change['change']}: {change['path']} ({change['review_severity']})")
            coverage = guidance["handoff"].get("context_docs_coverage") or {}
            if coverage.get("incomplete"):
                print(f"Context Docs observed={coverage['observed_count']}/{coverage['reference_count']} unobserved={coverage['unobserved_count']} statuses={coverage['status_counts']}")
            if payload["next_actions"]:
                first = payload["next_actions"][0]
                print(f"Next ({first['priority']}): {first.get('command') or first.get('path') or first['label']}")
        else:
            print(f"task resume: {selection['status']} live_tasks={selection['live_task_count']}")
            for candidate in payload["data"]["candidates"]:
                command = f"{repoctl_command_prefix()} task resume {candidate['id']} --json"
                print(f"{candidate['id']} [{candidate['area'] or 'unspecified'}] {candidate['title']} {candidate['status']} {candidate['path']} resume={command}")
        for warning in payload["warnings"]:
            if warning["code"] == "task_chosen_overlap":
                print(f"- {warning['code']}: {warning['message']}")
    return 0 if payload["ok"] else 1


def _task_scope_drift_warning(root: Path, task: Any, delta: dict[str, Any]) -> dict[str, Any] | None:
    try:
        target = _repo_target_for_task_command(root, task)
    except RepoctlError:
        return None
    if target is None or not _repo_scoped_frontmatter(task) or not discovery_recorded(task, target):
        return None
    scope = discovery_scope_delta(
        task,
        target,
        list(delta.get("changes") or []),
        observed_committed_changes=list(delta.get("observed_committed_changes") or []),
    )
    delta["scope"] = scope
    if not scope["unchosen_actual_paths"]:
        return None
    return {
        "severity": "warning",
        "code": "task_chosen_scope_drift",
        "message": "current repository changes include paths outside the active Chosen files; this is advisory until task finish",
        "path": task.rel_path,
    }


def _task_lifecycle_observation(
    root: Path,
    task: Any,
    *,
    layout: RepoLayout | None = None,
) -> tuple[RepoTarget | None, dict[str, Any] | None, TaskHealth]:
    """Resolve one task target and one repository observation for all consumers."""
    if task.archived or task.status not in {"todo", "doing", "blocked"}:
        try:
            target = _repo_target_for_task_command(root, task, layout=layout)
        except RepoctlError:
            target = None
        return target, None, TaskHealth("historical", ())
    try:
        target = _repo_target_for_task_command(root, task, layout=layout)
        delta = repo_changes_since_task_start(root, task.id, layout=layout)
    except RepoctlError as exc:
        return None, None, _task_health(root, task, observation_error=exc)
    return target, delta, _task_health(root, task, delta=delta)


def _task_baseline_conflict_warning(task: Any, delta: dict[str, Any]) -> dict[str, Any] | None:
    conflicts = _string_list(delta.get("baseline_conflicts"))
    if not conflicts:
        return None
    workspace_task = not _repo_scoped_frontmatter(task)
    return {
        "severity": "warning",
        "code": "workspace_baseline_conflict" if workspace_task else "baseline_conflict",
        "message": (
            "workspace task changed product paths that were dirty at task start; restore them or move ownership to a repo-scoped child task"
            if workspace_task
            else "task-start dirty paths no longer match their baseline; resolve ownership before finish"
        ),
        "path": conflicts[0],
    }


def _task_resume_guidance(
    root: Path,
    task: Any,
    *,
    target: RepoTarget | None,
    layout: RepoLayout | None = None,
    repository_observation_available: bool = True,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[Problem]]:
    warnings: list[dict[str, Any]] = []
    problems: list[Problem] = []
    binding: dict[str, Any] | None = None
    historical = bool(task.archived or task.status in {"done", "canceled"})
    if not historical:
        try:
            binding = load_task_resume_binding(root, task.id)
        except RepoctlError as exc:
            problems.append(
                Problem(
                    "error",
                    exc.code or "task_resume_binding_invalid",
                    str(exc),
                    exc.path or task.rel_path,
                )
            )
    handoff = task_handoff_observation(
        root,
        task,
        binding=binding,
        layout=layout,
        repository_observation_available=repository_observation_available,
    )
    generated_template = bool(not historical and task_handoff_is_generated_template(task))
    handoff["generated_template"] = generated_template
    if generated_template:
        handoff.update(
            {
                "status": "inactive",
                "active": False,
                "reason_codes": ["task_handoff_generated_template"],
                "changed_inputs": [],
            }
        )
    if problems and handoff["status"] != "historical":
        handoff.update(
            {
                "status": "inactive",
                "active": False,
                "reason_codes": ["resume_binding_invalid"],
                "changed_inputs": ["binding"],
            }
        )
    elif handoff["status"] == "inactive":
        structural_codes = [
            code
            for code in handoff.get("reason_codes", [])
            if code in {
                "missing_handoff",
                "invalid_handoff_structure",
                "invalid_handoff_first_file",
                "handoff_first_file_outside_workspace",
                "handoff_first_file_missing",
            }
        ]
        if structural_codes:
            problems.append(
                Problem(
                    "error",
                    structural_codes[0],
                    "live Task Handoff is missing, malformed, or not safely resolvable",
                    task.rel_path,
                )
            )
    overall_status = str(handoff["status"])
    handoff["active"] = overall_status == "current"
    handoff_reasons = set(handoff.get("reason_codes") or [])
    if handoff.get("context_doc_changes"):
        warnings.append({
            "severity": "warning",
            "code": "task_context_docs_changed",
            "message": "Explicitly referenced Context Docs changed or are missing; review source evidence before rebinding",
            "path": task.rel_path,
        })
    coverage = handoff.get("context_docs_coverage") or {}
    if coverage.get("incomplete"):
        warnings.append({
            "severity": "warning",
            "code": "task_context_docs_unobserved",
            "message": f"Context Docs observed {coverage['observed_count']} of {coverage['reference_count']} references; check statuses and unobserved coverage",
            "path": task.rel_path,
        })
    if overall_status == "inactive" and "handoff_unbound" in handoff_reasons:
        warnings.append(
            {
                               "severity": "warning",
                "code": "task_handoff_unbound",
                "message": (
                    "Handoff is readable but is not bound to the current Task "
                    "and repository inputs"
                ),
                "path": task.rel_path,
            }
        )
    elif (
        overall_status == "inactive"
        and handoff_reasons - {"resume_observation_unavailable"}
    ):
        warnings.append(
            {
                "severity": "warning",
                "code": "task_handoff_stale",
                "message": (
                    "Handoff binding no longer matches the current Task or "
                    "repository inputs"
                ),
                "path": task.rel_path,
            }
        )
    elif overall_status == "inactive" and not problems:
        warnings.append(
            {
                "severity": "warning",
                "code": "task_resume_observation_unavailable",
                "message": (
                    "repoctl cannot determine whether the current Handoff "
                    "binding is still current"
                ),
                "path": task.rel_path,
            }
        )
    if generated_template:
        warnings.append(
            {
                "severity": "warning",
                "code": "task_handoff_generated_template",
                "message": (
                    "replace the repoctl-generated Handoff with reviewed "
                    "task-specific restart instructions before binding"
                ),
                "path": task.rel_path,
            }
        )

    guidance = {
        "status": overall_status,
        "current_revision": str(handoff.get("current_revision") or ""),
        "changed_inputs": list(handoff.get("changed_inputs") or []),
        "handoff": handoff,
    }
    return guidance, warnings, problems


def cmd_task_show(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    task = resolve_task(root, args.task_id)
    target, delta, health = _task_lifecycle_observation(root, task)
    warnings: list[dict[str, Any]] = []
    if delta:
        baseline_warning = _task_baseline_conflict_warning(task, delta)
        if baseline_warning is not None:
            warnings.append(baseline_warning)
        scope_warning = _task_scope_drift_warning(root, task, delta)
        if scope_warning is not None:
            warnings.append(scope_warning)
    resume_guidance, resume_warnings, resume_problems = _task_resume_guidance(root, task, target=target)
    show_problems = [
        *resume_problems,
        *health.problems,
    ]
    show_problems = _dedupe_problems(show_problems)
    warnings.extend(resume_warnings)
    repo_changes = (
        _repo_change_summary(
            delta,
            compact=bool(args.summary or args.section),
            observation=_task_repo_observation(root, task, target, delta),
        )
        if delta
        else None
    )
    summary = {
        "task": task.to_list_dict(),
        "path": task.rel_path,
        "repo_changes": repo_changes,
        "health": health.to_dict(),
        "resume_guidance": resume_guidance,
    }
    if delta:
        action_inputs = _task_action_inputs(delta)
        if action_inputs:
            summary["action_inputs"] = action_inputs
    if args.section:
        text = task.path.read_text(encoding="utf-8")
        section = find_section(text, args.section)
        body = text[section.body_start : section.end].strip()
        # A section read already returns the requested prose. Keep freshness,
        # but do not return the entire Handoff again with every source read.
        summary["resume_guidance"] = {
            **resume_guidance,
            "handoff": {key: value for key, value in resume_guidance["handoff"].items() if key != "body"},
        }
        payload = {
            "ok": not _has_errors(show_problems),
            "command": "task.show",
            "data": {**summary, "section": {"name": args.section, "body": body}},
            "problems": [problem.to_dict() for problem in show_problems],
            "warnings": warnings,
        }
    elif args.summary:
        payload = {
            "ok": not _has_errors(show_problems),
            "command": "task.show",
            "data": summary,
            "problems": [problem.to_dict() for problem in show_problems],
            "warnings": warnings,
        }
    else:
        payload = {
            "ok": not _has_errors(show_problems),
            "command": "task.show",
            "data": {**summary, "frontmatter": task.frontmatter, "body": task.body},
            "problems": [problem.to_dict() for problem in show_problems],
            "warnings": warnings,
        }
    task_data = {**summary, "task_id": task.id}
    task_problems = [*[problem.to_dict() for problem in show_problems], *warnings]
    payload["next_actions"] = [
        *_task_next_actions(task_problems, task_data),
        *_next_actions_for_problems(task_problems, data=task_data),
    ]
    if args.json:
        _json(payload)
    elif args.section:
        if args.section == "Handoff":
            print(f"Handoff status: {resume_guidance['status']} active={str(resume_guidance['handoff']['active']).lower()}")
        print(f"## {args.section}\n\n{payload['data']['section']['body']}".rstrip())
    elif args.summary:
        print(f"{task.id} {task.status} {task.rel_path} handoff={resume_guidance['status']}")
    else:
        print(f"Handoff status: {resume_guidance['status']} active={str(resume_guidance['handoff']['active']).lower()}")
        print(task.path.read_text(encoding="utf-8"))
    return 1 if _has_errors(show_problems) else 0


def cmd_task_log_append(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    with repoctl_lock(root):
        result = append_task_log(root, args.task_id, args.message)
        atomic_write(result["task"].path, result["text"])
    task_id = result["task"].id
    payload = {
        "ok": True,
        "command": "task.log.append",
        "data": {"task_id": task_id, "timestamp": result["timestamp"]},
        "problems": [],
        "warnings": [],
    }
    if args.json:
        _json(payload)
    else:
        print(f"Logged: {task_id} {result['timestamp']}")
    return 0


def cmd_task_handoff_bind(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    with repoctl_lock(root):
        task = resolve_task(root, args.task_id)
        try:
            target = _repo_target_for_task_command(root, task)
        except RepoctlError:
            target = None
        result = bind_task_handoff(root, task.id)
    task = resolve_task(root, task.id)
    guidance, warnings, guidance_problems = _task_resume_guidance(
        root, task, target=target
    )
    if not args.full:
        guidance["handoff"].pop("body", None)
        guidance["handoff_source"] = {"path": task.rel_path, "section": "Handoff"}
    data = {**result, "resume_guidance": guidance}
    payload = {
        "ok": not _has_errors(guidance_problems),
        "command": "task.handoff.bind",
        "data": data,
        "problems": [problem.to_dict() for problem in guidance_problems],
        "warnings": warnings,
        "next_actions": [],
    }
    if args.json:
        _json(payload)
    else:
        print(f"Bound Handoff: {task.id} status={guidance['status']}")
    return 1 if _has_errors(guidance_problems) else 0


def cmd_task_discovery_add(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    with repoctl_lock(root):
        result = update_task_discovery(
            root,
            args.task_id,
            chosen=args.chosen or [],
            replace_chosen=args.replace_chosen or [],
            reason=args.reason or "",
            note=args.note or "",
        )
        chosen_overlaps, overlap_problems = _chosen_overlap_projection(result["task"], result["chosen_overlaps"])
        atomic_write(result["task"].path, result["text"])
    next_actions: list[dict[str, str]] = []
    task_id = result["task"].id
    chosen_files = result["discovery"]["chosen_files"]
    if chosen_files:
        next_actions.append(
            {
                "label": "Check finish readiness",
                "command": f"{repoctl_command_prefix()} task doctor {task_id} --json",
            }
        )
    payload = {
        "ok": True,
        "command": "task.discovery.add",
        "data": {
            "task_id": task_id,
            "path": result["task"].rel_path,
            "update": result["update"],
            "totals": result["totals"],
            "chosen_overlaps": chosen_overlaps,
            **({"discovery": result["discovery"]} if args.full else {}),
        },
        "problems": [],
        "warnings": [problem.to_dict() for problem in overlap_problems],
        "next_actions": next_actions,
    }
    if args.json:
        _json(payload)
    else:
        print(f"Updated Discovery: {task_id}")
        for warning in payload["warnings"]:
            print(f"- {warning['code']}: {warning['message']}")
    return 0


def cmd_task_baseline_resolve(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    resolutions: list[tuple[str, str]] = []
    if args.path:
        if not args.ownership:
            raise RepoctlError("--ownership is required with --path", code="missing_baseline_ownership")
        resolutions.extend((path, args.ownership) for path in args.path)
    for raw in args.resolution or []:
        path, separator, ownership = raw.rpartition("=")
        if not separator or not path.strip() or ownership not in {"task", "preexisting", "delta", "external"}:
            raise RepoctlError(
                "--resolution must use PATH=task, PATH=preexisting, PATH=delta or PATH=external",
                code="invalid_baseline_resolution",
                path=raw,
            )
        resolutions.append((path, ownership))
    if not resolutions:
        raise RepoctlError(
            "baseline resolve requires --path with --ownership or one or more --resolution PATH=OWNERSHIP values",
            code="missing_baseline_resolution",
        )
    with repoctl_lock(root):
        result = resolve_task_baseline_ownerships(
            root,
            args.task_id,
            resolutions=resolutions,
            apply=not args.preview,
        )
    data = {
        "task_id": result["task"].id,
        "applied": result["applied"],
        "resolutions": result["resolutions"],
    }
    payload = {"ok": True, "command": "task.baseline.resolve", "data": data, "problems": [], "warnings": []}
    if args.json:
        _json(payload)
    else:
        action = "Previewed" if args.preview else "Resolved"
        print(f"{action} baseline ownership for {len(result['resolutions'])} path(s)")
    return 0


def _task_audit_payload(
    root: Path,
    *,
    task_id: str | None = None,
    include_archived: bool = False,
) -> dict[str, Any]:
    tasks = [resolve_task(root, task_id)] if task_id else load_tasks(root, include_archived=include_archived)
    audits = [
        {"task_id": task.id, "status": task.status, "path": task.rel_path, "archived": task.archived, **task_content_audit(task)}
        for task in sorted(tasks, key=lambda item: item.rel_path)
    ]
    warnings = [finding for audit in audits for finding in audit["findings"]]
    return {
        "ok": True,
        "command": "task.audit",
        "data": {
            "task_count": len(audits),
            "finding_count": len(warnings),
            "tasks": audits,
        },
        "problems": [],
        "warnings": warnings,
    }


def cmd_task_audit(args: argparse.Namespace) -> int:
    payload = _task_audit_payload(
        find_workspace_root(),
        task_id=args.task_id,
        include_archived=bool(args.include_archived),
    )
    if args.json:
        _json(payload)
    else:
        print(f"repoctl task audit: tasks={payload['data']['task_count']} findings={payload['data']['finding_count']}")
        for warning in payload["warnings"]:
            print(f"- {warning['path']}: {warning['code']} ({warning.get('count', 1)})")
    return 0


def _task_migrate_slop_payload(
    root: Path,
    *,
    task_id: str | None = None,
    include_archived: bool = False,
    apply: bool = False,
    closed: bool = False,
) -> dict[str, Any]:
    """Preview or atomically apply recognized generated Execution Log cleanup.

    A closed Task requires a separately explicit single-ID conversion. Its
    completion-time bytes are preserved and receipt/catalogue are not changed.
    """
    if closed and not task_id:
        raise RepoctlError(
            "closed history migration needs exactly one --closed Task ID",
            code="task_history_migration_requires_task_id",
        )
    plans: list[dict[str, Any]] = []
    writes: list[tuple[Path, bytes, bytes | None]] = []
    skipped: list[dict[str, Any]] = []
    with repoctl_lock(root) if apply else nullcontext():
        tasks = [resolve_task(root, task_id)] if task_id else load_tasks(root, include_archived=include_archived)
        for task in sorted(tasks, key=lambda item: item.rel_path):
            before = task.path.read_bytes()
            migrated, changes = migrate_task_slop_text(before.decode("utf-8"))
            if not changes:
                continue
            terminal = task.archived or task.status not in LIVE
            status = "requires_closed_migration" if terminal else "planned"
            if terminal and closed:
                status = "planned_closed"
            if apply and terminal and not closed:
                status = "skipped_closed_receipt_protected"
            elif apply:
                if terminal:
                    original_proof, proof_manifest = (
                        root / "docs/tasks/.repoctl-state/history-migrations" / task.id / "original.md",
                        root / "docs/tasks/.repoctl-state/history-migrations" / task.id / "manifest.json",
                    )
                    existing_witness = receipt_witness(root, task.id)
                    if existing_witness.status != "absent" or original_proof.exists() or proof_manifest.exists():
                        raise RepoctlError(
                            "historical Task already has a witness, or proof is inconsistent",
                            code="task_history_migration_existing_witness", path=task.rel_path,
                        )
                    receipt_path: Path | None = None
                    if task.status == "done":
                        receipt_path = _completion_receipt_path(root, task.id)
                        if not receipt_path.is_file() or receipt_path.is_symlink():
                            raise RepoctlError(
                                "completed Task has no safe receipt; cannot migrate without completion evidence",
                                code="task_history_migration_receipt_missing", path=task.rel_path,
                            )
                        artifact, problems = completion_receipt_artifact_for_task(
                            root, task_id=task.id, repo_id=str(task.frontmatter.get("repo_id") or ""), audit_history=True,
                        )
                        if problems or artifact is None or artifact.content_sha256 != (
                            "sha256:" + hashlib.sha256(before).hexdigest()
                        ):
                            raise RepoctlError(
                                "completion receipt does not validate the unmodified historical Task",
                                code="task_history_migration_receipt_mismatch", path=task.rel_path,
                            )
                    try:
                        proof_writes = prepare_history_witness(
                            root, task_id=task.id, task_path=task.path, original=before,
                            migrated=migrated, status=task.status, receipt=receipt_path,
                        )
                    except ValueError as exc:
                        raise RepoctlError(
                            str(exc), code="task_history_migration_invalid_witness", path=task.rel_path,
                        ) from exc
                    for path, data in proof_writes:
                        writes.append((path, data, None))
                    if task.archived:
                        locator_path = archive_locator_path(root, task.id)
                        if not locator_path.exists():
                            writes.append((locator_path,
                                          archive_locator_text(task.id, task.rel_path).encode("utf-8"), None))
                    status = "applied_closed"
                else:
                    status = "applied"
                # Write the proof before new Task presentation; keep the
                # receipt source hashes intact and verifiable.
                writes.append((task.path, migrated.encode("utf-8"), before))
            plan = {
                "task_id": task.id, "path": task.rel_path,
                "archived": task.archived, "lifecycle_status": task.status,
                "status": status, "change_count": len(changes), "changes": changes,
            }
            plans.append(plan)
            if terminal and not closed:
                skipped.append(plan)
        if apply and writes:
            backup_parent = root / "docs/tasks/.repoctl-state"
            backup_parent.mkdir(parents=True, exist_ok=True)
            backup_dir = Path(tempfile.mkdtemp(prefix="task-slop-backup-", dir=backup_parent))
            backups: list[tuple[Path, Path | None]] = []
            written: list[tuple[Path, Path | None, bytes | None, bytes]] = []
            succeeded = False
            try:
                for index, (path, _after, prior) in enumerate(writes):
                    if prior is None:
                        if path.exists() or path.is_symlink():
                            raise RepoctlError("historical proof write collision", code="task_history_migration_conflict",
                                               path=path.relative_to(root).as_posix())
                        backups.append((path, None))
                    else:
                        if path.read_bytes() != prior:
                            raise RepoctlError("Task changed after migration planning; no stale text was applied",
                                               code="task_migration_concurrent_change", path=path.relative_to(root).as_posix())
                        backup = backup_dir / f"{index:06d}.bak"
                        backup.write_bytes(prior)
                        backups.append((path, backup))
                for path, after, prior in writes:
                    backup = next(original for target, original in backups if target == path)
                    if prior is None:
                        if path.exists() or path.is_symlink():
                            raise RepoctlError("migration proof appeared during apply", code="task_history_migration_conflict",
                                               path=path.relative_to(root).as_posix())
                    elif path.read_bytes() != prior:
                        raise RepoctlError("Task changed during migration apply", code="task_migration_concurrent_change",
                                           path=path.relative_to(root).as_posix())
                    # Journal before the atomic write: even a write that fails
                    # after replacement must participate in safe rollback.
                    written.append((path, backup, prior, after))
                    atomic_write(path, after.decode("utf-8"))
                succeeded = True
            except Exception:
                restore_errors: list[str] = []
                for path, backup, prior, after in reversed(written):
                    try:
                        if not path.exists() and not path.is_symlink():
                            if prior is not None:
                                restore_errors.append(path.relative_to(root).as_posix())
                            continue
                        if not path.is_file() or path.is_symlink():
                            restore_errors.append(path.relative_to(root).as_posix())
                            continue
                        current = path.read_bytes()
                        if prior is not None and current == prior:
                            continue  # a failed write never replaced the original
                        if current != after:
                            restore_errors.append(path.relative_to(root).as_posix())
                            continue  # never overwrite an external concurrent edit
                        if backup is None:
                            path.unlink()
                        else:
                            os.replace(backup, path)
                    except (OSError, UnicodeError):
                        restore_errors.append(path.relative_to(root).as_posix())
                if restore_errors:
                    raise RepoctlError(
                        "Migration failed and rollback was incomplete; original copies remain at " + str(backup_dir),
                        code="task_migration_rollback_failed", path=", ".join(restore_errors),
                    )
                raise
            finally:
                # Only discard originals when every interrupted write was
                # rolled back or all staged writes succeeded.
                if succeeded or all(backup is None or not backup.exists() for _path, backup, _prior, _after in written):
                    shutil.rmtree(backup_dir)
    warnings = [
        {
            "severity": "warning", "code": "task_slop_closed_requires_history_migration",
            "message": "closed Task needs explicit --closed <Task ID> migration; default apply never changes its receipt-bound source",
            "path": plan["path"],
        }
        for plan in skipped
    ]
    applied_count = len([plan for plan in plans if plan["status"].startswith("applied")])
    return {
        "ok": True, "command": "task.migrate-slop",
        "data": {
            "mode": "apply" if apply else "dry_run",
            "candidate_task_count": len(plans),
            "applied_task_count": applied_count if apply else 0,
            "skipped_archived_count": sum(bool(plan["archived"]) for plan in skipped),
            "skipped_closed_count": len(skipped),
            "tasks": plans,
        },
        "problems": [], "warnings": warnings,
    }


def cmd_task_migrate_slop(args: argparse.Namespace) -> int:
    payload = _task_migrate_slop_payload(
        find_workspace_root(),
        task_id=args.task_id,
        include_archived=bool(args.include_archived),
        apply=bool(args.apply),
        closed=bool(args.closed),
    )
    if args.json:
        _json(payload)
    else:
        data = payload["data"]
        print(
            f"repoctl task migrate-slop: mode={data['mode']} candidates={data['candidate_task_count']} "
            f"applied={data['applied_task_count']} skipped_archived={data['skipped_archived_count']}"
        )
    return 0


def cmd_task_migrate_receipts(args: argparse.Namespace) -> int:
    """One-time receipt transition, outside normal Task reading and finishing."""
    from .task_history_migration import migrate_completion_receipts

    data = migrate_completion_receipts(
        find_workspace_root(),
        task_id=str(args.task_id or ""),
        apply=bool(args.apply),
        relink_knowledge=bool(args.relink_knowledge),
    )
    unresolved = [item for item in data["records"] if item["status"] == "unresolved"]
    source_problems = [item for item in data["records"] if item.get("source_problem")]
    payload = {
        "ok": not unresolved and not source_problems,
        "command": "task.migrate-receipts",
        "data": data,
        "problems": [
            {"code": "receipt_transition_unresolved", "path": item["path"],
             "message": item.get("reason") or "historical receipt needs explicit review"}
            for item in unresolved
        ] + [
            {"code": "receipt_source_integrity_unresolved", "path": item["path"],
             "message": item["source_problem"]}
            for item in source_problems
        ],
        "warnings": [
            {"code": "completion_catalogue_rebuild_required",
             "message": "Completion receipts changed presentation; rebuild the derived history by repository after reviewing unresolved source artifacts"}
        ] if data["history_rebuild_required"] else [],
    }
    if args.json:
        _json(payload)
    else:
        print(
            f"receipt transition: {data['mode']} ready={data['ready_count']} "
            f"applied={data['applied_count']} unresolved={data['unresolved_count']} "
            f"source_problems={data['source_problem_count']}"
        )
        for item in unresolved:
            print(f"unresolved {item['path']}: {item['reason']}")
        for item in source_problems:
            print(f"source integrity unresolved {item['path']}: {item['source_problem']}")
    return 0 if payload["ok"] else 1


def cmd_task_migrate_states(args: argparse.Namespace) -> int:
    """One-time retirement of closed v3 start-baseline state, not a legacy reader."""
    from .task_history_migration import migrate_legacy_task_states

    data = migrate_legacy_task_states(
        find_workspace_root(),
        task_id=str(args.task_id or ""),
        apply=bool(args.apply),
    )
    unresolved = [item for item in data["records"] if item["status"] == "unresolved"]
    payload = {
        "ok": not unresolved,
        "command": "task.migrate-states",
        "data": data,
        "problems": [
            {"code": "state_transition_unresolved", "path": row["path"],
             "message": row.get("reason") or "historical state needs explicit review"}
            for row in unresolved
        ],
        "warnings": [],
    }
    if args.json:
        _json(payload)
    else:
        print(
            f"state retirement: {data['mode']} ready={data['ready_count']} "
            f"applied={data['applied_count']} unresolved={data['unresolved_count']}"
        )
        for row in unresolved:
            print(f"unresolved {row['path']}: {row['reason']}")
    return 0 if payload["ok"] else 1


def _task_doctor_payload(
    root: Path,
    task_id: str,
    *,
    use_committed_diff: bool = False,
    acknowledge_completed: tuple[str, ...] = (),
) -> dict[str, Any]:
    task = resolve_task(root, task_id)
    related_tasks = load_tasks(root, include_archived=False)
    if task.archived:
        related_tasks.append(task)
    task_problems = [
        problem
        for problem in validate_tasks(
            related_tasks, include_archived_warnings=True
        )
        if problem.path == task.rel_path
    ]
    content_audit = task_content_audit(task)
    audit_problems = [
        Problem("warning", finding["code"], finding["message"], finding["path"])
        for finding in content_audit["findings"]
    ]
    doctor_problems: list[Problem] = []
    chosen_overlaps: list[dict[str, Any]] = []
    overlap_problems: list[Problem] = []
    target: RepoTarget | None = None
    repository: dict[str, Any] = {}
    delta_observation_error: RepoctlError | None = None
    try:
        layout = repo_layout(root)
        target = _repo_target_for_task_command(root, task, layout=layout)
        repository = target.to_dict() if target is not None else {}
        chosen_overlaps, overlap_problems = _chosen_overlap_projection(
            task, live_chosen_overlaps(root, task, layout=layout),
        )
        delta = (
            _task_finish_repo_delta(
                root,
                task,
                target,
                use_committed_diff=use_committed_diff,
                acknowledge_completed=acknowledge_completed,
            )
            if target is not None
            else repo_changes_since_task_start(root, task.id, acknowledge_completed=acknowledge_completed)
        )
        doctor_problems.extend(
            problem
            for problem in delta.get("integrity_problems", ())
            if isinstance(problem, Problem)
        )
    except RepoctlError as exc:
        delta_observation_error = exc
        doctor_problems.append(
            Problem(
                "error",
                exc.code or "repoctl_error",
                str(exc),
                exc.path or task.rel_path,
            )
        )
        delta = {
            "changes": [],
            "baseline_available": False,
            "preexisting_count": 0,
            "baseline_conflicts": [],
        }

    if delta_observation_error is None:
        _task_scope_drift_warning(root, task, delta)
        try:
            _meta_gate, delta, _result = _prepare_task_finish(
                root,
                task.id,
                use_committed_diff=use_committed_diff,
                prepared_delta=delta,
                acknowledge_completed=acknowledge_completed,
            )
        except RepoctlError as exc:
            discovery_is_already_advisory = (
                exc.code == "placeholder_discovery"
                and any(
                    problem.code == "missing_discovery_evidence"
                    for problem in task_problems
                )
            )
            if not discovery_is_already_advisory:
                doctor_problems.append(
                    Problem(
                        "error",
                        exc.code or "repoctl_error",
                        str(exc),
                        exc.path or task.rel_path,
                    )
                )

    health = _task_health(
        root,
        task,
        delta=None if delta_observation_error is not None else delta,
        observation_error=delta_observation_error,
    )
    combined = _dedupe_problems(
        [*task_problems, *audit_problems, *doctor_problems, *health.problems]
    ) + overlap_problems
    blockers = [
        problem.code for problem in combined if problem.severity == "error"
    ]
    data = {
        "task_id": task.id,
        "status": task.status,
        "path": task.rel_path,
        "health": health.to_dict(),
        "content_audit": content_audit,
        "chosen_overlaps": chosen_overlaps,
        "finish_ready": (
            task.status in {"doing", "todo", "blocked"}
            and not blockers
        ),
        "blocked_by": blockers,
        "advisory": [
            problem.code for problem in combined if problem.severity == "warning"
        ],
        "repo_changes": _repo_change_summary(
            delta,
            observation=_task_repo_observation(root, task, target, delta),
        ),
        "repository": repository,
        "evidence_mode": (
            "committed_range" if use_committed_diff else "working_tree_diff"
        ),
    }
    if delta.get("acknowledged_completions"):
        data["acknowledged_completions"] = delta["acknowledged_completions"]
    action_inputs = _task_action_inputs(delta)
    if action_inputs:
        data["action_inputs"] = action_inputs
    payload = {
        "ok": not blockers,
        "command": "task.doctor",
        "data": data,
        "problems": [
            problem.to_dict()
            for problem in combined
            if problem.severity == "error"
        ],
        "warnings": [
            problem.to_dict()
            for problem in combined
            if problem.severity == "warning"
        ],
    }
    task_problem_data = [*payload["problems"], *payload["warnings"]]
    payload["next_actions"] = [
        *_task_next_actions(task_problem_data, data),
        *_next_actions_for_problems(task_problem_data, data=data),
    ]
    return payload


def _project_string_collection(values: Any, *, compact: bool) -> tuple[list[str], int, bool]:
    items = _string_list(values)
    visible = items[:COMPACT_PATH_LIMIT] if compact else items
    return visible, len(items), compact and len(items) > COMPACT_PATH_LIMIT


def _chosen_overlap_projection(
    task: Any,
    overlaps: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[Problem]]:
    """Keep advisory path inventories bounded on every command surface."""

    projected: list[dict[str, Any]] = []
    problems: list[Problem] = []
    for overlap in overlaps:
        paths, count, truncated = _project_string_collection(overlap["overlapping_paths"], compact=True)
        projected.append({
            **overlap,
            "overlapping_paths": paths,
            "overlapping_path_count": count,
            "overlapping_paths_truncated": truncated,
        })
        suffix = f" (showing {len(paths)} of {count} paths)" if truncated else ""
        problems.append(Problem(
            "warning",
            "task_chosen_overlap",
            f"Chosen overlaps live task {overlap['other_task_id']} "
            f"({overlap['other_task_status']}) in repository {overlap['repo_id']}: "
            + ", ".join(paths) + suffix,
            task.rel_path,
        ))
    return projected, problems


def _scope_summary(scope: Any, *, compact: bool) -> dict[str, Any]:
    if not isinstance(scope, dict):
        return {}
    summary: dict[str, Any] = {}
    for key in (
        "actual_paths",
        "observed_committed_paths",
        "chosen_paths",
        "unchosen_actual_paths",
        "unused_chosen_paths",
    ):
        visible, count, truncated = _project_string_collection(scope.get(key), compact=compact)
        summary[key] = visible
        summary[f"{key}_count"] = count
        summary[f"{key}_truncated"] = truncated
    return summary


def _task_action_inputs(delta: dict[str, Any]) -> dict[str, list[str]]:
    inputs: dict[str, list[str]] = {}
    conflicts = _string_list(delta.get("baseline_conflicts"))
    if conflicts:
        inputs["baseline_conflicts"] = conflicts
    scope = delta.get("scope") if isinstance(delta.get("scope"), dict) else {}
    unchosen = _string_list(scope.get("unchosen_actual_paths"))
    if unchosen:
        inputs["unchosen_actual_paths"] = unchosen
    return inputs


def _task_repo_observation(
    root: Path,
    task: Any,
    target: RepoTarget | None,
    delta: dict[str, Any],
) -> dict[str, str]:
    if target is None:
        return {
            "repo_head_state": "not_applicable",
            "observed_since_baseline": "observed" if bool(delta.get("baseline_available")) else "not_applicable",
        }
    current_head, head_state = repo_git_head(root, target)
    if not head_state.available:
        return {
            "repo_head_state": "unavailable",
            "observed_since_baseline": "unavailable",
            "repo_git_reason": head_state.reason,
        }
    observation = {
        "repo_head_state": "unborn" if current_head == "<unborn>" else "commit",
        "observed_since_baseline": "observed" if bool(delta.get("baseline_available")) else "baseline_missing",
    }
    if current_head != "<unborn>":
        observation["repo_head"] = current_head
    start_head = task_repo_head_at_start(root, task.id)
    if start_head and start_head != "<unborn>":
        observation["baseline_head"] = start_head
    return observation


def _repo_change_summary(
    delta: dict[str, Any],
    *,
    compact: bool = True,
    observation: dict[str, str] | None = None,
) -> dict[str, Any]:
    task_new_files = [entry[1] for entry in delta.get("changes", [])]
    visible_task_new, _task_new_count, task_new_truncated = _project_string_collection(task_new_files, compact=compact)
    observed_committed_files = [entry[1] for entry in delta.get("observed_committed_changes", [])]
    visible_observed, _observed_count, observed_truncated = _project_string_collection(
        observed_committed_files,
        compact=compact,
    )
    visible_conflicts, conflict_count, conflicts_truncated = _project_string_collection(delta.get("baseline_conflicts"), compact=compact)
    summary = {
        "task_new": len(task_new_files),
        "task_new_files": visible_task_new,
        "task_new_files_truncated": task_new_truncated,
        "observed_committed": len(observed_committed_files),
        "observed_committed_files": visible_observed,
        "observed_committed_files_truncated": observed_truncated,
        "preexisting_dirty": delta.get("preexisting_count", 0),
        "baseline_conflicts": visible_conflicts,
        "baseline_conflict_count": conflict_count,
        "baseline_conflicts_truncated": conflicts_truncated,
        **(observation or {}),
    }
    if isinstance(delta.get("scope"), dict):
        summary["scope"] = _scope_summary(delta["scope"], compact=compact)
    return summary


def _metadata_coverage_warnings(meta: dict[str, Any]) -> list[dict[str, str]]:
    summary = meta.get("summary", {}) if isinstance(meta, dict) else {}
    if not isinstance(summary, dict):
        return []
    if summary.get("indexed_only", 0) and not summary.get("annotated", 0) and not summary.get("annotation_required", 0):
        return [
            {
                "severity": "warning",
                "code": "metadata_coverage_empty",
                "message": "metadata policy has no required or recorded annotations; meta query/suggest are weak discovery hints until sparse coverage is configured",
            }
        ]
    return []


def cmd_task_doctor(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    payload = _task_doctor_payload(root, args.task_id, use_committed_diff=args.use_committed_diff, acknowledge_completed=tuple(args.acknowledge_completed))
    _complete_json_envelope(payload)
    if args.json:
        _json(payload)
    else:
        data = payload["data"]
        print(f"repoctl task doctor: {data['task_id']} status={data['status']} finish_ready={data['finish_ready']}")
        for problem in payload["problems"] + payload["warnings"]:
            print(f"- {problem['code']}: {problem['message']}")
        for action in payload["next_actions"][:3]:
            print(f"Next ({action['priority']}): {action.get('command') or action.get('path') or action['label']}")
    return 1 if payload["problems"] else 0


def cmd_task_create(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    task: Any | None = None
    original_board_text = ""
    with repoctl_lock(root):
        board_path = root / "docs/BOARD.md"
        original_board_text = board_path.read_text(encoding="utf-8")
        try:
            board_text = original_board_text
            board_paths = parse_board(board_text)
            title = args.title
            area = args.area or ""
            repo_ref = args.repo_ref or ""
            repo_id = args.repo_id or ""
            if not title:
                raise RepoctlError("task title is required")
            if args.start and args.type == "task" and not area and not repo_id:
                default_target = default_repo_target(root)
                if default_target is not None:
                    repo_id = default_target.id
            if args.backlog_id:
                resolve_backlog_item(board_text, args.backlog_id)
                if not args.slug:
                    raise RepoctlError("Backlog promotion requires explicit --slug", code="missing_slug")
                if not area:
                    raise RepoctlError("Backlog promotion requires explicit --area", code="missing_area")
            task = create_task_file(
                root,
                title=title,
                task_type=args.type,
                slug=args.slug,
                area=area,
                owner=args.owner,
                parent=args.parent or "",
                repo_ref=repo_ref,
                repo_id=repo_id,
                backlog_id=args.backlog_id or "",
                follow_up_of=args.follow_up_of or "",
            )
            if args.backlog_id:
                board_text, _removed = remove_backlog_item(board_text, args.backlog_id)
                board_paths = parse_board(board_text)
            if task.rel_path not in board_paths:
                board_paths.append(task.rel_path)
                fixed = render_board(board_text, board_paths)
                atomic_write(board_path, fixed)
            start_result = None
            if args.start:
                start_result = start_task(root, task.id, force_dirty=args.force_dirty)
                atomic_write(start_result["task"].path, start_result["text"])
        except Exception:
            if task is not None and task.path.exists() and task.path.is_file():
                task.path.unlink()
            if original_board_text:
                atomic_write(board_path, original_board_text)
            raise
    status = "doing" if start_result else task.status
    next_actions: list[dict[str, str]] = []
    if _repo_scoped_frontmatter(task):
        next_actions = _discovery_guidance_actions(task.rel_path)
    started_task = resolve_task(root, task.id) if start_result else task
    target: RepoTarget | None = None
    if start_result:
        try:
            target = _repo_target_for_task_command(root, started_task)
        except RepoctlError:
            pass
    generated_handoff = task_handoff_is_generated_template(started_task)
    if start_result and generated_handoff:
        next_actions = _with_task_safety_prerequisite(
            next_actions,
            {
                "label": "Replace the generated Handoff with task-specific restart instructions",
                "path": started_task.rel_path,
                "source": "data.generated_handoff",
            },
        )
    start_delta = repo_changes_since_task_start(root, task.id) if start_result else None
    warnings = [problem.to_dict() for problem in (start_result or {}).get("warnings", [])]
    if start_result and generated_handoff:
        warnings.append(
            {
                "severity": "warning",
                "code": "task_handoff_generated_template",
                "message": "replace the repoctl-generated Handoff with reviewed task-specific restart instructions before binding",
                "path": started_task.rel_path,
            }
        )
    payload = {
        "ok": True,
        "command": "task.create",
        "data": {
            "task_id": task.id,
            "path": task.rel_path,
            "status": status,
            "backlog_id": args.backlog_id or "",
            "backlog_removed": bool(args.backlog_id),
            "started": bool(start_result),
            "generated_handoff": generated_handoff,
            "repo_changes": (
                _repo_change_summary(
                    start_delta,
                    observation=_task_repo_observation(root, task, target, start_delta),
                )
                if start_delta is not None
                else None
            ),
        },
        "problems": [],
        "warnings": warnings,
        "next_actions": next_actions,
    }
    _complete_json_envelope(payload)
    if args.json:
        _json(payload)
    elif args.print_id:
        print(task.id)
    else:
        print(f"Created: {task.rel_path}")
        print(f"Task ID: {task.id}")
        if start_result:
            print(f"Started: {task.id}")
        if payload["next_actions"]:
            first = payload["next_actions"][0]
            print(f"Next ({first['priority']}): {first.get('command') or first.get('path') or first['label']}")
    return 0


def cmd_backlog_list(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    board_text = (root / "docs/BOARD.md").read_text(encoding="utf-8")
    items = read_backlog_items(board_text)
    payload = {"ok": True, "command": "backlog.list", "data": {"items": [item.to_dict() for item in items]}, "problems": [], "warnings": backlog_warnings(items)}
    if args.json:
        _json(payload)
    else:
        if not items:
            print("Backlog is empty.")
        for item in items:
            print(f"{item.id} {item.title}")
            print(item.raw)
            print()
    return 0


def cmd_backlog_show(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    board_text = (root / "docs/BOARD.md").read_text(encoding="utf-8")
    item = resolve_backlog_item(board_text, args.backlog_id)
    payload = {"ok": True, "command": "backlog.show", "data": {"item": item.to_dict()}, "problems": [], "warnings": []}
    if args.json:
        _json(payload)
    else:
        print(item.raw)
    return 0


def cmd_backlog_add(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    title = (args.title or "").strip()
    if not title:
        raise RepoctlError("backlog title is required")
    if "\n" in title or "\r" in title:
        raise RepoctlError("backlog title must be a single line", code="invalid_title")
    body = ""
    if args.body_file:
        try:
            body = Path(args.body_file).read_text(encoding="utf-8")
        except OSError as exc:
            raise RepoctlError(f"body file cannot be read: {args.body_file}") from exc
    with repoctl_lock(root):
        board_path = root / "docs/BOARD.md"
        board_text = board_path.read_text(encoding="utf-8")
        updated = append_backlog_item(board_text, title, body)
        atomic_write(board_path, updated)
    items = read_backlog_items(updated)
    item = items[-1]
    payload = {"ok": True, "command": "backlog.add", "data": {"item": item.to_dict()}, "problems": [], "warnings": backlog_warnings(items)}
    if args.json:
        _json(payload)
    else:
        print(f"Added: {item.id}")
    return 0


def cmd_backlog_remove(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    with repoctl_lock(root):
        board_path = root / "docs/BOARD.md"
        board_text = board_path.read_text(encoding="utf-8")
        updated, item = remove_backlog_item(board_text, args.backlog_id)
        atomic_write(board_path, updated)
    payload = {"ok": True, "command": "backlog.remove", "data": {"removed": item.to_dict()}, "problems": [], "warnings": []}
    if args.json:
        _json(payload)
    else:
        print(f"Removed: {item.id}")
    return 0


def cmd_task_start(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    task = resolve_task(root, args.task_id)
    task_id = task.id
    with repoctl_lock(root):
        load_task_resume_binding(root, task_id)
        result = start_task(root, task_id, force_dirty=args.force_dirty)
        atomic_write(result["task"].path, result["text"])
    started_task = resolve_task(root, task_id)
    delta = repo_changes_since_task_start(root, task_id)
    try:
        target = _repo_target_for_task_command(root, started_task)
    except RepoctlError:
        target = None
    visible_dirty, dirty_count, dirty_truncated = _project_string_collection(result["dirty"], compact=True)
    data = {
        "task_id": task_id,
        "status": "doing",
        "dirty": visible_dirty,
        "dirty_count": dirty_count,
        "dirty_truncated": dirty_truncated,
        "repo_changes": _repo_change_summary(
            delta,
            observation=_task_repo_observation(root, started_task, target, delta),
        ),
    }
    next_actions: list[dict[str, str]] = []
    if _repo_scoped_frontmatter(started_task):
        next_actions = _discovery_guidance_actions(started_task.rel_path)
    resume_guidance, resume_warnings, resume_problems = _task_resume_guidance(root, started_task, target=target)
    data["resume_guidance"] = resume_guidance
    if resume_guidance["handoff"].get("generated_template") is True:
        next_actions = _with_task_safety_prerequisite(
            next_actions,
            {
                "label": "Replace the generated Handoff with task-specific restart instructions",
                "path": started_task.rel_path,
                "source": "data.resume_guidance.handoff.generated_template",
            },
        )
    else:
        next_actions = _with_task_safety_prerequisite(
            next_actions,
            {
                "label": "Bind the reviewed Handoff before pausing or transferring the task",
                "command": f"{repoctl_command_prefix()} task handoff bind {task_id} --json",
                "kind": NextActionKind.TASK_HANDOFF_BIND.value,
                "source": "data.resume_guidance.handoff.status",
            },
        )
    payload = {
        "ok": not _has_errors(resume_problems),
        "command": "task.start",
        "data": data,
        "problems": [problem.to_dict() for problem in resume_problems],
        "warnings": [problem.to_dict() for problem in result.get("warnings", [])] + resume_warnings,
        "next_actions": next_actions,
    }
    _complete_json_envelope(payload)
    if args.json:
        _json(payload)
    else:
        print(f"Started: {task_id}")
        if payload["next_actions"]:
            first = payload["next_actions"][0]
            print(f"Next ({first['priority']}): {first.get('command') or first.get('path') or first['label']}")
    return 1 if _has_errors(resume_problems) else 0


def _transition_reason_arg(args: argparse.Namespace) -> tuple[str, str]:
    source = "file" if args.reason_file else "argument"
    try:
        text = args.reason or "" if source == "argument" else args.reason_file.read()
    except UnicodeDecodeError as exc:
        raise RepoctlError("transition reason file must be UTF-8", code="transition_reason_file_unreadable", path=args.reason_file.name) from exc
    finally:
        if args.reason_file:
            args.reason_file.close()
    normalized = " ".join(text.split())
    if not normalized:
        raise RepoctlError("transition reason must not be empty", code="empty_transition_reason")
    return normalized, source


def _repo_target_for_task_command(
    root: Path,
    task: Any,
    *,
    layout: RepoLayout | None = None,
) -> RepoTarget | None:
    repo_id = str(task.frontmatter.get("repo_id") or "").strip()
    area = str(task.frontmatter.get("area") or "")
    return resolve_task_repo_target(
        root,
        repo_id=repo_id,
        repo_scoped=bool(repo_id or area in REPO_REQUIRED_AREAS),
        layout=layout,
        task_path=task.rel_path,
    )


def _task_finish_repo_delta(
    root: Path,
    task: Any,
    target: RepoTarget,
    *,
    use_committed_diff: bool,
    acknowledge_completed: tuple[str, ...] = (),
) -> dict[str, Any]:
    delta = repo_changes_since_task_start(root, task.id, acknowledge_completed=acknowledge_completed)
    external_drift = [path for path in delta.get("baseline_conflicts", []) if delta.get("ownership", {}).get(path, {}).get("ownership") == "external"]
    if external_drift:
        raise RepoctlDataError("preserved external changes no longer match their reviewed state", code="baseline_conflict", path=external_drift[0], data={"action_inputs": _task_action_inputs(delta)})
    health = _task_health(root, task, delta=delta)
    if not health.executable:
        problem = health.problems[0]
        raise RepoctlError(
            problem.message,
            code=problem.code,
            path=problem.path or task.rel_path,
            cause_code=problem.cause_code,
        )
    if _repo_scoped_frontmatter(task) and not use_committed_diff:
        start_head = task_repo_head_at_start(root, task.id)
        current_head, head_state = repo_git_head(root, target)
        if start_head and head_state.available and current_head != start_head and not task_worktree_history_is_disjoint(
            root, task, target, changes=list(delta.get("changes") or []), head=current_head,
        ):
            raise RepoctlError(
                "repo HEAD changed since task start; use --use-committed-diff only when the recorded start HEAD is an ancestor of the current HEAD",
                code="repo_head_changed_since_start",
                path=task.rel_path,
            )
    if not use_committed_diff:
        delta["ownership"] = task_baseline_ownership_evidence(root, task.id)
        return delta

    start_head = task_repo_head_at_start(root, task.id)
    if not start_head:
        raise RepoctlError("task cannot finish because repo head at start was not recorded; restart the task with repoctl task start", code="repo_head_missing_at_start", path=task.rel_path)
    current_head, head_state = repo_git_head(root, target)
    if not head_state.available:
        raise RepoctlError(f"committed diff finish cannot read repository HEAD: {head_state.reason}", code="repo_git_unavailable", path=head_state.repo_path or target.display_path)
    is_ancestor, ancestry_state = repo_is_ancestor(root, ancestor=start_head, descendant=current_head, target=target)
    if not ancestry_state.available:
        raise RepoctlError(f"committed diff finish cannot compare repository history: {ancestry_state.reason}", code="repo_commit_range_unavailable", path=ancestry_state.repo_path or target.display_path)
    if not is_ancestor:
        raise RepoctlError(
            "committed diff finish requires the recorded start HEAD to be an ancestor of the observed HEAD",
            code="repo_history_rewritten",
            path=target.display_path,
        )
    committed_changes, range_state = repo_commit_range_entries(root, base=start_head, target=target)
    if not range_state.available:
        raise RepoctlError(f"committed diff finish cannot read task commit range: {range_state.reason}", code="repo_commit_range_unavailable", path=range_state.repo_path or target.display_path)
    observed_committed_changes = list(committed_changes)
    if acknowledge_completed:
        committed_changes, attributed_commits = attribute_acknowledged_committed_changes(
            root, task.id, entries=list(committed_changes),
            acknowledge_completed=acknowledge_completed,
            terminal_revision=current_head,
        )
        delta["child_attributed_changes"] = [
            *delta.get("child_attributed_changes", []), *attributed_commits,
        ]
        delta["child_attributed_count"] = len(delta["child_attributed_changes"])
    pending_task_changes = list(delta.get("changes") or [])
    baseline_conflicts = list(delta.get("baseline_conflicts") or [])
    ownership = task_baseline_ownership_evidence(root, task.id)
    scope = discovery_scope_delta(task, target, [])
    chosen = set(scope["chosen_paths"])
    if delta.get("baseline_available") and discovery_recorded(task, target) and chosen:
        owned = {path for path, decision in ownership.items() if decision.get("ownership") == "task"}
        scope_paths = chosen | owned
        # Keep whole rename entries so crossing the scope boundary still fails
        # the shared Chosen check. The rest is observed history, not Task work.
        committed_changes = [entry for entry in committed_changes if scope_paths.intersection(_entry_mutation_paths([entry]))]
        committed_paths = set(_entry_mutation_paths(committed_changes))
        current, current_state = repo_changed_entries(root, target)
        if not current_state.available:
            raise RepoctlError(f"cannot inspect pending committed paths: {current_state.reason}", code="repo_git_unavailable", path=target.display_path)
        pending_task_changes = [entry for entry in pending_task_changes if scope_paths.intersection(_entry_mutation_paths([entry]))]
        pending_task_changes.extend(entry for entry in current if committed_paths.intersection(_entry_mutation_paths([entry])) and entry not in pending_task_changes)
        baseline_conflicts = sorted(scope_paths.intersection(baseline_conflicts))
        if not pending_task_changes and not task_chosen_matches_start(root, task, target, committed_paths=committed_paths):
            raise RepoctlError("uncommitted Chosen paths differ from their task-start state", code="repo_dirty_after_committed_diff", path=task.rel_path)

    if pending_task_changes:
        changed = ", ".join(str(entry[1]) for entry in pending_task_changes[:8])
        suffix = "" if len(pending_task_changes) <= 8 else f", ... +{len(pending_task_changes) - 8} more"
        raise RepoctlError(
            f"committed diff finish requires no uncommitted task changes after the commit: {changed}{suffix}",
            code="repo_dirty_after_committed_diff",
            path=str(pending_task_changes[0][1]),
        )
    committed_conflicts, ownership_evidence = committed_range_baseline_conflicts(root, task.id, committed_changes)
    return {
        "acknowledged_completions": list(delta.get("acknowledged_completions") or []),
        "changes": committed_changes,
        "observed_committed_changes": observed_committed_changes,
        "baseline_available": True,
        "baseline_count": int(delta.get("baseline_count") or 0),
        "current_count": int(delta.get("current_count") or 0),
        "preexisting_count": int(delta.get("preexisting_count") or 0),
        "baseline_conflicts": sorted(set([*baseline_conflicts, *committed_conflicts])),
        "initial_dirty_paths": list(delta.get("initial_dirty_paths") or []),
        "ownership": ownership_evidence or task_baseline_ownership_evidence(root, task.id),
        "repo_git": range_state,
        "committed_range": {"base": start_head, "head": current_head},
        "integrity_problems": tuple(delta.get("integrity_problems") or ()),
    }


def _finish_meta_gate(
    root: Path,
    task_id: str,
    *,
    use_committed_diff: bool = False,
    acknowledge_completed: tuple[str, ...] = (),
    prepared_delta: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    task = resolve_task(root, task_id)
    target = _repo_target_for_task_command(root, task)
    if use_committed_diff and target is None:
        raise RepoctlError("committed diff finish requires an explicit product repository target", code="repository_selector_required", path=task.rel_path)
    if target is None:
        delta = prepared_delta if prepared_delta is not None else repo_changes_since_task_start(root, task_id, acknowledge_completed=acknowledge_completed)
        _require_no_integrity_problems(delta)
        if delta.get("baseline_conflicts"):
            conflicts = ", ".join(str(path) for path in list(delta["baseline_conflicts"])[:8])
            suffix = "" if len(delta["baseline_conflicts"]) <= 8 else f", ... +{len(delta['baseline_conflicts']) - 8} more"
            raise RepoctlDataError(
                f"workspace task changed product paths that were dirty at task start: {conflicts}{suffix}; restore the task-start state or move ownership to a repo-scoped child task",
                code="workspace_baseline_conflict",
                path=str(delta["baseline_conflicts"][0]),
                data={"action_inputs": _task_action_inputs(delta)},
            )
        if delta.get("changes"):
            first_changed = str(delta["changes"][0][1])
            changed = ", ".join(str(entry[1]) for entry in delta["changes"][:8])
            suffix = "" if len(delta["changes"]) <= 8 else f", ... +{len(delta['changes']) - 8} more"
            raise RepoctlError(
                f"task has product repository changes without repo_id: {changed}{suffix}; create a repo-scoped child task with repo_id for product work",
                code="repository_selector_required",
                path=first_changed,
            )
        layout = repo_layout(root)
        blocking = [problem for problem in layout.problems if problem.get("code") != "repository_identity_unbound"]
        if blocking:
            first = blocking[0]
            raise RepoctlError(
                f"{first.get('code', 'repository_topology_invalid')} {first.get('path', '')}: {first.get('message', 'product repository registry is not ready')}",
                code=first.get("code") or "repository_topology_invalid",
                path=first.get("path") or "",
            )
        if not (root / "repos").exists():
            reason = "no_repo_directory"
        elif delta.get("current_count"):
            reason = "no_task_repo_changes"
        else:
            reason = "no_repo_changes"
        meta_gate = {"status": "skipped", "reason": reason}
        if reason == "no_task_repo_changes":
            meta_gate.update(
                {
                    "baseline_available": bool(delta.get("baseline_available")),
                    "preexisting_dirty_files": int(delta.get("preexisting_count") or 0),
                }
            )
        return meta_gate, delta
    delta = prepared_delta if prepared_delta is not None else _task_finish_repo_delta(
        root,
        task,
        target,
        use_committed_diff=use_committed_diff,
        acknowledge_completed=acknowledge_completed,
    )
    _require_no_integrity_problems(delta)
    if delta.get("baseline_conflicts"):
        conflicts = ", ".join(str(path) for path in list(delta["baseline_conflicts"])[:8])
        suffix = "" if len(delta["baseline_conflicts"]) <= 8 else f", ... +{len(delta['baseline_conflicts']) - 8} more"
        raise RepoctlDataError(
            f"repository paths no longer match task-start or reviewed state: {conflicts}{suffix}; resolve each path with repoctl task baseline resolve",
            code="baseline_conflict",
            path=str(delta["baseline_conflicts"][0]),
            data={"action_inputs": _task_action_inputs(delta)},
        )
    task_changes = delta["changes"]
    if task_changes and _repo_scoped_frontmatter(task):
        if not discovery_recorded(task, target):
            raise RepoctlError("repo task must record Chosen files before finish", code="placeholder_discovery", path=task.rel_path)
        scope_delta = discovery_scope_delta(
            task,
            target,
            task_changes,
            observed_committed_changes=(
                list(delta.get("observed_committed_changes") or [])
                if not use_committed_diff
                else []
            ),
        )
        delta["scope"] = scope_delta
        if scope_delta["unchosen_actual_paths"]:
            missing = ", ".join(scope_delta["unchosen_actual_paths"][:8])
            suffix = "" if len(scope_delta["unchosen_actual_paths"]) <= 8 else f", ... +{len(scope_delta['unchosen_actual_paths']) - 8} more"
            raise RepoctlDataError(
                f"actual repository changes are outside the active Chosen files set: {missing}{suffix}",
                code="actual_changes_outside_chosen",
                path=scope_delta["unchosen_actual_paths"][0],
                data={"action_inputs": _task_action_inputs(delta)},
            )
    changed_files, status_problems, meta_summary = meta_status(root, changed=True, changes=task_changes, target=target)
    repo_exists = bool(target and target.root_path.exists()) or (root / "repos").exists()
    meta_gate = {"status": "skipped", "reason": "no_repo_directory" if not repo_exists else "no_repo_changes"}
    status_errors = [problem for problem in status_problems if problem.severity == "error"]
    if status_errors:
        first = status_errors[0]
        location = f" {first.path}" if first.path else ""
        raise RepoctlError(f"repo meta changed-file check failed: {first.code}{location}: {first.message}", code=first.code, path=first.path)
    if changed_files:
        meta_problems = check_meta(root, changed=True, changes=task_changes, target=target)
        meta_errors = [problem for problem in meta_problems if problem.severity == "error"]
        if meta_errors:
            first = meta_errors[0]
            location = f" {first.path}" if first.path else ""
            raise RepoctlError(f"repo meta changed-file check failed: {first.code}{location}: {first.message}", code=first.code, path=first.path)
        meta_gate = {
            "status": "passed",
            "scope": "changed",
            "changed_files": len(changed_files),
            "baseline_available": delta["baseline_available"],
            "preexisting_dirty_files": delta["preexisting_count"],
            "baseline_conflicts": delta.get("baseline_conflicts", []),
            "summary": meta_summary.get("summary", {}),
        }
    elif delta["current_count"] and delta["baseline_available"]:
        meta_gate = {
            "status": "skipped",
            "reason": "no_task_repo_changes",
            "baseline_available": True,
            "preexisting_dirty_files": delta["preexisting_count"],
            "summary": meta_summary.get("summary", {}),
        }
    start_head = task_repo_head_at_start(root, task_id)
    observed_head, observed_state = repo_git_head(root, target)
    should_record_repo_evidence = _repo_scoped_frontmatter(task) or bool(delta.get("changes"))
    if observed_state.available and should_record_repo_evidence:
        mode = "committed_range" if use_committed_diff else "working_tree_diff"
        manifest, fingerprint, fingerprint_state = repo_evidence_fingerprint(
            root,
            mode=mode,
            start_head=start_head,
            observed_head=observed_head,
            entries=list(delta.get("changes") or []),
            ownership=delta.get("ownership") if isinstance(delta.get("ownership"), dict) else {},
            conflict_paths=list(delta.get("baseline_conflicts") or []),
            target=target,
        )
        if not fingerprint_state.available:
            raise RepoctlError(f"cannot fingerprint repository evidence: {fingerprint_state.reason}", code="repo_git_unavailable", path=fingerprint_state.repo_path or target.display_path)
        delta["evidence_mode"] = mode
        delta["evidence_manifest"] = manifest
        delta["diff_fingerprint_sha256"] = fingerprint
    return meta_gate, delta


def _prepare_task_finish(
    root: Path,
    task_id: str,
    *,
    use_committed_diff: bool = False,
    acknowledge_completed: tuple[str, ...] = (),
    prepared_delta: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    meta_gate, delta = _finish_meta_gate(
        root,
        task_id,
        use_committed_diff=use_committed_diff,
        prepared_delta=prepared_delta,
        acknowledge_completed=acknowledge_completed,
    )
    result = finish_task(
        root,
        task_id,
        meta_gate=meta_gate,
        repo_delta=delta,
        allow_head_changed=use_committed_diff,
    )
    return meta_gate, delta, result


def _finish_summary(meta_gate: dict[str, Any], delta: dict[str, Any]) -> dict[str, Any]:
    repo_git = delta.get("repo_git")
    task_new_files = [str(entry[1]) for entry in delta.get("changes", [])]
    visible_task_new, _task_new_count, task_new_truncated = _project_string_collection(task_new_files, compact=True)
    observed_committed_files = [str(entry[1]) for entry in delta.get("observed_committed_changes", [])]
    visible_observed, _observed_count, observed_truncated = _project_string_collection(
        observed_committed_files,
        compact=True,
    )
    visible_conflicts, conflict_count, conflicts_truncated = _project_string_collection(delta.get("baseline_conflicts"), compact=True)
    unused_chosen = (delta.get("scope") or {}).get("unused_chosen_paths") if isinstance(delta.get("scope"), dict) else []
    visible_unused, unused_count, unused_truncated = _project_string_collection(unused_chosen, compact=True)
    summary = {
        "meta_gate_status": str(meta_gate.get("status") or "unknown"),
        "meta_gate_reason": str(meta_gate.get("reason") or ""),
        "task_new_changes": len(task_new_files),
        "task_new_files": visible_task_new,
        "task_new_files_truncated": task_new_truncated,
        "observed_committed_changes": len(observed_committed_files),
        "observed_committed_files": visible_observed,
        "observed_committed_files_truncated": observed_truncated,
        "current_dirty_files": int(delta.get("current_count") or 0),
        "preexisting_dirty_files": int(delta.get("preexisting_count") or 0),
        "child_attributed_changes": int(delta.get("child_attributed_count") or 0),
        "baseline_available": bool(delta.get("baseline_available")),
        "baseline_conflicts": visible_conflicts,
        "baseline_conflict_count": conflict_count,
        "baseline_conflicts_truncated": conflicts_truncated,
        "unused_chosen_paths": visible_unused,
        "unused_chosen_path_count": unused_count,
        "unused_chosen_paths_truncated": unused_truncated,
        "repo_git_available": bool(repo_git and repo_git.available),
        "repo_git_reason": str(repo_git.reason) if repo_git and not repo_git.available else "",
        "attention_required": bool(delta.get("baseline_conflicts")) or str(meta_gate.get("status") or "") not in {"passed", "skipped"},
    }
    committed_range = delta.get("committed_range")
    if isinstance(committed_range, dict) and committed_range:
        summary["committed_range"] = committed_range
    return summary


def _cancel_dirty_gate(root: Path, task_id: str, *, allow_dirty_cancel: bool) -> dict[str, Any]:
    task = resolve_task(root, task_id)
    delta = repo_changes_since_task_start(root, task_id)
    conflicts = sorted(str(path) for path in delta.get("baseline_conflicts") or [])
    residue_paths = _entry_mutation_paths(list(delta.get("changes") or []))
    summary = {
        "status": "allowed_dirty" if allow_dirty_cancel and (conflicts or residue_paths) else "passed",
        "baseline_available": bool(delta.get("baseline_available")),
        "preexisting_dirty_files": int(delta.get("preexisting_count") or 0),
        "task_new_changes": len(delta.get("changes") or []),
        "residue_paths": residue_paths,
        "baseline_conflicts": conflicts,
    }

    def reject(message: str, *, code: str, path: str, input_name: str, paths: list[str]) -> None:
        error = RepoctlError(message, code=code, path=path)
        error.data = {"cancel_gate": {**summary, "status": "blocked"}, "action_inputs": {input_name: paths}}
        raise error

    if conflicts and not allow_dirty_cancel:
        workspace_task = not _repo_scoped_frontmatter(task)
        reject(
            (
                f"workspace task changed product paths that were dirty at task start: {', '.join(conflicts)}; restore them, move ownership to a repo-scoped child task, or cancel with explicit dirty-state evidence"
                if workspace_task
                else f"task-start dirty paths no longer match their baseline: {', '.join(conflicts)}; resolve ownership or cancel with explicit dirty-state evidence"
            ),
            code="workspace_baseline_conflict" if workspace_task else "baseline_conflict",
            path=task.rel_path,
            input_name="baseline_conflicts",
            paths=conflicts,
        )
    if residue_paths and not allow_dirty_cancel:
        reject(
            f"task cancel would leave repos/ changes outside a finished metadata gate: {', '.join(residue_paths)}; revert them, finish the task, or pass --allow-dirty-cancel with a reason",
            code="repo_changes_on_cancel",
            path=task.rel_path,
            input_name="cancel_residue_paths",
            paths=residue_paths,
        )
    return summary


def _write_task_result(root: Path, result: dict[str, Any]) -> None:
    written_archives: list[Path] = []
    original_task_text = ""
    task_written = False
    original_sources: dict[Path, str] = {}

    def restore_removed_sources() -> None:
        for source, text in original_sources.items():
            if not source.exists():
                atomic_write(source, text)

    def remove_written_archives() -> None:
        for target in written_archives:
            if target.exists() and target.is_file():
                target.unlink()

    receipt_writes = result.get("receipt_writes") or []
    if not receipt_writes and result.get("receipt_path") is not None and result.get("receipt_text"):
        receipt_writes = [(result["receipt_path"], str(result["receipt_text"]))]
    state_writes = [
        *receipt_writes,
        *(result.get("archive_writes") or []),
        *(result.get("additional_state_writes") or []),
    ]
    for _source, target in result["moves"]:
        validate_workspace_write_path(root, target, boundary=root / "docs/archive/tasks")
    for state_path, _state_text in state_writes:
        validate_workspace_write_path(root, state_path, boundary=root)

    if result["archived"]:
        try:
            for _source, target in result["moves"]:
                target.parent.mkdir(parents=True, exist_ok=True)
                archive_text = result["archive_texts"].get(target)
                if archive_text is None:
                    raise RepoctlError(f"archive text missing for {target.relative_to(root).as_posix()}")
                atomic_write(target, archive_text)
                written_archives.append(target)
        except Exception:
            remove_written_archives()
            raise
    else:
        original_task_text = result["task"].path.read_text(encoding="utf-8")
        atomic_write(result["task"].path, result["text"])
        task_written = True
    original_state: dict[Path, str | None] = {}

    def restore_state() -> None:
        for state_path, original_text in original_state.items():
            if original_text is None:
                if state_path.exists() and state_path.is_file():
                    state_path.unlink()
            else:
                atomic_write(state_path, original_text)

    if state_writes:
        try:
            for state_path, state_text in state_writes:
                if state_path not in original_state:
                    original_state[state_path] = state_path.read_text(encoding="utf-8") if state_path.is_file() else None
                state_path.parent.mkdir(parents=True, exist_ok=True)
                atomic_write(state_path, str(state_text))
        except Exception:
            restore_state()
            remove_written_archives()
            if task_written:
                atomic_write(result["task"].path, original_task_text)
            raise
    if result["archived"]:
        try:
            for source, _target in result["moves"]:
                if source.exists():
                    original_sources[source] = source.read_text(encoding="utf-8")
                    source.unlink()
        except Exception:
            restore_removed_sources()
            restore_state()
            remove_written_archives()
            raise
    board_path = root / "docs/BOARD.md"
    board_text = board_path.read_text(encoding="utf-8")
    remove_paths = set() if result.get("keep_board") else {result["old_path"]}
    for source, _target in result["moves"]:
        try:
            remove_paths.add(source.relative_to(root).as_posix())
        except ValueError:
            pass
    kept = [path for path in parse_board(board_text) if path not in remove_paths]
    try:
        atomic_write(board_path, render_board(board_text, kept))
    except Exception:
        restore_removed_sources()
        restore_state()
        remove_written_archives()
        if task_written:
            atomic_write(result["task"].path, original_task_text)
        raise


def _explicit_claim_input(
    root: Path,
    *,
    claim: str,
    claim_file: str,
    code_prefix: str,
    label: str,
) -> tuple[str, list[Problem]]:
    normalized_claim = claim.strip()
    normalized_file = claim_file.strip()
    if not normalized_file:
        return normalized_claim, []
    path = Path(normalized_file)
    resolved = path if path.is_absolute() else root / path
    if not resolved.is_file():
        return "", [Problem("error", f"{code_prefix}_claim_file_missing", f"{label} claim file is missing", normalized_file)]
    try:
        normalized_claim = resolved.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        return "", [Problem("error", f"{code_prefix}_claim_file_unreadable", str(exc), normalized_file)]
    if not normalized_claim:
        return "", [Problem("error", f"{code_prefix}_claim_file_empty", f"{label} claim file is empty", normalized_file)]
    return normalized_claim, []


def _task_finish_knowledge_request(root: Path, args: argparse.Namespace) -> dict[str, Any] | None:
    kind = str(getattr(args, "knowledge_kind", "") or "")
    raw_claim = str(getattr(args, "knowledge_claim", "") or "")
    claim_file = str(getattr(args, "knowledge_claim_file", "") or "")
    raw_reason = str(getattr(args, "knowledge_reason", "") or "")
    reason_file = str(getattr(args, "knowledge_reason_file", "") or "")
    applies_to = [str(value) for value in (getattr(args, "knowledge_applies_to", []) or []) if str(value)]
    replaces = [str(value) for value in (getattr(args, "knowledge_replaces", []) or []) if str(value)]
    author = str(getattr(args, "knowledge_author", "") or "")
    requested = bool(kind or raw_claim or claim_file or raw_reason or reason_file or applies_to or replaces or author)
    if not requested:
        return None
    if not kind:
        raise RepoctlError(
            "knowledge closeout requires --knowledge-kind",
            code="knowledge_closeout_kind_required",
        )
    claim, claim_problems = _explicit_claim_input(
        root,
        claim=raw_claim,
        claim_file=claim_file,
        code_prefix="knowledge_closeout",
        label="knowledge closeout",
    )
    if claim_problems:
        problem = claim_problems[0]
        raise RepoctlError(problem.message, code=problem.code, path=problem.path)
    if not claim:
        raise RepoctlError(
            "knowledge closeout requires --knowledge-claim or --knowledge-claim-file",
            code="knowledge_closeout_claim_required",
        )
    reason, reason_problems = _explicit_claim_input(
        root,
        claim=raw_reason,
        claim_file=reason_file,
        code_prefix="knowledge_closeout_reason",
        label="knowledge closeout reason",
    )
    if reason_problems:
        problem = reason_problems[0]
        raise RepoctlError(problem.message, code=problem.code, path=problem.path)
    if not reason:
        raise RepoctlError(
            "knowledge closeout requires --knowledge-reason or --knowledge-reason-file",
            code="knowledge_closeout_reason_required",
        )
    return {
        "kind": kind,
        "claim": claim,
        "reason": reason,
        "applies_to": applies_to,
        "replaces": replaces,
        "author": author,
    }


def cmd_task_finish(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    task_id = resolve_task(root, args.task_id).id
    knowledge_request = _task_finish_knowledge_request(root, args)
    prepared_record = None
    knowledge_projection_problems: list[Problem] = []
    with repoctl_lock(root):
        meta_gate, delta, result = _prepare_task_finish(
            root,
            task_id,
            use_committed_diff=args.use_committed_diff,
            acknowledge_completed=tuple(args.acknowledge_completed),
        )
        receipt = result.get("receipt") if isinstance(result.get("receipt"), dict) else {}
        repo_id = str(receipt.get("repo_id") or "")
        if knowledge_request is not None:
            completion_receipt_path = result["receipt_path"].relative_to(root).as_posix()
            prepared_record, record_problems = prepare_knowledge_record(
                root,
                repo_id=repo_id,
                kind=str(knowledge_request["kind"]),
                claim=str(knowledge_request["claim"]),
                reason=str(knowledge_request["reason"]),
                sources=[str(result.get("new_path") or ""), completion_receipt_path],
                applies_to=list(knowledge_request["applies_to"]),
                replaces=list(knowledge_request["replaces"]),
                author=str(knowledge_request["author"]),
                allow_pending_sources=True,
            )
            if record_problems or prepared_record is None:
                problem = record_problems[0] if record_problems else Problem("error", "knowledge_closeout_failed", "knowledge closeout record could not be prepared")
                raise RepoctlError(problem.message, code=problem.code, path=problem.path)
            result["additional_state_writes"] = [(prepared_record.path, prepared_record.text)]
        _write_task_result(root, result)
        if prepared_record is not None:
            _projection, knowledge_projection_problems = rebuild_knowledge_projection(
                root,
                repo_id=repo_id,
            )
    finish_summary = _finish_summary(meta_gate, delta)
    data = {
        "task_id": task_id,
        "status": "done",
        "closure_scope": ResultScope.TASK,
        "product_readiness": ProductReadiness.NOT_EVALUATED,
        "old_path": result["old_path"],
        "new_path": result["new_path"],
        "archived": result["archived"],
        "meta_gate": meta_gate,
        "finish_summary": finish_summary,
        "completion_receipt": result["receipt_path"].relative_to(root).as_posix(),
    }
    if delta.get("acknowledged_completions"):
        data["acknowledged_completions"] = delta["acknowledged_completions"]
    receipt = result.get("receipt") if isinstance(result.get("receipt"), dict) else {}
    repo_id = str(receipt.get("repo_id") or "")
    warnings: list[dict[str, Any]] = []
    if prepared_record is not None:
        graph_sync, graph_problems = _sync_graph_after_knowledge_change(
            root,
            target=evidence_target(root, repo_id=repo_id, workspace=not repo_id),
        )
        data["knowledge_closeout"] = {
            "status": "saved",
            "record_id": prepared_record.data["id"],
            "record_path": prepared_record.path.relative_to(root).as_posix(),
            "kind": prepared_record.data["kind"],
            "applies_to": prepared_record.data.get("applies_to", {"paths": []}),
            "projection_status": "stale" if knowledge_projection_problems else "synced",
            "graph_sync": graph_sync,
        }
        next_actions = []
        warnings.extend(
            {
                "severity": "warning",
                "code": "knowledge_projection_sync_failed",
                "message": "Knowledge was saved; refresh the derived projection when needed",
                "path": problem.path,
                "cause_code": problem.code,
            }
            for problem in knowledge_projection_problems
        )
        warnings.extend(
            {
                **problem.to_dict(),
                "severity": "warning",
                "code": "knowledge_graph_sync_failed",
                "message": "Knowledge was saved; refresh Graph when needed",
                "cause_code": problem.code,
            }
            if problem.severity == "error" else problem.to_dict()
            for problem in graph_problems
        )
    else:
        data["knowledge_closeout"] = {"status": "not_requested"}
        next_actions = []
    payload = {
        "ok": True,
        "command": "task.finish",
        "data": data,
        "problems": [],
        "warnings": warnings,
        "next_actions": next_actions,
    }
    if not args.json:
        observe_envelope(payload)
    if args.json:
        _json(payload)
    else:
        print(f"Finished: {task_id}")
        print(
            "Repo changes: "
            f"task_new={finish_summary['task_new_changes']} "
            f"preexisting_dirty={finish_summary['preexisting_dirty_files']} "
            f"current_dirty={finish_summary['current_dirty_files']} "
            f"meta_gate={finish_summary['meta_gate_status']}"
        )
        if result["archived"]:
            print(f"Archived: {result['new_path']}")
    return 0


def cmd_task_cancel(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    task_id = resolve_task(root, args.task_id).id
    reason, reason_source = _transition_reason_arg(args)
    with repoctl_lock(root):
        cancel_gate = _cancel_dirty_gate(root, task_id, allow_dirty_cancel=args.allow_dirty_cancel)
        result = cancel_task(
            root,
            task_id,
            reason=reason,
            residue_paths=cancel_gate["residue_paths"],
            baseline_conflicts=cancel_gate["baseline_conflicts"],
        )
        _write_task_result(root, result)
    data = {
        "task_id": task_id,
        "status": "canceled",
        "old_path": result["old_path"],
        "new_path": result["new_path"],
        "archived": result["archived"],
        "reason": reason,
        "reason_source": reason_source,
        "cancel_gate": cancel_gate,
    }
    payload = {
        "ok": True,
        "command": "task.cancel",
        "data": data,
        "problems": [],
        "warnings": [],
    }
    if args.json:
        _json(payload)
    else:
        print(f"Canceled: {task_id}")
        if result["archived"]:
            print(f"Archived: {result['new_path']}")
    return 0


def cmd_task_block(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    task_id = resolve_task(root, args.task_id).id
    reason, reason_source = _transition_reason_arg(args)
    with repoctl_lock(root):
        result = block_task(root, task_id, reason=reason)
        _write_task_result(root, result)
    payload = {
        "ok": True,
        "command": "task.block",
        "data": {
            "task_id": task_id,
            "status": "blocked",
            "path": result["new_path"],
            "reason": reason,
            "reason_source": reason_source,
        },
        "problems": [],
        "warnings": [],
        "next_actions": [
            {
                "label": "Check task readiness after resolving the blocker",
                "command": f"{repoctl_command_prefix()} task doctor {task_id} --json",
            }
        ],
    }
    if args.json:
        _json(payload)
    else:
        print(f"Blocked: {task_id}")
    return 0


def cmd_meta_check(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    target = _repo_target_from_args(root, args)
    problems = check_meta(root, changed=args.changed, target=target)
    data = {"scope": "changed" if args.changed else "all"}
    if target is not None:
        data["repository"] = target.to_dict()
    payload = {
        "ok": not _has_errors(problems),
        "command": "meta.check",
        "data": data,
        "problems": [problem.to_dict() for problem in problems],
        "warnings": [],
    }
    if args.json:
        _json(payload)
    else:
        if payload["ok"]:
            print("repoctl meta check: ok")
        else:
            print("repoctl meta check: problems found")
            for problem in problems:
                location = f" {problem.path}" if problem.path else ""
                print(f"[{problem.severity}] {problem.code}{location}: {problem.message}")
    return 1 if _has_errors(problems) else 0


def cmd_meta_init(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    target = _repo_target_from_args(root, args)
    with repoctl_lock(root):
        data = init_store(root, target=target)
    payload = {"ok": True, "command": "meta.init", "data": data, "problems": [], "warnings": []}
    if args.json:
        _json(payload)
    else:
        print(f"repoctl meta init: {data['created_count']} files created")
    return 0


def cmd_meta_status(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    target = _repo_target_from_args(root, args)
    files, problems, meta = meta_status(root, changed=args.changed, target=target)
    visible_files = files
    if not args.verbose and not args.include_excluded:
        visible_files = [file for file in visible_files if file.classification != "excluded"]
    data: dict[str, Any] = {**meta}
    if args.verbose or args.include_excluded:
        data["files"] = [file.to_dict() for file in visible_files]
    warnings = _metadata_coverage_warnings(meta)
    payload = {
        "ok": not _has_errors(problems),
        "command": "meta.status",
        "data": data,
        "problems": [problem.to_dict() for problem in problems],
        "warnings": warnings,
    }
    if args.json:
        _json(payload)
    else:
        if not visible_files:
            print("No eligible repo files found." if not args.changed else "No eligible changed repo files found.")
        summary = meta.get("summary", {})
        if summary:
            print(
                "repoctl meta status: "
                f"total={summary.get('total', 0)} "
                f"required={summary.get('annotation_required', 0)} "
                f"annotated={summary.get('annotated', 0)} "
                f"excluded={summary.get('excluded', 0)} "
                f"indexed_only={summary.get('indexed_only', 0)}"
            )
        for file in visible_files:
            marker = "required" if file.annotation_required else "optional"
            present = "present" if file.annotation_present else "missing"
            print(f"{file.path} area={file.area or '-'} topics={','.join(file.default_topics) or '-'} annotation={marker}/{present}")
    return 1 if _has_errors(problems) else 0


def _read_optional_file(path: str | None) -> str:
    if not path:
        return ""
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise RepoctlError(f"file cannot be read: {path}") from exc


def cmd_meta_show(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    target = _repo_target_from_args(root, args)
    data = show_annotation(root, args.path, target=target)
    payload = {"ok": True, "command": "meta.show", "data": data, "problems": [], "warnings": []}
    if args.json:
        _json(payload)
    else:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_meta_query(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    target = _repo_target_from_args(root, args)
    candidates, problems, meta = meta_query(root, role=args.role or "", topics=args.topic or [], area=args.area or "", effects=args.declared_effect or [], limit=args.limit, target=target)
    warnings = _metadata_coverage_warnings(meta)
    payload = {
        "ok": not _has_errors(problems),
        "command": "meta.query",
        "data": {**meta, "candidates": [candidate.to_dict() for candidate in candidates]},
        "problems": [problem.to_dict() for problem in problems],
        "warnings": warnings,
    }
    if args.json:
        _json(payload)
    else:
        for candidate in candidates:
            print(f"{candidate.score:03d} {candidate.path} [{', '.join(candidate.signals)}]")
    return 1 if _has_errors(problems) else 0


def cmd_meta_suggest(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    target = _repo_target_from_args(root, args)
    candidates, problems, meta = meta_suggest(root, text=args.text, limit=args.limit, target=target)
    warning = {
        "code": "suggestion_not_authoritative",
        "message": "meta suggest returns candidate files only; inspect files before creating or changing task scope",
    }
    payload = {
        "ok": not _has_errors(problems),
        "command": "meta.suggest",
        "data": {**meta, "candidates": [candidate.to_dict() for candidate in candidates]},
        "problems": [problem.to_dict() for problem in problems],
        "warnings": [warning, *_metadata_coverage_warnings(meta)],
    }
    if args.json:
        _json(payload)
    else:
        print(warning["message"])
        for candidate in candidates:
            print(f"{candidate.score:03d} {candidate.path} [{', '.join(candidate.signals)}]")
    return 1 if _has_errors(problems) else 0


def cmd_index_code(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    target = _repo_target_from_args(root, args)
    entries, problems, meta = build_code_index(root, changed=args.changed, limit=args.limit, target=target)
    warning = {
        "code": "index_not_authoritative",
        "message": "index code is read-only technical fact extraction; inspect files before changing task scope",
    }
    warnings = [warning]
    summary = meta.get("summary", {})
    if summary.get("truncated"):
        warnings.append(
            {
                "code": "index_truncated",
                "message": f"index code returned {summary.get('returned', 0)} of {summary.get('total', 0)} files; rerun with a higher --limit for complete output",
            }
        )
    payload = {
        "ok": not _has_errors(problems),
        "command": "index.code",
        "data": {**meta, "files": [entry.to_dict() for entry in entries]},
        "problems": [problem.to_dict() for problem in problems],
        "warnings": warnings,
    }
    if args.json:
        _json(payload)
    else:
        print(warning["message"])
        for entry in entries:
            print(f"{entry.path} language={entry.language} symbols={','.join(entry.symbols) or '-'} deps={','.join(entry.deps) or '-'}")
    return 1 if _has_errors(problems) else 0


def cmd_graph_build(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    target = evidence_target(root, repo_id=args.repo_id, workspace=getattr(args, "workspace", False))
    with repoctl_lock(root):
        snapshot, problems, meta = materialize_graph(root, target=target, rebuild=args.rebuild)
    summary = _graph_snapshot_summary(snapshot) if snapshot is not None else None
    data = {
        "repository": target.to_dict(),
        "summary": summary,
        "materialization": _compact_graph_materialization(meta.get("materialization", {})),
    }
    if args.full:
        data.update(meta)
        data["snapshot"] = snapshot.to_dict() if snapshot is not None else None
    payload = {
        "ok": snapshot is not None and not _has_errors(problems),
        "command": "graph.build",
        "data": data,
        "problems": [problem.to_dict() for problem in problems if problem.severity == "error"],
        "warnings": [
            *[problem.to_dict() for problem in problems if problem.severity == "warning"],
            {
                "code": "graph_not_authoritative",
                "message": "graph build materializes a derived index under .repoctl-state; source authorities remain product files, task receipts, and .repometa",
            }
        ],
    }
    if args.json:
        _json(payload, compact=not args.full)
    else:
        if snapshot is not None:
            print(f"graph snapshot {snapshot.snapshot_digest} repository={target.id} nodes={len(snapshot.nodes)} edges={len(snapshot.edges)}")
        for problem in problems:
            print(problem.message)
    return 1 if _has_errors(problems) else 0


def cmd_history_rebuild(args: argparse.Namespace) -> int:
    """Explicitly rebuild the completion catalogue from validated cold receipts."""

    root = find_workspace_root()
    layout = repo_layout(root)
    workspace_history = args.workspace or (not args.repo_id and not layout.targets)
    target = None if workspace_history else require_repo_target(root, repo_id=args.repo_id)
    repo_id = target.id if target is not None else ""
    with repoctl_lock(root):
        refresh = rebuild_completion_catalogue(root, repo_id)
    repository = target.to_dict() if target is not None else {
        "id": "",
        "path": ".",
        "identity_source": "workspace",
    }
    data = {
        "repository": repository,
        "mode": refresh.mode,
        "changed": refresh.changed,
        "ingested_count": refresh.ingested_count,
        "last_sequence": refresh.last_sequence,
        "last_event_id": refresh.last_event_id,
        "prefix_digest": refresh.prefix_digest,
        "checkpoint_path": refresh.checkpoint_path,
        "projection_path": refresh.projection_path,
    }
    payload = {
        "ok": True,
        "command": "history.rebuild",
        "data": data,
        "problems": [],
        "warnings": [
            {
                "code": "completion_catalogue_rebuild_scanned_cold_history",
                "message": "history rebuild is an explicit recovery operation that validates and scans all completion receipts for the selected repository",
            }
        ],
    }
    if args.json:
        _json(payload)
    else:
        print(
            f"completion history rebuilt repository={repo_id or 'workspace'} "
            f"events={refresh.ingested_count} checkpoint={refresh.checkpoint_path}"
        )
    return 0


def _graph_snapshot_summary(snapshot: Any) -> dict[str, Any]:
    node_counts: dict[str, int] = {}
    edge_counts: dict[str, int] = {}
    for node in snapshot.nodes:
        node_counts[node.kind] = node_counts.get(node.kind, 0) + 1
    for edge in snapshot.edges:
        edge_counts[edge.kind] = edge_counts.get(edge.kind, 0) + 1
    return {
        "repository": snapshot.repository,
        "snapshot_digest": snapshot.snapshot_digest,
        "schema_version": snapshot.schema_version,
        "source_count": len(snapshot.sources),
        "node_count": len(snapshot.nodes),
        "edge_count": len(snapshot.edges),
        "node_counts": dict(sorted(node_counts.items())),
        "edge_counts": dict(sorted(edge_counts.items())),
        "completeness": _compact_graph_completeness(snapshot.completeness),
        "index": _graph_index_summary(snapshot),
    }


def _graph_index_summary(snapshot: Any) -> dict[str, Any]:
    entries = [
        node.facts.get("index")
        for node in snapshot.nodes
        if node.kind == "file" and isinstance(node.facts.get("index"), dict)
    ]
    languages = {
        str(entry.get("language") or "")
        for entry in entries
        if str(entry.get("language") or "")
    }
    return {
        "total": len(entries),
        "ok": sum(1 for entry in entries if entry.get("parse_status") == "ok"),
        "skipped": sum(1 for entry in entries if entry.get("parse_status") == "skipped"),
        "parse_error": sum(1 for entry in entries if entry.get("parse_status") == "parse_error"),
        "languages": {
            language: sum(1 for entry in entries if entry.get("language") == language)
            for language in sorted(languages)
        },
    }


def _compact_graph_materialization(materialization: Any) -> dict[str, Any]:
    if not isinstance(materialization, dict):
        return {}
    updated_paths = materialization.get("updated_paths") if isinstance(materialization.get("updated_paths"), dict) else {}
    semantic_paths = {
        str(path)
        for paths in updated_paths.values()
        if isinstance(paths, list)
        for path in paths
        if str(path)
    }
    code_index = materialization.get("code_index") if isinstance(materialization.get("code_index"), dict) else {}
    evidence = materialization.get("evidence") if isinstance(materialization.get("evidence"), dict) else {}
    return {
        "status": materialization.get("status", ""),
        "input_digest": materialization.get("input_digest", ""),
        "reused_provider_count": len(materialization.get("reused_providers", [])) if isinstance(materialization.get("reused_providers"), list) else 0,
        "updated_provider_count": len(materialization.get("updated_providers", [])) if isinstance(materialization.get("updated_providers"), list) else 0,
        "semantic_updated_path_count": len(semantic_paths),
        "code_index": {
            "full_reindex": bool(code_index.get("full_reindex")),
            "changed_path_count": len(code_index.get("changed_paths", [])) if isinstance(code_index.get("changed_paths"), list) else 0,
        },
        "evidence": {
            "status": evidence.get("status", ""),
            "updated_path_count": len(evidence.get("updated_paths", [])) if isinstance(evidence.get("updated_paths"), list) else 0,
        },
    }


def _graph_candidate_actions(result: dict[str, Any] | None, *, repo_id: str) -> list[dict[str, str]]:
    if not isinstance(result, dict) or result.get("query_status") != "ambiguous":
        return []
    query = result.get("query") if isinstance(result.get("query"), dict) else {}
    query_type = str(query.get("type") or "")
    flag = {
        "file": "--file",
        "impact_file": "--impact-file",
        "symbol": "--symbol",
        "callers": "--callers-of",
        "callees": "--callees-of",
        "impact_symbol": "--impact-symbol",
    }.get(query_type)
    if not flag:
        return []
    candidates = result.get("candidates") if isinstance(result.get("candidates"), list) else []
    candidate_paths = {
        str(candidate.get("path") or "")
        for candidate in candidates
        if isinstance(candidate, dict)
    }
    actions: list[dict[str, str]] = []
    for candidate in candidates:
        path = str(candidate.get("path") or "") if isinstance(candidate, dict) else ""
        if not path:
            continue
        workspace_path = str(candidate.get("workspace_path") or path)
        repository_path = workspace_path[: -len(path)].rstrip("/") if workspace_path.endswith(path) else ""
        selector = workspace_path if repository_path and path.startswith(f"{repository_path}/") and path[len(repository_path) + 1 :] in candidate_paths else path
        if query_type in {"file", "impact_file"}:
            command = f"{repoctl_command_prefix()} graph query --repo-id {shlex.quote(repo_id)} {flag} {shlex.quote(selector)}"
            if query_type == "impact_file" and query.get("depth"):
                command += f" --depth {shlex.quote(str(query['depth']))}"
        else:
            symbol = str(query.get("symbol") or "")
            if not symbol:
                continue
            command = f"{repoctl_command_prefix()} graph query --repo-id {shlex.quote(repo_id)} {flag} {shlex.quote(symbol)} --in-file {shlex.quote(selector)}"
            if query_type == "impact_symbol" and query.get("depth"):
                command += f" --depth {shlex.quote(str(query['depth']))}"
        actions.append(
            {
                "label": f"Replay Graph query for {workspace_path}",
                "command": f"{command} --json",
            }
        )
    if actions:
        return actions
    for match in (result.get("matches") if isinstance(result.get("matches"), list) else []):
        if not isinstance(match, dict):
            continue
        selector = str(match.get("qualified_name") or match.get("name") or "")
        path = str(match.get("path") or "")
        if not selector:
            continue
        command = f"{repoctl_command_prefix()} graph query --repo-id {shlex.quote(repo_id)} {flag} {shlex.quote(selector)}"
        if path:
            command += f" --in-file {shlex.quote(path)}"
        actions.append({"label": f"Replay Graph query for {selector}", "command": f"{command} --json"})
    return actions



def cmd_graph_workflow(args: argparse.Namespace) -> int:
    """Navigate a current code path from HTTP route or symbol to relevant tests."""
    root = find_workspace_root()
    target = evidence_target(root, repo_id=args.repo_id, workspace=False)
    snapshot, admission_problems, meta = load_materialized_graph(root, target=target)
    if snapshot is None:
        payload = {
            "ok": False, "command": "graph.workflow",
            "data": {"result": None, **meta},
            "problems": [problem.to_dict() for problem in admission_problems],
            "warnings": [],
        }
        _json(payload) if args.json else print("Graph snapshot unavailable; build it before workflow navigation")
        return 1
    freshness, freshness_problems = graph_materialization_freshness(root, target=target, snapshot=snapshot)
    fatal = [problem for problem in freshness_problems if problem.severity == "error"]
    if fatal:
        payload = {
            "ok": False, "command": "graph.workflow",
            "data": {"result": None, "repository": target.to_dict(), "materialization": meta.get("materialization", {})},
            "problems": [problem.to_dict() for problem in fatal], "warnings": [],
        }
        _json(payload) if args.json else print("Graph repository freshness cannot be observed")
        return 1
    result = query_graph_workflow(
        snapshot, root=root, target=target,
        route=args.route or "", symbol=args.symbol or "", in_file=args.in_file or "",
        freshness=freshness,
    )
    status = result.get("status")
    payload = {
        "ok": status in {"found", "partial", "not_found"},
        "command": "graph.workflow",
        "data": {
            "result": result, "query_status": status, "repository": target.to_dict(),
            "materialization": meta.get("materialization", {}),
            "freshness": freshness if args.full else compact_graph_freshness(freshness),
        },
        "problems": ([{"code": "graph_workflow_invalid", "message": result.get("problem", "invalid workflow query")}] if status == "invalid" else []),
        "warnings": [
            *[problem.to_dict() for problem in admission_problems if problem.severity == "warning"],
            *[problem.to_dict() for problem in freshness_problems if problem.severity == "warning"],
            *[{"code": "graph_workflow_partial", "message": message} for message in result.get("warnings", [])],
        ],
        "next_actions": ([{"label": "Refresh Graph relations", "command": f"{repoctl_command_prefix()} graph build --repo-id {target.id} --json"}]
                         if freshness.get("status") != "current" else []),
    }
    if args.json:
        _json(payload)
    else:
        print(f"graph workflow status={status}")
        for stage, items in (result.get("stages") or {}).items():
            for item in items:
                print(f"{stage}: {item['path']} ({item['relation']}: {item['evidence']})")
        for warning in result.get("warnings", []):
            print(f"warning: {warning}")
    return 0 if payload["ok"] else 1



def cmd_graph_workflow_benchmark(args: argparse.Namespace) -> int:
    """Compare observable work-path stages to a bounded fixture of source paths."""
    root = find_workspace_root()
    fixture = Path(args.fixture)
    fixture = fixture if fixture.is_absolute() else root / fixture
    try:
        if not fixture.is_file() or fixture.stat().st_size > 128 * 1024:
            raise ValueError("fixture absent or oversized")
        document = json.loads(fixture.read_text(encoding="utf-8"))
        if document.get("schema") != "repoctl.graph.workflow-benchmark" or not isinstance(document.get("cases"), list):
            raise ValueError("invalid benchmark fixture schema")
        cases = [case for case in document["cases"] if isinstance(case, dict) and case.get("id") == args.case_id]
        if len(cases) != 1 or not isinstance(cases[0].get("selector"), dict):
            raise ValueError("benchmark case is missing, duplicate, or malformed")
    except (OSError, ValueError, UnicodeError, json.JSONDecodeError) as exc:
        raise RepoctlError(f"Graph benchmark fixture cannot be read: {exc}", code="graph_benchmark_fixture_invalid") from exc
    case = cases[0]
    target = evidence_target(root, repo_id=args.repo_id or str(case.get("repo_id") or ""), workspace=False)
    snapshot, admission, meta = load_materialized_graph(root, target=target)
    if snapshot is None:
        payload = {"ok": False, "command": "graph.workflow-benchmark", "data": {"case_id": args.case_id, **meta},
                   "problems": [problem.to_dict() for problem in admission], "warnings": []}
        _json(payload) if args.json else print("Graph snapshot unavailable")
        return 1
    freshness, freshness_problems = graph_materialization_freshness(root, target=target, snapshot=snapshot)
    if any(problem.severity == "error" for problem in freshness_problems):
        payload = {"ok": False, "command": "graph.workflow-benchmark", "data": {"case_id": args.case_id},
                   "problems": [problem.to_dict() for problem in freshness_problems if problem.severity == "error"], "warnings": []}
        _json(payload) if args.json else print("Graph freshness unavailable")
        return 1
    selector = case["selector"]
    refresh_evidence: dict[str, Any] | None = None
    if getattr(args, "verify_refresh", False):
        if "refresh" not in (case.get("required_stages") or []):
            raise RepoctlError(
                "--verify-refresh requires an explicitly expected refresh stage",
                code="graph_benchmark_refresh_not_required",
            )
        selector_file = str(selector.get("in_file") or "")
        before_status = str(freshness.get("status") or "unknown")
        changed_paths = {
            str(path) for path in (freshness.get("changed_paths") or [])
            if isinstance(path, str)
        }
        stale_paths = {
            str(path) for path in (freshness.get("stale_paths") or [])
            if isinstance(path, str)
        }
        source_changed = bool(
            selector_file and (selector_file in changed_paths or selector_file in stale_paths)
        )
        before_digest = snapshot.snapshot_digest
        refresh_evidence = {
            "status": "not_evaluated",
            "source_rechecked": False,
            "source_path": selector_file,
            "before_status": before_status,
            "before_snapshot_digest": before_digest,
            "mutates_derived_graph_only": False,
        }
        if before_status == "stale" and source_changed:
            # This flag explicitly rebuilds only the selected workspace's
            # ignored derived Graph cache; product source remains read-only.
            rebuilt, rebuild_problems, rebuild_meta = materialize_graph(
                root, target=target, rebuild=True,
            )
            refresh_evidence["mutates_derived_graph_only"] = True
            fatal_rebuild = [p for p in rebuild_problems if p.severity == "error"]
            if rebuilt is None or fatal_rebuild:
                payload = {
                    "ok": False, "command": "graph.workflow-benchmark",
                    "data": {"case_id": args.case_id, "refresh": refresh_evidence},
                    "problems": [p.to_dict() for p in fatal_rebuild] or [{
                        "code": "graph_benchmark_refresh_failed",
                        "message": "explicit Graph rebuild did not produce a valid snapshot",
                    }], "warnings": [],
                }
                _json(payload) if args.json else print("Graph refresh failed")
                return 1
            after_fresh, after_problems = graph_materialization_freshness(
                root, target=target, snapshot=rebuilt,
            )
            if any(p.severity == "error" for p in after_problems):
                payload = {
                    "ok": False, "command": "graph.workflow-benchmark",
                    "data": {"case_id": args.case_id, "refresh": refresh_evidence},
                    "problems": [p.to_dict() for p in after_problems if p.severity == "error"],
                    "warnings": [],
                }
                _json(payload) if args.json else print("Graph refresh verification failed")
                return 1
            verified = bool(
                str(after_fresh.get("status") or "") == "current"
                and rebuilt.snapshot_digest != before_digest
                and source_changed
            )
            refresh_evidence.update({
                "status": "current" if verified else "not_verified",
                "source_rechecked": verified,
                "after_status": str(after_fresh.get("status") or "unknown"),
                "after_snapshot_digest": rebuilt.snapshot_digest,
                "changed_source_paths": sorted(changed_paths),
            })
            snapshot, freshness, meta = rebuilt, after_fresh, rebuild_meta
    result = query_graph_workflow(snapshot, root=root, target=target, route=str(selector.get("route") or ""),
                                  symbol=str(selector.get("symbol") or ""), in_file=str(selector.get("in_file") or ""),
                                  freshness=freshness)
    if refresh_evidence is not None:
        result["refresh"] = refresh_evidence
    measurement = evaluate_workflow_benchmark(result, case)
    min_recall = args.min_path_recall
    gated = min_recall is not None
    passed = bool(measurement["task_navigation_complete"]) and (not gated or (measurement["path_recall"] is not None and measurement["path_recall"] >= min_recall))
    payload = {
        "ok": bool(passed and measurement["status_expected"]),
        "command": "graph.workflow-benchmark",
        "data": {"benchmark": measurement, "repository": target.to_dict(),
                 "freshness": compact_graph_freshness(freshness), "materialization": meta.get("materialization", {}),
                 "refresh": refresh_evidence},
        "problems": ([] if passed and measurement["status_expected"] else [{
            "code": "graph_workflow_benchmark_missed_expected_paths",
            "message": "required stage, precision, first anchor, or recall has not met the work-path fixture",
        }]),
        "warnings": [
            *[problem.to_dict() for problem in admission if problem.severity == "warning"],
            *[problem.to_dict() for problem in freshness_problems if problem.severity == "warning"],
            {"code": "graph_workflow_benchmark_source_only", "message": "measures navigation path recall, not test execution or correctness"},
        ],
    }
    if args.json:
        _json(payload)
    else:
        print(f"graph workflow benchmark {args.case_id}: path_recall={measurement['path_recall']} confirmed_recall={measurement['confirmed_path_recall']} status={measurement['query_status']}")
    return 0 if payload["ok"] else 1


def cmd_graph_query(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    target = evidence_target(root, repo_id=args.repo_id, workspace=getattr(args, "workspace", False))
    snapshot, build_problems, meta = load_materialized_graph(root, target=target)
    if snapshot is None or _has_errors(build_problems):
        payload = {
            "ok": False,
            "command": "graph.query",
            "data": {"result": None, **meta},
            "problems": [problem.to_dict() for problem in build_problems],
            "warnings": [],
        }
        if not args.json:
            observe_envelope(payload)
        if args.json:
            _json(payload, compact=not args.full)
        else:
            for problem in build_problems:
                print(problem.message)
        return 1 if _has_errors(build_problems) else 0

    freshness, freshness_problems = graph_materialization_freshness(root, target=target, snapshot=snapshot)
    freshness_errors = [problem for problem in freshness_problems if problem.severity == "error"]
    stale_paths = graph_stale_paths(freshness)
    if freshness_errors:
        result, query_problems = None, freshness_errors
    else:
        result, query_problems = query_graph(
            snapshot,
            root=root,
            file=args.file or "",
            topic=args.topic or "",
            import_ref=args.import_ref or "",
            symbol=args.symbol or "",
            callers_of=args.callers_of or "",
            callees_of=args.callees_of or "",
            impact_file=args.impact_file or "",
            impact_symbol=args.impact_symbol or "",
            task=args.task or "",
            artifact=args.artifact or "",
            in_file=args.in_file or "",
            depth=args.depth,
            stale_paths=stale_paths,
        )
    query_status = str((result or {}).get("query_status") or "unavailable")
    outcome_ok = query_status in {"found", "not_found"}
    compact_result = _compact_graph_query_result(result, freshness=freshness) if result is not None else None
    result_data = result if args.full or result is None else compact_result
    completeness = result.get("completeness", snapshot.completeness) if result is not None else snapshot.completeness
    result_warnings = result.get("warnings", []) if isinstance(result, dict) and isinstance(result.get("warnings"), list) else []
    freshness_data = freshness if args.full else compact_graph_freshness(freshness)
    stale_warning: dict[str, Any] = {
        "code": "graph_snapshot_stale",
        "message": "materialized Graph does not match current source or workspace evidence; run repoctl graph build before relying on changed relations",
    }
    if args.full:
        stale_warning["changed_path_count"] = int(freshness.get("changed_path_count") or 0)
        stale_warning["changed_root_path_count"] = int(freshness.get("changed_root_path_count") or 0)
        stale_warning["changed_paths"] = freshness.get("changed_paths", [])
        stale_warning["stale_path_count"] = int(freshness.get("stale_path_count") or 0)
        stale_warning["stale_paths"] = freshness.get("stale_paths", [])
        stale_warning["changed_root_paths"] = freshness.get("changed_root_paths", [])
    payload = {
        "ok": result is not None and outcome_ok and not _has_errors(query_problems),
        "command": "graph.query",
        "data": {
            "result": result_data,
            "query_status": query_status,
            "completeness": completeness if args.full else _compact_graph_completeness(completeness),
            "repository": target.to_dict(),
            "snapshot_digest": snapshot.snapshot_digest,
            "freshness": freshness_data,
            "materialization": meta.get("materialization", {}),
        },
        "problems": [problem.to_dict() for problem in query_problems],
        "warnings": [
            *[problem.to_dict() for problem in build_problems if problem.severity == "warning"],
            *[problem.to_dict() for problem in freshness_problems if problem.severity == "warning"],
            *(
                result_warnings
                if args.full
                else [
                    *_compact_graph_query_warnings(completeness),
                    *[
                        warning
                        for warning in result_warnings
                        if _problem_code(warning) in COMPLETION_CATALOGUE_UNAVAILABLE_CODES
                    ],
                ]
            ),
            *(
                [
                    stale_warning
                ]
                if freshness.get("status") == "stale"
                else []
            ),
            {
                "code": "graph_not_authoritative",
                "message": "graph query reads the materialized derived index; inspect source files before changing task scope",
            }
        ],
    }
    payload["next_actions"] = [
        *_graph_candidate_actions(result, repo_id=target.id),
        *_next_actions_for_problems([*payload["problems"], *payload["warnings"]], data=payload["data"]),
    ]
    if not args.json:
        observe_envelope(payload)
    if args.json:
        _json(payload, compact=not args.full)
    else:
        if result is not None:
            print(f"graph query {result['query']} matches={len(result.get('matches', []))} paths={len(result.get('paths', []))} nodes={len(result['nodes'])} edges={len(result['edges'])}")
            for match in result.get("matches", [])[:10]:
                label = match.get("qualified_name") or match.get("path") or match.get("raw_import") or match.get("topic") or match.get("id")
                location = match.get("path") or ""
                print(f"match {label} {location}".rstrip())
            for path in result.get("paths", [])[:20]:
                source = path.get("from", {})
                target_node = path.get("to", {})
                source_label = source.get("qualified_name") or source.get("path") or source.get("id")
                target_label = target_node.get("qualified_name") or target_node.get("path") or target_node.get("id")
                print(f"path {source_label} --{path.get('edge')}--> {target_label} ({path.get('reason')})")
            for candidate in result.get("relationship_candidates", [])[:5]:
                source = candidate.get("source") if isinstance(candidate, dict) and isinstance(candidate.get("source"), dict) else {}
                runtime_identity = source.get("runtime_identity") if isinstance(source.get("runtime_identity"), dict) else {}
                resolution = candidate.get("resolution") if isinstance(candidate, dict) and isinstance(candidate.get("resolution"), dict) else {}
                targets = candidate.get("targets") if isinstance(candidate, dict) and isinstance(candidate.get("targets"), list) else []
                target_labels = [str(target.get("path") or "") for target in targets if isinstance(target, dict) and str(target.get("path") or "")]
                print(
                    f"candidate {source.get('path', '')} rpc={runtime_identity.get('value', '')} "
                    f"targets={','.join(target_labels)} reason={resolution.get('reason_code', '')}"
                )
        for problem in query_problems:
            print(problem.message)
    return 1 if _has_errors(query_problems) or query_status in {"unsupported", "unavailable"} else 0


def _compact_graph_query_result(result: dict[str, Any], *, freshness: dict[str, Any] | None = None) -> dict[str, Any]:
    nodes = result.get("nodes") if isinstance(result.get("nodes"), list) else []
    edges = result.get("edges") if isinstance(result.get("edges"), list) else []
    matches = result.get("matches") if isinstance(result.get("matches"), list) else []
    paths = result.get("paths") if isinstance(result.get("paths"), list) else []
    candidates = result.get("candidates") if isinstance(result.get("candidates"), list) else []
    continuations = result.get("continuations") if isinstance(result.get("continuations"), list) else []
    relationship_candidate_projection = compact_relationship_candidates(result.get("relationship_candidates"))
    node_summaries = {
        str(node.get("id") or ""): _compact_graph_node(node, include_id=False)
        for node in nodes
        if isinstance(node, dict) and str(node.get("id") or "")
    }
    query_intent = _graph_query_intent(result.get("query"))
    displayed_matches = [match for match in matches[:3] if isinstance(match, dict)]
    match_keys = {
        key
        for match in displayed_matches
        if (key := _graph_summary_selector_key(match)) is not None
    }
    continuation_by_key = _compact_graph_continuation_index(continuations)
    ordered_paths = _dedupe_compact_graph_paths(
        sorted(
            [path for path in paths if isinstance(path, dict)],
            key=lambda path: _compact_graph_path_key(path, query_intent=query_intent),
        )
    )
    selected_paths, selected_continuation_keys = _select_compact_graph_paths(
        ordered_paths,
        continuation_by_key=continuation_by_key,
        match_keys=match_keys,
        path_limit=3,
        continuation_limit=3,
    )
    completeness = result.get("completeness") if isinstance(result.get("completeness"), dict) else {}
    displayed_paths = [_compact_graph_path(path, completeness=completeness, freshness=freshness or {}) for path in selected_paths]
    relation_edges = [
        edge
        for edge in edges
        if isinstance(edge, dict) and str(edge.get("kind") or "") not in {"DEFINES", "ANCHORS"}
    ]
    relation_edges.sort(key=lambda edge: _compact_graph_relation_key(edge, query_intent=query_intent))
    relation_edges = _dedupe_compact_graph_edges(relation_edges)
    selected_relations: list[dict[str, Any]] = []
    if not displayed_paths:
        selected_relations, selected_continuation_keys = _select_compact_graph_relations(
            relation_edges,
            node_summaries=node_summaries,
            continuation_by_key=continuation_by_key,
            match_keys=match_keys,
            relation_limit=3,
            continuation_limit=3,
        )
    for key in sorted(match_keys):
        if len(selected_continuation_keys) >= 3:
            break
        if key in continuation_by_key and key not in selected_continuation_keys:
            selected_continuation_keys.append(key)
    displayed_continuations = _compact_graph_continuations(
        selected_continuation_keys,
        continuation_by_key=continuation_by_key,
    )
    displayed_relations = [
        _compact_graph_relation(edge, node_summaries, completeness=completeness, freshness=freshness or {})
        for edge in selected_relations
    ]
    compact = {
        "query": result.get("query", {}),
        "query_status": result.get("query_status", "unavailable"),
        "result_digest": result.get("result_digest", ""),
        "matches": displayed_matches[:3],
        "candidates": [candidate for candidate in candidates[:3] if isinstance(candidate, dict)],
        "relationship_candidates": relationship_candidate_projection["items"],
        "relationship_candidate_count": relationship_candidate_projection["total_count"],
        "relationship_candidates_truncated": relationship_candidate_projection["truncated"],
        "component_crossings": [
            crossing
            for crossing in result.get("component_crossings", [])[:3]
            if isinstance(crossing, dict)
        ],
        "component_crossing_count": int(result.get("component_crossing_count") or 0),
        "component_crossings_truncated": bool(result.get("component_crossings_truncated"))
        or int(result.get("component_crossing_count") or 0) > 3,
        "paths": displayed_paths,
        "path_count": len(ordered_paths),
        "paths_truncated": len(displayed_paths) < len(ordered_paths),
        "continuations": displayed_continuations,
    }
    if not compact["paths"]:
        compact["relations"] = displayed_relations
    return compact


_GRAPH_QUERY_INTENT_BY_TYPE = {
    "file": GraphQueryIntent.FILE,
    "impact_file": GraphQueryIntent.FILE,
    "symbol": GraphQueryIntent.SYMBOL,
    "callers_of": GraphQueryIntent.SYMBOL,
    "callees_of": GraphQueryIntent.SYMBOL,
    "impact_symbol": GraphQueryIntent.SYMBOL,
    "task": GraphQueryIntent.TASK,
    "artifact": GraphQueryIntent.TASK,
}

_GRAPH_RELATION_ORDER = {
    GraphQueryIntent.FILE: (
        "TESTS_FILE",
        "IMPORTS_FILE",
        STRUCTURED_EDGE_KIND,
        "KNOWLEDGE_APPLIES_TO",
        "TASK_CHANGED_FILE",
        "TASK_VERIFIED_BY",
        "KNOWLEDGE_SOURCED_FROM",
        "CALLS",
        "TASK_RECORDED_CHANGE",
        "CHANGE_AFFECTED_FILE",
        "RESOLVES_TO",
        "DECLARES_IMPORT",
        "HAS_TOPIC",
        "CONTAINS",
    ),
    GraphQueryIntent.SYMBOL: (
        "CALLS",
        "TESTS_FILE",
        "IMPORTS_FILE",
        STRUCTURED_EDGE_KIND,
        "KNOWLEDGE_APPLIES_TO",
        "TASK_CHANGED_FILE",
        "TASK_VERIFIED_BY",
        "KNOWLEDGE_SOURCED_FROM",
        "TASK_RECORDED_CHANGE",
        "CHANGE_AFFECTED_FILE",
        "RESOLVES_TO",
        "DECLARES_IMPORT",
        "HAS_TOPIC",
        "CONTAINS",
    ),
    GraphQueryIntent.TASK: (
        "TASK_VERIFIED_BY",
        "TASK_CHANGED_FILE",
        "TASK_RECORDED_CHANGE",
        "CHANGE_AFFECTED_FILE",
        "KNOWLEDGE_SOURCED_FROM",
        "KNOWLEDGE_APPLIES_TO",
        "TESTS_FILE",
        "IMPORTS_FILE",
        STRUCTURED_EDGE_KIND,
        "CALLS",
        "RESOLVES_TO",
        "DECLARES_IMPORT",
        "HAS_TOPIC",
        "CONTAINS",
    ),
    GraphQueryIntent.GENERIC: (
        "RESOLVES_TO",
        "DECLARES_IMPORT",
        STRUCTURED_EDGE_KIND,
        "HAS_TOPIC",
        "CONTAINS",
        "TESTS_FILE",
        "IMPORTS_FILE",
        "CALLS",
        "KNOWLEDGE_APPLIES_TO",
        "TASK_VERIFIED_BY",
        "TASK_CHANGED_FILE",
        "KNOWLEDGE_SOURCED_FROM",
        "TASK_RECORDED_CHANGE",
        "CHANGE_AFFECTED_FILE",
    ),
}


def _graph_query_intent(query: Any) -> GraphQueryIntent:
    if not isinstance(query, dict):
        return GraphQueryIntent.GENERIC
    return _GRAPH_QUERY_INTENT_BY_TYPE.get(str(query.get("type") or ""), GraphQueryIntent.GENERIC)


def _graph_relation_priority(kind: str, *, query_intent: GraphQueryIntent) -> int:
    order = _GRAPH_RELATION_ORDER[query_intent]
    try:
        return order.index(kind)
    except ValueError:
        return len(order)


def _compact_graph_path_key(path: dict[str, Any], *, query_intent: GraphQueryIntent) -> tuple[int, str, str, str]:
    edge = str(path.get("edge") or "")
    return (
        _graph_relation_priority(edge, query_intent=query_intent),
        edge,
        str(path.get("from") or ""),
        str(path.get("to") or ""),
    )


def _compact_graph_continuation_index(continuations: list[Any]) -> dict[tuple[str, str, str], dict[str, Any]]:
    by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    for item in continuations:
        if not isinstance(item, dict):
            continue
        key = _graph_selector_key(item.get("selector"))
        if key is not None and key not in by_key:
            by_key[key] = item
    return by_key


def _graph_relation_endpoints(item: dict[str, Any]) -> tuple[str, str]:
    def identity(value: Any) -> str:
        if isinstance(value, dict):
            return str(value.get("id") or _graph_summary_selector_key(value) or "")
        return str(value or "")

    return identity(item.get("from")), identity(item.get("to"))


def _dedupe_compact_graph_paths(paths: list[dict[str, Any]]) -> list[dict[str, Any]]:
    direct_test_endpoints = {
        _graph_relation_endpoints(path)
        for path in paths
        if str(path.get("edge") or "") == "TESTS_FILE"
    }
    selected: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for path in paths:
        edge = str(path.get("edge") or "")
        endpoints = _graph_relation_endpoints(path)
        if edge == "IMPORTS_FILE" and endpoints in direct_test_endpoints:
            continue
        key = (edge, *endpoints)
        if key not in seen:
            seen.add(key)
            selected.append(path)
    return selected


def _dedupe_compact_graph_edges(edges: list[dict[str, Any]]) -> list[dict[str, Any]]:
    direct_test_endpoints = {
        (str(edge.get("from") or ""), str(edge.get("to") or ""))
        for edge in edges
        if str(edge.get("kind") or "") == "TESTS_FILE"
    }
    selected: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for edge in edges:
        kind = str(edge.get("kind") or "")
        endpoints = (str(edge.get("from") or ""), str(edge.get("to") or ""))
        if kind == "IMPORTS_FILE" and endpoints in direct_test_endpoints:
            continue
        key = (kind, *endpoints)
        if key not in seen:
            seen.add(key)
            selected.append(edge)
    return selected


def _relation_continuation_keys(
    endpoints: list[Any],
    *,
    continuation_by_key: dict[tuple[str, str, str], dict[str, Any]],
    match_keys: set[tuple[str, str, str]],
) -> list[tuple[str, str, str]] | None:
    keys: list[tuple[str, str, str]] = []
    for endpoint in endpoints:
        if not isinstance(endpoint, dict):
            continue
        key = _graph_summary_selector_key(endpoint)
        if key is None:
            return None
        if key in match_keys:
            continue
        if key not in continuation_by_key:
            return None
        if key not in keys:
            keys.append(key)
    return keys


def _select_compact_graph_paths(
    paths: list[dict[str, Any]],
    *,
    continuation_by_key: dict[tuple[str, str, str], dict[str, Any]],
    match_keys: set[tuple[str, str, str]],
    path_limit: int,
    continuation_limit: int,
) -> tuple[list[dict[str, Any]], list[tuple[str, str, str]]]:
    selected_paths: list[dict[str, Any]] = []
    selected_keys: list[tuple[str, str, str]] = []
    for path in paths:
        keys = _relation_continuation_keys(
            [path.get("from"), path.get("to")],
            continuation_by_key=continuation_by_key,
            match_keys=match_keys,
        )
        if keys is None:
            continue
        new_keys = [key for key in keys if key not in selected_keys]
        if len(selected_keys) + len(new_keys) > continuation_limit:
            continue
        selected_paths.append(path)
        selected_keys.extend(new_keys)
        if len(selected_paths) >= path_limit:
            break
    return selected_paths, selected_keys


def _select_compact_graph_relations(
    edges: list[dict[str, Any]],
    *,
    node_summaries: dict[str, dict[str, Any]],
    continuation_by_key: dict[tuple[str, str, str], dict[str, Any]],
    match_keys: set[tuple[str, str, str]],
    relation_limit: int,
    continuation_limit: int,
) -> tuple[list[dict[str, Any]], list[tuple[str, str, str]]]:
    selected_edges: list[dict[str, Any]] = []
    selected_keys: list[tuple[str, str, str]] = []
    for edge in edges:
        endpoints = [
            node_summaries.get(str(edge.get("from") or ""), {}),
            node_summaries.get(str(edge.get("to") or ""), {}),
        ]
        keys = _relation_continuation_keys(
            endpoints,
            continuation_by_key=continuation_by_key,
            match_keys=match_keys,
        )
        if keys is None:
            continue
        new_keys = [key for key in keys if key not in selected_keys]
        if len(selected_keys) + len(new_keys) > continuation_limit:
            continue
        selected_edges.append(edge)
        selected_keys.extend(new_keys)
        if len(selected_edges) >= relation_limit:
            break
    return selected_edges, selected_keys


def _compact_graph_continuations(
    keys: list[tuple[str, str, str]],
    *,
    continuation_by_key: dict[tuple[str, str, str], dict[str, Any]],
) -> list[dict[str, Any]]:
    return [
        {
            "selector": continuation_by_key[key].get("selector", {}),
            "query_types": continuation_by_key[key].get("query_types", []),
            "actions": continuation_by_key[key].get("actions", []),
        }
        for key in keys
    ]


def _compact_graph_relation_key(edge: dict[str, Any], *, query_intent: GraphQueryIntent) -> tuple[int, str, str, str]:
    kind = str(edge.get("kind") or "")
    return (
        _graph_relation_priority(kind, query_intent=query_intent),
        kind,
        str(edge.get("from") or ""),
        str(edge.get("to") or ""),
    )


def _graph_selector_key(selector: Any) -> tuple[str, str, str] | None:
    if not isinstance(selector, dict):
        return None
    kind = str(selector.get("kind") or "")
    value = str(selector.get("value") or "")
    if not kind or not value:
        return None
    return kind, value, str(selector.get("in_file") or "")


def _graph_summary_selector_key(summary: dict[str, Any]) -> tuple[str, str, str] | None:
    kind = str(summary.get("kind") or "")
    if kind == "file":
        selector = {"kind": "file", "value": summary.get("path")}
    elif kind == "symbol":
        selector = {
            "kind": "symbol",
            "value": summary.get("qualified_name") or summary.get("name"),
            "in_file": summary.get("path"),
        }
    elif kind == "import_ref":
        selector = {"kind": "import", "value": summary.get("raw_import")}
    elif kind == "topic":
        selector = {"kind": "topic", "value": summary.get("topic")}
    elif kind in {"task", "change_event"}:
        selector = {"kind": "task", "value": summary.get("task_id")}
    elif kind == "artifact":
        selector = {"kind": "document", "value": summary.get("path")}
    elif kind == "document":
        selector = {"kind": "document", "value": summary.get("path")}
    elif kind == "knowledge":
        selector = {"kind": "knowledge_record", "value": summary.get("record_id")}
    else:
        return None
    return _graph_selector_key(selector)


def _compact_graph_node(node: dict[str, Any], *, include_id: bool = True) -> dict[str, Any]:
    summary: dict[str, Any] = {"kind": node.get("kind", "")}
    if include_id:
        summary["id"] = node.get("id", "")
    identity = node.get("identity") if isinstance(node.get("identity"), dict) else {}
    facts = node.get("facts") if isinstance(node.get("facts"), dict) else {}
    provider = facts.get("provider") if isinstance(facts.get("provider"), dict) else {}
    for key, value in (
        ("path", identity.get("path")),
        ("task_id", identity.get("task_id")),
        ("raw_import", identity.get("raw_import")),
        ("topic", identity.get("topic")),
        ("name", provider.get("name")),
        ("qualified_name", provider.get("qualified_name")),
        ("symbol_kind", provider.get("kind")),
        ("record_id", identity.get("record_id")),
        ("status", (facts.get("record") or {}).get("status") if isinstance(facts.get("record"), dict) else None),
        ("knowledge_kind", (facts.get("record") or {}).get("kind") if isinstance(facts.get("record"), dict) else None),
    ):
        if value not in (None, ""):
            summary[key] = value
    return summary


def _compact_graph_path(path: dict[str, Any], *, completeness: dict[str, Any], freshness: dict[str, Any]) -> dict[str, Any]:
    compact = dict(path)
    for key in ("from", "to"):
        endpoint = compact.get(key)
        if isinstance(endpoint, dict):
            compact[key] = {name: value for name, value in endpoint.items() if name != "id"}
    source = compact.get("source") if isinstance(compact.get("source"), dict) else {}
    compact["evidence"] = _compact_relation_evidence(
        edge=str(compact.get("edge") or ""),
        assertion=str(source.get("assertion") or ""),
        provider=str(source.get("provider") or ""),
        facts=source.get("facts") if isinstance(source.get("facts"), dict) else {},
        endpoints=[compact.get("from"), compact.get("to")],
        completeness=completeness,
        freshness=freshness,
    )
    compact.pop("source", None)
    return compact


def _compact_graph_relation(
    edge: dict[str, Any],
    nodes: dict[str, dict[str, Any]],
    *,
    completeness: dict[str, Any],
    freshness: dict[str, Any],
) -> dict[str, Any]:
    source_node = nodes.get(str(edge.get("from") or ""), {"id": edge.get("from", "")})
    target_node = nodes.get(str(edge.get("to") or ""), {"id": edge.get("to", "")})
    relation: dict[str, Any] = {
        "from": source_node,
        "edge": edge.get("kind", ""),
        "to": target_node,
        "evidence": _compact_relation_evidence(
            edge=str(edge.get("kind") or ""),
            assertion=str(edge.get("assertion") or ""),
            provider=str(edge.get("source") or ""),
            facts=edge.get("facts") if isinstance(edge.get("facts"), dict) else {},
            endpoints=[source_node, target_node],
            completeness=completeness,
            freshness=freshness,
        ),
    }
    if isinstance(edge.get("facts"), dict) and edge["facts"]:
        relation["facts"] = edge["facts"]
    return relation


def _compact_relation_evidence(
    *,
    edge: str,
    assertion: str,
    provider: str,
    facts: dict[str, Any],
    endpoints: list[Any],
    completeness: dict[str, Any],
    freshness: dict[str, Any],
) -> dict[str, Any]:
    capability_by_edge = {
        "CALLS": "calls",
        "DECLARES_IMPORT": "imports",
        "IMPORTS_FILE": "imports",
        "RESOLVES_TO": "imports",
        "TESTS_FILE": "imports",
        STRUCTURED_EDGE_KIND: "structured_relations",
        "TASK_RECORDED_CHANGE": "task_history",
        "CHANGE_AFFECTED_FILE": "task_history",
        "TASK_CHANGED_FILE": "task_history",
        "TASK_VERIFIED_BY": "task_history",
        "KNOWLEDGE_APPLIES_TO": "knowledge",
        "KNOWLEDGE_SOURCED_FROM": "knowledge",
    }
    capabilities = completeness.get("capabilities") if isinstance(completeness.get("capabilities"), dict) else {}
    confidence = str(facts.get("confidence") or "unknown")
    stale_paths = graph_stale_paths(freshness)
    changed_root_paths = {str(path) for path in freshness.get("changed_root_paths", []) if str(path)}
    endpoint_paths = {
        str(endpoint.get("path") or "")
        for endpoint in endpoints
        if isinstance(endpoint, dict) and str(endpoint.get("path") or "")
    }
    freshness_status = "stale" if endpoint_paths & stale_paths else "current"
    root_evidence_edges = {
        "HAS_TOPIC",
        "TASK_RECORDED_CHANGE",
        "CHANGE_AFFECTED_FILE",
        "TASK_CHANGED_FILE",
        "TASK_VERIFIED_BY",
        "KNOWLEDGE_APPLIES_TO",
        "KNOWLEDGE_SOURCED_FROM",
    }
    if endpoint_paths & changed_root_paths or (freshness.get("root_evidence_changed") and edge in root_evidence_edges):
        freshness_status = "stale"
    recorded_freshness = str(facts.get("freshness") or "")
    if recorded_freshness == "stale":
        freshness_status = "stale"
    elif recorded_freshness == "current" and freshness_status != "stale":
        freshness_status = "current"
    if str(freshness.get("status") or "") not in {"current", "stale"}:
        freshness_status = "stale" if recorded_freshness == "stale" else "unknown"
    return {
        "type": str(facts.get("evidence_type") or edge.casefold()),
        "assertion": assertion,
        "provider": provider,
        "confidence": confidence,
        "completeness": str(capabilities.get(capability_by_edge.get(edge, "file_inventory")) or completeness.get("status") or "partial"),
        "freshness": freshness_status,
    }


def _compact_graph_completeness(completeness: Any) -> dict[str, Any]:
    if not isinstance(completeness, dict):
        return {}
    return {"status": str(completeness.get("status") or "partial")}


def _compact_graph_query_warnings(completeness: Any) -> list[dict[str, str]]:
    if not isinstance(completeness, dict):
        return []
    warnings: list[dict[str, str]] = []
    capabilities = completeness.get("capabilities") if isinstance(completeness.get("capabilities"), dict) else {}
    if not completeness.get("code_facts_complete", True):
        warnings.append({"code": "graph_code_relations_partial", "message": "some code relations are unavailable from the current materialization"})
    if str(capabilities.get("task_history") or "complete") != "complete":
        warnings.append({"code": "graph_task_history_partial", "message": "some task-history relations are unavailable from the current materialization"})
    if any(str(capabilities.get(name) or "complete") != "complete" for name in ("imports", "symbols", "calls")):
        warnings.append({"code": "graph_semantic_relations_partial", "message": "some semantic relations are unavailable from the current materialization"})
    if str(capabilities.get("structured_relations") or "complete") != "complete":
        warnings.append({"code": "graph_structured_relations_partial", "message": "some structured file relations are unavailable from the current materialization"})
    if str(capabilities.get("knowledge") or "complete") != "complete":
        warnings.append({"code": "graph_knowledge_partial", "message": "some Knowledge-linked relations are unavailable from the current materialization"})
    return warnings


def cmd_graph_search(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    # A narrow explicit lifecycle request is not implementation discovery.
    resume_request = re.fullmatch(
        r"(?:resume|(?:\./scripts/repoctl\s+)?task\s+resume)"
        r"(?:\s+(T-\d{14}Z))?(?:\s*:\s*.*)?", args.query.strip(), re.IGNORECASE,
    )
    if resume_request:
        task_id = resume_request.group(1)
        payload = build_task_resume_projection(root, task_id=task_id.upper() if task_id else None, compact=True, full=bool(args.full))
        selected = payload["data"].get("task")
        if selected and args.repo_id and selected.get("repo_id") != args.repo_id:
            raise RepoctlError("resume task belongs to a different repository; use its recorded repository selection", code="task_repo_mismatch", path=selected["path"])
        command = f"{repoctl_command_prefix()} task resume" + (f" {selected['id']}" if selected else "") + " --json"
        payload["command"] = "graph.search"
        payload["data"] = {
            "result": None,
            "task_resume": payload["data"],
        }
        if args.json:
            _json(payload)
        else:
            observe_envelope(payload)
            print(command)
        return 0 if payload["ok"] else 1
    target = require_repo_target(root, repo_id=args.repo_id)
    bundle, problems, meta = build_graph_source_evidence(
        root,
        target=target,
        query=args.query,
        explain=args.explain,
        mode=args.mode or "",
    )
    result_data = None
    if bundle is not None:
        full_bundle_data = bundle.to_dict()
        compact_bundle_data = compact_graph_source_evidence(bundle)
        result_data = dict(full_bundle_data if args.full else compact_bundle_data)
        result_data.pop("guide", None)
        result_data.pop("view", None)
        result_data["result_digest"] = result_data.pop("evidence_digest")
        observe_context(
            target.id,
            result_data,
            source_completeness=full_bundle_data.get("completeness"),
        )
    data = {
        "result": result_data,
        "repository": target.to_dict(),
    }
    if args.full or args.explain:
        data.update(meta)
    optional_absence_warnings = [
        problem
        for problem in problems
        if problem.severity == "warning"
        and problem.cause_code in {"graph_snapshot_missing", "missing_repometa_policy"}
    ]
    payload = {
        "ok": bundle is not None and not _has_errors(problems),
        "command": "graph.search",
        "data": data,
        "problems": [problem.to_dict() for problem in problems if problem not in optional_absence_warnings],
        "warnings": [
            {
                "code": "graph_not_authoritative",
                "message": "Graph source search returns read-only evidence; inspect source before choosing task scope",
            },
            *[problem.to_dict() for problem in optional_absence_warnings],
        ],
    }
    _complete_json_envelope(payload)
    if not args.json:
        observe_envelope(payload)
    output_format = "json" if args.json else args.format
    if output_format == "json":
        _json(payload, compact=not args.full and not args.explain)
    elif output_format == "markdown":
        if bundle is not None:
            print(render_graph_source_markdown(bundle, next_actions=payload["next_actions"]), end="")
        for problem in problems:
            print(problem.message)
    else:
        if bundle is not None:
            print(render_graph_source_text(bundle, next_actions=payload["next_actions"]), end="")
        for problem in problems:
            print(problem.message)
    return 1 if _has_errors(problems) else 0



def cmd_knowledge_status(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    target = evidence_target(root, repo_id=args.repo_id, workspace=getattr(args, "workspace", False))
    data = knowledge_status(root, repo_id=target.id)
    payload = {
        "ok": True,
        "command": "knowledge.status",
        "data": data,
        "problems": [],
        "warnings": [],
    }
    if args.json:
        _json(payload)
    else:
        print(
            f"knowledge status repo_id={args.repo_id} "
            f"records={data['record_count']} projection={data['projection']['status']}"
        )
    return 0


def cmd_knowledge_rebuild(args: argparse.Namespace) -> int:
    """Refresh the derived search projection from saved records."""

    root = find_workspace_root()
    target = evidence_target(root, repo_id=args.repo_id, workspace=getattr(args, "workspace", False))
    with repoctl_lock(root):
        projection, problems = rebuild_knowledge_projection(root, repo_id=target.id)
    path = knowledge_projection_path(root, repo_id=target.id)
    data = {
        "repository": target.to_dict(),
        "projection_path": path.relative_to(root).as_posix(),
        "generation": int(projection.get("generation") or 0),
        "projection_digest": str(projection.get("projection_digest") or ""),
        "head_count": len(projection.get("heads", [])) if isinstance(projection.get("heads"), list) else 0,
        "lifecycle_counts": dict(projection.get("lifecycle_counts") or {}),
        "checkpoint": dict(projection.get("checkpoint") or {}),
    }
    payload = {
        "ok": not _has_errors(problems),
        "command": "knowledge.rebuild",
        "data": data,
        "problems": [problem.to_dict() for problem in problems],
        "warnings": [
            {
                "code": "knowledge_projection_rebuild_scanned_cold_history",
                "message": "knowledge rebuild refreshed the derived projection from current-format records",
            }
        ],
    }
    if args.json:
        _json(payload)
    else:
        print(
            f"knowledge projection rebuilt repo_id={target.id} "
            f"heads={data['head_count']} path={data['projection_path']}"
        )
        for problem in problems:
            print(problem.message)
    return 1 if _has_errors(problems) else 0


def _sync_graph_after_knowledge_change(
    root: Path,
    *,
    target: RepoTarget,
) -> tuple[dict[str, Any], list[Problem]]:
    snapshot, problems, meta = materialize_graph(root, target=target, rebuild=False)
    materialization = meta.get("materialization") if isinstance(meta.get("materialization"), dict) else {}
    recovered_from = ""
    if snapshot is None and str(materialization.get("status") or "") in {
        "incompatible",
        "incomplete",
        "invalid",
        "repository_mismatch",
    }:
        recovered_from = str(materialization.get("status") or "")
        snapshot, problems, meta = materialize_graph(root, target=target, rebuild=True)
        materialization = meta.get("materialization") if isinstance(meta.get("materialization"), dict) else {}
    return {
        "status": "synced" if snapshot is not None and not _has_errors(problems) else "failed",
        "repository": target.to_dict(),
        "materialization": _compact_graph_materialization(materialization),
        "summary": _graph_snapshot_summary(snapshot) if snapshot is not None else None,
        "recovered_from": recovered_from,
    }, problems


def cmd_knowledge_add(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    target = evidence_target(root, repo_id=args.repo_id, workspace=getattr(args, "workspace", False))
    claim, claim_problems = _explicit_claim_input(
        root,
        claim=str(args.claim or ""),
        claim_file=str(args.claim_file or ""),
        code_prefix="knowledge",
        label="knowledge",
    )
    reason, reason_problems = _explicit_claim_input(
        root,
        claim=str(args.reason or ""),
        claim_file=str(args.reason_file or ""),
        code_prefix="knowledge_reason",
        label="knowledge reason",
    )
    input_problems = [*claim_problems, *reason_problems]
    if not claim and not claim_problems:
        input_problems.append(
            Problem("error", "knowledge_claim_required", "knowledge requires --claim or --claim-file")
        )
    if not reason and not reason_problems:
        input_problems.append(
            Problem("error", "knowledge_reason_required", "knowledge requires --reason or --reason-file")
        )
    if input_problems:
        data: dict[str, Any] = {}
        problems = input_problems
        save_warnings: list[Problem] = []
    else:
        with repoctl_lock(root):
            data, problems, save_warnings = add_knowledge_record(
                root,
                repo_id=target.id,
                kind=args.kind,
                claim=claim,
                reason=reason,
                sources=list(args.source or []),
                applies_to=list(args.applies_to or []),
                replaces=list(args.replaces or []),
                author=str(args.author or ""),
            )
    graph_sync: dict[str, Any] = {"status": "not_run"}
    graph_problems: list[Problem] = []
    if data and not problems:
        graph_sync, graph_problems = _sync_graph_after_knowledge_change(
            root,
            target=target,
        )
        data["graph_sync"] = graph_sync
    warnings = [problem.to_dict() for problem in save_warnings]
    warnings.extend(
        {
            **problem.to_dict(),
            "severity": "warning",
            "code": "knowledge_graph_sync_failed",
            "message": "Knowledge was saved; refresh Graph when needed",
            "cause_code": problem.code,
        }
        if problem.severity == "error" else problem.to_dict()
        for problem in graph_problems
    )
    payload = {
        "ok": not _has_errors(problems),
        "command": "knowledge.add",
        "data": data,
        "problems": [problem.to_dict() for problem in problems],
        "warnings": warnings,
        "next_actions": [],
    }
    if not args.json:
        observe_envelope(payload)
    if args.json:
        _json(payload)
    else:
        record = data.get("record") if isinstance(data.get("record"), dict) else {}
        if record:
            print(f"Knowledge saved: {record.get('id', '')}")
        for problem in problems:
            print(problem.message)
    return 1 if _has_errors(problems) else 0


def cmd_knowledge_show(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    target = evidence_target(root, repo_id=args.repo_id, workspace=getattr(args, "workspace", False))
    data, problems = show_knowledge_record(root, record_id=args.record_id, repo_id=target.id)
    payload = {
        "ok": not _has_errors(problems),
        "command": "knowledge.show",
        "data": data,
        "problems": [problem.to_dict() for problem in problems],
        "warnings": [],
    }
    if not args.json:
        observe_envelope(payload)
    if args.json:
        _json(payload)
    else:
        record = data.get("record", {}) if data else {}
        print(f"knowledge record {record.get('id', args.record_id)}")
        for problem in problems:
            print(problem.message)
    return 1 if _has_errors(problems) else 0


def cmd_knowledge_check(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    target = evidence_target(root, repo_id=args.repo_id, workspace=getattr(args, "workspace", False))
    data, problems = check_knowledge_records(root, repo_id=target.id)
    payload = {
        "ok": not _has_errors(problems),
        "command": "knowledge.check",
        "data": data,
        "problems": [problem.to_dict() for problem in problems],
        "warnings": [],
    }
    if args.json:
        _json(payload)
    else:
        print(f"knowledge check repo_id={args.repo_id} records={data.get('record_count', 0)}")
        for problem in problems:
            print(problem.message)
    return 1 if _has_errors(problems) else 0



def cmd_knowledge_migrate(args: argparse.Namespace) -> int:
    """Explicit one-time v1 to v2 conversion, never a normal read fallback."""
    from .knowledge_migration import migrate_legacy_knowledge, finalize_legacy_knowledge
    root = find_workspace_root()
    target = evidence_target(root, repo_id=args.repo_id, workspace=getattr(args, "workspace", False))
    if args.finalize:
        if args.reason or args.source:
            raise RepoctlError("--finalize cannot change a Knowledge claim, reason or source",
                               code="knowledge_migration_finalize_override_invalid")
        result = finalize_legacy_knowledge(
            root, repo_id=target.id, record_id=args.record_id, apply=bool(args.apply),
        )
    else:
        result = migrate_legacy_knowledge(
            root, repo_id=target.id, record_id=args.record_id,
            apply=bool(args.apply), reason_override=args.reason or "",
            sources_override=list(args.source or []),
        )
    pending = [item for item in result["records"] if item["status"].startswith("needs_")]
    projection_errors = list(result.get("projection_problems") or [])
    payload = {
        "ok": not pending and not projection_errors,
        "command": "knowledge.migrate",
        "data": result,
        "problems": [
            *[{
                "severity": "warning", "code": "knowledge_migration_unresolved",
                "message": item.get("explanation", "Knowledge record needs explicit review"),
                "path": item["path"],
            } for item in pending],
            *[{
                "severity": "error", "code": "knowledge_migration_projection_rebuild_failed",
                "cause_code": code,
                "message": (
                    "Staged v2 still replaces an active historical v1 ID; review and finalize this one-time conversion"
                    if code == "knowledge_replaces_missing" and args.apply and not args.finalize
                    else "Original Knowledge evidence was preserved, but the derived projection did not rebuild; investigate before rebuilding"
                ),
                "path": "",
            } for code in projection_errors],
        ],
        "warnings": [],
    }
    if args.json:
        _json(payload)
    else:
        print(f"knowledge migrate: mode={result['mode']} processed={result['record_count']} applied={result['applied_count']} unresolved={len(pending)}")
        for item in pending:
            print(f"- {item['id']}: {item.get('explanation', '')}")
    return 0 if payload["ok"] else 1


def cmd_knowledge_query(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    target = evidence_target(root, repo_id=args.repo_id, workspace=getattr(args, "workspace", False))
    data, problems, warnings = query_knowledge_records(
        root,
        repo_id=target.id,
        query=args.query,
        include_history=bool(args.include_history),
        limit=args.limit,
        explain=args.explain,
    )
    if not _has_errors(problems) and int(data.get("available_record_count") or 0) == 0:
        warnings.append(
            Problem(
                "warning",
                "knowledge_records_empty",
                "no Knowledge records exist for this repository",
                target.id,
            )
        )
    response_data = data if args.full else _compact_knowledge_query_data(data, explain=args.explain)
    payload = {
        "ok": not _has_errors(problems),
        "command": "knowledge.query",
        "data": response_data,
        "problems": [problem.to_dict() for problem in problems],
        "warnings": [problem.to_dict() for problem in warnings],
    }
    if not args.json:
        observe_envelope(payload)
    if args.json:
        _json(payload, compact=not args.full and not args.explain)
    else:
        print(f"knowledge query repo_id={args.repo_id} results={data.get('result_count', 0)}")
        for problem in [*problems, *warnings]:
            print(problem.message)
    return 1 if _has_errors(problems) else 0


def _compact_knowledge_query_data(data: dict[str, Any], *, explain: bool = False) -> dict[str, Any]:
    compact = dict(data)
    results = data.get("results") if isinstance(data.get("results"), list) else []
    compact_results: list[dict[str, Any]] = []
    for item in results:
        if not isinstance(item, dict):
            continue
        compact_item = dict(item)
        if not explain:
            compact_item.pop("score_breakdown", None)
            compact_item.pop("selection_reasons", None)
        record = item.get("record") if isinstance(item.get("record"), dict) else None
        if record is not None:
            compact_record = dict(record)
            for key in ("record_digest", "resolved_source_refs", "source_resolutions", "explicit_path_refs"):
                compact_record.pop(key, None)
            if compact_record.get("summary") == compact_record.get("reason"):
                compact_record.pop("summary", None)
            if compact_record.get("title") == compact_record.get("claim"):
                compact_record.pop("title", None)
            compact_record["source_refs"] = [
                {
                    "path": source["declared_path"],
                    "kind": source["kind"],
                    "status": source["status"],
                    **({"resolved_path": source["resolved_path"]} if source["resolved_path"] != source["declared_path"] else {}),
                    **({"section": source["section"]} if source.get("section") else {}),
                    **({"cause_code": source["cause_code"]} if source.get("cause_code") else {}),
                }
                for source in record.get("source_resolutions", [])
            ]
            compact_item["record"] = compact_record
        compact_results.append(compact_item)
    compact["results"] = compact_results
    return compact


def cmd_upgrade_status(args: argparse.Namespace) -> int:
    root = _workspace_root_or_cwd()
    status_data, problems = upgrade_status(root)
    data = {
        **_version_data(root),
        **status_data,
        "next_command": f"{repoctl_command_prefix()} upgrade plan --help",
    }
    payload = {
        "ok": not problems,
        "command": "upgrade.status",
        "data": data,
        "problems": problems,
        "warnings": [],
    }
    if args.json:
        _json(payload)
    else:
        print(f"repoctl upgrade status version={data['version']} status={data['status']} receipts={data['receipt_count']}")
        if data.get("latest"):
            print(f"latest backup: {data['latest']['backup']['availability']}")
        print(data["next_command"])
    return 1 if problems else 0


def cmd_upgrade_plan(args: argparse.Namespace) -> int:
    root = Path(args.workspace_root).expanduser().resolve() if args.workspace_root else find_workspace_root()
    data = plan_upgrade(root, source=args.source)
    problems = [{"severity": "error", **conflict} for conflict in data.get("conflicts", [])]
    payload = {
        "ok": not problems,
        "command": "upgrade.plan",
        "data": data,
        "problems": problems,
        "warnings": list(data.get("warnings", [])),
    }
    if args.output:
        write_plan(Path(args.output).expanduser(), data)
        payload["data"]["plan_file"] = str(Path(args.output).expanduser())
    if args.json:
        _json(payload)
    else:
        print(f"repoctl upgrade plan: {len(data['operations'])} change(s), {len(data['conflicts'])} conflict(s)")
        for operation in data["operations"]:
            print(f"{operation['action']} {operation['path']}")
        for conflict in data["conflicts"]:
            print(f"conflict {conflict['code']} {conflict['path']}")
        if args.output:
            print(f"plan written: {args.output}")
    return 1 if problems else 0


_KNOWLEDGE_RECORD_READ_CODES = {
    KnowledgeArtifactErrorCode.RECORD_INVALID_JSON,
    KnowledgeArtifactErrorCode.RECORD_NOT_OBJECT,
    KnowledgeArtifactErrorCode.RECORD_UNREADABLE,
}
def _knowledge_artifact_postflight_action(*, repo_id: str, problem: Problem) -> dict[str, str] | None:
    artifact_id = Path(problem.path or "").stem
    scope_arg = f"--repo-id {repo_id}" if repo_id else "--workspace"
    if problem.code in _KNOWLEDGE_RECORD_READ_CODES and artifact_id.startswith("K-"):
        return {
            "kind": "knowledge_record_manual_review",
            "repo_id": repo_id,
            "command": f"{repoctl_command_prefix()} knowledge show {artifact_id} {scope_arg} --json",
        }
    if problem.code == "knowledge_record_migration_required":
        return {
            "kind": "knowledge_record_migration",
            "repo_id": repo_id,
            "command": f"{repoctl_command_prefix()} knowledge add --help",
        }
    return None


def _upgrade_completion_history_status(
    root: Path,
    *,
    repo_id: str,
) -> tuple[dict[str, Any], list[Problem]]:
    problems: list[Problem] = []
    try:
        status = completion_catalogue_status(root, repo_id)
    except CompletionCatalogueUnavailable as exc:
        problems.append(_completion_catalogue_problem(repo_id, exc))
        return {
            "repo_id": repo_id,
            "status": "rebuild_required",
            "catalogue_status": "unavailable",
            "problem_codes": _problem_code_counts(problems),
        }, problems

    if status.status == "empty":
        legacy_receipts = collect_completion_receipt_collection(root, repo_id=repo_id)
        problems.extend(legacy_receipts.problems)
        if legacy_receipts.artifacts:
            namespace = repo_id or "workspace"
            problems.append(
                Problem(
                    "error",
                    CompletionCatalogueUnavailableReason.MISSING.value,
                    f"preserved completion receipts for {namespace} have no completion catalogue; rebuild history before Graph",
                    "docs/tasks/.repoctl-state/completions",
                )
            )
    return {
        "repo_id": repo_id,
        "status": "rebuild_required" if problems else "ready",
        "catalogue_status": status.status,
        "problem_codes": _problem_code_counts(problems),
    }, problems


def _upgrade_postflight(root: Path) -> tuple[dict[str, Any], list[Problem]]:
    layout = repo_layout(root)
    namespaces, namespace_problem_dicts = repository_state_namespaces(root)
    _upgrade_receipts, upgrade_receipt_problem_dicts = upgrade_status(
        root,
        _check_backup_contents=False,
    )
    layout_problem_dicts = repo_check_problems(root, layout)
    repository_runtime_uninitialized = (
        not layout.targets
        and not namespaces
        and bool(layout_problem_dicts)
        and all(str(problem.get("code") or "") == "repository_git_unavailable" for problem in layout_problem_dicts)
    )
    problems = [] if repository_runtime_uninitialized else _problems_from_dicts(layout_problem_dicts)
    problems.extend(_problems_from_dicts(namespace_problem_dicts))
    problems.extend(_problems_from_dicts(upgrade_receipt_problem_dicts))
    configured_ids = {target.id for target in layout.targets}
    unbound_namespaces = unbound_repository_state_namespaces(namespaces, repo_ids=configured_ids)
    historical_unbound_namespaces = [
        item
        for item in namespaces
        if str(item.get("repo_id") or "") not in configured_ids and item not in unbound_namespaces
    ]
    for item in unbound_namespaces:
        paths = item.get("paths") if isinstance(item.get("paths"), list) else []
        problems.append(
            Problem(
                "error",
                "upgrade_repository_state_identity_unbound",
                f"repository-scoped state is not bound to a configured repository identity: {item.get('repo_id', '')}",
                str(paths[0]) if paths else ".repoctl-state",
            )
        )

    repositories: list[dict[str, Any]] = []
    maintenance_actions: list[dict[str, str]] = []
    completion_history: list[dict[str, Any]] = []
    workspace_history, workspace_history_problems = _upgrade_completion_history_status(
        root,
        repo_id="",
    )
    completion_history.append(workspace_history)
    problems.extend(workspace_history_problems)
    if workspace_history_problems:
        maintenance_actions.append(
            {
                "kind": "history_rebuild",
                "repo_id": "",
                "command": f"{repoctl_command_prefix()} history rebuild --workspace --json",
            }
        )
    evidence_targets = list(layout.targets)
    if knowledge_status(root, repo_id="")["record_count"] or (root / ".repoctl-state/graph/_workspace").exists():
        evidence_targets.append(workspace_target(root))
    for target in evidence_targets:
        scope_arg = f"--repo-id {target.id}" if target.id else "--workspace"
        metadata_problems = check_meta(root, target=target) if target.id else []
        completion_history_summary, completion_history_problems = _upgrade_completion_history_status(
            root,
            repo_id=target.id,
        )
        if target.id:
            completion_history.append(completion_history_summary)
        record_data, raw_record_problems = check_knowledge_records(root, repo_id=target.id)
        source_reference_codes = {
            "knowledge_source_digest_drift",
            "knowledge_source_missing",
            "knowledge_source_identity_invalid",
        }
        record_problems = [
            problem
            for problem in raw_record_problems
            if problem.code not in source_reference_codes
        ]
        record_warnings = [
            Problem(
                "warning",
                "knowledge_source_changed",
                "a Knowledge source changed or is unavailable; the saved record remains usable",
                problem.path,
                problem.code,
            )
            for problem in raw_record_problems
            if problem.code in source_reference_codes
        ]
        projection: dict[str, Any] = {}
        projection_problems: list[Problem] = []
        durable_record_count = int(record_data.get("record_count") or 0)
        projection_path = knowledge_projection_path(root, repo_id=target.id)
        knowledge_store_initialized = durable_record_count > 0 or projection_path.exists()
        if knowledge_store_initialized and not _has_errors(record_problems):
            projection, projection_problems = load_knowledge_projection(root, repo_id=target.id)
            checkpoint = projection.get("checkpoint") if isinstance(projection.get("checkpoint"), dict) else {}
            durable_lifecycle_counts = {"current": 0, "superseded": 0}
            for record in record_data.get("records", []):
                status = str(record.get("status") or "")
                lifecycle = "current" if status == "current" else status
                if lifecycle in durable_lifecycle_counts:
                    durable_lifecycle_counts[lifecycle] += 1
            projection_lifecycle_counts = (
                projection.get("lifecycle_counts")
                if isinstance(projection.get("lifecycle_counts"), dict)
                else {}
            )
            if (
                not projection_problems
                and (
                    checkpoint.get("record_count") != durable_record_count
                    or any(
                        projection_lifecycle_counts.get(status) != count
                        for status, count in durable_lifecycle_counts.items()
                    )
                )
            ):
                projection_problems = [
                    Problem(
                        "error",
                        "knowledge_projection_unavailable",
                        "knowledge projection does not match durable Knowledge lifecycle; rebuild it explicitly",
                        projection_path.relative_to(root).as_posix(),
                        cause_code="cold_lifecycle_mismatch",
                    )
                ]
        snapshot, graph_problems, graph_meta = load_materialized_graph(root, target=target)
        materialization = graph_meta.get("materialization") if isinstance(graph_meta.get("materialization"), dict) else {}
        graph_status = str(materialization.get("status") or "missing")
        if graph_status == "missing":
            graph_problems = [
                problem
                for problem in graph_problems
                if problem.code != "graph_snapshot_missing"
            ]
        freshness: dict[str, Any] = {"status": graph_status}
        freshness_problems: list[Problem] = []
        if snapshot is not None and not _has_errors(graph_problems):
            freshness, freshness_problems = graph_materialization_freshness(root, target=target, snapshot=snapshot)
            if str(freshness.get("status") or "") == "stale":
                freshness_problems.append(
                    Problem(
                        "warning",
                        "upgrade_graph_stale",
                        "materialized Graph is valid but stale after upgrade",
                        target.display_path,
                    )
                )
        derived_warnings = [
            Problem(
                "warning",
                "upgrade_knowledge_projection_stale",
                "Knowledge projection needs maintenance after installation",
                problem.path,
                problem.code,
            )
            for problem in projection_problems
        ] + [
            Problem(
                "warning",
                "upgrade_graph_maintenance_required",
                "Graph needs maintenance after installation",
                problem.path,
                problem.code,
            )
            for problem in graph_problems
        ]
        repository_problems = [
            *metadata_problems,
            *completion_history_problems,
            *record_problems,
            *record_warnings,
            *derived_warnings,
            *freshness_problems,
        ]
        problems.extend(repository_problems)

        graph_recovery: dict[str, str] | None = None
        if graph_status not in {"missing", "materialized"}:
            graph_recovery = {
                "kind": "graph_rebuild",
                "repo_id": target.id,
                "command": f"{repoctl_command_prefix()} graph build {scope_arg} --rebuild --json",
            }
        elif str(freshness.get("status") or "") == "stale":
            graph_recovery = {
                "kind": "graph_refresh",
                "repo_id": target.id,
                "command": f"{repoctl_command_prefix()} graph build {scope_arg} --json",
            }
        if _has_errors(metadata_problems):
            metadata_codes = {problem.code for problem in metadata_problems}
            maintenance_actions.append(
                {
                    "kind": "metadata_repair",
                    "repo_id": target.id,
                    "command": (
                        f"{repoctl_command_prefix()} meta init {scope_arg} --json"
                        if "missing_repometa_policy" in metadata_codes
                        else f"{repoctl_command_prefix()} meta check {scope_arg} --json"
                    ),
                }
            )
        if completion_history_problems:
            maintenance_actions.append(
                {
                    "kind": "history_rebuild",
                    "repo_id": target.id,
                    "command": f"{repoctl_command_prefix()} history rebuild {scope_arg} --json",
                }
            )
            if graph_recovery is None and graph_status == "materialized":
                graph_recovery = {
                    "kind": "graph_refresh",
                    "repo_id": target.id,
                    "command": f"{repoctl_command_prefix()} graph build {scope_arg} --json",
                }
        if _has_errors(projection_problems):
            maintenance_actions.append(
                {
                    "kind": "knowledge_rebuild",
                    "repo_id": target.id,
                    "command": f"{repoctl_command_prefix()} knowledge rebuild {scope_arg} --json",
                }
            )
            if graph_recovery is None and graph_status == "materialized":
                graph_recovery = {
                    "kind": "graph_refresh",
                    "repo_id": target.id,
                    "command": f"{repoctl_command_prefix()} graph build {scope_arg} --json",
                }
        if graph_recovery is not None:
            maintenance_actions.append(graph_recovery)
        for problem in record_problems:
            action = _knowledge_artifact_postflight_action(repo_id=target.id, problem=problem)
            if action is not None:
                maintenance_actions.append(action)
        repositories.append(
            {
                "repository": target.to_dict(),
                "metadata": {
                    "status": "ready" if not _has_errors(metadata_problems) else "invalid",
                    "problem_codes": _problem_code_counts(metadata_problems),
                },
                "knowledge_records": {
                    "record_count": int(record_data.get("record_count") or 0),
                    "migration_required_count": int(record_data.get("legacy_record_count") or 0),
                    "problem_codes": _problem_code_counts(record_problems),
                    "projection_status": "ready" if not _has_errors(projection_problems) else "rebuild_required",
                    "projection_problem_codes": _problem_code_counts(projection_problems),
                },
                "completion_history": {
                    **completion_history_summary,
                },
                "graph": {
                    "materialization": _compact_graph_materialization(materialization),
                    "freshness": compact_graph_freshness(freshness),
                    "summary": _graph_snapshot_summary(snapshot) if snapshot is not None else None,
                    "problem_codes": _problem_code_counts([*graph_problems, *freshness_problems]),
                },
            }
        )

    deduped_maintenance: list[dict[str, str]] = []
    seen_maintenance: set[tuple[str, str, str]] = set()
    for action in maintenance_actions:
        key = (str(action.get("kind") or ""), str(action.get("repo_id") or ""), str(action.get("command") or ""))
        if key not in seen_maintenance:
            seen_maintenance.add(key)
            deduped_maintenance.append(action)
    maintenance_priority = {
        "metadata_repair": 0,
        "history_rebuild": 1,
        "knowledge_rebuild": 1,
        "knowledge_record_manual_review": 1,
        "knowledge_record_migration": 1,
        "graph_build": 2,
        "graph_rebuild": 2,
        "graph_refresh": 2,
    }
    deduped_maintenance.sort(key=lambda item: (maintenance_priority.get(str(item.get("kind") or ""), 99), str(item.get("repo_id") or ""), str(item.get("command") or "")))
    deduped_problems: list[Problem] = []
    seen_problems: set[tuple[str, str, str, str]] = set()
    for problem in problems:
        key = (problem.severity, problem.code, problem.path or "", problem.message)
        if key not in seen_problems:
            seen_problems.add(key)
            deduped_problems.append(problem)
    problems = deduped_problems
    status = (
        UpgradePostflightStatus.RECOVERY_REQUIRED
        if _has_errors(problems)
        else UpgradePostflightStatus.READY_WITH_MAINTENANCE
        if deduped_maintenance
        else UpgradePostflightStatus.READY
    )
    return {
        "schema": "repoctl.upgrade.postflight",
        "schema_version": 2,
        "status": status,
        "product_repository_runtime": "configured" if layout.targets else "not_initialized",
        "debug_capture": debug_capture(root),
        "repository_layout": layout.to_dict(),
        "repository_state": {
            "namespaces": namespaces,
            "unbound_repo_ids": sorted(str(item.get("repo_id") or "") for item in unbound_namespaces),
            "historical_unbound_repo_ids": sorted(str(item.get("repo_id") or "") for item in historical_unbound_namespaces),
        },
        "completion_history": completion_history,
        "repositories": repositories,
        "maintenance_actions": deduped_maintenance,
    }, problems


def cmd_upgrade_postflight(args: argparse.Namespace) -> int:
    root = Path(args.workspace_root).expanduser().resolve() if args.workspace_root else _workspace_root_or_cwd()
    data, problems = _upgrade_postflight(root)
    payload = {
        "ok": data.get("status") in {
            UpgradePostflightStatus.READY,
            UpgradePostflightStatus.READY_WITH_MAINTENANCE,
        },
        "command": "upgrade.postflight",
        "data": data,
        "problems": [problem.to_dict() for problem in problems if problem.severity == "error"],
        "warnings": [problem.to_dict() for problem in problems if problem.severity == "warning"],
        "next_actions": data.get("maintenance_actions", []),
    }
    if args.json:
        _json(payload)
    else:
        print(f"repoctl upgrade postflight: {data.get('status', '')}")
        for action in data.get("maintenance_actions", []):
            print(action.get("command", ""))
    return 0 if payload["ok"] else 1


def _run_upgraded_postflight(root: Path, command: list[str]) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    resolved_command = [str(root / "scripts/repoctl"), *command[1:]]
    env = os.environ.copy()
    env["PYTHON"] = sys.executable
    try:
        result = subprocess.run(resolved_command, cwd=root, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, timeout=120)
    except subprocess.TimeoutExpired:
        return {}, [
            {
                "severity": "error",
                "code": "upgrade_postflight_timeout",
                "message": "upgraded repoctl postflight did not complete within 120 seconds",
                "path": "scripts/repoctl",
            }
        ], []
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        return {}, [
            {
                "severity": "error",
                "code": "upgrade_postflight_invalid_output",
                "message": (result.stderr or result.stdout or "upgraded repoctl returned no JSON output")[:1000],
                "path": "scripts/repoctl",
            }
        ], []
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
        return {}, [
            {
                "severity": "error",
                "code": "upgrade_postflight_invalid_output",
                "message": "upgraded repoctl postflight output has an invalid JSON envelope",
                "path": "scripts/repoctl",
            }
        ], []
    errors = payload.get("problems") if isinstance(payload.get("problems"), list) else []
    warnings = payload.get("warnings") if isinstance(payload.get("warnings"), list) else []
    return payload["data"], errors, warnings


def cmd_upgrade_apply(args: argparse.Namespace) -> int:
    root = Path(args.workspace_root).expanduser().resolve() if args.workspace_root else find_workspace_root()
    data = apply_upgrade(root, plan_file=args.plan_file)
    postflight_command = data.get("postflight_command") if isinstance(data.get("postflight_command"), list) else []
    if postflight_command:
        postflight, postflight_problems, postflight_warnings = _run_upgraded_postflight(root, [str(value) for value in postflight_command])
    else:
        postflight, postflight_problems, postflight_warnings = {"status": "not_declared"}, [], []
    data["postflight"] = postflight
    payload = {
        "ok": not postflight_problems and postflight.get("status") in {
            UpgradePostflightStatus.READY,
            UpgradePostflightStatus.READY_WITH_MAINTENANCE,
            "not_declared",
        },
        "command": "upgrade.apply",
        "data": data,
        "problems": postflight_problems,
        "warnings": [*list(data.get("warnings", [])), *postflight_warnings],
        "next_actions": postflight.get("maintenance_actions", []) if isinstance(postflight, dict) else [],
    }
    if args.json:
        _json(payload)
    else:
        print(f"repoctl upgrade apply: {len(data['applied'])} change(s) applied")
        print(f"receipt: {data['receipt_path']}")
    return 0 if payload["ok"] else 1


def cmd_meta_set(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    target = _repo_target_from_args(root, args)
    purpose = args.purpose or _read_optional_file(args.purpose_file)
    if not purpose:
        raise RepoctlError("--purpose or --purpose-file is required")
    caution: list[str] = []
    caution_text = _read_optional_file(args.caution_file)
    if caution_text:
        caution.append(caution_text)
    caution.extend(args.caution or [])
    with repoctl_lock(root):
        data = set_annotation(
            root,
            args.path,
            role=args.role,
            purpose=purpose,
            topics=args.topic,
            declared_effects=args.declared_effect or [],
            caution=caution,
            reviewed_by=args.reviewed_by,
            target=target,
        )
    payload = {"ok": True, "command": "meta.set", "data": data, "problems": [], "warnings": []}
    if args.json:
        _json(payload)
    else:
        print(f"Set annotation: {data['path']}")
    return 0


def cmd_meta_remove(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    target = _repo_target_from_args(root, args)
    with repoctl_lock(root):
        data = remove_annotation(root, args.path, target=target)
    payload = {"ok": True, "command": "meta.remove", "data": data, "problems": [], "warnings": []}
    if args.json:
        _json(payload)
    else:
        print(f"Removed annotation: {data['path']}")
    return 0


def cmd_meta_move(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    target = _repo_target_from_args(root, args)
    with repoctl_lock(root):
        data = move_annotation(root, args.old_path, args.new_path, target=target)
    payload = {"ok": True, "command": "meta.move", "data": data, "problems": [], "warnings": []}
    if args.json:
        _json(payload)
    else:
        print(f"Moved annotation: {data['old_path']} -> {data['new_path']}")
    return 0


def cmd_meta_exclude(args: argparse.Namespace) -> int:
    root = find_workspace_root()
    target = _repo_target_from_args(root, args)
    with repoctl_lock(root):
        data = exclude_path(root, args.path, reason=args.reason, excluded_by=args.excluded_by, target=target)
    payload = {"ok": True, "command": "meta.exclude", "data": data, "problems": [], "warnings": []}
    if args.json:
        _json(payload)
    else:
        print(f"Excluded from annotation coverage: {data['path']}")
    return 0


def cmd_version(args: argparse.Namespace) -> int:
    data = _version_data(_workspace_root_or_cwd())
    if args.json:
        _json({"ok": True, "command": "version", "data": data, "problems": [], "warnings": []})
    else:
        print(data["version"])
    return 0


def cmd_debug_summary(args: argparse.Namespace) -> int:
    data = debug_summary(find_workspace_root())
    warnings: list[dict[str, str]] = []
    if data["capture"]["invalid_event_count"]:
        warnings.append({"code": "debug_events_invalid", "message": "one or more debug events were ignored because they were invalid"})
    if data["capture"]["incomplete"]:
        warnings.append({"code": "debug_capture_incomplete", "message": "the bounded debug journal omitted earlier events"})
    payload = {"ok": True, "command": "debug.summary", "data": data, "problems": [], "warnings": warnings}
    if args.json:
        _json(payload)
    else:
        graph = data["evidence_sources"]["graph"]
        knowledge = data["evidence_sources"]["knowledge"]
        print(
            f"debug summary events={data['capture']['event_count']} failed={data['outcomes']['failed']} "
            f"graph_available={graph['available']} "
            f"knowledge_results={knowledge['returned']}"
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = RepoctlArgumentParser(prog="repoctl", description="Workspace task, repository, discovery, and upgrade control plane.")
    parser.add_argument("--version", action="version", version=_version_data(_workspace_root_or_cwd())["version"], help="show repoctl version and exit")
    sub = parser.add_subparsers(dest="command", required=True, parser_class=RepoctlArgumentParser, metavar="COMMAND")

    version = sub.add_parser("version", help="Show the repoctl release version.", description="Show repoctl and manifest version information.")
    version.add_argument("--json", action="store_true", help="emit the canonical JSON envelope")
    version.set_defaults(func=cmd_version)

    debug = sub.add_parser("debug", help="Inspect opt-in local repoctl diagnostics.")
    debug_sub = debug.add_subparsers(dest="debug_command", required=True, parser_class=RepoctlArgumentParser)
    debug_summary_parser = debug_sub.add_parser("summary", help="Summarize captured feature use and task selections.")
    debug_summary_parser.add_argument("--json", action="store_true")
    debug_summary_parser.set_defaults(func=cmd_debug_summary)

    check = sub.add_parser("check", help="Validate workspace lifecycle and control-plane state.")
    check.add_argument("--fix-board", action="store_true")
    check.add_argument("--include-archived-warnings", action="store_true")
    check.add_argument("--audit-history", action="store_true", help="validate every cold completion receipt and task artifact (O(total history bytes))")
    check.add_argument("--full", action="store_true", help="include detailed release field-gate commands")
    check.add_argument("--json", action="store_true")
    check.set_defaults(func=cmd_check)

    field_gate = sub.add_parser("field-gate", help="Run or compare repoctl field gates.")
    field_gate_sub = field_gate.add_subparsers(dest="field_gate_command", required=True, parser_class=RepoctlArgumentParser)
    field_gate_run = field_gate_sub.add_parser("run", help="Run a named control-plane field gate.")
    field_gate_run.add_argument("gate", choices=["repoctl-release"], help="field gate to run")
    field_gate_run.add_argument("--repo-id", default="main")
    field_gate_run.add_argument("--output")
    field_gate_run.add_argument("--full", action="store_true", help="include child gate commands and full diagnostic summaries")
    field_gate_run.add_argument("--json", action="store_true")
    field_gate_run.set_defaults(func=cmd_field_gate_run, command_id="field-gate.run")
    field_gate_compare = field_gate_sub.add_parser("compare", help="Compare two saved field-gate artifacts.")
    field_gate_compare.add_argument("--baseline", required=True)
    field_gate_compare.add_argument("--candidate", required=True)
    field_gate_compare.add_argument("--max-failed-count-increase", type=int)
    field_gate_compare.add_argument("--require-same-gates", action="store_true")
    field_gate_compare.add_argument("--require-no-gate-regressions", action="store_true")
    field_gate_compare.add_argument("--json", action="store_true")
    field_gate_compare.set_defaults(func=cmd_field_gate_compare, command_id="field-gate.compare")
    repo = sub.add_parser("repo")
    repo_sub = repo.add_subparsers(dest="repo_command", required=True, parser_class=RepoctlArgumentParser)
    repo_list = repo_sub.add_parser("list")
    repo_list.add_argument("--json", action="store_true")
    repo_list.set_defaults(func=cmd_repo_list)
    repo_show = repo_sub.add_parser("show")
    repo_show.add_argument("repo_id")
    repo_show.add_argument("--json", action="store_true")
    repo_show.set_defaults(func=cmd_repo_show)
    repo_check = repo_sub.add_parser("check")
    repo_check.add_argument("--json", action="store_true")
    repo_check.set_defaults(func=cmd_repo_check)
    repo_adopt = repo_sub.add_parser("adopt")
    repo_adopt.add_argument("path", nargs="?")
    repo_adopt.add_argument("--id", dest="repo_id", default="")
    repo_adopt.add_argument("--all", action="store_true")
    repo_adopt.add_argument("--json", action="store_true")
    repo_adopt.set_defaults(func=cmd_repo_adopt)

    task = sub.add_parser("task")
    task_sub = task.add_subparsers(dest="task_command", required=True, parser_class=RepoctlArgumentParser)
    task_create = task_sub.add_parser("create")
    task_create.add_argument("--type", choices=["task", "parent"], default="task")
    task_create.add_argument("--slug")
    task_create.add_argument("--area", default="", help="broad area: repo, backend, frontend, infra, docs, ops, mobile")
    task_create.add_argument("--owner", default="unassigned")
    task_create.add_argument("--parent", default="")
    task_create.add_argument("--repo-ref", default="", help="advisory repos/ branch or worktree hint; never selects a repository")
    task_create.add_argument(
        "--repo-id",
        default="",
        help="stable product repository id for repo-scoped work; an unscoped --start task defaults to the only configured repository",
    )
    task_create.add_argument("--backlog-id")
    task_create.add_argument("--follow-up-of", default="", help="create a new task linked to a completed task; completed tasks are immutable")
    task_create.add_argument("--start", action="store_true")
    task_create.add_argument("--force-dirty", action="store_true", help="with --start, record an existing dirty repos/ baseline instead of blocking repo-scoped work")
    task_create.add_argument("--print-id", action="store_true", help="print only the created task id in non-JSON mode")
    task_create.add_argument("--json", action="store_true")
    task_create.add_argument("title", nargs="?")
    task_create.set_defaults(func=cmd_task_create)
    task_list = task_sub.add_parser("list")
    task_list.add_argument("--json", action="store_true")
    task_list.set_defaults(func=cmd_task_list)
    task_resume = task_sub.add_parser("resume", help="Select resumable task state without mutation; pass the known Task id explicitly.")
    task_resume.add_argument("task_id", nargs="?", help="live task id to select when more than one task is resumable")
    task_resume.add_argument("--full", action="store_true", help="include every repository lifecycle problem instead of the bounded code summary")
    task_resume.add_argument("--json", action="store_true")
    task_resume.set_defaults(func=cmd_task_resume)
    task_show = task_sub.add_parser("show")
    task_show.add_argument("task_id")
    task_show.add_argument("--summary", action="store_true", help="omit task body and frontmatter from output")
    task_show.add_argument("--section", help="return one named Task section without reading the full history")
    task_show.add_argument("--json", action="store_true")
    task_show.set_defaults(func=cmd_task_show)
    task_audit = task_sub.add_parser("audit", help="Read-only audit of Task size and known generated-slop patterns.")
    task_audit.add_argument("task_id", nargs="?", help="specific Task id; omit to audit live Tasks")
    task_audit.add_argument("--include-archived", action="store_true", help="also inspect archived Tasks without modifying them")
    task_audit.add_argument("--json", action="store_true")
    task_audit.set_defaults(func=cmd_task_audit)
    task_migrate_slop = task_sub.add_parser("migrate-slop", help="Remove recognized generated Task log path dumps in-place; preview by default.")
    task_migrate_slop.add_argument("task_id", nargs="?", help="specific Task id; omit to scan live Tasks")
    task_migrate_slop.add_argument("--include-archived", action="store_true", help="inspect archived candidates; writing one closed Task requires its ID and --closed")
    task_migrate_slop.add_argument("--apply", action="store_true", help="apply verified in-place rewrites (with --closed for one terminal Task)")
    task_migrate_slop.add_argument("--closed", action="store_true", help="explicitly migrate one done/canceled/archived Task, preserving the original completion witness")
    task_migrate_slop.add_argument("--json", action="store_true")
    task_migrate_slop.set_defaults(func=cmd_task_migrate_slop)
    task_migrate_receipts = task_sub.add_parser("migrate-receipts", help="One-time v2-v4 to v5 completion receipt transition; missing v2 events remain explicitly unverified; preview by default.")
    task_migrate_receipts.add_argument("task_id", nargs="?", help="one completed Task id; omit for all verifiable historical receipts")
    task_migrate_receipts.add_argument("--apply", action="store_true", help="write verified v5 receipts and a byte-identical archived original under a guarded transaction")
    task_migrate_receipts.add_argument("--relink-knowledge", action="store_true", help="for one reviewed Task only, retarget exact v2 Knowledge SHA citations to its archived original receipt; finalize v1 first")
    task_migrate_receipts.add_argument("--json", action="store_true")
    task_migrate_receipts.set_defaults(func=cmd_task_migrate_receipts)
    task_migrate_states = task_sub.add_parser("migrate-states", help="One-time retirement of closed v3 Task baselines; live v3 states need owner review.")
    task_migrate_states.add_argument("task_id", nargs="?", help="one Task ID; omit to inspect all start-baseline state files")
    task_migrate_states.add_argument("--apply", action="store_true", help="archive exact v3 bytes with proof and retire closed state after guarded checks")
    task_migrate_states.add_argument("--json", action="store_true")
    task_migrate_states.set_defaults(func=cmd_task_migrate_states)
    task_doctor = task_sub.add_parser("doctor", help="Inspect task finish readiness, content hygiene, and lifecycle problems.")
    task_doctor.add_argument("task_id")
    task_doctor.add_argument("--use-committed-diff", action="store_true", help="preflight the recorded task-start HEAD through current HEAD")
    task_doctor.add_argument("--acknowledge-completed", action="append", default=[], metavar="TASK_ID", help="validate completed product work without taking ownership: a whole completed Task ID, or TASK_ID:repo/relative/path for verified sibling-only path attribution; repeat for multiple paths")
    task_doctor.add_argument("--json", action="store_true")
    task_doctor.set_defaults(func=cmd_task_doctor)
    task_log = task_sub.add_parser("log", help="Manage task execution logs.")
    task_log_sub = task_log.add_subparsers(dest="task_log_command", required=True, parser_class=RepoctlArgumentParser)
    task_log_append = task_log_sub.add_parser("append")
    task_log_append.add_argument("task_id")
    task_log_append.add_argument("message")
    task_log_append.add_argument("--json", action="store_true")
    task_log_append.set_defaults(func=cmd_task_log_append)
    task_handoff = task_sub.add_parser("handoff", help="Manage task Handoff bindings.")
    task_handoff_sub = task_handoff.add_subparsers(dest="task_handoff_command", required=True, parser_class=RepoctlArgumentParser)
    task_handoff_bind = task_handoff_sub.add_parser("bind")
    task_handoff_bind.add_argument("task_id")
    task_handoff_bind.add_argument("--full", action="store_true", help="also return the reviewed Handoff body")
    task_handoff_bind.add_argument("--json", action="store_true")
    task_handoff_bind.set_defaults(func=cmd_task_handoff_bind)
    task_discovery = task_sub.add_parser("discovery", help="Manage the Task-owned Chosen scope.")
    task_discovery_sub = task_discovery.add_subparsers(dest="task_discovery_command", required=True, parser_class=RepoctlArgumentParser)
    task_discovery_add = task_discovery_sub.add_parser("add")
    task_discovery_add.add_argument("task_id")
    task_discovery_add.add_argument("--chosen", action="append", default=[], help="canonical workspace-relative file selected for task scope; repeat for multiple files")
    task_discovery_add.add_argument("--replace-chosen", action="append", default=[], help="replace the active chosen-file set; repeat for multiple files")
    task_discovery_add.add_argument("--reason", help="required rationale when replacing the active chosen-file set")
    task_discovery_add.add_argument("--note", help="short scope decision or source reference worth keeping")
    task_discovery_add.add_argument("--full", action="store_true", help="include current Chosen files and Notes")
    task_discovery_add.add_argument("--json", action="store_true")
    task_discovery_add.set_defaults(func=cmd_task_discovery_add)
    task_baseline = task_sub.add_parser("baseline", help="Manage task baseline ownership.")
    task_baseline_sub = task_baseline.add_subparsers(dest="task_baseline_command", required=True, parser_class=RepoctlArgumentParser)
    task_baseline_resolve = task_baseline_sub.add_parser("resolve")
    task_baseline_resolve.add_argument("task_id")
    task_baseline_resolve.add_argument("--path", action="append", default=[], help="baseline path to resolve; repeat for paths sharing --ownership")
    task_baseline_resolve.add_argument("--ownership", choices=list(BaselineOwnership), help="task adopts the path; preexisting restores the initial state; delta owns the reviewed change; external preserves reviewed pending work without claiming it")
    task_baseline_resolve.add_argument("--resolution", action="append", default=[], help="mixed atomic resolution in PATH=task, PATH=preexisting, PATH=delta or PATH=external form; repeat as needed")
    task_baseline_resolve.add_argument("--preview", action="store_true", help="validate and show every resolution without writing task state")
    task_baseline_resolve.add_argument("--json", action="store_true")
    task_baseline_resolve.set_defaults(func=cmd_task_baseline_resolve)
    task_start = task_sub.add_parser("start", help="Start task execution with a fixed repository baseline.")
    task_start.add_argument("task_id")
    task_start.add_argument("--force-dirty", action="store_true")
    task_start.add_argument("--json", action="store_true")
    task_start.set_defaults(func=cmd_task_start)
    task_finish = task_sub.add_parser("finish", help="Close and archive a task.")
    task_finish.add_argument("task_id")
    task_finish.add_argument("--use-committed-diff", action="store_true", help="validate recorded task-start HEAD through current HEAD when product changes were committed before finish")
    task_finish.add_argument("--knowledge-kind", choices=sorted(["decision", "failure_mode", "invariant"]), default="")
    task_finish_knowledge_claim = task_finish.add_mutually_exclusive_group()
    task_finish_knowledge_claim.add_argument("--knowledge-claim", default="")
    task_finish_knowledge_claim.add_argument("--knowledge-claim-file", default="")
    task_finish_knowledge_reason = task_finish.add_mutually_exclusive_group()
    task_finish_knowledge_reason.add_argument("--knowledge-reason", default="")
    task_finish_knowledge_reason.add_argument("--knowledge-reason-file", default="")
    task_finish.add_argument("--knowledge-applies-to", action="append", default=[], help="current selected-repository file governed by the reusable claim; repeat as needed")
    task_finish.add_argument("--knowledge-replaces", action="append", default=[], help="prior Knowledge record explicitly corrected or replaced; repeat as needed")
    task_finish.add_argument("--knowledge-author", default="", help="known author; omit when unknown")
    task_finish.add_argument("--acknowledge-completed", action="append", default=[], metavar="TASK_ID", help="validate completed product work without taking ownership: a whole completed Task ID, or TASK_ID:repo/relative/path for verified sibling-only path attribution; repeat for multiple paths")
    task_finish.add_argument("--json", action="store_true")
    task_finish.set_defaults(func=cmd_task_finish)
    task_block = task_sub.add_parser("block", help="Block a live task with explicit transition intent.")
    task_block.add_argument("task_id")
    task_block_reason = task_block.add_mutually_exclusive_group(required=True)
    task_block_reason.add_argument("--reason", help="reason for blocking; appended to Execution Log without changing Verification")
    task_block_reason.add_argument("--reason-file", type=argparse.FileType("r", encoding="utf-8"), help="UTF-8 file containing the blocking reason")
    task_block.add_argument("--json", action="store_true")
    task_block.set_defaults(func=cmd_task_block)
    task_cancel = task_sub.add_parser("cancel", help="Cancel and archive a task with explicit transition intent.")
    task_cancel.add_argument("task_id")
    task_cancel_reason = task_cancel.add_mutually_exclusive_group(required=True)
    task_cancel_reason.add_argument("--reason", help="reason for cancellation; appended to Execution Log without changing Verification")
    task_cancel_reason.add_argument("--reason-file", type=argparse.FileType("r", encoding="utf-8"), help="UTF-8 file containing the cancellation reason")
    task_cancel.add_argument("--allow-dirty-cancel", action="store_true", help="archive cancellation while preserving complete dirty-path evidence")
    task_cancel.add_argument("--json", action="store_true")
    task_cancel.set_defaults(func=cmd_task_cancel)

    backlog = sub.add_parser("backlog")
    backlog_sub = backlog.add_subparsers(dest="backlog_command", required=True, parser_class=RepoctlArgumentParser)
    backlog_add = backlog_sub.add_parser("add")
    backlog_add.add_argument("title")
    backlog_add.add_argument("--body-file")
    backlog_add.add_argument("--json", action="store_true")
    backlog_add.set_defaults(func=cmd_backlog_add)
    backlog_list = backlog_sub.add_parser("list")
    backlog_list.add_argument("--json", action="store_true")
    backlog_list.set_defaults(func=cmd_backlog_list)
    backlog_show = backlog_sub.add_parser("show")
    backlog_show.add_argument("backlog_id")
    backlog_show.add_argument("--json", action="store_true")
    backlog_show.set_defaults(func=cmd_backlog_show)
    backlog_remove = backlog_sub.add_parser("remove")
    backlog_remove.add_argument("backlog_id")
    backlog_remove.add_argument("--json", action="store_true")
    backlog_remove.set_defaults(func=cmd_backlog_remove)

    meta = sub.add_parser("meta")
    meta_sub = meta.add_subparsers(dest="meta_command", required=True, parser_class=RepoctlArgumentParser)
    meta_init = meta_sub.add_parser("init")
    meta_init.add_argument("--repo-id")
    meta_init.add_argument("--json", action="store_true")
    meta_init.set_defaults(func=cmd_meta_init)
    meta_check = meta_sub.add_parser("check")
    meta_check.add_argument("--repo-id")
    meta_check.add_argument("--changed", action="store_true")
    meta_check.add_argument("--json", action="store_true")
    meta_check.set_defaults(func=cmd_meta_check)
    meta_status_cmd = meta_sub.add_parser("status")
    meta_status_cmd.add_argument("--repo-id")
    meta_status_cmd.add_argument("--changed", action="store_true")
    meta_status_cmd.add_argument("--verbose", action="store_true")
    meta_status_cmd.add_argument("--include-excluded", action="store_true")
    meta_status_cmd.add_argument("--json", action="store_true")
    meta_status_cmd.set_defaults(func=cmd_meta_status)
    meta_show = meta_sub.add_parser("show")
    meta_show.add_argument("path")
    meta_show.add_argument("--repo-id")
    meta_show.add_argument("--json", action="store_true")
    meta_show.set_defaults(func=cmd_meta_show)
    meta_query_cmd = meta_sub.add_parser("query")
    meta_query_cmd.add_argument("--repo-id")
    meta_query_cmd.add_argument("--role", default="")
    meta_query_cmd.add_argument("--topic", action="append")
    meta_query_cmd.add_argument("--area", default="")
    meta_query_cmd.add_argument("--declared-effect", action="append")
    meta_query_cmd.add_argument("--limit", type=int, default=50)
    meta_query_cmd.add_argument("--json", action="store_true")
    meta_query_cmd.set_defaults(func=cmd_meta_query)
    meta_suggest_cmd = meta_sub.add_parser("suggest")
    meta_suggest_cmd.add_argument("--repo-id")
    meta_suggest_cmd.add_argument("--text", required=True)
    meta_suggest_cmd.add_argument("--limit", type=int, default=20)
    meta_suggest_cmd.add_argument("--json", action="store_true")
    meta_suggest_cmd.set_defaults(func=cmd_meta_suggest)
    meta_set = meta_sub.add_parser("set")
    meta_set.add_argument("path")
    meta_set.add_argument("--repo-id")
    meta_set.add_argument("--role", required=True, help="role allowed by the selected repo's .repometa/policy.json")
    meta_set.add_argument("--purpose")
    meta_set.add_argument("--purpose-file")
    meta_set.add_argument("--topic", action="append", required=True, help="reviewed project topic; repeat for additional topics")
    meta_set.add_argument("--declared-effect", action="append")
    meta_set.add_argument("--caution", action="append")
    meta_set.add_argument("--caution-file")
    meta_set.add_argument("--reviewed-by", default="agent")
    meta_set.add_argument("--json", action="store_true")
    meta_set.set_defaults(func=cmd_meta_set)
    meta_remove = meta_sub.add_parser("remove")
    meta_remove.add_argument("path")
    meta_remove.add_argument("--repo-id")
    meta_remove.add_argument("--json", action="store_true")
    meta_remove.set_defaults(func=cmd_meta_remove)
    meta_move = meta_sub.add_parser("move")
    meta_move.add_argument("old_path")
    meta_move.add_argument("new_path")
    meta_move.add_argument("--repo-id")
    meta_move.add_argument("--json", action="store_true")
    meta_move.set_defaults(func=cmd_meta_move)
    meta_exclude = meta_sub.add_parser("exclude")
    meta_exclude.add_argument("path")
    meta_exclude.add_argument("--repo-id")
    meta_exclude.add_argument("--reason", required=True)
    meta_exclude.add_argument("--excluded-by", default="agent")
    meta_exclude.add_argument("--json", action="store_true")
    meta_exclude.set_defaults(func=cmd_meta_exclude)

    index = sub.add_parser("index")
    index_sub = index.add_subparsers(dest="index_command", required=True)
    index_code = index_sub.add_parser("code")
    index_code.add_argument("--repo-id")
    index_code.add_argument("--changed", action="store_true")
    index_code.add_argument("--limit", type=int, default=200)
    index_code.add_argument("--json", action="store_true")
    index_code.set_defaults(func=cmd_index_code)

    graph = sub.add_parser("graph")
    graph_sub = graph.add_subparsers(dest="graph_command", required=True, parser_class=RepoctlArgumentParser)
    graph_build = graph_sub.add_parser("build")
    graph_build_scope = graph_build.add_mutually_exclusive_group()
    graph_build_scope.add_argument("--repo-id")
    graph_build_scope.add_argument("--workspace", action="store_true", help="select workspace Task/document evidence without a product repository")
    graph_build.add_argument("--rebuild", action="store_true", help="discard reusable provider materialization and rebuild all provider results")
    graph_build.add_argument("--full", action="store_true", help="include full nodes/edges snapshot; default JSON is compact summary")
    graph_build.add_argument("--json", action="store_true")
    graph_build.set_defaults(func=cmd_graph_build)
    graph_workflow = graph_sub.add_parser("workflow", help="Find source-anchored entrypoints, implementation, dependents, and tests.")
    graph_workflow.add_argument("--repo-id", default=None)
    route_or_symbol = graph_workflow.add_mutually_exclusive_group(required=True)
    route_or_symbol.add_argument("--route", help="exact HTTP route literal (for Python route decorators)")
    route_or_symbol.add_argument("--symbol", help="provider symbol name or conservative source term")
    graph_workflow.add_argument("--in-file", default="", help="normalized repo-relative file to disambiguate an entrypoint")
    graph_workflow.add_argument("--full", action="store_true", help="include full snapshot freshness diagnostics")
    graph_workflow.add_argument("--json", action="store_true")
    graph_workflow.set_defaults(func=cmd_graph_workflow)
    graph_benchmark = graph_sub.add_parser("workflow-benchmark", help="Measure source-path recall for one real work question.")
    graph_benchmark.add_argument("--fixture", default="tests/fixtures/graph-workflow-benchmark/cases.json")
    graph_benchmark.add_argument("--case-id", required=True)
    graph_benchmark.add_argument("--repo-id", default=None)
    graph_benchmark.add_argument("--min-path-recall", type=float, default=None)
    graph_benchmark.add_argument(
        "--verify-refresh", action="store_true",
        help="explicitly rebuild the selected workspace's derived Graph cache from stale source, then verify the exact before/after snapshot; does not modify product files",
    )
    graph_benchmark.add_argument("--json", action="store_true")
    graph_benchmark.set_defaults(func=cmd_graph_workflow_benchmark)
    graph_query = graph_sub.add_parser("query")
    graph_query_scope = graph_query.add_mutually_exclusive_group()
    graph_query_scope.add_argument("--repo-id")
    graph_query_scope.add_argument("--workspace", action="store_true", help="select workspace Task/document evidence without a product repository")
    graph_query.add_argument("--file", default="")
    graph_query.add_argument("--topic", default="")
    graph_query.add_argument("--import", dest="import_ref", default="")
    graph_query.add_argument("--symbol", default="")
    graph_query.add_argument("--callers-of", dest="callers_of", default="")
    graph_query.add_argument("--callees-of", dest="callees_of", default="")
    graph_query.add_argument("--impact-file", dest="impact_file", default="")
    graph_query.add_argument("--impact-symbol", dest="impact_symbol", default="")
    graph_query.add_argument("--task", default="")
    graph_query.add_argument("--artifact", default="")
    graph_query.add_argument("--in-file", dest="in_file", default="")
    graph_query.add_argument("--depth", type=int, default=1)
    graph_query.add_argument("--full", action="store_true", help="include raw graph nodes, edges, and full provider diagnostics")
    graph_query.add_argument("--json", action="store_true")
    graph_query.set_defaults(func=cmd_graph_query)

    history = sub.add_parser("history")
    history_sub = history.add_subparsers(dest="history_command", required=True, parser_class=RepoctlArgumentParser)
    history_rebuild = history_sub.add_parser("rebuild")
    history_rebuild_target = history_rebuild.add_mutually_exclusive_group()
    history_rebuild_target.add_argument("--repo-id")
    history_rebuild_target.add_argument("--workspace", action="store_true")
    history_rebuild.add_argument("--json", action="store_true")
    history_rebuild.set_defaults(func=cmd_history_rebuild)

    graph_search = graph_sub.add_parser("search", help="Source-linked evidence search (read only)")
    graph_search.add_argument("query")
    graph_search.add_argument("--repo-id")
    graph_search.add_argument(
        "--mode",
        default="",
        help="auto, startup-reading, code-location, call-impact, file-impact, authority, contract, past-decision, failure-mode, or invariant",
    )
    graph_search.add_argument("--format", choices=["text", "markdown"], default="text", help="human-readable output format; use --json for machine output")
    graph_search.add_argument("--explain", action="store_true")
    graph_search.add_argument("--full", action="store_true", help="include full evidence and source diagnostics in JSON output")
    graph_search.add_argument("--json", action="store_true")
    graph_search.set_defaults(func=cmd_graph_search)

    knowledge = sub.add_parser("knowledge")
    knowledge_sub = knowledge.add_subparsers(dest="knowledge_command", required=True, parser_class=RepoctlArgumentParser)
    knowledge_add = knowledge_sub.add_parser("add", help="Save one reusable decision, invariant, or failure mode.")
    knowledge_add_scope = knowledge_add.add_mutually_exclusive_group(required=True)
    knowledge_add_scope.add_argument("--repo-id")
    knowledge_add_scope.add_argument("--workspace", action="store_true", help="select workspace Task/document evidence without a product repository")
    knowledge_add.add_argument("--kind", choices=sorted(["decision", "failure_mode", "invariant"]), default="decision")
    knowledge_add_claim = knowledge_add.add_mutually_exclusive_group(required=True)
    knowledge_add_claim.add_argument("--claim")
    knowledge_add_claim.add_argument("--claim-file")
    knowledge_add_reason = knowledge_add.add_mutually_exclusive_group(required=True)
    knowledge_add_reason.add_argument("--reason")
    knowledge_add_reason.add_argument("--reason-file")
    knowledge_add.add_argument("--source", action="append", required=True, help="workspace-relative source path; repeat as needed")
    knowledge_add.add_argument("--applies-to", action="append", default=[], help="selected-repository file governed by the record; repeat as needed")
    knowledge_add.add_argument("--replaces", action="append", default=[], help="prior Knowledge record explicitly corrected or replaced; repeat as needed")
    knowledge_add.add_argument("--author", default="", help="known author; omit when unknown")
    knowledge_add.add_argument("--json", action="store_true")
    knowledge_add.set_defaults(func=cmd_knowledge_add)
    knowledge_show = knowledge_sub.add_parser("show")
    knowledge_show.add_argument("record_id")
    knowledge_show_scope = knowledge_show.add_mutually_exclusive_group(required=True)
    knowledge_show_scope.add_argument("--repo-id")
    knowledge_show_scope.add_argument("--workspace", action="store_true", help="select workspace Task/document evidence without a product repository")
    knowledge_show.add_argument("--json", action="store_true")
    knowledge_show.set_defaults(func=cmd_knowledge_show)
    knowledge_query = knowledge_sub.add_parser("query")
    knowledge_query.add_argument("query")
    knowledge_query_scope = knowledge_query.add_mutually_exclusive_group(required=True)
    knowledge_query_scope.add_argument("--repo-id")
    knowledge_query_scope.add_argument("--workspace", action="store_true", help="select workspace Task/document evidence without a product repository")
    knowledge_query.add_argument("--include-history", action="store_true", help="also search replaced records")
    knowledge_query.add_argument("--explain", action="store_true")
    knowledge_query.add_argument("--limit", type=int, default=10)
    knowledge_query.add_argument("--full", action="store_true", help="include all Knowledge source digests and resolution diagnostics")
    knowledge_query.add_argument("--json", action="store_true")
    knowledge_query.set_defaults(func=cmd_knowledge_query)
    knowledge_status_parser = knowledge_sub.add_parser("status")
    knowledge_status_parser_scope = knowledge_status_parser.add_mutually_exclusive_group(required=True)
    knowledge_status_parser_scope.add_argument("--repo-id")
    knowledge_status_parser_scope.add_argument("--workspace", action="store_true", help="select workspace Task/document evidence without a product repository")
    knowledge_status_parser.add_argument("--json", action="store_true")
    knowledge_status_parser.set_defaults(func=cmd_knowledge_status)
    knowledge_check = knowledge_sub.add_parser("check")
    knowledge_check_scope = knowledge_check.add_mutually_exclusive_group(required=True)
    knowledge_check_scope.add_argument("--repo-id")
    knowledge_check_scope.add_argument("--workspace", action="store_true", help="select workspace Task/document evidence without a product repository")
    knowledge_check.add_argument("--json", action="store_true")
    knowledge_check.set_defaults(func=cmd_knowledge_check)
    knowledge_migrate = knowledge_sub.add_parser("migrate", help="One-time explicit conversion from v1 source records to current v2; dry-run first.")
    knowledge_migrate_scope = knowledge_migrate.add_mutually_exclusive_group(required=True)
    knowledge_migrate_scope.add_argument("--repo-id")
    knowledge_migrate_scope.add_argument("--workspace", action="store_true")
    knowledge_migrate.add_argument("--record-id", default="", help="select one legacy ID for explicit reason/source repair")
    knowledge_migrate.add_argument("--reason", default="", help="user-verified technical reason for the selected record")
    knowledge_migrate.add_argument("--source", action="append", default=[], help="user-verified source path for the selected record; repeatable")
    knowledge_migrate.add_argument("--finalize", action="store_true", help="one-time move a verified v1 out of active records and retarget exact v2 citations")
    knowledge_migrate.add_argument("--apply", action="store_true", help="write the reviewed one-time migration or finalization")
    knowledge_migrate.add_argument("--json", action="store_true")
    knowledge_migrate.set_defaults(func=cmd_knowledge_migrate)
    knowledge_rebuild = knowledge_sub.add_parser("rebuild", help="Refresh the derived Knowledge projection from saved records.")
    knowledge_rebuild_scope = knowledge_rebuild.add_mutually_exclusive_group(required=True)
    knowledge_rebuild_scope.add_argument("--repo-id")
    knowledge_rebuild_scope.add_argument("--workspace", action="store_true", help="select workspace Task/document evidence without a product repository")
    knowledge_rebuild.add_argument("--json", action="store_true")
    knowledge_rebuild.set_defaults(func=cmd_knowledge_rebuild)

    upgrade = sub.add_parser("upgrade")
    upgrade_sub = upgrade.add_subparsers(dest="upgrade_command", required=True, parser_class=RepoctlArgumentParser)
    upgrade_status_parser = upgrade_sub.add_parser("status")
    upgrade_status_parser.add_argument("--json", action="store_true")
    upgrade_status_parser.set_defaults(func=cmd_upgrade_status)
    upgrade_plan = upgrade_sub.add_parser("plan")
    upgrade_plan.add_argument("--workspace-root", help="workspace to upgrade; defaults to the current workspace")
    upgrade_plan.add_argument("--from", dest="source", required=True, help="repoctl release checkout or extracted artifact directory")
    upgrade_plan.add_argument("--output", help="optional path for a plan artifact; omitted keeps the command read-only")
    upgrade_plan.add_argument("--json", action="store_true")
    upgrade_plan.set_defaults(func=cmd_upgrade_plan)
    upgrade_postflight = upgrade_sub.add_parser("postflight", help="Validate an upgraded workspace in a fresh process.")
    upgrade_postflight.add_argument("--workspace-root", help="workspace to inspect; defaults to the current workspace")
    upgrade_postflight.add_argument("--json", action="store_true")
    upgrade_postflight.set_defaults(func=cmd_upgrade_postflight)
    upgrade_apply = upgrade_sub.add_parser("apply")
    upgrade_apply.add_argument("--workspace-root", help="workspace to upgrade; defaults to the current workspace")
    upgrade_apply.add_argument("--plan-file", required=True)
    upgrade_apply.add_argument("--json", action="store_true")
    upgrade_apply.set_defaults(func=cmd_upgrade_apply)
    return parser


def _requires_template_document_contract(command: str) -> bool:
    # No operation may read/write or build projections for an unknown document
    # major. --version and --help are handled by argparse before dispatch.
    return command != "repoctl"


def _contract_workspace_for_args(args: argparse.Namespace) -> Path:
    # Upgrade commands may explicitly inspect a different workspace root.
    explicit = getattr(args, "workspace_root", None)
    return Path(explicit).resolve() if explicit else _workspace_root_or_cwd()


def _run_cli(parser: argparse.ArgumentParser, raw_argv: list[str]) -> int:
    json_requested = "--json" in raw_argv
    try:
        args = parser.parse_args(raw_argv)
    except RepoctlArgparseError as error:
        bind_debug_command(error.command)
        observe_problem("argparse_error")
        if json_requested:
            command = error.command
            help_command = repoctl_command_prefix() + (f" {command.replace('.', ' ')}" if command != "repoctl" else "") + " --help"
            _json({"ok": False, "command": command, "data": {}, "problems": [{"severity": "error", "code": "argparse_error", "message": str(error)}], "warnings": [], "next_actions": [{"label": "Show command help", "command": help_command}]})
        else:
            print(f"repoctl: {error}", file=sys.stderr)
        return 2
    bind_debug_command(str(args.command_id), args, raw_argv=raw_argv)
    try:
        # The document contract gates every Task/Board lifecycle entrypoint.
        # Apply the check before a handler can read, create, migrate, or archive it.
        if _requires_template_document_contract(str(args.command_id)):
            require_compatible_template_contract(_contract_workspace_for_args(args))
        return args.func(args)
    except RepoctlError as error:
        observe_problem(error.code)
        if getattr(args, "json", False):
            problem = {"severity": "error", "code": error.code, "message": str(error)}
            if error.path:
                problem["path"] = error.path
            if error.cause_code:
                problem["cause_code"] = error.cause_code
            error_data = _error_data(args, error)
            error_data.update(getattr(error, "data", {}))
            payload = {"ok": False, "command": args.command_id, "data": error_data, "problems": [problem], "warnings": []}
            if str(args.command_id).startswith("task."):
                payload["next_actions"] = [
                    *_task_next_actions([problem], error_data),
                    *_next_actions_for_problems([problem], data=error_data),
                ]
            _json(payload)
        else:
            print(f"repoctl: {error}", file=sys.stderr)
        return 2
    except OSError as error:
        observe_problem("io_error")
        message = str(error)
        if getattr(args, "json", False):
            _json({"ok": False, "command": args.command_id, "data": {}, "problems": [{"severity": "error", "code": "io_error", "message": message}], "warnings": []})
        else:
            print(f"repoctl: {message}", file=sys.stderr)
        return 2


def _debug_setting_error(error: RepoctlError, *, json_requested: bool) -> int:
    if json_requested:
        problem: dict[str, Any] = {"severity": "error", "code": error.code, "message": str(error)}
        if error.path:
            problem["path"] = error.path
        _json({"ok": False, "command": "repoctl", "data": {}, "problems": [problem], "warnings": []})
    else:
        print(f"repoctl: {error}", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    raw_argv = list(argv) if argv is not None else sys.argv[1:]
    root = _workspace_root_or_cwd()
    try:
        enabled = debug_mode(root)
    except RepoctlError as error:
        return _debug_setting_error(error, json_requested="--json" in raw_argv)
    if not enabled:
        return _run_cli(parser, raw_argv)

    # A rejected document command must not write even an optional debug event.
    # Preflight before begin_debug(); let _run_cli render the usual JSON error.
    try:
        preflight = parser.parse_args(raw_argv)
    except RepoctlArgparseError:
        preflight = None
    if preflight is not None and _requires_template_document_contract(str(preflight.command_id)):
        try:
            require_compatible_template_contract(_contract_workspace_for_args(preflight))
        except RepoctlError:
            return _run_cli(parser, raw_argv)

    if preflight is not None and str(preflight.command_id) in {"upgrade.plan", "upgrade.apply"}:
        try:
            require_upgrade_target(_contract_workspace_for_args(preflight))
        except RepoctlError:
            return _run_cli(parser, raw_argv)

    token = begin_debug(raw_argv)
    exit_code = 1
    started = time.perf_counter()
    try:
        exit_code = _run_cli(parser, raw_argv)
        return exit_code
    except SystemExit as error:
        if isinstance(error.code, int):
            exit_code = error.code
        raise
    finally:
        try:
            finish_debug(
                root,
                token,
                exit_code=exit_code,
                duration_ms=round((time.perf_counter() - started) * 1000),
            )
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
