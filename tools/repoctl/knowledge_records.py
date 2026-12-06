from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import uuid4

from .io import Problem, RepoctlError, atomic_write
from .markdown import inline_plain_text, parse_frontmatter, plain_text_block, section_content, section_ranges
from .repositories import (
    resolve_repo_selector_path,
    RepoSelectorStatus,
    repo_layout,
)


RECORDS_DIR = Path("docs/knowledge/records")


def _workspace_path(root: Path, value: str) -> Path:
    relative = PurePosixPath(value)
    if not value or relative.is_absolute() or ".." in relative.parts or "\\" in value:
        raise ValueError("source must be a workspace-relative path")
    path = root / relative
    path.resolve().relative_to(root.resolve())
    return path


_DECISION_HEADINGS = {"knowledge", "decision", "decisions", "결정", "결정 사항", "결정사항"}
_RESULT_HEADINGS = {
    "result", "결과", "작업 결과", "완료 결과", "완료 요약",
    "accepted findings", "confirmed fixes",
}
# A cheap candidate check avoids parsing entire historical work logs unless they
# contain a possible ATX or Setext section. CommonMark still decides what is a heading.
_HEADING_CANDIDATE = re.compile(
    r"(?:\A|(?<=[\r\n])) {0,3}(?:##[ \t]+)?(?:"
    + "|".join(re.escape(label) for label in sorted(_DECISION_HEADINGS | _RESULT_HEADINGS))
    + r")(?=[ \t#\r\n<]|$)", re.IGNORECASE,
)


def _has_authored_content(claim: str) -> bool:
    visible = re.sub(r"<!--.*?-->", "", claim, flags=re.DOTALL)
    for line in visible.splitlines():
        text = line.strip().lstrip("-* ").strip().casefold().rstrip(".")
        if (re.search(r"\w", text) and not text.startswith(("[ ]", "todo:", "tbd:"))
                and text not in {"todo", "tbd", "none", "n/a", "done", "pass", "없음", "미정", "완료"}):
            return True
    return False


def _task_sections(body: str, status: str) -> dict[str, tuple[str, str, list[str]]]:
    sections: dict[str, tuple[str, str, list[str]]] = {}
    for section in section_ranges(body):
        heading = section.heading.removeprefix("## ")
        label = heading.casefold()
        if label in _DECISION_HEADINGS:
            kind = "task_decision"
        elif status == "done" and label in _RESULT_HEADINGS:
            kind = "task_result"
        else:
            continue
        claim = section_content(body, section)
        if not _has_authored_content(claim):
            continue
        if kind == "task_result":
            # CLI completion summaries are entered as plain text. Recover
            # literal punctuation when the entire section uses that encoding.
            literal = inline_plain_text(claim)
            if plain_text_block(literal) == claim:
                claim = literal
        _, _, values = sections.setdefault(label, (heading, kind, []))
        if claim not in values:
            values.append(claim)
    return sections


def _task_claims(
    root: Path, scopes: set[str] | None, record_ids: set[str] | None, problems: list[Problem],
) -> list[dict[str, Any]]:
    claims: list[dict[str, Any]] = []
    for folder in (root / "docs/tasks", root / "docs/archive/tasks"):
        for path in sorted(folder.glob("*.md")):
            relative = path.relative_to(root).as_posix()
            try:
                path.resolve().relative_to(root.resolve())
                if path.is_symlink():
                    raise ValueError("Task document is a symlink")
                if not path.is_file():
                    continue
                raw = path.read_bytes()
                text = raw.decode("utf-8")
                if not _HEADING_CANDIDATE.search(text):
                    continue
                fields, body = parse_frontmatter(text)
                task_id = str(fields.get("id") or "")
                scope = str(fields.get("repo_id") or "")
                status = fields.get("status")
                if not task_id or status not in {"todo", "doing", "blocked", "done"}:
                    continue
                if scopes is not None and scope not in scopes:
                    continue
                digest = "sha256:" + hashlib.sha256(raw).hexdigest()
                for label, (heading, kind, values) in _task_sections(body, status).items():
                    key = task_id if label == "knowledge" else task_id + "\0" + label
                    record_id = "K-task-" + hashlib.sha256(key.encode()).hexdigest()[:24]
                    if record_ids is not None and record_id not in record_ids:
                        continue
                    claims.append({
                        "id": record_id, "repo_id": scope, "claim": "\n\n".join(values), "kind": kind,
                        "task_id": task_id, "task_title": str(fields.get("title") or ""),
                        "source_section": heading,
                        "recorded_at": str(fields.get("completed_at") or fields.get("created") or ""),
                        "source_refs": [{"path": relative, "content_sha256": digest}],
                        "_content_sha256": digest, "_path": relative,
                    })
            except (OSError, UnicodeError, ValueError, RuntimeError) as exc:
                problems.append(Problem("error", "knowledge_task_unreadable", str(exc), relative))
    return claims


