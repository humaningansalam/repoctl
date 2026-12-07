from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tools.repoctl.io import RepoctlError
from tools.repoctl.inventory import file_inventory
from tools.repoctl.repositories import (
    adopt_repositories,
    repo_layout,
    require_repo_target,
    resolve_repo_selector_path,
    RepoSelectorStatus,
)


def init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(
        ["git", "config", "user.email", "tests@example.invalid"], cwd=repo, check=True
    )
    subprocess.run(["git", "config", "user.name", "Tests"], cwd=repo, check=True)


def commit_all(repo: Path) -> None:
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "fixture"], cwd=repo, check=True)


def write_settings(root: Path, data: dict) -> None:
    path = root / "docs/repoctl.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data) + "\n", encoding="utf-8")


def test_single_direct_repository_and_git_worktree(tmp_path: Path) -> None:
    source = tmp_path / "source"
    init_repo(source)
    (source / "app.py").write_text("answer = 42\n")
    commit_all(source)
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(tmp_path / "repos"), "HEAD"],
        cwd=source,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    selected = require_repo_target(tmp_path)
    assert (selected.id, selected.display_path) == ("main", "repos")
    assert (selected.root_path / ".git").is_file()


@pytest.mark.parametrize(("relative", "identity"), [("repos", "service"), (".", "main")])
def test_pin_direct_repository_and_retry(tmp_path: Path, relative: str, identity: str) -> None:
    init_repo(tmp_path / relative)
    assert require_repo_target(tmp_path).id == "main"

    selected = adopt_repositories(tmp_path, path=relative, repo_id=identity).targets
    assert [target.to_dict() for target in selected] == [
        {"id": identity, "path": relative, "identity_source": "pinned"}
    ]
    settings = {"repositories": [{"id": identity, "path": relative, "note": "owned by project"}]}
    write_settings(tmp_path, settings)
    path = tmp_path / "docs/repoctl.json"
    before = path.read_bytes()
    assert adopt_repositories(tmp_path, path=relative).targets == selected
    with pytest.raises(RepoctlError, match="duplicate"):
        adopt_repositories(tmp_path, path=relative, repo_id="different")
    assert adopt_repositories(tmp_path, all_candidates=True).targets == selected
    assert path.read_bytes() == before

    init_repo(tmp_path / "extra")
    adopt_repositories(tmp_path, path="extra", repo_id="extra")
    assert json.loads(path.read_bytes())["repositories"] == [
        *settings["repositories"], {"id": "extra", "path": "extra"}
    ]


@pytest.mark.parametrize("explicit_settings", [False, True])
def test_bulk_adoption_pins_the_direct_repository_as_main(tmp_path: Path, explicit_settings: bool) -> None:
    init_repo(tmp_path / "repos")
    if explicit_settings:
        write_settings(tmp_path, {"repositories": []})
        assert repo_layout(tmp_path).candidates[0].suggested_id == "main"
    layout = adopt_repositories(tmp_path, all_candidates=True)
    assert [target.to_dict() for target in layout.targets] == [
        {"id": "main", "path": "repos", "identity_source": "pinned"}
    ]
    assert adopt_repositories(tmp_path, path="repos") == layout
    assert adopt_repositories(tmp_path, all_candidates=True) == layout


@pytest.mark.parametrize("explicit_settings", [False, True])
def test_direct_checkout_discovers_independent_children_before_adoption(
    tmp_path: Path, explicit_settings: bool,
) -> None:
    direct = tmp_path / "repos"
    init_repo(direct)
    (direct / "app.py").write_text("answer = 42\n")
    commit_all(direct)
    subprocess.run(["git", "worktree", "add", "--detach", str(direct / "feature"), "HEAD"],
                   cwd=direct, check=True, capture_output=True)
    subprocess.run(["git", "clone", "-q", str(direct), str(direct / "library")], check=True)
    if explicit_settings:
        write_settings(tmp_path, {"repositories": []})

    layout = repo_layout(tmp_path)
    expected_candidates = ["repos", "repos/library"] if explicit_settings else ["repos/library"]
    assert [candidate.display_path for candidate in layout.candidates] == expected_candidates
    layout = adopt_repositories(tmp_path, all_candidates=True)
    assert [(target.id, target.display_path) for target in layout.targets] == [
        ("main", "repos"), ("library", "repos/library")
    ]
    assert not layout.candidates
    assert adopt_repositories(tmp_path, all_candidates=True) == layout


