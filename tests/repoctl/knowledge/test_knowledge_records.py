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
    original = Path.read_bytes
    observed: list[str] = []

    def read(path: Path) -> bytes:
        if path.parent == tmp_path / "repos":
            observed.append(path.name)
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", read)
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


def test_replacement_excludes_superseded_record_from_default_query(
    tmp_path: Path,
) -> None:
    (tmp_path / "repos").mkdir()
    (tmp_path / "repos/source.py").write_text("value = 42\n")
    first = add(tmp_path, "original cache decision")
    second = add(tmp_path, "replacement cache decision", replaces=[first["id"]])
    data, _, _ = query_knowledge_records(tmp_path, repo_id="main", query="cache")
    assert [item["record"]["id"] for item in data["results"]] == [second["id"]]
    history, _, _ = query_knowledge_records(
        tmp_path, repo_id="main", query="cache", include_superseded=True
    )
    assert {item["record"]["status"] for item in history["results"]} == {
        "active",
        "superseded",
    }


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

    read_bytes = Path.read_bytes

    def unreadable_source(candidate: Path) -> bytes:
        if candidate == path:
            raise PermissionError("source read denied")
        return read_bytes(candidate)

    monkeypatch.setattr(Path, "read_bytes", unreadable_source)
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


def test_finished_task_knowledge_is_queryable_and_recalled_without_a_second_write(tmp_path: Path, capsys) -> None:
    from tools.repoctl.cli import main

    def command(*args: str) -> dict:
        assert main(["--workspace-root", str(tmp_path), *args, "--json"]) == 0
        return json.loads(capsys.readouterr().out)["data"]

    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "repoctl.json").write_text(json.dumps({"repositories": [{"id": "sales", "path": "repos/sales"}]}))
    claim = "결제 재시도에서는 이미 저장한 결과를 반환한다."
    body = tmp_path / "body.md"
    body.write_text("# 결제\n\n## Handoff\n다음 요청을 검토한다.\n\n## Knowledge\n" + claim + "\n")
    assert main(["--workspace-root", str(tmp_path), "task", "create", "결제", "--repo-id", "saels", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["problems"][0]["code"] == "repository_not_found"
    assert not list((docs / "tasks").glob("*.md"))
    created = command("task", "create", "결제", "--repo-id", "sales", "--start", "--body-file", str(body))
    initial = command("knowledge", "query", "재시도", "--repo-id", "sales")
    assert initial["matched_count"] == 1
    assert initial["results"][0]["record"]["claim"] == claim
    command("task", "finish", created["task_id"])
    assert not (docs / "knowledge/records").exists()
    queried = command("knowledge", "query", "재시도", "--repo-id", "sales")["results"]
    assert len(queried) == 1 and queried[0]["record"]["claim"] == claim
    entry = queried[0]["record"]
    assert entry["task_id"] == created["task_id"]
    assert entry["source_statuses"][0]["status"] == "unchanged"
    assert command("knowledge", "query", "재시도", "--workspace")["matched_count"] == 0
    all_scopes = command("knowledge", "query", "재시도")
    assert all_scopes["repo_id"] is None and all_scopes["results"][0]["record"]["id"] == entry["id"]
    assert command("knowledge", "show", entry["id"])["record"]["repo_id"] == "sales"

    archive = docs / "archive/tasks/decision.md"
    archive.parent.mkdir(parents=True)
    (tmp_path / created["path"]).rename(archive)
    archive.write_bytes(archive.read_bytes().replace(b"## Knowledge\n", b"## Knowledge <!-- team -->\n").replace(b"\n", b"\r"))
    shown = command("knowledge", "show", entry["id"], "--repo-id", "sales")
    assert shown["path"] == "docs/archive/tasks/decision.md"
    assert shown["record"]["claim"] == claim
    command("knowledge", "add", "--workspace", "--claim", "공통 운영 원칙")
    following = command("task", "create", "결제 복구", "--start")
    resumed = command("task", "resume", following["task_id"])["knowledge"]
    assert resumed["repo_id"] == "sales" and resumed["available_count"] == 2
    assert resumed["records"][0]["claim"] == claim
    assert main(["--workspace-root", str(tmp_path), "task", "resume", following["task_id"]]) == 0
    assert claim in capsys.readouterr().out

    assert main(["--workspace-root", str(tmp_path), "knowledge", "add", "--repo-id", "saels",
                 "--claim", "typo", "--json"]) != 0
    assert json.loads(capsys.readouterr().out)["problems"][0]["code"] == "repository_not_found"
    command("knowledge", "add", "--repo-id", "sales", "--claim", "교정된 결론", "--replaces", entry["id"])
    assert command("knowledge", "status", "--repo-id", "sales")["record_statuses"] == {"active": 1, "superseded": 1}
    assert claim not in [r["claim"] for r in command("task", "resume", following["task_id"])["knowledge"]["records"]]

    (docs / "repoctl.json").write_text(json.dumps({"repositories": [
        {"id": "sales", "path": "repos/sales"}, {"id": "ops", "path": "repos/ops"}]}))
    command("knowledge", "add", "--repo-id", "ops", "--claim", "다른 제품 운영")
    assert command("knowledge", "query", "")["matched_count"] == 3
    assert command("knowledge", "query", "", "--workspace")["matched_count"] == 1
    assert command("knowledge", "status")["record_statuses"] == {"active": 3, "superseded": 1}
    assert command("knowledge", "status", "--workspace")["record_count"] == 1
    assert command("knowledge", "check")["record_count"] == 4
    assert command("knowledge", "check", "--repo-id", "ops")["record_count"] == 1
    unscoped = command("task", "resume", following["task_id"])["knowledge"]
    assert unscoped["repo_id"] == "" and [r["claim"] for r in unscoped["records"]] == ["공통 운영 원칙"]


def test_recall_is_bounded_and_skips_other_products_canceled_tasks_and_code_samples(tmp_path: Path) -> None:
    from tools.repoctl.knowledge_records import knowledge_for_task

    docs = tmp_path / "docs/tasks"
    docs.mkdir(parents=True)
    for name, status, scope, body in (
        ("foreign", "done", "other", "## Knowledge\nprivate other product"),
        ("cancel", "canceled", "main", "## Knowledge\nwithdrawn"),
        ("example", "done", "main", "```md\n## Knowledge\nonly an example\n```"),
        ("ordinary", "done", "main", "## Handoff\nordinary task notes"),
    ):
        (docs / (name + ".md")).write_text(f"---\nid: {name}\nstatus: {status}\nrepo_id: {scope}\n---\n\n{body}\n")
    for i in range(8):
        add_knowledge_record(tmp_path, repo_id="main", claim=f"정산 정리 {i} " + "글" * 500)
    data, warnings = knowledge_for_task(tmp_path, task_id="next", repo_id="main", context="정산")
    assert not warnings and data["available_count"] == 8 and data["truncated"]
    assert len(data["records"]) == 5
    assert all(len(note["claim"]) == 400 and note["claim_truncated"] for note in data["records"])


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


def test_ordinary_work_accumulates_decisions_and_finish_summaries(tmp_path: Path, capsys) -> None:
    from tools.repoctl.cli import main

    def command(*args: str) -> dict:
        assert main(["--workspace-root", str(tmp_path), *args, "--json"]) == 0
        return json.loads(capsys.readouterr().out)["data"]

    (tmp_path / "docs/tasks").mkdir(parents=True)
    first = command("task", "create", "환불 재시도", "--start")
    path = tmp_path / first["path"]
    path.write_text(path.read_text() + "\n## 결정\n재시도 시 저장된 환불 결과를 반환한다.\n")
    decision = command("knowledge", "query", "저장된")["results"][0]
    assert decision["path"] == first["path"]
    assert decision["record"]["source_section"] == "결정"
    assert decision["record"]["kind"] == "task_decision"
    assert command("task", "resume", first["task_id"])["knowledge"]["available_count"] == 0

    summary = "결제 취소는 billing.py에서 처리한다.\n\n중복 환불은 생성하지 않는다."
    summary_file = tmp_path / "summary.txt"
    summary_file.write_text(summary)
    command("task", "finish", first["task_id"], "--summary-file", str(summary_file))
    result = command("knowledge", "query", "billing.py")["results"][0]["record"]
    assert result["claim"] == summary
    assert result["kind"] == "task_result" and result["source_section"] == "Result"
    archive = tmp_path / "docs/archive/tasks/payment.md"
    archive.parent.mkdir(parents=True)
    path.rename(archive)
    assert command("knowledge", "show", result["id"])["path"] == "docs/archive/tasks/payment.md"
    second = command("task", "create", "환불 후속 작업", "--start")
    recalled = command("task", "resume", second["task_id"])["knowledge"]["records"]
    assert {item["id"] for item in recalled} == {decision["record"]["id"], result["id"]}
    assert {item["kind"] for item in recalled} == {"task_decision", "task_result"}
    assert not (tmp_path / "docs/knowledge/records").exists()
    command("knowledge", "add", "--workspace", "--claim", "환불 거절 처리 변경", "--replaces", result["id"])
    assert result["id"] not in {item["id"] for item in command("task", "resume", second["task_id"])["knowledge"]["records"]}


def test_task_outcomes_skip_planning_stubs_and_deduplicate_repeated_sections(tmp_path: Path) -> None:
    tasks = tmp_path / "docs/archive/tasks"
    tasks.mkdir(parents=True)
    outcome = "The unquoted value survives the parser round trip."
    examples = {
        "historical": ("done", ("## Result\n" + outcome + "\n\n") * 2),
        "different": ("done", "## 결과\n첫 결과.\n## 결과\n두 번째 결과.\n"),
        "draft": ("doing", "## Result\nOnly a draft\n"),
        "goal": ("done", "## Outcome\nThe app shall accept a request.\n"),
        "repaired": ("done", "## Verified Findings\nThe old build loses the request.\n"),
        "canceled": ("canceled", "## Decisions\nWe chose HTTP\n"),
        "planner": ("todo", "## Decision\n<!-- Explain -->\n- [ ] Choose A\nTODO: choose B\n"),
        "stub": ("done", "## Result\nTBD\n"),
        "empty": ("done", "## Handoff\nFinish later.\n## Execution Log\nTask finished.\n"),
        "fenced": ("done", "~~~markdown\n## Result\nExample only\n~~~\n"),
    }
    for task_id, (status, body) in examples.items():
        (tasks / (task_id + ".md")).write_text(f"---\nid: {task_id}\nstatus: {status}\n---\n\n{body}")
    state = knowledge_status(tmp_path, repo_id=None)
    assert not state["problems"] and state["record_count"] == 2
    result, problems, _ = query_knowledge_records(tmp_path, repo_id=None, query="unquoted")
    assert not problems and result["results"][0]["record"]["claim"] == outcome
    result, _, _ = query_knowledge_records(tmp_path, repo_id=None, query="두 번째")
    assert result["results"][0]["record"]["claim"] == "첫 결과.\n\n두 번째 결과."


def test_task_free_markdown_notes_are_live_scoped_sources(tmp_path: Path) -> None:
    from tools.repoctl.knowledge_records import knowledge_for_task

    folder = tmp_path / "docs/knowledge"
    folder.mkdir(parents=True)
    (folder / "README.md").write_text("Folder instructions.")
    (folder / "draft.md").write_text("---\nstatus: draft\n---\nUnsettled design.")
    (folder / "empty.md").write_text("# Placeholder title\n<!-- to be written -->\n")
    path = folder / "retry.md"
    prefix = "---\nrepo_id: billing\n---\n# Retry\n\n"
    path.write_text(prefix + "Reuse the request ID on retry.")

    notes, problems = knowledge_for_task(tmp_path, task_id="new", repo_id="billing", context="retry")
    assert not problems
    assert [r["path"] for r in notes["records"]] == ["docs/knowledge/retry.md"]
    key = notes["records"][0]["id"]
    assert "Reuse the request ID" in notes["records"][0]["claim"]
    other, _ = knowledge_for_task(tmp_path, task_id="other", repo_id="other", context="retry")
    assert not other["records"]

    path.write_text(prefix + "Reuse the transaction key on retry.")
    updated, problems = show_knowledge_record(tmp_path, record_id=key, repo_id="billing")
    assert not problems
    assert "transaction key" in updated["record"]["claim"]
    assert updated["record"]["source_statuses"][0]["status"] == "unchanged"
    path.unlink()
    assert knowledge_status(tmp_path, repo_id=None)["record_count"] == 0


def test_file_knowledge_is_offered_for_the_file_or_subject(tmp_path: Path) -> None:
    from tools.repoctl.knowledge_records import knowledge_for_task

    specific, errors, _ = add_knowledge_record(tmp_path, repo_id="ui", claim="Coalesce pointer updates.",
                                               applies_to=["src/canvas.ts"])
    assert not errors
    general, errors, _ = add_knowledge_record(tmp_path, repo_id="ui", claim="The application boots offline.")
    assert not errors

    def offered(context):
        data, problems = knowledge_for_task(tmp_path, task_id="next", repo_id="ui", context=context)
        assert not problems
        return [item["id"] for item in data["records"]]

    assert offered("Review billing") == [general["record"]["id"]]
    for context in ("src/canvas.ts", "repos/ui/src/canvas.ts", "canvas.ts", "pointer"):
        assert offered(context)[0] == specific["record"]["id"]
