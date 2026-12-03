from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import unquote

import pytest

from tests.repoctl.graph.test_graph_build import _materialize
from tools.repoctl.cli import main
from tests.repoctl.repository.test_repositories import init_repo
from tests.repoctl.workspace.test_check import write_workspace

def test_graph_resolves_structured_file_relations_from_explicit_syntax(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)

    (repo / "scripts").mkdir()
    (repo / "scripts/start.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (repo / "scripts/common.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (repo / "scripts/deploy.sh").write_text("#!/bin/sh\nsource ./scripts/common.sh\n", encoding="utf-8")
    (repo / "package.json").write_text('{"name":"structured-fixture"}\n', encoding="utf-8")
    (repo / ".env").write_text("APP_ENV=test\n", encoding="utf-8")
    (repo / "Dockerfile").write_text(
        "FROM alpine:3.21\nCOPY package.json /app/package.json\nCOPY scripts/start.sh /app/start.sh\n",
        encoding="utf-8",
    )
    (repo / "compose.yml").write_text(
        "services:\n  api:\n    build:\n      context: .\n      dockerfile: Dockerfile\n    env_file:\n      - .env\n",
        encoding="utf-8",
    )
    action = repo / ".github/actions/setup/action.yml"
    action.parent.mkdir(parents=True)
    action.write_text("name: setup\nruns:\n  using: composite\n  steps: []\n", encoding="utf-8")
    workflow = repo / ".github/workflows/release.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text(
        "jobs:\n  release:\n    runs-on: ubuntu-latest\n    steps:\n"
        "      - uses: ./.github/actions/setup\n"
        "      - run: |\n          docker build -f Dockerfile .\n          scripts/deploy.sh\n",
        encoding="utf-8",
    )

    migrations = repo / "supabase/migrations"
    migrations.mkdir(parents=True)
    initial = migrations / "20240101000000_initial.sql"
    initial.write_text(
        "CREATE TABLE public.jobs (id bigint primary key);\n"
        "CREATE FUNCTION public.claim_job() RETURNS void LANGUAGE sql AS $$ SELECT 1; $$;\n",
        encoding="utf-8",
    )
    upgrade = migrations / "20240201000000_claim_job.sql"
    upgrade.write_text(
        "ALTER TABLE public.jobs ADD COLUMN status text;\n"
        "CREATE OR REPLACE FUNCTION public.claim_job() RETURNS void LANGUAGE sql AS $$\n"
        "  INSERT INTO public.jobs (id) VALUES (1);\n"
        "$$;\n",
        encoding="utf-8",
    )
    (repo / "supabase/seed.sql").write_text("INSERT INTO public.jobs (id) VALUES (2);\n", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src/jobs.ts").write_text(
        "import { createClient } from '@supabase/supabase-js';\n"
        "const client = createClient(url, key);\n"
        "const credential = /(?:api[_-]?key|secret)\\s*[:=]\\s*[\\\"']?[^\\s\\\"'`]{8,}/i;\n"
        "if (url) /[\\\"'`]/.test(String(url));\n"
        "const label = `${JSON.stringify(`claim-${String(url)}`)}`;\n"
        "export const claim = () => client.rpc('claim_job');\n",
        encoding="utf-8",
    )
    _materialize(tmp_path)
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    expected_pairs = {
        ("Dockerfile", "package.json"),
        ("Dockerfile", "scripts/start.sh"),
        ("compose.yml", "Dockerfile"),
        ("compose.yml", ".env"),
        (".github/workflows/release.yml", ".github/actions/setup/action.yml"),
        (".github/workflows/release.yml", "Dockerfile"),
        (".github/workflows/release.yml", "scripts/deploy.sh"),
        ("scripts/deploy.sh", "scripts/common.sh"),
        ("supabase/migrations/20240201000000_claim_job.sql", "supabase/migrations/20240101000000_initial.sql"),
        ("supabase/seed.sql", "supabase/migrations/20240101000000_initial.sql"),
        ("src/jobs.ts", "supabase/migrations/20240201000000_claim_job.sql"),
    }
    all_edges = {
        (
                unquote(edge["from"].removeprefix("repo:main:file:")),
                unquote(edge["to"].removeprefix("repo:main:file:")),
            ): edge
        for edge in json.loads((tmp_path / ".repoctl-state/graph/main/snapshot.json").read_text(encoding="utf-8"))["edges"]
        if edge["kind"] == "USES_FILE"
    }
    assert expected_pairs <= set(all_edges)
    assert all(edge["source"] == "structured_file_relations" for edge in all_edges.values())
    assert all(edge["facts"]["evidence_type"] == "structured_file_relation" for edge in all_edges.values())
    assert {
        item["relation"]
        for edge in all_edges.values()
        for item in edge["facts"]["relations"]
    } >= {
        "docker_copy_source",
        "compose_dockerfile",
        "compose_env_file",
        "workflow_local_action",
        "workflow_run_file",
        "shell_source_file",
        "sql_schema_dependency",
        "sql_seed_dependency",
        "sql_rpc_dependency",
    }
    assert main(["graph", "query", "--file", "supabase/seed.sql", "--json"]) == 0
    compact = json.loads(capsys.readouterr().out)["data"]["result"]
    path = next(item for item in compact["paths"] if item["edge"] == "USES_FILE")
    assert path["source"]["assertion"] == "resolved"
    assert path["source"]["provider"] == "structured_file_relations"
    assert path["source"]["facts"]["evidence_type"] == "structured_file_relation"
    assert path["to"]["path"] == "supabase/migrations/20240101000000_initial.sql"


def test_structured_rpc_analysis_skips_sources_without_supported_client_imports(tmp_path: Path) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)

    (repo / "src").mkdir()
    (repo / "src/App.tsx").write_text(
        "export function App() { return <span>ready</span>; }\n",
        encoding="utf-8",
    )
    (repo / "scripts").mkdir()
    (repo / "scripts/watcher-fanout-benchmark.mjs").write_text(
        "const summary = `${Math.round(bytes / 1024 / 1024)} MiB`;\n",
        encoding="utf-8",
    )

    _materialize(tmp_path)
    snapshot = json.loads((tmp_path / ".repoctl-state/graph/main/snapshot.json").read_text(encoding="utf-8"))
    coverage = snapshot["completeness"]["provider_coverage"]["structured_relations"]

    assert coverage["status"] == "complete"
    assert coverage["analyzed_paths"] == ["scripts/watcher-fanout-benchmark.mjs", "src/App.tsx"]
    assert coverage["failed_paths"] == []