def test_registered_repository_excludes_its_worktrees_but_not_clones(tmp_path: Path) -> None:
    source = tmp_path / "repos/main"
    init_repo(source)
    (source / "app.py").write_text("answer = 42\n")
    commit_all(source)
    worktree = tmp_path / "repos/feature"
    clone = tmp_path / "repos/clone"
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(worktree), "HEAD"],
        cwd=source,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    subprocess.run(
        ["git", "clone", "-q", str(source), str(clone)],
        check=True,
    )
    (worktree / "worktree_only.py").write_text("feature = True\n")
    (clone / "clone_only.py").write_text("independent = True\n")

    assert [r.display_path for r in repo_layout(tmp_path).candidates] == ["repos/clone", "repos/main"]
    adopt_repositories(tmp_path, path="repos/main", repo_id="main")
    layout = repo_layout(tmp_path)

    assert [(target.id, target.display_path) for target in layout.targets] == [
        ("main", "repos/main")
    ]
    assert [candidate.display_path for candidate in layout.candidates] == ["repos/clone"]
    files, problems, data = file_inventory(tmp_path)
    assert not problems
    assert data["repository"]["path"] == "repos/main"
    assert {file.path for file in files} == {"app.py"}


@pytest.mark.parametrize("existing", [False, True])
def test_adoption_preserves_settings_edited_during_discovery(tmp_path: Path, monkeypatch, existing: bool) -> None:
    from tools.repoctl import repositories

    init_repo(tmp_path / "repos/app")
    settings = tmp_path / "docs/repoctl.json"
    settings.parent.mkdir()
    if existing:
        settings.write_bytes(b'{"repositories":[]}\r\n')
    edited = b'{"repositories":[],"project_note":"from editor"}\r\n'
    discover = repositories._discover_git_roots

    def edit_then_discover(root: Path) -> list[str]:
        settings.write_bytes(edited)
        return discover(root)

    monkeypatch.setattr(repositories, "_discover_git_roots", edit_then_discover)
    with pytest.raises(RepoctlError) as exc:
        adopt_repositories(tmp_path, path="repos/app")
    assert exc.value.code == ("workspace_settings_changed" if existing else "destination_exists")
    assert settings.read_bytes() == edited


def test_linked_checkouts_remain_selectable_when_the_primary_is_outside_the_workspace(tmp_path: Path, monkeypatch) -> None:
    from tools.repoctl.io import find_workspace_root

    primary = tmp_path / "source"
    workspace = tmp_path / "workspace"
    init_repo(primary)
    (primary / "app.py").write_text("answer = 42\n")
    commit_all(primary)
    (workspace / "repos").mkdir(parents=True)
    expected = []
    for name in ("first", "second"):
        rel = f"repos/{name}"
        subprocess.run(["git", "worktree", "add", "--detach", str(workspace / rel), "HEAD"],
                       cwd=primary, check=True, capture_output=True)
        expected.append(rel)
        assert [candidate.display_path for candidate in repo_layout(workspace).candidates] == expected
    assert not adopt_repositories(workspace, path="repos/second", repo_id="product").candidates
    monkeypatch.delenv("REPOCTL_WORKSPACE_ROOT", raising=False)
    monkeypatch.chdir(workspace / "repos/second")
    assert find_workspace_root() == workspace
    assert require_repo_target(workspace).id == "product"


def test_explicit_paths_do_not_require_a_repos_directory(tmp_path: Path) -> None:
    init_repo(tmp_path / "git/product")
    selected = adopt_repositories(
        tmp_path, path="git/product", repo_id="product"
    ).targets[0]
    assert selected.display_path == "git/product"
    assert require_repo_target(tmp_path, repo_id="product") == selected


