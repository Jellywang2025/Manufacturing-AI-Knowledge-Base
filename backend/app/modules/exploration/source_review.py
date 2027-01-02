"""保留历史审计定义与旧客户端的输入模式，不解释或签发凭证关系。"""

from pydantic import Field, StrictBool

from app.modules.system.schemas import Input, Label

CONFIRMED = "exploration.source.confirm"


class ConfirmInput(Input):
    follow_up: Label
    evidence_index: int = Field(strict=True, ge=0)
    confirmed: StrictBool
    contract: Label
    certificate: Label
    matter: Label
