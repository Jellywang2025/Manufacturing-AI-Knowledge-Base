"""只迁可解释的稳定配置。普通说明、提示词、标题及枚举值留在原厂。"""

from re import fullmatch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import insert, select
from sqlalchemy.orm import Session

from app.modules.fde_checklist.models import ChecklistItem
from app.modules.fde_checklist.templates import OTC_TEMPLATE
from app.modules.rule_assets.models import Asset, AssetVersion
from app.modules.rule_assets.rules import DEFAULTS
from app.modules.rule_assets.schemas import GuideContent
from app.modules.system.models import DataScope, Role
from app.modules.transfer_pack.models import PortableAlias, PortableKey
from app.modules.transfer_pack.schemas import (
    MetricTemplate,
    Milestone,
    OntologyTemplate,
    RoleTemplate,
    RuleTemplate,
)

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


# 已核准的系统岗位和迁厂岗位目录。业务自填编号通过便携清单翻译。
_DUTIES = "finance|sales|commerce|quality|production|knowledge|warehouse|scoped"
ROLE_CODE = rf"(?:chair|(?:{_DUTIES})-(?:director|clerk|reader)|migration-(?:{_DUTIES})-(?:reader|operator))"
UUID4 = r"[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}"
OPAQUE = rf"p_{UUID4}"
ENUM_VALUES = frozenset({
    "待检", "合格", "不合格", "待处理", "进行中", "已完成", "已取消", "未开始", "未审核", "已审核",
    "启用", "停用", "普通", "加急", "正常", "异常", "通过", "拒绝", "待复核", "已复核",
    "pending", "pass", "fail", "open", "closed", "active", "inactive", "approved", "rejected",
})
METRIC_UNITS = frozenset({"元", "万元", "件", "单", "天", "小时", "分钟", "%", "比例", "人",  "批", "个", "次",
                          "吨", "kg", "mm", "m", "pct", "CNY", "RMB", "件/日"})


def is_role_code(code: str) -> bool:
    return fullmatch(ROLE_CODE, code) is not None


def opaque(code: str) -> bool:
    return fullmatch(OPAQUE, code) is not None


def role_template(role: Role, grants: list[str], code: str) -> RoleTemplate:
    return RoleTemplate(code=code, name=role_display(role.name), data_scope=DataScope(role.data_scope),
                        permissions=grants, active=role.is_active and role.data_scope != DataScope.CUSTOM_DEPT)


def aliases(
    db: Session, workspace: int, items: set[tuple[str, str]],
) -> dict[tuple[str, str], str]:
    if not items:
        return {}
    current = {(row.kind, row.local_key): row.code for row in db.scalars(select(PortableAlias).where(
        PortableAlias.workspace_id == workspace, PortableAlias.kind.in_({kind for kind, _ in items}),
    )) if (row.kind, row.local_key) in items}
    rows = []
    for kind, local_key in sorted(items - current.keys()):
        code = current[(kind, local_key)] = f"p_{uuid4().hex}"
        rows.append({"workspace_id": workspace, "kind": kind, "local_key": local_key, "code": code})
    if rows:
        db.execute(insert(PortableAlias), rows)
    return current


def remember(db: Session, workspace: int, items: set[tuple[str, str, str]]) -> None:
    if items:
        db.execute(insert(PortableAlias), [
            {"workspace_id": workspace, "kind": kind, "local_key": local_key, "code": code}
            for kind, local_key, code in sorted(items)
        ])


def keys(
    db: Session, workspace: int, group: str, ids: set[int],
) -> dict[int, str]:
    if not ids:
        return {}
    known = {row.native_id: row.code for row in db.scalars(select(PortableKey).where(
        PortableKey.workspace_id == workspace, PortableKey.kind == group,
    )) if row.native_id in ids}
    fresh = []
    for native in ids - known.keys():
        code = f"{group}-{uuid4().hex}"
        known[native] = code
        fresh.append({"workspace_id": workspace, "kind": group, "native_id": native, "code": code})
    if fresh:
        db.execute(insert(PortableKey), fresh)
    return known


