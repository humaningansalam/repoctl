from __future__ import annotations

import json
from pathlib import Path

from tests.repoctl.task_lifecycle_helpers import add_task, init_repo, task_text, write_workspace
from tests.repoctl.workspace.test_check import run_json


def repo_workspace(root: Path) -> Path:
    write_workspace(root)
    repo = root / "repos" / "main"
    init_repo(repo)
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "pyproject.toml").write_text('[project]\nname = "fixture-app"\nversion = "0.1.0"\n', encoding="utf-8")
    (repo / "src" / "main.py").write_text(
        'def retry():\n    return "ok"\n\n\ndef main():\n    return retry()\n', encoding="utf-8"
    )
    (repo / "tests" / "test_main.py").write_text(
        "from src.main import main\n\n\ndef test_main():\n    assert main() == 'ok'\n", encoding="utf-8"
    )
    return repo


def test_journal_v2_records_session_trigger_variant_and_output_fields(tmp_path: Path, capsys, monkeypatch) -> None:
    write_workspace(tmp_path)
    (tmp_path / "docs/repoctl.json").write_text('{"debug_mode":true}')
    assert run_json(tmp_path, capsys, "task", "list", "--session-id", "sess-1",
                    "--trigger", "agent", "--variant", "pilot")[0] == 0
    event = json.loads((tmp_path / ".repoctl-state/debug/events.jsonl").read_text().splitlines()[-1])
    assert event["session_id"] == "sess-1"
    assert event["trigger"] == "agent"
    assert event["variant"] == "pilot"
    assert event["opportunity"] is False
    assert event["output_bytes"] > 0
    assert event["returned_count"] == 0

    monkeypatch.setenv("REPOCTL_SESSION_ID", "env-session")
    monkeypatch.setenv("REPOCTL_TRIGGER", "hook")
    assert run_json(tmp_path, capsys, "task", "resume")[0] == 0
    resumed = json.loads((tmp_path / ".repoctl-state/debug/events.jsonl").read_text().splitlines()[-1])
    assert resumed["session_id"] == "env-session"
    assert resumed["trigger"] == "hook"
    assert resumed["opportunity"] is True


def test_context_and_graph_context_return_compact_pointers(tmp_path: Path, capsys) -> None:
    repo_workspace(tmp_path)
    assert run_json(tmp_path, capsys, "repo", "adopt", "repos/main", "--id", "main")[0] == 0
    task = add_task(tmp_path, "task.md", task_text(
        "T-context", status="doing",
        body="## Handoff\n\n### Now\n\nInspect src/main.py retry.\n\n### Next\n\nUpdate retry and its tests.\n",
    ))
    assert run_json(tmp_path, capsys, "knowledge", "add", "--repo-id", "main",
                    "--claim", "Retry keeps the request identity.", "--source", "repos/main/src/main.py")[0] == 0
    assert run_json(tmp_path, capsys, "graph", "build", "--repo-id", "main")[0] == 0
    assert run_json(tmp_path, capsys, "backlog", "add", "Later retry cleanup")[0] == 0

    code, payload = run_json(tmp_path, capsys, "context")
    assert code == 0 and payload["data"]["task"]["id"] == "T-context"
    data = payload["data"]
    assert data["next_action"] == "Update retry and its tests."
    assert data["knowledge"]["records"]
    assert data["backlog"]["items"][0]["title"] == "Later retry cleanup"
    graph = data["graph"]
    assert graph["freshness"]["status"] == "current"
    assert graph["pointers"] and any(item["path"].endswith("src/main.py") for item in graph["pointers"])
    assert all("snippet" not in item for item in graph["pointers"])
    assert data["budget"] == 800

    code, graph_payload = run_json(tmp_path, capsys, "graph", "context", "T-context", "--budget", "800")
    assert code == 0
    graph_data = graph_payload["data"]
    assert graph_data["task"]["id"] == "T-context"
    assert graph_data["pointers"]
    assert graph_data["budget"] == 800 and not graph_data["truncated"]
    assert any("component:" in component for item in graph_data["pointers"] for component in item.get("component_ids", []))


