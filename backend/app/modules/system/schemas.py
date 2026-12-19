from datetime import datetime
from typing import Annotated, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    SecretStr,
    StringConstraints,
)

from app.modules.system.models import DataScope

Id = Annotated[int, Field(gt=0, le=2_147_483_647)]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Code = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_-]{0,79}$")]
Username = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
Password = Annotated[SecretStr, Field(min_length=8, max_length=256)]
type ModelKind = Literal["chat", "vision", "embedding"]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class WorkspaceInput(Input):
    code: Code
    name: Label


class DepartmentInput(Input):
    name: Label
    parent_id: Id | None = None


class RoleInput(WorkspaceInput):
    data_scope: DataScope
    custom_dept_ids: list[Id] = Field(default_factory=list, max_length=1000)
    permissions: list[str] = Field(default_factory=list, max_length=200)


class UserInput(Input):
    username: Username
    password: Password
    dept_id: Id
    role_ids: list[Id] = Field(min_length=1, max_length=100)
    display_name: Label | None = None


class UserUpdate(Input):
    username: Username | None = None
    display_name: Label | None = None
    dept_id: Id | None = None
    role_ids: list[Id] | None = Field(default=None, max_length=100)


class PasswordReset(Input):
    new_password: Password


class LoginInput(Input):
    username: Username
    password: SecretStr = Field(max_length=256)


class PasswordInput(Input):
    old_password: SecretStr = Field(max_length=256)
    new_password: Password


class McpTokenInput(Input):
    name: Label
    bound_user_id: Id | None = None
    bound_role_id: Id | None = None
    expires_at: AwareDatetime


class ModelSettingsInput(Input):
    base_url: str = Field(min_length=1, max_length=2048)
    model_name: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)
    ]
    api_key: SecretStr | None = Field(default=None, max_length=4096)


class ORMView(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class WorkspaceView(ORMView):
    id: int
    code: str
    name: str


class LifecycleView(ORMView):
    is_active: bool
    disabled_at: datetime | None
    deleted_at: datetime | None


class DepartmentView(LifecycleView):
    id: int
    name: str
    parent_id: int | None
    ancestors: str


class RoleView(WorkspaceView, LifecycleView):
    data_scope: DataScope
    permissions: list[str]
    custom_dept_ids: list[int]


class UserView(LifecycleView):
    id: int
    username: str
    display_name: str | None
    workspace_id: int | None
    dept_id: int | None
    role_ids: list[int]
    role_names: list[str]
    data_scopes: list[DataScope]


class TokenView(ORMView):
    id: int
    name: str
    bound_user_id: int | None
    bound_role_id: int | None
    expires_at: datetime
    revoked_at: datetime | None
    token_mask: str


class IssuedTokenView(TokenView):
    plain_token: str


class AuditView(ORMView):
    id: int
    user_id: int | None
    mcp_token_id: int | None
    fde_mcp_token_id: int | None
    action: str
    resource_id: int | None
    created_at: datetime
    ip: str | None
    request_id: str | None
    actor_name: str | None
    action_label: str
    diff: dict[str, dict[str, JsonValue]] | None


class LoginView(BaseModel):
    access_token: str
    token_type: str = "bearer"
    must_change_password: bool


class ProfileView(ORMView):
    workspace_id: int | None
    user_id: int | None
    username: str | None
    is_fde_admin: bool
    role_ids: tuple[int, ...]
    role_names: tuple[str, ...]
    dept_id: int | None
    dept_descendants: frozenset[int]
    data_scope: DataScope
    permissions: frozenset[str]


class PermissionView(ORMView):
    code: str
    name: str


class ModelSettingsView(BaseModel):
    base_url: str
    model_name: str
    api_key_masked: str
    source: str


class ConnectionView(BaseModel):
    success: bool
