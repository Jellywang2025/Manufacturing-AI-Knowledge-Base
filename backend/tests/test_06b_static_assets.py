"""生产前端脚本按浏览器能力协商，缓存与断点读取仍对应所选文件。"""

import gzip
from pathlib import Path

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
