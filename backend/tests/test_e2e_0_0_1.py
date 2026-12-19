import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import uuid
from contextlib import closing
from ipaddress import IPv4Network
from pathlib import Path

import duckdb
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from tests.raw_warehouse_support import raw_at, rows_at
from tests.test_data_gap_contract import (
    ALLOCATION,
    ALLOCATION_ROW,
    RECEIPT,
    RECEIPT_ROW,
    read_gap,
    upload_and_verify_supplement,
)
from tests.test_fde_checklist_contract import (
    ATTACHMENTS,
    CHECKLISTS,
    EVIDENCE,
    ITEMS,
    STAGE_NAMES,
    create_note,
    get_json,
    patch_item,
    upload_attachment,
)
from tests.test_ingestion_quality_contract import (
    DIMENSIONS,
    EXPORT,
    LATEST,
    RECONCILIATION,
    assert_plain_text,
    choices,
    dimension_results,
    export_rows,
    load_otc_workbook,
    reconciliation_items,
    run_quality_check,
)
from tests.test_ingestion_raw_contract import (
    CDE_LIST,
    DATASOURCES,
    FIXTURE_DIR,
    Auth,
    assert_original_upload,
    create_datasource,
    readonly_sqlite,
    sync,
)
from tests.test_system_contract import (
    API,
    AUDIT_LOGS,
    CHANGED_PASSWORD,
    DEPARTMENTS,
    DEPLOY_DIR,
    EMPLOYEE_PASSWORD,
    MCP_TOKENS,
    MODEL_OVERRIDE,
    MODEL_SETTINGS,
    WORKSPACES,
    JsonObject,
    ObjectId,
    OpenClient,
    assert_no_plaintext,
    assert_status,
    bootstrap_login,
    change_bootstrap_password,
    create_department,
    create_employee,
    create_role,
    create_workspace,
    employee_payload,
    headers,
    login,
    mcp_token_payload,
    persisted_rows,
    role_payload,
    save_model_settings,
    serialized,
)


def provision(client: TestClient, env: dict[str, str]) -> tuple[str, ObjectId, ObjectId, str]:
    assert_status(client.post(f"{API}/auth/register", json={}), 403)
    initial = bootstrap_login(client, env)
    assert initial["must_change_password"] is True
    change_bootstrap_password(client, env, initial["access_token"])
    session = login(client, env["BOOTSTRAP_FDE_ADMIN_USERNAME"], CHANGED_PASSWORD)
    assert session["must_change_password"] is False
    admin = session["access_token"]
    a = create_workspace(client, admin, "factory-a", "工厂 A")["id"]
    b = create_workspace(client, admin, "factory-b", "工厂 B")["id"]

    auth = headers(admin, a)
    parent = create_department(client, auth, "工厂总部")["id"]
    line = create_department(client, auth, "制造中心", parent)["id"]
    shop = create_department(client, auth, "装配车间", line)
    assert shop["ancestors"] == f"0,{parent},{line}"
    assert {dept["id"] for dept in get_json(client, auth, f"{DEPARTMENTS}/{parent}/descendants")} == {
        shop["id"], line,
    }
    roles = {}
    for scope in ("ALL", "CUSTOM_DEPT", "DEPT_AND_CHILD", "DEPT_ONLY", "SELF_ONLY"):
        payload = role_payload(scope, custom_dept_ids=[shop["id"]] if scope == "CUSTOM_DEPT" else [])
        role = create_role(client, auth, payload)
        assert role["data_scope"] == scope
        roles[scope] = role["id"]
    employee = create_employee(client, auth, employee_payload("operator", shop["id"], roles["ALL"]))
    employee_token = login(client, "operator", EMPLOYEE_PASSWORD)["access_token"]
    assert_status(client.get(DEPARTMENTS, headers=headers(employee_token, b)), 403, 404)

    issued = client.post(MCP_TOKENS, headers=auth, json=mcp_token_payload(employee["id"]))
    assert_status(issued, 201)
    plain = issued.json()["plain_token"]
    token_id = issued.json()["id"]
    listed = get_json(client, auth, MCP_TOKENS)
    assert [row["id"] for row in listed] == [token_id]
    assert "plain_token" not in listed[0]
    assert get_json(client, headers(plain), f"{API}/auth/me")["workspace_id"] == a
    assert_status(client.post(f"{MCP_TOKENS}/{token_id}/revoke", headers=auth), 204)
    assert_status(client.get(f"{API}/auth/me", headers=headers(plain)), 401)
    return admin, a, b, plain