def _markdown_notes(
    root: Path, scopes: set[str] | None, record_ids: set[str] | None, problems: list[Problem],
) -> list[dict[str, Any]]:
    notes = []
    for path in sorted((root / RECORDS_DIR.parent).glob("*.md")):
        if path.name.casefold() == "readme.md" or path.name.startswith("."):
            continue
        relative = path.relative_to(root).as_posix()
        record_id = "K-note-" + hashlib.sha256(relative.encode()).hexdigest()[:24]
        if record_ids is not None and record_id not in record_ids:
            continue
        try:
            _workspace_path(root, relative)
            if path.is_symlink() or not path.is_file():
                raise ValueError("Expected a regular Markdown note")
            raw = path.read_bytes()
            fields, body = parse_frontmatter(raw.decode("utf-8"))
            scope = fields.get("repo_id", "")
            if not isinstance(scope, str):
                raise ValueError("repo_id must be a string")
            if scopes is not None and scope not in scopes:
                continue
            if str(fields.get("status") or "").casefold() in {"draft", "archived", "superseded", "canceled"}:
                continue
            prose = "\n".join(line for line in body.splitlines() if not line.lstrip().startswith("#"))
            if not _has_authored_content(prose):
                continue
            digest = "sha256:" + hashlib.sha256(raw).hexdigest()
            notes.append({
                "id": record_id, "repo_id": scope, "kind": "note", "claim": body.strip(),
                "recorded_at": str(fields.get("date") or ""),
                "source_refs": [{"path": relative, "content_sha256": digest}],
                "_content_sha256": digest, "_path": relative,
            })
        except (OSError, UnicodeError, ValueError, RuntimeError) as exc:
            problems.append(Problem("error", "knowledge_note_unreadable", str(exc), relative))
    return notes


def _read_records(
    root: Path, *, repo_id: str | None, record_ids: set[str] | None = None,
    include_workspace: bool = False, include_documents: bool = True,
) -> tuple[list[dict[str, Any]], list[Problem]]:
    records: list[dict[str, Any]] = []
    problems: list[Problem] = []
    scopes = None if repo_id is None else {repo_id}
    if scopes is not None and include_workspace:
        scopes.add("")
    for path in sorted((root / RECORDS_DIR).glob("*.json")):
        if record_ids is not None and path.stem not in record_ids:
            continue
        relative = path.relative_to(root).as_posix()
        try:
            path.resolve().relative_to(root.resolve())
            content = path.read_bytes()
            record = json.loads(content)
            if not isinstance(record, dict):
                raise ValueError("record must be an object")
            if scopes is not None and str(record.get("repo_id") or "") not in scopes:
                continue
            if record.get("id") != path.stem:
                raise ValueError("record ID does not match its filename")
            if not isinstance(record.get("claim"), str) or not record["claim"].strip():
                raise ValueError("record has no claim")
            for field in ("kind", "reason", "author"):
                if field in record and not isinstance(record[field], str):
                    raise ValueError(f"record {field} must be text")
            refs = record.get("source_refs", [])
            if not isinstance(refs, list) or any(
                not isinstance(ref, dict)
                or not isinstance(ref.get("path"), str)
                or not ref["path"]
                or not isinstance(ref.get("content_sha256"), str)
                or not ref["content_sha256"]
                for ref in refs
            ):
                raise ValueError("record source_refs must contain paths and content hashes")
            applies = record.get("applies_to", {})
            if (
                not isinstance(applies, dict)
                or not isinstance(applies.get("paths", []), list)
                or any(not isinstance(value, str) for value in applies.get("paths", []))
            ):
                raise ValueError("record applies_to.paths must be a list of paths")
            replaces = record.get("replaces", [])
            if not isinstance(replaces, list) or any(
                not isinstance(value, str) for value in replaces
            ):
                raise ValueError("record replaces must be a list of IDs")
            record["_content_sha256"] = "sha256:" + hashlib.sha256(content).hexdigest()
            record["_path"] = relative
            records.append(record)
        except (OSError, UnicodeError, ValueError, RuntimeError) as exc:
            problems.append(
                Problem("error", "knowledge_record_unreadable", str(exc), relative)
            )
    if include_documents:
        claims = _markdown_notes(root, scopes, record_ids, problems)
        if record_ids is None or any(key.startswith("K-task-") for key in record_ids):
            claims.extend(_task_claims(root, scopes, record_ids, problems))
        if claims:
            by_id = {record["id"]: record for record in records}
            ambiguous: set[str] = set()
            for claim in claims:
                key = claim["id"]
                if key in by_id:
                    ambiguous.add(key)
                    problems.append(Problem("error", "duplicate_knowledge_id",
                                            "Multiple documents provide this Knowledge ID", claim["_path"]))
                by_id[key] = claim
            records = [record for key, record in by_id.items() if key not in ambiguous]
    return records, problems


