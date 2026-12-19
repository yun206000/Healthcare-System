"""Records management controller (DM-001 ... DM-012): retention, destruction, signatures,
purposes, privacy notices, backups and integrity checks."""

from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, Query, status
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app.api.deps import NOT_FOUND, NOT_FOUND_OR_CONFLICT, PROTECTED_RESPONSES, A, D, P, R, allow
from app.core.audit import AuditContext, get_audit_context
from app.core.config import Settings, get_settings
from app.core.database import get_db_session, get_engine
from app.core.errors import problem_responses
from app.core.security import Principal, get_current_principal
from app.schemas.common import Page, PageQuery, PathId
from app.schemas.records import (
    BackupRead,
    BackupStarted,
    DestructionDecision,
    DestructionLogRead,
    DestructionRequestCreate,
    DestructionRequestFilter,
    DestructionRequestRead,
    ExpiringRecord,
    ExpiringRecordQuery,
    IntegrityCheckRead,
    NoticeAckCreate,
    NoticeAckRead,
    PrivacyNoticeCreate,
    PrivacyNoticeRead,
    ProcessingPurposeCreate,
    ProcessingPurposeRead,
    RetentionRuleCreate,
    RetentionRuleRead,
    SignatureCreate,
    SignatureRead,
    UnsignedDiagnosis,
    UnsignedDiagnosisQuery,
)


from app.services.backup_service import BackupService, run_backup
from app.services.records_service import RecordsService