def check_model_settings(client: TestClient, auth: Auth, env: dict[str, str], root: Path) -> None:
    defaults = get_json(client, auth, MODEL_SETTINGS)
    assert defaults["api_key_masked"].endswith("4321")
    save_model_settings(client, auth)
    settings = get_json(client, auth, MODEL_SETTINGS)
    assert settings["model_name"] == MODEL_OVERRIDE["model_name"]
    assert settings["api_key_masked"].endswith("9876")
    cipher = Fernet(env["APP_SECRET_ENCRYPTION_KEY"].encode())
    values = persisted_rows(root, "sys_config")
    encrypted = next(row["encrypted_value"] for row in values if row["key"] == "llm.model")
    assert MODEL_OVERRIDE["api_key"].encode() in cipher.decrypt(encrypted.encode())
    connection = client.post(f"{MODEL_SETTINGS}/test", headers=auth)
    assert_status(connection, 200)
    assert connection.json()["success"] is True
    assert_no_plaintext(serialized([settings, values, connection.json()]), MODEL_OVERRIDE["api_key"])


def leave_process_evidence(client: TestClient, auth: Auth) -> tuple[JsonObject, JsonObject]:
    checklist = get_json(client, auth, CHECKLISTS)
    assert list(dict.fromkeys(item["stage_name"] for item in checklist["items"])) == STAGE_NAMES
    item_id = checklist["items"][0]["id"]
    patch_item(client, auth, item_id, status="COMPLETED")
    item = get_json(client, auth, f"{ITEMS}/{item_id}")
    assert item["completed_by"] and item["completed_at"]
    note = create_note(client, auth, item_id)
    attachment = upload_attachment(client, auth, item_id)
    assert attachment["storage_key"].startswith(f"fde-archive/{auth['X-Workspace-Id']}/")
    return note, attachment


def ingest_readonly_source(client: TestClient, auth: Auth, env: dict[str, str], root: Path) -> None:
    source = root / "otc-source.sqlite3"
    shutil.copyfile(FIXTURE_DIR / source.name, source)
    source_bytes = source.read_bytes()
    response = create_datasource(client, auth, {
        "name": "OTC 只读源库",
        "source_system": "fixture-erp",
        "db_type": "sqlite",
        "connection_uri": f"sqlite:///{source.as_posix()}",
    })
    assert_status(response, 201)
    source_id = response.json()["datasource_id"]
    assert_status(client.post(
        f"{DATASOURCES}/{source_id}/sync",
        headers=auth,
        json={"query": "DELETE FROM sales_orders", "target_table": "raw_sales_orders"},
    ), 422)
    query = "SELECT sales_order_no, contract_no FROM sales_orders WHERE sales_order_no = '0040'"
    synced = sync(client, auth, source_id, query)
    assert_status(synced, 201)
    assert source.read_bytes() == source_bytes
    with closing(readonly_sqlite(source)) as db:
        rows = db.execute(query).fetchall()
    with raw_at(env, auth["X-Workspace-Id"]) as warehouse:
        landed = rows_at(warehouse, "raw_sales_orders", (
            "sales_order_no", "contract_no", "source_system", "raw_doc_no",
            "ingest_batch_id", "ingested_at",
        ))
    assert len(landed) == len(rows) == 1
    assert landed[0][:5] == (*rows[0], "fixture-erp", "0040", synced.json()["batch_id"])
    assert landed[0][5] is not None


