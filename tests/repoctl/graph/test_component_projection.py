from __future__ import annotations

from pathlib import Path

import pytest

from tools.repoctl.component_projection import (
    ComponentManifestRegistry,
    ComponentManifestProvider,
    DEFAULT_COMPONENT_MANIFEST_REGISTRY,
    annotate_graph_query_components,
    component_projection,
)
from tools.repoctl.graph import query_graph
from tools.repoctl.graph_model import GraphEdge, GraphNode, GraphSnapshot, file_id, repository_id
from tools.repoctl.graph_store import materialize_graph
from tools.repoctl.repositories import require_repo_target
from tests.repoctl.repository.test_repositories import init_repo
from tests.repoctl.workspace.test_check import write_workspace


def component_manifest_fact(text: str, *, manifest_path: str):
    return DEFAULT_COMPONENT_MANIFEST_REGISTRY.manifest_fact(manifest_path, text)


def test_component_projection_reports_only_query_visible_crossings() -> None:
    web_path = "apps/web/src/client.ts"
    api_path = "services/api/src/server.py"
    web = file_id("main", web_path)
    api = file_id("main", api_path)
    web_component = "component:package.json:apps/web:web"
    api_component = "component:pyproject.toml:services/api:api"
    snapshot = GraphSnapshot(
        repository={"id": "main", "path": "repos", "identity_source": "reserved"},
        sources=[],
        completeness={},
        nodes=[
            GraphNode(repository_id("main"), "repository", {"id": "main"}),
            GraphNode(file_id("main", "apps/web/package.json"), "file", {"path": "apps/web/package.json"}, {"component_manifest": {"provider": "package.json", "name": "web"}}),
            GraphNode(file_id("main", "services/api/pyproject.toml"), "file", {"path": "services/api/pyproject.toml"}, {"component_manifest": {"provider": "pyproject.toml", "name": "api"}}),
            GraphNode(web, "file", {"path": web_path}),
            GraphNode(api, "file", {"path": api_path}),
        ],
        edges=[GraphEdge("USES_FILE", web, api, "resolved", "structured")],
    ).with_digest()

    projection = component_projection(snapshot)
    relation = projection["relations"][0]
    assert projection["subjects"][web] == [web_component]
    assert projection["subjects"][api] == [api_component]
    assert relation["edge"] == "USES_FILE"
    assert set(relation["crossed_component_ids"]) == {web_component, api_component}

    web_match = {"id": web, "kind": "file", "path": web_path}
    api_match = {"id": api, "kind": "file", "path": api_path}
    query = {"matches": [web_match], "nodes": [], "edges": [], "paths": []}
    hidden = annotate_graph_query_components(query, projection)
    assert hidden["matches"][0]["component_ids"] == [web_component]
    assert hidden["component_crossing_count"] == 0

    route = {"edge": "USES_FILE", "from": web_match, "to": api_match}
    visible = annotate_graph_query_components({**query, "paths": [route]}, projection)
    assert visible["component_crossing_count"] == 1
    assert visible["component_crossings"][0]["edge"] == "USES_FILE"


@pytest.mark.parametrize(("path", "text", "provider", "name"), [
    (
        "game/Assets/OrbitDuel/Networking/Authority/OrbitDuel.Networking.Authority.asmdef",
        '{"name": "OrbitDuel.Networking.Authority", "references": ["OrbitDuel.Simulation"]}',
        "unity.asmdef", "OrbitDuel.Networking.Authority",
    ),
    (
        "pubspec.yaml",
        "name: demo_app # the package name\n# documentation\u2028name: example_only\n",
        "pubspec.yaml", "demo_app",
    ),
])
def test_named_component_manifests_use_the_declared_name(path, text, provider, name) -> None:
    assert component_manifest_fact(text, manifest_path=path) == {"provider": provider, "name": name}


def test_swift_manifest_projects_package_and_target_paths() -> None:
    assert component_manifest_fact(
        'import PackageDescription\n'
        'let package = Package(name: "CarryMesh", targets: [.target(name: "CarryMesh")])\n',
        manifest_path="ios/Package.swift",
    ) == {
        "provider": "Package.swift",
        "components": [
            {"name": "CarryMesh", "root": ""},
            {"name": "CarryMesh", "root": "Sources/CarryMesh"},
        ],
    }
    assert component_manifest_fact(
        'let package = Package(\n'
        '  name: "Demo",\n'
        '  targets: [\n'
        '    .target(name: "Core", dependencies: [.target(name: "Support")], path: "Modules/Core"),\n'
        '    .testTarget(name: "CoreTests"),\n'
        '    .executableTarget(name: "DemoCLI")\n'
        '  ]\n'
        ')\n',
        manifest_path="Package.swift",
    ) == {
        "provider": "Package.swift",
        "components": [
            {"name": "Demo", "root": ""},
            {"name": "Core", "root": "Modules/Core"},
            {"name": "DemoCLI", "root": "Sources/DemoCLI"},
            {"name": "CoreTests", "root": "Tests/CoreTests"},
        ],
    }


