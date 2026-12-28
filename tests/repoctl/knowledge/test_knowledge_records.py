from __future__ import annotations

import hashlib
import json
from pathlib import Path

from tools.repoctl.knowledge_records import (
    add_knowledge_record,
    query_knowledge_records,
    knowledge_status,
    show_knowledge_record,
    check_knowledge_records,
)


def add(
    root: Path,
    claim: str,
    *,
    source: str = "repos/source.py",
    replaces: list[str] | None = None,
) -> dict:
    data, problems, warnings = add_knowledge_record(
        root,
        repo_id="main",
        kind="decision",
        claim=claim,
        reason="Explains the design choice",
        sources=[source],
        replaces=replaces,
    )
    assert not problems and not warnings
    return data["record"]


def test_claim_text_and_source_bytes_are_preserved(
    tmp_path: Path,
) -> None:
    (tmp_path / "repos").mkdir()
    content = b"value = 42\r\n"
    (tmp_path / "repos/source.py").write_bytes(content)
    claim = "같은 결제 요청은 저장된 결과를 반환한다. 재시도는 추가 결제를 생성하지 않는다."
    record = add(tmp_path, claim)
    assert record["claim"] == claim
    assert (
        record["source_refs"][0]["content_sha256"]
        == "sha256:" + hashlib.sha256(content).hexdigest()
    )
    data, problems, warnings = query_knowledge_records(
        tmp_path, repo_id="main", query="결제 요청"
    )
    assert not problems and not warnings
    assert data["results"][0]["record"]["source_statuses"][0]["status"] == "unchanged"


def test_query_observes_only_selected_sources_and_status_reads_records(
    tmp_path: Path, monkeypatch
) -> None:
    (tmp_path / "repos").mkdir()
    for index in range(3):
        (tmp_path / f"repos/source{index}.py").write_text(f"value = {index}\n")
        add(tmp_path, f"decision{index}", source=f"repos/source{index}.py")
    original = Path.open
    observed: list[str] = []

    def read(path: Path, *args, **kwargs):
        if path.parent == tmp_path / "repos":
            observed.append(path.name)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", read)
    assert knowledge_status(tmp_path, repo_id="main")["record_count"] == 3
    assert observed == []
    data, problems, warnings = query_knowledge_records(
        tmp_path, repo_id="main", query="decision1", limit=1
    )
    assert not problems and not warnings
    assert data["result_count"] == 1 and data["matched_count"] == 1
    assert data["results"][0]["exact_match"] is True
    assert data["results"][0]["matched_terms"] == ["decision1"]
    assert observed == ["source1.py"]

    counts, problems, warnings = query_knowledge_records(
        tmp_path, repo_id="main", query="decision", limit=0
    )
    assert not problems and not warnings
    assert counts["matched_count"] == 3 and counts["result_count"] == 0
    assert counts["results"] == []
    assert observed == ["source1.py"]

    all_matches, problems, warnings = query_knowledge_records(
        tmp_path, repo_id="main", query="decision", limit=-1
    )
    assert not problems and not warnings
    assert all_matches["matched_count"] == all_matches["result_count"] == 3
    assert all_matches["truncated"] is False
    assert len(observed[1:]) == 3
    assert set(observed[1:]) == {"source0.py", "source1.py", "source2.py"}


def test_symbol_only_query_matches_the_literal_symbol(tmp_path: Path) -> None:
    for claim in ("Deploy ✅", "Unrelated decision"):
        _data, problems, _warnings = add_knowledge_record(tmp_path, repo_id="", claim=claim)
        assert not problems
    result, _, _ = query_knowledge_records(tmp_path, repo_id="", query="✅")
    assert [(entry["record"]["claim"], entry["matched_terms"]) for entry in result["results"]] == [
        ("Deploy ✅", ["✅"]),
    ]
    missing, _, _ = query_knowledge_records(tmp_path, repo_id="", query="💡-✅")
    assert missing["matched_count"] == 0
    unfiltered, _, _ = query_knowledge_records(tmp_path, repo_id="", query=" ")
    assert unfiltered["matched_count"] == 2


