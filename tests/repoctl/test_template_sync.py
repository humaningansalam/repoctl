from __future__ import annotations

import json
from pathlib import Path

from tests.repoctl.task_lifecycle_helpers import init_repo, task_text, write_workspace
from tests.repoctl.workspace.test_check import run_json


def make_template(root: Path) -> Path:
    template = root / "template"
    files = {
        "AGENTS.md": "# Working in this project\n\nNew template guidance.\n",
        "CLAUDE.md": "@AGENTS.md\n",
        ".cursor/rules/00-agent-os.mdc": "---\nalwaysApply: true\n---\n\nRead AGENTS.md.\n",
        "docs/README.md": "# Workspace documents\n\nNew map.\n",
        "docs/BOARD.md": "# Work Overview\n\nTemplate board format.\n",
        "docs/tasks/README.md": "# Tasks\n\nNew task guide.\n",
        "docs/knowledge/README.md": "# Knowledge\n\nNew knowledge guide.\n",
        "docs/workflows/README.md": "# Workflows\n\nNew workflow guide.\n",
        "docs/workflows/code-navigation.md": "# Code navigation\n\nNew navigation guide.\n",
        "docs/specs/README.md": "# Specifications\n\nNew spec guide.\n",
        "docs/adr/README.md": "# Decisions\n\nNew ADR guide.\n",
        "docs/archive/README.md": "# Archive\n\nNew archive guide.\n",
        "docs/evidence/README.md": "# Evidence\n\nNew evidence guide.\n",
        "docs/research/README.md": "# Research\n\nNew research guide.\n",
        "repos/README.md": "# Product repositories\n\nNew repository guide.\n",
    }
    contract = {
        "schema": "agent-handoff-template.contract",
        "version": "9.9.9",
        "repoctl": ">=2.2.0,<3.0.0",
        "owned_paths": [*files, "docs/template-contract.json"],
    }
    files["docs/template-contract.json"] = json.dumps(contract, indent=2) + "\n"
    for relative, text in files.items():
        path = template / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return template


def old_workspace(root: Path) -> Path:
    write_workspace(root)
    (root / "AGENTS.md").write_text("# Hybrid old instructions\n\nOld agent text.\n", encoding="utf-8")
    (root / "docs/README.md").write_text("# Old map\n", encoding="utf-8")
    (root / "docs/tasks/README.md").write_text("# Old tasks guide\n", encoding="utf-8")
    (root / "docs/knowledge").mkdir(parents=True, exist_ok=True)
    (root / "docs/knowledge/README.md").write_text("# Old knowledge guide\n", encoding="utf-8")
    (root / "docs/BOARD.md").write_text(
        "# Current work\n\n## Project board\n\n- [Keep this entry](tasks/T-20261206120000Z--keep.md)\n",
        encoding="utf-8",
    )
    (root / "docs/PRD.md").write_text(
        "# PRD\n\nBody requirement text stays.\n\n"
        "Implemented by [Task](tasks/T-20261206120000Z--active.md).\n\n"
        "Old history [Archived](archive/tasks/T-20260101000000Z--old.md).\n",
        encoding="utf-8",
    )
    spec = root / "docs/specs/product.md"
    spec.parent.mkdir(parents=True, exist_ok=True)
    spec.write_text(
        "# Spec\n\nNormative requirement R1 stays.\n\nSee [Work](../tasks/T-20261206120000Z--active.md).\n",
        encoding="utf-8",
    )
    adr = root / "docs/adr/0001-decision.md"
    adr.parent.mkdir(parents=True, exist_ok=True)
    adr.write_text(
        "# ADR\n\nDecision stays. Task T-20261206120000Z tracked it.\n", encoding="utf-8"
    )
    task = root / "docs/tasks/T-20261206120000Z--active.md"
    task.parent.mkdir(parents=True, exist_ok=True)
    task.write_text(task_text("T-20261206120000Z", status="doing", body="## Handoff\n\nKeep me.\n"), encoding="utf-8")
    record = root / "docs/knowledge/record.md"
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text("---\nid: K-old\nstatus: active\n---\n\nKeep this knowledge.\n", encoding="utf-8")
    (root / "docs/template-contract.json").write_text(
        '{"schema":"agent-handoff-template.contract","version":"1.0.0"}\n', encoding="utf-8"
    )
    return root


