from __future__ import annotations

from pathlib import Path

from tools.repoctl.graph_typescript_provider import BUNDLED_TYPESCRIPT_VERSION, _bundled_compiler


def test_bundled_typescript_cache_prunes_old_versions(tmp_path: Path) -> None:
    cache_root = tmp_path / ".repoctl-state/graph-tools/typescript"
    old = cache_root / "0.0.1"
    old.mkdir(parents=True)
    (old / "typescript.js").write_text("old compiler", encoding="utf-8")
    compiler, source = _bundled_compiler(tmp_path)
    assert compiler is not None
    assert source == "repoctl_bundled"
    assert sorted(entry.name for entry in cache_root.iterdir()) == [BUNDLED_TYPESCRIPT_VERSION]
