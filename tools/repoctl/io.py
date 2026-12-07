from __future__ import annotations

import codecs
import errno
import os
import re
import stat
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator


MAX_SOURCE_BYTES = 4 * 1024 * 1024
_SOURCE_PROBE_BYTES = 8192


@dataclass
class SourceReadCost:
    files_scanned: int = 0
    source_bytes_scanned: int = 0


def read_utf8_source(
    path: Path, file_stat: os.stat_result, *, cost: SourceReadCost | None = None,
) -> tuple[bytes, str | None, str]:
    if not stat.S_ISREG(file_stat.st_mode):
        return b"", None, "not_regular"
    if file_stat.st_size > MAX_SOURCE_BYTES:
        return b"", None, "size_limit"
    with path.open("rb") as stream:
        if cost is not None:
            cost.files_scanned += 1
        raw = stream.read(_SOURCE_PROBE_BYTES)
        if cost is not None:
            cost.source_bytes_scanned += len(raw)
        if b"\x00" in raw:
            return b"", None, "binary"
        try:
            # The prefix may end in the middle of a valid UTF-8 character.
            text, consumed = codecs.utf_8_decode(raw, "strict", len(raw) < _SOURCE_PROBE_BYTES)
            if len(raw) == _SOURCE_PROBE_BYTES:
                tail = stream.read(MAX_SOURCE_BYTES + 1 - len(raw))
                if cost is not None:
                    cost.source_bytes_scanned += len(tail)
                if len(raw) + len(tail) > MAX_SOURCE_BYTES:
                    return b"", None, "size_limit"
                if b"\x00" in tail:
                    return b"", None, "binary"
                text += (raw[consumed:] + tail).decode("utf-8")
                raw += tail
        except UnicodeDecodeError:
            return b"", None, "non_utf8"
    return raw, text, ""


class RepoctlError(RuntimeError):
    """Base error for repoctl user-facing failures."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "repoctl_error",
        path: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.path = path


@dataclass(frozen=True)
class Problem:
    severity: str
    code: str
    message: str
    path: str | None = None
    cause_code: str | None = None

    @classmethod
    def from_error(cls, error: Exception, *, path: str | None = None) -> Problem:
        code = getattr(error, "code", "io_error" if isinstance(error, OSError) else "invalid_input")
        return cls("error", code, str(error), path or getattr(error, "path", None))

    def to_dict(self) -> dict[str, str]:
        data = {"severity": self.severity, "code": self.code, "message": self.message}
        if self.path is not None:
            data["path"] = self.path
        if self.cause_code is not None:
            data["cause_code"] = self.cause_code
        return data


def find_workspace_root(explicit: str | Path | None = None) -> Path:
    """Resolve an explicit directory or discover the workspace above cwd."""
    external = explicit if explicit is not None else os.environ.get("REPOCTL_WORKSPACE_ROOT")
    if external is not None:
        try:
            candidate = Path(external).expanduser().resolve(strict=True)
        except (OSError, ValueError, RuntimeError) as error:
            raise RepoctlError("workspace root is inaccessible", code="workspace_root_invalid") from error
        if not candidate.is_dir():
            raise RepoctlError("workspace root is not a directory", code="workspace_root_invalid", path=str(candidate))
        return candidate
    here = Path.cwd().resolve()
    ancestors = (here, *here.parents)
    for candidate in ancestors:
        if (candidate / "docs/repoctl.json").is_file():
            return candidate
        if (candidate / ".git").exists():
            from .repositories import owning_workspace
            return owning_workspace(candidate) or candidate
        if (candidate / "docs/tasks").is_dir():
            return candidate
    raise RepoctlError("workspace not found; pass --workspace-root or set REPOCTL_WORKSPACE_ROOT", code="workspace_root_not_found")


@contextmanager
def repoctl_lock(root: Path, *, resource: str = "documents", timeout: float = 30.0, interval: float = 0.05) -> Iterator[None]:
    """Serialize writers to one resource; process exit releases the OS lock."""
    if not resource or resource in {".", ".."} or "/" in resource or "\\" in resource:
        raise ValueError("lock resource must be one filename component")
    path = root / ".repoctl-state/locks" / f"{resource}.lock"
    _reject_symlinked_parent_chain(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        import msvcrt

        def acquire(handle) -> None:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)

        def release(handle) -> None:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        def acquire(handle) -> None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

        def release(handle) -> None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    with path.open("a+b", buffering=0) as handle:
        if os.name == "nt" and path.stat().st_size == 0:
            handle.write(b"\0")
        deadline = time.monotonic() + timeout
        while True:
            try:
                acquire(handle)
                break
            except OSError as error:
                if error.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                    raise
                if time.monotonic() >= deadline:
                    raise RepoctlError(f"another repoctl writer holds {resource}", code="workspace_busy", path=path.relative_to(root).as_posix()) from error
                time.sleep(interval)
        try:
            yield
        finally:
            release(handle)


def source_lines(text: str) -> list[str]:
    """Split CR, LF and CRLF source lines, retaining their line endings."""
    lines: list[str] = []
    start = 0
    for ending in re.finditer(r"\r\n?|\n", text):
        lines.append(text[start:ending.end()])
        start = ending.end()
    if start < len(text):
        lines.append(text[start:])
    return lines


def atomic_write(path: Path, text: str) -> None:
    path = Path(path)
    _reject_symlinked_parent_chain(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = write_temporary_text(path, text)
    try:
        os.replace(temporary_path, path)
    except Exception:
        if temporary_path.exists() and not temporary_path.is_symlink():
            temporary_path.unlink()
        raise


def publish_text(
    path: Path, text: str, *, original_text: str | None,
    changed_code: str = "document_changed", display_path: str | None = None,
) -> None:
    """Publish an edit only while its observed document is still current."""
    path = Path(path)
    _reject_symlinked_parent_chain(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = write_temporary_text(path, text) if text != original_text else None
    label = display_path if display_path is not None else path.as_posix()
    try:
        try:
            current = path.read_bytes()
        except FileNotFoundError:
            current = None
        if original_text is None:
            if current is not None or path.is_symlink():
                raise RepoctlError(
                    "Document destination already exists",
                    code="destination_exists", path=label,
                )
        elif current != original_text.encode("utf-8"):
            raise RepoctlError(
                "Document changed after it was read; retry with the current document",
                code=changed_code, path=label,
            )
        if temporary is not None:
            os.replace(temporary, path)
    finally:
        if temporary is not None and temporary.exists() and not temporary.is_symlink():
            temporary.unlink()


def _reject_symlinked_parent_chain(path: Path) -> None:
    """Never let a state write cross an existing symlinked path component."""

    current = path.parent
    while current != current.parent:
        if current.is_symlink():
            raise RepoctlError(
                "write path crosses a symlinked parent",
                code="unsafe_write_path",
                path=path.as_posix(),
            )
        current = current.parent


def write_temporary_text(path: Path, text: str, *, suffix: str = ".tmp") -> Path:
    """Create one durable, collision-free sibling file for an atomic publish step."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    while True:
        temporary = path.with_name(f".{uuid.uuid4().hex}{suffix}")
        try:
            handle = temporary.open("x", encoding="utf-8", newline="")
        except FileExistsError:
            continue
        break
    try:
        with handle:
            try:
                previous_mode = path.stat(follow_symlinks=False).st_mode
            except FileNotFoundError:
                previous_mode = None
            if previous_mode is not None and stat.S_ISREG(previous_mode):
                os.chmod(temporary, stat.S_IMODE(previous_mode))
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        if temporary.exists() and not temporary.is_symlink():
            temporary.unlink()
        raise
    return temporary