def test_task_entrypoints_surface_knowledge_stale_and_size_warnings(tmp_path: Path, capsys) -> None:
    repo_workspace(tmp_path)
    assert run_json(tmp_path, capsys, "repo", "adopt", "repos/main", "--id", "main")[0] == 0
    assert run_json(tmp_path, capsys, "graph", "build", "--repo-id", "main")[0] == 0
    saved = run_json(tmp_path, capsys, "knowledge", "add", "--repo-id", "main",
                     "--claim", "Retry keeps the request identity.", "--source", "repos/main/src/main.py")
    record_id = saved[1]["data"]["record"]["id"]
    (tmp_path / "repos/main/src/main.py").write_text("def retry():\n    return 'changed'\n", encoding="utf-8")

    code, created = run_json(tmp_path, capsys, "task", "create", "Retry follow-up", "--start")
    assert code == 0 and created["data"]["graph"]["freshness"]["status"] == "stale"
    resumed = run_json(tmp_path, capsys, "task", "resume", created["data"]["task_id"])
    assert resumed[0] == 0
    knowledge = resumed[1]["data"]["knowledge"]
    assert any(item["id"] == record_id for item in knowledge["stale_records"])
    assert any(item["code"] == "knowledge_source_changed" for item in resumed[1]["warnings"])

    todo = run_json(tmp_path, capsys, "task", "create", "Todo task")[1]
    assert "knowledge" not in todo["data"] and "graph" in todo["data"]

    large = tmp_path / "large.md"
    large.write_text("word " * 2000, encoding="utf-8")
    assert run_json(tmp_path, capsys, "task", "handoff", created["data"]["task_id"], "--body-file", "large.md")[0] == 0
    resumed_large = run_json(tmp_path, capsys, "task", "resume", created["data"]["task_id"])
    assert any(item["code"] == "handoff_large" for item in resumed_large[1]["warnings"])


def test_knowledge_lifecycle_stale_verify_replace_deprecate(tmp_path: Path, capsys) -> None:
    repo_workspace(tmp_path)
    assert run_json(tmp_path, capsys, "repo", "adopt", "repos/main", "--id", "main")[0] == 0
    saved = run_json(tmp_path, capsys, "knowledge", "add", "--repo-id", "main",
                     "--claim", "Retry returns ok.", "--source", "repos/main/src/main.py")
    record_id = saved[1]["data"]["record"]["id"]
    (tmp_path / "repos/main/src/main.py").write_text("def retry():\n    return 'updated'\n", encoding="utf-8")

    stale = run_json(tmp_path, capsys, "knowledge", "stale", "--repo-id", "main")
    assert stale[0] == 0 and stale[1]["data"]["stale_count"] == 1
    assert stale[1]["data"]["records"][0]["id"] == record_id

    rejected = run_json(tmp_path, capsys, "knowledge", "verify", record_id, "--repo-id", "main")
    assert rejected[0] == 1 and rejected[1]["problems"][0]["code"] == "knowledge_verify_requires_accept"
    verified = run_json(tmp_path, capsys, "knowledge", "verify", record_id, "--repo-id", "main", "--accept")
    assert verified[0] == 0 and verified[1]["data"]["verified"] is True
    assert verified[1]["data"]["updated_sources"] == 1
    assert verified[1]["data"]["record"]["verified_at"]

    replaced = run_json(tmp_path, capsys, "knowledge", "replace", record_id, "--repo-id", "main",
                        "--claim", "Retry returns updated.", "--source", "repos/main/src/main.py")
    assert replaced[0] == 0 and replaced[1]["data"]["replaced"] == record_id
    assert not (tmp_path / saved[1]["data"]["record_path"]).exists()
    assert run_json(tmp_path, capsys, "knowledge", "query", "Retry returns updated", "--repo-id", "main")[1]["data"]["matched_count"] == 1
    assert run_json(tmp_path, capsys, "knowledge", "query", "ok", "--repo-id", "main")[1]["data"]["matched_count"] == 0

    deprecated = run_json(tmp_path, capsys, "knowledge", "deprecate", replaced[1]["data"]["record"]["id"],
                          "--repo-id", "main", "--reason", "Superseded by a later design")
    assert deprecated[0] == 0 and deprecated[1]["data"]["status"] == "removed"
    assert not (tmp_path / replaced[1]["data"]["record_path"]).exists()
    status = run_json(tmp_path, capsys, "knowledge", "status", "--repo-id", "main")[1]["data"]
    assert status["record_statuses"] == {"active": 0, "superseded": 0}
    assert run_json(tmp_path, capsys, "knowledge", "query", "Retry", "--repo-id", "main")[1]["data"]["matched_count"] == 0
    assert not (tmp_path / "docs/knowledge/events").exists()


