"""只迁可解释的稳定配置。普通说明、提示词、标题及枚举值留在原厂。"""

from re import fullmatch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.modules.fde_checklist.models import ChecklistItem
from app.modules.fde_checklist.templates import OTC_TEMPLATE
from app.modules.rule_assets.models import Asset, AssetVersion
from app.modules.rule_assets.rules import DEFAULTS
from app.modules.system.models import DataScope, Role
from app.modules.transfer_pack.models import PortableKey
from app.modules.transfer_pack.schemas import (
    Milestone,
    OntologyTemplate,
    RoleTemplate,
    RuleTemplate,
)
from ontology_core.metrics import MetricSpec

# 可跨厂显示的标准岗位词汇。其它名称仅在本厂保留。
ROLE_WORDS = (
    "迁厂", "模板", "质检", "查阅", "工艺", "资料", "行域", "财务", "销售", "商务",
    "总监", "专员", "老板", "主管", "经理", "仓库", "生产", "审计", "管理", "质量",
    "权限", "管理员", "负责人", "目标工厂", "口径", "裁决员", "只读", "录入", "部门",
    "目标厂", "本地", "维护", "的", "职责",
)
ROLE_RE = "(?:" + "|".join(ROLE_WORDS) + "){1,9}"
ROLE_DISPLAY = "岗位模板"


def role_display(name: str) -> str:
    return name if fullmatch(ROLE_RE, name) else ROLE_DISPLAY


def role_template(role: Role, grants: list[str]) -> RoleTemplate:
    return RoleTemplate(code=role.code, name=role_display(role.name), data_scope=DataScope(role.data_scope),
                        permissions=grants, active=role.is_active and role.data_scope != DataScope.CUSTOM_DEPT)


def keys(
    db: Session, workspace: int, group: str, ids: set[int],
) -> dict[int, str]:
    if not ids:
        return {}
    known = {row.native_id: row.code for row in db.scalars(select(PortableKey).where(
        PortableKey.workspace_id == workspace, PortableKey.kind == group,
    )) if row.native_id in ids}
    for native in ids - known.keys():
        code = f"{group}-{uuid4().hex}"
        known[native] = code
        db.add(PortableKey(workspace_id=workspace, kind=group, native_id=native, code=code))
    return known


def builtin_asset(row: Asset, version: AssetVersion) -> RuleTemplate | None:
    if row.kind != "rule" or row.source != "industry":
        return None
    template = DEFAULTS.get(row.object_type)
    if template is None or template.content().model_dump(mode="json") != version.content:
        return None
    return RuleTemplate(code=f"industry-{row.object_type}", kind="rule", object_type=row.object_type,
                        title=template.title, summary=template.summary, content=template.content())


def clean_asset(asset: RuleTemplate) -> RuleTemplate:
    if asset.code == f"industry-{asset.object_type}" and asset.kind == "rule":
        template = DEFAULTS[asset.object_type]
        return RuleTemplate(code=asset.code, kind="rule", object_type=asset.object_type,
                            title=template.title, summary=template.summary, content=template.content())
    if not fullmatch(asset.kind + "-[0-9a-f]{32}", asset.code):
        raise HTTPException(422, "规则或指导书缺少稳定配置编号")
    content = asset.content.model_dump(mode="json")
    if asset.kind == "guide":
        names = {"query": "核实事实", "diagnose": "定位原因", "advise": "整理处置建议"}
        content = {"steps": [
            {"phase": step["phase"], "title": names[step["phase"]],
             "instruction": "按本厂批准依据核对此步骤。",
             "skill_template": "仅引用当前授权的业务依据。"}
            for step in content["steps"]
        ]}
    title = ("业务规则 " if asset.kind == "rule" else "场景指导书 ") + asset.code[-8:]
    return RuleTemplate.model_validate({
        "code": asset.code, "kind": asset.kind, "object_type": asset.object_type, "title": title,
        "summary": "目标工厂需核对并批准此配置。", "content": content,
    })


def builtin_milestone(row: ChecklistItem) -> Milestone | None:
    if not 10 <= row.sort_order <= len(OTC_TEMPLATE) * 10 or row.sort_order % 10:
        return None
    template = OTC_TEMPLATE[row.sort_order // 10 - 1]
    if (row.stage_code, row.tool_path, row.title, row.guide) != (
        template.stage, template.tool, template.title, template.guide,
    ):
        return None
    return Milestone(code=f"otc-step-{row.sort_order}", stage=template.stage, tool=template.tool,
                     title=template.title, guide=template.guide, sort_order=row.sort_order)


def clean_milestone(row: Milestone) -> Milestone:
    if (row.code == f"otc-step-{row.sort_order}" and not row.sort_order % 10
            and 10 <= row.sort_order <= len(OTC_TEMPLATE) * 10):
        template = OTC_TEMPLATE[row.sort_order // 10 - 1]
        return Milestone(code=f"otc-step-{row.sort_order}", stage=template.stage, tool=template.tool,
                         title=template.title, guide=template.guide, sort_order=row.sort_order)
    if not fullmatch(r"milestone-[0-9a-f]{32}", row.code):
        raise HTTPException(422, "里程碑缺少稳定配置编号")
    return row.model_copy(update={"title": "实施节点 " + row.code[-8:], "guide": ""})


def clean_object(row: OntologyTemplate) -> OntologyTemplate:
    return row.model_copy(update={
        "name": "业务对象 " + row.code,
        "fields": tuple(field.model_copy(update={
            "name": f"字段 {index}", "options": tuple(f"选项 {option}" for option in range(1, len(field.options) + 1)),
        }) for index, field in enumerate(row.fields, start=1)),
        "relations": tuple(part.model_copy(update={"name": f"关联 {index}"})
                           for index, part in enumerate(row.relations, start=1)),
    })


def clean_metric(row: MetricSpec) -> MetricSpec:
    return row.model_copy(update={
        "label": "指标 " + row.code,
        "candidates": tuple(candidate.model_copy(update={"label": f"口径 {index}"})
                            for index, candidate in enumerate(row.candidates, start=1)),
    })
