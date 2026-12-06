from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from tests.repoctl.graph.test_graph_receipts import _receipt, _sha256_text
from tests.repoctl.task_lifecycle_helpers import (
    add_task,
    init_committed_product_repo,
    init_repo,
    task_text,
    write_workspace,
)
from tools.repoctl.cli import main
from tools.repoctl.markdown import find_section
from tools.repoctl.tasks import completion_receipt_artifact_for_task, load_tasks


def test_task_create_matches_existing_filename_contract(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, stdout=subprocess.DEVNULL)
    monkeypatch.setattr("tools.repoctl.cli.find_workspace_root", lambda: tmp_path)

    assert main(["task", "create", "--area", "backend", "--repo-ref", "repos", "--json", "Example Task"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["data"]["path"].startswith("docs/tasks/T-")
    assert payload["data"]["path"].endswith("--example-task.md")
    created = tmp_path / payload["data"]["path"]
    assert created.is_file()
    text = created.read_text(encoding="utf-8")
    assert f"id: {payload['data']['task_id']}" in text
    assert "YYYYMMDDTHHMMSSZ" not in text
    assert "## Work Area" in text
    assert "## Discovery" in text
    assert "## Verification" in text
    assert "## Handoff" in text
    assert "Repository: `main`" in text
    assert "Repo ref hint: `repos`" in text
    assert 'document_language: "en"' in text


def test_started_task_defaults_to_the_only_configured_repository(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    init_committed_product_repo(tmp_path / "repos", {"app.py": "value = 1\n"})
    monkeypatch.setattr("tools.repoctl.cli.find_workspace_root", lambda: tmp_path)

    assert main(["task", "create", "--start", "--slug", "change-app", "Change app", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    task = (tmp_path / payload["data"]["path"]).read_text(encoding="utf-8")
    state = json.loads(
        (tmp_path / "docs/tasks/.repoctl-state" / f"{payload['data']['task_id']}.json").read_text(encoding="utf-8")
    )
    assert 'repo_id: "main"' in task
    assert state["initial"]["repo_id"] == "main"
    assert state["initial"]["repo_path"] == "repos"
    assert payload["data"]["started"] is True
    assert payload["data"]["status"] == "doing"
    assert "status: doing" in task
    assert any(warning["code"] == "task_handoff_generated_template" for warning in payload["warnings"])
    assert payload["next_actions"][0]["kind"] == "discovery_input"
    assert payload["next_actions"][0]["priority"] == "required"
    assert "command" not in payload["next_actions"][0]
    assert payload["next_actions"][1] == {
        "label": "Replace the generated Handoff with task-specific restart instructions",
        "path": payload["data"]["path"],
        "source": "data.generated_handoff",
        "priority": "conditional",
    }


@pytest.mark.parametrize("language", ["en", "ko"])
@pytest.mark.parametrize("area,repo_id", [("backend", "main"), ("docs", "main"), ("docs", ""), ("ops", "")])
def test_generated_goal_and_scope_follow_the_task_contract(tmp_path: Path, monkeypatch, capsys, language: str, area: str, repo_id: str) -> None:
    write_workspace(tmp_path)
    init_committed_product_repo(tmp_path / "repos", {"app.py": "value = 1\n"})
    (tmp_path / "docs/repoctl.json").write_text(json.dumps({"document_language": language}), encoding="utf-8")
    template = tmp_path / "docs/tasks/TEMPLATE.md"
    authored_scope = "Keep original source filenames and preserve existing recordings.\n"
    template.write_text(template.read_text() + "\n## Scope\n\n" + authored_scope, encoding="utf-8")
    monkeypatch.setattr("tools.repoctl.cli.find_workspace_root", lambda: tmp_path)
    args = ["task", "create", "--start", "--area", area, "--slug", "contract-copy", "Contract copy", "--json"]
    if repo_id:
        args.extend(["--repo-id", repo_id])
    assert main(args) == 0
    payload = json.loads(capsys.readouterr().out)
    text = (tmp_path / payload["data"]["path"]).read_text(encoding="utf-8")
    goal_range = find_section(text, "Goal")
    scope_range = find_section(text, "Scope")
    goal = text[goal_range.body_start:goal_range.end]
    scope = text[scope_range.body_start:scope_range.end]
    assert "Contract copy" in goal
    assert "handoff" not in goal.lower()
    assert scope.strip() == authored_scope.strip()
    assert text.count("<!-- repoctl: generated-handoff -->") == 1
    assert f'repo_id: "{repo_id}"' in text
    if not repo_id:
        state = json.loads((tmp_path / "docs/tasks/.repoctl-state" / f"{payload['data']['task_id']}.json").read_text())
        assert not state["initial"].get("repo_id")
        # Uninterrupted root work can finish with the inactive generated placeholder.
        assert main(["task", "finish", payload["data"]["task_id"], "--json"]) == 0
        finished = json.loads(capsys.readouterr().out)
        assert finished["data"]["status"] == "done"


def test_task_create_rejects_invalid_document_language_config(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    (tmp_path / "docs/repoctl.json").write_text('{"document_language":"kr"}\n', encoding="utf-8")
    monkeypatch.setattr("tools.repoctl.cli.find_workspace_root", lambda: tmp_path)

    assert main(["task", "create", "--slug", "bad-language", "Bad Language", "--json"]) == 2

    payload = json.loads(capsys.readouterr().out)
    assert payload["problems"][0]["code"] == "invalid_document_language"


def test_task_create_registers_board_plain_path(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    monkeypatch.setattr("tools.repoctl.cli.find_workspace_root", lambda: tmp_path)

    board_path = tmp_path / "docs/BOARD.md"
    authored = board_path.read_text().replace("## Board\n", "## Board\n\nTriage note for the owner.\n<!-- Keep this comment. -->\n")
    board_path.write_text(authored)
    assert main(["task", "create", "--slug", "plain-path", "--area", "docs", "--start", "Plain Path", "--json"]) == 0

    data = json.loads(capsys.readouterr().out)["data"]
    path = data["path"]
    board = board_path.read_text(encoding="utf-8")
    assert f"- {path}\n" in board
    assert "status" not in board.split("## Board", 1)[1].split("## Backlog", 1)[0]
    assert board.replace(f"- {path}\n", "") == authored
    assert main(["task", "finish", data["task_id"], "--json"]) == 0
    assert board_path.read_text() == authored


def test_task_create_rejects_multiline_title(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    monkeypatch.setattr("tools.repoctl.cli.find_workspace_root", lambda: tmp_path)

    assert main(["task", "create", "--slug", "bad-title", "Bad\nTitle", "--json"]) == 2

    payload = json.loads(capsys.readouterr().out)
    assert payload["problems"][0]["code"] == "invalid_title"


def test_task_create_rejects_invalid_area_and_repo_ref_combinations(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    monkeypatch.setattr("tools.repoctl.cli.find_workspace_root", lambda: tmp_path)

    assert main(["task", "create", "--area", "app", "--slug", "memo-cli", "Memo CLI", "--json"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["problems"][0]["code"] == "invalid_area"

    assert main(["task", "create", "--area", "docs", "--repo-ref", "repos", "--slug", "memo-cli", "Memo CLI", "--json"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["problems"][0]["code"] == "repo_ref_non_repo_area"

    assert main(["task", "create", "--area", "ops", "--repo-ref", "root", "--slug", "memo-cli", "Memo CLI", "--json"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["problems"][0]["code"] == "invalid_repo_ref"


def test_task_create_with_backlog_id_removes_raw_block_without_parsing_it(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, stdout=subprocess.DEVNULL)
    monkeypatch.setattr("tools.repoctl.cli.find_workspace_root", lambda: tmp_path)
    assert main(["backlog", "add", "Add discount support", "--json"]) == 0
    backlog_id = json.loads(capsys.readouterr().out)["data"]["item"]["id"]

    assert main(["task", "create", "--backlog-id", backlog_id, "--slug", "discount-support", "--area", "backend", "--repo-id", "main", "Add discount support", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    task = (tmp_path / payload["data"]["path"]).read_text(encoding="utf-8")
    board = (tmp_path / "docs/BOARD.md").read_text(encoding="utf-8")
    assert payload["data"]["backlog_removed"] is True
    assert payload["data"]["backlog_id"] == backlog_id
    assert "Add discount support" not in board.split("## Backlog", 1)[1]
    assert f"- {payload['data']['path']}" in board.split("## Board", 1)[1].split("## Backlog", 1)[0]
    assert "area: \"backend\"" in task
    assert f"- Backlog origin: `{backlog_id}`" in task


def test_task_create_with_backlog_id_requires_explicit_promotion_fields(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, stdout=subprocess.DEVNULL)
    monkeypatch.setattr("tools.repoctl.cli.find_workspace_root", lambda: tmp_path)
    assert main(["backlog", "add", "Add discount support", "--json"]) == 0
    backlog_id = json.loads(capsys.readouterr().out)["data"]["item"]["id"]

    assert main(["task", "create", "--backlog-id", backlog_id, "--area", "backend", "--repo-ref", "repos", "Add discount support", "--json"]) == 2
    missing_slug = json.loads(capsys.readouterr().out)
    assert missing_slug["problems"][0]["code"] == "missing_slug"

    assert main(["task", "create", "--backlog-id", backlog_id, "--slug", "discount-support", "Add discount support", "--json"]) == 2
    missing_area = json.loads(capsys.readouterr().out)
    assert missing_area["problems"][0]["code"] == "missing_area"

    assert main(["task", "create", "--backlog-id", backlog_id, "--slug", "discount-support", "--area", "backend", "Add discount support", "--json"]) == 0
    promoted = json.loads(capsys.readouterr().out)
    task = (tmp_path / promoted["data"]["path"]).read_text(encoding="utf-8")
    assert 'repo_id: "main"' in task
    assert 'repo_ref: ""' in task
    assert "Add discount support" not in (tmp_path / "docs/BOARD.md").read_text(encoding="utf-8")


def test_task_create_rolls_back_task_file_when_board_write_fails(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, stdout=subprocess.DEVNULL)
    monkeypatch.setattr("tools.repoctl.cli.find_workspace_root", lambda: tmp_path)
    assert main(["backlog", "add", "Add discount support", "--json"]) == 0
    backlog_id = json.loads(capsys.readouterr().out)["data"]["item"]["id"]

    real_atomic_write = __import__("tools.repoctl.cli", fromlist=["atomic_write"]).atomic_write

    def fail_board_write(path: Path, text: str) -> None:
        if path.name == "BOARD.md":
            raise OSError("simulated board write failure")
        real_atomic_write(path, text)

    monkeypatch.setattr("tools.repoctl.cli.atomic_write", fail_board_write)

    assert main(["task", "create", "--backlog-id", backlog_id, "--slug", "discount-support", "--area", "backend", "--repo-id", "main", "Add discount support", "--json"]) == 2

    payload = json.loads(capsys.readouterr().out)
    assert payload["problems"][0]["code"] == "io_error"
    assert not list((tmp_path / "docs/tasks").glob("T-*--discount-support.md"))
    assert "Add discount support" in (tmp_path / "docs/BOARD.md").read_text(encoding="utf-8")


def test_task_create_start_rolls_back_task_board_and_backlog_when_start_fails(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    repo = tmp_path / "repos"
    repo.mkdir()
    init_repo(repo)
    (repo / "dirty.py").write_text("print('dirty')\n", encoding="utf-8")
    monkeypatch.setattr("tools.repoctl.cli.find_workspace_root", lambda: tmp_path)
    assert main(["backlog", "add", "Add discount support", "--json"]) == 0
    backlog_id = json.loads(capsys.readouterr().out)["data"]["item"]["id"]
    board_before = (tmp_path / "docs/BOARD.md").read_text(encoding="utf-8")

    assert main(["task", "create", "--backlog-id", backlog_id, "--slug", "discount-support", "--area", "repo", "--repo-id", "main", "--start", "Add discount support", "--json"]) == 2

    payload = json.loads(capsys.readouterr().out)
    assert payload["problems"][0]["code"] == "repo_dirty"
    assert not list((tmp_path / "docs/tasks").glob("T-*--discount-support.md"))
    assert (tmp_path / "docs/BOARD.md").read_text(encoding="utf-8") == board_before


def test_task_create_validates_board_before_writing_task_file(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    (tmp_path / "docs/BOARD.md").write_text("# BOARD\n\n## Backlog\n", encoding="utf-8")
    monkeypatch.setattr("tools.repoctl.cli.find_workspace_root", lambda: tmp_path)

    assert main(["task", "create", "--slug", "bad-board", "Bad Board", "--json"]) == 2

    payload = json.loads(capsys.readouterr().out)
    assert payload["problems"][0]["code"] == "missing_section"
    assert not list((tmp_path / "docs/tasks").glob("T-*--bad-board.md"))

def test_task_create_parent_uses_parent_template(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    template = tmp_path / "docs/tasks/PARENT_TEMPLATE.md"
    authored_scope = "Integrate the existing importer without changing input data."
    authored_decision = "Keep the importer output compatible with the existing consumer."
    template_text = template.read_text().replace("- List concrete deliverables", authored_scope).replace("- Decision 1", authored_decision)
    optional = find_section(template_text, "Integration Done When")
    template.write_text(template_text[:optional.start] + template_text[optional.end:], encoding="utf-8")
    monkeypatch.setattr("tools.repoctl.cli.find_workspace_root", lambda: tmp_path)

    assert main(["task", "create", "--type", "parent", "--slug", "parent-task", "Parent Task", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    text = (tmp_path / payload["data"]["path"]).read_text(encoding="utf-8")
    assert "## Live Child Tasks" in text
    assert authored_decision in text
    assert "## Integration Done When" not in text
    scope = find_section(text, "In Scope")
    assert authored_scope in text[scope.body_start:scope.end]
    assert "## Out of Scope" not in text
    assert "## Plan" not in text
    assert 'parent: ""' in text
    assert "T-YYYYMMDDHHMMSSZ--child-task.md" not in text
    assert "Child tasks are discovered from child frontmatter" in text


def test_task_create_rejects_repo_scoped_parent(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    monkeypatch.setattr("tools.repoctl.cli.find_workspace_root", lambda: tmp_path)

    assert main(["task", "create", "--type", "parent", "--area", "backend", "--slug", "repo-parent", "Repo Parent", "--json"]) == 2

    payload = json.loads(capsys.readouterr().out)
    assert payload["problems"][0]["code"] == "parent_repo_scope_forbidden"


def test_task_create_rejects_missing_parent(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    monkeypatch.setattr("tools.repoctl.cli.find_workspace_root", lambda: tmp_path)

    assert main(["task", "create", "--parent", "T-20260609184046Z", "Child", "--json"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["problems"][0]["code"] == "parent_task_not_found"


def test_task_create_follow_up_keeps_completed_task_immutable(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    previous_id = "T-20260609184046Z"
    previous_path = tmp_path / f"docs/archive/tasks/{previous_id}--completed.md"
    previous_text = task_text(previous_id, status="done")
    previous_path.write_text(previous_text, encoding="utf-8")
    locator = tmp_path / f"docs/tasks/.repoctl-state/archive/{previous_id}.json"
    locator.parent.mkdir(parents=True, exist_ok=True)
    locator.write_text(
        json.dumps(
            {
                "schema": "repoctl.task.archive",
                "schema_version": 1,
                "task_id": previous_id,
                "task_path": previous_path.relative_to(tmp_path).as_posix(),
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("tools.repoctl.cli.find_workspace_root", lambda: tmp_path)

    assert main(["task", "create", "--follow-up-of", previous_id, "--slug", "completed-follow-up", "Completed follow-up", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    created = (tmp_path / payload["data"]["path"]).read_text(encoding="utf-8")
    assert payload["data"]["task_id"] != previous_id
    assert f'follow_up_of: "{previous_id}"' in created
    assert f"- Follow-up of: `{previous_id}`" in created
    assert previous_path.read_text(encoding="utf-8") == previous_text


@pytest.mark.parametrize("damage", ["", "hash_mismatch", "ambiguous", "symlink", "invalid_locator"])
def test_noncanonical_archive_without_locator_never_resolves_as_current(
    tmp_path: Path, monkeypatch, capsys, damage: str,
) -> None:
    write_workspace(tmp_path)
    previous_id = "T-20260712114850Z"
    filename = f"{previous_id}--implement-profile-reset-room-delete.md"
    previous = tmp_path / "docs/archive/tasks" / filename
    previous.write_text(task_text(previous_id, status="done"), encoding="utf-8")
    receipt = tmp_path / f"docs/tasks/.repoctl-state/completions/{previous_id}.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text(json.dumps(_receipt(
        previous_id, repo_id="main", task_path=f"docs/tasks/{filename}",
        content_sha256=_sha256_text(previous.read_text(encoding="utf-8")), changed_entries=[],
    )) + "\n", encoding="utf-8")
    locator = tmp_path / f"docs/tasks/.repoctl-state/archive/{previous_id}.json"
    if damage == "hash_mismatch":
        previous.write_text(previous.read_text(encoding="utf-8") + "changed\n", encoding="utf-8")
    elif damage == "ambiguous":
        previous.with_name(f"{previous_id}--other.md").write_bytes(previous.read_bytes())
    elif damage == "symlink":
        outside = tmp_path / "outside.md"
        previous.rename(outside)
        previous.symlink_to(outside)
    elif damage == "invalid_locator":
        locator.parent.mkdir(parents=True)
        locator.write_text("{}\n", encoding="utf-8")
    protected = {path: path.read_bytes() for path in [previous, receipt, tmp_path / "docs/BOARD.md"]}
    monkeypatch.setattr("tools.repoctl.cli.find_workspace_root", lambda: tmp_path)

    assert main(["task", "show", previous_id, "--json"]) == 2
    shown = json.loads(capsys.readouterr().out)
    assert shown["problems"][0]["code"] == "task_not_found"
    assert all(path.read_bytes() == raw for path, raw in protected.items())
    assert locator.exists() == (damage == "invalid_locator")

    assert main([
        "task", "create", "--follow-up-of", previous_id, "--area", "docs",
        "--slug", "follow-up", "Follow-up", "--json",
    ]) == 2
    created = json.loads(capsys.readouterr().out)
    assert created["problems"][0]["code"] == "task_not_found"
    assert (tmp_path / "docs/BOARD.md").read_bytes() == protected[tmp_path / "docs/BOARD.md"]
    assert not list((tmp_path / "docs/tasks").glob("T-*.md"))
    assert previous.read_bytes() == protected[previous]
    assert receipt.read_bytes() == protected[receipt]
    assert locator.exists() == (damage == "invalid_locator")


def test_check_loads_only_the_transitive_archived_follow_up_chain(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    ancestor_id = "T-20260609184044Z"
    previous_id = "T-20260609184045Z"
    current_id = "T-20260609184046Z"

    def archive(task_id: str, text: str, slug: str) -> None:
        task_path = tmp_path / f"docs/archive/tasks/{task_id}--{slug}.md"
        task_path.write_text(text, encoding="utf-8")
        locator = tmp_path / f"docs/tasks/.repoctl-state/archive/{task_id}.json"
        locator.parent.mkdir(parents=True, exist_ok=True)
        locator.write_text(
            json.dumps(
                {
                    "schema": "repoctl.task.archive",
                    "schema_version": 1,
                    "task_id": task_id,
                    "task_path": task_path.relative_to(tmp_path).as_posix(),
                },
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )

    archive(ancestor_id, task_text(ancestor_id, status="done"), "ancestor")
    archive(
        previous_id,
        task_text(previous_id, status="done").replace(
            "depends_on: []",
            f'follow_up_of: "{ancestor_id}"\ndepends_on: []',
        ),
        "previous",
    )
    current = task_text(current_id).replace(
        "depends_on: []",
        f'follow_up_of: "{previous_id}"\ndepends_on: []',
    )
    add_task(tmp_path, f"{current_id}--current.md", current)
    (tmp_path / "docs/BOARD.md").write_text(
        f"# BOARD\n\n## Board\n\n- docs/tasks/{current_id}--current.md\n\n## Backlog\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("tools.repoctl.cli.find_workspace_root", lambda: tmp_path)

    assert main(["check", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert not any(problem["code"] == "missing_follow_up_task" for problem in payload["problems"])


def test_task_create_rejects_non_ascii_title_without_slug(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    monkeypatch.setattr("tools.repoctl.cli.find_workspace_root", lambda: tmp_path)

    assert main(["task", "create", "한글 제목", "--json"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["problems"][0]["code"] == "missing_slug"


def test_repo_scoped_task_create_reports_structured_discovery_next_action(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    init_repo(tmp_path / "repos")
    monkeypatch.setattr("tools.repoctl.cli.find_workspace_root", lambda: tmp_path)

    assert main(["task", "create", "--area", "repo", "--repo-id", "main", "--slug", "repo-work", "Repo Work", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["next_actions"][-1]["kind"] == "discovery_input"
    assert "command" not in payload["next_actions"][-1]
    assert payload["next_actions"][-1]["path"] == payload["data"]["path"]
    assert payload["next_actions"][-1]["source"] == f"{payload['data']['path']}#Discovery"


def test_task_create_rejects_invalid_parent_id(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    monkeypatch.setattr("tools.repoctl.cli.find_workspace_root", lambda: tmp_path)

    assert main(["task", "create", "--parent", "bad", "Child", "--json"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["problems"][0]["code"] == "invalid_parent_id"


def test_task_create_rejects_non_parent_parent_target(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    add_task(tmp_path, "T-20260609184046Z--alpha.md", task_text("T-20260609184046Z", status="todo"))
    monkeypatch.setattr("tools.repoctl.cli.find_workspace_root", lambda: tmp_path)

    assert main(["task", "create", "--parent", "T-20260609184046Z", "Child", "--json"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["problems"][0]["code"] == "parent_target_not_coordinator"