def test_registered_repo_remains_usable_when_an_unregistered_repo_exists(
    tmp_path: Path,
) -> None:
    init_repo(tmp_path / "repos/web")
    init_repo(tmp_path / "repos/api")
    adopt_repositories(tmp_path, path="repos/web", repo_id="web")
    assert require_repo_target(tmp_path, repo_id="web").display_path == "repos/web"
    assert [item.display_path for item in repo_layout(tmp_path).candidates] == [
        "repos/api"
    ]


def test_multiple_registered_repositories_require_an_explicit_selector(
    tmp_path: Path, monkeypatch, capsys,
) -> None:
    from tools.repoctl.cli import main
    from tools.repoctl.io import find_workspace_root

    init_repo(tmp_path)
    monkeypatch.delenv("REPOCTL_WORKSPACE_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    for name in ("web", "api"):
        init_repo(tmp_path / "repos" / name)
    adopt_repositories(tmp_path, all_candidates=True)
    with pytest.raises(RepoctlError, match="repo-id"):
        require_repo_target(tmp_path)
    assert require_repo_target(tmp_path, repo_id="api").display_path == "repos/api"
    web = tmp_path / "repos/web"
    # Offline siblings retain their registration and cannot take over this checkout.
    (tmp_path / "repos/api").rename(tmp_path / "offline")
    (web / "src").mkdir()
    monkeypatch.chdir(web / "src")
    assert find_workspace_root() == tmp_path
    assert require_repo_target(tmp_path).id == "web"
    with pytest.raises(RepoctlError) as unavailable:
        require_repo_target(tmp_path, repo_id="api")
    assert unavailable.value.code == "repository_git_unavailable"
    assert main(["task", "create", "Review rendering", "--json"]) == 0
    created = json.loads(capsys.readouterr().out)["data"]
    content = (tmp_path / created["path"]).read_text()
    assert 'repo_id: "web"' in content
    assert main(["knowledge", "add", "--claim", "Rendering is synchronous", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["record"]["repo_id"] == "web"
    assert main(["task", "resume", created["task_id"], "--repo-id", "api", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["problems"][0]["code"] == "task_scope_mismatch"


@pytest.mark.parametrize("relative", ["../elsewhere", "/elsewhere"])
def test_repository_paths_cannot_escape_workspace(
    tmp_path: Path, relative: str
) -> None:
    write_settings(tmp_path, {"repositories": [{"id": "app", "path": relative}]})
    with pytest.raises(RepoctlError):
        repo_layout(tmp_path)


def test_repository_alias_cannot_duplicate_one_real_root(tmp_path: Path) -> None:
    init_repo(tmp_path / "app")
    (tmp_path / "alias").symlink_to(tmp_path / "app", target_is_directory=True)
    write_settings(
        tmp_path,
        {
            "repositories": [
                {"id": "app", "path": "app"},
                {"id": "alias", "path": "alias"},
            ]
        },
    )
    with pytest.raises(RepoctlError, match="duplicate"):
        repo_layout(tmp_path)


def test_explicit_nested_git_repository_is_valid(tmp_path: Path) -> None:
    init_repo(tmp_path / "app")
    init_repo(tmp_path / "app/module")
    write_settings(
        tmp_path,
        {
            "repositories": [
                {"id": "app", "path": "app"},
                {"id": "module", "path": "app/module"},
            ]
        },
    )
    assert (
        require_repo_target(tmp_path, repo_id="module").root_path
        == tmp_path / "app/module"
    )


def test_selector_reports_ambiguous_repository_and_workspace_paths() -> None:
    result = resolve_repo_selector_path(
        "repos/app.py", repository_path="repos", known_paths={"repos/app.py", "app.py"}
    )
    assert result.status == RepoSelectorStatus.AMBIGUOUS
    assert set(result.candidates) == {"repos/app.py", "app.py"}


def test_inventory_uses_git_ignore_and_preserves_unusual_filenames(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repos"
    init_repo(repo)
    (repo / ".gitignore").write_text("ignored.py\n")
    (repo / "ignored.py").write_text("secret = 1\n")
    name = " leading\n한글.py"
    (repo / name).write_text("value = 1\n")
    (repo / "linked.py").symlink_to(tmp_path / "outside.py")
    files, problems, _ = file_inventory(tmp_path)
    assert not problems
    by_path = {item.path: item for item in files}
    assert name in by_path
    assert "ignored.py" not in by_path
    assert by_path["linked.py"].classification == "excluded"


def test_plain_git_root_is_a_source_repository_without_task_documents(tmp_path: Path, monkeypatch, capsys) -> None:
    from tools.repoctl.cli import main

    init_repo(tmp_path)
    (tmp_path / "app.py").write_text("def run():\n    return 1\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("REPOCTL_WORKSPACE_ROOT", raising=False)
    assert main(["index", "code", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["repository"]["path"] == "."
    assert next(item for item in data["files"] if item["path"] == "app.py")["symbols"] == ["run"]
    assert not (tmp_path / "docs/tasks").exists()


def test_empty_repository_configuration_allows_workspace_documents(tmp_path: Path) -> None:
    write_settings(tmp_path, {"repositories": []})
    assert repo_layout(tmp_path).targets == ()


@pytest.mark.parametrize("command", [("repo", "list"), ("check",)])
def test_discovery_reports_an_unavailable_git_executable(tmp_path: Path, command: tuple[str, ...]) -> None:
    init_repo(tmp_path)
    runtime = Path(__file__).resolve().parents[3]
    result = subprocess.run(
        [sys.executable, "-P", "-B", "-m", "tools.repoctl",
         "--workspace-root", str(tmp_path), *command, "--json"],
        cwd=tmp_path,
        env={**os.environ, "PATH": "", "PYTHONPATH": str(runtime)},
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 2, result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert payload["command"] == ".".join(command)
    assert payload["problems"][0]["code"] == "io_error"


@pytest.mark.parametrize("failure", ["unreadable", "changed"])
def test_working_tree_identity_reports_failed_reads_without_inventing_content(tmp_path: Path, monkeypatch, failure: str) -> None:
    from tools.repoctl.git import repo_file_state_records

    init_repo(tmp_path / "repos")
    source = tmp_path / "repos/app.py"
    source.write_text("value = 1\n")
    original_open = Path.open

    def open_file(path, *args, **kwargs):
        if path != source or args != ("rb",):
            return original_open(path, *args, **kwargs)
        if failure == "unreadable":
            raise PermissionError("source cannot be read")
        stream = original_open(path, *args, **kwargs)
        path.write_text("value = 2\n")
        return stream

    monkeypatch.setattr(Path, "open", open_file)
    records, state = repo_file_state_records(tmp_path, paths=["app.py"])
    assert records == {}
    assert not state.available
    expected = "repository_file_unreadable" if failure == "unreadable" else "repository_file_changed_during_read"
    assert state.problem_code == expected
    assert "app.py" in state.reason


def test_adoption_uses_usable_distinct_suggestions_for_real_checkout_names(tmp_path: Path) -> None:
    for name in ("My.App", "my-app", "제품", "repo", "2026-service"):
        init_repo(tmp_path / "repos" / name)
    suggestions = {c.display_path: c.suggested_id for c in repo_layout(tmp_path).candidates}
    assert suggestions == {
        "repos/My.App": "my-app-2", "repos/my-app": "my-app",
        "repos/제품": "repo-2", "repos/repo": "repo", "repos/2026-service": "repo-2026-service",
    }
    chosen = adopt_repositories(tmp_path, path="repos/My.App")
    assert chosen.targets[0].id == suggestions["repos/My.App"]
    all_targets = adopt_repositories(tmp_path, all_candidates=True).targets
    assert {r.display_path: r.id for r in all_targets} == suggestions
    assert adopt_repositories(tmp_path, all_candidates=True).targets == all_targets


def test_adopt_rejects_conflicting_scope_without_registering_other_repos(tmp_path: Path) -> None:
    init_repo(tmp_path / "repos/one")
    init_repo(tmp_path / "repos/two")
    with pytest.raises(RepoctlError, match="--all"):
        adopt_repositories(tmp_path, all_candidates=True, path="repos/one")
    assert not (tmp_path / "docs/repoctl.json").exists()