def test_missing_source_is_reported_without_automatic_relocation(
    tmp_path: Path,
) -> None:
    (tmp_path / "repos").mkdir()
    original = tmp_path / "repos/source.py"
    original.write_text("value = 42\n")
    record = add(tmp_path, "Stable source location")
    original.rename(tmp_path / "repos/moved.py")
    data, problems = show_knowledge_record(
        tmp_path, repo_id="main", record_id=record["id"]
    )
    assert not problems
    resolution = data["record"]["source_statuses"][0]
    assert resolution["status"] == "missing"
    assert resolution["path"] == "repos/source.py"


def test_replacement_removes_replaced_record_and_keeps_only_current_tree(
    tmp_path: Path,
) -> None:
    (tmp_path / "repos").mkdir()
    (tmp_path / "repos/source.py").write_text("value = 42\n")
    first = add(tmp_path, "original cache decision")
    first_path = tmp_path / "docs/knowledge/records" / f"{first['id']}.json"
    assert first_path.exists()
    second = add(tmp_path, "replacement cache decision", replaces=[first["id"]])
    assert not first_path.exists()
    data, _, _ = query_knowledge_records(tmp_path, repo_id="main", query="cache")
    assert [item["record"]["id"] for item in data["results"]] == [second["id"]]
    assert not (tmp_path / "docs/knowledge/events").exists()
    assert [p.name for p in (tmp_path / "docs/knowledge/records").glob("*.json")] == [f"{second['id']}.json"]


def test_check_limits_source_drift_to_current_knowledge_by_default(tmp_path: Path) -> None:
    (tmp_path / "repos").mkdir()
    (tmp_path / "repos/source.py").write_text("retired")
    old = add(tmp_path, "The old retention window.")
    (tmp_path / "repos/source.py").write_text("current")
    new = add(tmp_path, "The current retention window.", replaces=[old["id"]])
    active, problems = check_knowledge_records(tmp_path, repo_id="main")
    assert not problems and [r["id"] for r in active["records"]] == [new["id"]]
    assert [p.name for p in (tmp_path / "docs/knowledge/records").glob("*.json")] == [f"{new['id']}.json"]


def test_unrelated_malformed_record_does_not_hide_or_block_selected_records(
    tmp_path: Path,
) -> None:
    (tmp_path / "repos").mkdir()
    (tmp_path / "repos/source.py").write_text("value = 1\n")
    record = add(tmp_path, "valid decision")
    broken = {**record, "id": "broken", "source_refs": ["repos/source.py"]}
    path = tmp_path / "docs/knowledge/records/broken.json"
    path.write_text(json.dumps(broken))
    data, problems = check_knowledge_records(tmp_path, repo_id="main")
    assert [item["id"] for item in data["records"]] == [record["id"]]
    assert len(problems) == 1
    assert problems[0].code == "knowledge_record_unreadable"
    assert problems[0].path == "docs/knowledge/records/broken.json"
    replacement = add(tmp_path, "replacement decision", replaces=[record["id"]])
    assert replacement["replaces"] == [record["id"]]


def test_claim_only_record_and_free_form_kind(tmp_path: Path) -> None:
    data, problems, warnings = add_knowledge_record(
        tmp_path, repo_id="", claim="Scheduled cleanup retains failed requests for investigation.",
    )
    assert not problems and not warnings
    record = data["record"]
    assert not set(record) & {"kind", "reason", "source_refs", "applies_to", "replaces"}
    shown, problems = show_knowledge_record(tmp_path, repo_id="", record_id=record["id"])
    assert not problems
    assert shown["record"]["status"] == "active"
    assert shown["record"]["source_statuses"] == []
    labeled, problems, _ = add_knowledge_record(
        tmp_path, repo_id="unavailable-checkout", claim="Cleanup runs after the transaction commits.",
        kind="operating note", applies_to=["./src/cleanup.py"],
    )
    assert not problems and labeled["record"]["kind"] == "operating note"
    assert labeled["record"]["repo_id"] == "unavailable-checkout"
    assert labeled["record"]["applies_to"] == {"paths": ["src/cleanup.py"]}