def get_records_service(
    session: Annotated[Session, Depends(get_db_session)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> RecordsService:
    """Build one RecordsService per request with its own database session."""
    return RecordsService(session, settings)


def get_backup_service(
    session: Annotated[Session, Depends(get_db_session)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> BackupService:
    return BackupService(session, settings)


Ctx = Annotated[AuditContext, Depends(get_audit_context)]

router = APIRouter(tags=["Records management"], responses=PROTECTED_RESPONSES)
public = APIRouter(tags=["Records management"], responses=problem_responses(422, 501))


# ---------------------------------------------------------------- retention
@router.get("/expiring-records", dependencies=[allow(R)])
def list_expiring_records(
    query: Annotated[ExpiringRecordQuery, Query()],
    service: Annotated[RecordsService, Depends(get_records_service)],
) -> list[ExpiringRecord]:
    """Diagnosis records and evidence files whose retention ends within N days (default 30), plus those already
    past it and not destroyed yet (`include_expired=false` leaves them out). (DM-002, DM-001, DM-003)"""
    return service.list_expiring_records(query)


@router.get("/retention-rules", dependencies=[allow(R, A)])
def list_retention_rules(
    service: Annotated[RecordsService, Depends(get_records_service)]
) -> list[RetentionRuleRead]:
    """Retention rules per record kind (diagnosis, image, video) with their legal basis. (DM-012, DM-001)"""
    return service.list_retention_rules()


@router.post("/retention-rules", status_code=status.HTTP_201_CREATED, dependencies=[allow(R)], responses=problem_responses(409))
def create_retention_rule(
    body: RetentionRuleCreate,
    service: Annotated[RecordsService, Depends(get_records_service)]
) -> RetentionRuleRead:
    """Add a retention rule effective from a date, e.g. when MOHW finalizes the video rule. (DM-012)
    Rules are versioned by `effective_from`, never edited, so past decisions stay explainable.
    """
    return service.create_retention_rule(body)


# ---------------------------------------------------------------- destruction
@router.get("/destruction-requests", dependencies=[allow(R)])
def list_destruction_requests(
    filters: Annotated[DestructionRequestFilter, Query()],
    service: Annotated[RecordsService, Depends(get_records_service)],
) -> Page[DestructionRequestRead]:
    """List destruction requests by status. (DM-003)"""
    return service.list_destruction_requests(filters)


@router.post(
    "/destruction-requests", status_code=status.HTTP_201_CREATED, dependencies=[allow(R)], responses=NOT_FOUND_OR_CONFLICT
)
def create_destruction_request(
    body: DestructionRequestCreate,
    service: Annotated[RecordsService, Depends(get_records_service)],
    principal: Annotated[Principal, Depends(get_current_principal)],
) -> DestructionRequestRead:
    """Request destruction of a record whose retention has ended; 409 `under_retention` otherwise. (DM-003)"""
    return service.create_destruction_request(body, principal)


@router.get("/destruction-requests/{request_id}", dependencies=[allow(R)], responses=NOT_FOUND)
def get_destruction_request(
    request_id: PathId,
    service: Annotated[RecordsService, Depends(get_records_service)],
) -> DestructionRequestRead:
    """Get one destruction request. (DM-003)"""
    return service.get_destruction_request(request_id)


@router.patch("/destruction-requests/{request_id}", dependencies=[allow(R)], responses=NOT_FOUND_OR_CONFLICT)
def decide_destruction_request(
    request_id: PathId,
    body: DestructionDecision,
    service: Annotated[RecordsService, Depends(get_records_service)],
    ctx: Ctx,
) -> DestructionRequestRead:
    """Approve or reject a destruction request; approval destroys the record. (DM-003, DM-004)

    Approval deletes the rows and writes `destruction_log` (IDs, hash, method, approver; no clinical
    content) in one transaction, then deletes the stored files.
    """
    return service.decide_destruction(request_id, body, ctx)


@router.get("/destruction-logs", dependencies=[allow(R)])
def list_destruction_logs(
    page: Annotated[PageQuery, Query()],
    service: Annotated[RecordsService, Depends(get_records_service)],
) -> Page[DestructionLogRead]:
    """The append-only record of destroyed records. (DM-004)"""
    return service.list_destruction_logs(page)


# ---------------------------------------------------------------- signatures
@router.post(
    "/diagnoses/{diagnosis_id}/signatures",
    status_code=status.HTTP_201_CREATED,
    dependencies=[allow(D, A)],
    responses=NOT_FOUND_OR_CONFLICT,
)
def sign_diagnosis(
    diagnosis_id: PathId,
    body: SignatureCreate,
    ctx: Ctx,
    service: Annotated[RecordsService, Depends(get_records_service)],
) -> SignatureRead:
    """Sign a diagnosis (doctor), or apply a temporary institutional signature. (DM-005)

    Computes `record_hash` over the record; a doctor signature replaces an institutional one.
    """
    return service.sign_diagnosis(diagnosis_id, body, ctx)


@router.get("/unsigned-diagnoses", dependencies=[allow(D, A)])
def list_unsigned_diagnoses(
    query: Annotated[UnsignedDiagnosisQuery, Query()],
    principal: Annotated[Principal, Depends(get_current_principal)],
    service: Annotated[RecordsService, Depends(get_records_service)],
) -> list[UnsignedDiagnosis]:
    """Records not yet signed by the doctor; `overdue` after 24 hours. Metadata only. (DM-005)"""
    return service.list_unsigned_diagnoses(query, principal)


# ---------------------------------------------------------------- processing purposes
@router.get("/processing-purposes", dependencies=[allow()])
def list_processing_purposes(
    service: Annotated[RecordsService, Depends(get_records_service)],
) -> list[ProcessingPurposeRead]:
    """Processing purposes with their lawful basis. (DM-006)"""
    return service.list_processing_purposes()


@router.post("/processing-purposes", status_code=status.HTTP_201_CREATED, dependencies=[allow(A, R)], responses=problem_responses(409))
def create_processing_purpose(
    body: ProcessingPurposeCreate,
    service: Annotated[RecordsService, Depends(get_records_service)],
) -> ProcessingPurposeRead:
    """Register a purpose of sensitive data processing and its lawful basis. (DM-006)"""
    return service.create_processing_purpose(body)


# ---------------------------------------------------------------- privacy notices
@public.get("/privacy-notices")
def list_privacy_notices(
    service: Annotated[RecordsService, Depends(get_records_service)],
) -> list[PrivacyNoticeRead]:
    """Published privacy notices, newest first. Public: shown before any data is collected. (DM-008)"""
    return service.list_privacy_notices()


@public.get("/privacy-notices/{notice_version}", responses=problem_responses(404))
def get_privacy_notice(
    notice_version: PathId,
    service: Annotated[RecordsService, Depends(get_records_service)],
) -> PrivacyNoticeRead:
    """One privacy notice version. Public. (DM-008)"""
    return service.get_privacy_notice(notice_version)


@router.post("/privacy-notices", status_code=status.HTTP_201_CREATED, dependencies=[allow(A, R)], responses=problem_responses(409))
def publish_privacy_notice(
    body: PrivacyNoticeCreate,
    service: Annotated[RecordsService, Depends(get_records_service)],
) -> PrivacyNoticeRead:
    """Publish a new privacy notice version. (DM-008)"""
    return service.publish_privacy_notice(body)


@router.post(
    "/patients/{patient_id}/notice-acknowledgements",
    status_code=status.HTTP_201_CREATED,
    dependencies=[allow(P, A)],
    responses=NOT_FOUND_OR_CONFLICT,
)
def acknowledge_privacy_notice(
    patient_id: PathId,
    body: NoticeAckCreate,
    principal: Annotated[Principal, Depends(get_current_principal)],
    service: Annotated[RecordsService, Depends(get_records_service)],
) -> NoticeAckRead:
    """Record that the patient saw a notice version, and when (database time). (DM-008)"""
    return service.acknowledge_privacy_notice(patient_id, body, principal)


# ---------------------------------------------------------------- backups
@router.get("/backups", dependencies=[allow(A, R)])
def list_backups(
    page: Annotated[PageQuery, Query()],
    service: Annotated[BackupService, Depends(get_backup_service)],
) -> Page[BackupRead]:
    """Finished backups, newest first: start and end time, size, checksum and status. (DM-009)"""
    return service.list(page)


@router.post("/backups", status_code=status.HTTP_202_ACCEPTED, dependencies=[allow(A)], responses=problem_responses(409))
def start_backup(
    background: BackgroundTasks,
    service: Annotated[BackupService, Depends(get_backup_service)],
    engine: Annotated[Engine, Depends(get_engine)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> BackupStarted:
    """Start a backup of the database and the evidence store now; the daily job also runs it. (DM-009)

    It runs after this answer (a dump can take minutes) and appears in GET /backups when it has
    finished, as `ok` or `failed`. 409 while another backup is running.
    """
    started = service.ensure_idle()
    background.add_task(run_backup, engine, settings)
    return started


# ---------------------------------------------------------------- integrity
@router.post("/evidence-files/{evidence_id}/integrity-checks", dependencies=[allow(R, A, D)], responses=NOT_FOUND)
def check_evidence_integrity(
    evidence_id: PathId,
    service: Annotated[RecordsService, Depends(get_records_service)],
) -> IntegrityCheckRead:
    """Re-hash a stored evidence file and compare it with the SHA-256 taken at upload. (DM-010)"""
    return service.verify_integrity(evidence_id)
