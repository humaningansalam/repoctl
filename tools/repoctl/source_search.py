from __future__ import annotations

import math
import re
import sqlite3
from collections import Counter
from pathlib import Path
from typing import Any

from .io import Problem, SourceReadCost, source_lines
from .repositories import RepoTarget
from .source_index import (
    DECLARATION_PREFIX, IDENTIFIER_WORD, collect_source_files, file_signature, first_token_span, open_source_index,
    read_source, source_index_path, source_span, tokenize,
)

_SNIPPET_LINE_LIMIT = 240


def _path_match(path: str, query: str, target: RepoTarget) -> str:
    prefix = target.display_path.rstrip("/") + "/"
    relative = path.removeprefix(prefix) if target.display_path != "." else path
    if query in {path, relative}:
        return "exact_path"
    if query == Path(path).name:
        return "exact_filename"
    if query == Path(path).stem:
        return "exact_stem"
    return "terms"


def _match_span(line: str, terms: set[str], folded: str, identifier: re.Pattern[str] | None) -> tuple[int, int]:
    if identifier and (match := identifier.search(line)):
        return match.span()
    start = line.casefold().find(folded)
    if folded and start != -1:
        return source_span(line, line, start, start + len(folded))
    return first_token_span(line, terms)


def _clip_line(line: str, match: tuple[int, int]) -> str:
    width = _SNIPPET_LINE_LIMIT - 2
    start, end = match
    center = start + min(end - start, width) // 2
    left = center - width // 2
    right = left + width
    if left <= 0:
        return line[:_SNIPPET_LINE_LIMIT - 1] + "…"
    if right >= len(line):
        return "…" + line[-(_SNIPPET_LINE_LIMIT - 1):]
    return "…" + line[left:right] + "…"


def _snippet(
    text: str, terms: set[str], query: str, identifier: re.Pattern[str] | None,
    declaration: re.Pattern[str] | None,
) -> tuple[int, int, str]:
    source = source_lines(text)
    lines = [line.rstrip("\r\n") for line in source]
    if not lines:
        return 1, 1, ""
    folded = query.casefold()
    matches = (
        (bool(declaration and declaration.search(line)), bool(identifier and identifier.search(line)), folded in line.casefold(),
         len(terms.intersection(tokenize(line))), -index)
        for index, line in enumerate(lines)
    )
    best = -max(matches)[-1]
    start, end = max(0, best - 2), min(len(lines), best + 3)
    preview = source[start:end]
    for offset, line in enumerate(lines[start:end]):
        if len(line) > _SNIPPET_LINE_LIMIT:
            match = _match_span(line, terms, folded, identifier) if start + offset == best else (0, 0)
            ending = preview[offset][len(line):]
            preview[offset] = _clip_line(line, match) + ending
    preview[-1] = preview[-1].rstrip("\r\n")
    return start + 1, end, "".join(preview)


