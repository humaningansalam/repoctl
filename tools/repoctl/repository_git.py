from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


GIT_COMMAND_FAILED_CODE = "git_observation_command_failed"


class GitRepositoryTarget(Protocol):
    id: str
    display_path: str
    root_path: Path


@dataclass(frozen=True)
class RepoGitState:
    available: bool
    reason: str = ""
    repo_id: str = ""
    repo_path: str = ""
    problem_code: str = ""


def observe_repo_git_state(target: GitRepositoryTarget) -> RepoGitState:
    repo = target.root_path
    if not (repo / ".git").exists():
        return RepoGitState(
            False,
            f"{target.display_path}/ is not an independent git repository",
            target.id,
            target.display_path,
        )
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=repo,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    except OSError as exc:
        return RepoGitState(
            False,
            str(exc),
            target.id,
            target.display_path,
            GIT_COMMAND_FAILED_CODE,
        )
    if result.returncode != 0:
        return RepoGitState(
            False,
            f"{target.display_path}/ git metadata is not usable",
            target.id,
            target.display_path,
        )
    try:
        top = Path(result.stdout.strip()).resolve()
        if top != repo.resolve():
            return RepoGitState(
                False,
                f"{target.display_path}/ git resolves outside repository root",
                target.id,
                target.display_path,
            )
    except OSError:
        return RepoGitState(
            False,
            f"{target.display_path}/ git root cannot be resolved",
            target.id,
            target.display_path,
        )
    return RepoGitState(True, repo_id=target.id, repo_path=target.display_path)
