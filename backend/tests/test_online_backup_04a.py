import io
import json
import tarfile
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from app.core.config import Settings
from app.infra import online_backup


def test_local_restore_checks_target_directory_and_snapshot_references(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    files = tmp_path / "objects"
    files.mkdir()
    (files / "index.json").write_text("[]", encoding="utf-8")
    name = "enterprise-docs/1/original.pdf"
    manifest = {
        "storage_backend": "local", "bucket": None, "local_root": "source", "references": [name],
    }
    settings = cast(Settings, SimpleNamespace(storage_backend="local", storage_local_root=Path("/data/source")))
    monkeypatch.setattr(online_backup, "verify", lambda _: json.loads(json.dumps(manifest)))
    with tarfile.open(tmp_path / "app-data.tar", "w") as archive:
        entry = tarfile.TarInfo("source/" + name)
        archive.addfile(entry, io.BytesIO())
    assert online_backup.check_object_archive(settings, tmp_path) == {}
    other = cast(Settings, SimpleNamespace(storage_backend="local", storage_local_root=Path("/data/other")))
    with pytest.raises(ValueError):
        online_backup.check_object_archive(other, tmp_path)
    manifest["references"].append("enterprise-docs/1/missing.pdf")
    with pytest.raises(ValueError):
        online_backup.check_object_archive(settings, tmp_path)


@pytest.mark.parametrize("header", ["Content-Encoding", "Content-Disposition", "Cache-Control"])
def test_object_scope_rejects_unarchived_properties(header: str) -> None:
    with pytest.raises(ValueError, match="对象属性"):
        online_backup.object_properties({"Content-Type": "application/pdf", header: "test"})
