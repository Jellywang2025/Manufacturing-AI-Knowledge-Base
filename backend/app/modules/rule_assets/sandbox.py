from collections.abc import Mapping
from datetime import date, datetime, time

from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.ingestion.quality_values import BUSINESS_TZ
from app.modules.rule_assets.lifecycle import actor_id, stage_asset
from app.modules.rule_assets.rules import DEFAULTS
from app.modules.rule_assets.schemas import NewAsset
from app.modules.system.models import User, as_utc


def stage(
    db: Session, context: PermissionContext, today: date, users: Mapping[str, User], batches: Mapping[str, int],
) -> None:
    workspace, author = context.selected_workspace(), actor_id(context)
    now = as_utc(datetime.combine(today, time.min, BUSINESS_TZ))
    for risk, template in DEFAULTS.items():
        stage_asset(db, workspace, author, NewAsset(
            kind="rule", object_type=risk, title=template.title, summary=template.summary, content=template.content(),
        ), now, source="industry", status="active")
    stage_asset(db, workspace, author, NewAsset.model_validate({
        "kind": "rule", "object_type": "receivable", "title": "华兴大额回款重点跟进",
        "summary": "华兴回款到期未收满 15 万元的单据，交财务负责人重点跟进。",
        "content": {"groups": [[
            {"metric": "amount_due", "operator": "gte", "threshold": "150000"},
            {"metric": "days_overdue", "operator": "gte", "threshold": "0"},
        ]]},
    }), now, status="pending")
    stage_asset(db, workspace, author, NewAsset.model_validate({
        "kind": "guide", "object_type": "commitment", "title": "重点订单延期核对指导书",
        "summary": "查清承诺日期和分段进度，定位延误环节，再准备客户协商方案。",
        "content": {"steps": [
            {"phase": "query", "title": "核对承诺与签收", "instruction": "读取承诺日和各分段已签收量。",
             "skill_template": "列出客户承诺日、分段计划、发货、签收和原单出处。"},
            {"phase": "diagnose", "title": "定位延期环节", "instruction": "依次核对生产、发货、签收节点。",
             "skill_template": "指出首个延误节点及证据，缺少凭据时列为待核。"},
            {"phase": "advise", "title": "准备协商方案", "instruction": "列出待确认的改期与补发方案。",
             "skill_template": "列出方案、受影响分段、接手岗位及需要企业确认的事项。"},
        ]},
    }), now, status="pending")
