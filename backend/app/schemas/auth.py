"""Auth (SY-002)."""

from typing import Literal

from pydantic import AwareDatetime, Field, SecretStr

from app.schemas.common import ApiModel, ApiRequest
from app.schemas.enums import Role


class LoginRequest(ApiRequest):
    username: str = Field(min_length=1, max_length=100)
    password: SecretStr = Field(min_length=1)


class CurrentUserRead(ApiModel):
    user_id: int
    username: str
    role: Role
    patient_id: int | None = None
    doctor_id: int | None = None
    crew_member_id: int | None = None
    full_name: str | None = Field(
        default=None,
        description="The name on the linked patient, doctor or crew record, for the top bar; null for admin and custodian accounts.",
    )


class TokenResponse(ApiModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_at: AwareDatetime
    user: CurrentUserRead