@pytest.mark.parametrize("declaration", [
    "module example.com/demo // application module\n",
    "module example.com/demo// adjacent comment\n",
    "module example.com/demo\n// documentation\u2028module example.com/phantom\n",
    '\tmodule "example.com/demo" // quoted name\n',
    "module (\n\t`example.com/demo` // grouped name\n)\n",
])
def test_go_manifest_projects_module_name(declaration: str) -> None:
    assert component_manifest_fact(
        declaration + "\ngo 1.20\n", manifest_path="go.mod",
    ) == {"provider": "go.mod", "name": "example.com/demo"}


def test_gradle_manifest_projects_declared_projects_and_membership() -> None:
    manifest_path = "android/settings.gradle.kts"
    gradle_fact = component_manifest_fact(
        'rootProject.name = "carrymesh-android"\n'
        'include(":carrymesh-android", ":qualification-app")\n',
        manifest_path=manifest_path,
    )
    assert gradle_fact == {
        "provider": "gradle.settings",
        "components": [
            {"name": "carrymesh-android", "root": ""},
            {"name": ":carrymesh-android", "root": "carrymesh-android"},
            {"name": ":qualification-app", "root": "qualification-app"},
        ],
    }
    source_path = "android/carrymesh-android/src/main/kotlin/CarryMesh.kt"
    source_id = file_id("main", source_path)
    snapshot = GraphSnapshot(
        repository={"id": "main", "path": "repos", "identity_source": "reserved"},
        sources=[],
        completeness={},
        nodes=[
            GraphNode(
                file_id("main", manifest_path), "file", {"path": manifest_path},
                {"component_manifest": gradle_fact},
            ),
            GraphNode(source_id, "file", {"path": source_path}),
        ],
        edges=[],
    ).with_digest()
    assert component_projection(snapshot)["subjects"][source_id] == [
        "component:gradle.settings:android/carrymesh-android::carrymesh-android",
        "component:gradle.settings:android:carrymesh-android",
    ]


def test_gradle_manifest_uses_explicit_project_directories() -> None:
    assert component_manifest_fact(
        'rootProject.name = "demo"\n'
        'val docs = """\ninclude(":fake")\n"""\n'
        'include(":app")\n'
        'project(":app").projectDir = file("actual/app")\n',
        manifest_path="settings.gradle.kts",
    ) == {
        "provider": "gradle.settings",
        "components": [
            {"name": "demo", "root": ""},
            {"name": ":app", "root": "actual/app"},
        ],
    }


def test_component_membership_uses_the_stored_snapshot(tmp_path: Path) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "apps/web/src").mkdir(parents=True)
    (repo / "apps/web/package.json").write_text('{"name":"web"}\n', encoding="utf-8")
    path = "apps/web/src/client.ts"
    (repo / path).write_text("export const owner = true;\n", encoding="utf-8")
    target = require_repo_target(tmp_path, repo_id="main")
    snapshot, problems, _meta = materialize_graph(tmp_path, target=target, rebuild=True)
    assert snapshot is not None
    assert not [problem for problem in problems if problem.severity == "error"]

    payload, problems = query_graph(snapshot, file=path)
    assert problems == []
    assert payload is not None
    (repo / "apps/web/package.json").write_text('{"name":"web-renamed"}\n', encoding="utf-8")

    replay, replay_problems = query_graph(snapshot, file=path)
    assert replay_problems == []
    assert replay is not None
    assert replay["matches"][0]["component_ids"] == payload["matches"][0]["component_ids"]

    rebuilt, rebuild_problems, _meta = materialize_graph(tmp_path, target=target, rebuild=True)
    assert rebuilt is not None
    assert not [problem for problem in rebuild_problems if problem.severity == "error"]
    refreshed, refreshed_problems = query_graph(rebuilt, file=path)
    assert refreshed_problems == []
    assert refreshed is not None
    assert refreshed["matches"][0]["component_ids"] != payload["matches"][0]["component_ids"]


def test_component_registry_identity_invalidates_a_reused_graph(tmp_path: Path) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "features/search/src").mkdir(parents=True)
    (repo / "features/search/module.component").write_text(
        "component = discovery\n",
        encoding="utf-8",
    )
    source_path = "features/search/src/query.engine"
    (repo / source_path).write_text("query engine\n", encoding="utf-8")
    provider_v1 = ComponentManifestProvider(
        id="example.module",
        matches_path=lambda path: path.name == "module.component",
        read_name=lambda text: text.partition("=")[2].strip(),
        revision=1,
    )
    provider_v2 = ComponentManifestProvider(
        id="example.module",
        matches_path=lambda path: path.name == "module.component",
        read_name=lambda text: text.partition("=")[2].strip(),
        revision=2,
    )
    target = require_repo_target(tmp_path, repo_id="main")

    first, first_problems, _meta = materialize_graph(
        tmp_path,
        target=target,
        rebuild=True,
        component_manifest_registry=ComponentManifestRegistry((provider_v1,)),
    )
    assert first is not None
    assert not [problem for problem in first_problems if problem.severity == "error"]

    second, second_problems, second_meta = materialize_graph(
        tmp_path,
        target=target,
        component_manifest_registry=ComponentManifestRegistry((provider_v2,)),
    )
    assert second is not None
    assert not [problem for problem in second_problems if problem.severity == "error"]
    assert second_meta["materialization"]["status"] != "reused"
