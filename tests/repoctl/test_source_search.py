from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
from collections import Counter
from pathlib import Path

import pytest

from tools.repoctl import source_index
from tools.repoctl.repositories import RepoTarget
from tools.repoctl.source_index import materialize_source_index, source_index_path
from tools.repoctl.source_search import search_sources


def _repository(root: Path) -> RepoTarget:
    repo = root / "repos"
    repo.mkdir()
    subprocess.run(["git", "init", "--quiet", str(repo)], check=True)
    return RepoTarget("main", repo, "repos", "reserved")


def _write(root: Path, path: str, text: str) -> None:
    destination = root / path
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(text, encoding="utf-8")


def test_large_single_line_source_counts_complete_tokens_in_batches(tmp_path: Path, monkeypatch) -> None:
    path = "docs/evidence/HTTPTrace.log"
    text = "XMLHttp_한글,Straße:" * 12_000 + "a" * 70_000 + "\u0345end"
    _write(tmp_path, path, text)
    source = source_index.SourceFile(path, tmp_path / path, "text")
    tokenize = source_index.tokenize
    batch_lengths = []

    def measure_batch(batch: str) -> list[str]:
        batch_lengths.append(len(batch))
        return tokenize(batch)

    monkeypatch.setattr(source_index, "tokenize", measure_batch)
    document, skipped, problem = source_index.read_source(source)
    assert document is not None and skipped is None and problem is None
    assert document.terms == Counter(tokenize(source.path + "\n" + text))
    assert max(batch_lengths) < len(text)


def test_search_reads_actual_sources_and_keeps_records_separate(tmp_path: Path) -> None:
    target = _repository(tmp_path)
    _write(tmp_path, "repos/src/tasks.py", "def scheduleTask():\n    return 'needle'\n")
    _write(tmp_path, "repos/data/settings.json", '{"needle": true}\n')
    _write(tmp_path, "docs/design.md", "# Needle\nAn authored design.\n")
    _write(tmp_path, "repos/docs/tasks/scheduler.md", "# Needle scheduling\nProduct design documentation.\n")
    _write(tmp_path, "docs/archive/design.md", "An archived design about needle scheduling.\n")
    _write(tmp_path, "docs/evidence/run/result.md", "Observed needle latency.\n")
    for path in (
        "docs/tasks/TASK-1.md", "docs/archive/tasks/TASK-2.md",
        "docs/archive/task-evidence/irrecoverable/T-2/task.md",
        "docs/archive/work-logs/T-3--old-scheduling-run.md",
        "docs/evidence/run/before/docs/tasks/T-20261021--scheduler.md",
        "docs/evidence/run/before/docs/tasks/design-review.md",
        "docs/evidence/run/before/docs/archive/tasks/accepted.md",
        "docs/knowledge/records/K-1.json", "docs/BOARD.md",
    ):
        _write(tmp_path, path, "needle " * 100)
    data, problems = search_sources(tmp_path, target=target, query="needle", limit=-1)
    assert problems == []
    assert {item["path"] for item in data["results"]} == {
        "repos/src/tasks.py", "repos/data/settings.json", "docs/design.md", "docs/archive/design.md",
        "repos/docs/tasks/scheduler.md", "docs/evidence/run/result.md",
    }
    assert data["coverage"]["status"] == "complete"
    assert not (tmp_path / ".repoctl-state").exists()
    limited, problems = search_sources(tmp_path, target=target, query="needle", limit=1)
    assert problems == []
    assert limited["match_count"] == 6
    assert limited["returned_count"] == 1
    assert limited["truncated"] is True


def test_search_finds_tracked_bin_scripts_without_indexing_build_output(tmp_path: Path) -> None:
    target = _repository(tmp_path)
    _write(tmp_path, "repos/bin/launch.mjs", "import './runtime.mjs';\n")
    _write(tmp_path, "repos/bin/runtime.mjs", "export const runtime = true;\n")
    _write(tmp_path, "repos/bin/run", "#!/bin/sh\nexec node bin/launch.mjs\n")
    (target.root_path / "bin/tool").write_bytes(b"\x7fELF\x00launch")
    subprocess.run(["git", "add", "bin"], cwd=target.root_path, check=True)
    _write(tmp_path, "repos/bin/Release/app.deps.json", '{"launch": true}\n')

    live, problems = search_sources(tmp_path, target=target, query="bin/launch.mjs", limit=-1)
    assert problems == []
    assert live["results"][0]["path"] == "repos/bin/launch.mjs"
    assert live["results"][0]["match_kind"] == "exact_path"
    assert {item["path"] for item in live["results"]} == {
        "repos/bin/launch.mjs", "repos/bin/runtime.mjs", "repos/bin/run",
    }
    metadata, problems = materialize_source_index(tmp_path, target=target)
    assert problems == []
    assert metadata["files_indexed"] == 3
    indexed, problems = search_sources(tmp_path, target=target, query="bin/launch.mjs", limit=-1)
    assert problems == []
    assert indexed["index"]["cached_files"] == 3
    assert indexed["results"] == live["results"]


