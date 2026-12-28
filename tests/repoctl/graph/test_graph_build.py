from __future__ import annotations

import json
import hashlib
import subprocess
from pathlib import Path

from tools.repoctl.code_index import CodeIndexEntry
from tools.repoctl.cli import main
from tools.repoctl.graph import build_graph
from tools.repoctl.graph_model import canonical_json, file_id, import_ref_id
from tools.repoctl.graph_store import (
    graph_materialization_freshness,
    load_materialized_graph,
    materialize_graph,
)
from tools.repoctl.repositories import RepoTarget, require_repo_target
from tools.repoctl.io import Problem
from tests.repoctl.workspace.test_check import run_json, write_workspace
from tests.repoctl.repository.test_repositories import commit_all, init_repo, write_settings



def _snapshot(payload: dict) -> dict:
    return payload["data"]["snapshot"]


def _materialize(root: Path) -> None:
    snapshot, problems, _meta = materialize_graph(root, target=require_repo_target(root, repo_id="main"))
    assert snapshot is not None
    assert not [problem for problem in problems if problem.severity == "error"]


def _sha256_text(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()

def test_graph_build_direct_repo_uses_main(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "app.py").write_text("import hashlib\n\ndef run():\n    return hashlib.sha256(b'x').hexdigest()\n", encoding="utf-8")
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    assert main(["graph", "build", "--full", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    snapshot = _snapshot(payload)
    assert snapshot["repository"] == {"id": "main", "path": "repos", "identity_source": "reserved"}
    assert any(node["id"] == "repo:main" and node["kind"] == "repository" for node in snapshot["nodes"])
    assert any(node["id"] == file_id("main", "app.py") and node["kind"] == "file" for node in snapshot["nodes"])




def test_graph_build_json_is_summary_first_without_full(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    assert main(["graph", "build", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert "snapshot" not in payload["data"]
    summary = payload["data"]["summary"]
    assert summary["repository"] == {"id": "main", "path": "repos", "identity_source": "reserved"}
    assert summary["node_count"] >= 2
    assert summary["edge_count"] >= 1
    assert summary["snapshot_digest"].startswith("sha256:")
    assert payload["data"]["materialization"]["code_index"]["changed_paths"] == ["app.py"]
    assert "provider_coverage" not in payload["data"]
    assert "semantic_providers" not in summary


def test_graph_build_excludes_generated_dependency_dirs_by_default(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    (repo / ".venv/lib/python3.11/site-packages/pkg").mkdir(parents=True)
    (repo / ".venv/lib/python3.11/site-packages/pkg/noise.py").write_text("def vendor():\n    return 1\n", encoding="utf-8")
    (repo / ".next/server/chunks").mkdir(parents=True)
    (repo / ".next/server/chunks/noise.js").write_text("export const generated = true\n", encoding="utf-8")
    (repo / "__pycache__").mkdir()
    (repo / "__pycache__/app.cpython-311.pyc").write_bytes(b"pyc")
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    assert main(["graph", "build", "--full", "--json"]) == 0

    snapshot = _snapshot(json.loads(capsys.readouterr().out))
    paths = {node["identity"].get("path") for node in snapshot["nodes"] if node["kind"] == "file"}
    assert "app.py" in paths
    assert ".venv/lib/python3.11/site-packages/pkg/noise.py" not in paths
    assert ".next/server/chunks/noise.js" not in paths
    assert "__pycache__/app.cpython-311.pyc" not in paths

def test_graph_build_configured_multi_requires_repo_id(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    init_repo(tmp_path / "repos/web")
    init_repo(tmp_path / "repos/api")
    write_settings(tmp_path, {"repositories": [{"id": "web", "path": "repos/web"}, {"id": "api", "path": "repos/api"}]})
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    assert main(["graph", "build", "--full", "--json"]) == 2

    payload = json.loads(capsys.readouterr().out)
    assert payload["problems"][0]["code"] == "repository_selector_required"

def test_graph_build_configured_multi_includes_only_selected_repo(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    web = tmp_path / "repos/web"
    api = tmp_path / "repos/api"
    init_repo(web)
    init_repo(api)
    (web / "app.py").write_text("import requests\n", encoding="utf-8")
    (api / "app.py").write_text("import urllib.request\n", encoding="utf-8")
    write_settings(tmp_path, {"repositories": [{"id": "web", "path": "repos/web"}, {"id": "api", "path": "repos/api"}]})
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    assert main(["graph", "build", "--repo-id", "web", "--full", "--json"]) == 0

    snapshot = _snapshot(json.loads(capsys.readouterr().out))
    assert snapshot["repository"]["id"] == "web"
    assert any(node["id"] == file_id("web", "app.py") for node in snapshot["nodes"])
    assert not any(node["id"].startswith("repo:api:") for node in snapshot["nodes"])

def test_graph_build_unconfigured_collection_fails(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    init_repo(tmp_path / "repos/web")
    init_repo(tmp_path / "repos/api")
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    assert main(["graph", "build", "--repo-id", "web", "--full", "--json"]) == 2

    payload = json.loads(capsys.readouterr().out)
    assert payload["problems"][0]["code"] == "repository_not_found"


def test_graph_snapshot_digest_is_stable_after_incremental_round_trip(tmp_path: Path) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "lib").mkdir()
    (repo / "lib/main.dart").write_text(
        "import 'z.dart';\n"
        "import 'a.dart';\n",
        encoding="utf-8",
    )
    changed = repo / "lib/changed.dart"
    original = "const value = 1;\n"
    changed.write_text(original, encoding="utf-8")
    target = require_repo_target(tmp_path, repo_id="main")
    first, first_problems, _ = materialize_graph(tmp_path, target=target)
    changed.write_text(original + "// incremental validation\n", encoding="utf-8")
    updated, updated_problems, _ = materialize_graph(tmp_path, target=target)
    changed.write_text(original, encoding="utf-8")
    restored, restored_problems, _ = materialize_graph(tmp_path, target=target)

    assert first is not None
    assert updated is not None
    assert restored is not None
    assert not [problem for problem in [*first_problems, *updated_problems, *restored_problems] if problem.severity == "error"]
    assert restored.snapshot_digest == first.snapshot_digest
    assert canonical_json(restored.to_dict()) == canonical_json(first.to_dict())


def test_graph_materialization_updates_only_changed_python_dependents(tmp_path: Path, monkeypatch) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "a.py").write_text("def target():\n    return 1\n", encoding="utf-8")
    (repo / "b.py").write_text("from a import target\n", encoding="utf-8")
    (repo / "c.py").write_text("from b import target\n\ndef caller():\n    return target()\n", encoding="utf-8")
    (repo / "unrelated.py").write_text("def unrelated():\n    return 1\n", encoding="utf-8")
    target = require_repo_target(tmp_path, repo_id="main")
    first, problems, _meta = materialize_graph(tmp_path, target=target)
    assert first is not None
    assert not [problem for problem in problems if problem.severity == "error"]

    (repo / "a.py").write_text("def target():\n    return 2\n", encoding="utf-8")

    second, problems, meta = materialize_graph(tmp_path, target=target)

    assert second is not None
    assert not [problem for problem in problems if problem.severity == "error"]
    assert meta["materialization"]["updated_paths"] == {"python_ast": ["a.py", "b.py", "c.py"]}
    assert any(
        node.kind == "symbol" and node.facts.get("provider", {}).get("qualified_name") == "unrelated"
        for node in second.nodes
    )
    names = {
        node.id: node.facts.get("provider", {}).get("qualified_name")
        for node in second.nodes
        if node.kind == "symbol"
    }
    assert any(
        edge.kind == "CALLS"
        and names.get(edge.from_id) == "caller"
        and names.get(edge.to_id) == "target"
        for edge in second.edges
    )

    from tools.repoctl import graph_store

    monkeypatch.setitem(
        graph_store.PROVIDER_INPUT_VERSIONS,
        "python_ast",
        graph_store.PROVIDER_INPUT_VERSIONS["python_ast"] + 1,
    )

    third, problems, meta = materialize_graph(tmp_path, target=target)

    assert third is not None
    assert not [problem for problem in problems if problem.severity == "error"]
    assert meta["materialization"]["updated_paths"] == {
        "python_ast": ["a.py", "b.py", "c.py", "unrelated.py"]
    }

    (repo / "a.py").unlink()

    fourth, problems, meta = materialize_graph(tmp_path, target=target)

    assert fourth is not None
    assert not [problem for problem in problems if problem.severity == "error"]
    assert meta["materialization"]["updated_paths"] == {
        "python_ast": ["b.py", "c.py", "unrelated.py"]
    }
    assert not any(edge.kind == "CALLS" for edge in fourth.edges)
    provider = json.loads((tmp_path / ".repoctl-state/graph/main/providers/python_ast.json").read_text(encoding="utf-8"))
    assert not any(item.get("path") == "a.py" for item in provider["tool"]["exported_callables"])


def test_graph_materialization_invalidates_importers_when_module_identity_becomes_ambiguous(tmp_path: Path) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "pyproject.toml").write_text(
        '[tool.setuptools]\npackage-dir = {"" = "src"}\n\n[tool.setuptools.packages.find]\nwhere = ["src"]\n',
        encoding="utf-8",
    )
    (repo / "src/pkg").mkdir(parents=True)
    (repo / "src/pkg/__init__.py").write_text("", encoding="utf-8")
    (repo / "src/pkg/mod.py").write_text("def target():\n    return 1\n", encoding="utf-8")
    (repo / "consumer.py").write_text("from pkg.mod import target\n\ndef caller():\n    return target()\n", encoding="utf-8")
    target = require_repo_target(tmp_path, repo_id="main")
    first, problems, _meta = materialize_graph(tmp_path, target=target)
    assert first is not None
    assert not [problem for problem in problems if problem.severity == "error"]
    assert any(edge.kind == "CALLS" for edge in first.edges)

    (repo / "pkg").mkdir()
    (repo / "pkg/__init__.py").write_text("", encoding="utf-8")
    (repo / "pkg/mod.py").write_text("def target():\n    return 2\n", encoding="utf-8")

    second, problems, meta = materialize_graph(tmp_path, target=target)

    assert second is not None
    assert not [problem for problem in problems if problem.severity == "error"]
    assert meta["materialization"]["updated_paths"] == {
        "python_ast": ["consumer.py", "pkg/__init__.py", "pkg/mod.py", "src/pkg/__init__.py", "src/pkg/mod.py"]
    }
    assert not any(edge.kind == "CALLS" for edge in second.edges)
    assert not any(
        edge.kind == "IMPORTS_FILE"
        and edge.from_id == file_id("main", "consumer.py")
        for edge in second.edges
    )


def test_graph_reuse_reports_current_knowledge_read_problems(tmp_path: Path) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    target = require_repo_target(tmp_path, repo_id="main")
    first, problems, _ = materialize_graph(tmp_path, target=target)
    assert first is not None and not problems

    broken = tmp_path / "docs/knowledge/records/broken.json"
    broken.parent.mkdir(parents=True, exist_ok=True)
    broken.write_text("{", encoding="utf-8")
    for rebuild in (False, True, False):
        snapshot, problems, meta = materialize_graph(tmp_path, target=target, rebuild=rebuild)
        assert snapshot is not None
        assert meta["materialization"]["status"] == ("rebuilt" if rebuild else "reused")
        assert [(p.severity, p.code, p.path, p.cause_code) for p in problems] == [
            ("warning", "graph_knowledge_unavailable", "docs/knowledge/records/broken.json", "knowledge_record_unreadable")
        ]

    broken.unlink()
    snapshot, problems, meta = materialize_graph(tmp_path, target=target)
    assert snapshot is not None and not problems
    assert meta["materialization"]["status"] == "reused"


def test_graph_freshness_reports_current_knowledge_read_problems(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    target = require_repo_target(tmp_path, repo_id="main")
    _materialize(tmp_path)

    broken = tmp_path / "docs/knowledge/records/broken.json"
    broken.parent.mkdir(parents=True, exist_ok=True)
    broken.write_text("{", encoding="utf-8")
    freshness, problems = graph_materialization_freshness(tmp_path, target=target)
    assert freshness["status"] == "current"
    assert [problem.code for problem in problems] == ["graph_knowledge_unavailable"]
    loaded, load_problems, meta = load_materialized_graph(tmp_path, target=target, with_freshness=True)
    assert loaded is not None and not load_problems
    assert meta["freshness_problems"] == [problem.to_dict() for problem in problems]

    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))
    assert main(["graph", "query", "--file", "app.py", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert [warning["code"] for warning in payload["warnings"]].count("graph_knowledge_unavailable") == 1

    broken.write_text(json.dumps({
        "id": "broken", "repo_id": "main", "claim": "Recovered knowledge",
        "applies_to": {"paths": ["app.py"]},
    }), encoding="utf-8")
    freshness, problems = graph_materialization_freshness(tmp_path, target=target)
    assert not problems
    assert freshness["knowledge_input_changed"] is True
    updated, problems, _ = materialize_graph(tmp_path, target=target)
    assert updated is not None and not problems
    assert any(node.kind == "knowledge" and node.id == "knowledge:broken" for node in updated.nodes)
    reused, problems, meta = materialize_graph(tmp_path, target=target)
    assert reused is not None and not problems
    assert meta["materialization"]["status"] == "reused"


def test_graph_tracks_markdown_knowledge_and_observes_its_citations(tmp_path: Path, capsys) -> None:
    write_workspace(tmp_path)
    init_repo(tmp_path / "repos")
    (tmp_path / "repos/app.py").write_text("def run(): return 1\n", encoding="utf-8")
    evidence = tmp_path / "docs/evidence.txt"
    evidence.write_text("Observed output\n", encoding="utf-8")
    refs = [{"path": "docs/evidence.txt", "content_sha256": _sha256_text("Observed output\n")}]
    note = tmp_path / "docs/knowledge/run.md"
    note.parent.mkdir(exist_ok=True)
    contents = ("---\nid: K-run\nrepo_id: main\napplies_to: [app.py]\nsource_refs: "
                + json.dumps(refs) + "\n---\n# Run\n\nVerify the output.\n")
    note.write_text(contents, encoding="utf-8")
    _materialize(tmp_path)

    evidence.write_text("Changed observation\n", encoding="utf-8")
    code, observed = run_json(tmp_path, capsys, "graph", "query", "--file", "app.py")
    assert code == 0 and observed["data"]["freshness"]["status"] == "current"
    record = next(node["facts"]["record"] for node in observed["data"]["result"]["nodes"] if node["kind"] == "knowledge")
    assert record["record_path"] == "docs/knowledge/run.md"
    assert record["content_sha256"] == _sha256_text(contents)
    assert [source["status"] for source in record["source_statuses"]] == ["changed"]
    assert any(warning["code"] == "knowledge_source_changed" for warning in observed["warnings"])

    moved = note.with_name("run-observations.md")
    note.rename(moved)
    moved.write_text(contents + "Use the result in the report.\n", encoding="utf-8")
    code, stale = run_json(tmp_path, capsys, "graph", "query", "--file", "app.py")
    assert code == 0 and stale["data"]["freshness"]["status"] == "stale"
    assert stale["data"]["freshness"]["changed_root_paths"] == ["docs/knowledge/run-observations.md", "docs/knowledge/run.md"]
    assert stale["data"]["snapshot_digest"] == observed["data"]["snapshot_digest"]


def test_build_resolves_imports_only_for_changed_inputs(tmp_path: Path, monkeypatch) -> None:
    from tools.repoctl import graph, graph_store

    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    source = repo / "app.py"
    source.write_text("from service import get\ndef run(): return get()\n")
    (repo / "service.py").write_text("def get(): return 1\n")
    target = require_repo_target(tmp_path, repo_id="main")
    calls = []
    resolve = graph_store.resolve_code_imports

    def observed(entries, *, repo):
        calls.append(repo)
        return resolve(entries, repo=repo)

    monkeypatch.setattr(graph_store, "resolve_code_imports", observed)
    monkeypatch.setattr(graph, "resolve_code_imports", observed)
    first, problems, _ = materialize_graph(tmp_path, target=target)
    assert first is not None and not problems and calls == [repo]
    manifest = tmp_path / ".repoctl-state/graph/main/manifest.json"
    previous = manifest.stat()
    calls.clear()

    reused, problems, meta = materialize_graph(tmp_path, target=target)
    assert reused and not problems and meta["materialization"]["status"] == "reused"
    assert calls == []
    assert (manifest.stat().st_ino, manifest.stat().st_mtime_ns) == (previous.st_ino, previous.st_mtime_ns)

    source.write_text("def run(): return 2\n")
    updated, problems, _ = materialize_graph(tmp_path, target=target)
    assert updated is not None and not problems and calls == [repo]
    assert updated.snapshot_digest != first.snapshot_digest
    assert not any(edge.kind == "IMPORTS_FILE" for edge in updated.edges)


def test_graph_materialization_reuses_unchanged_inputs(tmp_path: Path) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    target = require_repo_target(tmp_path, repo_id="main")
    first, problems, _meta = materialize_graph(tmp_path, target=target)
    assert first is not None
    assert not [problem for problem in problems if problem.severity == "error"]

    second, problems, meta = materialize_graph(tmp_path, target=target)

    assert second is not None
    assert second.snapshot_digest == first.snapshot_digest
    assert not [problem for problem in problems if problem.severity == "error"]
    assert meta["materialization"]["status"] == "reused"
    assert meta["materialization"]["code_index"]["changed_paths"] == []

    mismatched_target = RepoTarget("main", repo, "repos/renamed", "pinned")
    loaded, load_problems, load_meta = load_materialized_graph(tmp_path, target=mismatched_target)
    assert loaded is None
    assert [problem.code for problem in load_problems] == ["graph_materialization_repository_mismatch"]
    assert load_meta["materialization"]["status"] == "repository_mismatch"

    provider_path = tmp_path / ".repoctl-state/graph/main/providers/python_ast.json"
    provider_text = provider_path.read_text(encoding="utf-8")
    provider_path.write_text("{not-json\n", encoding="utf-8")
    invalid, invalid_problems, invalid_meta = materialize_graph(tmp_path, target=target)
    assert invalid is None
    assert [problem.code for problem in invalid_problems] == ["graph_materialization_invalid"]
    assert invalid_meta["materialization"]["status"] == "invalid"
    assert provider_path.read_text(encoding="utf-8") == "{not-json\n"
    provider_path.write_bytes(b"\xff")
    unreadable, read_problems, read_meta = materialize_graph(tmp_path, target=target)
    assert unreadable is None
    assert [problem.code for problem in read_problems] == ["graph_materialization_unavailable"]
    assert read_meta["materialization"]["status"] == "unavailable"
    assert provider_path.read_bytes() == b"\xff"
    provider_path.write_text(provider_text, encoding="utf-8")


def test_graph_materialization_rebuilds_relations_when_structured_input_version_changes(
    tmp_path: Path,
    monkeypatch,
) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "Dockerfile").write_text("FROM scratch\nCOPY app.py /app/app.py\n", encoding="utf-8")
    (repo / "compose.yml").write_text(
        "services:\n  app:\n    build:\n      context: .\n      dockerfile: Dockerfile\n",
        encoding="utf-8",
    )
    (repo / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    target = require_repo_target(tmp_path, repo_id="main")

    first, problems, _meta = materialize_graph(tmp_path, target=target)

    assert first is not None
    assert not [problem for problem in problems if problem.severity == "error"]
    manifest_path = tmp_path / ".repoctl-state/graph/main/manifest.json"
    first_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    from tools.repoctl import graph_store

    monkeypatch.setattr(
        graph_store,
        "STRUCTURED_RELATION_INPUT_VERSION",
        first_manifest["structured_relation_input_version"] + 1,
    )

    second, problems, meta = materialize_graph(tmp_path, target=target)

    assert second is not None
    assert not [problem for problem in problems if problem.severity == "error"]
    assert any(
        edge.kind == "USES_FILE"
        and edge.from_id == file_id("main", "Dockerfile")
        and edge.to_id == file_id("main", "app.py")
        for edge in second.edges
    )
    assert meta["materialization"]["status"] == "updated"
    assert meta["materialization"]["updated_providers"] == []
    assert meta["materialization"]["code_index"]["changed_paths"] == []
    second_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert second_manifest["structured_relation_input_version"] == first_manifest["structured_relation_input_version"] + 1
    assert second_manifest["input_digest"] != first_manifest["input_digest"]



def test_graph_index_truncation_fails(tmp_path: Path, monkeypatch) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    target = require_repo_target(tmp_path, repo_id="main")

    def truncated_index(*args, **kwargs):
        return [], [], {"summary": {"truncated": True, "total": 2, "returned": 1, "parse_error": 0}}

    monkeypatch.setattr("tools.repoctl.graph.build_code_index", truncated_index)

    snapshot, problems, _meta = build_graph(tmp_path, target=target)

    assert snapshot is None
    assert problems[0].code == "graph_index_truncated"

def test_graph_build_keeps_snapshot_with_code_index_warning(tmp_path: Path, monkeypatch) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    target = require_repo_target(tmp_path, repo_id="main")

    def warning_index(*args, **kwargs):
        return (
            [
                CodeIndexEntry(path='app.py', workspace_path='repos/app.py', language='python', classification='included', symbols=[], imports=[], calls=[])
            ],
            [Problem("warning", "index_warning", "non-fatal index warning", "repos/app.py")],
            {"summary": {"truncated": False, "parse_error": 0}},
        )

    monkeypatch.setattr("tools.repoctl.graph.build_code_index", warning_index)

    snapshot, problems, _meta = build_graph(tmp_path, target=target)

    assert snapshot is not None
    assert problems[0].severity == "warning"
    assert any(node.id == file_id("main", "app.py") for node in snapshot.nodes)

def test_graph_parse_error_keeps_file_node_and_marks_completeness(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "bad.py").write_text("def broken(:\n", encoding="utf-8")
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    assert main(["graph", "build", "--full", "--json"]) == 0

    snapshot = _snapshot(json.loads(capsys.readouterr().out))
    assert snapshot["completeness"]["code_facts_complete"] is False
    assert snapshot["completeness"]["parse_error_count"] == 1
    file_node = next(node for node in snapshot["nodes"] if node["id"] == file_id("main", "bad.py"))
    assert file_node["facts"]["index"]["parse_status"] == "parse_error"

def test_graph_id_encoding_avoids_collisions() -> None:
    assert file_id("main", "a/b") != file_id("main", "a%2Fb")
    assert import_ref_id("main", "app.ts", "typescript", "a:b") != import_ref_id("main", "app.ts", "typescript", "a/b")
    assert import_ref_id("main", "one/app.ts", "typescript", "axios") != import_ref_id("main", "two/app.ts", "typescript", "axios")

def test_graph_python_ast_provider_adds_symbol_and_anchor_nodes(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "service.py").write_text(
        "class TokenService:\n"
        "    def issue(self):\n"
        "        return 'token'\n\n"
        "def helper():\n"
        "    return TokenService()\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    assert main(["graph", "build", "--full", "--json"]) == 0

    snapshot = _snapshot(json.loads(capsys.readouterr().out))
    assert "symbol" in snapshot["capabilities"]
    assert "anchor" in snapshot["capabilities"]
    symbols = [node for node in snapshot["nodes"] if node["kind"] == "symbol"]
    assert {node["facts"]["provider"]["qualified_name"] for node in symbols} == {"TokenService", "TokenService.issue", "helper"}
    assert all(node["identity"]["provider"] == "python_ast" for node in symbols)
    assert any(node["kind"] == "anchor" and node["identity"]["path"] == "service.py" for node in snapshot["nodes"])
    assert any(edge["kind"] == "DEFINES" and edge["from"] == file_id("main", "service.py") for edge in snapshot["edges"])
    assert any(edge["kind"] == "ANCHORS" and edge["assertion"] == "resolved" and edge["source"] == "python_ast" for edge in snapshot["edges"])



def test_graph_python_ast_provider_distinguishes_nested_function_from_method(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "nested.py").write_text(
        "class Service:\n"
        "    def method(self):\n"
        "        def inner():\n"
        "            return 1\n"
        "        return inner()\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    assert main(["graph", "build", "--full", "--json"]) == 0

    snapshot = _snapshot(json.loads(capsys.readouterr().out))
    kinds = {node["facts"]["provider"]["qualified_name"]: node["facts"]["provider"]["kind"] for node in snapshot["nodes"] if node["kind"] == "symbol"}
    assert kinds["Service.method"] == "method"
    assert kinds["Service.method.inner"] == "function"

def test_typescript_import_edges_use_parsed_declarations_and_refresh(tmp_path: Path) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "real.ts").write_text("export function run() { return 1; }\n")
    (repo / "fake.ts").write_text("export const fake = true;\n")
    (repo / "app.ts").write_text(
        "import { run } from './real';\n"
        "export { value } from './future';\n"
        "// import { fake } from './fake';\n"
        "/* require('./fake'); */\n"
        "const fixture = \"import { fake } from './fake';\";\n"
        "const template = `require('./fake')`;\n"
        "function shadowed(require: (name: string) => unknown) { return require('./fake'); }\n"
        "export const result = run();\n"
    )
    target = require_repo_target(tmp_path, repo_id="main")
    snapshot, problems, _meta = materialize_graph(tmp_path, target=target)
    assert snapshot is not None
    assert not [problem for problem in problems if problem.severity == "error"]
    declarations = [
        node.identity["raw_import"] for node in snapshot.nodes
        if node.kind == "import_ref" and node.identity["importer_path"] == "app.ts"
    ]
    assert set(declarations) == {"./real", "./future"}
    assert any(edge.kind == "IMPORTS_FILE" and edge.to_id == file_id("main", "real.ts") for edge in snapshot.edges)
    assert not any(edge.kind == "IMPORTS_FILE" and edge.to_id == file_id("main", "fake.ts") for edge in snapshot.edges)

    (repo / "future.ts").write_text("export const value = 2;\n")
    refreshed, problems, _meta = materialize_graph(tmp_path, target=target)
    assert refreshed is not None
    assert not [problem for problem in problems if problem.severity == "error"]
    assert any(edge.kind == "IMPORTS_FILE" and edge.to_id == file_id("main", "future.ts") for edge in refreshed.edges)

    (repo / "app.ts").write_text("// import { run } from './real';\nexport const result = 3;\n")
    changed, problems, _meta = materialize_graph(tmp_path, target=target)
    assert changed is not None
    assert not [problem for problem in problems if problem.severity == "error"]
    assert not any(node.kind == "import_ref" and node.identity["importer_path"] == "app.ts" for node in changed.nodes)


def test_graph_reports_unreadable_provider_input_without_materializing(tmp_path: Path, monkeypatch) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "pubspec.yaml").write_text("name: sample\n")
    package_config = repo / ".dart_tool/package_config.json"
    package_config.parent.mkdir()
    package_config.write_text('{"configVersion":2,"packages":[]}\n')
    read_bytes = Path.read_bytes
    def read(path: Path) -> bytes:
        if path == package_config:
            raise PermissionError("package config is unreadable")
        return read_bytes(path)
    monkeypatch.setattr(Path, "read_bytes", read)
    snapshot, problems, meta = materialize_graph(tmp_path, target=require_repo_target(tmp_path, repo_id="main"))
    assert snapshot is None
    assert [problem.code for problem in problems] == ["graph_input_unreadable"]
    assert meta["materialization"]["status"] == "unavailable"
    assert not (tmp_path / ".repoctl-state/graph/main/snapshot.json").exists()


def test_knowledge_citation_does_not_declare_code_applicability(tmp_path: Path, monkeypatch) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    for name in ("applies.py", "cited.py"):
        (repo / name).write_text("value = 1\n")
    monkeypatch.setattr("tools.repoctl.graph.knowledge_records_for_graph", lambda *args, **kwargs: ([
        {
            "id": "K-1", "claim": "A saved decision", "status": "active",
            "applies_to": {"paths": ["applies.py"]},
            "source_refs": [{"path": "repos/cited.py", "content_sha256": "sha256:" + "a" * 64}],
        }
    ], []))
    snapshot, problems, _meta = build_graph(tmp_path, target=require_repo_target(tmp_path, repo_id="main"))
    assert snapshot is not None
    assert not [problem for problem in problems if problem.severity == "error"]
    applies = [edge.to_id for edge in snapshot.edges if edge.kind == "KNOWLEDGE_APPLIES_TO"]
    assert applies == [file_id("main", "applies.py")]
    provenance = [edge for edge in snapshot.edges if edge.kind == "KNOWLEDGE_SOURCED_FROM"]
    assert len(provenance) == 1
    assert provenance[0].assertion == "recorded"


def test_structural_incremental_build_preserves_cross_file_context(tmp_path: Path) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    sources = {
        "go/main.go": "package queue\nfunc Dispatch() { Run() }\n",
        "go/run.go": "package queue\nfunc Run() {}\n",
        "main.rs": "mod clock;\nfn main() { clock::tick(); }\n",
        "clock.rs": "pub fn tick() {}\n",
    }
    for path, source in sources.items():
        source_path = repo / path
        source_path.parent.mkdir(parents=True, exist_ok=True)
        source_path.write_text(source, encoding="utf-8")
    target = require_repo_target(tmp_path, repo_id="main")
    original, original_problems, _ = materialize_graph(tmp_path, target=target)
    assert original is not None and not original_problems
    assert len([edge for edge in original.edges if edge.kind == "CALLS"]) == 2

    (repo / "go/run.go").write_text("// shifted declaration\n" + sources["go/run.go"], encoding="utf-8")
    updated, update_problems, _ = materialize_graph(tmp_path, target=target)
    rebuilt, rebuild_problems, _ = materialize_graph(tmp_path, target=target, rebuild=True)

    assert updated is not None and rebuilt is not None
    assert not update_problems and not rebuild_problems
    assert len([edge for edge in updated.edges if edge.kind == "CALLS"]) == 2
    assert updated.to_dict() == rebuilt.to_dict()

    (repo / "placeholder.txt").write_text("excluded source\n", encoding="utf-8")
    for path in sources:
        source_path = repo / path
        source_path.unlink()
        source_path.symlink_to(repo / "placeholder.txt")
    empty, empty_problems, _ = materialize_graph(tmp_path, target=target)
    clean, clean_problems, _ = materialize_graph(tmp_path, target=target, rebuild=True)

    assert empty is not None and clean is not None
    assert not empty_problems and not clean_problems
    assert not [edge for edge in empty.edges if edge.kind in {"CALLS", "IMPORTS_FILE"}]
    assert empty.to_dict() == clean.to_dict()


def _typescript_compiler_wrapper(root: Path, name: str, prefix: str = "") -> Path:
    from tools.repoctl.graph_typescript_provider import _bundled_compiler

    compiler, _source = _bundled_compiler(root)
    assert compiler is not None
    wrapper = root / name
    wrapper.write_text(prefix + "module.exports = require(" + json.dumps(str(compiler)) + ");\n")
    return wrapper


def test_graph_build_retries_a_failed_provider_without_changing_source(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "app.ts").write_text("export function helper() { return 42; }\n")
    unavailable = tmp_path / "compiler-unavailable"
    unavailable.touch()
    compiler = _typescript_compiler_wrapper(
        tmp_path, "compiler.cjs",
        "if (require('node:fs').existsSync(" + json.dumps(str(unavailable))
        + ")) throw new Error('temporary compiler failure');\n",
    )
    monkeypatch.setenv("REPOCTL_TYPESCRIPT_LIB", str(compiler))

    def call(*words):
        assert main(["--workspace-root", str(tmp_path), *words, "--json"]) == 0
        return json.loads(capsys.readouterr().out)["data"]

    first = call("graph", "build")
    assert any(
        failure["code"] == "typescript_provider_failed"
        for failure in first["summary"]["completeness"]["provider_failures"]
    )
    unavailable.unlink()
    recovered = call("graph", "build")
    assert recovered["materialization"]["updated_providers"] == ["typescript_compiler"]
    assert call("graph", "query", "--symbol", "helper")["result"]["query_status"] == "found"
    assert call("graph", "build")["materialization"]["status"] == "reused"


def test_graph_build_observes_a_changed_compiler_selection(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "app.ts").write_text("export function helper() { return 42; }\n")
    working = _typescript_compiler_wrapper(tmp_path, "working.cjs")
    broken = _typescript_compiler_wrapper(
        tmp_path, "broken.cjs", "throw new Error('selected compiler is unavailable');\n",
    )
    monkeypatch.setenv("REPOCTL_TYPESCRIPT_LIB", str(working))

    def call(*words):
        assert main(["--workspace-root", str(tmp_path), *words, "--json"]) == 0
        return json.loads(capsys.readouterr().out)["data"]

    call("graph", "build")
    assert call("graph", "query", "--symbol", "helper")["result"]["query_status"] == "found"
    monkeypatch.setenv("REPOCTL_TYPESCRIPT_LIB", str(broken))
    changed = call("graph", "query", "--symbol", "helper")
    assert changed["freshness"]["status"] == "stale"
    assert changed["freshness"]["changed_provider_tools"] == ["typescript_compiler"]
    selected = call("graph", "build")
    assert any(
        failure["code"] == "typescript_provider_failed"
        for failure in selected["summary"]["completeness"]["provider_failures"]
    )
    assert call("graph", "query", "--symbol", "helper")["result"]["query_status"] == "unavailable"
    monkeypatch.setenv("REPOCTL_TYPESCRIPT_LIB", str(working))
    call("graph", "build")
    assert call("graph", "query", "--symbol", "helper")["result"]["query_status"] == "found"


def test_graph_detects_dart_sdk_replacement_behind_the_same_launcher(tmp_path: Path, monkeypatch, capsys) -> None:
    from tools.repoctl import graph_dart_provider
    from tools.repoctl.graph_semantic_model import SemanticProviderResult

    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "app.dart").write_text("void run() {}\n")
    launcher = tmp_path / "flutter/bin/dart"
    sdk = launcher.parent / "cache/dart-sdk"
    native = sdk / "bin/dart"
    native.parent.mkdir(parents=True)
    native.write_text("compiler version one")
    core = sdk / "lib/core/core.dart"
    core.parent.mkdir(parents=True)
    core.write_text("library dart.core;\n")
    launcher.write_text("stable wrapper")
    monkeypatch.setattr(graph_dart_provider, "_dart_executable", lambda: (str(launcher), "path"))
    analyzed = []

    def analyze(**kwargs):
        analyzed.append(kwargs["analysis_paths"])
        return SemanticProviderResult(provider="dart_analyzer", languages=("dart",))

    monkeypatch.setattr(graph_dart_provider, "build_dart_semantics", analyze)
    _materialize(tmp_path)
    native.write_text("compiler version two")
    code, observed = run_json(tmp_path, capsys, "graph", "query", "--file", "app.dart")
    assert code == 0
    freshness = observed["data"]["freshness"]
    assert freshness["status"] == "stale"
    assert freshness["changed_paths"] == []
    assert freshness["changed_provider_tools"] == ["dart_analyzer"]
    assert freshness["provider_stale_paths"] == {"dart_analyzer": ["app.dart"]}
    assert analyzed == [{"app.dart"}]


def test_graph_materialization_keeps_one_current_state_set_and_prunes_legacy_evidence(
    tmp_path: Path, capsys
) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    target = require_repo_target(tmp_path, repo_id="main")
    state_dir = tmp_path / ".repoctl-state/graph/main"
    state_dir.mkdir(parents=True)
    (state_dir / "evidence.sqlite3").write_bytes(b"legacy evidence index")
    first, problems, _meta = materialize_graph(tmp_path, target=target)
    assert first is not None
    assert not [problem for problem in problems if problem.severity == "error"]
    assert {path.name for path in state_dir.iterdir()} == {
        "manifest.json", "snapshot.json", "source-index.sqlite3", "providers",
    }
    assert {path.name for path in (state_dir / "providers").iterdir()} == {
        "python_ast.json", "typescript_compiler.json", "dart_analyzer.json",
        "csharp_roslyn.json", "tree_sitter_structural.json",
    }
    size = sum(path.stat().st_size for path in state_dir.rglob("*") if path.is_file())
    write_settings(tmp_path, {"state_files": {
        "max_graph_bytes": size,
        "max_temp_bytes": 100,
        "max_temp_files": 5,
        "temp_paths": ["graph-tools", "evidence"],
    }})
    code, payload = run_json(tmp_path, capsys, "check")
    assert code == 0
    assert [item for item in payload["warnings"] if item["code"].startswith("state_")] == []
    second, problems, meta = materialize_graph(tmp_path, target=target)
    assert second is not None
    assert meta["materialization"]["status"] == "reused"
    assert not [problem for problem in problems if problem.severity == "error"]
    assert sum(path.stat().st_size for path in state_dir.rglob("*") if path.is_file()) == size
    assert {path.name for path in state_dir.iterdir()} == {
        "manifest.json", "snapshot.json", "source-index.sqlite3", "providers",
    }


def test_graph_refreshes_tracked_files_when_git_diff_is_empty(tmp_path: Path, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    source = repo / "module.py"
    source.write_text("def original():\n    return 1\n", encoding="utf-8")
    commit_all(repo)

    def call(*words):
        assert main(["--workspace-root", str(tmp_path), *words, "--json"]) == 0
        return json.loads(capsys.readouterr().out)["data"]

    call("graph", "build")
    subprocess.run(
        ["git", "update-index", "--assume-unchanged", "module.py"], cwd=repo, check=True,
    )
    source.write_text("def replacement():\n    return 2\n", encoding="utf-8")
    assert subprocess.check_output(["git", "status", "--porcelain"], cwd=repo, text=True) == ""

    stale = call("graph", "query", "--symbol", "original")
    assert stale["freshness"]["status"] == "stale"
    assert stale["freshness"]["changed_paths"] == ["module.py"]

    refreshed = call("graph", "build")["materialization"]
    assert refreshed["status"] == "updated"
    assert refreshed["code_index"]["changed_paths"] == ["module.py"]
    assert refreshed["source_index"]["updated_paths"] == ["repos/module.py"]
    current = call("graph", "query", "--symbol", "replacement")
    assert current["result"]["query_status"] == "found"
    assert current["freshness"]["status"] == "current"
    assert call("graph", "query", "--symbol", "original")["result"]["query_status"] == "not_found"

    indexed = call("index", "code")
    assert next(item for item in indexed["files"] if item["path"] == "module.py")["symbols"] == ["replacement"]
    searched = call("graph", "search", "replacement")
    assert searched["index"]["status"] == "current"
    assert any(item["path"] == "repos/module.py" for item in searched["results"])
    assert all(
        item["path"] != "repos/module.py"
        for item in call("graph", "search", "original")["results"]
    )
    assert call("graph", "build")["materialization"]["status"] == "reused"