def test_template_sync_dry_run_is_default_and_writes_nothing(tmp_path: Path, capsys) -> None:
    template = make_template(tmp_path)
    workspace = old_workspace(tmp_path / "ws")
    before = {
        path.relative_to(workspace).as_posix(): path.read_bytes()
        for path in workspace.rglob("*") if path.is_file()
        and not path.is_relative_to(workspace / ".repoctl-state/locks")
    }
    code, payload = run_json(workspace, capsys, "template", "sync", "--from", str(template), "--dry-run")
    assert code == 0
    data = payload["data"]
    assert data["dry_run"] is True
    assert data["template"]["version"] == "9.9.9"
    changed = {item["path"] for item in data["changes"]}
    assert {"AGENTS.md", "docs/tasks/README.md", "docs/PRD.md", "docs/BOARD.md"} <= changed
    assert data["migrated"]["active_task_links"]
    assert data["migrated"]["archived_task_links"]
    after = {
        path.relative_to(workspace).as_posix(): path.read_bytes()
        for path in workspace.rglob("*") if path.is_file()
        and not path.is_relative_to(workspace / ".repoctl-state/locks")
    }
    assert before == after


def test_template_sync_force_updates_owned_files_and_migrates_authority_links(tmp_path: Path, capsys) -> None:
    template = make_template(tmp_path)
    workspace = old_workspace(tmp_path / "ws")
    task_before = (workspace / "docs/tasks/T-20261206120000Z--active.md").read_bytes()
    knowledge_before = (workspace / "docs/knowledge/record.md").read_bytes()
    prd_body = "Body requirement text stays."
    spec_body = "Normative requirement R1 stays."
    adr_body = "Decision stays."

    code, payload = run_json(workspace, capsys, "template", "sync", "--from", str(template), "--apply")
    assert code == 0
    data = payload["data"]
    assert data["dry_run"] is False
    assert (workspace / "AGENTS.md").read_text() == "# Working in this project\n\nNew template guidance.\n"
    assert (workspace / "docs/tasks/README.md").read_text() == "# Tasks\n\nNew task guide.\n"
    assert (workspace / "docs/template-contract.json").read_text() == (template / "docs/template-contract.json").read_text()
    assert (workspace / "docs/tasks/T-20261206120000Z--active.md").read_bytes() == task_before
    assert (workspace / "docs/knowledge/record.md").read_bytes() == knowledge_before

    prd = (workspace / "docs/PRD.md").read_text()
    assert prd_body in prd and "tasks/" not in prd.split("## Provenance")[0]
    assert "T-20261206120000Z" not in prd.split("## Provenance")[0]
    assert "## Provenance" in prd
    assert "[Archived](archive/tasks/T-20260101000000Z--old.md)" in prd.split("## Provenance", 1)[1]

    spec = (workspace / "docs/specs/product.md").read_text()
    assert spec_body in spec and "tasks/" not in spec
    adr = (workspace / "docs/adr/0001-decision.md").read_text()
    assert adr_body in adr and "T-20261206120000Z" not in adr

    board = (workspace / "docs/BOARD.md").read_text()
    assert board.startswith("# Work Overview\n\nTemplate board format.\n")
    assert "[Keep this entry](tasks/T-20261206120000Z--keep.md)" in board
    assert "[Task](tasks/T-20261206120000Z--active.md)" in board
    assert "## Backlog" in board

    second_code, second = run_json(workspace, capsys, "template", "sync", "--from", str(template), "--dry-run")
    assert second_code == 0
    assert second["data"]["changed_count"] == 0
    assert second["data"]["migrated"]["active_task_links"] == []


def test_template_sync_preserves_direct_layout_product_readme(tmp_path: Path, capsys) -> None:
    template = make_template(tmp_path)
    workspace = old_workspace(tmp_path / "ws")
    product = workspace / "repos"
    init_repo(product)
    product_readme = product / "README.md"
    product_readme.write_text("# Product\n\nProduct-owned README.\n", encoding="utf-8")

    code, payload = run_json(workspace, capsys, "template", "sync", "--from", str(template), "--apply")
    assert code == 0
    assert (workspace / "AGENTS.md").read_text() == "# Working in this project\n\nNew template guidance.\n"
    assert product_readme.read_text() == "# Product\n\nProduct-owned README.\n"
    assert "repos/README.md" not in {item["path"] for item in payload["data"]["changes"]}

    rerun_code, rerun = run_json(workspace, capsys, "template", "sync", "--from", str(template), "--dry-run")
    assert rerun_code == 0
    assert rerun["data"]["changed_count"] == 0
    assert product_readme.read_text() == "# Product\n\nProduct-owned README.\n"