@pytest.mark.parametrize("query", ["verify token", "Cafe\N{COMBINING ACUTE ACCENT}"])
def test_indexed_search_and_live_scan_have_identical_results(tmp_path: Path, query: str) -> None:
    target = _repository(tmp_path)
    _write(tmp_path, "repos/src/auth.py", "def verifyToken(token):\n    return token == 'accepted'\n"
           "def Cafe\N{COMBINING ACUTE ACCENT}(): pass\n")
    _write(tmp_path, "repos/tests/test_auth.py", "from src.auth import verifyToken\nassert verifyToken('accepted')\n")
    _write(tmp_path, "docs/auth.md", "Token authentication uses a verifier. Cafe\n")
    live, problems = search_sources(tmp_path, target=target, query=query, limit=-1)
    assert problems == []
    metadata, problems = materialize_source_index(tmp_path, target=target)
    assert problems == []
    assert metadata["files_indexed"] == 3
    indexed, problems = search_sources(tmp_path, target=target, query=query, limit=-1)
    assert problems == []
    assert indexed["results"] == live["results"]
    assert indexed["index"]["status"] == "current"
    reused, problems = materialize_source_index(tmp_path, target=target)
    assert problems == []
    assert reused["updated_paths"] == []


def test_source_index_vacuums_deleted_document_pages(tmp_path: Path) -> None:
    target = _repository(tmp_path)
    _write(tmp_path, "repos/big.py", "def needle():\n" + "    value = 'kept'\n" * 4000)
    _write(tmp_path, "repos/small.py", "def keep():\n    return 1\n")
    metadata, problems = materialize_source_index(tmp_path, target=target)
    assert problems == []
    assert metadata["files_indexed"] == 2
    database = source_index_path(tmp_path, target)
    before = database.stat().st_size
    (target.root_path / "big.py").unlink()
    metadata, problems = materialize_source_index(tmp_path, target=target)
    assert problems == []
    assert metadata["deleted_paths"] == ["repos/big.py"]
    after = database.stat().st_size
    assert after < before
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 1
        assert connection.execute("PRAGMA freelist_count").fetchone()[0] == 0


def test_indexed_identifier_limit_only_reads_returned_bodies(tmp_path: Path, monkeypatch) -> None:
    from tools.repoctl import source_search

    target = _repository(tmp_path)
    body = "// ExampleClient\n" * 100
    for number in range(8):
        _write(tmp_path, f"repos/file{number}.py", body)
    _write(tmp_path, "repos/z.py", "# ExampleClient\nclass ExampleClient: pass\n" + body)
    live, problems = search_sources(tmp_path, target=target, query="ExampleClient", limit=-1)
    assert problems == []
    assert live["results"][0]["path"] == "repos/z.py"
    assert live["coverage"]["files_scanned"] == 9
    assert live["coverage"]["source_bytes_scanned"] == sum(file.stat().st_size for file in target.root_path.glob("*.py"))
    materialize_source_index(tmp_path, target=target)
    statements = []

    def traced_index(*args, **kwargs):
        connection, problem = source_index.open_source_index(*args, **kwargs)
        connection.set_trace_callback(statements.append)
        return connection, problem

    monkeypatch.setattr(source_search, "open_source_index", traced_index)
    for limit in (0, 1, 4, -1):
        statements.clear()
        data, problems = search_sources(tmp_path, target=target, query="ExampleClient", limit=limit)
        assert problems == []
        expected = live["results"] if limit < 0 else live["results"][:limit]
        assert data["results"] == expected
        assert data["match_count"] == 9
        assert data["coverage"]["files_scanned"] == 0
        assert data["index"]["body_files_read"] == len(expected)
        assert data["index"]["body_bytes_read"] == sum((tmp_path / row["path"]).stat().st_size for row in expected)
        assert sum(statement.startswith("SELECT body") for statement in statements) == len(expected)


