from __future__ import annotations

import subprocess
from pathlib import Path

from tests.repoctl.workspace.test_check import add_task, run_json, task_text, write_workspace


def init_workspace_git(root: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "fixture@example.test"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Fixture"], cwd=root, check=True)


def commit_all(root: Path, message: str = "commit") -> None:
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", message], cwd=root, check=True)


def workspace_codes(payload: dict) -> list[str]:
    return [item["code"] for item in payload["warnings"] if item["code"].startswith("workspace_")]


def test_check_warns_when_workspace_root_has_no_git(tmp_path: Path, capsys) -> None:
    write_workspace(tmp_path)
    add_task(tmp_path, "task.md", task_text("one"))
    code, payload = run_json(tmp_path, capsys, "check")
    assert code == 0
    assert workspace_codes(payload) == ["workspace_git_missing"]


def test_check_accepts_clean_main_git_workspace(tmp_path: Path, capsys) -> None:
    write_workspace(tmp_path)
    add_task(tmp_path, "task.md", task_text("one"))
    init_workspace_git(tmp_path)
    commit_all(tmp_path)
    code, payload = run_json(tmp_path, capsys, "check")
    assert code == 0
    assert workspace_codes(payload) == []


def test_check_warns_on_uncommitted_workspace_docs_with_count(tmp_path: Path, capsys) -> None:
    write_workspace(tmp_path)
    task = add_task(tmp_path, "task.md", task_text("one"))
    init_workspace_git(tmp_path)
    commit_all(tmp_path)
    task.write_text(task_text("one", status="doing"), encoding="utf-8")
    (tmp_path / "docs/new-note.md").write_text("new\n", encoding="utf-8")

    code, payload = run_json(tmp_path, capsys, "check")
    assert code == 0
    warnings = [item for item in payload["warnings"] if item["code"] == "workspace_docs_uncommitted"]
    assert len(warnings) == 1
    assert "2 uncommitted change" in warnings[0]["message"]


def test_check_warns_on_non_main_branch_and_extra_branches(tmp_path: Path, capsys) -> None:
    write_workspace(tmp_path)
    add_task(tmp_path, "task.md", task_text("one"))
    init_workspace_git(tmp_path)
    commit_all(tmp_path)

    subprocess.run(["git", "branch", "extra"], cwd=tmp_path, check=True)
    code, payload = run_json(tmp_path, capsys, "check")
    assert code == 0
    assert workspace_codes(payload) == ["workspace_extra_branches"]
    assert "extra" in payload["warnings"][0]["message"]

    subprocess.run(["git", "checkout", "-q", "-b", "feature"], cwd=tmp_path, check=True)
    code, payload = run_json(tmp_path, capsys, "check")
    assert code == 0
    assert set(workspace_codes(payload)) == {
        "workspace_branch_not_main", "workspace_extra_branches",
    }


def test_check_accepts_detached_head_without_branch_warning(tmp_path: Path, capsys) -> None:
    write_workspace(tmp_path)
    add_task(tmp_path, "task.md", task_text("one"))
    init_workspace_git(tmp_path)
    commit_all(tmp_path)
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=tmp_path, check=True, capture_output=True, text=True,
    ).stdout.strip()
    subprocess.run(["git", "checkout", "-q", "--detach", commit], cwd=tmp_path, check=True)
    code, payload = run_json(tmp_path, capsys, "check")
    assert code == 0
    assert workspace_codes(payload) == []


def test_check_warns_when_derived_state_is_tracked(tmp_path: Path, capsys) -> None:
    write_workspace(tmp_path)
    add_task(tmp_path, "task.md", task_text("one"))
    state = tmp_path / ".repoctl-state/state.txt"
    state.parent.mkdir(parents=True)
    state.write_text("derived\n", encoding="utf-8")
    init_workspace_git(tmp_path)
    commit_all(tmp_path)
    code, payload = run_json(tmp_path, capsys, "check")
    assert code == 0
    assert "workspace_state_tracked" in workspace_codes(payload)