def builtin_asset(row: Asset, version: AssetVersion) -> RuleTemplate | None:
    if row.kind != "rule" or row.source != "industry":
        return None
    template = DEFAULTS.get(row.object_type)
    if template is None or template.content().model_dump(mode="json") != version.content:
        return None
    return RuleTemplate(code=f"industry-{row.object_type}", kind="rule", object_type=row.object_type,
                        title=template.title, summary=template.summary, content=template.content())


# 可在目标厂执行的公开步骤。整体命中目录才保留指令，禁止拼入本地自由文字。
DELIVERY_GUIDE = GuideContent.model_validate({"steps": [
    {"phase": "query", "title": "核对承诺与签收", "instruction": "读取承诺日和各分段已签收量。",
     "skill_template": "列出客户承诺日、分段计划、发货、签收和原单出处。"},
    {"phase": "diagnose", "title": "定位延期环节", "instruction": "依次核对生产、发货、签收节点。",
     "skill_template": "指出首个延误节点及证据，缺少凭据时列为待核。"},
    {"phase": "advise", "title": "准备协商方案", "instruction": "列出待确认的改期与补发方案。",
     "skill_template": "列出方案、受影响分段、接手岗位及需要企业确认的事项。"},
]})


def clean_asset(asset: RuleTemplate) -> RuleTemplate:
    if asset.code == f"industry-{asset.object_type}" and asset.kind == "rule":
        template = DEFAULTS[asset.object_type]
        return RuleTemplate(code=asset.code, kind="rule", object_type=asset.object_type,
                            title=template.title, summary=template.summary, content=template.content())
    if not fullmatch(asset.kind + "-" + UUID4, asset.code):
        raise HTTPException(422, "规则或指导书缺少稳定配置编号")
    content = asset.content.model_dump(mode="json")
    needs_review = asset.kind == "guide" and (asset.object_type != "commitment" or asset.content != DELIVERY_GUIDE)
    if needs_review:
        names = {"query": "核实事实", "diagnose": "定位原因", "advise": "整理处置建议"}
        content = {"steps": [
            {"phase": step["phase"], "title": names[step["phase"]],
             "instruction": "本地步骤说明待补。",
             "skill_template": "本地技能模板待补。"}
            for step in content["steps"]
        ]}
    title = ("业务规则 " if asset.kind == "rule" else "场景指导书 ") + asset.code[-8:]
    return RuleTemplate.model_validate({
        "code": asset.code, "kind": asset.kind, "object_type": asset.object_type, "title": title,
        "summary": "目标工厂需核对并批准此配置。", "content": content,
        "needs_local_review": True if needs_review else None,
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
    if not fullmatch("milestone-" + UUID4, row.code):
        raise HTTPException(422, "里程碑缺少稳定配置编号")
    return row.model_copy(update={
        "title": "实施节点 " + row.code[-8:], "guide": "",
        "needs_local_review": True,
    })


def clean_object(row: OntologyTemplate, *, dependency_review: bool = False) -> OntologyTemplate:
    review = dependency_review or bool(row.needs_local_review) or any(
        set(field.options) - ENUM_VALUES for field in row.fields
    )
    return row.model_copy(update={
        "name": "业务对象 " + row.code,
        "active": row.active and not review,
        "needs_local_review": True if review else None,
        "fields": tuple(field.model_copy(update={
            "name": f"字段 {index}",
            "options": tuple(value if value in ENUM_VALUES else f"本地取值待核 {slot}"
                             for slot, value in enumerate(field.options, start=1)),
        }) for index, field in enumerate(row.fields, start=1)),
        "relations": tuple(part.model_copy(update={"name": f"关联 {index}"})
                           for index, part in enumerate(row.relations, start=1)),
    })


def clean_metric(row: MetricTemplate, *, dependency_review: bool = False) -> MetricTemplate:
    review = dependency_review or bool(row.needs_local_review) or row.unit not in METRIC_UNITS
    return row.model_copy(update={
        "label": "指标 " + row.code,
        "needs_local_review": True if review else None,
        "unit": row.unit if row.unit in METRIC_UNITS else "本地单位待核",
        "candidates": tuple(candidate.model_copy(update={"label": f"口径 {index}"})
                            for index, candidate in enumerate(row.candidates, start=1)),
    })
