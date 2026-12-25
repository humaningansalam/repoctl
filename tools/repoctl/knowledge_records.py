from __future__ import annotations

import hashlib
import json
import re
import stat
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import uuid4

from .io import Problem, RepoctlError, atomic_write
from .markdown import parse_frontmatter, section_body
from .repositories import (
    resolve_repo_selector_path,
    RepoSelectorStatus,
    repo_layout,
)
from .tasks import Task, load_task


RECORDS_DIR = Path("docs/knowledge/records")


def _workspace_path(root: Path, value: str) -> Path:
    relative = PurePosixPath(value)
    if not value or relative.is_absolute() or ".." in relative.parts or "\\" in value:
        raise ValueError("source must be a workspace-relative path")
    path = root / relative
    path.resolve().relative_to(root.resolve())
    return path


def _source_digest(path: Path) -> str:
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("source must be a regular file")
    with path.open("rb") as stream:
        return "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()


def _section_digest(content: str) -> str:
    return "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()


def _task_source_digest(root: Path, path: Path, record: dict[str, Any], section: str) -> str:
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("source must be a regular file")
    task = load_task(path, root)
    if task.id != record["from_task"]["id"] or task.repo_id != record.get("repo_id", ""):
        raise RepoctlError("Cited Task ID or scope changed", code="task_source_identity_changed")
    return _section_digest(section_body(task.body, section))


def _has_authored_content(body: str) -> bool:
    return bool(re.sub(r"<!--.*?(?:-->|$)", "", body, flags=re.DOTALL).strip())


def knowledge_promotion(task_id: str, path: str, body: str) -> dict[str, str] | None:
    try:
        content = section_body(body, "Knowledge")
    except RepoctlError as error:
        if error.code in {"missing_section", "duplicate_section"}:
            return None
        raise
    if _has_authored_content(content):
        return {"task_id": task_id, "path": path, "section": "Knowledge"}
    return None


def _read_note(relative: str, content: bytes) -> dict[str, Any] | None:
    fields, body = parse_frontmatter(content.decode("utf-8"))
    prose = re.sub(r"<!--.*?-->", "", body, flags=re.DOTALL)
    if not any(line.strip() and not line.lstrip().startswith("#") for line in prose.splitlines()):
        return None
    metadata = {
        key: fields[key] for key in (
            "repo_id", "kind", "reason", "author", "status", "source_refs", "applies_to", "replaces", "from_task",
            "verified_at", "deprecated_at", "deprecated_reason", "superseded_by", "superseded_at",
        )
        if key in fields
    }
    if isinstance(metadata.get("applies_to"), list):
        metadata["applies_to"] = {"paths": metadata["applies_to"]}
    return {
        "repo_id": "", "kind": "note", **metadata,
        "id": fields.get("id", "K-note-" + hashlib.sha256(relative.encode()).hexdigest()[:24]),
        "recorded_at": str(fields.get("recorded_at") or fields.get("date") or ""), "claim": body.strip(),
    }


def _validate_record(record: dict[str, Any]) -> None:
    if not isinstance(record.get("id"), str) or not record["id"].strip():
        raise ValueError("record must have a text ID")
    if not isinstance(record.get("claim"), str) or not record["claim"].strip():
        raise ValueError("record has no claim")
    for field in ("repo_id", "kind", "reason", "author", "recorded_at", "verified_at",
                  "deprecated_at", "deprecated_reason", "superseded_by", "superseded_at"):
        if field in record and not isinstance(record[field], str):
            raise ValueError(f"record {field} must be text")
    refs = record.get("source_refs", [])
    if not isinstance(refs, list) or any(
        not isinstance(ref, dict)
        or not isinstance(ref.get("path"), str) or not ref["path"]
        or not isinstance(ref.get("content_sha256"), str) or not ref["content_sha256"]
        for ref in refs
    ):
        raise ValueError("record source_refs must contain paths and content hashes")
    applies = record.get("applies_to", {})
    if (not isinstance(applies, dict) or not isinstance(applies.get("paths", []), list)
            or any(not isinstance(value, str) or not value for value in applies.get("paths", []))):
        raise ValueError("record applies_to.paths must be a list of paths")
    replaces = record.get("replaces", [])
    if not isinstance(replaces, list) or any(not isinstance(value, str) or not value for value in replaces):
        raise ValueError("record replaces must be a list of IDs")
    origin = record.get("from_task")
    if "from_task" in record:
        if not isinstance(origin, dict) or any(not isinstance(origin.get(key), str) or not origin[key]
                                               for key in ("id", "path", "section")):
            raise ValueError("record from_task must identify a Task path and section")
    for ref in refs:
        if "section" in ref and (origin is None or ref["section"] != origin["section"] or ref["path"] != origin["path"]):
            raise ValueError("section source references must match the recorded Task origin")