def test_task_finish_promotion_dry_run_does_not_write(tmp_path: Path, capsys) -> None:
    write_workspace(tmp_path)
    add_task(tmp_path, "task.md", task_text(
        "T-plan", status="doing", body="## Handoff\n\nContinue.\n\n## Knowledge\n\nKeep the token stable.\n",
    ))
    finished = run_json(tmp_path, capsys, "task", "finish", "T-plan", "--summary", "Verified.")
    assert finished[0] == 0 and finished[1]["data"]["promotion"]["section"] == "Knowledge"
    preview = run_json(tmp_path, capsys, "knowledge", "add", "--from-task", "T-plan", "--dry-run")
    assert preview[0] == 0 and preview[1]["data"]["dry_run"] is True
    assert not (tmp_path / "docs/knowledge/records").exists()
    saved = run_json(tmp_path, capsys, "knowledge", "add", "--from-task", "T-plan")
    assert saved[0] == 0 and saved[1]["data"]["record"]["from_task"]["id"] == "T-plan"


def test_task_ux_handoff_reopen_idempotence_and_fuzzy_candidates(tmp_path: Path, capsys) -> None:
    write_workspace(tmp_path)
    path = add_task(tmp_path, "task.md", task_text(
        "T-ux", status="doing", body="## Handoff\n\n### Next\n\nContinue.\n",
    ))
    invalid = run_json(tmp_path, capsys, "task", "handoff", "T-ux", "--body", "## Next\n\nBad heading.\n")
    assert invalid[0] == 2 and invalid[1]["problems"][0]["code"] == "invalid_handoff"
    assert "line 1" in invalid[1]["problems"][0]["message"] and "###" in invalid[1]["problems"][0]["message"]
    valid = run_json(tmp_path, capsys, "task", "handoff", "T-ux", "--body", "### Next\n\nGood heading.\n")
    assert valid[0] == 0

    assert run_json(tmp_path, capsys, "task", "start", "T-ux")[0] == 0
    before_start = path.read_bytes()
    assert run_json(tmp_path, capsys, "task", "start", "T-ux")[0] == 0
    assert path.read_bytes() == before_start

    assert run_json(tmp_path, capsys, "task", "finish", "T-ux", "--summary", "Verified.")[0] == 0
    assert run_json(tmp_path, capsys, "task", "finish", "T-ux", "--summary", "Verified.")[0] == 0
    changed = run_json(tmp_path, capsys, "task", "finish", "T-ux", "--summary", "Different.")
    assert changed[0] == 2 and changed[1]["problems"][0]["code"] == "task_not_live"
    assert "task reopen" in changed[1]["problems"][0]["message"]

    reopened = run_json(tmp_path, capsys, "task", "reopen", "T-ux", "--reason", "Follow-up needed.")
    assert reopened[0] == 0 and reopened[1]["data"]["status"] == "doing"
    reopened_text = path.read_text()
    assert "Follow" in reopened_text and "up needed" in reopened_text and "Execution Log" in reopened_text

    fuzzy = run_json(tmp_path, capsys, "task", "show", "T-u")
    assert fuzzy[0] == 2 and fuzzy[1]["problems"][0]["code"] == "task_not_found"
    assert "T-ux" in fuzzy[1]["problems"][0]["message"]


def test_check_warns_on_authority_task_reference_and_large_task(tmp_path: Path, capsys) -> None:
    write_workspace(tmp_path)
    (tmp_path / "docs/PRD.md").write_text(
        "# PRD\n\nImplemented by [Task](tasks/task.md).\n\n## Provenance\n\n[T-old](tasks/task.md)\n"
    )
    add_task(tmp_path, "task.md", task_text("T-large", status="doing", body="## Handoff\n\n" + ("x" * 17000)))
    code, payload = run_json(tmp_path, capsys, "check")
    assert code == 0 and payload["ok"] is True
    codes = [item["code"] for item in payload["warnings"]]
    assert "authority_task_reference" in codes and "task_large" in codes
    assert payload["data"]["task_count"] == 1
