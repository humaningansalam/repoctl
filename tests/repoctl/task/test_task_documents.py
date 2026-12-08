from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tools.repoctl.io import RepoctlError
from tools.repoctl.markdown import parse_frontmatter, replace_frontmatter_line
from tools.repoctl.tasks import (
    TaskEdit, apply_task_edit, prepare_task_block, prepare_task_cancel, prepare_task_create, prepare_task_finish,
    load_tasks, resolve_task, prepare_task_start,
    task_handoff_body, validate_tasks,
)


def publish_fixture(root: Path, edit: TaskEdit) -> Path:
    apply_task_edit(root, edit)
    return root / edit.path


def task_fixture(root: Path, title: str = "작업 조사", **fields) -> tuple[str, Path]:
    result = prepare_task_create(title=title, **fields)
    return result.task_id, publish_fixture(root, result)


def snapshot(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def test_create_preserves_authored_body_and_prepares_sparse_fields(tmp_path: Path) -> None:
    authored = "\n## 조사\r\n\r\n작성한 내용을 그대로 보존한다.\r\n"
    result = prepare_task_create(title="새로운 설계 검토", area="research", repo_id="main", repo_ref="feature", parent="completed-parent", body=authored)
    assert snapshot(tmp_path) == {}
    assert "새로운-설계-검토" in result.path
    fields, body = parse_frontmatter(result.text)
    assert fields["area"] == "research" and fields["repo_id"] == "main"
    assert fields["parent"] == "completed-parent"
    assert body == authored
    assert "owner" not in fields and "depends_on" not in fields
    empty_body = prepare_task_create(title="Explicit empty body", body="")
    assert parse_frontmatter(empty_body.text)[1] == ""
    publish_fixture(tmp_path, result)
    assert resolve_task(tmp_path, result.task_id).title == "새로운 설계 검토"


def test_long_unicode_title_survives_creation_and_completion(tmp_path: Path, capsys) -> None:
    from tools.repoctl.cli import main

    title = "작업 재개 시 저장된 결과 확인 " * 8
    title = title.strip()
    command = ["--workspace-root", str(tmp_path), "task"]
    assert main([*command, "create", title, "--json"]) == 0
    created = json.loads(capsys.readouterr().out)["data"]
    path = tmp_path / created["path"]
    slug = path.stem.removeprefix(f"{created['task_id']}--")
    assert slug and title.replace(" ", "-").startswith(slug)
    assert len(path.name.encode("utf-8")) <= 255
    assert main([*command, "finish", created["task_id"], "--json"]) == 0
    task = load_tasks(tmp_path)[0]
    assert (task.path, task.title, task.body, task.status) == (path, title, f"\n# {title}\n", "done")


def test_create_ids_do_not_require_clock_wait(tmp_path: Path) -> None:
    first = prepare_task_create(title="A")
    second = prepare_task_create(title="A")
    assert first.task_id != second.task_id


def test_exact_id_lookup_does_not_depend_on_timestamp_filename_or_locator(tmp_path: Path) -> None:
    path = tmp_path / "docs/archive/tasks/previous-plan.md"
    path.parent.mkdir(parents=True)
    path.write_text('---\nid: "project/기획"\nstatus: done\ntitle: Prior plan\n---\n\n## Goal\n\nOriginal.\n')
    task = resolve_task(tmp_path, "project/기획")
    assert task.path == path and task.status == "done"


def test_bare_task_filename_conflicting_with_an_id_requires_a_document_path(tmp_path: Path, capsys) -> None:
    from tools.repoctl.cli import main

    active = tmp_path / "docs/tasks"
    archived = tmp_path / "docs/archive/tasks"
    for folder in (active, archived):
        folder.mkdir(parents=True)
    by_id = archived / "review.md"
    by_name = active / "report.md"
    for path, identity in ((by_id, "report.md"), (by_name, "../team/보고.md")):
        path.write_text(f'---\nid: "{identity}"\nstatus: doing\n---\nKeep the work here.\n')
    before = {path: path.read_bytes() for path in (by_id, by_name)}
    cmd = ["--workspace-root", str(tmp_path), "task", "finish"]

    assert main([*cmd, "report.md", "--json"]) == 2
    problem = json.loads(capsys.readouterr().out)["problems"][0]
    assert problem["code"] == "ambiguous_task_reference"
    assert all(path.relative_to(tmp_path).as_posix() in problem["message"] for path in before)
    assert all(path.read_bytes() == content for path, content in before.items())

    assert resolve_task(tmp_path, "../team/보고.md").path == by_name
    with pytest.raises(RepoctlError) as error:
        resolve_task(tmp_path, "../unregistered.md")
    assert error.value.code == "invalid_task_path"
    assert main([*cmd, "docs/archive/tasks/review.md", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["task_id"] == "report.md"
    assert by_name.read_bytes() == before[by_name]


def test_lifecycle_preparation_preserves_authored_body(tmp_path: Path) -> None:
    task_id, path = task_fixture(tmp_path, repo_id="main")
    fields, _ = parse_frontmatter(path.read_text())
    authored = "## Goal\n\nCreate a new file.\n\n## Execution Log\n\n~~~text\n- 29990101T000000Z: example only\n~~~\n"
    text = "---\n" + "".join(f"{key}: {json.dumps(value, ensure_ascii=False)}\n" for key, value in fields.items()) + "---\n\n" + authored
    path.write_text(text)
    before = snapshot(tmp_path)
    prepared = prepare_task_start(tmp_path, task_id)
    assert snapshot(tmp_path) == before
    publish_fixture(tmp_path, prepared)
    done = prepare_task_finish(tmp_path, task_id)
    assert parse_frontmatter(done.text)[1] == parse_frontmatter(text)[1]
    assert parse_frontmatter(done.text)[0]["completed_at"]
    noted = prepare_task_finish(tmp_path, task_id, summary="Retries now return the stored result.")
    assert authored in noted.text
    from markdown_it import MarkdownIt
    assert "Retries now return the stored result." in MarkdownIt("commonmark").render(parse_frontmatter(noted.text)[1])


def test_handoff_reads_the_authored_next_step(tmp_path: Path) -> None:
    task_id, _ = task_fixture(
        tmp_path, body="## Handoff\n\nCreate docs/future.md with the design.\n",
    )
    assert task_handoff_body(resolve_task(tmp_path, task_id)) == "Create docs/future.md with the design."
    assert parse_frontmatter(prepare_task_start(tmp_path, task_id).text)[0]["status"] == "doing"
    assert validate_tasks(load_tasks(tmp_path)) == []


def test_handoff_replaces_only_its_section_and_preserves_task_bytes(tmp_path: Path, capsys) -> None:
    from tests.repoctl.workspace.test_check import run_json

    header = b"---\r\nid: plan\r\nstatus: blocked\r\nblocked_reason: review\r\n---\r\n"
    before = b"## Notes\r\nKeep this.\r\n\r\n"
    after = b"## Decisions\r\nKeep this too.  \r\n"
    path = tmp_path / "docs/tasks/my plan.md"
    path.parent.mkdir(parents=True)
    path.write_bytes(header + before + b"## Handoff\r\nOld next step.\r\n\r\n" + after)
    path.chmod(0o600)
    note = tmp_path / "next.md"
    note.write_text("Review **the receipt**.\n\n```markdown\n## Example\n```\n")
    code, updated = run_json(tmp_path, capsys, "task", "handoff", "plan", "--body-file", "next.md")
    assert code == 0 and updated["data"]["status"] == "blocked"
    edited = path.read_bytes()
    assert edited.startswith(header + before) and edited.endswith(after)
    assert b"Old" not in edited and b"\n" not in edited.replace(b"\r\n", b"")
    assert path.stat().st_mode & 0o777 == 0o600
    code, selected = run_json(tmp_path, capsys, "task", "resume", "plan")
    assert code == 0 and selected["data"]["handoff"] == note.read_text().strip("\n").replace("\n", "\r\n")
    assert selected["data"]["blocked_reason"] == "review"
    for unsafe in ("## Decisions\nChanged.\n```", "```\nUnclosed fence"):
        code, rejected = run_json(tmp_path, capsys, "task", "handoff", "plan", "--body", unsafe)
        assert code == 2 and rejected["problems"][0]["code"] == "invalid_handoff"
        assert path.read_bytes() == edited

    path.write_bytes(header.rstrip(b"\r\n"))
    assert run_json(tmp_path, capsys, "task", "handoff", "plan", "--body", "New next step")[0] == 0
    assert b"---\r\n## Handoff\r\n\r\nNew next step\r\n" in path.read_bytes()


def _observe_task_index_reads(monkeypatch) -> list[Path]:
    from tools.repoctl import task_index

    parsed = []
    load_task = task_index.load_task

    def observe(path, *args, **kwargs):
        parsed.append(path)
        return load_task(path, *args, **kwargs)

    monkeypatch.setattr(task_index, "load_task", observe)
    return parsed


def test_resume_reuses_large_history_and_observes_manual_edits(tmp_path: Path, capsys, monkeypatch) -> None:
    from tests.repoctl.workspace.test_check import run_json, write_workspace
    from tools.repoctl import task_index

    write_workspace(tmp_path)
    archive = tmp_path / "docs/archive/tasks"
    current, _ = task_fixture(tmp_path, "Receipt reconciliation", repo_id="billing", start=True,
                              body="## Handoff\nFollow the receipt watermark.")

    def write_task(path, task_id, *, scope="billing", status="done", body=""):
        path.write_text(f"---\nid: {task_id}\ntitle: Archive {task_id}\nrepo_id: {scope}\nstatus: {status}\n---\n{body}")

    prior = tmp_path / "docs/tasks/Team decision.md"
    write_task(prior, "older", body="## Decisions\nKeep the receipt.\n## Result\nPast outcome.")
    write_task(archive / "Foreign product.md", "foreign", scope="payments", body="## Decisions\nReceipt from another product.")
    write_task(archive / "Canceled.md", "cancel", status="canceled", body="## Result\nOld receipt.")
    for number in range(3000):
        write_task(archive / f"Handwritten record {number}.md", f"history-{number}")

    def resume():
        code, payload = run_json(tmp_path, capsys, "task", "resume", current)
        assert code == 0, payload
        assert payload["data"]["knowledge"]["records"] == []
        return payload["data"]["related_tasks"]["records"]

    found = resume()
    assert [(task["id"], task["decisions"], task["result"]) for task in found] == [
        ("older", "Keep the receipt.", "Past outcome.")
    ]
    assert (tmp_path / task_index.INDEX_PATH).is_file()
    parsed = _observe_task_index_reads(monkeypatch)
    assert resume() == found
    assert parsed == []

    stamp = prior.stat()
    prior.write_text(prior.read_text().replace("Past outcome.", "Newer result."))
    os.utime(prior, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert resume()[0]["result"] == "Newer result."
    assert parsed == [prior]

    moved = prior.rename(archive / "Decision (moved).md")
    assert resume()[0]["path"] == "docs/archive/tasks/Decision (moved).md"
    moved.unlink()
    assert resume() == []


def test_finishing_a_task_refreshes_its_cached_history_entry(tmp_path: Path, capsys, monkeypatch) -> None:
    from tests.repoctl.workspace.test_check import run_json

    current, _ = task_fixture(tmp_path, "Receipt reconciliation", repo_id="billing", start=True)
    pending, pending_path = task_fixture(tmp_path, "Finish this", repo_id="billing")
    code, payload = run_json(tmp_path, capsys, "task", "resume", current)
    assert code == 0 and payload["data"]["related_tasks"]["records"] == []
    parsed = _observe_task_index_reads(monkeypatch)

    assert run_json(tmp_path, capsys, "task", "finish", pending, "--summary", "Receipt is saved")[0] == 0
    assert parsed == [pending_path]
    parsed.clear()

    code, payload = run_json(tmp_path, capsys, "task", "resume", current)
    assert code == 0
    assert [(row["id"], row["status"], row["result"]) for row in payload["data"]["related_tasks"]["records"]] == [
        (pending, "done", "Receipt is saved")
    ]
    assert parsed == []


def test_concurrent_task_index_loads_rebuild_a_malformed_cache(tmp_path: Path) -> None:
    import hashlib
    from concurrent.futures import ThreadPoolExecutor

    from tools.repoctl import task_index

    task_id, path = task_fixture(tmp_path)
    cache = tmp_path / task_index.INDEX_PATH
    cache.parent.mkdir(parents=True)
    invalid_entry = json.dumps({path.relative_to(tmp_path).as_posix(): []})
    malformed = hashlib.sha256(invalid_entry.encode()).hexdigest() + "\n" + invalid_entry
    cache.write_text(malformed)

    in_memory = task_index.load_task_index(tmp_path, persist=False)
    assert cache.read_text() == malformed
    assert in_memory.identities == {path: [task_id]}
    assert len(in_memory.tasks) == 1

    with ThreadPoolExecutor(max_workers=2) as workers:
        first, second = workers.map(task_index.load_task_index, (tmp_path, tmp_path))
    assert first == second == in_memory
    assert cache.read_text() != malformed


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO creation requires os.mkfifo")
def test_resume_replaces_a_fifo_task_index_without_blocking(tmp_path: Path) -> None:
    import subprocess
    import sys

    from tools.repoctl import task_index

    current, _ = task_fixture(tmp_path, "Receipt reconciliation", repo_id="billing", start=True)
    pending, path = task_fixture(tmp_path, "Finish this", repo_id="billing")
    publish_fixture(tmp_path, prepare_task_finish(tmp_path, pending, summary="Receipt is saved"))
    cache = tmp_path / task_index.INDEX_PATH
    cache.parent.mkdir(parents=True)
    os.mkfifo(cache)

    result = subprocess.run(
        [sys.executable, "-m", "tools.repoctl", "--workspace-root", str(tmp_path), "task", "resume", current, "--json"],
        cwd=Path(__file__).resolve().parents[3], capture_output=True, text=True, timeout=15, check=True,
    )
    records = json.loads(result.stdout)["data"]["related_tasks"]["records"]
    assert [row["path"] for row in records] == [path.relative_to(tmp_path).as_posix()]
    assert cache.is_file()


def test_handoff_write_survives_task_index_write_failure(tmp_path: Path, capsys, monkeypatch) -> None:
    from unittest.mock import Mock

    from tests.repoctl.workspace.test_check import run_json
    from tools.repoctl import task_index

    current, path = task_fixture(tmp_path, "Receipt reconciliation", start=True, body="## Handoff\nFollow the receipt.")
    task_index.load_task_index(tmp_path)
    write = Mock(side_effect=OSError("Task index write failed"))
    monkeypatch.setattr(task_index, "atomic_write", write)

    assert run_json(tmp_path, capsys, "task", "handoff", current, "--body", "Review the receipt")[0] == 0
    write.assert_called_once()
    assert task_handoff_body(resolve_task(tmp_path, current)) == "Review the receipt"
    assert path.is_file()


def test_parent_and_children_have_independent_status(tmp_path: Path) -> None:
    parent, parent_path = task_fixture(tmp_path, "Parent", repo_id="main")
    child, child_path = task_fixture(tmp_path, "Child", parent=parent, repo_id="main")
    original_child = child_path.read_bytes()
    completed_parent = publish_fixture(tmp_path, prepare_task_finish(tmp_path, parent))
    assert child_path.read_bytes() == original_child
    assert resolve_task(tmp_path, child).status == "todo"
    assert completed_parent == parent_path
    assert resolve_task(tmp_path, parent).status == "done"
    assert validate_tasks(load_tasks(tmp_path)) == []
    original_parent = parent_path.read_bytes()
    canceled_child = publish_fixture(tmp_path, prepare_task_cancel(tmp_path, child, reason="Superseded"))
    assert canceled_child == child_path
    assert resolve_task(tmp_path, child).status == "canceled"
    assert parent_path.read_bytes() == original_parent


def test_closed_child_is_not_rewritten_when_parent_finishes(tmp_path: Path) -> None:
    parent, _ = task_fixture(tmp_path, "Parent")
    child, _ = task_fixture(tmp_path, "Child", parent=parent)
    completed_child = publish_fixture(tmp_path, prepare_task_finish(tmp_path, child))
    before = completed_child.read_bytes()
    publish_fixture(tmp_path, prepare_task_finish(tmp_path, parent))
    assert completed_child.read_bytes() == before


def test_task_can_reference_an_already_completed_parent(tmp_path: Path) -> None:
    parent, _ = task_fixture(tmp_path, "Parent")
    publish_fixture(tmp_path, prepare_task_finish(tmp_path, parent))
    child, _ = task_fixture(tmp_path, "Follow-up grouping", parent=parent)
    assert resolve_task(tmp_path, child).parent == parent
    assert not validate_tasks(load_tasks(tmp_path))


def test_cycle_is_diagnosed_without_creating_a_completion_gate(tmp_path: Path) -> None:
    first, first_path = task_fixture(tmp_path, "A")
    second, _ = task_fixture(tmp_path, "B", parent=first)
    first_path.write_text(replace_frontmatter_line(first_path.read_text(), "parent", json.dumps(second)))
    problems = validate_tasks(load_tasks(tmp_path))
    assert any(problem.code == "parent_cycle" for problem in problems)
    assert parse_frontmatter(prepare_task_finish(tmp_path, first).text)[0]["status"] == "done"


def test_parent_check_reports_only_members_of_a_shared_cycle(tmp_path: Path) -> None:
    from tests.repoctl.task_lifecycle_helpers import add_task, task_text

    for task_id, parent in (("a", "b"), ("b", "c"), ("c", "b"), ("d", "a")):
        add_task(tmp_path, f"{task_id}.md", task_text(task_id, parent=parent))
    warnings = validate_tasks(load_tasks(tmp_path))
    assert [(warning.code, warning.path) for warning in warnings] == [
        ("parent_cycle", "docs/tasks/b.md"), ("parent_cycle", "docs/tasks/c.md"),
    ]


def test_duplicate_frontmatter_cannot_read_one_value_and_write_another() -> None:
    text = "---\nid: sample\nstatus: todo\nstatus: blocked\n---\nBody\n"
    with pytest.raises(RepoctlError) as error:
        parse_frontmatter(text)
    assert error.value.code == "duplicate_frontmatter_key"
    with pytest.raises(RepoctlError):
        replace_frontmatter_line(text, "status", "doing")


def test_duplicate_handoff_is_diagnosed_but_fenced_examples_are_not_sections(tmp_path: Path) -> None:
    task_id, path = task_fixture(tmp_path, body="## Handoff\n\nContinue the design.\n")
    path.write_text(path.read_text() + "\n~~~~markdown\n~~~\n## Handoff\nexample\n~~~~\n")
    assert not validate_tasks(load_tasks(tmp_path))
    path.write_text(path.read_text() + "\n## Handoff\n\nConflicting instruction.\n")
    assert any(problem.code == "duplicate_section" for problem in validate_tasks(load_tasks(tmp_path)))
    with pytest.raises(RepoctlError) as error:
        task_handoff_body(resolve_task(tmp_path, task_id))
    assert error.value.code == "duplicate_section"


def test_status_edits_preserve_authored_body_and_crlf(tmp_path: Path) -> None:
    task_id, path = task_fixture(tmp_path)
    original = path.read_text().replace("\n", "\r\n")
    path.write_bytes(original.encode())
    selected = resolve_task(tmp_path, task_id)
    assert selected.source_text.encode() == path.read_bytes()
    result = prepare_task_block(tmp_path, task_id)
    assert parse_frontmatter(result.text)[1] == parse_frontmatter(original)[1]
    assert "\r\nstatus: blocked\r\n" in result.text
    assert result.original_text.encode() == path.read_bytes()


@pytest.mark.parametrize("operation", [prepare_task_finish, prepare_task_cancel])
def test_closing_keeps_document_and_relative_links_at_their_original_paths(tmp_path: Path, operation) -> None:
    (tmp_path / "docs").mkdir()
    design = tmp_path / "docs/design.md"
    design.write_text("# Design\n\nUse bounded retries.\n")
    task_id, path = task_fixture(tmp_path, body="See [design](../design.md).\n")
    overview = tmp_path / "docs/overview.md"
    overview.write_text(f"[Work](tasks/{path.name})\n")
    original_overview = overview.read_bytes()
    original_body = resolve_task(tmp_path, task_id).body
    edit = operation(tmp_path, task_id)
    apply_task_edit(tmp_path, edit)
    assert path == tmp_path / edit.path
    assert resolve_task(tmp_path, task_id).body == original_body
    assert (path.parent / "../design.md").resolve() == design
    assert (overview.parent / "tasks" / path.name).is_file()
    assert overview.read_bytes() == original_overview
    assert not (tmp_path / "docs/archive").exists()


def test_html_comment_inside_fence_does_not_hide_real_section() -> None:
    from tools.repoctl.markdown import find_section
    text = "~~~~html\n<!-- example only\n## Handoff\n~~~~\n\n## Handoff\n\nActual instruction.\n"
    section = find_section(text, "Handoff")
    assert text[section.body_start:section.end].strip() == "Actual instruction."


def test_selected_task_ignores_unrelated_malformed_document(tmp_path: Path) -> None:
    task_id, path = task_fixture(tmp_path)
    archive = tmp_path / "docs/archive/tasks"
    archive.mkdir(parents=True)
    (archive / "broken.md").write_text("---\nid: broken\nstatus: done\nstatus: todo\n---\n")
    assert resolve_task(tmp_path, task_id).path == path
    assert resolve_task(tmp_path, path.relative_to(tmp_path).as_posix()).path == path
    assert parse_frontmatter(prepare_task_finish(tmp_path, task_id).text)[0]["status"] == "done"


def test_unknown_target_status_is_not_silently_changed(tmp_path: Path) -> None:
    task_id, path = task_fixture(tmp_path)
    path.write_text(replace_frontmatter_line(path.read_text(), "status", "typo"))
    before = path.read_bytes()
    with pytest.raises(RepoctlError) as error:
        prepare_task_start(tmp_path, task_id)
    assert error.value.code == "invalid_task_status"
    assert path.read_bytes() == before


def test_id_lookup_detects_duplicate_in_human_named_archive_before_reading_its_body(tmp_path: Path) -> None:
    task_id, path = task_fixture(tmp_path)
    duplicate = tmp_path / "docs/archive/tasks/prior-plan.md"
    duplicate.parent.mkdir(parents=True)
    header = f"---\nid: {task_id}\ntitle: Prior plan\nstatus: done\n---\n"
    duplicate.write_bytes(header.encode() + b"\xff unreadable body")
    with pytest.raises(RepoctlError) as error:
        resolve_task(tmp_path, task_id)
    assert error.value.code == "duplicate_task_id"
    selected = path.relative_to(tmp_path).as_posix()
    assert resolve_task(tmp_path, selected).path == path
    assert prepare_task_start(tmp_path, selected).task_id == task_id


def test_id_lookup_consumes_only_unrelated_frontmatter(tmp_path: Path, monkeypatch) -> None:
    from contextlib import contextmanager

    task_id, path = task_fixture(tmp_path)
    unrelated = path.parent / "other-plan.md"
    header = b"---\nid: other\ntitle: Other plan\nstatus: todo\n---\n"
    unrelated.write_bytes(header + b"Unrelated body.\n" * 10000)
    opened_positions = []
    original_open = Path.open

    @contextmanager
    def observe_open(file, *args, **kwargs):
        with original_open(file, *args, **kwargs) as stream:
            yield stream
            if file == unrelated:
                opened_positions.append(stream.tell())

    monkeypatch.setattr(Path, "open", observe_open)
    selected = resolve_task(tmp_path, task_id)
    assert selected.path == path
    assert selected.body == "\n# 작업 조사\n"
    assert opened_positions == [len(header)]


@pytest.mark.parametrize(("command", "reference"), [
    ("finish", "docs/tasks/no-id.md"), ("show", "no-id.md"), ("resume", "docs/tasks/no-id.md"),
])
def test_selected_document_requires_a_task_id(tmp_path: Path, capsys, command: str, reference: str) -> None:
    from tools.repoctl.cli import main

    path = tmp_path / "docs/tasks/no-id.md"
    path.parent.mkdir(parents=True)
    original = b"---\ntitle: Missing identity\nstatus: doing\n---\nKeep this body.\n"
    path.write_bytes(original)
    assert main(["--workspace-root", str(tmp_path), "task", command, reference, "--json"]) != 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["problems"][0]["code"] == "missing_task_id"
    assert payload["problems"][0]["path"] == "docs/tasks/no-id.md"
    assert path.read_bytes() == original
    assert not (tmp_path / "docs/archive/tasks/no-id.md").exists()


def test_selected_task_reports_its_own_malformed_frontmatter_by_id(tmp_path: Path) -> None:
    task_id, path = task_fixture(tmp_path)
    path.write_text(path.read_text().replace("status: \"todo\"\n", "status: todo\nstatus: blocked\n"))
    with pytest.raises(RepoctlError) as error:
        resolve_task(tmp_path, task_id)
    assert error.value.code == "duplicate_frontmatter_key"
    assert error.value.path == path.relative_to(tmp_path).as_posix()


@pytest.mark.parametrize("operation", ["finish", "block", "cancel"])
def test_edit_preparation_keeps_selected_source_and_publish_rejects_concurrent_change(
    tmp_path: Path, monkeypatch, operation: str,
) -> None:
    from tools.repoctl import tasks

    task_id, path = task_fixture(tmp_path)
    before = path.read_bytes()
    concurrent = before + b"\nConcurrent author change.\n"
    original_resolve = tasks.resolve_task

    def select_then_edit(root, reference):
        selected = original_resolve(root, reference)
        path.write_bytes(concurrent)
        return selected

    monkeypatch.setattr(tasks, "resolve_task", select_then_edit)
    if operation == "finish":
        result = prepare_task_finish(tmp_path, task_id)
    elif operation == "block":
        result = prepare_task_block(tmp_path, task_id, reason="Awaiting the API contract")
    else:
        result = prepare_task_cancel(tmp_path, task_id, reason="Replaced by the broader change")
    assert result.original_text.encode() == before
    assert "Concurrent author change." not in result.text
    with pytest.raises(RepoctlError) as error:
        apply_task_edit(tmp_path, result)
    assert error.value.code == "task_changed"
    assert path.read_bytes() == concurrent
    assert not (tmp_path / "docs/archive/tasks" / path.name).exists()


def test_v1_workspace_protects_tasks_and_omits_unfilled_forms(tmp_path: Path, capsys) -> None:
    from tests.repoctl.task_lifecycle_helpers import add_task, task_text
    from tools.repoctl.cli import main

    forms = [add_task(tmp_path, name, task_text("T-YYYYMMDDHHMMSSZ"))
             for name in ("TEMPLATE.md", "PARENT_TEMPLATE.md")]
    marker = tmp_path / "docs/template-contract.json"
    marker.write_text(json.dumps({"schema": "agent-handoff-template.document-contract", "version": "1.0.0"}))
    assert load_tasks(tmp_path) == []
    forms[1].write_text(task_text("authored-parent", body="## Handoff\nContinue here.\n"))
    argv = ["--workspace-root", str(tmp_path), "task"]
    assert main([*argv, "resume", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["handoff"] == "Continue here."
    assert main([*argv, "show", "TEMPLATE.md", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["problems"][0]["code"] == "task_template_placeholder"
    before = {path.name: path.read_bytes() for path in forms}
    for command in (["create", "New Task"], ["finish", "authored-parent"]):
        assert main([*argv, *command, "--json"]) == 2
        error = json.loads(capsys.readouterr().out)["problems"][0]
        assert (error["code"], error["path"]) == ("legacy_task_lifecycle", "docs/template-contract.json")
    assert {path.name: path.read_bytes() for path in forms[0].parent.glob("*.md")} == before


def test_task_edits_use_document_as_authority(tmp_path: Path) -> None:
    from tests.repoctl.task_lifecycle_helpers import add_task, task_text

    task_id = "T-20261206120000Z"
    path = add_task(tmp_path, task_id + "--review.md", task_text(task_id))
    state = path.parent / ".repoctl-state" / f"{task_id}.json"
    state.parent.mkdir()
    state.write_text(json.dumps({"schema": "repoctl.task.state", "task_id": task_id}))
    board = tmp_path / "docs/BOARD.md"
    board.write_text(f"## Board\n\n- {path.relative_to(tmp_path)}\n")
    original = {file: file.read_bytes() for file in (state, board)}

    apply_task_edit(tmp_path, prepare_task_finish(tmp_path, task_id, summary="Reviewed the result."))
    assert resolve_task(tmp_path, task_id).status == "done"
    assert "Reviewed the result" in path.read_text()
    assert {file: file.read_bytes() for file in original} == original


def test_authored_task_filename_has_no_special_template_semantics(tmp_path: Path) -> None:
    task_id, path = task_fixture(tmp_path, "Template rollout", slug="TEMPLATE")
    authored = path.parent / "TEMPLATE.md"
    authored.write_text(
        "---\nid: authored-task\ntitle: Template work\nstatus: todo\n---\n",
        encoding="utf-8",
    )
    assert {task.id for task in load_tasks(tmp_path)} == {task_id, "authored-task"}
    assert resolve_task(tmp_path, task_id).path == path
    assert resolve_task(tmp_path, "authored-task").path == authored


@pytest.mark.parametrize("marker", ["-", "1."])
def test_task_sections_keep_nested_list_headings_in_the_authored_handoff(tmp_path: Path, capsys, marker: str) -> None:
    from tools.repoctl.cli import main

    indent = " " * (len(marker) + 1)
    handoff = (
        f"{marker} Continue the investigation.\n"
        "lazy paragraph continuation\n"
        f"{indent}## Details\n{indent}Read the existing implementation.\n\n"
        f"{indent}- Check the callers.\n{indent}  - Keep their current behavior.\n\n"
        f"{indent}## Handoff\n{indent}This is a nested heading.\n"
        f"\n{indent}```html\n{indent}<!-- example only\n{indent}```\n"
    )
    body = (
        "## Handoff\n\n" + handoff
        + "\n## Execution Log\n\n- Earlier work.\n\n"
        "An ordinary paragraph ends the list.\n\n  ## Notes\n\nKeep these notes.\n"
        "\n* * *\n\n  ## Result\n\nKeep this final section.\n"
    )
    task_id, path = task_fixture(tmp_path, body=body)
    before = path.read_bytes()
    argv = ["--workspace-root", str(tmp_path), "task"]

    assert main([*argv, "resume", task_id, "--json"]) == 0
    resumed = json.loads(capsys.readouterr().out)["data"]
    assert resumed["handoff"] == handoff.strip()
    assert resumed["sections"] == ["Execution Log", "Notes", "Result"]

    assert main([*argv, "show", task_id, "--section", "Handoff", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["body"] == handoff.strip()
    assert validate_tasks(load_tasks(tmp_path)) == []
    assert path.read_bytes() == before


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
@pytest.mark.parametrize("final_newline", [False, True])
def test_handoff_html_example_keeps_the_actual_next_step(
    tmp_path: Path, capsys, newline: str, final_newline: bool,
) -> None:
    from tools.repoctl.cli import main

    handoff = (
        "Read this literal example:\n\n"
        "<pre>\n## Example heading\nexample only\n</pre>\n\n"
        "Then continue the actual next step."
    ).replace("\n", newline)
    body = (
        "Context\u2028continues\u0085on the same source line." + newline * 2
        + "## Handoff <!-- authored label -->" + newline * 2 + handoff
        + newline * 2 + "## Execution Log" + newline * 2 + "- Earlier work."
        + (newline if final_newline else "")
    )
    task_id, path = task_fixture(tmp_path, body=body)
    before = path.read_bytes()
    argv = ["--workspace-root", str(tmp_path), "task"]

    assert main([*argv, "resume", task_id, "--json"]) == 0
    resumed = json.loads(capsys.readouterr().out)
    assert resumed["ok"] is True
    assert resumed["data"]["handoff"] == handoff
    assert resumed["data"]["sections"] == ["Execution Log"]
    assert resumed["warnings"] == []

    assert main([*argv, "show", task_id, "--section", "Handoff", "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["ok"] is True
    assert shown["data"]["body"] == handoff
    assert path.read_bytes() == before


@pytest.mark.parametrize("heading,label", [
    ("## Handoff ### ###", "Handoff ###"),
    ("Handoff #\n---", "Handoff #"),
    (
        "## **Notes** [details](design.md) `<!-- literal -->` <!-- literal -->",
        "**Notes** [details](design.md) `<!-- literal -->`",
    ),
    ("## Notes <!-- unclosed", "Notes <!-- unclosed"),
])
def test_task_section_labels_preserve_authored_text(
    tmp_path: Path, capsys, heading: str, label: str,
) -> None:
    from tools.repoctl.cli import main

    body = (
        heading + "\n\nRead these authored notes.\n\n"
        "## Handoff\n\nActual next step.\n"
    )
    task_id, path = task_fixture(tmp_path, body=body)
    before = path.read_bytes()
    argv = ["--workspace-root", str(tmp_path), "task"]

    assert main([*argv, "resume", task_id, "--json"]) == 0
    resumed = json.loads(capsys.readouterr().out)["data"]
    assert resumed["handoff"] == "Actual next step."
    assert resumed["sections"] == [label]

    assert main([*argv, "show", task_id, "--section", label, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["body"] == "Read these authored notes."
    assert path.read_bytes() == before



@pytest.mark.parametrize("operation", ["finish", "block", "cancel"])
@pytest.mark.parametrize("message", [
    "alpha\u0085beta\u2028gamma\u2029delta",
    "First line\n===\nLast line",
    "First line\nSecond line.",
    "Check the literal marker " + chr(96) + "<!-- note -->" + chr(96),
    r"Use \* and &amp; as literal text.",
])
def test_lifecycle_notes_preserve_plain_text_in_markdown(
    tmp_path: Path, capsys, operation: str, message: str,
) -> None:
    from markdown_it import MarkdownIt
    from tools.repoctl.cli import main

    task_id, path = task_fixture(tmp_path, body="## Handoff\n\nContinue the investigation.\n")
    flag = "--summary" if operation == "finish" else "--reason"
    argv = ["--workspace-root", str(tmp_path), "task"]
    assert main([*argv, operation, task_id, flag, message, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    task = resolve_task(tmp_path, task_id)
    assert task.body.startswith("## Handoff\n\nContinue the investigation.\n")
    inline_text = [
        "".join(
            "\n" if child.type in {"softbreak", "hardbreak"} else child.content if child.type == "text" else ""
            for child in token.children or []
        )
        for token in MarkdownIt("commonmark").parse(task.body) if token.type == "inline"
    ]
    if operation == "finish":
        assert message in inline_text
    else:
        assert any(text.endswith(": " + message) for text in inline_text)
    for character in ("\u0085", "\u2028", "\u2029"):
        if character in message:
            assert character in path.read_bytes().decode("utf-8")
    if operation == "block":
        assert main([*argv, "resume", task_id, "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["data"]["blocked_reason"] == message
        assert main([*argv, "start", task_id, "--json"]) == 0
        capsys.readouterr()
        assert resolve_task(tmp_path, task_id).body == task.body


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_authored_frontmatter_keeps_unicode_inside_physical_lines(tmp_path: Path, capsys, newline: str) -> None:
    from tools.repoctl.cli import main

    path = tmp_path / "docs/tasks/authored.md"
    path.parent.mkdir(parents=True)
    owner = "alpha\u0085beta\u2028gamma\u2029delta<!-- literal -->"
    owner_line = "owner: " + json.dumps(owner, ensure_ascii=False) + newline
    body = f"## Handoff{newline}{newline}Preserve this authored body.{newline}"
    before = f"---{newline}id: authored{newline}status: todo{newline}" + owner_line + "---" + newline + body
    path.write_bytes(before.encode("utf-8"))
    argv = ["--workspace-root", str(tmp_path), "task"]

    assert main([*argv, "show", "authored", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["frontmatter"]["owner"] == owner
    assert main([*argv, "start", "authored", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    after = path.read_bytes().decode("utf-8")
    assert owner_line in after
    assert parse_frontmatter(after)[0]["owner"] == owner
    assert parse_frontmatter(after)[1] == body


def test_task_transition_preserves_private_file_mode(tmp_path: Path, capsys) -> None:
    import os
    import stat
    from tools.repoctl.cli import main

    if os.name != "posix":
        pytest.skip("POSIX permission bits")
    task_id, path = task_fixture(tmp_path)
    path.chmod(0o600)
    assert main(["--workspace-root", str(tmp_path), "task", "start", task_id, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert stat.S_IMODE(path.stat().st_mode) == 0o600



@pytest.mark.parametrize("section", ["Handoff", "Result", None])
@pytest.mark.parametrize("tail", [
    chr(96) * 3 + "text\nKeep this literal block.\n",
    "<pre>\nKeep this literal block.\n",
])
def test_lifecycle_note_is_a_document_paragraph_before_terminal_blocks(
    tmp_path: Path, capsys, section: str | None, tail: str,
) -> None:
    from markdown_it import MarkdownIt
    from tools.repoctl.cli import main

    prefix = f"## {section}\n\nOriginal context.\n\n" if section else "Original context.\n\n"
    body = prefix + tail
    task_id, path = task_fixture(tmp_path, body=body)
    argv = ["--workspace-root", str(tmp_path), "task"]
    assert main([*argv, "finish", task_id, "--summary", "Recorded result.", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    updated = resolve_task(tmp_path, task_id).body
    assert updated.endswith(tail)
    if section != "Result":
        assert body in updated
    assert main([*argv, "show", task_id, "--section", "Result", "--json"]) == 0
    log = json.loads(capsys.readouterr().out)["data"]["body"]
    assert "Recorded result." in MarkdownIt("commonmark").render(log)
    paragraphs = [
        token for token in MarkdownIt("commonmark").parse(updated)
        if token.type == "inline" and token.level == 1
        and "Recorded result." in "".join(child.content for child in token.children or [] if child.type == "text")
    ]
    assert len(paragraphs) == 1
    assert not any(token.type == "bullet_list_open" for token in MarkdownIt("commonmark").parse(updated))
    assert updated.count(chr(96) * 3) == body.count(chr(96) * 3)
    assert updated.count("<pre>") == body.count("<pre>")
    if section is None:
        assert updated.startswith("## Result\n\n")
        assert "## Content" not in updated



def test_task_create_keeps_a_literal_closing_hash_in_its_generated_title(tmp_path: Path, capsys) -> None:
    from markdown_it import MarkdownIt
    from tools.repoctl.cli import main

    title = "Header #"
    assert main(["--workspace-root", str(tmp_path), "task", "create", title, "--json"]) == 0
    created = json.loads(capsys.readouterr().out)["data"]
    task = resolve_task(tmp_path, created["task_id"])
    tokens = MarkdownIt("commonmark").parse(task.body)
    headings = [
        "".join(child.content for child in tokens[index + 1].children or [] if child.type == "text")
        for index, token in enumerate(tokens) if token.type == "heading_open" and token.tag == "h1"
    ]
    assert task.title == title
    assert headings == [title]


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_section_reads_preserve_authored_code_indentation(tmp_path: Path, capsys, newline: str) -> None:
    from tools.repoctl.cli import main

    content = "    python -m repair\n    next command\n\nKeep trailing spaces.  ".replace("\n", newline)
    body = "## Handoff" + newline * 2 + content + newline * 2
    task_id, path = task_fixture(tmp_path, body=body)
    before = path.read_bytes()
    argv = ["--workspace-root", str(tmp_path), "task"]
    assert main([*argv, "show", task_id, "--section", "Handoff", "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)["data"]["body"]
    assert shown == content
    assert main([*argv, "resume", task_id, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["handoff"] == content
    assert main([*argv, "show", task_id, "--section", "Handoff"]) == 0
    assert capsys.readouterr().out == content
    assert path.read_bytes() == before


def test_multiline_lifecycle_note_keeps_indented_paragraphs_literal(tmp_path: Path, capsys) -> None:
    from markdown_it import MarkdownIt
    from tools.repoctl.cli import main

    paragraphs = [
        "First line.",
        r"    literal `brackets` and \path &amp;",
        "\t<not markup>",
        "Last line.",
    ]
    message = "\n\n".join(paragraphs)
    task_id, path = task_fixture(tmp_path, body="## Handoff\n\nKeep authored context.\n")
    argv = ["--workspace-root", str(tmp_path), "task"]
    assert main([*argv, "block", task_id, "--reason", message, "--json"]) == 0
    capsys.readouterr()
    assert main([*argv, "show", task_id, "--section", "Execution Log", "--json"]) == 0
    tokens = MarkdownIt("commonmark").parse(json.loads(capsys.readouterr().out)["data"]["body"])
    assert not any(token.type in {"code_block", "fence", "html_block"} for token in tokens)
    actual = [
        "".join(child.content for child in token.children or [] if child.type == "text")
        for token in tokens if token.type == "inline"
    ]
    assert actual[0].endswith(": " + paragraphs[0])
    assert actual[1:] == paragraphs[1:]
    assert main([*argv, "resume", task_id, "--json"]) == 0
    resumed = json.loads(capsys.readouterr().out)["data"]
    assert resumed["blocked_reason"] == message
    assert resumed["handoff"] == "Keep authored context."
