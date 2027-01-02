"""以正式 Web 接口从实景源厂迁往独立内网目标厂。只显式运行。"""

import json
from contextlib import contextmanager
from time import perf_counter

from httpx import Response

from tests.spec07_production_locks import Lab, lab  # noqa: F401
from tests.spec07_samples import Samples
from tests.test_spec07_transfer_behavior import stage_transfer_sample
from tests.test_spec07_transfer_protected import EXPORTS, FAKE_API_KEY, PREVIEWS
from tests.test_system_contract import MODEL_SETTINGS, WORKSPACES, assert_status, headers

SHORT = (3., 4., 5.)
IMPORT = (8., 12., 15.)


def test_transfer_between_factories(lab: Lab) -> None:  # noqa: F811
    seed = lab.seed()
    workspace = seed["workspace"]["id"]
    source = headers(lab.admin, workspace)
    with lab.db.begin() as db:
        stage_transfer_sample(db, workspace)
    assert_status(lab.client.put(MODEL_SETTINGS, headers=source, json={
        "base_url": "https://transfer-probe.invalid/v1", "model_name": "synthetic-probe", "api_key": FAKE_API_KEY,
    }), 200, 204)
    series = Samples(lab.folder, "transfer", {
        "export": SHORT, "preview": SHORT, "confirm": IMPORT, "reimport_preview": SHORT,
        "reimport": IMPORT, "conflict_preview": SHORT, "conflict": IMPORT,
    }, smoke=lab.smoke)

    def download(auth: dict[str, str]) -> Response:
        exported = lab.client.post(EXPORTS, headers=auth, json={"sections": ["roles", "ontology"]})
        assert_status(exported, 201)
        file = lab.client.get(f"{EXPORTS}/{exported.json()['id']}/download", headers=auth)
        assert_status(file, 200)
        return file

    for index in range(series.count):
        with series.trial(index) as row:
            @contextmanager
            def capture(label: str, record=row):
                started = perf_counter()
                try:
                    yield
                finally:
                    record[label] = perf_counter() - started

            with capture("export"):
                original = download(source)
            assert 9 * 1024 * 1024 <= len(original.content) <= 10 * 1024 * 1024
            row["bytes"] = len(original.content)
            for probe in (FAKE_API_KEY, "transfer-probe.invalid", "PERF-PRIVATE-NOTE-REPAIR1",
                          "private_perf_", "HX-SO-CASH-A", "HX-C01", "HX-HT002", "%PDF"):
                assert probe not in original.text
            package = original.json()
            sections = package["sections"]
            assert sum(item["code"].startswith("p_") for item in sections["roles"]) == 300
            assert sum(item["code"].startswith("p_") and item["active"] for item in sections["ontology"]) == 700
            new = lab.client.post(WORKSPACES, headers=headers(lab.admin), json={
                "code": f"target-{workspace}-{index}", "name": "隔离迁厂目标",
            })
            assert_status(new, 201, 200)
            row["target"] = new.json()["id"]
            target = headers(lab.admin, row["target"])
            for stage, preview, status in (
                ("confirm", "preview", "applied"), ("reimport", "reimport_preview", "unchanged"),
                ("conflict", "conflict_preview", "conflict"),
            ):
                content = original.content
                if status == "conflict":
                    changed = original.json()
                    changed["sections"]["roles"][0]["name"] = "财务查阅模板"
                    content = json.dumps(changed, ensure_ascii=False, separators=(",", ":")).encode()
                # 连同本地 HTTP 客户端上传一起计入预览耗时，作为上界。
                with capture(preview):
                    shown = lab.client.post(PREVIEWS, headers=target, files={
                        "file": ("factory.json", content, "application/json"),
                    })
                    assert_status(shown, 201)
                    diff = shown.json()
                    assert bool(diff["conflicts"]) == (status == "conflict")
                with capture(stage):
                    result = lab.client.post(f"{PREVIEWS}/{diff['id']}/apply", headers=target,
                                             json={"version": diff["version"]})
                    if status == "conflict":
                        assert_status(result, 409)
                    else:
                        assert_status(result, 200)
                        assert result.json()["status"] == status
                    assert download(target).json()["sections"] == sections
    series.check()
