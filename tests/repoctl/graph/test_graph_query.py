from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from tests.repoctl.graph.test_graph_build import _materialize
from tools.repoctl.cli import main
from tools.repoctl.graph_model import digest_data, file_id, import_ref_id
from tools.repoctl.repositories import require_repo_target
from tests.repoctl.io_audit import reject_directory_enumeration
from tests.repoctl.workspace.test_check import write_workspace
from tests.repoctl.repository.test_repositories import init_repo



def test_graph_query_file_returns_typed_subgraph(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "package.json").write_text('{"name":"graph-query-fixture"}\n', encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src/app.py").write_text("import hashlib\n\n\ndef api_error():\n    return 'root'\n", encoding="utf-8")
    (repo / "repos/src").mkdir(parents=True)
    (repo / "repos/src/app.py").write_text("def nested_app():\n    return 'nested'\n", encoding="utf-8")
    (repo / "repos/only.py").write_text("def only_nested():\n    return 'nested'\n", encoding="utf-8")
    _materialize(tmp_path)
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))
    target = require_repo_target(tmp_path, repo_id="main")
    monkeypatch.setattr("tools.repoctl.repositories.require_repo_target", lambda root, repo_id=None: target)
    with reject_directory_enumeration(
        monkeypatch,
        repo / "src",
        repo / "repos",
        repo / "package.json",
    ) as product_reads:
        assert main(["graph", "query", "--file", "src/app.py", "--json"]) == 0

        payload = json.loads(capsys.readouterr().out)
        result = payload["data"]["result"]
        assert result["matches"][0]["component_ids"] == [
            "component:package.json:.:graph-query-fixture"
        ]
        assert result["query"] == {"type": "file", "path": "src/app.py"}
        assert any(node["id"] == file_id("main", "src/app.py") for node in result["nodes"])
        assert any(edge["kind"] == "CONTAINS" and edge["to"] == file_id("main", "src/app.py") for edge in result["edges"])

        assert main(["graph", "query", "--file", "repos/src/app.py", "--json"]) == 1
        ambiguous_path = json.loads(capsys.readouterr().out)
        ambiguous_result = ambiguous_path["data"]["result"]
        assert ambiguous_path["problems"][0]["code"] == "graph_query_ambiguous_path"
        assert [item["path"] for item in ambiguous_result["candidates"]] == ["repos/src/app.py", "src/app.py"]
        assert main(["graph", "query", "--file", "repos/only.py", "--json"]) == 0
        exact_repo_path = json.loads(capsys.readouterr().out)["data"]["result"]
        assert exact_repo_path["query"] == {"type": "file", "path": "repos/only.py"}

        assert main(["graph", "query", "--symbol", "api_error", "--in-file", "../outside.py", "--json"]) == 1
        invalid_in_file = json.loads(capsys.readouterr().out)
        assert invalid_in_file["problems"][0]["code"] == "graph_query_invalid_path"

        assert main(["graph", "query", "--symbol", "api_error", "--in-file", "repos/src/app.py", "--json"]) == 1
        ambiguous_in_file = json.loads(capsys.readouterr().out)
        assert ambiguous_in_file["data"]["query_status"] == "ambiguous"
        assert [item["path"] for item in ambiguous_in_file["data"]["result"]["candidates"]] == ["repos/src/app.py", "src/app.py"]

        assert main(["graph", "query", "--symbol", "api_error", "--in-file", "missing/app.py", "--json"]) == 0
        missing_in_file = json.loads(capsys.readouterr().out)
        assert missing_in_file["data"]["query_status"] == "not_found"
        assert {item["path"] for item in missing_in_file["data"]["result"]["candidates"]} == {"repos/src/app.py", "src/app.py"}

    assert product_reads == []


