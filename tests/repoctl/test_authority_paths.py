from __future__ import annotations

import json
from pathlib import Path

from tests.repoctl.task_lifecycle_helpers import write_workspace
from tests.repoctl.workspace.test_check import run_json


def write_doc(root: Path, relative: str, text: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def write_settings(root: Path, settings: dict) -> None:
    (root / "docs").mkdir(parents=True, exist_ok=True)
    (root / "docs/repoctl.json").write_text(json.dumps(settings), encoding="utf-8")


def authority_warnings(payload: dict) -> list[dict]:
    return [item for item in payload["warnings"] if item["code"] == "authority_task_reference"]


def test_custom_authority_category_is_checked(tmp_path: Path, capsys) -> None:
    write_workspace(tmp_path)
    write_settings(tmp_path, {"authority_paths": ["docs/PRD.md", "docs/security"]})
    write_doc(tmp_path, "docs/PRD.md", "# PRD\n\nNo task link.\n")
    write_doc(tmp_path, "docs/security/policy.md", "# Security\n\nSee [Task](tasks/T-20261206120000Z.md).\n")
    write_doc(tmp_path, "docs/specs/spec.md", "# Spec\n\nSee [Task](tasks/T-20261206120000Z.md).\n")

    code, payload = run_json(tmp_path, capsys, "check")
    assert code == 0 and payload["ok"] is True
    warnings = authority_warnings(payload)
    assert [(item["path"], "line 3" in item["message"]) for item in warnings] == [("docs/security/policy.md", True)]


def test_absent_authority_paths_falls_back_to_legacy_categories(tmp_path: Path, capsys) -> None:
    write_workspace(tmp_path)
    for relative in ("docs/PRD.md", "docs/specs/a.md", "docs/architecture/b.md", "docs/adr/c.md", "docs/security/d.md"):
        write_doc(tmp_path, relative, "# Doc\n\n[Task](tasks/T-20261206120000Z.md)\n")

    for settings in (None, {"repositories": []}):
        if settings is None:
            (tmp_path / "docs/repoctl.json").unlink(missing_ok=True)
        else:
            write_settings(tmp_path, settings)
        code, payload = run_json(tmp_path, capsys, "check")
        assert code == 0 and payload["ok"] is True
        assert {item["path"] for item in authority_warnings(payload)} == {
            "docs/PRD.md", "docs/specs/a.md", "docs/architecture/b.md", "docs/adr/c.md",
        }


def test_invalid_authority_paths_are_reported_as_warnings(tmp_path: Path, capsys) -> None:
    write_workspace(tmp_path)
    write_settings(tmp_path, {"authority_paths": ["/etc/security", "../outside", "docs/missing", 123, ""]})
    code, payload = run_json(tmp_path, capsys, "check")
    assert code == 0 and payload["ok"] is True
    warnings = [item for item in payload["warnings"] if item["code"] == "authority_config_invalid"]
    assert len(warnings) == 5
    assert all(item["path"] == "docs/repoctl.json" for item in warnings)
    messages = " | ".join(item["message"] for item in warnings)
    assert "workspace-relative" in messages and "escapes the workspace" in messages
    assert "does not exist" in messages and "non-empty" in messages

    write_settings(tmp_path, {"authority_paths": "docs/PRD.md"})
    code, payload = run_json(tmp_path, capsys, "check")
    assert code == 0 and payload["ok"] is True
    assert [item["code"] for item in payload["warnings"]].count("authority_config_invalid") == 1

    (tmp_path / "docs/repoctl.json").write_text("{broken", encoding="utf-8")
    code, payload = run_json(tmp_path, capsys, "check")
    assert code == 2 and payload["problems"][0]["code"] == "invalid_repoctl_settings"


def test_overlapping_authority_paths_are_deduplicated(tmp_path: Path, capsys) -> None:
    write_workspace(tmp_path)
    write_settings(tmp_path, {"authority_paths": ["docs/specs", "docs/specs/security", "docs/specs/security/b.md"]})
    write_doc(tmp_path, "docs/specs/a.md", "# A\n\n[Task](tasks/T-20261206120000Z.md)\n")
    write_doc(tmp_path, "docs/specs/security/b.md", "# B\n\n[Task](tasks/T-20261206120000Z.md)\n")
    code, payload = run_json(tmp_path, capsys, "check")
    assert code == 0 and payload["ok"] is True
    warnings = authority_warnings(payload)
    assert sorted(item["path"] for item in warnings) == ["docs/specs/a.md", "docs/specs/security/b.md"]
    assert len(warnings) == 2


def test_template_sync_migrates_configured_authority_category(tmp_path: Path, capsys) -> None:
    from tests.repoctl.test_template_sync import make_template, old_workspace
    template = make_template(tmp_path)
    workspace = old_workspace(tmp_path / "ws")
    write_settings(workspace, {"authority_paths": ["docs/security"]})
    write_doc(
        workspace, "docs/security/policy.md",
        "# Security\n\nBody stays.\n\nSee [Policy Task](../tasks/T-20261206120000Z--active.md).\n",
    )
    code, payload = run_json(workspace, capsys, "template", "sync", "--from", str(template), "--apply")
    assert code == 0
    policy = (workspace / "docs/security/policy.md").read_text(encoding="utf-8")
    assert "Body stays." in policy and "tasks/" not in policy
    board = (workspace / "docs/BOARD.md").read_text(encoding="utf-8")
    assert "[Policy Task](tasks/T-20261206120000Z--active.md)" in board
    # Unconfigured legacy categories are no longer migrated when authority_paths is explicit.
    assert "tasks/" in (workspace / "docs/PRD.md").read_text(encoding="utf-8")


def test_task_id_inside_evidence_path_is_not_an_authority_reference(tmp_path: Path, capsys) -> None:
    write_workspace(tmp_path)
    write_settings(tmp_path, {"authority_paths": ["docs/security"]})
    write_doc(
        tmp_path, "docs/security/policy.md",
        "# Security\n\nSee [evidence](../repos/app/T-20261206120000Z-run/result.json).\n",
    )
    code, payload = run_json(tmp_path, capsys, "check")
    assert code == 0 and payload["ok"] is True
    assert authority_warnings(payload) == []