def test_search_keeps_large_sources_out_of_reads_and_reports_partial_scope(tmp_path: Path, monkeypatch) -> None:
    from tools.repoctl.io import MAX_SOURCE_BYTES

    target = _repository(tmp_path)
    body = "def Needle(): pass\n"
    _write(tmp_path, "repos/ok.py", body)
    large = target.root_path / "large.py"
    with large.open("wb") as handle:
        handle.truncate(MAX_SOURCE_BYTES + 1)
    original_open = Path.open

    def open_file(path, *args, **kwargs):
        assert path != large
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_file)
    for indexed in (False, True):
        if indexed:
            metadata, problems = materialize_source_index(tmp_path, target=target)
            assert metadata["source_bytes_scanned"] == len(body)
            assert [problem.code for problem in problems] == ["source_size_limit"]
        data, problems = search_sources(tmp_path, target=target, query="Needle")
        assert [problem.code for problem in problems] == ["source_size_limit"]
        assert data["coverage"]["status"] == "partial"
        assert data["coverage"]["skipped_files"] == [{"path": "repos/large.py", "reason": "size_limit"}]
        assert data["coverage"]["source_bytes_scanned"] == (0 if indexed else len(body))
        assert data["results"][0]["path"] == "repos/ok.py"


def test_search_overlays_changed_added_and_deleted_files_without_writing(tmp_path: Path, monkeypatch) -> None:
    target = _repository(tmp_path)
    _write(tmp_path, "repos/changed.py", "needle = 'old'\n")
    _write(tmp_path, "repos/deleted.py", "needle = 'deleted'\n")
    _write(tmp_path, "repos/stable.py", "needle = 'stable'\n")
    subprocess.run(["git", "add", "."], cwd=target.root_path, check=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
         "commit", "--quiet", "-m", "source fixture"],
        cwd=target.root_path, check=True,
    )
    materialize_source_index(tmp_path, target=target)
    database = source_index_path(tmp_path, target)
    before = database.read_bytes()
    timestamp = database.stat().st_mtime_ns
    _write(tmp_path, "repos/changed.py", "needle = 'new'\n")
    _write(tmp_path, "repos/added.py", "needle = 'added'\n")
    (tmp_path / "repos/deleted.py").unlink()
    overlaid, problems = search_sources(tmp_path, target=target, query="needle", limit=-1)
    assert problems == []
    assert overlaid["index"]["status"] == "overlay"
    assert overlaid["index"]["deleted_files"] == 1
    assert {item["path"] for item in overlaid["results"]} == {
        "repos/changed.py", "repos/stable.py", "repos/added.py",
    }
    assert "'new'" in next(item["snippet"] for item in overlaid["results"] if item["path"].endswith("changed.py"))
    with monkeypatch.context() as patch:
        patch.setattr("tools.repoctl.source_search.open_source_index", lambda *args, **kwargs: (None, None))
        live, problems = search_sources(tmp_path, target=target, query="needle", limit=-1)
    assert problems == []
    assert live["results"] == overlaid["results"]
    assert database.read_bytes() == before
    assert database.stat().st_mtime_ns == timestamp


def test_search_preserves_byte_identity_unicode_and_exact_path(tmp_path: Path) -> None:
    target = _repository(tmp_path)
    path = tmp_path / "repos/인증.py"
    raw = "# 인증 처리\r\ndef verifyToken():\r\n    return True\r\n".encode("utf-8")
    path.write_bytes(raw)
    _write(tmp_path, "repos/notes.txt", "인증 " * 30)
    data, problems = search_sources(tmp_path, target=target, query="인증.py")
    assert problems == []
    first = data["results"][0]
    assert first["path"] == "repos/인증.py"
    assert first["match_kind"] == "exact_path"
    assert first["content_sha256"] == "sha256:" + hashlib.sha256(raw).hexdigest()
    unicode_result, problems = search_sources(tmp_path, target=target, query="인증")
    assert problems == []
    assert {item["path"] for item in unicode_result["results"]} == {"repos/인증.py", "repos/notes.txt"}