def test_graph_structured_relations_fail_closed_when_ownership_is_ambiguous_or_dynamic(tmp_path: Path) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)

    (repo / "common.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (repo / "scripts").mkdir()
    (repo / "scripts/common.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (repo / "scripts/run.sh").write_text("source common.sh\nsource \"$SCRIPT\"\n", encoding="utf-8")
    (repo / "Dockerfile").write_text("COPY $SOURCE /app/source\n", encoding="utf-8")
    (repo / "compose.yml").write_text(
        "services:\n  api:\n    build:\n      context: .\n      dockerfile: ${DOCKERFILE}\n",
        encoding="utf-8",
    )
    workflow = repo / ".github/workflows/release.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text(
        "jobs:\n  release:\n    steps:\n"
        "      - uses: ${{ github.action_path }}\n"
        "      - run: source \"$SCRIPT\"\n",
        encoding="utf-8",
    )

    migrations = repo / "supabase/migrations"
    migrations.mkdir(parents=True)
    (migrations / "20240101000000_public.sql").write_text(
        "CREATE TABLE public.jobs (id bigint);\n"
        "CREATE FUNCTION public.claim_job() RETURNS void LANGUAGE sql AS $$ SELECT 1; $$;\n",
        encoding="utf-8",
    )
    (migrations / "20240102000000_private.sql").write_text(
        "CREATE TABLE private.jobs (id bigint);\n"
        "CREATE FUNCTION private.claim_job() RETURNS void LANGUAGE sql AS $$ SELECT 1; $$;\n",
        encoding="utf-8",
    )
    (repo / "supabase/seed.sql").write_text("INSERT INTO jobs (id) VALUES (1);\n", encoding="utf-8")
    (repo / "client.ts").write_text(
        "const name = 'claim_job';\nclient.rpc(name);\nclient.rpc('claim_job');\n",
        encoding="utf-8",
    )

    _materialize(tmp_path)

    snapshot = json.loads((tmp_path / ".repoctl-state/graph/main/snapshot.json").read_text(encoding="utf-8"))
    assert not [edge for edge in snapshot["edges"] if edge["kind"] == "USES_FILE"]


def _structured_edge_rows(root: Path) -> list[tuple[str, str, set[str]]]:
    snapshot = json.loads((root / ".repoctl-state/graph/main/snapshot.json").read_text(encoding="utf-8"))
    return [
        (
            unquote(edge["from"].removeprefix("repo:main:file:")),
            unquote(edge["to"].removeprefix("repo:main:file:")),
            {item["relation"] for item in edge["facts"]["relations"]},
        )
        for edge in snapshot["edges"]
        if edge["kind"] == "USES_FILE"
    ]


def test_client_rpc_runtime_name_matches_sql_catalog_name_exactly(tmp_path: Path) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    migrations = repo / "supabase/migrations"
    migrations.mkdir(parents=True)
    (migrations / "20240101000000_lower.sql").write_text(
        "CREATE FUNCTION public.foo() RETURNS void LANGUAGE sql AS $$ SELECT 1; $$;\n",
        encoding="utf-8",
    )
    (migrations / "20240102000000_quoted.sql").write_text(
        'CREATE FUNCTION public."Foo"() RETURNS void LANGUAGE sql AS $$ SELECT 1; $$;\n',
        encoding="utf-8",
    )
    client = repo / "src/client.ts"
    client.parent.mkdir(parents=True)
    client.write_text(
        "import { createClient } from '@supabase/supabase-js';\n"
        "const client = createClient(url, key);\n"
        "client.rpc('Foo');\n",
        encoding="utf-8",
    )

    _materialize(tmp_path)

    rows = _structured_edge_rows(tmp_path)
    assert (
        "src/client.ts",
        "supabase/migrations/20240102000000_quoted.sql",
        {"sql_rpc_dependency"},
    ) in rows
    assert not [
        row
        for row in rows
        if row[0] == "src/client.ts" and row[1] == "supabase/migrations/20240101000000_lower.sql"
    ]


def test_structured_rpc_relations_require_proven_receiver_and_complete_literal(tmp_path: Path) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)

    (repo / "sql").mkdir()
    (repo / "sql/functions.sql").write_text(
        "CREATE FUNCTION public.claim_job() RETURNS void LANGUAGE sql AS $$ SELECT 1; $$;\n"
        "CREATE FUNCTION public.claim_() RETURNS void LANGUAGE sql AS $$ SELECT 1; $$;\n",
        encoding="utf-8",
    )
    (repo / "src").mkdir()
    (repo / "src/local.py").write_text(
        "class LocalBus:\n"
        "    def rpc(self, name):\n"
        "        pass\n\n"
        "LocalBus().rpc('claim_job')\n",
        encoding="utf-8",
    )
    (repo / "src/dynamic.ts").write_text("client.rpc('claim_' + suffix);\n", encoding="utf-8")
    (repo / "src/client.ts").write_text(
        "import { createClient } from '@supabase/supabase-js';\n"
        "const client = createClient(url, key);\n"
        "client.rpc('claim_job');\n",
        encoding="utf-8",
    )
    (repo / "src/shadow.py").write_text(
        "from supabase import create_client\n"
        "client = create_client('url', 'key')\n"
        "def claim(client):\n"
        "    client.rpc('claim_job')\n",
        encoding="utf-8",
    )
    (repo / "src/shadow.ts").write_text(
        "import { createClient } from '@supabase/supabase-js';\n"
        "const client = createClient(url, key);\n"
        "function claim(client: LocalBus) { client.rpc('claim_job'); }\n"
        "const claimAgain = (client: LocalBus) => client.rpc('claim_job');\n"
        "const nestedClaim = (client: LocalBus) => (() => client.rpc('claim_job'));\n",
        encoding="utf-8",
    )

    _materialize(tmp_path)
    rows = _structured_edge_rows(tmp_path)

    assert ("src/client.ts", "sql/functions.sql", {"sql_rpc_dependency"}) in rows
    assert not [
        row
        for row in rows
        if row[0] in {
            "src/local.py",
            "src/dynamic.ts",
            "src/shadow.py",
            "src/shadow.ts",
        }
    ]


def test_structured_sql_relations_preserve_identity_scope_and_unique_ownership(tmp_path: Path) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    sql = repo / "sql"
    sql.mkdir()

    (sql / "a.sql").write_text(
        "CREATE FUNCTION public.claim_job(integer) RETURNS void LANGUAGE sql AS $$ SELECT 1; $$;\n"
        "CREATE TABLE public.\"Jobs\" (id integer);\n"
        "CREATE TABLE public.jobs (id integer);\n",
        encoding="utf-8",
    )
    (sql / "b.sql").write_text(
        "CREATE FUNCTION public.claim_job(text) RETURNS void LANGUAGE sql AS $$ SELECT 1; $$;\n"
        "INSERT INTO public.jobs (id) VALUES (1);\n",
        encoding="utf-8",
    )
    (sql / "cte.sql").write_text(
        "WITH jobs AS (SELECT 1 AS id) SELECT * FROM jobs;\n",
        encoding="utf-8",
    )
    (repo / "client.ts").write_text(
        "import { createClient } from '@supabase/supabase-js';\n"
        "const client = createClient(url, key);\n"
        "client.rpc('claim_job');\n",
        encoding="utf-8",
    )

    _materialize(tmp_path)
    rows = _structured_edge_rows(tmp_path)

    assert ("sql/b.sql", "sql/a.sql", {"sql_schema_dependency"}) in rows
    assert not [row for row in rows if row[0] in {"client.ts", "sql/cte.sql"}]