def _search(
    root: Path, *, target: RepoTarget, query: str, limit: int,
    connection: sqlite3.Connection | None,
) -> tuple[dict[str, Any], list[Problem]]:
    files, skipped, problems, excluded_roles = collect_source_files(root, target=target)
    terms = set(tokenize(query))
    documents = {
        row["path"]: dict(row)
        for row in connection.execute("SELECT path, kind, signature, token_count, content_sha256 FROM documents")
    } if connection is not None else {}
    changed: set[str] = set()
    for path, source in files.items():
        if path in documents and documents[path]["kind"] == source.kind:
            try:
                if documents[path]["signature"] == file_signature(source.absolute_path):
                    continue
            except OSError:
                pass
        changed.add(path)
    deleted = set(documents) - set(files)
    replaced = changed | deleted
    cached_paths = set(documents) - replaced
    count = len(cached_paths)
    total_length = sum(documents[path]["token_count"] for path in cached_paths)
    document_frequency: Counter[str] = Counter()
    frequencies: dict[str, Counter[str]] = {}
    if connection is not None:
        for term in sorted(terms):
            for row in connection.execute("SELECT path, frequency FROM terms WHERE term=?", (term,)):
                if row["path"] not in cached_paths:
                    continue
                document_frequency[term] += 1
                frequencies.setdefault(row["path"], Counter())[term] = row["frequency"]

    cost = SourceReadCost()
    for path in sorted(changed):
        document, skip, problem = read_source(files[path], cost=cost)
        if skip is not None:
            skipped.append(skip)
        if problem is not None:
            problems.append(problem)
        if document is None:
            continue
        count += 1
        token_count = document.token_count
        total_length += token_count
        matched = terms.intersection(document.terms)
        document_frequency.update(matched)
        if matched or _path_match(path, query, target) != "terms":
            documents[path] = {
                "kind": document.kind, "content_sha256": document.content_sha256,
                "token_count": token_count, "body": document.text if limit else "",
            }
            frequencies[path] = Counter({term: document.terms[term] for term in matched})
        del document  # Release the full vocabulary before reading the next file.

    candidate_paths = set(frequencies) | {
        path for path in cached_paths if _path_match(path, query, target) != "terms"
    }

    cached_body_files_read = cached_body_bytes_read = 0

    def body_for(path: str) -> str:
        nonlocal cached_body_files_read, cached_body_bytes_read
        if path in cached_paths:
            row = connection.execute(
                "SELECT body, length(CAST(body AS BLOB)) AS bytes FROM bodies WHERE path=?", (path,)
            ).fetchone()
            if row is None:
                raise sqlite3.DatabaseError(f"index body missing for {path}")
            cached_body_files_read += 1
            cached_body_bytes_read += row["bytes"]
            return row["body"]
        return documents[path]["body"]

    identifier = re.compile(rf"(?<!\w){re.escape(query)}(?!\w)") if query.isidentifier() else None
    declaration = re.compile(rf"{DECLARATION_PREFIX}{re.escape(query)}(?!\w)") if identifier else None
    indexed_identifier = identifier is not None and IDENTIFIER_WORD.fullmatch(query) is not None
    identifier_postings = {}
    if limit and indexed_identifier and cached_paths:
        identifier_postings = {
            row["path"]: bool(row["declaration"])
            for row in connection.execute("SELECT path, declaration FROM identifiers WHERE name=?", (query,))
        }
    exact_identifiers: set[str] = set()
    declaration_matches: set[str] = set()
    average_length = total_length / count if count else 1.0
    results: list[dict[str, Any]] = []
    for path in candidate_paths:
        metadata = documents[path]
        length = metadata["token_count"]
        score = 0.0
        matched = frequencies.get(path, {})
        match_kind = _path_match(path, query, target)
        if limit and match_kind == "terms" and identifier and terms.issubset(matched):
            if path in cached_paths and indexed_identifier:
                if path in identifier_postings:
                    exact_identifiers.add(path)
                    if identifier_postings[path]:
                        declaration_matches.add(path)
            else:
                # Python identifiers can contain combining marks outside regex word runs.
                body = body_for(path)
                if identifier.search(body):
                    exact_identifiers.add(path)
                    if metadata["kind"] == "source" and declaration.search(body):
                        declaration_matches.add(path)
        for term, frequency in sorted(matched.items()):
            inverse_frequency = math.log1p((count - document_frequency[term] + 0.5) / (document_frequency[term] + 0.5))
            # Standard BM25 parameters; all file kinds share the same scoring.
            score += inverse_frequency * (frequency * 2.2) / (
                frequency + 1.2 * (0.25 + 0.75 * length / max(average_length, 1.0))
            )
        results.append({
            "path": path, "kind": metadata["kind"], "content_sha256": metadata["content_sha256"],
            "match_kind": match_kind, "matched_terms": sorted(matched), "score": round(score, 8),
        })
    priorities = {"exact_path": 0, "exact_filename": 1, "exact_stem": 2, "terms": 3}
    archives = ("docs/evidence/", "docs/archive/")
    if target.display_path != ".":
        archives += tuple(f"{target.display_path}/{prefix}" for prefix in archives)
    if limit:
        results.sort(key=lambda result: (
            priorities[result["match_kind"]], result["path"] not in exact_identifiers,
            result["path"].startswith(archives),
            result["path"] not in declaration_matches, -result["score"], result["path"],
        ))
    returned = results if limit < 0 else results[:limit]
    for result in returned:
        path = result["path"]
        line_start, line_end, snippet = _snippet(
            body_for(path), terms, query, identifier, declaration if path in declaration_matches else None,
        )
        result.update(line_start=line_start, line_end=line_end, snippet=snippet)
    partial = any(problem.code in {"source_unreadable", "source_changed_during_read", "source_directory_unreadable", "source_size_limit"} or problem.severity == "error" for problem in problems)
    return {
        "repository": target.to_dict(), "query": query,
        "ranking": {"method": "BM25", "k1": 1.2, "b": 0.75, "path_matches_first": True},
        "results": returned, "match_count": len(results), "returned_count": len(returned),
        "truncated": len(returned) < len(results),
        "coverage": {
            "status": "partial" if partial else "complete",
            "files_considered": len(files), "files_searched": count,
            "files_scanned": cost.files_scanned, "source_bytes_scanned": cost.source_bytes_scanned,
            "excluded_repository_path_roles": excluded_roles,
            "skipped_files": sorted(skipped, key=lambda item: (item["path"], item["reason"])),
        },
        "index": {
            "status": "live_scan" if connection is None else "overlay" if replaced else "current",
            "path": source_index_path(root, target).relative_to(root).as_posix(),
            "cached_files": len(cached_paths), "changed_files": len(changed),
            "deleted_files": len(deleted),
            "body_files_read": cached_body_files_read, "body_bytes_read": cached_body_bytes_read,
        },
    }, problems