def test_module_name_and_identifier_navigate_to_current_source(tmp_path: Path) -> None:
    target = _repository(tmp_path)
    _write(tmp_path, "repos/audio_clock.rs", "pub struct AudioClockDriftEstimator;\n")
    _write(tmp_path, "repos/notes.txt", "audio_clock\n" * 40)
    _write(tmp_path, "repos/controller.cs", "Button _rematchButton;\n" * 8 + "void Rematch() {}\n")
    for indexed in (False, True):
        if indexed:
            materialize_source_index(tmp_path, target=target)
        module, problems = search_sources(tmp_path, target=target, query="audio_clock", limit=1)
        assert not problems
        assert module["results"][0]["path"] == "repos/audio_clock.rs"
        assert module["results"][0]["match_kind"] == "exact_stem"
        method, problems = search_sources(tmp_path, target=target, query="Rematch", limit=1)
        assert not problems
        assert "void Rematch()" in method["results"][0]["snippet"]


def test_identifier_in_source_ranks_above_split_words_and_longer_identifiers(tmp_path: Path) -> None:
    target = _repository(tmp_path)
    _write(tmp_path, "docs/evidence/run.log", "night data NIGHT_DATA_EXTRA " * 100)
    _write(tmp_path, "repos/stream.rs", "const NIGHT_DATA: u8 = 1;\n")
    for indexed in (False, True):
        if indexed:
            materialize_source_index(tmp_path, target=target)
        result, problems = search_sources(tmp_path, target=target, query="NIGHT_DATA", limit=1)
        assert not problems
        assert result["match_count"] == 2
        assert result["results"][0]["path"] == "repos/stream.rs"
        assert "const NIGHT_DATA" in result["results"][0]["snippet"]
    _write(tmp_path, "docs/evidence/run.log", "Received NIGHT_DATA.\n")
    _write(tmp_path, "repos/stream.rs", "// night data collected\n")
    overlaid, problems = search_sources(tmp_path, target=target, query="NIGHT_DATA", limit=1)
    assert not problems
    assert overlaid["results"][0]["path"] == "docs/evidence/run.log"


def test_search_bounds_long_snippets_around_source_matches(tmp_path: Path) -> None:
    target = _repository(tmp_path)
    padding = "ß" * 3_000
    for query, match, prefix in (
        ("NIGHT_DATA", "NIGHT_DATA = 1", "NIGHT_DATA_EXTRA "),
        ("STRASSE NEEDLE", "Straße needle", ""),
        ("STRASSE_VALUE", "StraßeValue", ""),
    ):
        _write(tmp_path, "repos/app.py", f"header\n{padding}\n{prefix}{padding} {match} {padding}\n{padding}\nfooter\n")
        data, problems = search_sources(tmp_path, target=target, query=query, limit=1)
        assert not problems
        result = data["results"][0]
        assert (result["line_start"], result["line_end"]) == (1, 5)
        header, before, hit, after, footer = result["snippet"].splitlines()
        assert (header, footer) == ("header", "footer")
        assert match in hit and hit.startswith("…") and hit.endswith("…")
        assert before.endswith("…") and after.endswith("…")
        assert max(map(len, (before, hit, after))) <= 240


def test_unreadable_source_reports_partial_coverage(tmp_path: Path, monkeypatch) -> None:
    target = _repository(tmp_path)
    _write(tmp_path, "repos/readable.py", "needle = True\n")
    blocked = tmp_path / "repos/blocked.py"
    blocked.write_text("needle = False\n")
    open_file = Path.open
    def open_source(path: Path, *args, **kwargs):
        if path == blocked:
            raise PermissionError("fixture denied")
        return open_file(path, *args, **kwargs)
    monkeypatch.setattr(Path, "open", open_source)
    data, problems = search_sources(tmp_path, target=target, query="needle")
    assert data["coverage"]["status"] == "partial"
    assert data["coverage"]["files_searched"] == 1
    assert [problem.code for problem in problems] == ["source_unreadable"]
    assert data["results"][0]["path"] == "repos/readable.py"