def inspect_and_supplement(
    client: TestClient, auth: Auth, a: ObjectId, env: dict[str, str], root: Path
) -> tuple[JsonObject, JsonObject, list[ObjectId]]:
    baseline = run_quality_check(client, auth)
    assert dimension_results(baseline).keys() == DIMENSIONS
    question = reconciliation_items(client, auth, baseline["id"])[0]
    assert_plain_text(question["question"])
    selected = choices(question)[0][0]
    confirmed = client.patch(
        f"{RECONCILIATION}/{question['id']}", headers=auth,
        json={"selected_option": selected, "business_note": "经办人已核对原单"},
    )
    assert_status(confirmed, 200)
    export = export_rows(client.get(
        EXPORT, headers=auth, params={"run_id": baseline["id"], "format": "xlsx"}
    ), "xlsx")
    assert any(question["question"] in row for row in export)
    gap_ids = [
        upload_and_verify_supplement(client, auth, a, env, root, kind, row, "xlsx")[0]
        for kind, row in ((RECEIPT, RECEIPT_ROW), (ALLOCATION, ALLOCATION_ROW))
    ]
    improved = run_quality_check(client, auth)
    assert improved["overall_score"] > baseline["overall_score"]
    assert improved["alignment_rate"] > baseline["alignment_rate"]
    return confirmed.json(), improved, gap_ids