def _read_records(
    root: Path, *, repo_id: str | None, include_workspace: bool = False,
) -> tuple[list[dict[str, Any]], list[Problem]]:
    """Load only the authored Knowledge store. Task records have their own lifecycle."""
    scopes = None if repo_id is None else {repo_id}
    if scopes is not None and include_workspace:
        scopes.add("")
    by_id: dict[str, dict[str, Any]] = {}
    ambiguous: set[str] = set()
    problems: list[Problem] = []
    folder = root / RECORDS_DIR
    notes = (p for p in folder.parent.glob("*.md") if p.name.casefold() != "readme.md" and not p.name.startswith("."))
    for path in [*sorted(folder.glob("*.json")), *sorted(notes)]:
        relative = path.relative_to(root).as_posix()
        try:
            _workspace_path(root, relative)
            if path.is_symlink() or not path.is_file():
                raise ValueError("Expected a regular Knowledge file")
            content = path.read_bytes()
            if path.suffix == ".md":
                record = _read_note(relative, content)
                if record is None:
                    continue
            else:
                record = json.loads(content)
                if not isinstance(record, dict):
                    raise ValueError("record must be an object")
                if record.get("id") != path.stem:
                    raise ValueError("record ID does not match its filename")
            if str(record.get("status") or "").casefold() in {"draft", "archived", "canceled"}:
                continue
            scope = record.get("repo_id", "")
            if scopes is not None and isinstance(scope, str) and scope not in scopes:
                continue
            _validate_record(record)
            key = record["id"]
            if key in by_id:
                ambiguous.add(key)
                problems.append(Problem("error", "duplicate_knowledge_id", "Multiple files provide this Knowledge ID", relative))
            by_id[key] = {**record, "_content_sha256": "sha256:" + hashlib.sha256(content).hexdigest(), "_path": relative}
        except (OSError, UnicodeError, ValueError, RuntimeError) as exc:
            code = "knowledge_note_unreadable" if path.suffix == ".md" else "knowledge_record_unreadable"
            problems.append(Problem("error", code, str(exc), relative))
    return [record for key, record in by_id.items() if key not in ambiguous], problems


def _superseded_ids(records: list[dict[str, Any]]) -> set[str]:
    present = {(str(record.get("repo_id") or ""), str(record["id"])) for record in records}
    return {record["id"] for record in records if str(record.get("status") or "").casefold() == "superseded"} | {
        str(value)
        for record in records
        for value in record.get("replaces", [])
        if (str(record.get("repo_id") or ""), str(value)) in present
    }


def _deprecated_ids(records: list[dict[str, Any]]) -> set[str]:
    return {record["id"] for record in records if str(record.get("status") or "").casefold() == "deprecated"}


def _record_status(record: dict[str, Any], superseded: set[str], deprecated: set[str] | None = None) -> str:
    if str(record.get("status") or "").casefold() == "deprecated" or (deprecated and record["id"] in deprecated):
        return "deprecated"
    if record["id"] in superseded:
        return "superseded"
    return "active"