@pytest.mark.parametrize("failure", ["corrupt", "old_version"])
def test_unusable_index_falls_back_without_rewriting_it(tmp_path: Path, failure: str) -> None:
    target = _repository(tmp_path)
    _write(tmp_path, "repos/app.py", "needle = True\n")
    database = source_index_path(tmp_path, target)
    if failure == "corrupt":
        database.parent.mkdir(parents=True)
        database.write_bytes(b"invalid sqlite")
    else:
        materialize_source_index(tmp_path, target=target)
        with sqlite3.connect(database) as connection:
            value = json.loads(connection.execute("SELECT value FROM metadata WHERE key='identity'").fetchone()[0])
            value["version"] = 1
            connection.execute("UPDATE metadata SET value=? WHERE key='identity'", (json.dumps(value),))
    before = database.read_bytes()
    data, problems = search_sources(tmp_path, target=target, query="needle")
    assert data["index"]["status"] == "live_scan"
    assert data["results"][0]["path"] == "repos/app.py"
    assert [problem.code for problem in problems] == ["source_index_unavailable"]
    assert database.read_bytes() == before


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_search_snippet_preserves_physical_source_lines(tmp_path: Path, newline: str) -> None:
    target = _repository(tmp_path)
    text = "First\u2028needle\u2029still\u0085same\vsource\fline" + newline + "Second" + newline
    path = tmp_path / "repos/physical.txt"
    path.write_bytes(text.encode("utf-8"))
    for indexed in (False, True):
        if indexed:
            materialize_source_index(tmp_path, target=target)
        data, problems = search_sources(tmp_path, target=target, query="needle", limit=1)
        assert problems == []
        result = data["results"][0]
        assert (result["line_start"], result["line_end"]) == (1, 2)
        assert result["snippet"] == text.removesuffix(newline)
        assert result["content_sha256"] == "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_cold_search_keeps_utf8_split_at_binary_probe_boundary_and_skips_binary_tail(tmp_path: Path, monkeypatch) -> None:
    import io
    source = source_index.SourceFile("input", tmp_path / "input", "text")
    source.absolute_path.write_bytes(b"x")
    class BinaryStream(io.BytesIO):
        def read(self, size=-1):
            assert 0 <= size <= 8192, "binary tail was read"
            return super().read(size)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", lambda *args: BinaryStream(b"PK\x00" + b"x" * 30000))
        document, skipped, problem = source_index.read_source(source)
    assert document is None and skipped["reason"] == "binary" and problem is None
    text = "x" * 8191 + "한글 문서"
    source.absolute_path.write_text(text)
    document, skipped, problem = source_index.read_source(source)
    assert document.text == text and skipped is None and problem is None


def test_source_index_excludes_task_evidence_directories(tmp_path: Path) -> None:
    target = _repository(tmp_path)
    _write(tmp_path, "repos/src/app.py", "def ExampleClient():\n    return True\n")
    _write(tmp_path, "repos/docs/evidence/T-20261228Z/result.json", '{"ExampleClient": true}\n')
    metadata, problems = materialize_source_index(tmp_path, target=target)
    assert problems == []
    assert metadata["files_indexed"] == 1
    assert metadata["excluded_path_roles"] == {"evidence_copy": 1}


def test_search_prefers_current_declaration_while_retaining_authored_evidence(tmp_path: Path) -> None:
    target = _repository(tmp_path)
    active = "repos/app/lib/client.dart"
    old = "repos/docs/evidence/snapshot/app/lib/client.dart"
    _write(tmp_path, active, "// ExampleClient details\n" * 8 + "final class ExampleClient {}\n")
    _write(tmp_path, old, "class ExampleClient {}\n")
    authored = "repos/docs/evidence/host-validation/summary.md"
    _write(tmp_path, authored, "ExampleClient results from the device run\n")
    _write(tmp_path, "repos/docs/evidence/consumer/ios/Pods/Target Support Files/ExampleClient.modulemap", "module ExampleClient {}")
    _write(tmp_path, "docs/evidence/run/.playwright-cli/page.md", "ExampleClient " * 300)
    _write(tmp_path, "docs/.runtime/capture.md", "ExampleClient " * 300)
    _write(tmp_path, "repos/info.txt", "ExampleClient " * 300)
    for indexed in (False, True):
        if indexed:
            materialize_source_index(tmp_path, target=target)
        data, problems = search_sources(tmp_path, target=target, query="ExampleClient", limit=-1)
        assert not problems
        assert data["results"][0]["path"] == active
        assert "final class ExampleClient" in data["results"][0]["snippet"]
        assert {row["path"] for row in data["results"]} == {active, authored, "repos/info.txt"}
        assert data["coverage"]["excluded_repository_path_roles"] == {"evidence_copy": 2}
        assert {row["path"] for row in data["coverage"]["skipped_files"]} == {
            "docs/evidence/run/.playwright-cli/", "docs/.runtime/",
        }


def test_ascii_token_boundaries_match_unicode_tokenization() -> None:
    sample = "HTTP2Server TestABCMore 42ABcd UPPER snake_case x509TLS2Found ƛ"
    expected = source_index.tokenize(sample)[:-1]
    assert source_index.tokenize(sample[:-1]) == expected
