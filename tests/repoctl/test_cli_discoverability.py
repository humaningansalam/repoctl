from __future__ import annotations

import json
from html import escape
from pathlib import Path

import pytest
from markdown_it import MarkdownIt

from tools.repoctl.cli import main
from tests.repoctl.workspace.test_check import add_task, run_json, task_text, write_workspace


def test_version_does_not_need_a_workspace(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("REPOCTL_WORKSPACE_ROOT", raising=False)
    assert main(["version", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["command"] == "version"
    assert payload["data"]["version"]
    assert payload["ok"] is True
    assert list(tmp_path.iterdir()) == []


def test_json_options_work_before_or_after_leaf_command(tmp_path: Path, capsys) -> None:
    write_workspace(tmp_path)
    add_task(tmp_path, "task.md", task_text("one"))
    code, before = run_json(tmp_path, capsys, "task", "show", "one", "--summary")
    assert code == 0

    assert main(["task", "show", "one", "--summary", "--json", "--workspace-root", str(tmp_path)]) == 0
    after = json.loads(capsys.readouterr().out)
    assert after == before


def test_domain_and_argument_errors_keep_the_selected_command_identity(tmp_path: Path, capsys) -> None:
    write_workspace(tmp_path)
    code, missing = run_json(tmp_path, capsys, "task", "show", "missing")
    assert code == 2
    assert missing["command"] == "task.show"
    assert missing["ok"] is False
    assert missing["problems"][0]["code"] == "task_not_found"

    code, argument = run_json(tmp_path, capsys, "task", "show")
    assert code == 2
    assert argument["command"] == "task.show"
    assert argument["problems"][0]["code"] == "argparse_error"


def test_resume_returns_a_unique_task_or_selection_choices(tmp_path: Path, capsys) -> None:
    write_workspace(tmp_path)
    code, empty = run_json(tmp_path, capsys, "task", "resume")
    assert code == 0
    assert empty["data"] == {"task": None, "candidates": []}

    add_task(tmp_path, "first.md", task_text("first", body="## Handoff\n\nReview retry handling in src/payments.py.\n"))
    code, single = run_json(tmp_path, capsys, "task", "resume")
    assert code == 0
    assert single["data"]["task"]["id"] == "first"
    assert single["data"]["handoff"] == "Review retry handling in src/payments.py."

    body = "## Notes\nOld.\n## Current continuation\n\nRead the receipt.\n## Notes\nLater.\n"
    add_task(tmp_path, "second.md", task_text("second", status="doing", body=body))
    code, choices = run_json(tmp_path, capsys, "task", "resume")
    assert code == 0
    assert choices["data"]["task"] is None
    assert {task["id"] for task in choices["data"]["candidates"]} == {"first", "second"}
    assert main(["--workspace-root", str(tmp_path), "task", "resume"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "Select a Task by ID.", "first todo Task first", "second doing Task second",
    ]

    code, selected = run_json(tmp_path, capsys, "task", "resume", "second")
    assert code == 0
    assert selected["data"]["task"]["id"] == "second"
    assert selected["data"]["handoff"] is None
    assert selected["data"]["sections"] == ["Current continuation"]
    code, section = run_json(tmp_path, capsys, "task", "show", "second", "--section", selected["data"]["sections"][0])
    assert code == 0 and section["data"]["body"] == "Read the receipt."


def test_resume_reports_the_current_block_without_replacing_the_authored_handoff(tmp_path: Path, capsys) -> None:
    write_workspace(tmp_path)
    handoff = "Verify the signed package."
    body = f"## Execution Log\nPrevious entry.\n\n## Handoff\n\n{handoff}\n"
    path = add_task(tmp_path, "one.md", task_text("one", body=body))
    reason = "Signing is pending.\u2028서명 대기\n## Handoff\nRemove the literal <!-- marker, then check the signature."
    for _ in range(2):
        assert run_json(tmp_path, capsys, "task", "block", "one", "--reason", reason)[0] == 0
    code, result = run_json(tmp_path, capsys, "task", "resume")
    assert code == 0
    assert result["data"]["task"]["status"] == "blocked"
    assert result["data"]["blocked_reason"] == reason
    assert result["data"]["handoff"] == handoff
    assert main(["--workspace-root", str(tmp_path), "task", "resume", "one"]) == 0
    assert f"Blocked: {reason}" in capsys.readouterr().out

    assert run_json(tmp_path, capsys, "task", "start", "one")[0] == 0
    assert run_json(tmp_path, capsys, "task", "block", "one")[0] == 0
    _, again = run_json(tmp_path, capsys, "task", "resume", "one")
    assert again["data"]["blocked_reason"] is None
    assert again["data"]["handoff"] == handoff
    assert "blocked_reason:" not in path.read_text()
    code, logged = run_json(tmp_path, capsys, "task", "show", "one", "--section", "Execution Log")
    assert code == 0
    rendered = MarkdownIt("commonmark").render(logged["data"]["body"])
    assert rendered.count(escape(reason)) == 1
    assert path.read_text().count("## Execution Log") == 1


def test_resume_keeps_handoff_and_exposes_separately_recorded_verification(tmp_path: Path, capsys) -> None:
    write_workspace(tmp_path)
    body = "## Handoff\nRelease is on hold.\n## Execution Log\nParser updated.\n## Verification\nParser tests passed.  \n\n"
    path = add_task(tmp_path, "release.md", task_text("release", status="blocked", body=body))
    code, selected = run_json(tmp_path, capsys, "task", "resume", "release")
    assert code == 0
    assert selected["data"]["handoff"] == "Release is on hold."
    assert selected["data"]["sections"] == ["Execution Log", "Verification"]
    code, verification = run_json(tmp_path, capsys, "task", "show", "release", "--section", "Verification")
    assert code == 0 and verification["data"]["body"] == "Parser tests passed.  "
    assert main(["--workspace-root", str(tmp_path), "task", "resume", "release", "--full"]) == 0
    assert capsys.readouterr().out == path.read_text()


def test_task_list_selects_status_across_document_locations(tmp_path: Path, capsys) -> None:
    write_workspace(tmp_path)
    add_task(tmp_path, "current.md", task_text("current", status="doing"))
    add_task(tmp_path, "completed.md", task_text("completed", status="done"))
    add_task(tmp_path, "custom.md", task_text("custom", status="waiting-for-user"))
    archive = tmp_path / "docs/archive/tasks"
    (archive / "history.md").write_text(task_text("history", status="done"))
    (archive / "revisited.md").write_text(task_text("revisited", status="todo"))
    (archive / "canceled.md").write_text(task_text("canceled", status="canceled"))

    code, current = run_json(tmp_path, capsys, "task", "list")
    assert code == 0
    assert {task["id"] for task in current["data"]["tasks"]} == {"current", "custom", "revisited"}
    code, completed = run_json(tmp_path, capsys, "task", "list", "--status", "done")
    assert code == 0
    assert {task["id"] for task in completed["data"]["tasks"]} == {"completed", "history"}
    code, all_tasks = run_json(tmp_path, capsys, "task", "list", "--all")
    assert code == 0
    assert {task["id"] for task in all_tasks["data"]["tasks"]} == {
        "current", "completed", "custom", "history", "revisited", "canceled",
    }

    code, resumed = run_json(tmp_path, capsys, "task", "resume")
    assert code == 0
    assert {task["id"] for task in resumed["data"]["candidates"]} == {"current", "revisited"}
    code, checked = run_json(tmp_path, capsys, "check")
    assert code == 0
    assert checked["data"]["task_count"] == 6


@pytest.mark.parametrize("separator", ["\x85", "\u2028", "\u2029"])
def test_created_task_metadata_round_trips_unicode_separators(tmp_path: Path, capsys, separator: str) -> None:
    title = f"Release{separator}notes"
    owner = f"Platform{separator}team"
    dependency = f"design{separator}review"
    code, created = run_json(
        tmp_path, capsys, "task", "create", title,
        "--owner", owner, "--depends-on", dependency,
    )
    assert code == 0
    task_id = created["data"]["task_id"]
    code, shown = run_json(tmp_path, capsys, "task", "show", task_id)
    assert code == 0
    assert shown["data"]["title"] == title
    assert shown["data"]["frontmatter"]["owner"] == owner
    assert shown["data"]["frontmatter"]["depends_on"] == [dependency]
    code, listed = run_json(tmp_path, capsys, "task", "list")
    assert code == 0
    assert [(task["id"], task["title"]) for task in listed["data"]["tasks"]] == [(task_id, title)]


def test_full_resume_preserves_repeated_handoffs_and_reports_the_ambiguity(tmp_path: Path, capsys) -> None:
    body = "## Handoff\nEarlier instruction.\n## Handoff\nCurrent instruction.  \n\n"
    path = add_task(tmp_path, "one.md", task_text("one", status="doing", body=body))
    original = path.read_bytes()
    code, compact = run_json(tmp_path, capsys, "task", "resume", "one")
    assert code == 2
    assert compact["problems"][0]["code"] == "duplicate_section"

    code, full = run_json(tmp_path, capsys, "task", "resume", "one", "--full")
    assert code == 0
    assert full["data"]["task"]["body"] == body
    assert full["data"]["task"]["frontmatter"]["id"] == "one"
    assert full["data"]["handoff"] is None
    assert full["warnings"][0]["code"] == "duplicate_section"

    assert main(["--workspace-root", str(tmp_path), "task", "resume", "one", "--full"]) == 0
    captured = capsys.readouterr()
    assert captured.out.encode() == original
    assert "duplicate_section" in captured.err
    assert path.read_bytes() == original


def test_starting_work_recalls_authored_knowledge_but_finish_does_not_publish_it(tmp_path: Path, capsys) -> None:
    root = ["--workspace-root", str(tmp_path)]

    def command(*parts):
        assert main([*root, *parts, "--json"]) == 0
        return json.loads(capsys.readouterr().out)["data"]

    previous = command("task", "create", "Snapshot recovery")
    command("task", "finish", previous["task_id"], "--summary", "Ran the snapshot recovery test.")
    assert command("knowledge", "status")["record_count"] == 0
    saved = command("knowledge", "add", "--claim", "Replay events above the snapshot watermark.")
    immediate = command("task", "create", "Snapshot recovery follow-up", "--start")
    pending = command("task", "create", "Check the snapshot watermark")
    assert "knowledge" not in pending
    started = command("task", "start", pending["task_id"])
    for result in (immediate, started, command("task", "resume", pending["task_id"])):
        found = result["knowledge"]["records"]
        assert [item["path"] for item in found] == [saved["record_path"]]
        assert found[0]["claim"] == saved["record"]["claim"]
