from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    Field,
    StrictBool,
    StringConstraints,
    field_validator,
    model_validator,
)

from app.modules.knowledge.models import Access, Scope, Status
from app.modules.system.schemas import Id, Input, Label

Revision = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
PersonalAccess = Access | Literal["UNSET"]


class SpaceInput(Input):
    name: Label
    member_ids: list[Id] = Field(default_factory=list, max_length=5000)
    revision: Revision | None = None


class SpaceView(BaseModel):
    id: int
    name: str


class MembershipView(BaseModel):
    name: str
    member_ids: list[int]
    revision: str


class UserGrantInput(Input):
    user_id: Id
    access: Access


class DepartmentGrantInput(Input):
    dept_id: Id
    include_children: bool = False


class AccessInput(Input):
    scope_type: Scope = Scope.UNSET
    user_grants: list[UserGrantInput] = Field(default_factory=list, max_length=5000)
    department_grants: list[DepartmentGrantInput] = Field(default_factory=list, max_length=1000)
    allow_download: bool | None = None
    revision: Revision | None = None

    @model_validator(mode="after")
    def validate_scope(self) -> Self:
        user_ids = {grant.user_id for grant in self.user_grants}
        dept_ids = {grant.dept_id for grant in self.department_grants}
        if len(user_ids) != len(self.user_grants) or len(dept_ids) != len(self.department_grants):
            raise ValueError("同一个授权对象只能设置一次")
        if dept_ids and self.scope_type not in (Scope.DEPT, Scope.COMBINED):
            raise ValueError("当前范围不能设置部门授权")
        if user_ids and self.scope_type == Scope.UNSET:
            raise ValueError("未开放的文件不能设置个人授权")
        return self


class UploadInput(AccessInput):
    version: Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)] | None = None
    status: Status = Status.UNKNOWN
    allow_download: bool | None = True

    @field_validator("version")
    @classmethod
    def empty_version_is_unknown(cls, version: str | None) -> str | None:
        return version or None


class DocumentStatusInput(Input):
    status: Status


class DocumentPurposeInput(Input):
    purpose: Literal["general", "contract"]
    version: Label
    reviewed: StrictBool


class DocumentView(BaseModel):
    id: int
    filename: str
    can_read: bool
    can_download: bool
    can_manage: bool | None = None
    space_id: int | None = None
    version: str | None = None
    status: Status | None = None
    media_type: str | None = None
    allow_download: bool | None = None
    excluded_from_formal_qa: bool | None = None


class PermissionLogView(BaseModel):
    id: int
    actor_id: int
    actor_name: str
    subject_user_id: int | None
    subject_dept_id: int | None
    subject_name: str | None
    field: str
    old_access: str | None
    new_access: str | None
    old_personal_access: PersonalAccess | None = None
    new_personal_access: PersonalAccess | None = None
    created_at: datetime