def test_graph_readers_validate_saved_artifacts_once(tmp_path: Path, monkeypatch, capsys) -> None:
    from tools.repoctl import graph_store

    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "app.py").write_text("def run(): return 1\n", encoding="utf-8")
    _materialize(tmp_path)
    prefix = ["--workspace-root", str(tmp_path), "graph"]
    reads: Counter[Path] = Counter()
    read = graph_store._read_materialization_json

    def observe(root: Path, path: Path, target):
        reads[path] += 1
        return read(root, path, target)

    monkeypatch.setattr(graph_store, "_read_materialization_json", observe)
    for args in (("query", "--file", "app.py"), ("workflow", "--symbol", "run")):
        reads.clear()
        assert main([*prefix, *args, "--json"]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["data"]["freshness"]["status"] == "current"
        assert {path.name for path in reads} >= {"manifest.json", "snapshot.json", "python_ast.json"}
        assert set(reads.values()) == {1}

    state = tmp_path / ".repoctl-state/graph/main"
    provider = state / "providers/python_ast.json"
    provider_data = json.loads(provider.read_text(encoding="utf-8"))
    provider.unlink()

    def assert_degraded(cause: str) -> None:
        assert main([*prefix, "query", "--file", "app.py", "--json"]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["data"]["query_status"] == "found"
        materialization = payload["data"]["materialization"]
        assert materialization["status"] == "materialized_degraded"
        assert materialization["components"] == {"relations": "available", "provider_artifacts": "unavailable"}
        assert payload["data"]["freshness"]["missing_provider_artifacts"] == ["python_ast"]
        warnings = [item for item in payload["warnings"] if item["code"] == "graph_provider_artifacts_unavailable"]
        assert len(warnings) == 1 and warnings[0]["cause_code"] == cause
        assert warnings[0]["message"].endswith(" --rebuild")

    assert_degraded("graph_materialization_incomplete")
    assert not provider.exists()
    provider_data["symbols"] = None
    invalid_provider = json.dumps(provider_data)
    provider.write_text(invalid_provider, encoding="utf-8")
    manifest_path = state / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["provider_result_digests"]["python_ast"] = digest_data(provider_data)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    assert_degraded("graph_materialization_invalid")
    assert provider.read_text(encoding="utf-8") == invalid_provider


def test_graph_query_import_returns_declaring_files(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "frontend").mkdir()
    (repo / "frontend/app.ts").write_text("import axios from 'axios';\n", encoding="utf-8")
    _materialize(tmp_path)
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    assert main(["graph", "query", "--import", "axios", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)["data"]["result"]
    assert result["query"] == {"type": "import", "raw_import": "axios"}
    assert any(node["id"] == import_ref_id("main", "frontend/app.ts", "typescript", "axios") for node in result["nodes"])
    assert any(node["id"] == file_id("main", "frontend/app.ts") for node in result["nodes"])
    declaration = next(edge for edge in result["edges"] if edge["kind"] == "DECLARES_IMPORT")
    assert declaration["assertion"] == "observed"
    assert declaration["source"] == "typescript_compiler"


def test_graph_query_requires_exactly_one_selector(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    _materialize(tmp_path)
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    assert main(["graph", "query", "--json"]) == 1
    missing = json.loads(capsys.readouterr().out)
    assert missing["problems"][0]["code"] == "graph_query_selector_required"

    assert main(["graph", "query", "--file", "app.py", "--symbol", "run", "--json"]) == 1
    ambiguous = json.loads(capsys.readouterr().out)
    assert ambiguous["problems"][0]["code"] == "graph_query_selector_ambiguous"

    assert main(["graph", "query", "--file", "missing.py", "--json"]) == 0
    missing = json.loads(capsys.readouterr().out)
    assert missing["ok"] is True
    assert missing["data"]["query_status"] == "not_found"
    assert missing["data"]["completeness"]["status"] in {"complete", "partial"}
    assert missing["data"]["result"]["candidates"] == []

    assert main(["graph", "query", "--impact-symbol", "missing_owner", "--depth", "2", "--json"]) == 0
    missing_impact = json.loads(capsys.readouterr().out)
    expected_selector = {"type": "impact_symbol", "symbol": "missing_owner", "depth": 2}
    assert missing_impact["data"]["query_status"] == "not_found"
    assert missing_impact["data"]["result"]["query"] == expected_selector

    assert main(["graph", "query", "--file", "missing/app.py", "--json"]) == 0
    same_name = json.loads(capsys.readouterr().out)
    assert same_name["data"]["result"]["candidates"][0]["path"] == "app.py"




def test_graph_query_reports_snapshot_freshness(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    _materialize(tmp_path)
    state = tmp_path / ".repoctl-state/graph/main"

    def artifacts():
        return {path: (path.stat().st_ino, path.stat().st_mtime_ns, path.read_bytes())
                for path in state.rglob("*") if path.is_file()}

    saved = artifacts()
    (repo / "app.py").write_text("def run():\n    return 2\n", encoding="utf-8")
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    for reader, selector in (("query", ["--file", "app.py"]), ("workflow", ["--symbol", "run"])):
        assert main(["graph", reader, *selector, "--json"]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["data"]["result"]
        assert payload["data"]["freshness"]["status"] == "stale"
        assert payload["data"]["freshness"]["knowledge_input_changed"] is False
        assert payload["data"]["freshness"]["changed_paths"] == ["app.py"]
        assert any(warning["code"] == "graph_snapshot_stale" for warning in payload["warnings"])
        assert artifacts() == saved


def test_graph_call_query_reports_defined_but_missing_provider_as_unavailable(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "app.ts").write_text("export function run() { return 1; }\n", encoding="utf-8")
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr("tools.repoctl.graph_typescript_provider._find_compiler", lambda repo, entries: (None, ""))
    monkeypatch.setattr("tools.repoctl.graph_typescript_provider._bundled_compiler", lambda root: (None, ""))
    _materialize(tmp_path)

    assert main(["graph", "query", "--callers-of", "run", "--in-file", "app.ts", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["data"]["query_status"] == "unavailable"
    assert payload["data"]["result"]["query_status"] == "unavailable"
    assert payload["data"]["completeness"]["status"] == "partial"
    assert any(warning["code"] == "graph_query_unavailable" for warning in payload["warnings"])


def test_missing_graph_symbol_requires_complete_coverage(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "healthy.py").write_text("def available(): pass\n", encoding="utf-8")
    (repo / "broken.py").write_text("def hidden(: pass\n", encoding="utf-8")
    _materialize(tmp_path)
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    for selector in ("--symbol", "--callers-of", "--callees-of", "--impact-symbol", "--import"):
        assert main(["graph", "query", selector, "hidden", "--json"]) == 0
        result = json.loads(capsys.readouterr().out)["data"]
        assert result["query_status"] == "partial"
        assert result["completeness"]["provider_coverage"]["symbols"]["failed_paths"] == ["broken.py"]
    for name, scope, status in [
        ("available", [], "found"), ("hidden", ["--in-file", "healthy.py"], "not_found"),
        ("hidden", ["--in-file", "broken.py"], "unavailable"),
    ]:
        assert main(["graph", "query", "--symbol", name, *scope, "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["data"]["query_status"] == status


def test_graph_shell_only_repo_reports_provider_coverage_as_unsupported(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "run.sh").write_text("#!/bin/sh\nrun_task() { echo ok; }\n", encoding="utf-8")
    _materialize(tmp_path)
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))


    assert main(["graph", "query", "--symbol", "run_task", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    completeness = payload["data"]["completeness"]
    assert payload["data"]["query_status"] == "unsupported"
    assert completeness["capabilities"]["symbols"] == "unsupported"
    assert completeness["capabilities"]["calls"] == "unsupported"
    assert completeness["provider_coverage"]["symbols"]["unsupported_paths"] == ["run.sh"]


def test_graph_relations_are_independent_of_source_index(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    _materialize(tmp_path)
    database = tmp_path / ".repoctl-state/graph/main/source-index.sqlite3"
    database.rename(database.with_suffix(".removed"))
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    assert main(["graph", "query", "--file", "app.py", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["data"]["query_status"] == "found"
    assert result["data"]["materialization"]["components"] == {
        "relations": "available",
        "provider_artifacts": "available",
    }
    assert result["data"]["materialization"]["status"] == "materialized"


def test_symbol_neighborhood_is_independent_of_snapshot_edge_order(tmp_path: Path) -> None:
    from dataclasses import replace
    from tools.repoctl.graph import build_graph, query_graph

    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "app.py").write_text(
        "def chosen():\n    return 1\n\ndef unrelated():\n    return 2\n",
        encoding="utf-8",
    )
    target = require_repo_target(tmp_path, repo_id="main")
    snapshot, problems, _ = build_graph(tmp_path, target=target)
    assert snapshot is not None and not problems

    forward, forward_problems = query_graph(snapshot, callees_of="chosen")
    reversed_result, reverse_problems = query_graph(
        replace(snapshot, edges=list(reversed(snapshot.edges))), callees_of="chosen",
    )

    assert not forward_problems and not reverse_problems
    assert forward == reversed_result
    assert {node["facts"]["provider"]["name"] for node in forward["nodes"] if node["kind"] == "symbol"} == {"chosen"}
    assert len([node for node in forward["nodes"] if node["kind"] == "anchor"]) == 1


def test_graph_recovery_command_selects_external_workspace_from_another_directory(tmp_path: Path, capsys) -> None:
    import shlex
    import subprocess

    root = tmp_path / "writer's workspace"
    root.mkdir()
    write_workspace(root)
    init_repo(root / "repos")
    (root / "repos/app.py").write_text("def computed(): return 2\n")
    graph = ["--workspace-root", str(root), "graph"]
    for selector, code in [
        (["query", "--file", "../app.py"], "graph_query_invalid_path"),
        (["query", "--symbol", "computed", "--depth", "0"], "graph_query_invalid_depth"),
        (["workflow", "--symbol", "computed", "--in-file", "/app.py"], "graph_workflow_invalid"),
    ]:
        assert main([*graph, *selector, "--json"]) == 1
        assert json.loads(capsys.readouterr().out)["problems"][0]["code"] == code

    args = [*graph, "query", "--symbol", "computed", "--json"]
    assert main(args) == 1
    missing = json.loads(capsys.readouterr().out)
    assert missing["problems"][0]["code"] == "graph_snapshot_missing"
    command = shlex.split(missing["data"]["materialization"]["refresh_command"])
    assert command[1:3] == ["--workspace-root", str(root)]
    assert Path(command[0]).is_absolute()
    assert not (root / ".repoctl-state").exists()
    subprocess.run([*command, "--json"], cwd=tmp_path, check=True, capture_output=True)
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["data"]["query_status"] == "found"

    snapshot_path = root / ".repoctl-state/graph/main/snapshot.json"
    data = json.loads(snapshot_path.read_text(encoding="utf-8"))
    for text, status, code in [
        (json.dumps({**data, "schema_version": -1}), "incompatible", "graph_materialization_schema_mismatch"),
        ("{", "invalid", "graph_materialization_invalid"),
    ]:
        snapshot_path.write_text(text, encoding="utf-8")
        assert main(args) == 1
        failure = json.loads(capsys.readouterr().out)
        assert failure["problems"][0]["code"] == code
        assert failure["data"]["materialization"] == {
            "status": status, "refresh_command": shlex.join([*command, "--rebuild"]),
        }
        assert snapshot_path.read_text(encoding="utf-8") == text
