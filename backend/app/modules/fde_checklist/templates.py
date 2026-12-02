from dataclasses import dataclass
from enum import StrEnum


class Stage(StrEnum):
    TARGET = "target"
    EXTRACT = "extract"
    QUALITY = "quality"
    MAPPING = "mapping"
    HANDOVER = "handover"


STAGE_NAMES = {
    Stage.TARGET: "借势定靶",
    Stage.EXTRACT: "降本取数",
    Stage.QUALITY: "体检与缺口处置",
    Stage.MAPPING: "映射与口径拍板",
    Stage.HANDOVER: "验收交付与防烂尾",
}


class ToolPath(StrEnum):
    ORGANIZATION = "/system/organization"
    SOURCES = "/data/sources"
    QUALITY = "/data/quality"
    MAPPING = "/data/mapping"
    METRICS = "/data/metrics"
    MCP = "/services/mcp"


@dataclass(frozen=True)
class TemplateItem:
    stage: Stage
    title: str
    guide: str
    tool: ToolPath


OTC_TEMPLATE = (
    TemplateItem(
        Stage.TARGET,
        "请企业负责人确认先做的经营问题",
        "与企业负责人和销售负责人一起选一个当期问题，如延期交付或逾期回款。"
        "可以问：「这个月哪类订单最需要提前预警？我们先抽哪几单来核对？」"
        "记录目标、样本范围、负责拍板的人和复核日期。",
        ToolPath.ORGANIZATION,
    ),
    TemplateItem(
        Stage.TARGET,
        "确认四个取数岗位与对接人",
        "请销售、生产计划、仓库和财务分别指定一名熟悉原单的人。"
        "可以说：「请每个岗位定一位能核对单据的同事，数据有歧义时由谁确认？」"
        "逐岗记录对接人、负责的源系统和联系方式。",
        ToolPath.ORGANIZATION,
    ),
    TemplateItem(
        Stage.EXTRACT,
        "发出按岗位拆分的最小取数清单",
        "给各岗位经办人发各自的字段清单和脱敏样例。"
        "可以说：「只要样例中的列和商定日期范围，客户姓名、手机号可先去掉。」"
        "收到样本后核对合同号、销售订单号、生产工单号、签收与收款字段。",
        ToolPath.SOURCES,
    ),
    TemplateItem(
        Stage.EXTRACT,
        "试跑只读或 Excel 落仓",
        "请系统管理员提供只读账号，或请经办人按原表头导出 Excel。"
        "可以问：「能否先导一周记录，让我们和原单逐条对一遍？」"
        "核对源系统、原单号、导入批次、取数时间和入仓行数。",
        ToolPath.SOURCES,
    ),
    TemplateItem(
        Stage.QUALITY,
        "与经办人核对自动体检样本",
        "从空值、非法日期、负值、重复、关联不齐和时序异常中挑代表记录。"
        "可以问：「这张单是漏填、补录、退货，还是正常例外？」"
        "用原单和经办人的说明确认原因与处理口径。",
        ToolPath.QUALITY,
    ),
    TemplateItem(
        Stage.QUALITY,
        "登记数据缺口与补录责任",
        "和计划、仓库或财务核实合产分配、签收日期等事实是否在源头存在。"
        "可以问：「这个字段在哪张单上能查到，谁最适合补录和复核？」"
        "登记影响范围、补录责任、完成日期与暂行降级口径。",
        ToolPath.QUALITY,
    ),
    TemplateItem(
        Stage.MAPPING,
        "核对合同、订单和工单的关联",
        "请销售和计划员各找直接合同、框架合同分批订单及合产工单样本。"
        "可以问：「这批货按哪张原单分配到销售订单？没有分配记录的批次怎么标？」"
        "以原单确认关联字段，分配待定的工单单独标记。",
        ToolPath.MAPPING,
    ),
    TemplateItem(
        Stage.MAPPING,
        "请数据所有者确认指标口径",
        "请销售、生产和财务用同一批订单核算交期、完工和回款。"
        "可以说：「请看这三笔差异分别由哪个计算规则造成，现场确认生效规则。」"
        "记录差异、最终定义、确认人和生效日期。",
        ToolPath.METRICS,
    ),
    TemplateItem(
        Stage.HANDOVER,
        "用原单完成一次联合验收",
        "与企业负责人复核预警样本、数据缺口和口径裁决。"
        "可以说：「请挑一笔认为最难解释的订单，我们一起从结果回到合同、出库和回款凭证。」"
        "逐项记下通过结果、未结问题及降级条件。",
        ToolPath.QUALITY,
    ),
    TemplateItem(
        Stage.HANDOVER,
        "移交维护责任与服务发布条件",
        "请企业负责人指定日常取数、口径更新和权限复查责任人。"
        "可以问：「下次数据中断、规则变更或人员离岗时，谁来处理和复核？」"
        "记录复查周期、缺口关闭条件和 MCP 发布前须确认的事项。",
        ToolPath.MCP,
    ),
)
