import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from secrets import token_urlsafe
from threading import Event
from typing import cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Select
from sqlalchemy.orm import Session
from test_analytics_playbook_contract import COLLECTION, RUNS, PlaybookCase
from test_analytics_playbook_contract import model_traffic as model_traffic  # noqa: PLC0414
from test_analytics_playbook_contract import playbook_case as playbook_case  # noqa: PLC0414
from test_analytics_reports_contract import save_run

from app.modules.analytics import playbook_access, report_service
from app.modules.system import service as system_service
from app.modules.system.models import User, utc_now
from tests.raw_warehouse_support import backend_pid, isolated_raw_database
from tests.test_analytics_overview_contract import checked, read
from tests.test_system_contract import API, EMPLOYEE_PASSWORD, MCP_TOKENS, headers, login


def change_password(
    client: TestClient, auth: dict[str, str], previous: str, next_value: str
) -> None:
    checked(
        client.post(
            f"{API}/auth/change-password",
            headers=auth,
            json={
                "old_password": previous,
                "new_password": next_value,
            },
        ),
        204,
    )


@pytest.mark.case_account_logins("chair", "employee")
def test_sqlite_old_web_session_stays_revoked_after_password_change(
    playbook_case: PlaybookCase,
) -> None:
    case = playbook_case
    path, _ = save_run(case)
    client = case.client
    factory = cast(FastAPI, client.app).state.session_factory
    with factory() as db:
        before = db.get_one(User, case.chair.id).auth_version
    new_password = token_urlsafe(27)
    change_password(client, case.chair.auth, EMPLOYEE_PASSWORD, new_password)
    with factory() as db:
        assert db.get_one(User, case.chair.id).auth_version == before + 1
    model_count = len(case.traffic.prompts)
    cases = [
        ("POST", RUNS, {"scene": COLLECTION, "business_date": case.today.isoformat()}),
        ("GET", path + "/export", None),
        ("POST", path + "/share", {"user_ids": [case.employee.id], "acknowledge_restricted": True}),
    ]
    for method, target, body in cases:
        denied = client.request(method, target, headers=case.chair.auth, json=body)
        checked(denied, 401)
        assert denied.headers.get("www-authenticate") == "Bearer"
    assert len(case.traffic.prompts) == model_count
    fresh = headers(
        login(client, case.chair.username, new_password)["access_token"], case.chair.workspace
    )
    checked(client.post(RUNS, headers=fresh, json=cases[0][2]), 201)
    checked(client.get(path + "/export", headers=fresh), 200)
    checked(client.post(path + "/share", headers=fresh, json=cases[2][2]), 204)

    (role,) = read(client, fresh, f"{API}/auth/me")["role_ids"]
    for attachment in ({"bound_role_id": role}, {"bound_user_id": case.chair.id}):
        issued = client.post(
            MCP_TOKENS,
            headers=case.admin,
            json={
                "name": "会话边界核对",
                **attachment,
                "expires_at": (utc_now() + timedelta(minutes=10)).isoformat(),
            },
        )
        checked(issued, 201)
        scoped_token = headers(issued.json()["plain_token"], case.chair.workspace)
        checked(client.get(f"{API}/auth/me", headers=scoped_token), 200)
        checked(client.get(path + "/export", headers=scoped_token), 403)


@pytest.fixture
def postgres_session_environment(
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    url = os.environ.get("MAKB_S2_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("未配置工单 #21 独立 PostgreSQL 测试数据库")
    with isolated_raw_database(url) as database_url:
        monkeypatch.setenv("DATABASE_URL", database_url)
        yield


@pytest.mark.usefixtures("postgres_session_environment")
@pytest.mark.slow
def test_postgres_password_change_between_web_auth_and_locked_business_recheck(
    monkeypatch: pytest.MonkeyPatch,
    playbook_case: PlaybookCase,
) -> None:
    case = playbook_case
    client = case.client
    path, _ = save_run(case)
    factory = cast(FastAPI, client.app).state.session_factory
    lock_readers = playbook_access.lock_readers
    lock_organization = report_service.lock_organization
    lock_session_owner = system_service.lock_session_owner
    share_route = f"{path}/share"
    context = case.chair.auth
    password = EMPLOYEE_PASSWORD
    calls = [
        ("POST", RUNS, {"scene": COLLECTION, "business_date": case.today.isoformat()}, 201),
        ("GET", path + "/export", None, 200),
        (
            "POST",
            share_route,
            {"user_ids": [case.employee.id], "acknowledge_restricted": True},
            204,
        ),
    ]
    for method, route, payload, accepted in calls:
        entered, release = Event(), Event()
        request_pids: list[int] = []
        password_pids: list[int] = []
        prompted = len(case.traffic.prompts)

        def pause_before_lock(
            db: Session,
            entered: Event = entered,
            release: Event = release,
            request_pids: list[int] = request_pids,
        ) -> None:
            request_pids.append(backend_pid(db))
            entered.set()
            assert release.wait(15), "改密事务未按时提交"

        def pause_readers(db: Session, workspace: int, actors: set[int] | Select[tuple[int]]) -> None:
            pause_before_lock(db)
            lock_readers(db, workspace, actors)

        def pause_organization(db: Session, workspace: int | None) -> None:
            # 分享和改密争用同一组织锁，在取得它之前让改密先提交。
            pause_before_lock(db)
            lock_organization(db, workspace)

        def capture_password_session(
            db: Session, user: User, password_pids: list[int] = password_pids,
        ) -> User:
            password_pids.append(backend_pid(db))
            return lock_session_owner(db, user)

        with monkeypatch.context() as seam, ThreadPoolExecutor(max_workers=1) as workers:
            if route == share_route:
                seam.setattr(report_service, "lock_organization", pause_organization)
            else:
                seam.setattr(playbook_access, "lock_readers", pause_readers)
            seam.setattr(system_service, "lock_session_owner", capture_password_session)
            pending = workers.submit(client.request, method, route, headers=context, json=payload)
            try:
                assert entered.wait(12), "业务请求未经过身份认证进入加锁窗口"
                with factory() as observer:
                    assert observer.get_bind().dialect.name == "postgresql"
                    assert backend_pid(observer) != request_pids[0]
                    old_version = observer.get_one(User, case.chair.id).auth_version
                replacement = token_urlsafe(27)
                change_password(client, context, password, replacement)
                (password_pid,) = password_pids
                assert password_pid != request_pids[0]
                with factory() as observer:
                    assert observer.get_one(User, case.chair.id).auth_version == old_version + 1
            finally:
                release.set()
            denied = pending.result(timeout=15)
            checked(denied, 401)
            assert denied.headers.get("www-authenticate") == "Bearer"
        assert len(case.traffic.prompts) == prompted
        if route == share_route:
            checked(client.get(path, headers=case.employee.auth), 404)
        password = replacement
        context = headers(
            login(client, case.chair.username, password)["access_token"], case.chair.workspace
        )
        checked(client.request(method, route, headers=context, json=payload), accepted)
        if route == share_route:
            checked(client.get(path, headers=case.employee.auth), 200)