def test_source_observation_does_not_change_record_lifecycle(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "repos").mkdir()
    path = tmp_path / "repos/source.py"
    path.write_bytes(b"value = 1\r\n")
    record = add(tmp_path, "The configured value starts at one.")
    path.write_bytes(b"value = 2\r\n")
    data, problems = check_knowledge_records(tmp_path, repo_id="main")
    assert data["records"][0]["id"] == record["id"]
    assert data["records"][0]["status"] == "active"
    source = data["records"][0]["source_statuses"][0]
    assert source["status"] == "changed"
    assert source["recorded_sha256"] == record["source_refs"][0]["content_sha256"]
    assert source["current_sha256"] == "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
    assert problems[0].code == "knowledge_source_changed"

    original_open = Path.open

    def unreadable_source(candidate: Path, *args, **kwargs):
        if candidate == path:
            raise PermissionError("source read denied")
        return original_open(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "open", unreadable_source)
    data, problems = check_knowledge_records(tmp_path, repo_id="main")
    assert data["records"][0]["source_statuses"][0]["status"] == "unavailable"
    assert problems[0].code == "knowledge_source_unavailable"


def test_explicit_task_citation_does_not_infer_applicability(tmp_path: Path) -> None:
    relative = "docs/archive/tasks/completed.md"
    path = tmp_path / relative
    path.parent.mkdir(parents=True)
    content = b"---\nid: request-retries\nstatus: done\n---\n\nRetries reuse the stored result.\n"
    path.write_bytes(content)
    data, problems, warnings = add_knowledge_record(
        tmp_path, repo_id="", claim="Retrying a request returns its stored result.",
        sources=[relative],
    )
    assert not problems and not warnings
    assert data["record"]["source_refs"] == [{
        "path": relative,
        "content_sha256": "sha256:" + hashlib.sha256(content).hexdigest(),
    }]
    assert data["record"].get("applies_to", {}).get("paths", []) == []
    assert path.read_bytes() == content


def test_source_outside_workspace_is_not_read(tmp_path: Path) -> None:
    data, problems, warnings = add_knowledge_record(
        tmp_path, repo_id="", claim="Request retries share the original result.",
        sources=["../external.md"],
    )
    assert not data and not warnings
    assert problems[0].code == "knowledge_source_unavailable"
    assert not (tmp_path / "docs/knowledge/records").exists()


def test_knowledge_commands_do_not_scan_tasks(tmp_path: Path, monkeypatch) -> None:
    from tools.repoctl.knowledge_records import knowledge_records_for_graph, related_knowledge

    for directory in ("docs/tasks", "docs/archive/tasks"):
        folder = tmp_path / directory
        folder.mkdir(parents=True)
        (folder / "task.md").write_text("---\nid: t\nstatus: done\n---\n## Decision\nUnreviewed.\n## Result\nClosed.\n")
    original = Path.glob

    def read_only_knowledge(folder, pattern):
        assert folder.name != "tasks", "Knowledge must not enumerate Tasks"
        return original(folder, pattern)

    monkeypatch.setattr(Path, "glob", read_only_knowledge)
    saved, problems, _ = add_knowledge_record(tmp_path, repo_id="billing", claim="Retry keeps the invoice ID.")
    assert not problems
    key = saved["record"]["id"]
    assert knowledge_status(tmp_path, repo_id=None)["record_count"] == 1
    assert check_knowledge_records(tmp_path, repo_id=None)[0]["record_count"] == 1
    assert show_knowledge_record(tmp_path, repo_id=None, record_id=key)[0]["record"]["claim"] == "Retry keeps the invoice ID."
    assert query_knowledge_records(tmp_path, repo_id=None, query="Unreviewed")[0]["matched_count"] == 0
    assert knowledge_records_for_graph(tmp_path, repo_id="billing")[0][0]["id"] == key
    recalled, warnings = related_knowledge(tmp_path, repo_id="billing", context="invoice")
    assert not warnings and [r["id"] for r in recalled["records"]] == [key]


