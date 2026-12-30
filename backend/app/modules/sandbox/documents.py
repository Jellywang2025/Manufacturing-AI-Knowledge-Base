"""华兴沙箱的合成原件，任何编号和金额均为演示素材。"""

from dataclasses import dataclass
from datetime import date, timedelta
from io import BytesIO
from uuid import uuid4

from PIL import Image, ImageDraw, ImageFont
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.knowledge.models import Access, Document, Scope, Space, Status, UserGrant
from app.modules.knowledge.preview import chinese_font_path
from app.modules.knowledge.recognition_queue import enqueue
from app.modules.system.models import User
from app.modules.system.service import audit

NAMESPACE = "enterprise-docs"


@dataclass(frozen=True)
class Original:
    code: str
    filename: str
    key: str
    media_type: str
    content: bytes
    restricted: bool = False
    scan: bool = False


def scan_pdf(lines: tuple[str, ...], *, sealed: bool = False) -> bytes:
    with Image.new("RGB", (1720, 2100), "white") as page:
        draw = ImageDraw.Draw(page)
        font = ImageFont.truetype(chinese_font_path(), size=54)
        for index, line in enumerate(lines):
            draw.text((135, 170 + index * 160), line, fill="#171818", font=font)
        if sealed:
            draw = ImageDraw.Draw(page, "RGBA")
            draw.ellipse((635, 610, 815, 788), outline=(194, 32, 40, 75), width=11)
            stamp_font = ImageFont.truetype(chinese_font_path(), size=28)
            draw.text((671, 733), "合同专用章", fill="#ba2832", font=stamp_font)
        with BytesIO() as stream:
            page.save(stream, format="PDF", resolution=150)
            return stream.getvalue()


def case_originals(today: date) -> tuple[Original, ...]:
    day = (today - timedelta(days=62)).isoformat()
    formal_scan = scan_pdf((
        "华兴精密机械有限公司销售合同", "合同编号：HX-HT001",
        "甲方：华兴样例客户甲", "合同总金额：780000元",
        f"签订日期：{day}", "预付款比例：20%", "运输方式：专车运输",
    ), sealed=True)
    confidential = scan_pdf((
        "华兴精密机械有限公司底价协议", "合同编号：HX-HT002",
        "甲方：华兴样例客户乙", "保密结算底价：765.43元/件",
        "保密原件仅向明确获准岗位开放。",
    ))
    public_terms = """# HX-HT001 交付对账规则

合同编号：HX-HT001
资料类别：业务制度
客户签收对账专线：仓库与销售分别核对已发 1000 件和客户实收 850 件。
合产工单 MO-088 完工 100 件，分别明确分配 60 件和 30 件。
"""
    penalty = """# HT-2026-018 违约金条款

合同编号：HT-2026-018
第八条约定，因供方原因逾期交货，每逾期一日按未交付部分货款的万分之五计付违约金。
累计违约金不超过未交付部分货款的百分之五。双方书面确认的延期按新交期计算。
"""
    return (
        Original("red_seal", "HX-HT001 红章扫描合同.pdf", uuid4().hex, "application/pdf", formal_scan, scan=True),
        Original("price", "HX-HT002 机密底价协议.pdf", uuid4().hex, "application/pdf", confidential,
                 restricted=True, scan=True),
        Original("terms", "HX-HT001 交付对账规则.md", uuid4().hex, "text/markdown",
                 public_terms.encode("utf-8")),
        Original("penalty", "HT-2026-018 违约金条款.md", uuid4().hex, "text/markdown", penalty.encode("utf-8")),
    )


def stage_documents(
    db: Session, context: PermissionContext, space: Space,
    users: dict[str, User], originals: tuple[Original, ...],
) -> dict[str, int]:
    document_ids = {}
    for original in originals:
        document = Document(
            space_id=space.id, filename=original.filename, object_key=original.key,
            media_type=original.media_type, uploaded_by=users["commerce-clerk"].id,
            version="v1", status=Status.ACTIVE, allow_download=False,
            scope_type=Scope.USER if original.restricted else Scope.COMPANY,
        )
        db.add(document)
        db.flush()
        if original.restricted:
            db.add_all(
                UserGrant(document_id=document.id, user_id=users[code].id, access=level)
                for code, level in (
                    ("chair", Access.READ), ("sales-director", Access.READ),
                    ("finance-director", Access.READ), ("commerce-clerk", Access.DISCOVER),
                )
            )
        audit(
            db, context.user_id, space.workspace_id, "knowledge.document.upload", document.id,
            after={
                "space_id": space.id, "scope_type": document.scope_type,
                "allow_download": False,
            },
        )
        document_ids[original.code] = document.id
    # 保留建档顺序，优先派发无需扫描识别的原件。
    for original in sorted(originals, key=lambda item: item.scan):
        enqueue(db, space.workspace_id, document_ids[original.code], force=original.scan)
    return document_ids