def run_script(
    script: str, root: Path, *args: str,
    scripts: Path = DEPLOY_DIR / "scripts", overrides: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    git_bash = Path("D:/Git/bin/bash.exe")
    bash = str(git_bash) if sys.platform == "win32" and git_bash.is_file() else shutil.which("bash")
    assert bash, "备份恢复演练需要 Bash"
    env = {
        **os.environ,
        "BACKUP_MODE": "local",
        "BACKUP_PYTHON": sys.executable,
        "BACKUP_METADATA_FILE": str(root / "test.db"),
        "BACKUP_DIR": str(root / "备份 演练"),
        **(overrides or {}),
    }
    return subprocess.run(
        [bash, (scripts / script).as_posix(), *args],
        check=False, env=env, encoding="utf-8", capture_output=True, timeout=300,
    )


def files_at(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes()
            for path in root.rglob("*") if path.is_file()}


def restore_drill(root: Path, env: dict[str, str], a: ObjectId, b: ObjectId) -> None:
    duckdb_dir, storage = Path(env["DUCKDB_DATA_DIR"]), Path(env["STORAGE_LOCAL_ROOT"])
    metadata = root / "test.db"
    # V1 文件备份脚本仍须能携带遗留备份。当前原始行随 SQLite 主库一起备份。
    duckdb_dir.mkdir(parents=True, exist_ok=True)
    for workspace in (a, b):
        with duckdb.connect(str(duckdb_dir / f"{workspace}.duckdb")) as legacy:
            legacy.execute("CREATE TABLE legacy_archive (workspace_id VARCHAR)")
            legacy.execute("INSERT INTO legacy_archive VALUES (?)", [str(workspace)])
    warehouse = files_at(duckdb_dir)
    objects = files_at(storage)
    assert warehouse.keys() == {f"{a}.duckdb", f"{b}.duckdb"}

    with closing(sqlite3.connect(metadata)) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        with db:
            db.execute("CREATE TABLE e2e_wal_probe (value TEXT NOT NULL)")
            db.execute("INSERT INTO e2e_wal_probe VALUES ('提交后仍在 WAL 中')")
        assert metadata.with_name("test.db-wal").stat().st_size > 0
        before = list(db.iterdump())
        backup = run_script("backup.sh", root)
    assert backup.returncode == 0, backup.stderr
    archive = Path(backup.stdout.strip())
    manifest = json.loads((archive / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["mode"] == "local" and manifest["created_at"]
    assert set(manifest["coverage"]) == {"metadata", "duckdb", "objects"}

    with closing(sqlite3.connect(metadata)) as db, db:
        db.execute("DELETE FROM sys_workspace")
    (duckdb_dir / f"{a}.duckdb").unlink()
    (duckdb_dir / f"{b}.duckdb").write_bytes(b"broken")
    shutil.rmtree(storage)
    storage.mkdir()
    (storage / "written-after-backup").write_bytes(b"must be gone after restore")
    damaged = [metadata.read_bytes(), files_at(duckdb_dir), files_at(storage)]

    checksum = archive / "SHA256SUMS"
    original = checksum.read_bytes()
    checksum.write_bytes(b"0" * 64 + original[64:])
    denied = run_script("restore.sh", root, str(archive))
    assert denied.returncode == 1 and "SHA256SUMS" in denied.stderr
    checksum.write_bytes(original)
    archived_duckdb = archive / "duckdb" / f"{a}.duckdb"
    saved_file = archived_duckdb.with_suffix(".missing")
    archived_duckdb.replace(saved_file)
    assert run_script("restore.sh", root, str(archive)).returncode == 1
    saved_file.replace(archived_duckdb)
    assert [metadata.read_bytes(), files_at(duckdb_dir), files_at(storage)] == damaged

    restored = run_script("restore.sh", root, str(archive))
    assert restored.returncode == 0, restored.stderr
    assert files_at(duckdb_dir) == warehouse
    assert files_at(storage) == objects
    with closing(sqlite3.connect(metadata)) as db:
        assert list(db.iterdump()) == before


@pytest.mark.slow
def test_ac01_to_ac08_restore_complete_workspace_state(
    open_client: OpenClient, isolated_env: dict[str, str], tmp_path: Path
) -> None:
    with open_client() as client:
        admin, a, b, revoked_token = provision(client, isolated_env)
        auth_a, auth_b = headers(admin, a), headers(admin, b)
        employee = headers(login(client, "operator", EMPLOYEE_PASSWORD)["access_token"], a)
        assert_status(client.get(CHECKLISTS, headers=employee), 403)
        assert_status(client.get(DEPARTMENTS, headers=employee), 403)
        check_model_settings(client, auth_a, isolated_env, tmp_path)

        note_a, attachment_a = leave_process_evidence(client, auth_a)
        _, attachment_b = leave_process_evidence(client, auth_b)
        download = f"{ATTACHMENTS}/{attachment_a['id']}/download"
        assert_status(client.get(download, headers=auth_b), 403, 404)
        assert_status(client.get(download, headers={"X-Workspace-Id": str(a)}), 401)
        assert get_json(client, auth_a, f"{API}/fde/archive")["notes"][0]["id"] == note_a["id"]
        response = client.get(download, headers=auth_a)
        assert_status(response, 200)
        assert response.content == EVIDENCE

        extract = client.get(f"{CDE_LIST}/export", headers=auth_a, params={"role": "warehouse"})
        assert_status(extract, 200)
        assert extract.content
        load_otc_workbook(client, auth_a)
        ingest_readonly_source(client, auth_b, isolated_env, tmp_path)
        workbook_bytes = (FIXTURE_DIR / "otc-workbook.xlsx").read_bytes()
        a_objects = Path(isolated_env["STORAGE_LOCAL_ROOT"]) / "raw-uploads" / str(a)
        archived_workbooks = list(files_at(a_objects))
        assert len(archived_workbooks) == 9
        assert_original_upload(isolated_env, a, f"raw-uploads/{a}/{archived_workbooks[0]}", workbook_bytes)
        confirmed, improved, gap_ids = inspect_and_supplement(client, auth_a, a, isolated_env, tmp_path)
        audited = get_json(client, auth_a, AUDIT_LOGS)
        assert audited and persisted_rows(tmp_path, "sys_audit_log")
        assert_no_plaintext(
            serialized([audited, persisted_rows(tmp_path, "sys_audit_log")]),
            revoked_token, MODEL_OVERRIDE["api_key"], isolated_env["DEFAULT_LLM_API_KEY"],
        )

    enterprise_file = Path(isolated_env["STORAGE_LOCAL_ROOT"]) / "enterprise-docs" / str(a) / "合同.txt"
    enterprise_file.parent.mkdir(parents=True)
    enterprise_file.write_bytes(b"private enterprise data")
    restore_drill(tmp_path, isolated_env, a, b)

    with open_client() as restarted:
        admin = login(restarted, isolated_env["BOOTSTRAP_FDE_ADMIN_USERNAME"], CHANGED_PASSWORD)
        auth_a, auth_b = headers(admin["access_token"], a), headers(admin["access_token"], b)
        assert {ws["id"] for ws in get_json(restarted, auth_a, WORKSPACES)} == {a, b}
        assert_status(restarted.get(f"{API}/auth/me", headers=headers(revoked_token)), 401)
        assert get_json(restarted, auth_a, MODEL_SETTINGS)["model_name"] == MODEL_OVERRIDE["model_name"]
        assert get_json(restarted, auth_a, f"{API}/fde/archive")["notes"][0]["id"] == note_a["id"]
        assert restarted.get(download, headers=auth_a).content == EVIDENCE
        assert restarted.get(f"{ATTACHMENTS}/{attachment_b['id']}/download", headers=auth_b).content == EVIDENCE
        assert get_json(restarted, auth_a, LATEST) == improved
        assert confirmed in reconciliation_items(restarted, auth_a, confirmed["run_id"])
        assert all(read_gap(restarted, auth_a, gap_id)["supplement_row_count"] == 1 for gap_id in gap_ids)
        assert enterprise_file.read_bytes() == b"private enterprise data"


def test_ac08_local_dump_failure_leaves_no_partial_archive(
    isolated_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    metadata = tmp_path / "test.db"
    dump = b"opaque metadata dump"
    metadata.write_bytes(dump)
    monkeypatch.setenv("BACKUP_METADATA_KIND", "dump")
    duckdb_dir = Path(isolated_env["DUCKDB_DATA_DIR"])
    missing = run_script("backup.sh", tmp_path)
    assert missing.returncode == 1 and "DUCKDB_DATA_DIR" in missing.stderr
    duckdb_dir.mkdir()
    wal = duckdb_dir / "1.duckdb.wal"
    wal.touch()
    backup = run_script("backup.sh", tmp_path)
    assert backup.returncode != 0 and "DuckDB" in backup.stderr
    assert not list((tmp_path / "备份 演练").iterdir())

    wal.unlink()
    storage = Path(isolated_env["STORAGE_LOCAL_ROOT"])
    storage.mkdir()
    for name in ("Z-first", "a-second"):
        (storage / name).write_text(name, encoding="utf-8")
    valid = run_script("backup.sh", tmp_path)
    assert valid.returncode == 0, valid.stderr
    sums = (Path(valid.stdout.strip()) / "SHA256SUMS").read_text(encoding="utf-8")
    assert sums.index("objects/Z-first") < sums.index("objects/a-second")
    metadata.unlink()
    restored = run_script("restore.sh", tmp_path, valid.stdout.strip())
    assert restored.returncode == 0, restored.stderr
    assert metadata.read_bytes() == dump


@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_ac08_restore_cleans_previous_readonly_object(
    isolated_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BACKUP_METADATA_KIND", "sqlite")
    metadata = tmp_path / "test.db"
    warehouse = Path(isolated_env["DUCKDB_DATA_DIR"])
    warehouse.mkdir()
    database = warehouse / "1.duckdb"
    obj = Path(isolated_env["STORAGE_LOCAL_ROOT"]) / "fde-archive" / "1" / "proof.txt"
    obj.parent.mkdir(parents=True)
    with closing(sqlite3.connect(metadata)) as db, db:
        db.execute("CREATE TABLE version (value TEXT)")
        db.execute("INSERT INTO version VALUES ('A')")
    with duckdb.connect(str(database)) as db:
        db.execute("CREATE TABLE version AS SELECT 'A' AS value")
    obj.write_bytes(b"A")
    snapshot = run_script("backup.sh", tmp_path)
    assert snapshot.returncode == 0, snapshot.stderr

    with closing(sqlite3.connect(metadata)) as db, db:
        db.execute("UPDATE version SET value = 'B'")
    with duckdb.connect(str(database)) as db:
        db.execute("UPDATE version SET value = 'B'")
    obj.write_bytes(b"B")
    obj.chmod(stat.S_IREAD)
    assert not obj.stat().st_mode & stat.S_IWRITE

    restored = run_script("restore.sh", tmp_path, snapshot.stdout.strip())
    assert restored.returncode == 0, restored.stderr
    with closing(sqlite3.connect(metadata)) as db:
        assert db.execute("SELECT value FROM version").fetchall() == [("A",)]
    with duckdb.connect(str(database), read_only=True) as db:
        assert db.execute("SELECT value FROM version").fetchall() == [("A",)]
    assert obj.read_bytes() == b"A"
    assert not list(tmp_path.rglob(".makb-restore-*"))


@pytest.mark.slow
def test_ac08_compose_rolls_back_on_app_health_failure(tmp_path: Path) -> None:
    image = os.environ.get("MAKB_TEST_COMPOSE_PYTHON_IMAGE")
    if not image:
        pytest.skip("设置 MAKB_TEST_COMPOSE_PYTHON_IMAGE 使用本机已缓存的 Python 3.12 镜像")
    docker_cli = shutil.which("docker")
    assert docker_cli, "已启用 Compose 回归测试，请确保 Docker CLI 可用"
    postgres = os.environ.get("MAKB_TEST_COMPOSE_POSTGRES_IMAGE", "postgres:15-alpine")
    startup_timeout_seconds = 30
    scripts = tmp_path / "deploy" / "scripts"
    shutil.copytree(DEPLOY_DIR / "scripts", scripts)
    env_file = tmp_path / "fixture.env"
    env_file.touch()
    probe = tmp_path / "probe"
    probe.mkdir()
    stop_signal = "import signal; signal.signal(signal.SIGTERM, lambda *_: exit(0)); signal.pause()"
    health = (
        "from pathlib import Path; "
        "bad = Path('/probe/fail').exists() and Path('/data/duckdb/version').read_text() == 'A'; "
        "Path('/data/created-during-unhealthy-start').touch() if bad else None; "
        "raise SystemExit(int(bad))"
    )
    compose_file = scripts.parent / "docker-compose.yml"
    fixture: dict[str, object] = {
        "services": {
            "app": {
                "image": image, "entrypoint": ["python", "-c", stop_signal],
                "environment": {
                    "DATABASE_URL": "postgresql+psycopg://fixture:fixture@postgres/restore_fixture",
                    "DUCKDB_DATA_DIR": "/data/duckdb", "STORAGE_BACKEND": "minio",
                    "MINIO_ENDPOINT": "minio:9000",
                },
                "volumes": [
                    "app_data:/data",
                    {"type": "bind", "source": probe.as_posix(), "target": "/probe", "read_only": True},
                ],
                "healthcheck": {
                    "test": ["CMD", "python", "-c", health],
                    "interval": "1s", "timeout": "2s", "retries": 2,
                },
            },
            "minio": {
                "image": image, "entrypoint": ["python", "-c", stop_signal],
                "volumes": ["object_data:/data"],
            },
            "postgres": {
                "image": postgres,
                "environment": {
                    "POSTGRES_USER": "fixture", "POSTGRES_PASSWORD": "fixture",
                    "POSTGRES_DB": "restore_fixture",
                },
                "volumes": ["pg_data:/var/lib/postgresql/data"],
                "healthcheck": {
                    # 初始化临时实例只监听 Unix 套接字，最终实例才接受 TCP 连接。
                    "test": [
                        "CMD", "pg_isready", "-h", "127.0.0.1",
                        "-U", "fixture", "-d", "restore_fixture",
                    ],
                    # 每秒探测一次，允许数据库完成现有启动限时内的初始化。
                    "interval": "1s", "timeout": "2s", "retries": startup_timeout_seconds,
                },
            },
        },
        "volumes": {"app_data": {}, "object_data": {}, "pg_data": {}},
    }
    if subnet := os.environ.get("MAKB_TEST_COMPOSE_SUBNET"):
        network = IPv4Network(subnet)
        private_blocks = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
        assert any(network.subnet_of(IPv4Network(block)) for block in private_blocks), (
            "MAKB_TEST_COMPOSE_SUBNET 必须是 RFC 1918 私有 IPv4 网段"
        )
        fixture["networks"] = {"default": {"ipam": {"config": [{"subnet": str(network)}]}}}
    compose_file.write_text(json.dumps(fixture), encoding="utf-8")
    project = f"makb-ac08-{uuid.uuid4().hex[:12]}"
    overrides = {
        "BACKUP_MODE": "compose", "BACKUP_ENV_FILE": str(env_file),
        "BACKUP_DIR": str(tmp_path / "backups"), "COMPOSE_PROJECT_NAME": project,
    }
    compose = [
        docker_cli, "compose", "--project-name", project,
        "-f", str(compose_file), "--env-file", str(env_file),
    ]

    def docker(*args: str) -> str:
        result = subprocess.run(
            [*compose, *args], check=False, capture_output=True, encoding="utf-8", timeout=90,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    def sql(query: str, database: str = "restore_fixture") -> str:
        return docker("exec", "-T", "postgres", "psql", "-XAt", "-v", "ON_ERROR_STOP=1",
                      "-U", "fixture", "-d", database, "-c", query)

    def write_volume(service: str, filename: str, content: str) -> None:
        script = (
            "import sys; from pathlib import Path; p = Path('/data') / sys.argv[1]; "
            "p.parent.mkdir(parents=True, exist_ok=True); p.write_text(sys.argv[2])"
        )
        docker("exec", "-T", service, "python", "-c", script, filename, content)

    def volume(service: str) -> dict[str, str]:
        script = (
            "import json; from pathlib import Path; root = Path('/data'); "
            "print(json.dumps({p.relative_to(root).as_posix(): p.read_text() "
            "for p in root.rglob('*') if p.is_file()}))"
        )
        return json.loads(docker("exec", "-T", service, "python", "-c", script))

    try:
        docker(
            "up", "-d", "--pull", "never", "--wait", "--wait-timeout", str(startup_timeout_seconds),
        )
        sql("CREATE TABLE version (value text); INSERT INTO version VALUES ('A')")
        write_volume("app", "duckdb/version", "A")
        write_volume("minio", "fde-archive/1/proof", "A")
        snapshot = run_script("backup.sh", tmp_path, scripts=scripts, overrides=overrides)
        assert snapshot.returncode == 0, snapshot.stderr

        sql("UPDATE version SET value = 'B'; CREATE TABLE state_b_only (id int)")
        sql("INSERT INTO state_b_only VALUES (42)")
        write_volume("app", "duckdb/version", "B")
        write_volume("app", "duckdb/b-only", "warehouse B")
        write_volume("minio", "fde-archive/1/proof", "B")
        write_volume("minio", "raw-uploads/1/b-only", "objects B")
        (probe / "fail").touch()
        restored = run_script(
            "restore.sh", tmp_path, snapshot.stdout.strip(), scripts=scripts, overrides=overrides,
        )
        assert restored.returncode == 1 and "unhealthy" in restored.stderr
        assert sql("SELECT value FROM version") == "B"
        assert sql("SELECT id FROM state_b_only") == "42"
        assert volume("app") == {"duckdb/version": "B", "duckdb/b-only": "warehouse B"}
        assert volume("minio") == {"fde-archive/1/proof": "B", "raw-uploads/1/b-only": "objects B"}
        assert "已回滚" in restored.stderr
        assert sql("SELECT count(*) FROM pg_database WHERE datname LIKE 'makb_%'", "template1") == "0"

        (probe / "fail").unlink()
        restored = run_script(
            "restore.sh", tmp_path, snapshot.stdout.strip(), scripts=scripts, overrides=overrides,
        )
        assert restored.returncode == 0, restored.stderr
        assert sql("SELECT value FROM version") == "A"
        assert sql("SELECT to_regclass('state_b_only') IS NULL") == "t"
        assert volume("app") == {"duckdb/version": "A"}
        assert volume("minio") == {"fde-archive/1/proof": "A"}
        assert sql("SELECT count(*) FROM pg_database WHERE datname LIKE 'makb_%'", "template1") == "0"
    finally:
        test_failed = sys.exception() is not None
        try:
            docker("down", "--volumes")
        except (AssertionError, OSError, subprocess.SubprocessError) as error:
            if not test_failed:
                raise
            print(f"测试 Compose 项目待清理：{project}：{error}", file=sys.stderr)


def test_ac01_local_backup_and_restore_without_duckdb_setting(
    isolated_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DUCKDB_DATA_DIR")
    metadata = tmp_path / "test.db"
    with closing(sqlite3.connect(metadata)) as db, db:
        db.execute("CREATE TABLE raw_receipt (value TEXT)")
        db.execute("INSERT INTO raw_receipt VALUES ('保留原始层')")
    snapshot = run_script("backup.sh", tmp_path)
    assert snapshot.returncode == 0, snapshot.stderr
    archive = Path(snapshot.stdout.strip())
    assert set(json.loads((archive / "manifest.json").read_text(encoding="utf-8"))["coverage"]) == {
        "metadata", "objects",
    }
    with closing(sqlite3.connect(metadata)) as db, db:
        db.execute("DELETE FROM raw_receipt")
    restore = run_script("restore.sh", tmp_path, str(archive))
    assert restore.returncode == 0, restore.stderr
    with closing(sqlite3.connect(metadata)) as db:
        assert db.execute("SELECT value FROM raw_receipt").fetchall() == [("保留原始层",)]
