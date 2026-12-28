from __future__ import annotations

from pathlib import PurePosixPath

from .language_profiles import is_semantic_source_language, language_for_path


TEST_DIRECTORIES = {"test", "tests", "__tests__"}
TEST_SUFFIXES = (
    "_test.py",
    "_test.go",
    ".test.js",
    ".test.jsx",
    ".test.mjs",
    ".test.mts",
    ".test.ts",
    ".test.tsx",
    "_test.mjs",
    "_test.mts",
    "_test.dart",
)

_LOCAL_TOOL_DIRECTORIES = frozenset({
    ".build", ".cache", ".cxx", ".dart_tool", ".firebase", ".gradle", ".gstack", ".mypy_cache",
    ".next", ".nox", ".nuxt", ".parcel-cache", ".playwright-browsers",
    ".pytest_cache", ".ruff_cache", ".svelte-kit", ".tox", ".turbo", ".venv",
    "DerivedData", "Pods", "__pycache__", "node_modules",
})
_ARTIFACT_DIRECTORIES = frozenset({
    "artifacts", "build", "cache", "caches", "captures", "dist", "fixtures", "raw", "repos", "staging",
})
_EVIDENCE_OUTPUT_WORDS = frozenset({"capture", "captures", "fixture", "fixtures", "junit", "snapshot", "snapshots", "staging"})
_RUNTIME_DIRECTORIES = frozenset({".playwright-cli", ".runtime"})
_RUNTIME_DATA_DIRECTORIES = _ARTIFACT_DIRECTORIES | _LOCAL_TOOL_DIRECTORIES | {"logs", "reports", "snapshot", "snapshots"}
_ROOT_OUTPUT_DIRECTORIES = frozenset({"bin", "cache", "staging"})
_BINARY_ARTIFACT_SUFFIXES = frozenset({
    ".7z", ".a", ".aar", ".apk", ".class", ".dex", ".dll", ".dylib", ".exe", ".gif", ".gz",
    ".idsig", ".ipa", ".jar", ".jpeg", ".jpg", ".mov", ".mp3", ".mp4", ".o", ".pcm", ".pdf", ".png",
    ".so", ".sqlite", ".sqlite3", ".tar", ".tflite", ".wav", ".webp", ".zip",
})


def _is_evidence_copy(path: PurePosixPath, *, directory: bool) -> bool:
    if path.parts[:2] != ("docs", "evidence"):
        return False
    directories = path.parts[2:] if directory else path.parts[2:-1]
    if _LOCAL_TOOL_DIRECTORIES.intersection(directories) or _ARTIFACT_DIRECTORIES.intersection(directories):
        return True
    if any(_EVIDENCE_OUTPUT_WORDS.intersection(part.split("-")) for part in directories):
        return True
    if any(part.startswith("T-") for part in directories):
        return True
    for index, part in enumerate(directories):
        if part in {"before", "after", "source", "sources"} and {"docs", "lib", "src"}.intersection(directories[index + 1:]):
            return True
    if directory:
        return False
    suffix = path.suffix.casefold()
    return (
        suffix in _BINARY_ARTIFACT_SUFFIXES
        or path.name in {"inventory.json", "evidence.inventory.json"}
        or suffix in {".strace", ".pcap", ".pcapng"}
        or (suffix in {".log", ".out"} and
            any({"runtime", "logs", "traces"}.intersection(part.split("-")) for part in directories))
    )


def is_binary_artifact(path: str) -> bool:
    return PurePosixPath(path).suffix.casefold() in _BINARY_ARTIFACT_SUFFIXES


def generated_path_role(path: str, *, tracked: bool = False, directory: bool = False) -> str:
    relative = PurePosixPath(path)
    directories = relative.parts if directory else relative.parts[:-1]
    if ".git" in directories or ".repoctl-state" in directories:
        return "derived_state"
    for index, part in enumerate(directories):
        if part in _RUNTIME_DIRECTORIES:
            source_or_launcher = not relative.suffix or is_semantic_source_language(language_for_path(path))
            if not tracked or not source_or_launcher or _RUNTIME_DATA_DIRECTORIES.intersection(directories[index + 1:]):
                return "derived_state"
    if _is_evidence_copy(relative, directory=directory):
        return "evidence_copy"
    if tracked:
        return ""
    if _LOCAL_TOOL_DIRECTORIES.intersection(directories):
        return "local_tool_output"
    if (directories and directories[0] in _ROOT_OUTPUT_DIRECTORIES) or any(
        part == "build" and child in {"generated", "intermediates", "outputs", "reports", "test-results"}
        for part, child in zip(directories, directories[1:])
    ):
        return "build_output"
    if not directory and is_binary_artifact(path):
        return "binary_artifact"
    return ""


def is_test_path(path: str, *, repository_path: str = "") -> bool:
    normalized = path.replace("\\", "/").strip("/").casefold()
    parts = PurePosixPath(normalized).parts
    repository_parts = PurePosixPath(repository_path.replace("\\", "/").strip("/").casefold()).parts
    if repository_parts and parts[:len(repository_parts)] == repository_parts:
        parts = parts[len(repository_parts):]
    name = parts[-1] if parts else ""
    return any(part in TEST_DIRECTORIES for part in parts[:-1]) or name.startswith("test_") or name.endswith(TEST_SUFFIXES)
