"""Root workspace git checks that repoctl reports without changing git state."""

from __future__ import annotations

import subprocess
from pathlib import Path

from .io import Problem

DOC_PATHS = ("docs", "AGENTS.md", "CLAUDE.md", ".cursor", ".gitignore", "repos/README.md")


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True, text=True, check=False,
    )


def workspace_git_warnings(root: Path) -> list[Problem]:
    if not (root / ".git").exists():
        return [Problem(
            "warning", "workspace_git_missing",
            "Workspace root is not a git repository; run git init -b main and commit the workspace documents.",
        )]
    warnings: list[Problem] = []
    try:
        branch = _git(root, "branch", "--show-current")
        branches = _git(root, "for-each-ref", "--format=%(refname:short)", "refs/heads")
        status = _git(root, "status", "--porcelain", "--untracked-files=all", "--", *DOC_PATHS)
        tracked_state = _git(root, "ls-files", "--", ".repoctl-state")
    except OSError as error:
        return [Problem("warning", "workspace_git_unavailable", str(error))]
    for result in (branch, branches, status, tracked_state):
        if result.returncode != 0:
            return [Problem(
                "warning", "workspace_git_unavailable",
                (result.stderr or "git command failed").strip(),
            )]
    current = branch.stdout.strip()
    if current != "main":
        detail = f"detached HEAD" if not current else f"current branch {current}"
        warnings.append(Problem(
            "warning", "workspace_branch_not_main",
            f"Workspace root git must use main only ({detail}); switch to main.",
        ))
    extras = [name for name in branches.stdout.splitlines() if name and name != "main"]
    if extras:
        warnings.append(Problem(
            "warning", "workspace_extra_branches",
            "Workspace root git has branches besides main: " + ", ".join(sorted(extras)),
        ))
    changed = [line for line in status.stdout.splitlines() if line.strip()]
    if changed:
        warnings.append(Problem(
            "warning", "workspace_docs_uncommitted",
            f"Workspace documents have {len(changed)} uncommitted change(s); commit them from the workspace root.",
        ))
    state_files = [line for line in tracked_state.stdout.splitlines() if line.strip()]
    if state_files:
        warnings.append(Problem(
            "warning", "workspace_state_tracked",
            f"Derived .repoctl-state files are tracked ({len(state_files)}); keep .repoctl-state ignored.",
            ".repoctl-state",
        ))
    return warnings