def _superseded_ids(records: list[dict[str, Any]]) -> set[str]:
    present = {(str(record.get("repo_id") or ""), str(record["id"])) for record in records}
    return {
        str(value)
        for record in records
        for value in record.get("replaces", [])
        if (str(record.get("repo_id") or ""), str(value)) in present
    }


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
) -> tuple[dict[str, Any], list[Problem], list[Problem]]:
    """Save an explicit claim and any references supplied by its author."""
    problems: list[Problem] = []
    if not claim.strip():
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
    for value in sources or []:
        try:
            path = _workspace_path(root, value)
            relative = path.relative_to(root).as_posix()
            if relative in seen_sources:
                continue
            seen_sources.add(relative)
            content = path.read_bytes()
            refs.append(
                {
                    "path": relative,
                    "content_sha256": "sha256:" + hashlib.sha256(content).hexdigest(),
                }
            )
        except (OSError, ValueError, RuntimeError) as exc:
            problems.append(
                Problem("error", "knowledge_source_unavailable", str(exc), value)
            )
    replacement_ids = sorted(set(replaces or []))
    if replacement_ids:
        existing, read_problems = _read_records(root, repo_id=repo_id, record_ids=set(replacement_ids))
        problems.extend(read_problems)
        known = {str(record["id"]) for record in existing}
        for record_id in replacement_ids:
            if record_id not in known:
                problems.append(
                    Problem(
                        "error",
                        "knowledge_replaces_missing",
                        "replacement target is not in this repository",
                        record_id,
                    )
                )
    if problems:
        return {}, problems, []
    stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%SZ")
    record_id = f"K-{stamp}-{uuid4().hex[:12]}"
    record: dict[str, Any] = {
        "id": record_id,
        "repo_id": repo_id,
        "claim": claim.strip(),
        "recorded_at": datetime.now(UTC)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z"),
    }
    for field, value in (("kind", kind), ("reason", reason), ("author", author)):
        if value.strip():
            record[field] = value.strip()
    if refs:
        record["source_refs"] = refs
    if applicability:
        record["applies_to"] = {"paths": sorted(applicability)}
    if replacement_ids:
        record["replaces"] = replacement_ids
    path = root / RECORDS_DIR / f"{record_id}.json"
    atomic_write(path, json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    return {"record": record, "record_path": path.relative_to(root).as_posix()}, [], []


def _source_statuses(root: Path, record: dict[str, Any]) -> list[dict[str, str]]:
    results: list[dict[str, str]] = []
    for source in record.get("source_refs", []):
        value = source["path"]
        recorded = source["content_sha256"]
        current = ""
        error = ""
        try:
            content = _workspace_path(root, value).read_bytes()
            current = "sha256:" + hashlib.sha256(content).hexdigest()
            status = "unchanged" if current == recorded else "changed"
        except FileNotFoundError:
            status = "missing"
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


def _source_problems(record: dict[str, Any]) -> list[Problem]:
    messages = {
        "changed": "source bytes differ from the saved reference",
        "missing": "source file is missing",
        "unavailable": "source cannot be read",
    }
    return [
        Problem(
            "warning", "knowledge_source_" + source["status"],
            messages[source["status"]], source["path"],
        )
        for source in record["source_statuses"]
        if source["status"] != "unchanged"
    ]


def knowledge_status(root: Path, *, repo_id: str | None) -> dict[str, Any]:
    records, problems = _read_records(root, repo_id=repo_id)
    superseded = _superseded_ids(records)
    return {
        "repo_id": repo_id,
        "record_count": len(records),
        "record_statuses": {
            "active": len(records) - len(superseded),
            "superseded": len(superseded),
        },
        "problems": [problem.to_dict() for problem in problems],
    }


def show_knowledge_record(
    root: Path, *, record_id: str, repo_id: str | None
) -> tuple[dict[str, Any], list[Problem]]:
    records, problems = _read_records(root, repo_id=repo_id)
    superseded = _superseded_ids(records)
    for record in records:
        if record["id"] == record_id:
            return {
                "record": _public_record(
                    root,
                    record,
                    status="superseded" if record_id in superseded else "active",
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
    root: Path, *, repo_id: str | None
) -> tuple[dict[str, Any], list[Problem]]:
    records, problems = _read_records(root, repo_id=repo_id)
    superseded = _superseded_ids(records)
    results: list[dict[str, Any]] = []
    for record in records:
        item = _public_record(
            root,
            record,
            status="superseded" if record["id"] in superseded else "active",
            observe_sources=True,
        )
        results.append(item)
        problems.extend(_source_problems(item))
    return {
        "repo_id": repo_id,
        "record_count": len(records),
        "records": results,
    }, problems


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
    needle = query.strip().casefold()
    terms = list(dict.fromkeys(re.findall(r"[\w./-]+", needle)))
    if needle and not re.search(r"\w", needle):
        terms = [needle]
    ranked: list[tuple[bool, list[str], dict[str, Any]]] = []
    for record in records:
        if not include_superseded and record["id"] in superseded:
            continue
        fields = [
            str(record.get(key) or "").casefold()
            for key in ("id", "claim", "reason", "kind", "task_title")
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
            status="superseded" if record["id"] in superseded else "active",
            observe_sources=True,
        )
        warnings.extend(_source_problems(public))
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


def knowledge_for_task(
    root: Path, *, task_id: str, repo_id: str, context: str,
) -> tuple[dict[str, Any], list[Problem]]:
    """Offer a small, scoped reading list while keeping Task selection independent."""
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
    active = [r for r in records if r["id"] not in superseded and r.get("task_id") != task_id]
    terms = set(re.findall(r"[\w./-]{2,}", context.casefold()))

    ranked = []
    for record in active:
        paths = [path.casefold() for path in record.get("applies_to", {}).get("paths", [])]
        mentions_file = any(
            term == path or term.endswith("/" + path) or term == PurePosixPath(path).name
            for path in paths for term in terms
        )
        claim_and_paths = " ".join([record["claim"], record.get("task_title", ""), *paths]).casefold()
        common = terms.intersection(re.findall(r"[\w./-]{2,}", claim_and_paths))
        if paths and not (mentions_file or common):
            continue
        stamp = re.sub(r"\D", "", str(record.get("recorded_at") or ""))[:14]
        ranked.append(((mentions_file, len(common), stamp, record["id"]), record))

    ranked.sort(key=lambda item: item[0], reverse=True)
    selected = []
    for _rank, record in ranked[:5]:
        public = _public_record(root, record, status="active", observe_sources=True)
        warnings.extend(_source_problems(public))
        claim = record["claim"]
        selected.append({"id": record["id"], "repo_id": record.get("repo_id", ""),
                         "path": record["_path"], "kind": record.get("kind", ""),
                         "source_section": record.get("source_section", ""), "recorded_at": record.get("recorded_at", ""),
                         "claim": claim[:400], "claim_truncated": len(claim) > 400})
    return {"repo_id": repo_id, "available_count": len(active), "records": selected,
            "truncated": len(ranked) > len(selected)}, warnings


def observe_graph_knowledge(root: Path, nodes: list[dict[str, Any]]) -> list[Problem]:
    """Check citations on returned nodes against today's workspace, outside the stored snapshot."""
    warnings: list[Problem] = []
    for node in nodes:
        if node.get("kind") == "knowledge":
            facts = node.get("facts", {})
            record = facts.get("record", {})
            observed = {**record, "source_statuses": _source_statuses(root, record)}
            node["facts"] = {**facts, "record": observed}
            warnings.extend(_source_problems(observed))
    return warnings


def knowledge_records_for_graph(
    root: Path, *, repo_id: str
) -> tuple[list[dict[str, Any]], list[Problem]]:
    # Only structured records declare Graph relationships to repository files.
    records, problems = _read_records(root, repo_id=repo_id, include_documents=False)
    superseded = _superseded_ids(records)
    return [
        _public_record(root, record, status="active", observe_sources=False)
        for record in records
        if record["id"] not in superseded
    ], problems
