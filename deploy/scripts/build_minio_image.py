"""下载并校验官方 Linux 发行物，再离线封装 MinIO 验收镜像。"""

import argparse
import hashlib
import shutil
import subprocess
import tempfile
from pathlib import Path
from urllib.request import urlopen

RELEASES = {
    "minio": (
        "RELEASE.2025-09-07T16-13-09Z",
        {
            "amd64": "7c5bd8512c6e966455b1d198209358b2d191c77a83ab377c4073281065fb855f",
            "arm64": "5c83cd2cf151717ba0243f73e1c7802ff36e272b67144bdd7f1f7d684fd6f03d",
        },
    ),
    "mc": (
        "RELEASE.2025-08-13T08-35-41Z",
        {
            "amd64": "01f866e9c5f9b87c2b09116fa5d7c06695b106242d829a8bb32990c00312e891",
            "arm64": "14c8c9616cfce4636add161304353244e8de383b2e2752c0e9dad01d4c27c12c",
        },
    ),
}
LICENSE_SHA256 = "0d96a4ff68ad6d4b6f1f30f713b18d5184912ba8dd389f86aa7710db079abcb0"


def download(url: str, target: Path, expected: str) -> None:
    try:
        with urlopen(url, timeout=60) as source, target.open("xb") as binary:
            shutil.copyfileobj(source, binary)
    except OSError as error:
        reason = getattr(error, "code", type(error).__name__)
        raise ValueError(f"{target.name} 下载失败（{reason}）") from None
    with target.open("rb") as binary:
        actual = hashlib.file_digest(binary, "sha256").hexdigest()
    if actual != expected:
        raise ValueError(f"{target.name} 的 SHA-256 与固定发行物摘要不符")
    print(f"{target.name} sha256:{actual}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", help="本地镜像标签")
    parser.add_argument("--arch", choices=("amd64", "arm64"), help="默认使用 Docker Server 原生架构")
    options = parser.parse_args()
    try:
        arch = options.arch or subprocess.check_output(
            ["docker", "version", "--format", "{{.Server.Arch}}"], text=True,
        ).strip()
        if arch not in ("amd64", "arm64"):
            parser.error("仅支持 linux/amd64 和 linux/arm64")
        dockerfile = Path(__file__).resolve().parents[1] / "Dockerfile.minio"
        with tempfile.TemporaryDirectory(prefix="makb-minio-") as directory:
            context = Path(directory)
            binaries = context / arch
            binaries.mkdir()
            for name, (release, digests) in RELEASES.items():
                download(
                    f"https://github.com/minio/{name}/releases/download/{release}/{name}.linux-{arch}.{release}",
                    binaries / name, digests[arch],
                )
                download(
                    f"https://raw.githubusercontent.com/minio/{name}/refs/tags/{release}/LICENSE",
                    context / f"{name}.LICENSE", LICENSE_SHA256,
                )
            subprocess.run([
                "docker", "build", "--network=none", "--platform", f"linux/{arch}",
                "-f", str(dockerfile), "-t", options.image, str(context),
            ], check=True)
    except ValueError as error:
        parser.exit(1, f"{error}\n")
    except subprocess.CalledProcessError as error:
        raise SystemExit(error.returncode) from None


if __name__ == "__main__":
    main()