def test_sql_parse_failure_does_not_make_ambiguous_ownership_unique(tmp_path: Path) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    definition = "CREATE TABLE public.jobs (id integer);\n"
    qualified_reference = "INSERT INTO public.jobs (id) VALUES (1);\n"
    (repo / "a.sql").write_text(definition, encoding="utf-8")
    (repo / "aa.sql").write_text(qualified_reference, encoding="utf-8")
    (repo / "ab.sql").write_text("INSERT INTO jobs (id) VALUES (1);\n", encoding="utf-8")
    duplicate = repo / "b.sql"
    duplicate.write_text(definition, encoding="utf-8")
    (repo / "c.sql").write_text(qualified_reference, encoding="utf-8")
    (repo / "common.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (repo / "run.sh").write_text("source ./common.sh\n", encoding="utf-8")

    _materialize(tmp_path)
    rows = _structured_edge_rows(tmp_path)
    assert ("aa.sql", "a.sql", {"sql_schema_dependency"}) in rows
    assert ("ab.sql", "a.sql", {"sql_schema_dependency"}) in rows
    assert not [row for row in rows if row[0] == "c.sql"]

    duplicate.write_text(definition + "SELECT 'unterminated\n", encoding="utf-8")
    _materialize(tmp_path)
    rows = _structured_edge_rows(tmp_path)

    assert not [row for row in rows if row[0] in {"ab.sql", "c.sql"}]
    assert ("aa.sql", "a.sql", {"sql_schema_dependency"}) in rows
    assert ("run.sh", "common.sh", {"shell_source_file"}) in rows
    snapshot = json.loads((tmp_path / ".repoctl-state/graph/main/snapshot.json").read_text(encoding="utf-8"))
    coverage = snapshot["completeness"]["provider_coverage"]["structured_relations"]
    assert coverage["status"] == "partial"
    assert coverage["failed_paths"] == ["b.sql"]
    assert {"a.sql", "aa.sql", "ab.sql", "c.sql", "common.sh", "run.sh"} <= set(coverage["analyzed_paths"])


@pytest.mark.parametrize(
    ("changes", "expected_owner"),
    [
        (
            {"sql/002.sql": "DROP FUNCTION public.reconcile(integer);\n"},
            None,
        ),
        (
            {"sql/001.sql": "CREATE PROCEDURE public.reconcile(id integer) LANGUAGE sql AS $$ SELECT id; $$;\n"},
            None,
        ),
        (
            {"sql/002.sql": "CREATE OR REPLACE FUNCTION public.reconcile(id integer) RETURNS integer LANGUAGE sql AS $$ SELECT id + 1; $$;\n"},
            "sql/002.sql",
        ),
        (
            {"sql/002.sql": "DROP FUNCTION public.reconcile(integer);\nCREATE FUNCTION public.reconcile(id integer) RETURNS integer LANGUAGE sql AS $$ SELECT id + 1; $$;\n"},
            "sql/002.sql",
        ),
        (
            {"sql/002.sql": (
                "CREATE FUNCTION public.reconcile(id integer) RETURNS integer LANGUAGE sql AS $$ SELECT id; $$;\n"
                "CREATE OR REPLACE FUNCTION public.reconcile(id integer) RETURNS integer LANGUAGE sql AS $$ SELECT id + 1; $$;\n"
            )},
            None,
        ),
        (
            {"sql/002.sql": "DROP FUNCTION IF EXISTS public.reconcile(int4);\n"},
            None,
        ),
        (
            {"sql/002.sql": "CREATE FUNCTION audit.reconcile(id integer) RETURNS integer LANGUAGE sql AS $$ SELECT id; $$;\nDROP FUNCTION reconcile(integer);\n"},
            None,
        ),
        (
            {"sql/002.sql": "CREATE PROCEDURE audit.reconcile(id integer) LANGUAGE sql AS $$ SELECT id; $$;\nDROP PROCEDURE audit.reconcile(integer);\n"},
            "sql/001.sql",
        ),
        (
            {"sql/002.sql": "CREATE FUNCTION audit.reconcile(id integer) RETURNS integer LANGUAGE sql AS $$ SELECT id; $$;\nDROP FUNCTION audit.reconcile(integer);\n"},
            "sql/001.sql",
        ),
    ],
    ids=[
        "drop", "procedure", "replace", "drop_recreate", "duplicate_then_replace",
        "unmatched_drop", "ambiguous_identity", "procedure_does_not_shadow", "dropped_schema_does_not_shadow",
    ],
)
def test_client_rpc_query_uses_active_sql_functions_after_update_and_reuse(
    tmp_path: Path, monkeypatch, capsys, changes: dict[str, str], expected_owner: str | None,
) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "sql").mkdir()
    (repo / "sql/001.sql").write_text(
        "CREATE FUNCTION public.reconcile(id integer) RETURNS integer LANGUAGE sql AS $$ SELECT id; $$;\n",
        encoding="utf-8",
    )
    (repo / "client.py").write_text(
        "from supabase import create_client\n"
        "client = create_client('url', 'key')\n"
        "client.rpc('reconcile', {'id': 1})\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    def command(*args: str) -> dict:
        assert main([*args, "--json"]) == 0
        return json.loads(capsys.readouterr().out)["data"]

    def assert_rpc_owner(expected: str | None) -> None:
        data = command("graph", "query", "--file", "client.py")
        assert data["freshness"]["status"] == "current"
        coverage = data["completeness"]["provider_coverage"]["structured_relations"]
        assert coverage["status"] == "complete"
        assert coverage["failed_paths"] == []
        rpc_paths = [
            path
            for path in data["result"]["paths"]
            if path["edge"] == "USES_FILE"
            and any(
                relation["relation"] == "sql_rpc_dependency"
                for relation in path["source"]["facts"]["relations"]
            )
        ]
        assert [path["to"]["path"] for path in rpc_paths] == ([expected] if expected else [])
        assert all(path["source"]["assertion"] == "resolved" for path in rpc_paths)

    command("graph", "build")
    assert_rpc_owner("sql/001.sql")
    for path, source in changes.items():
        (repo / path).write_text(source, encoding="utf-8")
    assert command("graph", "build")["materialization"]["status"] == "updated"
    assert_rpc_owner(expected_owner)
    assert command("graph", "build")["materialization"]["status"] == "reused"
    assert_rpc_owner(expected_owner)


def test_structured_yaml_relations_require_schema_locations_and_working_directory(tmp_path: Path) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / ".env").write_text("A=1\n", encoding="utf-8")
    (repo / "compose.yml").write_text(
        "services:\n"
        "  api:\n"
        "    environment:\n"
        "      env_file: .env\n",
        encoding="utf-8",
    )
    (repo / "deploy.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (repo / "scripts").mkdir()
    (repo / "scripts/deploy.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    workflow = repo / ".github/workflows/release.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text(
        "env:\n"
        "  run: ./deploy.sh\n"
        "defaults:\n"
        "  run:\n"
        "    working-directory: scripts\n"
        "jobs:\n"
        "  release:\n"
        "    steps:\n"
        "      - run: ./deploy.sh\n",
        encoding="utf-8",
    )

    _materialize(tmp_path)
    rows = _structured_edge_rows(tmp_path)

    assert (".github/workflows/release.yml", "scripts/deploy.sh", {"workflow_run_file"}) in rows
    assert not [row for row in rows if row[0] == "compose.yml"]
    assert (".github/workflows/release.yml", "deploy.sh", {"workflow_run_file"}) not in rows


def test_workflow_docker_build_resolves_from_working_directory(tmp_path: Path) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "app/docker").mkdir(parents=True)
    (repo / "app/config.json").write_text("{}\n", encoding="utf-8")
    for path in ("app/Dockerfile", "app/docker/Dockerfile.prod"):
        (repo / path).write_text("COPY config.json /app/config.json\n", encoding="utf-8")
    workflow = repo / ".github/workflows/build.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text(
        "jobs:\n  build:\n    steps:\n"
        "      - working-directory: app\n        run: docker build .\n"
        "      - working-directory: app\n        run: docker build -f docker/Dockerfile.prod .\n",
        encoding="utf-8",
    )

    _materialize(tmp_path)
    rows = _structured_edge_rows(tmp_path)

    for dockerfile in ("app/Dockerfile", "app/docker/Dockerfile.prod"):
        assert (".github/workflows/build.yml", dockerfile, {"workflow_run_file"}) in rows
        assert (dockerfile, "app/config.json", {"docker_copy_source"}) in rows