def search_sources(
    root: Path, *, target: RepoTarget, query: str, limit: int = 20
) -> tuple[dict[str, Any], list[Problem]]:
    query = query.strip()
    if not query:
        return {}, [Problem("error", "source_query_empty", "source search requires a query")]
    connection, problem = open_source_index(root, target=target)
    problems = [problem] if problem is not None else []
    try:
        try:
            data, search_problems = _search(root, target=target, query=query, limit=limit, connection=connection)
        except sqlite3.Error as exc:
            if connection is None:
                raise
            connection.close()
            connection = None
            problems.append(Problem(
                "warning", "source_index_unavailable",
                f"searching current files because the source index cannot be read: {exc}",
                source_index_path(root, target).relative_to(root).as_posix(),
            ))
            data, search_problems = _search(root, target=target, query=query, limit=limit, connection=None)
        return data, [*problems, *search_problems]
    finally:
        if connection is not None:
            connection.close()


def render_source_search_text(data: dict[str, Any]) -> str:
    lines = [
        f'Source search: {data["query"]}',
        f'{data["returned_count"]} of {data["match_count"]} matches; coverage {data["coverage"]["status"]}; index {data["index"]["status"]}',
    ]
    for result in data["results"]:
        lines.extend((
            "",
            f'{result["path"]}:{result["line_start"]}-{result["line_end"]} ({result["kind"]}, {result["match_kind"]}, BM25 {result["score"]})',
            result["snippet"],
        ))
    return "\n".join(lines)


def render_source_search_markdown(data: dict[str, Any]) -> str:
    lines = [
        f'# Source search: {data["query"]}', "",
        f'{data["returned_count"]} of {data["match_count"]} matches. Coverage: {data["coverage"]["status"]}. Index: {data["index"]["status"]}.',
    ]
    for result in data["results"]:
        fence = "`" * 3
        while fence in result["snippet"]:
            fence += "`"
        lines.extend((
            "", f'## {result["path"]}:{result["line_start"]}-{result["line_end"]}', "",
            f'{result["kind"]}; {result["match_kind"]}; BM25 {result["score"]}.', "",
            fence, result["snippet"], fence,
        ))
    return "\n".join(lines)
