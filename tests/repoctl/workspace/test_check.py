from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests.repoctl.task_lifecycle_helpers import add_task, task_text, write_workspace
from tools.repoctl import cli, io
from tools.repoctl.io import RepoctlError
from tools.repoctl.markdown import parse_frontmatter
from tools.repoctl.tasks import apply_task_edit, prepare_task_finish


def run_json(root: Path, capsys, *args: str) -> tuple[int, dict]:
    result = cli.main(["--workspace-root", str(root), "--json", *args])
    return result, json.loads(capsys.readouterr().out)


def snapshot(root: Path) -> dict[str, bytes]:
    return {str(path.relative_to(root)): path.read_bytes()
            for path in root.rglob("*") if path.is_file()
            and not path.is_relative_to(root / ".repoctl-state/locks")}


def test_check_warns_on_non_document_and_large_docs_files(tmp_path: Path, capsys) -> None:
    write_workspace(tmp_path)
    add_task(tmp_path, "task.md", task_text("one"))
    (tmp_path / "docs/repoctl.json").write_text(
        json.dumps({"docs_files": {"allowed_extensions": [".md", ".json", ".jsonl"], "max_bytes": 300}}),
        encoding="utf-8",
    )
    (tmp_path / "docs/screenshot.png").write_bytes(b"not a document")
    (tmp_path / "docs/large.md").write_text("x" * 301, encoding="utf-8")
    code, payload = run_json(tmp_path, capsys, "check")
    assert code == 0
    warnings = [item for item in payload["warnings"] if item["code"] == "docs_non_document"]
    assert {item["path"] for item in warnings} == {"docs/screenshot.png", "docs/large.md"}
    assert any("extension .png" in item["message"] for item in warnings)
    assert any("size 301 > 300" in item["message"] for item in warnings)

    (tmp_path / "docs/repoctl.json").write_text(
        json.dumps({"docs_files": {"allowed_extensions": [".md", ".json", ".png"], "max_bytes": 100}}),
        encoding="utf-8",
    )
    (tmp_path / "docs/large.md").write_text("x" * 20, encoding="utf-8")
    code, payload = run_json(tmp_path, capsys, "check")
    assert code == 0
    assert [item for item in payload["warnings"] if item["code"] == "docs_non_document"] == []


def test_check_warns_on_accumulated_state_patterns_and_respects_settings(tmp_path: Path, capsys) -> None:
    write_workspace(tmp_path)
    (tmp_path / "docs/repoctl.json").write_text(
        json.dumps({
            "state_files": {
                "max_graph_bytes": 10,
                "max_temp_bytes": 10,
                "max_temp_files": 1,
                "temp_paths": ["evidence", "T-*", "graph-tools"],
            }
        }),
        encoding="utf-8",
    )
    graph = tmp_path / ".repoctl-state/graph/main"
    graph.mkdir(parents=True)
    (graph / "source-index.sqlite3").write_bytes(b"x" * 20)
    evidence = tmp_path / ".repoctl-state/evidence/run"
    evidence.mkdir(parents=True)
    (evidence / "log.txt").write_text("x" * 20, encoding="utf-8")
    temp = tmp_path / ".repoctl-state/T-20261228Z"
    temp.mkdir(parents=True)
    (temp / "result.txt").write_text("x", encoding="utf-8")
    code, payload = run_json(tmp_path, capsys, "check")
    assert code == 0
    state_warnings = [item for item in payload["warnings"] if item["code"].startswith("state_")]
    assert {item["code"] for item in state_warnings} == {"state_graph_oversized", "state_temp_accumulated"}
    assert any(item["path"] == ".repoctl-state/graph" for item in state_warnings)
    assert any("2 files / 21 bytes" in item["message"] for item in state_warnings)

    (tmp_path / "docs/repoctl.json").write_text(
        json.dumps({
            "state_files": {
                "max_graph_bytes": 100,
                "max_temp_bytes": 100,
                "max_temp_files": 5,
                "temp_paths": ["evidence", "T-*", "graph-tools"],
            }
        }),
        encoding="utf-8",
    )
    code, payload = run_json(tmp_path, capsys, "check")
    assert code == 0
    assert [item for item in payload["warnings"] if item["code"].startswith("state_")] == []