def test_structured_docker_and_shell_relations_use_typed_file_resolution(tmp_path: Path) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "package.json").write_text("{}\n", encoding="utf-8")
    docker = repo / "docker"
    docker.mkdir()
    (docker / "package.json").write_text("{}\n", encoding="utf-8")
    (docker / "Dockerfile").write_text("COPY package.json /app/package.json\n", encoding="utf-8")
    (repo / "scripts").mkdir()
    (repo / "scripts/tool.py").write_text("print('not a script operand')\n", encoding="utf-8")
    (repo / "a.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (repo / "b.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (repo / "run.sh").write_text(
        "python -c scripts/tool.py\n"
        "source a.sh;./b.sh\n",
        encoding="utf-8",
    )

    _materialize(tmp_path)
    rows = _structured_edge_rows(tmp_path)

    assert ("run.sh", "a.sh", {"shell_source_file"}) in rows
    assert ("run.sh", "b.sh", {"shell_run_file"}) in rows
    assert not [row for row in rows if row[0] == "docker/Dockerfile"]
    assert not [row for row in rows if row[:2] == ("run.sh", "scripts/tool.py")]


def test_structured_parse_failures_are_reported_as_failed_coverage(tmp_path: Path) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "bad.py").write_text("client.rpc(\n", encoding="utf-8")
    (repo / "bad.sh").write_text('source "unterminated\n', encoding="utf-8")

    _materialize(tmp_path)
    snapshot = json.loads((tmp_path / ".repoctl-state/graph/main/snapshot.json").read_text(encoding="utf-8"))
    coverage = snapshot["completeness"]["provider_coverage"]["structured_relations"]

    assert coverage["analyzed_paths"] == []
    assert coverage["failed_paths"] == ["bad.py", "bad.sh"]


