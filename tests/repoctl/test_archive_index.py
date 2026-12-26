from __future__ import annotations

import json
import subprocess
from pathlib import Path

from tests.repoctl.workspace.test_check import add_task, run_json, task_text, write_workspace


def archived_task_text(
    task_id: str, *, title: str = "Archived Task", status: str = "done",
    completed_at: str = "20261113T032228Z", result: str = "First paragraph.\n\nSecond paragraph.",
) -> str:
    return (
        "---\n"
        f"id: {json.dumps(task_id)}\n"
        f"title: {json.dumps(title)}\n"
        f"status: {json.dumps(status)}\n"
        f"completed_at: {json.dumps(completed_at)}\n"
        "---\n\n"
        f"# {title}\n\n"
        f"## Result\n\n{result}\n"
    )


def init_workspace_git(root: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "fixture@example.test"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Fixture"], cwd=root, check=True)


def commit_all(root: Path, message: str) -> str:
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", message], cwd=root, check=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=root, check=True, capture_output=True, text=True,
    ).stdout.strip()


def test_archive_build_writes_single_jsonl_and_deletes_bodies(tmp_path: Path, capsys) -> None:
    write_workspace(tmp_path)
    (tmp_path / "docs/archive/README.md").write_text("# Archive\n", encoding="utf-8")
    first = tmp_path / "docs/archive/tasks/T-20261113032228Z--first.md"
    first.write_text(archived_task_text(
        "T-20261113032228Z", title="First", result="First result.\n\nMore detail.",
    ), encoding="utf-8")
    nested = tmp_path / "docs/archive/tasks/pre-beta315/T-20261119114216Z--nested.md"
    nested.parent.mkdir(parents=True)
    nested.write_text(archived_task_text(
        "T-20261119114216Z", title="Nested", status="canceled",
        completed_at="", result="Nested result.",
    ), encoding="utf-8")

    code, built = run_json(tmp_path, capsys, "archive", "build")
    assert code == 0
    assert built["data"]["entry_count"] == 2
    assert built["data"]["indexed"] == 2
    assert built["data"]["deleted"] == 0
    index = tmp_path / "docs/archive/index.jsonl"
    lines = [json.loads(line) for line in index.read_text(encoding="utf-8").splitlines()]
    assert [entry["id"] for entry in lines] == ["T-20261113032228Z", "T-20261119114216Z"]
    assert lines[0] == {
        "id": "T-20261113032228Z",
        "title": "First",
        "finished_at": "20261113T032228Z",
        "result_summary": "First result.",
        "deleted_path": "docs/archive/tasks/T-20261113032228Z--first.md",
    }
    assert first.exists() and nested.exists()

    code, deleted = run_json(tmp_path, capsys, "archive", "build", "--delete")
    assert code == 0
    assert deleted["data"]["deleted"] == 2
    assert not first.exists() and not nested.exists()
    assert (tmp_path / "docs/archive/README.md").read_text() == "# Archive\n"
    assert index.exists()


