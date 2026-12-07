from __future__ import annotations
from tests.repoctl.workspace.test_check import write_workspace

import json
from hashlib import sha256
from pathlib import Path

import pytest

from tools.repoctl.cli import main



def test_backlog_list_returns_freeform_items_without_interpreting_fields(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    title = "Add percentage discount support"
    (tmp_path / "docs/BOARD.md").write_text(
        "# BOARD\n\n## Board\n\n## Backlog\n\n"
        f"- {title}\n"
        "  - Area: backend\n"
        "  - Repo ref: repo\n"
        "  - Likely files: `repos/src/pricing.py`, `repos/tests/test_pricing.py`\n"
        "  - Expected behavior: add apply_discount and reject invalid percentages\n"
        "  - Validation: `cd repos && python -m unittest tests/test_pricing.py`\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    assert main(["backlog", "list", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    raw = "\n".join(
        [
            f"- {title}",
            "  - Area: backend",
            "  - Repo ref: repo",
            "  - Likely files: `repos/src/pricing.py`, `repos/tests/test_pricing.py`",
            "  - Expected behavior: add apply_discount and reject invalid percentages",
            "  - Validation: `cd repos && python -m unittest tests/test_pricing.py`",
        ]
    )
    assert payload["ok"] is True
    assert payload["command"] == "backlog.list"
    assert payload["warnings"] == []
    assert payload["data"]["items"] == [
        {"id": "BL-" + sha256(raw.encode("utf-8")).hexdigest()[:12], "title": title, "raw": raw, "line_start": 7, "line_end": 12}
    ]


def test_backlog_add_show_remove_manage_raw_blocks(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    (tmp_path / "docs/BOARD.md").write_text("# BOARD\n\n## Board\n\n- docs/tasks/T-20260609184046Z--alpha.md\n\n## Backlog\n\n<!-- backlog -->\n", encoding="utf-8")
    body = tmp_path / "backlog.md"
    body.write_text("Area: backend\nLikely files: free text only\n", encoding="utf-8")
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    assert main(["backlog", "add", "Add discount support", "--body-file", str(body), "--json"]) == 0
    added = json.loads(capsys.readouterr().out)["data"]["item"]
    assert added["raw"] == "-   Add discount support\n\n    Area: backend\n    Likely files: free text only"

    assert main(["backlog", "show", added["id"], "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)["data"]["item"]
    assert shown == added

    assert main(["backlog", "remove", added["id"], "--json"]) == 0
    removed = json.loads(capsys.readouterr().out)["data"]["item"]
    assert removed == added
    board = (tmp_path / "docs/BOARD.md").read_text(encoding="utf-8")
    assert "Add discount support" not in board
    assert "- docs/tasks/T-20260609184046Z--alpha.md" in board.split("## Board", 1)[1].split("## Backlog", 1)[0]


def test_backlog_add_rejects_multiline_title(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    assert main(["backlog", "add", "Bad\nTitle", "--json"]) == 2

    payload = json.loads(capsys.readouterr().out)
    assert payload["problems"][0]["code"] == "invalid_title"


def test_backlog_add_body_file_keeps_bullets_inside_raw_block(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    body = tmp_path / "body.md"
    body.write_text("- looks like another item\nplain note\n", encoding="utf-8")
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    assert main(["backlog", "add", "Parent backlog", "--body-file", str(body), "--json"]) == 0

    added = json.loads(capsys.readouterr().out)["data"]["item"]
    assert added["raw"] == "-   Parent backlog\n\n    - looks like another item\n    plain note"
    assert main(["backlog", "list", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload["data"]["items"]) == 1
    assert payload["data"]["items"][0] == added


def test_backlog_list_does_not_attach_unindented_comments_to_raw_block(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    (tmp_path / "docs/BOARD.md").write_text(
        "# BOARD\n\n## Board\n\n## Backlog\n\n- First item\n<!-- separator comment -->\n- Second item\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    assert main(["backlog", "list", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert [item["raw"] for item in payload["data"]["items"]] == ["- First item", "- Second item"]
    assert payload["data"]["items"][0]["line_end"] == payload["data"]["items"][0]["line_start"]


def test_duplicate_add_keeps_original_addressable(tmp_path: Path, capsys) -> None:
    argv = ["--workspace-root", str(tmp_path), "backlog"]
    assert main([*argv, "add", "Review renewal", "--json"]) == 0
    original = json.loads(capsys.readouterr().out)["data"]["item"]
    board = tmp_path / "docs/BOARD.md"
    before = board.read_bytes()

    assert main([*argv, "add", "Review renewal", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["problems"][0]["code"] == "duplicate_backlog_id"
    assert board.read_bytes() == before
    assert main([*argv, "remove", original["id"], "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["item"] == original


def test_backlog_duplicate_raw_blocks_cannot_be_removed_by_ambiguous_id(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    (tmp_path / "docs/BOARD.md").write_text("# BOARD\n\n## Board\n\n## Backlog\n\n- Duplicate item\n- Duplicate item\n", encoding="utf-8")
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    assert main(["backlog", "list", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    backlog_id = payload["data"]["items"][0]["id"]
    assert payload["data"]["items"][0]["line_start"] == payload["data"]["items"][0]["line_end"]

    assert main(["backlog", "remove", backlog_id, "--json"]) == 2
    error = json.loads(capsys.readouterr().out)
    assert error["problems"][0]["code"] == "duplicate_backlog_id"


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_backlog_markdown_body_roundtrip_preserves_board_sections(tmp_path: Path, monkeypatch, capsys, newline: str) -> None:
    write_workspace(tmp_path)
    board = tmp_path / "docs/BOARD.md"
    original = (
        "# Board\n\n## Board\n\nKeep the active work here.\n\n"
        "## Backlog\n\n- Existing item\n  Keep its notes.\n\n"
        "## Notes\n\nKeep the other section.\n"
    )
    original = original.replace("\n", newline)
    board.write_bytes(original.encode("utf-8"))
    body = tmp_path / "body.md"
    body.write_text(
        "Motivation.\n\n## Details\n\n- First step\n  - Nested step\n\n"
        "## Backlog\n\nThis heading belongs to the item.\n",
        encoding="utf-8",
    )
    expected = (
        "-   Cache expiry\n\n    Motivation.\n\n    ## Details\n\n"
        "    - First step\n      - Nested step\n\n    ## Backlog\n\n"
        "    This heading belongs to the item."
    )
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    assert main(["backlog", "add", "Cache expiry", "--body-file", str(body), "--json"]) == 0
    added = json.loads(capsys.readouterr().out)["data"]["item"]
    assert added["raw"] == expected.replace("\n", newline)

    assert main(["backlog", "show", added["id"], "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["item"] == added

    assert main(["backlog", "remove", added["id"], "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["item"] == added
    assert board.read_bytes() == original.encode("utf-8")


def test_backlog_reads_existing_nested_headings_without_changing_neighbors(tmp_path: Path, monkeypatch, capsys) -> None:
    write_workspace(tmp_path)
    board = tmp_path / "docs/BOARD.md"
    before = (
        "# Board\n\n```markdown\n- Example list\n  ```\n\n"
        "## Backlog\n\n- First item\n  Keep first notes.\n\n"
    )
    selected = (
        "- Selected item\nlazy paragraph continuation\n  Existing description.\n\n"
        "  ## Details\n\n  - Child item\n    - Grandchild\n\n"
        "  ## Backlog\n\n  Still part of the selected item.\n"
    )
    after = "\n- Last item\n  Keep last notes.\n\n## Notes\n\nKeep this section.\n"
    board.write_text(before + selected + after, encoding="utf-8")
    monkeypatch.setenv("REPOCTL_WORKSPACE_ROOT", str(tmp_path))

    assert main(["backlog", "list", "--json"]) == 0
    items = json.loads(capsys.readouterr().out)["data"]["items"]
    assert [item["title"] for item in items] == ["First item", "Selected item", "Last item"]
    assert items[1]["raw"] == selected.rstrip("\n")

    assert main(["backlog", "show", items[1]["id"], "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["item"] == items[1]

    assert main(["backlog", "remove", items[1]["id"], "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["item"] == items[1]
    assert board.read_text(encoding="utf-8") == before + after.lstrip("\n")


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
@pytest.mark.parametrize("final_newline", [False, True])
def test_backlog_remove_fenced_item_preserves_neighbor_source(
    tmp_path: Path, capsys, newline: str, final_newline: bool,
) -> None:
    board = tmp_path / "docs/BOARD.md"
    board.parent.mkdir()
    before = "# Board\n\n## Backlog\n\n".replace("\n", newline)
    selected = "- Selected item\n\n  ```text\n  sample\n    ```\n\n".replace("\n", newline)
    after = (
        "- Neighbor\n  Keep neighbor.\n \t \n## Notes\n\n"
        "Keep notes.\u2028Keep this on the same source line.  "
        + ("\n" if final_newline else "")
    ).replace("\n", newline)
    original = before + selected + after
    board.write_bytes(original.encode("utf-8"))
    argv = ["--workspace-root", str(tmp_path), "backlog"]

    assert main([*argv, "list", "--json"]) == 0
    listing = json.loads(capsys.readouterr().out)
    assert listing["ok"] is True
    items = listing["data"]["items"]
    assert [item["title"] for item in items] == ["Selected item", "Neighbor"]
    expected_raw = selected.rstrip("\r\n")
    assert items[0]["raw"] == expected_raw
    assert items[0]["id"] == "BL-" + sha256(expected_raw.encode("utf-8")).hexdigest()[:12]
    assert (items[0]["line_start"], items[0]["line_end"]) == (5, 9)

    assert main([*argv, "show", items[0]["id"], "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["item"] == items[0]
    assert board.read_bytes() == original.encode("utf-8")

    assert main([*argv, "remove", items[0]["id"], "--json"]) == 0
    removed = json.loads(capsys.readouterr().out)
    assert removed["ok"] is True
    assert removed["data"]["item"] == items[0]
    assert board.read_bytes() == (before + after).encode("utf-8")


def test_backlog_add_preserves_unicode_characters_inside_physical_lines(tmp_path: Path, capsys) -> None:
    board = tmp_path / "docs/BOARD.md"
    board.parent.mkdir()
    board.write_text("# Board\n\n## Backlog\n", encoding="utf-8")
    body = tmp_path / "body.md"
    body.write_bytes(
        "alpha\u0085## Details\u2028- keep literal marker\r\n"
        "next physical line\rlast physical line\n".encode("utf-8")
    )
    argv = ["--workspace-root", str(tmp_path), "backlog"]

    assert main([*argv, "add", "Unicode body", "--body-file", str(body), "--json"]) == 0
    added = json.loads(capsys.readouterr().out)["data"]["item"]
    assert added["raw"] == (
        "-   Unicode body\n\n    alpha\u0085## Details\u2028- keep literal marker\n"
        "    next physical line\n    last physical line"
    )

    assert main([*argv, "show", added["id"], "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["item"] == added
    assert board.read_bytes().endswith((added["raw"] + "\n").encode("utf-8"))



@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("title", [
    "--", "---", "- -", "1. follow-up", "**literal**", "<!-- note -->", "&amp;", r"\*",
    chr(96) + "code" + chr(96), "alpha\u0085beta\u2028gamma\u2029delta",
])
def test_backlog_plain_titles_roundtrip_without_selecting_an_existing_item(
    tmp_path: Path, capsys, existing: bool, title: str,
) -> None:
    board = tmp_path / "docs/BOARD.md"
    board.parent.mkdir()
    before = "# Board\n\n## Backlog\n\n" + ("- Existing item\n\n" if existing else "")
    board.write_text(before, encoding="utf-8")
    argv = ["--workspace-root", str(tmp_path), "backlog"]

    assert main([*argv, "add", "--json", "--", title]) == 0
    added = json.loads(capsys.readouterr().out)["data"]["item"]
    assert added["title"] == title
    assert main([*argv, "list", "--json"]) == 0
    items = json.loads(capsys.readouterr().out)["data"]["items"]
    assert [item["title"] for item in items] == (["Existing item"] if existing else []) + [title]
    assert items[-1] == added
    assert main([*argv, "show", added["id"], "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["item"] == added
    assert main([*argv, "remove", added["id"], "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["item"] == added
    assert board.read_bytes() == before.encode("utf-8")


def test_backlog_authored_title_keeps_raw_source_and_returns_inline_text(tmp_path: Path, capsys) -> None:
    board = tmp_path / "docs/BOARD.md"
    board.parent.mkdir()
    raw = "- **Plan** [API](api.md) " + chr(96) + "&amp;" + chr(96)
    original = "# Board\n\n## Backlog\n\n" + raw + "\n"
    board.write_text(original, encoding="utf-8")

    assert main(["--workspace-root", str(tmp_path), "backlog", "list", "--json"]) == 0
    item = json.loads(capsys.readouterr().out)["data"]["items"][0]
    assert item["title"] == "Plan API &amp;"
    assert item["raw"] == raw
    assert item["id"] == "BL-" + sha256(raw.encode("utf-8")).hexdigest()[:12]
    assert board.read_bytes() == original.encode("utf-8")


@pytest.mark.parametrize("body_text", [
    "    print('first')\n    print('second')\n",
    "\n    print('first')\n    print('second')\n\n",
    "\tprint('first')\n\tprint('second')\n",
])
def test_backlog_body_file_preserves_its_first_code_block(
    tmp_path: Path, capsys, body_text: str,
) -> None:
    from markdown_it import MarkdownIt

    board = tmp_path / "docs/BOARD.md"
    board.parent.mkdir()
    board.write_text("# Board\n\n## Backlog\n\n", encoding="utf-8")
    body = tmp_path / "body.md"
    body.write_bytes(body_text.encode("utf-8"))
    assert main(["--workspace-root", str(tmp_path), "backlog", "add", "Code example",
                 "--body-file", str(body), "--json"]) == 0
    added = json.loads(capsys.readouterr().out)["data"]["item"]
    parser = MarkdownIt("commonmark")
    original_code = [token.content for token in parser.parse(body_text) if token.type == "code_block"]
    added_code = [token.content for token in parser.parse(added["raw"]) if token.type == "code_block"]
    assert original_code
    assert added_code == original_code
    assert body.read_bytes() == body_text.encode("utf-8")


@pytest.mark.parametrize("operation", ["add", "remove"])
def test_backlog_publish_preserves_a_concurrent_document_edit(
    tmp_path: Path, monkeypatch, capsys, operation: str,
) -> None:
    from tools.repoctl import board as board_module

    board = tmp_path / "docs/BOARD.md"
    board.parent.mkdir()
    before = "# Board\n\n## Backlog\n\n- Original item\n"
    board.write_text(before, encoding="utf-8")
    concurrent = before + "\n- Human edit\n"
    function_name = "add_backlog_item" if operation == "add" else "remove_backlog_item"
    prepare = getattr(board_module, function_name)

    def prepare_then_edit(*args, **kwargs):
        result = prepare(*args, **kwargs)
        board.write_text(concurrent, encoding="utf-8")
        return result

    monkeypatch.setattr(board_module, function_name, prepare_then_edit)
    item_id = "BL-" + sha256(b"- Original item").hexdigest()[:12]
    arguments = ["add", "New item"] if operation == "add" else ["remove", item_id]
    assert main(["--workspace-root", str(tmp_path), "backlog", *arguments, "--json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] is False
    assert result["problems"][0]["code"] == "board_changed"
    assert board.read_bytes() == concurrent.encode("utf-8")



@pytest.mark.parametrize("tail", [
    chr(96) * 3 + "text\nKeep this literal block.\n",
    "<pre>\nKeep this literal block.\n",
])
def test_backlog_add_keeps_a_terminal_document_block_intact(
    tmp_path: Path, capsys, tail: str,
) -> None:
    board = tmp_path / "docs/BOARD.md"
    board.parent.mkdir()
    original = "# Board\n\n## Backlog\n\n- Existing item\n\n" + tail
    board.write_bytes(original.encode("utf-8"))
    argv = ["--workspace-root", str(tmp_path), "backlog"]

    assert main([*argv, "add", "New item", "--json"]) == 0
    added = json.loads(capsys.readouterr().out)["data"]["item"]
    assert added["title"] == "New item"
    assert board.read_bytes().endswith(tail.encode("utf-8"))
    assert main([*argv, "list", "--json"]) == 0
    assert [item["title"] for item in json.loads(capsys.readouterr().out)["data"]["items"]] == [
        "Existing item", "New item",
    ]
    assert main([*argv, "remove", added["id"], "--json"]) == 0
    capsys.readouterr()
    assert board.read_bytes() == original.encode("utf-8")


@pytest.mark.parametrize("marker", ["* ", "+ ", "-\t", "  - "])
def test_backlog_reads_commonmark_bullets_and_removes_only_selected_item(tmp_path: Path, capsys, marker: str) -> None:
    from tools.repoctl.cli import main

    board = tmp_path / "docs/BOARD.md"
    board.parent.mkdir()
    prefix = "# Board\n\n## Backlog\n\n"
    selected = marker + "Selected item\n\n"
    suffix = "## Notes\n\nKeep this section.\n"
    board.write_text(prefix + selected + suffix)
    argv = ["--workspace-root", str(tmp_path), "backlog"]
    assert main([*argv, "list", "--json"]) == 0
    items = json.loads(capsys.readouterr().out)["data"]["items"]
    assert len(items) == 1
    assert items[0]["title"] == "Selected item"
    assert items[0]["raw"] == selected.rstrip("\n")
    assert main([*argv, "remove", items[0]["id"], "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["item"] == items[0]
    assert board.read_text() == prefix + suffix