def test_product_scope_and_workspace_notes_are_explicit(tmp_path: Path, capsys) -> None:
    from tools.repoctl.cli import main

    def command(*args):
        assert main(["--workspace-root", str(tmp_path), *args, "--json"]) == 0
        return json.loads(capsys.readouterr().out)["data"]

    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "repoctl.json").write_text(json.dumps({"repositories": [{"id": "sales", "path": "repos/sales"}]}))
    assert main(["--workspace-root", str(tmp_path), "knowledge", "add", "--repo-id", "saels",
                 "--claim", "typo", "--json"]) != 0
    assert json.loads(capsys.readouterr().out)["problems"][0]["code"] == "repository_not_found"
    sales = command("knowledge", "add", "--repo-id", "sales", "--claim", "결제 요청 결과를 재사용한다.")["record"]
    general = command("knowledge", "add", "--workspace", "--claim", "결제 문서는 함께 갱신한다.")["record"]
    assert command("knowledge", "query", "결제", "--workspace")["result_count"] == 1
    assert command("knowledge", "query", "결제", "--repo-id", "sales")["result_count"] == 1
    assert command("knowledge", "query", "결제")["result_count"] == 2
    assert command("knowledge", "show", sales["id"])["record"]["repo_id"] == "sales"
    pending = command("task", "create", "결제 후속 작업")
    resumed = command("task", "resume", pending["task_id"])["knowledge"]
    assert {r["id"] for r in resumed["records"]} == {general["id"], sales["id"]}
    (docs / "repoctl.json").write_text(json.dumps({"repositories": [
        {"id": "sales", "path": "repos/sales"}, {"id": "ops", "path": "repos/ops"}]}))
    assert [r["id"] for r in command("task", "resume", pending["task_id"])["knowledge"]["records"]] == [general["id"]]


def test_task_section_promotion_preserves_authorship_and_scope(tmp_path: Path, capsys, monkeypatch) -> None:
    from tests.repoctl.task_lifecycle_helpers import init_repo
    from tests.repoctl.workspace.test_check import run_json

    docs = tmp_path / "docs"
    (docs / "tasks").mkdir(parents=True)
    (docs / "repoctl.json").write_text(json.dumps({"repositories": [
        {"id": "sales", "path": "repos/sales"}, {"id": "ops", "path": "repos/ops"}]}))
    ops = tmp_path / "repos/ops"
    init_repo(ops)
    path = docs / "tasks/plan.md"
    authored = "    Store retry **evidence**.  \r\n    Keep the line endings.  "
    path.write_bytes(("---\r\nid: T-plan\r\nstatus: doing\r\nrepo_id: sales\r\n---\r\n"
                      "## Decisions\r\n\r\nUse old receipt tokens.\r\n\r\n"
                      f"## Knowledge\r\n\r\n{authored}\r\n").encode())
    source = tmp_path / "evidence.txt"
    source.write_text("Independent evidence")

    def command(*args, code=0):
        observed, result = run_json(tmp_path, capsys, *args)
        assert observed == code, result
        return result if code else result["data"]

    cue = {"task_id": "T-plan", "path": "docs/tasks/plan.md", "section": "Knowledge"}
    assert command("task", "resume", "T-plan")["promotion"] == cue
    result = command("task", "finish", "T-plan", "--summary", "Tests are still pending")
    assert result["promotion"] == cue and result["status"] == "done"
    assert command("knowledge", "status")["record_count"] == 0
    assert command("task", "show", "T-plan", "--section", "Result")["body"] == "Tests are still pending"

    monkeypatch.chdir(ops)
    for flags in ((), ("--workspace",), ("--repo-id", "ops")):
        rejected = command("knowledge", "add", "--from-task", "T-plan", *flags, code=2)
        assert rejected["problems"][0]["code"] == "task_scope_mismatch"
    monkeypatch.chdir(tmp_path)
    options = ("--source", "evidence.txt", "--applies-to", "src/receipt.py")
    saved = command("knowledge", "add", "--from-task", "T-plan", *options)["record"]
    assert saved["repo_id"] == "sales" and saved["claim"] == authored
    assert saved["from_task"] == {"id": "T-plan", "path": "docs/tasks/plan.md", "section": "Knowledge"}
    assert saved["source_refs"][0] == {"path": "docs/tasks/plan.md", "section": "Knowledge",
                                     "content_sha256": "sha256:" + hashlib.sha256(authored.encode()).hexdigest()}
    assert saved["source_refs"][1]["path"] == "evidence.txt"
    assert "kind" not in saved and "verified" not in saved
    assert command("knowledge", "query", "", "--repo-id", "ops")["result_count"] == 0

    archive = docs / "archive/tasks"
    archive.mkdir(parents=True)
    path.rename(archive / "archived plan.md")
    assert command("knowledge", "add", "--from-task", "T-plan", *options)["record"] == saved
    amended = command("knowledge", "add", "--from-task", "T-plan", "--section", "Decisions",
                      "--replaces", saved["id"])["record"]
    assert amended["claim"] == "Use old receipt tokens." and amended["replaces"] == [saved["id"]]
    assert amended["from_task"]["path"] == "docs/archive/tasks/archived plan.md"
    assert command("knowledge", "add", "--from-task", "T-plan", "--section", "Result")["record"]["claim"] == "Tests are still pending"