def test_archive_search_resume_show_list_and_related_read_index(tmp_path: Path, capsys) -> None:
    write_workspace(tmp_path)
    init_workspace_git(tmp_path)
    closed = add_task(tmp_path, "T-20261113032228Z--closed.md", archived_task_text(
        "T-20261113032228Z", title="Payment retry receipt",
        result="Payment retry receipt is saved for later review.",
    ))
    active = add_task(tmp_path, "active.md", task_text(
        "T-20261114000000Z-active", status="doing",
        body="## Handoff\n\nCheck payment retry receipt follow-up.\n",
    ).replace("Task T-20261114000000Z-active", "Payment retry follow-up"))
    commit_all(tmp_path, "baseline with archived task")
    code, archived = run_json(tmp_path, capsys, "task", "archive", "T-20261113032228Z")
    assert code == 0 and archived["data"]["deleted"] is True
    assert not closed.exists()
    commit_all(tmp_path, "archive task body deletion")

    code, searched = run_json(tmp_path, capsys, "task", "search", "payment retry")
    assert code == 0
    assert {row["id"] for row in searched["data"]["results"]} == {
        "T-20261113032228Z", "T-20261114000000Z-active",
    }
    archived_rows = [row for row in searched["data"]["results"] if row["id"] == "T-20261113032228Z"]
    assert archived_rows[0]["archived"] is True
    assert archived_rows[0]["result_summary"] == "Payment retry receipt is saved for later review."

    code, resumed = run_json(tmp_path, capsys, "task", "resume", "T-20261113032228Z")
    assert code == 0
    assert resumed["data"]["archived"] is True
    assert resumed["data"]["handoff"] is None
    assert resumed["data"]["task"]["deleted_path"] == closed.relative_to(tmp_path).as_posix()
    restore = resumed["data"]["restore_command"]
    assert restore.startswith("git show ") and restore.endswith(f"^:{closed.relative_to(tmp_path).as_posix()}")

    code, shown = run_json(tmp_path, capsys, "task", "show", "T-20261113032228Z")
    assert code == 0 and shown["data"]["archived"] is True

    code, all_tasks = run_json(tmp_path, capsys, "task", "list", "--all")
    assert code == 0
    by_id = {row["id"]: row for row in all_tasks["data"]["tasks"]}
    assert by_id["T-20261113032228Z"]["status"] == "archived"
    assert by_id["T-20261114000000Z-active"]["status"] == "doing"
    code, only_archived = run_json(tmp_path, capsys, "task", "list", "--status", "archived")
    assert code == 0
    assert [row["id"] for row in only_archived["data"]["tasks"]] == ["T-20261113032228Z"]

    code, related = run_json(tmp_path, capsys, "task", "resume", "T-20261114000000Z-active")
    assert code == 0
    records = related["data"]["related_tasks"]["records"]
    assert any(row["id"] == "T-20261113032228Z" and row["status"] == "archived" for row in records)


def test_broken_archive_index_lines_warn_without_breaking_queries(tmp_path: Path, capsys) -> None:
    write_workspace(tmp_path)
    add_task(tmp_path, "active.md", task_text("active", status="doing"))
    archive = tmp_path / "docs/archive"
    archive.mkdir(parents=True, exist_ok=True)
    valid = {
        "id": "T-20261113032228Z", "title": "Valid archived", "finished_at": "20261113T032228Z",
        "result_summary": "Valid summary.", "deleted_path": "docs/archive/tasks/valid.md",
    }
    (archive / "index.jsonl").write_text(
        json.dumps(valid) + "\n"
        + "{broken\n"
        + json.dumps({"id": "missing-fields"}) + "\n",
        encoding="utf-8",
    )

    code, listed = run_json(tmp_path, capsys, "task", "list", "--all")
    assert code == 0
    assert {row["id"] for row in listed["data"]["tasks"]} == {"active", "T-20261113032228Z"}
    assert [item["code"] for item in listed["warnings"]] == ["archive_index_invalid", "archive_index_invalid"]
    assert all("line 2" in item["message"] or "line 3" in item["message"] for item in listed["warnings"])

    code, resumed = run_json(tmp_path, capsys, "task", "resume", "T-20261113032228Z")
    assert code == 0
    assert resumed["data"]["result_summary"] == "Valid summary."
    assert [item["code"] for item in resumed["warnings"]] == ["archive_index_invalid", "archive_index_invalid"]

    code, checked = run_json(tmp_path, capsys, "check")
    assert code == 0
    assert [item["code"] for item in checked["warnings"]].count("archive_index_invalid") == 2


def test_task_archive_requires_closed_task_and_is_idempotent(tmp_path: Path, capsys) -> None:
    write_workspace(tmp_path)
    task = add_task(tmp_path, "open.md", task_text("open", status="doing"))
    code, refused = run_json(tmp_path, capsys, "task", "archive", "open")
    assert code == 2
    assert refused["problems"][0]["code"] == "task_not_closed"
    assert task.exists()

    code, _ = run_json(tmp_path, capsys, "task", "finish", "open")
    assert code == 0
    code, archived = run_json(tmp_path, capsys, "task", "archive", "open")
    assert code == 0 and archived["data"]["deleted"] is True
    assert not task.exists()
    index_text = (tmp_path / "docs/archive/index.jsonl").read_text(encoding="utf-8")

    code, again = run_json(tmp_path, capsys, "task", "archive", "open")
    assert code == 0
    assert again["data"]["already_archived"] is True
    assert again["data"]["deleted"] is False
    assert (tmp_path / "docs/archive/index.jsonl").read_text(encoding="utf-8") == index_text