def _write_record(root: Path, record: dict[str, Any]) -> bool:
    path = root / record["_path"]
    if path.suffix != ".json":
        return False
    public = {key: value for key, value in record.items() if not key.startswith("_")}
    atomic_write(path, json.dumps(public, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    return True


def add_knowledge_record(
    root: Path,
    *,
    repo_id: str,
    claim: str,
    kind: str = "",
    reason: str = "",
    sources: list[str] | None = None,
    applies_to: list[str] | None = None,
    replaces: list[str] | None = None,
    author: str = "",
    from_task: Task | None = None,
    section: str = "Knowledge",
    dry_run: bool = False,
) -> tuple[dict[str, Any], list[Problem], list[Problem]]:
    """Save an explicit claim and any references supplied by its author."""
    problems: list[Problem] = []
    origin = None
    if from_task is not None:
        if repo_id != from_task.repo_id:
            raise RepoctlError("The Task belongs to a different scope", code="task_scope_mismatch", path=from_task.rel_path)
        section = section.removeprefix("## ")
        try:
            claim = section_body(from_task.body, section)
        except RepoctlError as error:
            raise RepoctlError(str(error), code=error.code, path=from_task.rel_path) from error
        if not _has_authored_content(claim):
            raise RepoctlError("The Task section has no authored content", code="knowledge_claim_required", path=from_task.rel_path)
        origin = {"id": from_task.id, "path": from_task.rel_path, "section": section}
    elif not claim.strip():
        problems.append(
            Problem("error", "knowledge_claim_required", "Knowledge requires a claim")
        )
    applicability: list[str] = []
    for value in applies_to or []:
        resolution = resolve_repo_selector_path(value)
        if resolution.status != RepoSelectorStatus.RESOLVED:
            problems.append(
                Problem(
                    "error",
                    "knowledge_path_invalid",
                    "invalid applicability path",
                    value,
                )
            )
        elif resolution.path not in applicability:
            applicability.append(resolution.path)
    refs: list[dict[str, str]] = []
    seen_sources: set[str] = set()
    if from_task is not None:
        seen_sources.add(from_task.rel_path)
        refs.append({"path": from_task.rel_path, "section": section, "content_sha256": _section_digest(claim)})
    for value in sources or []:
        try:
            path = _workspace_path(root, value)
            relative = path.relative_to(root).as_posix()
            if relative in seen_sources:
                continue
            seen_sources.add(relative)
            refs.append({"path": relative, "content_sha256": _source_digest(path)})
        except (OSError, ValueError, RuntimeError) as exc:
            problems.append(
                Problem("error", "knowledge_source_unavailable", str(exc), value)
            )
    if problems:
        return {}, problems, []
    record: dict[str, Any] = {"repo_id": repo_id, "claim": claim if origin else claim.strip()}
    if origin:
        record["from_task"] = origin
    for field, value in (("kind", kind), ("reason", reason), ("author", author)):
        if value.strip():
            record[field] = value.strip()
    if refs:
        record["source_refs"] = sorted(refs, key=lambda ref: ref["path"])
    if applicability:
        record["applies_to"] = {"paths": sorted(applicability)}
    replacement_ids = sorted(set(replaces or []))
    if replacement_ids:
        record["replaces"] = replacement_ids

    existing, _ = _read_records(root, repo_id=repo_id)
    superseded = _superseded_ids(existing)
    for saved in existing:
        if saved["id"] in superseded and not origin:
            continue
        if _record_for_comparison(saved) == _record_for_comparison(record):
            public = {key: value for key, value in saved.items() if not key.startswith("_")}
            result = {"record": public, "record_path": saved["_path"]}
            if dry_run:
                result["dry_run"] = True
            return result, [], []
    known = {saved["id"] for saved in existing}
    for target in replacement_ids:
        if target not in known:
            problems.append(Problem("error", "knowledge_replaces_missing", "replacement target is not in this scope", target))
        elif target in superseded:
            problems.append(Problem("error", "knowledge_already_replaced", "replace the current record instead", target))
    if problems:
        return {}, problems, []
    now = datetime.now(UTC)
    record_id = f"K-{now:%Y%m%dT%H%M%SZ}-{uuid4().hex[:12]}"
    record.update(id=record_id, recorded_at=now.isoformat(timespec="seconds").replace("+00:00", "Z"))
    path = root / RECORDS_DIR / f"{record_id}.json"
    if not dry_run:
        atomic_write(path, json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
        for saved in existing:
            if saved["id"] not in replacement_ids:
                continue
            updated = {**saved, "superseded_by": record_id, "superseded_at": record["recorded_at"]}
            _write_record(root, updated)
    result = {"record": record, "record_path": path.relative_to(root).as_posix()}
    if dry_run:
        result["dry_run"] = True
    return result, [], []


def _record_for_comparison(record: dict[str, Any]) -> dict[str, Any]:
    fields = ("repo_id", "claim", "kind", "reason", "author", "source_refs", "applies_to", "replaces", "from_task")
    comparable = {key: record[key] for key in fields if key in record}
    if origin := comparable.get("from_task"):
        # The original citation is evidence of publication. Unrelated Task edits and moves do not rewrite it.
        comparable["from_task"] = {"id": origin["id"], "section": origin["section"]}
        comparable["source_refs"] = [ref for ref in record.get("source_refs", []) if ref["path"] != origin["path"]]
    return comparable


def _source_statuses(root: Path, record: dict[str, Any]) -> list[dict[str, str]]:
    results: list[dict[str, str]] = []
    for source in record.get("source_refs", []):
        value = source["path"]
        recorded = source["content_sha256"]
        section = source.get("section")
        current = ""
        error = ""
        cause_code = ""
        try:
            path = _workspace_path(root, value)
            current = _task_source_digest(root, path, record, section) if section is not None else _source_digest(path)
            status = "unchanged" if current == recorded else "changed"
        except FileNotFoundError:
            status = "missing"
        except RepoctlError as exc:
            status = {"missing_section": "missing", "task_source_identity_changed": "changed"}.get(exc.code, "unavailable")
            error, cause_code = str(exc), exc.code
        except (OSError, ValueError, RuntimeError) as exc:
            status = "unavailable"
            error = str(exc)
        item = {
            "path": value,
            "status": status,
            "recorded_sha256": recorded,
            "current_sha256": current,
        }
        if error:
            item["error"] = error
        if section is not None:
            item["section"] = section
        if cause_code:
            item["cause_code"] = cause_code
        results.append(item)
    return results


def _public_record(
    root: Path, record: dict[str, Any], *, status: str, observe_sources: bool
) -> dict[str, Any]:
    result = {
        **{key: value for key, value in record.items() if not key.startswith("_")},
        "content_sha256": record["_content_sha256"],
        "status": status,
    }
    if observe_sources:
        result["source_statuses"] = _source_statuses(root, record)
    return result


def _source_problems(sources: list[dict[str, str]]) -> list[Problem]:
    messages = {
        "changed": "source bytes differ from the saved reference",
        "missing": "source file is missing",
        "unavailable": "source cannot be read",
    }
    return [
        Problem(
            "warning", "knowledge_source_" + source["status"],
            source.get("error", messages[source["status"]]), source["path"], source.get("cause_code"),
        )
        for source in sources
        if source["status"] != "unchanged"
    ]


def knowledge_status(root: Path, *, repo_id: str | None) -> dict[str, Any]:
    records, problems = _read_records(root, repo_id=repo_id)
    superseded = _superseded_ids(records)
    deprecated = _deprecated_ids(records)
    inactive = superseded | deprecated
    statuses = {
        "active": len(records) - len(inactive),
        "superseded": len(superseded),
    }
    if deprecated:
        statuses["deprecated"] = len(deprecated)
    return {
        "repo_id": repo_id,
        "record_count": len(records),
        "record_statuses": statuses,
        "problems": [problem.to_dict() for problem in problems],
    }


def show_knowledge_record(
    root: Path, *, record_id: str, repo_id: str | None
) -> tuple[dict[str, Any], list[Problem]]:
    records, problems = _read_records(root, repo_id=repo_id)
    superseded = _superseded_ids(records)
    deprecated = _deprecated_ids(records)
    for record in records:
        if record["id"] == record_id:
            return {
                "record": _public_record(
                    root,
                    record,
                    status=_record_status(record, superseded, deprecated),
                    observe_sources=True,
                ),
                "path": record["_path"],
            }, problems
    return {}, [
        *problems,
        Problem(
            "error",
            "knowledge_record_not_found",
            "Knowledge record not found",
            record_id,
        ),
    ]


def check_knowledge_records(
    root: Path, *, repo_id: str | None, include_superseded: bool = False,
) -> tuple[dict[str, Any], list[Problem]]:
    records, problems = _read_records(root, repo_id=repo_id)
    superseded = _superseded_ids(records)
    deprecated = _deprecated_ids(records)
    inactive = superseded | deprecated
    results: list[dict[str, Any]] = []
    for record in records:
        if not include_superseded and record["id"] in inactive:
            continue
        item = _public_record(
            root,
            record,
            status=_record_status(record, superseded, deprecated),
            observe_sources=True,
        )
        results.append(item)
        problems.extend(_source_problems(item["source_statuses"]))
    return {
        "repo_id": repo_id,
        "record_count": len(results),
        "records": results,
    }, problems


def resolve_knowledge_record(
    root: Path, *, record_id: str, repo_id: str | None,
) -> tuple[dict[str, Any] | None, list[Problem]]:
    records, problems = _read_records(root, repo_id=repo_id)
    for record in records:
        if record["id"] == record_id:
            return record, problems
    return None, [*problems, Problem("error", "knowledge_record_not_found", "Knowledge record not found", record_id)]


def stale_knowledge_records(
    root: Path, *, repo_id: str | None,
) -> tuple[dict[str, Any], list[Problem]]:
    records, problems = _read_records(root, repo_id=repo_id)
    superseded = _superseded_ids(records)
    deprecated = _deprecated_ids(records)
    inactive = superseded | deprecated
    active = [record for record in records if record["id"] not in inactive]
    stale: list[dict[str, Any]] = []
    for record in active:
        statuses = _source_statuses(root, record)
        if any(item["status"] != "unchanged" for item in statuses):
            stale.append({
                "id": record["id"], "repo_id": record.get("repo_id", ""), "path": record["_path"],
                "claim": record["claim"], "kind": record.get("kind", ""),
                "source_statuses": statuses,
            })
    return {
        "repo_id": repo_id,
        "record_count": len(active),
        "stale_count": len(stale),
        "records": stale,
    }, problems


def verify_knowledge_record(
    root: Path, *, record_id: str, repo_id: str | None, accept: bool = False,
) -> tuple[dict[str, Any], list[Problem], list[Problem]]:
    record, problems = resolve_knowledge_record(root, record_id=record_id, repo_id=repo_id)
    if record is None:
        return {}, problems, []
    records, _ = _read_records(root, repo_id=repo_id)
    status = _record_status(record, _superseded_ids(records), _deprecated_ids(records))
    if status != "active":
        return {}, [*problems, Problem("error", "knowledge_record_inactive", f"Knowledge record is {status}", record["_path"])], []
    statuses = _source_statuses(root, record)
    stale = [item for item in statuses if item["status"] != "unchanged"]
    if stale and not accept:
        return {
            "record_id": record_id,
            "verified": False,
            "source_statuses": statuses,
        }, [*problems, Problem(
            "error", "knowledge_verify_requires_accept",
            "A cited source changed or is unavailable; review the claim and rerun with --accept",
            record["_path"],
        )], []
    updated = {**record}
    refs = []
    updated_count = 0
    for ref, status_item in zip(record.get("source_refs", []), statuses):
        current = status_item.get("current_sha256") or ""
        if current and current != ref["content_sha256"]:
            updated_count += 1
            refs.append({**ref, "content_sha256": current})
        else:
            refs.append(dict(ref))
    if refs:
        updated["source_refs"] = refs
    updated["verified_at"] = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    if not _write_record(root, updated):
        return {}, [*problems, Problem("error", "knowledge_record_not_writable",
                                      "Only JSON Knowledge records can be verified in place", record["_path"])], []
    refreshed, _ = resolve_knowledge_record(root, record_id=record_id, repo_id=repo_id)
    assert refreshed is not None
    public = _public_record(root, refreshed, status="active", observe_sources=True)
    warnings = _source_problems(public["source_statuses"])
    return {
        "record": public,
        "verified": True,
        "verified_at": public["verified_at"],
        "updated_sources": updated_count,
        "source_statuses": public["source_statuses"],
    }, problems, warnings


def deprecate_knowledge_record(
    root: Path, *, record_id: str, repo_id: str | None, reason: str = "",
) -> tuple[dict[str, Any], list[Problem]]:
    record, problems = resolve_knowledge_record(root, record_id=record_id, repo_id=repo_id)
    if record is None:
        return {}, problems
    updated = {**record, "status": "deprecated",
               "deprecated_at": datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")}
    if reason.strip():
        updated["deprecated_reason"] = reason.strip()
    if not _write_record(root, updated):
        return {}, [*problems, Problem("error", "knowledge_record_not_writable",
                                      "Only JSON Knowledge records can be deprecated in place", record["_path"])]
    refreshed, _ = resolve_knowledge_record(root, record_id=record_id, repo_id=repo_id)
    assert refreshed is not None
    public = _public_record(root, refreshed, status="deprecated", observe_sources=True)
    return {"record": public, "status": "deprecated"}, problems


def query_knowledge_records(
    root: Path,
    *,
    repo_id: str | None,
    query: str,
    include_superseded: bool = False,
    limit: int = 10,
) -> tuple[dict[str, Any], list[Problem], list[Problem]]:
    records, problems = _read_records(root, repo_id=repo_id)
    superseded = _superseded_ids(records)
    deprecated = _deprecated_ids(records)
    inactive = superseded | deprecated
    needle = query.strip().casefold()
    terms = list(dict.fromkeys(_SEARCH_TERM.findall(needle)))
    if needle and not re.search(r"\w", needle):
        terms = [needle]
    ranked: list[tuple[bool, list[str], dict[str, Any]]] = []
    for record in records:
        if not include_superseded and record["id"] in inactive:
            continue
        fields = [
            str(record.get(key) or "").casefold()
            for key in ("id", "claim", "reason", "kind")
        ]
        paths = [
            *record.get("applies_to", {}).get("paths", []),
            *(ref["path"] for ref in record.get("source_refs", [])),
        ]
        text = "\n".join([*fields, *paths]).casefold()
        matched_terms = [term for term in terms if term in text]
        exact_match = bool(needle) and needle in fields[:2]
        if terms and not matched_terms:
            continue
        ranked.append((exact_match, matched_terms, record))
    ranked.sort(key=lambda item: (not item[0], -len(item[1]), item[2]["id"]))
    results: list[dict[str, Any]] = []
    warnings: list[Problem] = []
    selected = ranked if limit < 0 else ranked[:limit]
    for exact_match, matched_terms, record in selected:
        public = _public_record(
            root,
            record,
            status=_record_status(record, superseded, deprecated),
            observe_sources=True,
        )
        warnings.extend(_source_problems(public["source_statuses"]))
        results.append({
            "record": public,
            "path": record["_path"],
            "exact_match": exact_match,
            "matched_terms": matched_terms,
        })
    return {
        "repo_id": repo_id,
        "query": {"text": query, "include_superseded": include_superseded},
        "results": results,
        "record_count": len(records),
        "matched_count": len(ranked),
        "result_count": len(results),
        "truncated": len(ranked) > len(results),
    }, problems, warnings


# Common words alone carry little information about the subject of a new task.
_SEARCH_TERM = re.compile(r"\w+(?:[./-]+\w+)*")
_CONTEXT_STOP_WORDS = frozenset(
    "a an as at be by in is it of on or to the and for with that this from are into then when will under use update fix check "
    "작업 확인 검토 관련 변경 수정 위한 대한".split()
)


def context_terms(context: str) -> set[str]:
    return {term for term in _SEARCH_TERM.findall(context.casefold()) if len(term) >= 2} - _CONTEXT_STOP_WORDS


def related_knowledge(
    root: Path, *, repo_id: str, context: str,
) -> tuple[dict[str, Any], list[Problem]]:
    """Return relevant, current notes for a caller's product and the workspace."""
    warnings: list[Problem] = []
    if not repo_id:
        try:
            targets = repo_layout(root).targets
            if len(targets) == 1:
                repo_id = targets[0].id
        except (RepoctlError, OSError, UnicodeError) as exc:
            warnings.append(Problem("warning", "knowledge_scope_unavailable", str(exc)))
    records, problems = _read_records(root, repo_id=repo_id, include_workspace=True)
    warnings.extend(Problem("warning", p.code, p.message, p.path) for p in problems)
    superseded = _superseded_ids(records)
    deprecated = _deprecated_ids(records)
    inactive = superseded | deprecated
    active = [record for record in records if record["id"] not in inactive]
    terms = context_terms(context)

    ranked = []
    for record in active:
        paths = [path.casefold() for path in record.get("applies_to", {}).get("paths", [])]
        paths.extend(ref["path"].casefold() for ref in record.get("source_refs", []))
        mentions_file = any(
            term == path or term.endswith("/" + path) or term == PurePosixPath(path).name
            for path in paths for term in terms
        )
        subject = " ".join([record["claim"], record.get("reason", ""), *paths]).casefold()
        common = terms.intersection(_SEARCH_TERM.findall(subject))
        if mentions_file or common:
            stamp = re.sub(r"\D", "", str(record.get("recorded_at") or ""))[:14]
            ranked.append(((mentions_file, len(common), stamp, record["id"]), record))

    ranked.sort(key=lambda item: item[0], reverse=True)
    selected = []
    stale_records = []
    clean_count = 0
    truncated = False
    for _rank, record in ranked:
        statuses = _source_statuses(root, record)
        observed = _source_problems(statuses)
        claim = record["claim"]
        if observed:
            warnings.extend(observed)
            if len(stale_records) < 5:
                stale_records.append({
                    "id": record["id"], "repo_id": record.get("repo_id", ""), "path": record["_path"],
                    "kind": record.get("kind", ""), "claim": claim[:400], "claim_truncated": len(claim) > 400,
                    "source_statuses": statuses,
                })
            continue
        if clean_count == 5:
            truncated = True
            continue
        clean_count += 1
        selected.append({
            "id": record["id"], "repo_id": record.get("repo_id", ""), "path": record["_path"],
            "kind": record.get("kind", ""), "recorded_at": record.get("recorded_at", ""),
            "source_paths": [ref["path"] for ref in record.get("source_refs", [])],
            "claim": claim[:400], "claim_truncated": len(claim) > 400,
        })
    return {"repo_id": repo_id, "available_count": len(active), "records": selected,
            "stale_records": stale_records, "truncated": truncated}, warnings


def observe_graph_knowledge(root: Path, nodes: list[dict[str, Any]]) -> list[Problem]:
    """Check citations on returned nodes against today's workspace, outside the stored snapshot."""
    warnings: list[Problem] = []
    for node in nodes:
        if node.get("kind") == "knowledge":
            facts = node.get("facts", {})
            record = facts.get("record", {})
            observed = {**record, "source_statuses": _source_statuses(root, record)}
            node["facts"] = {**facts, "record": observed}
            warnings.extend(_source_problems(observed["source_statuses"]))
    return warnings


def knowledge_records_for_graph(
    root: Path, *, repo_id: str
) -> tuple[list[dict[str, Any]], list[Problem]]:
    records, problems = _read_records(root, repo_id=repo_id)
    superseded = _superseded_ids(records)
    deprecated = _deprecated_ids(records)
    inactive = superseded | deprecated
    return [
        {**_public_record(root, record, status="active", observe_sources=False), "record_path": record["_path"]}
        for record in records
        if record["id"] not in inactive
    ], problems
