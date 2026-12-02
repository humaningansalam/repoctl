import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from tools.repoctl import debug
from tools.repoctl.cli import main


def test_debug_uses_the_selected_workspace_without_logging_argument_values(tmp_path: Path, capsys):
    (tmp_path / "docs").mkdir()
    journal = tmp_path / debug.JOURNAL

    def call(*words):
        code = main(["--workspace-root", str(tmp_path), *words, "--json"])
        return code, json.loads(capsys.readouterr().out)

    assert call("version")[0] == 0
    assert not journal.exists()
    (tmp_path / "docs/repoctl.json").write_text('{"debug_mode":true}')
    (tmp_path / "docs/design.md").write_text("private search phrase")
    code, result = call("graph", "search", "private search phrase", "--workspace")
    assert code == 0 and result["data"]["results"][0]["path"] == "docs/design.md"
    assert call("task", "show", "private missing title")[0] == 2
    content = journal.read_text()
    assert "private" not in content
    search, failed = map(json.loads, content.splitlines())
    assert search["result"]["references"] == [{"path": "docs/design.md"}]
    assert failed["outcome"]["exit_code"] == 2
    assert call("task", "resume")[0] == 0
    assert json.loads(journal.read_bytes().splitlines()[-1])["result"]["status"] == "no_live"
    _, created = call("task", "create", "private handoff title", "--start", "--slug", "sample")
    assert call("task", "resume", created["data"]["task_id"])[0] == 0
    resumed = json.loads(journal.read_bytes().splitlines()[-1])
    assert resumed["result"]["references"] == [{"path": created["data"]["path"]}]
    assert "private" not in journal.read_text()
    historic = {"schema": debug.SCHEMA, "schema_version": 1, "command": "task.show",
                "timestamp": "2026-10-01T00:00:00+00:00", "outcome": {"exit_code": 0}}
    with journal.open("a") as out:
        out.write(json.dumps(historic) + "\ninvalid\n")
    before = journal.read_bytes()
    code, summary = call("debug", "summary")
    assert code == 0
    capture = summary["data"]["capture"]
    assert capture["enabled"] and capture["event_count"] == 6 and capture["invalid_event_count"] == 1
    assert summary["data"]["commands"]["graph.search"]["result_statuses"] == {"found": 1}
    assert journal.read_bytes() == before
    journal.unlink()
    journal.symlink_to(tmp_path / "docs/design.md")
    assert call("version")[0] == 0
    assert (tmp_path / "docs/design.md").read_text() == "private search phrase"


def test_debug_keeps_concurrent_events_and_marks_rotation(tmp_path: Path, monkeypatch):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/repoctl.json").write_text('{"debug_mode":true}')

    def record(_):
        debug.record_command(tmp_path, {"command": "version", "data": {}, "problems": [], "warnings": []},
                             exit_code=0, duration_ms=2, argv=["version"])

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(record, range(12)))
    assert debug.debug_summary(tmp_path)["capture"]["event_count"] == 12
    journal = tmp_path / debug.JOURNAL
    monkeypatch.setattr(debug, "MAX_BYTES", journal.stat().st_size)
    record(0)
    capture = debug.debug_summary(tmp_path)["capture"]
    assert capture["incomplete"] and capture["event_count"] == 1
