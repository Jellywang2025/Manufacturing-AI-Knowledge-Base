"""隔离 PostgreSQL 的 IM 争用分组。重用同一张正式待批卡，每次签发独立的模拟平台点击事件。"""

import os
from functools import partial
from pathlib import Path

import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.modules.im.models import ImEmployee
from app.modules.otc.models import Commitment
from app.modules.system.models import UserRole
from tests import test_06b_im_security_contract as im
from tests.spec07_samples import PAIR, Samples, compete

app = im.app
pytestmark = [pytest.mark.slow, pytest.mark.system_postgres]


@pytest.mark.parametrize("change", ["role", "binding", "fact"])
def test_waiting_card_cannot_use_old_authority(app: im.App, change: str) -> None:
    im.postgres_only(app)
    mode = os.environ["MAKB_07_MODE"]
    assert mode in {"smoke", "sample"}
    group = Samples(Path(os.environ["MAKB_07_ARTIFACTS"]), f"im-{change}", {"denied": PAIR}, smoke=mode == "smoke")
    site = im.huaxing(app)
    delivery = im.deliver(app, site, "feishu")
    original = im.proposal(app, site, delivery)
    permission = select(UserRole.role_id).filter_by(user_id=site.chair_id)
    with app.sessions() as db:
        role, = db.scalars(permission)
    identifier = int(delivery.card["object_id"])

    def holder(db: Session) -> None:
        im.lock_proposal(db, site, delivery)

    def alter(db: Session, *, restoring: bool = False) -> None:
        # 仅在独立测试库变更夹具。回调一律经真实签名、授权、等锁重检及审计。
        if change == "role":
            if restoring:
                assert db.scalar(permission) is None
                db.add(UserRole(user_id=site.chair_id, role_id=role))
            else:
                assert db.scalar(permission) == role
                db.execute(delete(UserRole).filter_by(user_id=site.chair_id, role_id=role))
        elif change == "binding":
            employee = db.get_one(ImEmployee, delivery.employee_id)
            assert employee.user_id == site.chair_id
            assert employee.status == ("disabled" if restoring else "active")
            employee.status = "active" if restoring else "disabled"
        else:
            order = db.get_one(Commitment, identifier)
            assert order.workspace_id == site.site and order.priority is (not restoring)
            order.priority = restoring

    for index in range(group.count):
        click = delivery.press()
        with group.trial(index) as sample:
            (response, elapsed), = compete(
                app.sessions, sample, holder, partial(delivery.callback, app, click), change=alter,
            )
            sample.update(denied=elapsed, status=response.status_code, proposal=original["proposal_id"])
            assert response.status_code in ((409,) if change == "fact" else im.DENIED)
            assert not im.approved_events(app, site, delivery) and not delivery.platform.updates
            with app.sessions.begin() as restore:
                alter(restore, restoring=True)
    current = im.proposal(app, site, delivery)
    assert (current["status"], current["version"]) == (original["status"], original["version"])
    group.check()