def test_task_citation_tracks_the_selected_section_and_scope(tmp_path: Path, capsys) -> None:
    from tests.repoctl.task_lifecycle_helpers import add_task, task_text
    from tests.repoctl.workspace.test_check import run_json

    origin = add_task(tmp_path, "origin.md", task_text("origin", status="doing", body=(
        "## Handoff\n\nRead the ledger\n\n## Knowledge\n\nKeep the token\n")))
    add_task(tmp_path, "next.md", task_text("next", body="## Handoff\nSee origin.md\n"))

    def command(*args):
        code, result = run_json(tmp_path, capsys, *args)
        assert code == 0, result
        return result

    saved = command("knowledge", "add", "--from-task", "origin")["data"]["record"]
    content = origin.read_text()
    command("task", "handoff", "origin", "--body", "Read the invoice")
    command("task", "finish", "origin", "--summary", "Checked the ledger")
    citation = command("knowledge", "show", saved["id"])["data"]["record"]["source_statuses"][0]
    assert citation["status"] == "unchanged" and citation["recorded_sha256"] == citation["current_sha256"]
    assert command("knowledge", "add", "--from-task", "origin")["data"]["record"] == saved
    recalled = command("task", "resume", "next")
    assert [record["id"] for record in recalled["data"]["knowledge"]["records"]] == [saved["id"]]

    for edited, status, cause in (
        (content.replace("Keep the token", "Discard the token"), "changed", None),
        (content.replace("## Knowledge", "## Notes"), "missing", "missing_section"),
        (content + "\n## Knowledge\nAnother claim\n", "unavailable", "duplicate_section"),
        (content.replace('status: "doing"', 'status: "doing"\nrepo_id: foreign'), "changed", "task_source_identity_changed"),
        (content.replace('id: "origin"', 'id: "different"'), "changed", "task_source_identity_changed"),
    ):
        origin.write_text(edited)
        checked = command("knowledge", "check")
        observation = checked["data"]["records"][0]["source_statuses"][0]
        assert observation["status"] == status and observation.get("cause_code") == cause
        recalled = command("task", "resume", "next")
        assert recalled["data"]["knowledge"]["records"] == []
        warning = recalled["warnings"][0]
        assert warning["code"] == "knowledge_source_" + status and warning.get("cause_code") == cause


