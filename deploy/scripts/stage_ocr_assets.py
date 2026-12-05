"""核验冻结的离线包，导出产品镜像所需的第三方组件。"""

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
from shutil import copyfile

MANIFEST = "manifest.sha256.json"
LOCKED = "97e03bcce8a9cc0fbcaa7c8629447446a706a7e71408ca96bffc5e70272cafd6"
CPU_PREFIXES = ("debs/", "wheelhouse/", "models/docling/")


def digest(path: Path) -> str:
    with path.open("rb") as contents:
        return hashlib.file_digest(contents, "sha256").hexdigest()


def verified_members(source: Path) -> list[dict[str, str | int]]:
    manifest = source / MANIFEST
    if digest(manifest) != LOCKED:
        raise ValueError("离线包总清单摘要不符")
    members = [
        item for item in json.loads(manifest.read_bytes())
        if item["name"].startswith(CPU_PREFIXES) or item["name"] == "uv-linux"
    ]
    if len(members) != 126:
        raise ValueError("离线 CPU 包成员数量不符")
    # 在写入前核对所有源成员。此目录无需包含原件、试验规则或试验源码。
    for item in members:
        relative = PurePosixPath(item["name"])
        asset = source.joinpath(*relative.parts)
        if asset.stat().st_size != item["bytes"] or digest(asset) != item["sha256"]:
            raise ValueError(f"离线包成员长度或摘要不符 {relative}")
    return members


def stage(source: Path, destination: Path) -> None:
    members = verified_members(source)
    if destination.exists() and any(destination.iterdir()):
        raise ValueError("目标目录必须为空")
    for item in members:
        relative = PurePosixPath(item["name"])
        asset = source.joinpath(*relative.parts)
        output = destination.joinpath(*relative.parts)
        output.parent.mkdir(parents=True, exist_ok=True)
        copyfile(asset, output)
        if digest(output) != item["sha256"]:
            raise ValueError(f"离线组件复制后摘要不符 {relative}")
    copyfile(source / MANIFEST, destination / MANIFEST)
    print(f"已核验并导出 {len(members)} 项离线 CPU 组件，清单 SHA-256 {LOCKED}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path, nargs="?")
    arguments = parser.parse_args()
    if arguments.destination is None:
        members = verified_members(arguments.source.resolve())
        print(f"已核验 {len(members)} 项离线 CPU 组件，清单 SHA-256 {LOCKED}")
    else:
        stage(arguments.source.resolve(), arguments.destination.resolve())
