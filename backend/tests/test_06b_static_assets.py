"""生产前端脚本按浏览器能力协商，缓存与断点读取仍对应所选文件。"""

import gzip
import os
from pathlib import Path

import brotli
import pytest
from fastapi.testclient import TestClient

from app.main import create_app

SCRIPT = b"export const title = 'rules';\n" * 80


@pytest.fixture
def browser(
    tmp_path: Path, isolated_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> TestClient:
    assets = tmp_path / "assets"
    assets.mkdir()
    (tmp_path / "index.html").write_text("workbench", encoding="utf-8")
    (assets / "entry.js").write_bytes(SCRIPT)
    (assets / "entry.js.gz").write_bytes(gzip.compress(SCRIPT))
    (assets / "both.js").write_bytes(SCRIPT)
    (assets / "both.js.gz").write_bytes(gzip.compress(SCRIPT))
    (assets / "both.js.br").write_bytes(brotli.compress(SCRIPT, quality=5))
    (assets / "page.css").write_bytes(b"body {}")
    (assets / "page.css.gz").write_bytes(gzip.compress(b"body {}"))
    (assets / "small.js").write_bytes(b"export {};")
    monkeypatch.setenv("FRONTEND_DIST_DIR", str(tmp_path))
    return TestClient(create_app())


@pytest.mark.parametrize(
    ("accept", "encoding"),
    [
        ("br, gzip", "gzip"),
        ("GZip; q=0.8, identity;q=0.2", "gzip"),
        ("gzip;q=0, *;q=1", None),
        ("gzip;q=0.1, identity;q=1", None),
        ("gzip;q=invalid", None),
        ("*", "gzip"),
        ("", None),
    ],
)
def test_script_negotiation(browser: TestClient, accept: str, encoding: str | None) -> None:
    response = browser.get("/assets/entry.js", headers={"Accept-Encoding": accept})
    assert response.status_code == 200 and response.content == SCRIPT
    assert response.headers.get("content-encoding") == encoding
    assert "javascript" in response.headers["content-type"]
    assert "accept-encoding" in response.headers["vary"].lower()


def test_variant_cache_and_head(browser: TestClient) -> None:
    url = "/assets/page.css"
    headers = {"Accept-Encoding": "gzip"}
    tag = browser.get(url, headers={"Accept-Encoding": "identity"}).headers["etag"]
    encoded = browser.get(url, headers={**headers, "If-None-Match": tag})
    assert encoded.status_code == 200 and encoded.content == b"body {}"
    assert encoded.headers["content-type"].startswith("text/css")
    head = browser.head(url, headers=headers)
    assert not head.content and head.headers["content-encoding"] == "gzip"
    assert head.headers["content-length"] == encoded.headers["content-length"]
    assert tag != head.headers["etag"] == encoded.headers["etag"]
    cached = browser.get(url, headers={**headers, "If-None-Match": head.headers["etag"]})
    assert cached.status_code == 304 and "accept-encoding" in cached.headers["vary"].lower()


def test_identity_fallback_and_asset_boundary(browser: TestClient) -> None:
    headers = {"Accept-Encoding": "gzip"}
    partial = browser.get("/assets/entry.js", headers={**headers, "Range": "bytes=0-4"})
    assert partial.status_code == 206 and partial.content == SCRIPT[:5]
    assert "content-encoding" not in partial.headers
    assert browser.get("/assets/small.js", headers=headers).content == b"export {};"
    assert browser.get("/assets/small.js", headers={"Accept-Encoding": "*;q=0"}).status_code == 406
    assert browser.get("/assets/entry.js.gz", headers=headers).status_code == 404
    assert browser.get("/assets/missing.js", headers=headers).status_code == 404
    assert browser.get("/business/inbox", headers=headers).text == "workbench"
    assert browser.get("/api/v1/missing", headers=headers).status_code == 404


@pytest.mark.parametrize("encoding", ["gzip", "br"])
@pytest.mark.parametrize("ranges", ["bytes=0-4", "bytes=0-4,10-14"])
def test_compressed_only_range(browser: TestClient, encoding: str, ranges: str) -> None:
    url = "/assets/both.js"
    accept = {"Accept-Encoding": f"{encoding}, identity;q=0"}
    full = browser.get(url, headers=accept)
    assert full.status_code == 200 and full.content == SCRIPT
    tag = full.headers["etag"]
    headers = {**accept, "Range": ranges}
    # 客户端按响应头真实解码。不能把压缩流切片或分段边界当成独立压缩流。
    response = browser.get(url, headers=headers)
    assert response.status_code == 200 and response.content == SCRIPT
    for match in (tag, '"other"'):
        selected = browser.get(url, headers={**headers, "If-Range": match})
        assert selected.status_code == 200 and selected.content == SCRIPT
    head = browser.head(url, headers={**headers, "If-Range": tag})
    assert head.status_code == 200 and not head.content
    assert head.headers["content-length"] == full.headers["content-length"]
    cached = browser.get(url, headers={**headers, "If-None-Match": tag})
    assert cached.status_code == 304 and not cached.content
    for item in (full, response, head, cached):
        assert item.headers["content-encoding"] == encoding
        assert item.headers["accept-ranges"] == "none" and "content-range" not in item.headers
        assert item.headers["etag"] == tag and "accept-encoding" in item.headers["vary"].lower()


def test_original_ranges_and_conditional_requests(browser: TestClient) -> None:
    url = "/assets/both.js"
    tag = browser.head(url, headers={"Accept-Encoding": "identity"}).headers["etag"]
    headers = {"Accept-Encoding": "br, gzip", "Range": "bytes=0-4,10-14", "If-Range": tag}
    multi = browser.get(url, headers=headers)
    assert multi.status_code == 206 and "content-encoding" not in multi.headers
    assert multi.headers["content-type"].startswith("multipart/byteranges")
    assert multi.headers["accept-ranges"] == "bytes" and multi.headers["etag"] == tag
    assert SCRIPT[:5] in multi.content and SCRIPT[10:15] in multi.content
    part = browser.get(url, headers={**headers, "Range": "bytes=10-14"})
    assert part.status_code == 206 and part.content == SCRIPT[10:15]
    assert part.headers["content-range"] == f"bytes 10-14/{len(SCRIPT)}"
    changed = browser.get(url, headers={**headers, "If-Range": '"old"'})
    assert changed.status_code == 200 and changed.content == SCRIPT
    assert "content-encoding" not in changed.headers
    assert browser.get(url, headers={**headers, "If-None-Match": tag}).status_code == 304
    head = browser.head(url, headers=headers)
    assert head.status_code == 200 and head.headers["content-length"] == str(len(SCRIPT))


def test_reject_all_representations_including_range(browser: TestClient) -> None:
    headers = {"Accept-Encoding": "br;q=0, gzip;q=0, identity;q=0", "Range": "bytes=0-1"}
    for request in (browser.get, browser.head):
        result = request("/assets/both.js", headers=headers)
        assert result.status_code == 406 and "accept-encoding" in result.headers["vary"].lower()
        assert "content-encoding" not in result.headers and "content-range" not in result.headers
    assert (
        browser.get("/assets/small.js", headers={"Accept-Encoding": "br, *;q=0"}).status_code == 406
    )


def test_variant_etags_distinguish_equal_size_and_timestamp(
    browser: TestClient, tmp_path: Path
) -> None:
    # 构建产物可能共用时间戳，且不同编码文件的长度可能相同。
    data = b"a" * 23
    asset = tmp_path / "assets" / "same.js"
    compressed = asset.with_suffix(".js.gz")
    asset.write_bytes(data)
    compressed.write_bytes(gzip.compress(data))
    assert compressed.stat().st_size == len(data)
    os.utime(compressed, ns=(asset.stat().st_atime_ns, asset.stat().st_mtime_ns))
    url = "/assets/same.js"
    plain = browser.get(url, headers={"Accept-Encoding": "identity"})
    tag = plain.headers["etag"]
    encoded = browser.get(url, headers={"Accept-Encoding": "gzip", "If-None-Match": tag})
    assert encoded.status_code == 200 and encoded.content == data
    assert encoded.headers["etag"] != tag
    assert (
        browser.get(
            url, headers={"Accept-Encoding": "br", "If-None-Match": encoded.headers["etag"]}
        ).status_code
        == 200
    )
