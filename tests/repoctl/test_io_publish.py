from pathlib import Path

import pytest

from tools.repoctl.io import RepoctlError, publish_text


@pytest.mark.parametrize("original,current,code", [
    ("old text", "a newer edit", "document_changed"),
    ("old text", None, "document_changed"),
    (None, "another document", "destination_exists"),
])
def test_publish_preserves_a_document_that_changed_since_read(
    tmp_path: Path, original: str | None, current: str | None, code: str,
) -> None:
    path = tmp_path / "document.md"
    if current is not None:
        path.write_text(current, encoding="utf-8")
    before = {item.name for item in tmp_path.iterdir()}

    with pytest.raises(RepoctlError) as failure:
        publish_text(path, "the proposed edit", original_text=original)

    assert failure.value.code == code
    if current is None:
        assert not path.exists()
    else:
        assert path.read_bytes() == current.encode("utf-8")
    assert {item.name for item in tmp_path.iterdir()} == before