def test_promotion_offer_skips_empty_commented_and_ambiguous_sections(tmp_path: Path, capsys) -> None:
    from tests.repoctl.task_lifecycle_helpers import add_task, task_text
    from tests.repoctl.workspace.test_check import run_json

    for name, content, error in (
        ("missing", "```md\n## Knowledge\nExample only\n```\n", "missing_section"),
        ("empty", "## Knowledge\n\n<!-- Placeholder -->\n", "knowledge_claim_required"),
        ("duplicate", "## Knowledge\nFirst.\n## Knowledge\nSecond.\n", "duplicate_section"),
    ):
        add_task(tmp_path, name + ".md", task_text(name, body=content))
        code, resumed = run_json(tmp_path, capsys, "task", "resume", name)
        assert code == 0 and "promotion" not in resumed["data"]
        code, finished = run_json(tmp_path, capsys, "task", "finish", name)
        assert code == 0 and "promotion" not in finished["data"]
        code, rejected = run_json(tmp_path, capsys, "knowledge", "add", "--from-task", name)
        assert code == 2 and rejected["problems"][0]["code"] == error


def test_related_knowledge_omits_stale_and_unrelated_records(tmp_path: Path) -> None:
    from tools.repoctl.knowledge_records import related_knowledge

    (tmp_path / "repos").mkdir()
    source = tmp_path / "repos/source.py"
    source.write_text("before")
    stale = add(tmp_path, "Settlement retains the previous transaction.")
    source.write_text("after")
    unrelated, _, _ = add_knowledge_record(tmp_path, repo_id="main", claim="Check the web proxy.")
    for i in range(6):
        add_knowledge_record(tmp_path, repo_id="main", claim=f"Settlement rule {i} " + "x" * 450)
    query, _, notices = query_knowledge_records(tmp_path, repo_id="main", query=stale["id"])
    assert query["results"][0]["record"]["source_statuses"][0]["status"] == "changed"
    assert [p.code for p in notices] == ["knowledge_source_changed"]
    result, _ = related_knowledge(tmp_path, repo_id="main", context="Check the previous transaction")
    assert result["records"] == []
    result, _ = related_knowledge(tmp_path, repo_id="main", context="Settlement")
    assert len(result["records"]) == 5 and result["truncated"]
    assert all(len(r["claim"]) == 400 and r["claim_truncated"] for r in result["records"])
    assert not {r["id"] for r in result["records"]} & {stale["id"], unrelated["record"]["id"]}


def test_graph_checks_only_the_citations_of_returned_knowledge(tmp_path: Path) -> None:
    from tools.repoctl.knowledge_records import observe_graph_knowledge

    (tmp_path / "repos").mkdir()
    source = tmp_path / "repos/source.py"
    source.write_text("original")
    record = add(tmp_path, "Billing decision")
    snapshot_facts = {"record": record}
    node = {"kind": "knowledge", "facts": snapshot_facts}
    source.write_text("changed")
    warnings = observe_graph_knowledge(tmp_path, [node, {"kind": "file"}])
    assert [p.code for p in warnings] == ["knowledge_source_changed"]
    assert node["facts"]["record"]["source_statuses"][0]["status"] == "changed"
    assert "source_statuses" not in snapshot_facts["record"]


def test_repeated_writes_and_competing_replacements(tmp_path: Path) -> None:
    original, _, _ = add_knowledge_record(tmp_path, repo_id="", claim="Retry for ten seconds.")
    target = original["record"]["id"]
    def replace(claim):
        return add_knowledge_record(tmp_path, repo_id="", claim=claim, replaces=[target])
    current, problems, _ = replace("Retry for thirty seconds.")
    assert not problems
    retried, problems, _ = replace("Retry for thirty seconds.")
    assert not problems and current == retried
    rejected, problems, _ = replace("Retry forever.")
    assert not rejected and [p.code for p in problems] == ["knowledge_already_replaced"]
    assert knowledge_status(tmp_path, repo_id="")["record_statuses"] == {"active": 1, "superseded": 0}
    assert [p.name for p in (tmp_path / "docs/knowledge/records").glob("*.json")] == [f"{current['record']['id']}.json"]