def test_cli_create_start_and_finish_in_minimal_workspace(tmp_path: Path, capsys) -> None:
    write_workspace(tmp_path)
    authored = "\r\n## 조사\r\n\r\n작성한 내용을 보존한다.\r\n".encode("utf-8")
    (tmp_path / "task-body.md").write_bytes(authored)
    code, created = run_json(tmp_path, capsys, "task", "create", "한글 제목 그대로", "--area", "product research", "--body-file", "task-body.md", "--start")
    assert code == 0
    path = tmp_path / created["data"]["path"]
    frontmatter, original_body = parse_frontmatter(path.read_bytes().decode("utf-8"))
    assert frontmatter["title"] == "한글 제목 그대로"
    assert frontmatter["area"] == "product research"
    assert frontmatter["status"] == "doing"
    assert frontmatter["started_at"]
    assert original_body.encode("utf-8") == authored

    code, finished = run_json(tmp_path, capsys, "task", "finish", created["data"]["task_id"])
    assert code == 0
    assert path == tmp_path / finished["data"]["path"]
    final_frontmatter, final_body = parse_frontmatter(path.read_bytes().decode("utf-8"))
    assert final_frontmatter["status"] == "done"
    assert final_frontmatter["completed_at"]
    assert final_body == original_body
    assert set(snapshot(tmp_path)) == {"task-body.md", str(path.relative_to(tmp_path))}


def test_cli_parent_and_child_finish_independently(tmp_path: Path, capsys) -> None:
    write_workspace(tmp_path)
    parent = add_task(tmp_path, "parent.md", task_text("parent", status="doing"))
    child = add_task(tmp_path, "child.md", task_text("child", status="doing", parent="parent"))
    child_original = child.read_bytes()

    assert run_json(tmp_path, capsys, "task", "finish", "parent")[0] == 0
    parent_original = parent.read_bytes()
    assert parse_frontmatter(parent.read_text())[0]["status"] == "done"
    assert child.read_bytes() == child_original

    assert run_json(tmp_path, capsys, "task", "cancel", "child", "--reason", "This branch is no longer needed.")[0] == 0
    assert parent.read_bytes() == parent_original
    child_frontmatter, _ = parse_frontmatter(child.read_text())
    assert child_frontmatter["status"] == "canceled"
    assert child_frontmatter["parent"] == "parent"


def test_existing_archive_does_not_block_finishing_a_different_task(tmp_path: Path, capsys) -> None:
    write_workspace(tmp_path)
    source = add_task(tmp_path, "task.md", task_text("one", status="doing"))
    archive = tmp_path / "docs/archive/tasks/task.md"
    archive.write_text("existing historical content", encoding="utf-8")
    before = snapshot(tmp_path)

    finish_code, finish = run_json(tmp_path, capsys, "task", "finish", "one")

    assert finish_code == 0
    assert finish["data"]["path"] == "docs/tasks/task.md"
    assert parse_frontmatter(source.read_text())[0]["status"] == "done"
    assert archive.read_bytes() == before["docs/archive/tasks/task.md"]


def test_prepared_finish_does_not_overwrite_concurrent_document_edit(tmp_path: Path) -> None:
    write_workspace(tmp_path)
    source = add_task(tmp_path, "task.md", task_text("one", status="doing"))
    result = prepare_task_finish(tmp_path, "one")
    edited = source.read_text(encoding="utf-8") + "\nA human added this after preparation.\n"
    source.write_text(edited, encoding="utf-8")

    with pytest.raises(RepoctlError) as caught:
        apply_task_edit(tmp_path, result)
    assert caught.value.code == "task_changed"
    assert source.read_text(encoding="utf-8") == edited
    assert source == tmp_path / result.path


@pytest.mark.parametrize("create", [False, True])
@pytest.mark.parametrize("failure", ["stage", "publish"])
def test_task_write_failure_preserves_original(tmp_path: Path, monkeypatch, capsys, create: bool, failure: str) -> None:
    write_workspace(tmp_path)
    if not create:
        add_task(tmp_path, "task.md", task_text("one"))
    before = snapshot(tmp_path)
    replace = os.replace

    def fail_task_publish(old, new):
        if Path(new).parent == tmp_path / "docs/tasks":
            raise OSError("simulated Task publish failure")
        return replace(old, new)

    if failure == "stage":
        def fail_stage(*args, **kwargs):
            raise OSError("simulated disk write failure")
        monkeypatch.setattr(io, "write_temporary_text", fail_stage)
    else:
        monkeypatch.setattr(io.os, "replace", fail_task_publish)
    command = ["task", "create", "New Task", "--start"] if create else ["task", "start", "one"]
    code, payload = run_json(tmp_path, capsys, *command)
    assert code == 2
    assert payload["problems"][0]["code"] == "io_error"
    assert snapshot(tmp_path) == before