def test_template_sync_rejects_missing_or_invalid_contract(tmp_path: Path, capsys) -> None:
    template = tmp_path / "template"
    template.mkdir()
    workspace = old_workspace(tmp_path / "ws")
    code, payload = run_json(workspace, capsys, "template", "sync", "--from", str(template))
    assert code == 2 and payload["problems"][0]["code"] == "template_contract_missing"
    (template / "docs").mkdir()
    (template / "docs/template-contract.json").write_text('{"schema":"wrong"}')
    code, payload = run_json(workspace, capsys, "template", "sync", "--from", str(template))
    assert code == 2 and payload["problems"][0]["code"] == "template_contract_invalid"
    code, payload = run_json(workspace, capsys, "template", "sync", "--from", str(tmp_path / "missing"))
    assert code == 2 and payload["problems"][0]["code"] == "template_source_missing"


def test_template_sync_board_without_sections_keeps_project_table(tmp_path: Path, capsys) -> None:
    template = make_template(tmp_path)
    workspace = old_workspace(tmp_path / "ws")
    board_path = workspace / "docs/BOARD.md"
    project_table = "# BOARD\n\nProject preamble.\n\n| Task | Outcome |\n| --- | --- |\n| [One](tasks/one.md) | Keep |\n"
    board_path.write_text(project_table, encoding="utf-8")
    assert run_json(workspace, capsys, "template", "sync", "--from", str(template), "--apply")[0] == 0
    applied = board_path.read_text(encoding="utf-8")
    assert "Project preamble." in applied and "| [One](tasks/one.md) | Keep |" in applied
    assert applied.startswith("# Work Overview\n\nTemplate board format.\n")
    assert applied.count("Template board format.") == 1
    before = board_path.read_bytes()
    code, payload = run_json(workspace, capsys, "template", "sync", "--from", str(template), "--dry-run")
    assert code == 0 and payload["data"]["changed_count"] == 0
    assert board_path.read_bytes() == before


def test_template_sync_board_preamble_and_backlog_survive_rerun(tmp_path: Path, capsys) -> None:
    template = make_template(tmp_path)
    workspace = old_workspace(tmp_path / "ws")
    board_path = workspace / "docs/BOARD.md"
    board_path.write_text(
        "# Current work\n\nProject preamble stays.\n\n## Backlog\n\n- Keep this backlog item\n",
        encoding="utf-8",
    )
    assert run_json(workspace, capsys, "template", "sync", "--from", str(template), "--apply")[0] == 0
    applied = board_path.read_text(encoding="utf-8")
    assert "Project preamble stays." in applied
    assert "## Backlog\n\n- Keep this backlog item" in applied
    assert applied.startswith("# Work Overview\n\nTemplate board format.\n")
    before = board_path.read_bytes()
    code, payload = run_json(workspace, capsys, "template", "sync", "--from", str(template), "--dry-run")
    assert code == 0 and payload["data"]["changed_count"] == 0
    assert board_path.read_bytes() == before


def test_template_sync_already_current_board_is_idempotent(tmp_path: Path, capsys) -> None:
    template = make_template(tmp_path)
    workspace = old_workspace(tmp_path / "ws")
    board_path = workspace / "docs/BOARD.md"
    board_path.write_text(
        "# Work Overview\n\nTemplate board format.\n\n## Project\n\n- Keep project entry\n",
        encoding="utf-8",
    )
    assert run_json(workspace, capsys, "template", "sync", "--from", str(template), "--apply")[0] == 0
    applied = board_path.read_text(encoding="utf-8")
    assert applied.count("Template board format.") == 1
    assert "## Project\n\n- Keep project entry" in applied
    before_rerun = board_path.read_bytes()
    code, payload = run_json(workspace, capsys, "template", "sync", "--from", str(template), "--dry-run")
    assert code == 0 and payload["data"]["changed_count"] == 0
    assert board_path.read_bytes() == before_rerun
