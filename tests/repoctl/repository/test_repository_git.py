import subprocess
from pathlib import Path

from tools.repoctl import repository_git
from tools.repoctl.repositories import RepoTarget, RepositoryIdentitySource


def target_at(path: Path) -> RepoTarget:
    return RepoTarget("main", path, "repos/main", RepositoryIdentitySource.PINNED)


def run_git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def init_git_repo(path: Path) -> None:
    path.mkdir()
    run_git(path, "init", "-b", "main")
    (path / "README.md").write_text("# fixture\n")
    run_git(path, "add", "README.md")
    run_git(path, "-c", "user.name=repoctl-test", "-c", "user.email=repoctl@example.invalid", "commit", "-m", "fixture")


def test_observe_repo_git_state_requires_independent_git_root(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()

    state = repository_git.observe_repo_git_state(target_at(repo))

    assert state.available is False
    assert state.repo_id == "main"
    assert state.repo_path == "repos/main"
    assert state.problem_code == ""


def test_observe_repo_git_state_accepts_independent_repository(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    init_git_repo(repo)

    state = repository_git.observe_repo_git_state(target_at(repo))

    assert state.available is True
    assert state.repo_id == "main"
    assert state.repo_path == "repos/main"
    assert state.problem_code == ""


def test_observe_repo_git_state_accepts_linked_worktree(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    worktree = tmp_path / "linked"
    init_git_repo(repo)
    run_git(repo, "worktree", "add", "-b", "linked", str(worktree))
    assert (worktree / ".git").is_file()

    state = repository_git.observe_repo_git_state(target_at(worktree))

    assert state.available is True
    assert state.repo_id == "main"
    assert state.repo_path == "repos/main"


def test_observe_repo_git_state_reports_git_command_failure(
    tmp_path: Path, monkeypatch,
) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)

    def missing_git(*_args, **_kwargs):
        raise FileNotFoundError("git is unavailable")

    monkeypatch.setattr(repository_git.subprocess, "run", missing_git)

    state = repository_git.observe_repo_git_state(target_at(repo))

    assert state.available is False
    assert state.reason == "git is unavailable"
    assert state.problem_code == repository_git.GIT_COMMAND_FAILED_CODE