def test_task_free_markdown_notes_are_live_scoped_sources(tmp_path: Path) -> None:
    from tools.repoctl.knowledge_records import related_knowledge

    folder = tmp_path / "docs/knowledge"
    folder.mkdir(parents=True)
    (folder / "README.md").write_text("Folder instructions.")
    (folder / "draft.md").write_text("---\nstatus: draft\n---\nUnsettled design.")
    (folder / "empty.md").write_text("# Placeholder title\n<!-- to be written -->\n")
    path = folder / "retry.md"
    prefix = "---\nrepo_id: billing\n---\n# Retry\n\n"
    path.write_text(prefix + "Reuse the request ID on retry.")

    notes, problems = related_knowledge(tmp_path, repo_id="billing", context="retry")
    assert not problems
    assert [r["path"] for r in notes["records"]] == ["docs/knowledge/retry.md"]
    key = notes["records"][0]["id"]
    assert "Reuse the request ID" in notes["records"][0]["claim"]
    other, _ = related_knowledge(tmp_path, repo_id="other", context="retry")
    assert not other["records"]

    path.write_text(prefix + "Reuse the transaction key on retry.")
    updated, problems = show_knowledge_record(tmp_path, record_id=key, repo_id="billing")
    assert not problems
    assert "transaction key" in updated["record"]["claim"]
    assert updated["record"]["source_statuses"] == []  # The note is its storage document, not external evidence.
    path.unlink()
    assert knowledge_status(tmp_path, repo_id=None)["record_count"] == 0


def test_file_knowledge_is_offered_for_the_file_or_subject(tmp_path: Path) -> None:
    from tools.repoctl.knowledge_records import related_knowledge

    specific, errors, _ = add_knowledge_record(tmp_path, repo_id="ui", claim="Coalesce pointer updates.",
                                               applies_to=["src/canvas.ts"])
    assert not errors
    general, errors, _ = add_knowledge_record(tmp_path, repo_id="ui", claim="The application boots offline.")
    assert not errors

    def offered(context):
        data, problems = related_knowledge(tmp_path, repo_id="ui", context=context)
        assert not problems
        return [item["id"] for item in data["records"]]

    assert offered("Review billing") == []
    assert offered("Offline handling") == [general["record"]["id"]]
    for context in ("src/canvas.ts", "repos/ui/src/canvas.ts", "canvas.ts", "pointer"):
        assert offered(context)[0] == specific["record"]["id"]


def test_authored_note_and_structured_records_share_scope_sources_and_replacement(tmp_path: Path) -> None:
    from tools.repoctl.knowledge_records import knowledge_records_for_graph, related_knowledge

    docs = tmp_path / "docs/knowledge"
    docs.mkdir(parents=True)
    evidence = tmp_path / "invoices.py"
    evidence.write_text("one invoice per request")
    digest = "sha256:" + hashlib.sha256(evidence.read_bytes()).hexdigest()
    refs = [{"path": "invoices.py", "content_sha256": digest}]
    note = docs / "billing.md"
    note.write_text(
        "---\nid: K-invoice\nrepo_id: billing\napplies_to: [\"invoices.py\"]\n"
        + "source_refs: " + json.dumps(refs) + "\n---\n# Invoice identity\n\nReuse the request ID.\n"
    )
    moved = docs / "invoice-identity.md"
    note.rename(moved)
    records, problems = knowledge_records_for_graph(tmp_path, repo_id="billing")
    assert not problems
    assert [(r["id"], r["record_path"], r["source_refs"], r["applies_to"]) for r in records] == [
        ("K-invoice", "docs/knowledge/invoice-identity.md", refs, {"paths": ["invoices.py"]}),
    ]
    recalled, _ = related_knowledge(tmp_path, repo_id="billing", context="invoices.py")
    assert recalled["records"][0]["source_paths"] == ["invoices.py"]
    evidence.unlink()
    recalled, warnings = related_knowledge(tmp_path, repo_id="billing", context="invoices.py")
    assert not recalled["records"] and [p.code for p in warnings] == ["knowledge_source_missing"]
    saved, problems, _ = add_knowledge_record(tmp_path, repo_id="billing", claim="Use the invoice key.", replaces=["K-invoice"])
    assert not problems
    assert [r["id"] for r in knowledge_records_for_graph(tmp_path, repo_id="billing")[0]] == [saved["record"]["id"]]
