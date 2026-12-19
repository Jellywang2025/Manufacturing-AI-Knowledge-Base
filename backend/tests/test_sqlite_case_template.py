from os import environ
from pathlib import Path

import pytest
from argon2 import PasswordHasher
from cryptography.fernet import Fernet
from fastapi import FastAPI
from sqlalchemy import text

from app.modules.system.models import SystemConfig
from tests.sqlite_case_template import (
    SqliteCaseFiles,
    SqliteCaseRestore,
    SqliteCaseTemplates,
    prepared_sqlite_case,
)
from tests.test_system_contract import (
    API,
    CHANGED_PASSWORD,
    OpenClient,
    admin_token,
    assert_status,
    create_workspace,
    headers,
    login,
)


def test_case_template_replay_keeps_private_state_and_real_credentials(
    open_client: OpenClient, isolated_env: dict[str, str], tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key in tuple(environ):
        if key.casefold() == "jwt_signing_key":
            monkeypatch.delenv(key)
    with open_client() as client:
        original_token = admin_token(client, isolated_env)
        workspace = create_workspace(client, original_token, "starter", "起始数据")
        app = client.app
        assert isinstance(app, FastAPI)
        app.state.storage_provider.put("raw-uploads", workspace["id"], "reference.csv", b"original")
        files = SqliteCaseFiles.capture(isolated_env)

    initial_audits = None
    for index in (1, 2):
        root = tmp_path / f"checkout-{index}"
        root.mkdir()
        database, storage = root / "test.db", root / "storage"
        files.materialize(database, storage)
        with monkeypatch.context() as settings:
            settings.setenv("DATABASE_URL", f"sqlite+pysqlite:///{database.as_posix()}")
            settings.setenv("STORAGE_LOCAL_ROOT", str(storage))
            settings.setenv("APP_SECRET_ENCRYPTION_KEY", Fernet.generate_key().decode("ascii"))
            with open_client() as client:
                app = client.app
                assert isinstance(app, FastAPI)
                assert_status(client.get(f"{API}/auth/me", headers=headers(original_token)), 401)
                user = isolated_env["BOOTSTRAP_FDE_ADMIN_USERNAME"]
                admin = login(client, user, CHANGED_PASSWORD)["access_token"]
                assert_status(client.get(f"{API}/auth/me", headers=headers(admin)), 200)
                with app.state.session_factory() as db:
                    assert db.scalar(text("SELECT count(*) FROM sys_workspace")) == 1
                    audit_count = db.scalar(text("SELECT count(*) FROM sys_audit_log"))
                    assert audit_count > 0
                    if initial_audits is None:
                        initial_audits = audit_count
                    assert audit_count == initial_audits
                    encoded = db.scalar(
                        text("SELECT password_hash FROM sys_user WHERE username = :username"),
                        {"username": user},
                    )
                    assert not PasswordHasher().check_needs_rehash(encoded)
                assert app.state.storage_provider.get(
                    "raw-uploads", workspace["id"], "reference.csv"
                ) == b"original"
                create_workspace(client, admin, "mutation", "本用例独立变更")
                app.state.storage_provider.put(
                    "raw-uploads", workspace["id"], "reference.csv", bytes([index])
                )


def test_case_template_rejects_key_bound_configuration(
    request: pytest.FixtureRequest, open_client: OpenClient, isolated_env: dict[str, str],
    sqlite_case_restore: SqliteCaseRestore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspace = create_workspace(client, token, "configured", "带配置的工厂")
        app = client.app
        assert isinstance(app, FastAPI)
        with app.state.session_factory() as db:
            db.add(SystemConfig(
                workspace_id=int(workspace["id"]), key="synthetic-config",
                encrypted_value=app.state.credential_cipher.encrypt("synthetic fixture value"),
            ))
            db.commit()
        with pytest.raises(AssertionError, match="每例密钥"):
            SqliteCaseFiles.capture(isolated_env)

    # 与真正应用相同，从当前用例目录的 dotenv 配置读取小写签名字段。
    for key in tuple(environ):
        if key.casefold() == "jwt_signing_key":
            monkeypatch.delenv(key)
    Path(".env").write_text(
        f"jwt_signing_key={Fernet.generate_key().decode('ascii')}\n", encoding="utf-8"
    )
    templates: SqliteCaseTemplates = {}
    with prepared_sqlite_case(
        request, isolated_env, open_client, sqlite_case_restore, templates, "explicit-signing-key",
        lambda client: client.get(f"{API}/health").status_code,
        lambda status: status,
        lambda _client, status: status,
    ) as status:
        assert status == 200
    assert not templates