def _rpc_cli_fixture(tmp_path: Path, monkeypatch, capsys):
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / "sql").mkdir()
    (repo / "client.py").write_text(
        "from supabase import create_client\n"
        "client = create_client('url', 'key')\n"
        "client.rpc('reconcile', {'id': 1})\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    def command(*args: str) -> dict:
        assert main([*args, "--json"]) == 0
        return json.loads(capsys.readouterr().out)["data"]

    return repo, command


def _rpc_cli_paths(data: dict) -> list[dict]:
    assert data["freshness"]["status"] == "current"
    coverage = data["completeness"]["provider_coverage"]["structured_relations"]
    assert coverage["status"] == "complete"
    assert coverage["failed_paths"] == []
    return [
        path for path in data["result"]["paths"]
        if path["edge"] == "USES_FILE"
        and any(item["relation"] == "sql_rpc_dependency" for item in path["source"]["facts"]["relations"])
    ]


@pytest.mark.parametrize(
    "prefix, suffix",
    [
        ("DROP FUNCTION IF EXISTS public.reconcile(integer);\n", ""),
        ("DROP FUNCTION IF EXISTS public.reconcile(pg_catalog.int4);\n", ""),
        ("", "DROP FUNCTION IF EXISTS public.reconcile(text);\n"),
        ("", "DROP FUNCTION IF EXISTS public.reconcile(text), public.reconcile(bigint);\n"),
    ],
    ids=["initial_drop", "initial_alias_drop", "missing_overload", "missing_overloads"],
)
def test_client_rpc_guarded_drop_keeps_active_function(
    tmp_path: Path, monkeypatch, capsys, prefix: str, suffix: str,
) -> None:
    repo, command = _rpc_cli_fixture(tmp_path, monkeypatch, capsys)
    (repo / "sql/001.sql").write_text(
        prefix
        + "CREATE FUNCTION public.reconcile(id integer) RETURNS integer LANGUAGE sql AS $$ SELECT id; $$;\n"
        + suffix,
        encoding="utf-8",
    )
    command("graph", "build")
    paths = _rpc_cli_paths(command("graph", "query", "--file", "client.py"))
    assert [path["to"]["path"] for path in paths] == ["sql/001.sql"]
    assert paths[0]["source"]["assertion"] == "resolved"
    assert command("graph", "build")["materialization"]["status"] == "reused"
    assert [path["to"]["path"] for path in _rpc_cli_paths(command("graph", "query", "--file", "client.py"))] == ["sql/001.sql"]


@pytest.mark.parametrize("body_form", ["dollar", "single_quote", "atomic"])
def test_client_rpc_function_bodies_preserve_references_without_applying_ddl(
    tmp_path: Path, monkeypatch, capsys, body_form: str,
) -> None:
    repo, command = _rpc_cli_fixture(tmp_path, monkeypatch, capsys)
    (repo / "client.py").write_text(
        (repo / "client.py").read_text(encoding="utf-8") + "client.rpc('ghost', {'id': 1})\n",
        encoding="utf-8",
    )
    (repo / "sql/001.sql").write_text(
        "CREATE TABLE public.jobs (id integer);\n"
        "CREATE FUNCTION public.reconcile(id integer) RETURNS integer LANGUAGE sql AS $$ SELECT id; $$;\n",
        encoding="utf-8",
    )
    statements = (
        "  INSERT INTO public.jobs (id) VALUES (1);\n"
        "  DROP FUNCTION public.reconcile(integer);\n"
    )
    if body_form == "dollar":
        cleanup = "CREATE FUNCTION public.cleanup() RETURNS void LANGUAGE plpgsql AS $$\nBEGIN\n" + statements + "END;\n$$;\n"
    elif body_form == "single_quote":
        cleanup = "CREATE FUNCTION public.cleanup() RETURNS void LANGUAGE plpgsql AS '\nBEGIN\n" + statements + "END;\n';\n"
    else:
        cleanup = "CREATE FUNCTION public.cleanup() RETURNS void LANGUAGE sql BEGIN ATOMIC\n" + statements + "END;\n"
    (repo / "sql/002.sql").write_text(cleanup, encoding="utf-8")
    (repo / "sql/003.sql").write_text(
        "CREATE FUNCTION public.install() RETURNS void LANGUAGE plpgsql AS $outer$\n"
        "BEGIN\n"
        "  CREATE FUNCTION public.ghost(id integer) RETURNS integer LANGUAGE sql AS $inner$ SELECT id; $inner$;\n"
        "END;\n$outer$;\n"
        "SELECT $data$ CREATE FUNCTION public.ghost(id integer) RETURNS integer LANGUAGE sql AS $$ SELECT id; $$; $data$;\n",
        encoding="utf-8",
    )

    command("graph", "build")
    rpc_paths = _rpc_cli_paths(command("graph", "query", "--file", "client.py"))
    assert [path["to"]["path"] for path in rpc_paths] == ["sql/001.sql"]
    assert {item["reference"] for path in rpc_paths for item in path["source"]["facts"]["relations"]} == {"reconcile"}

    dependencies = command("graph", "query", "--file", "sql/002.sql")
    body_relations = [
        relation for path in dependencies["result"]["paths"]
        if path["edge"] == "USES_FILE" and path["to"]["path"] == "sql/001.sql"
        for relation in path["source"]["facts"]["relations"]
        if relation["relation"] == "sql_schema_dependency" and relation["reference"] == "public.jobs"
    ]
    assert body_relations
    assert {relation["line"] for relation in body_relations} == {
        next(index for index, line in enumerate(cleanup.split("\n"), 1) if "INSERT INTO" in line)
    }
    assert command("graph", "build")["materialization"]["status"] == "reused"
    assert [path["to"]["path"] for path in _rpc_cli_paths(command("graph", "query", "--file", "client.py"))] == ["sql/001.sql"]


@pytest.mark.parametrize(
    "created_parameter, changed_type, operation, expected_owner",
    [
        ("id integer", "int4", "drop", None),
        ("id integer", 'pg_catalog."int4"', "drop", None),
        ('id "int4"', "integer", "drop", None),
        ("id boolean", "bool", "drop", None),
        ("id numeric(12, 2)", "decimal", "drop", None),
        ("id character(8)", "bpchar", "drop", None),
        ("id character varying(8)", "varchar", "drop", None),
        ("id bit varying(8)", "varbit", "drop", None),
        ("id float(24)", "real", "drop", None),
        ("id float(53)", "double precision", "drop", None),
        ("id time(4) with time zone", "timetz", "drop", None),
        ("id timestamp(4) without time zone", "timestamp", "drop", None),
        ("id integer[2][3]", "int4 ARRAY", "drop", None),
        ("id integer[]", "pg_catalog._int4", "drop", None),
        ('"integer" integer DEFAULT 0', "pg_catalog.int4", "drop", None),
        ("id integer", "pg_catalog.int4", "replace", "sql/002.sql"),
        ("id varchar(10)", "character varying", "replace", "sql/002.sql"),
        ('id "integer"', "integer", "drop", "sql/001.sql"),
        ('id "INT4"', "integer", "drop", "sql/001.sql"),
        ("id public.int4", "pg_catalog.int4", "drop", "sql/001.sql"),
        ('id "char"', "char", "drop", "sql/001.sql"),
        ('id public."Thing"', "public.thing", "drop", "sql/001.sql"),
        ('id public."thing"', "public.thing", "drop", None),
        ("id integer[]", "integer", "drop", "sql/001.sql"),
        ("id thing", "public.thing", "drop", None),
    ],
    ids=[
        "integer_alias", "qualified_quoted_catalog", "quoted_catalog_name", "boolean_alias",
        "numeric_typmod", "character_typmod", "varchar_typmod", "bit_varying",
        "float4_precision", "float8_precision", "time_zone", "timestamp_precision",
        "array_dimensions", "catalog_array_name", "quoted_parameter_name",
        "replace_alias", "replace_typmod", "quoted_sql_alias_is_user_type",
        "quoted_uppercase_is_user_type", "qualified_user_type", "quoted_char_is_internal_type",
        "quoted_case_distinct", "quoted_lowercase_equal", "array_scalar_distinct",
        "user_type_search_path_uncertain",
    ],
)
def test_client_rpc_type_identity_handles_aliases_and_quoted_names(
    tmp_path: Path, monkeypatch, capsys, created_parameter: str, changed_type: str,
    operation: str, expected_owner: str | None,
) -> None:
    repo, command = _rpc_cli_fixture(tmp_path, monkeypatch, capsys)
    (repo / "sql/001.sql").write_text(
        "SET search_path = public;\n"
        'CREATE TYPE public."integer" AS ENUM (\'value\');\n'
        'CREATE TYPE public."INT4" AS ENUM (\'value\');\n'
        "CREATE TYPE public.int4 AS ENUM ('value');\n"
        'CREATE TYPE public."Thing" AS ENUM (\'value\');\n'
        "CREATE TYPE public.thing AS ENUM ('value');\n"
        f"CREATE FUNCTION public.reconcile({created_parameter}) RETURNS void LANGUAGE sql AS $$ SELECT 1; $$;\n",
        encoding="utf-8",
    )
    command("graph", "build")
    assert [path["to"]["path"] for path in _rpc_cli_paths(command("graph", "query", "--file", "client.py"))] == ["sql/001.sql"]

    if operation == "replace":
        change = f"CREATE OR REPLACE FUNCTION public.reconcile(id {changed_type}) RETURNS void LANGUAGE sql AS $$ SELECT 2; $$;\n"
    else:
        change = f"DROP FUNCTION IF EXISTS public.reconcile({changed_type});\n"
    (repo / "sql/002.sql").write_text(change, encoding="utf-8")
    assert command("graph", "build")["materialization"]["status"] == "updated"
    expected = [expected_owner] if expected_owner else []
    assert [path["to"]["path"] for path in _rpc_cli_paths(command("graph", "query", "--file", "client.py"))] == expected
    assert command("graph", "build")["materialization"]["status"] == "reused"
    assert [path["to"]["path"] for path in _rpc_cli_paths(command("graph", "query", "--file", "client.py"))] == expected


@pytest.mark.parametrize(
    "setting, replacement_type, expected_owner",
    [
        ("SET search_path = custom, pg_catalog;", "int4", None),
        ("SET search_path = custom, pg_catalog;", '"int4"', None),
        ("SET search_path = custom, pg_catalog;", "integer", "sql/003.sql"),
        ("SET search_path = custom, pg_catalog;", 'pg_catalog."int4"', "sql/003.sql"),
        ("SET search_path = custom;", "int4", "sql/003.sql"),
        ("SET search_path = pg_catalog, custom;", "int4", "sql/003.sql"),
        ("SET search_path TO 'custom, pg_catalog';", "int4", None),
        ("SET LOCAL search_path = public;", "int4", "sql/003.sql"),
        ("BEGIN; SET LOCAL search_path = custom, pg_catalog;", "int4", None),
        ("BEGIN; SET LOCAL search_path = custom, pg_catalog; COMMIT;", "int4", "sql/003.sql"),
    ],
    ids=[
        "shadowed_catalog_name", "shadowed_quoted_catalog_name", "sql_alias_is_fixed",
        "qualified_catalog_is_fixed", "implicit_catalog_first", "explicit_catalog_first",
        "string_search_path", "local_catalog_first", "local_catalog_shadowed", "local_commit_restores",
    ],
)
def test_client_rpc_catalog_name_resolution_respects_observed_search_path(
    tmp_path: Path, monkeypatch, capsys, setting: str, replacement_type: str,
    expected_owner: str | None,
) -> None:
    repo, command = _rpc_cli_fixture(tmp_path, monkeypatch, capsys)
    (repo / "sql/001.sql").write_text(
        "SET search_path = public;\n"
        "CREATE SCHEMA custom;\n"
        "CREATE TYPE custom.int4 AS ENUM ('value');\n"
        "CREATE FUNCTION public.reconcile(id integer) RETURNS void LANGUAGE sql AS $$ SELECT 1; $$;\n",
        encoding="utf-8",
    )
    command("graph", "build")
    assert [path["to"]["path"] for path in _rpc_cli_paths(command("graph", "query", "--file", "client.py"))] == ["sql/001.sql"]

    (repo / "sql/002.sql").write_text(setting + "\n", encoding="utf-8")
    (repo / "sql/003.sql").write_text(
        f"CREATE OR REPLACE FUNCTION public.reconcile(id {replacement_type}) RETURNS void LANGUAGE sql AS $$ SELECT 2; $$;\n",
        encoding="utf-8",
    )
    assert command("graph", "build")["materialization"]["status"] == "updated"
    expected = [expected_owner] if expected_owner else []
    assert [path["to"]["path"] for path in _rpc_cli_paths(command("graph", "query", "--file", "client.py"))] == expected
    assert command("graph", "build")["materialization"]["status"] == "reused"
    assert [path["to"]["path"] for path in _rpc_cli_paths(command("graph", "query", "--file", "client.py"))] == expected


@pytest.mark.parametrize(
    "sources, calls, expected",
    [
        (
            {"001.sql": "BEGIN; CREATE FUNCTION public.reconcile(id integer) RETURNS integer LANGUAGE sql AS $$ SELECT id; $$; ROLLBACK;"},
            ("reconcile",), (),
        ),
        (
            {"001.sql": "CREATE FUNCTION public.reconcile(id integer) RETURNS integer LANGUAGE sql AS $$ SELECT id; $$;",
             "002.sql": "BEGIN; DROP FUNCTION public.reconcile(integer); ROLLBACK;"},
            ("reconcile",), (("sql/001.sql", "reconcile"),),
        ),
        (
            {"001.sql": "CREATE FUNCTION public.reconcile(id integer) RETURNS integer LANGUAGE sql AS $$ SELECT id; $$;",
             "002.sql": "BEGIN; SAVEPOINT keep; DROP FUNCTION public.reconcile(integer); ROLLBACK TO SAVEPOINT keep; COMMIT;"},
            ("reconcile",), (("sql/001.sql", "reconcile"),),
        ),
        (
            {"001.sql": "CREATE FUNCTION public.reconcile(id integer) RETURNS integer LANGUAGE sql AS $$ SELECT id; $$;",
             "002.sql": "BEGIN; SAVEPOINT keep; DROP FUNCTION public.reconcile(integer); RELEASE SAVEPOINT keep; COMMIT;"},
            ("reconcile",), (),
        ),
        (
            {"001.sql": 'SET search_path = public; CREATE FUNCTION reconcile(id integer) RETURNS integer LANGUAGE sql AS $$ SELECT id; $$;',
             "002.sql": "CREATE SCHEMA audit; DROP FUNCTION IF EXISTS audit.reconcile(integer);"},
            ("reconcile",), (("sql/001.sql", "reconcile"),),
        ),
        (
            {"001.sql": "CREATE FUNCTION public.reconcile(id integer) RETURNS integer LANGUAGE sql AS $$ SELECT id; $$;",
             "002.sql": "ALTER FUNCTION public.reconcile(integer) RENAME TO retired_reconcile;"},
            ("reconcile", "retired_reconcile"), (("sql/001.sql", "retired_reconcile"),),
        ),
        (
            {"001.sql": "CREATE FUNCTION public.reconcile(id integer) RETURNS integer LANGUAGE sql AS $$ SELECT id; $$;",
             "002.sql": "CREATE SCHEMA audit; ALTER FUNCTION public.reconcile(integer) SET SCHEMA audit; DROP FUNCTION IF EXISTS public.reconcile(integer);"},
            ("reconcile",), (("sql/001.sql", "reconcile"),),
        ),
        (
            {"001.sql": "CREATE SCHEMA audit; CREATE FUNCTION audit.reconcile(id integer) RETURNS integer LANGUAGE sql AS $$ SELECT id; $$;",
             "002.sql": "ALTER SCHEMA audit RENAME TO archived; DROP FUNCTION IF EXISTS audit.reconcile(integer);"},
            ("reconcile",), (("sql/001.sql", "reconcile"),),
        ),
        (
            {"001.sql": "CREATE SCHEMA audit; CREATE FUNCTION audit.reconcile(id integer) RETURNS integer LANGUAGE sql AS $$ SELECT id; $$;",
             "002.sql": "DROP SCHEMA audit CASCADE;"},
            ("reconcile",), (),
        ),
        (
            {"001.sql": 'SET search_path = public; CREATE FUNCTION public.reconcile(id integer) RETURNS integer LANGUAGE sql AS $$ SELECT id; $$;',
             "002.sql": "BEGIN; CREATE SCHEMA custom; CREATE TYPE custom.int4 AS ENUM ('value'); SET search_path = custom, pg_catalog; CREATE FUNCTION public.reconcile(id int4) RETURNS integer LANGUAGE sql AS $$ SELECT 1; $$; ROLLBACK;",
             "003.sql": "CREATE OR REPLACE FUNCTION public.reconcile(id int4) RETURNS integer LANGUAGE sql AS $$ SELECT id; $$;"},
            ("reconcile",), (("sql/003.sql", "reconcile"),),
        ),
        (
            {"001.sql": 'SET search_path = public; CREATE FUNCTION public.reconcile(id integer) RETURNS integer LANGUAGE sql AS $$ SELECT id; $$;',
             "002.sql": "BEGIN; SAVEPOINT keep; CREATE SCHEMA custom; CREATE TYPE custom.int4 AS ENUM ('value'); SET search_path = custom, pg_catalog; CREATE FUNCTION public.reconcile(id int4) RETURNS integer LANGUAGE sql AS $$ SELECT 1; $$; ROLLBACK TO keep; COMMIT;",
             "003.sql": "CREATE OR REPLACE FUNCTION public.reconcile(id int4) RETURNS integer LANGUAGE sql AS $$ SELECT id; $$;"},
            ("reconcile",), (("sql/003.sql", "reconcile"),),
        ),
        (
            {"001.sql": "CREATE FUNCTION public.reconcile(id integer) RETURNS integer LANGUAGE sql AS $$ SELECT id; $$;",
             "002.sql": "DO $$ BEGIN EXECUTE 'DROP FUNCTION public.reconcile(integer)'; END $$;"},
            ("reconcile",), (),
        ),

        (
            {"001.sql": 'SET search_path = public; CREATE FUNCTION pg_catalog.reconcile(id integer) RETURNS integer LANGUAGE sql AS $$ SELECT id; $$;',
             "002.sql": "DROP FUNCTION reconcile(integer);",
             "003.sql": "CREATE FUNCTION pg_catalog.reconcile(id integer) RETURNS integer LANGUAGE sql AS $$ SELECT id + 1; $$;"},
            ("reconcile",), (("sql/003.sql", "reconcile"),),
        ),
        (
            {"001.sql": "SET search_path = public; CREATE TYPE public.item AS ENUM ('value'); CREATE FUNCTION public.reconcile(id public.item) RETURNS integer LANGUAGE sql AS $$ SELECT 1; $$;",
             "002.sql": "CREATE OR REPLACE FUNCTION public.reconcile(id item) RETURNS integer LANGUAGE sql AS $$ SELECT 2; $$;"},
            ("reconcile",), (("sql/002.sql", "reconcile"),),
        ),
        (
            {"001.sql": 'SET search_path = public; CREATE SCHEMA custom; CREATE FUNCTION public.reconcile(id opaque) RETURNS integer LANGUAGE sql AS $$ SELECT 1; $$;',
             "002.sql": "SET search_path = custom; CREATE OR REPLACE FUNCTION public.reconcile(id opaque) RETURNS integer LANGUAGE sql AS $$ SELECT 2; $$;"},
            ("reconcile",), (),
        ),
        (
            {"001.sql": "CREATE FUNCTION reconcile(id integer) RETURNS integer LANGUAGE sql AS $$ SELECT id; $$;"},
            ("reconcile",), (("sql/001.sql", "reconcile"),),
        ),
        (
            {"001.sql": "CREATE FUNCTION reconcile(id integer) RETURNS integer LANGUAGE sql AS $$ SELECT id; $$;",
             "002.sql": "DROP FUNCTION reconcile(integer);"},
            ("reconcile",), (),
        ),
        (
            {"001.sql": "CREATE FUNCTION reconcile(id opaque) RETURNS integer LANGUAGE sql AS $$ SELECT 1; $$;",
             "002.sql": "CREATE OR REPLACE FUNCTION reconcile(id opaque) RETURNS integer LANGUAGE sql AS $$ SELECT 2; $$;"},
            ("reconcile",), (("sql/002.sql", "reconcile"),),
        ),
        (
            {"001.sql": "CREATE FUNCTION public.reconcile(id integer) RETURNS integer LANGUAGE sql AS $$ SELECT id; $$;",
             "002.sql": "DO $$ BEGIN ALTER FUNCTION public.reconcile(integer) RENAME TO retired_reconcile; END $$;"},
            ("reconcile",), (),
        ),
        (
            {"001.sql": "CREATE SCHEMA audit; CREATE FUNCTION audit.reconcile(id integer) RETURNS integer LANGUAGE sql AS $$ SELECT id; $$;",
             "002.sql": "DO $$ BEGIN DROP SCHEMA audit CASCADE; END $$;"},
            ("reconcile",), (),
        ),
        (
            {"001.sql": "CREATE TYPE public.item AS ENUM ('value'); CREATE FUNCTION public.reconcile(id public.item[]) RETURNS integer LANGUAGE sql AS $$ SELECT 1; $$;",
             "002.sql": "DROP FUNCTION IF EXISTS public.reconcile(public._item);"},
            ("reconcile",), (),
        ),
        (
            {"001.sql": "CREATE SCHEMA audit; DROP SCHEMA audit CASCADE; CREATE FUNCTION public.reconcile(id integer) RETURNS integer LANGUAGE sql AS $$ SELECT id; $$;",
             "002.sql": "DROP SCHEMA IF EXISTS audit CASCADE;"},
            ("reconcile",), (("sql/001.sql", "reconcile"),),
        ),
        (
            {"001.sql": "SET search_path = custom, pg_catalog; CREATE FUNCTION custom.helper() RETURNS integer LANGUAGE sql AS $$ SELECT 1; $$; CREATE FUNCTION public.reconcile(id integer) RETURNS integer LANGUAGE sql AS $$ SELECT id; $$;",
             "002.sql": "CREATE OR REPLACE FUNCTION public.reconcile(id int4) RETURNS integer LANGUAGE sql AS $$ SELECT 2; $$;"},
            ("reconcile",), (),
        ),
        (
            {"001.sql": "CREATE FUNCTION reconcile(id opaque) RETURNS integer LANGUAGE sql AS $$ SELECT 1; $$;",
             "002.sql": "CREATE SCHEMA audit; CREATE OR REPLACE FUNCTION reconcile(id opaque) RETURNS integer LANGUAGE sql AS $$ SELECT 2; $$;"},
            ("reconcile",), (),
        ),
        (
            {"001.sql": "CREATE SCHEMA first; CREATE SCHEMA second; SET search_path = first, second, pg_catalog; CREATE TYPE first.item AS ENUM ('value'); DROP TYPE first.item; CREATE TYPE second.item AS ENUM ('value'); CREATE FUNCTION public.reconcile(id item) RETURNS integer LANGUAGE sql AS $$ SELECT 1; $$;",
             "002.sql": "DROP FUNCTION IF EXISTS public.reconcile(second.item);"},
            ("reconcile",), (),
        ),
        (
            {"001.sql": "CREATE TYPE public.item AS ENUM ('value'); DROP TYPE public.item; CREATE FUNCTION public.reconcile(id integer) RETURNS integer LANGUAGE sql AS $$ SELECT id; $$;",
             "002.sql": "DROP TYPE IF EXISTS public.item CASCADE;"},
            ("reconcile",), (("sql/001.sql", "reconcile"),),
        ),
        (
            {"001.sql": "CREATE FUNCTION public.reconcile(id bigint, note text DEFAULT '') RETURNS void LANGUAGE sql AS $$ SELECT 1; $$; CREATE SCHEMA private;",
             "002.sql": "CREATE OR REPLACE FUNCTION public.reconcile(id bigint, note text DEFAULT '') RETURNS void LANGUAGE sql AS $$ SELECT 2; $$;"},
            ("reconcile",), (("sql/002.sql", "reconcile"),),
        ),
    ],
    ids=[
        "rollback_create", "rollback_drop", "rollback_savepoint", "release_commit",
        "namespace_at_definition", "rename_function", "move_function",
        "rename_schema", "drop_schema", "rollback_all_context",
        "savepoint_all_context", "dynamic_ddl_uncertainty",
        "catalog_lookup", "declared_type_lookup", "unknown_type_lookup",
        "unqualified_create", "unqualified_drop", "unqualified_replace",
        "executed_rename", "executed_schema_drop", "user_array_identity", "absent_schema_noop",
        "unobserved_type_in_known_schema", "catalog_changes_unbound_context", "type_drop_updates_lookup",
        "absent_type_noop", "empty_schema_preserves_type_binding",
    ],
)
def test_client_rpc_ownership_follows_source_state(
    tmp_path: Path, monkeypatch, capsys, sources: dict[str, str],
    calls: tuple[str, ...], expected: tuple[tuple[str, str], ...],
) -> None:
    repo, command = _rpc_cli_fixture(tmp_path, monkeypatch, capsys)
    (repo / "client.py").write_text(
        "from supabase import create_client\nclient = create_client('url', 'key')\n"
        + "".join(f"client.rpc({name!r}, {{'id': 1}})\n" for name in calls),
        encoding="utf-8",
    )
    for name, source in sources.items():
        (repo / "sql" / name).write_text(source + "\n", encoding="utf-8")

    def owners() -> set[tuple[str, str]]:
        return {
            (path["to"]["path"], relation["reference"])
            for path in _rpc_cli_paths(command("graph", "query", "--file", "client.py"))
            for relation in path["source"]["facts"]["relations"]
            if relation["relation"] == "sql_rpc_dependency"
        }

    command("graph", "build")
    assert owners() == set(expected)
    assert command("graph", "build")["materialization"]["status"] == "reused"
    assert owners() == set(expected)


def test_structured_relations_preserve_physical_source_lines(tmp_path: Path, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    init_repo(repo)
    sources = {
        "tool.py": "print('used')\n",
        "phantom.py": "print('unused')\n",
        "run.sh": "#!/bin/sh\n# example\u2028python3 phantom.py\npython3 tool.py\n",
        "Dockerfile": "FROM scratch\n# example\u2028COPY phantom.py /phantom.py\nCOPY tool.py /tool.py\n",
        "build.sh": "#!/bin/sh\ndocker build -f Dockerfile .\n",
        "service.env": "EXAMPLE=value\n",
        "compose.yml": (
            "# documentation\u2028still the same comment\nservices:\n"
            "  demo:\n    image: alpine\n    env_file: service.env\n"
        ),
        ".github/workflows/check.yml": (
            "name: Check\non: push\njobs:\n  build:\n    runs-on: ubuntu-latest\n"
            "    steps:\n      - run: |\n          echo ready\n          python3 tool.py\n"
        ),
    }
    workflow_header = (
        "name: Check\non: push\njobs:\n  build:\n    runs-on: ubuntu-latest\n    steps:\n"
    )
    for name, run in {
        "folded": "      - run: >\n          echo ready;\n          python3 tool.py\n",
        "blank": "      - run: >\n          # documentation\n\n          python3 tool.py\n",
        "indented": "      - run: >\n          # documentation\n            python3 tool.py\n",
        "quoted": '      - run: "echo ready;\\npython3 tool.py"\n',
    }.items():
        sources[f".github/workflows/{name}.yml"] = workflow_header + run
    sources["continued.sh"] = "#!/bin/sh\necho ready; \\\npython3 tool.py\n"
    sources["quoted.sh"] = "#!/bin/sh\nprintf '%s' 'example; python3 phantom.py'\npython3 tool.py\n"
    for name, text in sources.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
    prefix = ["--workspace-root", str(tmp_path)]
    assert main([*prefix, "graph", "build", "--repo-id", "main", "--json"]) == 0
    build = json.loads(capsys.readouterr().out)["data"]
    assert build["summary"]["completeness"]["provider_coverage"]["structured_relations"]["failed_paths"] == []
    for source, target, line in (
        ("run.sh", "tool.py", 3),
        ("Dockerfile", "tool.py", 3),
        ("compose.yml", "service.env", 5),
        (".github/workflows/check.yml", "tool.py", 9),
        (".github/workflows/folded.yml", "tool.py", 9),
        (".github/workflows/blank.yml", "tool.py", 10),
        (".github/workflows/indented.yml", "tool.py", 9),
        (".github/workflows/quoted.yml", "tool.py", 7),
        ("continued.sh", "tool.py", 3),
        ("quoted.sh", "tool.py", 3),
    ):
        assert main([*prefix, "graph", "query", "--repo-id", "main", "--file", source, "--json"]) == 0
        result = json.loads(capsys.readouterr().out)["data"]["result"]
        references = {
            unquote(edge["to"].removeprefix("repo:main:file:")): [
                evidence["line"] for evidence in edge["facts"]["relations"]
            ]
            for edge in result["edges"]
            if edge["kind"] == "USES_FILE"
            and unquote(edge["from"].removeprefix("repo:main:file:")) == source
        }
        assert references == {target: [line]}


@pytest.mark.parametrize(("header", "body", "expected"), [
    (">", "  echo ready;  \n    python3 tool.py\n\n  echo done\n",
     "echo ready;  \n  python3 tool.py\n\necho done\n"),
    (">-", "  echo ready;\n  python3 tool.py\n\n", "echo ready; python3 tool.py"),
    (">+", "  echo ready;\n  python3 tool.py\n\n", "echo ready; python3 tool.py\n\n"),
    ("|", "  echo ready;\n  python3 tool.py\n\n", "echo ready;\npython3 tool.py\n"),
])
def test_yaml_block_scalar_preserves_content(header: str, body: str, expected: str) -> None:
    from tools.repoctl.graph_structured_relations import _parse_yaml

    parsed = _parse_yaml(f"run: {header}\n{body}")
    assert parsed.value is not None
    assert parsed.value.mapping["run"].scalar == expected
