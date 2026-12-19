"""Records management / compliance (DM-001 ... DM-012)."""

from datetime import date
from typing import Literal

from pydantic import AwareDatetime, Field

from app.schemas.common import ApiModel, ApiRequest, Id, PageQuery, QueryModel, Sha256Hex
from app.schemas.enums import (
    BackupStatus,
    DestructionStatus,
    EvidenceFileType,
    IntegrityStatus,
    RecordType,
    RetentionRecordKind,
    SignatureType,
)


# ---------------------------------------------------------------- retention (DM-001, DM-002, DM-012)
class ExpiringRecordQuery(QueryModel):
    within_days: int = Field(default=30, ge=1, le=365)
    record_type: RecordType | None = None
    # Also list records whose retention already ended and that are not destroyed yet (DM-003: these are
    # the ones the custodian can remove). False = only those ending in the next `within_days` (DM-002 as written).
    include_expired: bool = True


class ExpiringRecord(ApiModel):
    record_type: RecordType
    record_id: int
    patient_id: int
    patient_name: str
    file_type: EvidenceFileType | None = None
    retention_until: date
    days_left: int
    pending_destruction_request_id: int | None = None


class RetentionRuleCreate(ApiRequest):
    record_kind: RetentionRecordKind
    min_years: int = Field(ge=1, le=100)
    years_after_majority: int = Field(default=7, ge=0, le=100)
    basis: str = Field(min_length=3, max_length=500, examples=["Medical Care Act Art. 70"])
    effective_from: date


class RetentionRuleRead(ApiModel):
    rule_id: int
    record_kind: RetentionRecordKind
    min_years: int
    years_after_majority: int
    basis: str
    effective_from: date
    updated_at: AwareDatetime


# ---------------------------------------------------------------- destruction (DM-003, DM-004)
class DestructionRequestCreate(ApiRequest):
    record_type: RecordType
    record_id: Id


class DestructionDecision(ApiRequest):
    status: Literal[DestructionStatus.approved, DestructionStatus.rejected]


class DestructionRequestRead(ApiModel):
    request_id: int
    record_type: RecordType
    record_id: int
    requested_by: int
    requested_at: AwareDatetime
    status: DestructionStatus
    decided_by: int | None = None
    decided_at: AwareDatetime | None = None
    destruction_id: int | None = Field(default=None, description="Set once the approved destruction has run (DM-004).")


class DestructionRequestFilter(PageQuery):
    status: DestructionStatus | None = None


class DestructionLogRead(ApiModel):
    destruction_id: int
    record_type: RecordType
    record_id: int
    file_sha256: str | None = None
    destroyed_at: AwareDatetime
    approved_by: int
    method: str


# ---------------------------------------------------------------- signatures (DM-005)
class SignatureCreate(ApiRequest):
    signature_type: SignatureType
    signature: str = Field(min_length=16, description="Signature over the record hash (base64).")


class SignatureRead(ApiModel):
    diagnosis_id: int
    record_hash: Sha256Hex
    signature_type: SignatureType
    signed_at: AwareDatetime


class UnsignedDiagnosisQuery(QueryModel):
    overdue_only: bool = Field(default=False, description="Only records unsigned for more than 24 hours.")
    doctor_id: Id | None = None


class UnsignedDiagnosis(ApiModel):
    diagnosis_id: int
    doctor_id: int
    patient_id: int
    created_at: AwareDatetime
    hours_unsigned: float
    overdue: bool
    signature_type: SignatureType | None = Field(
        default=None, description="'institutional' = temporary signature the doctor must still replace."
    )


# ---------------------------------------------------------------- purposes and privacy notices (DM-006, DM-008)
class ProcessingPurposeCreate(ApiRequest):
    purpose_code: str = Field(pattern=r"^[a-z][a-z0-9_]{1,49}$", examples=["telemedicine"])
    description: str = Field(min_length=3, max_length=1000)
    lawful_basis: str = Field(min_length=3, max_length=500, examples=["PDPA Art. 6(1)(2)"])


class ProcessingPurposeRead(ApiModel):
    purpose_code: str
    description: str
    lawful_basis: str
    updated_at: AwareDatetime


class PrivacyNoticeCreate(ApiRequest):
    """The server assigns the next version number."""

    body: str = Field(min_length=20, description="Purpose, data categories, use, retention and rights (DM-008).")


class PrivacyNoticeRead(ApiModel):
    notice_version: int
    body: str
    published_at: AwareDatetime


class NoticeAckCreate(ApiRequest):
    notice_version: Id


class NoticeAckRead(ApiModel):
    ack_id: int
    patient_id: int
    notice_version: int
    acknowledged_at: AwareDatetime


# ---------------------------------------------------------------- backups (DM-009)
class BackupStarted(ApiModel):
    """The answer to POST /backups. The backup runs after it; GET /backups lists it once it has finished
    (backup_log is append-only, so a backup gets its row only when it ends)."""

    status: Literal[BackupStatus.running] = BackupStatus.running
    requested_at: AwareDatetime


class BackupRead(ApiModel):
    backup_id: int
    started_at: AwareDatetime
    finished_at: AwareDatetime | None = None
    target_uri: str
    size_bytes: int | None = None
    checksum: str | None = None
    status: BackupStatus


# ---------------------------------------------------------------- integrity (DM-010)
class IntegrityCheckRead(ApiModel):
    evidence_id: int
    expected_sha256: Sha256Hex
    actual_sha256: Sha256Hex | None = Field(default=None, description="Null when the file is missing.")
    integrity_status: IntegrityStatus
    verified_at: AwareDatetime

