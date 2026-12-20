"""Records compliance (DM-001 ... DM-012): retention, destruction, signatures, privacy notices and
integrity checks. Backups (DM-009): backup_service.py. Evidence upload and download (DM-010, DM-011):
evidence_service.py, with the store in app/core/storage.py."""

import logging
from datetime import UTC, datetime

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.audit import AuditContext
from app.core.config import Settings
from app.core.database import set_audit_context
from app.core.errors import ApiError, Conflict, NotFound
from app.core.security import Principal
from app.core.storage import EvidenceStore, FileMissing, IntegrityMismatch, StoreNotConfigured
from app.repositories.postgres.appointment_repository import AppointmentRepository
from app.repositories.postgres.consent_repository import ConsentRepository
from app.repositories.postgres.evidence_repository import EvidenceRepository
from app.repositories.postgres.evidence_storage_repository import EvidenceStorageRepository
from app.repositories.postgres.patient_repository import PatientRepository
from app.repositories.postgres.privacy_repository import PrivacyRepository
from app.repositories.postgres.retention_repository import RetentionRepository
from app.repositories.postgres.signature_repository import SignatureRepository
from app.schemas.common import Page, PageQuery
from app.schemas.enums import DestructionStatus, IntegrityStatus, Role
from app.schemas.records import (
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

log = logging.getLogger(__name__)


class RecordsService:
    def __init__(self, session: Session, settings: Settings) -> None:
        self._session = session
        self._settings = settings

    def list_retention_rules(self) -> list[RetentionRuleRead]:
        """DM-012: every rule, read-only, so no commit."""
        rows = RetentionRepository(self._session).list_rules()
        return [RetentionRuleRead.model_validate(row) for row in rows]

    def create_retention_rule(self, body: RetentionRuleCreate) -> RetentionRuleRead:
        """DM-012: rules are versioned by effective_from, never edited."""
        repo = RetentionRepository(self._session)
        try:
            row = repo.insert_rule(
                record_kind=body.record_kind.value,
                min_years=body.min_years,
                years_after_majority=body.years_after_majority,
                basis=body.basis,
                effective_from=body.effective_from,
            )
            self._session.commit()
        except IntegrityError:
            self._session.rollback()
            raise Conflict(
                "retention_rule_exists",
                f"A {body.record_kind.value} rule effective from {body.effective_from} already exists.",
            )
        return RetentionRuleRead.model_validate(row)

    def list_expiring_records(self, query: ExpiringRecordQuery) -> list[ExpiringRecord]:
        """DM-002: diagnoses and evidence files whose retention ends within N days, read-only.

        With `include_expired` (default) also those past their retention date and not yet destroyed,
        however long ago it ended, so the custodian can request and approve their removal (DM-003)."""
        rows = RetentionRepository(self._session).expiring_within(query.within_days, query.include_expired)
        records = [ExpiringRecord.model_validate(row) for row in rows]
        if query.record_type is not None:
            records = [record for record in records if record.record_type == query.record_type]
        return records

    def list_processing_purposes(self) -> list[ProcessingPurposeRead]:
        """DM-006: every purpose with its lawful basis, read-only, so no commit."""
        rows = ConsentRepository(self._session).list_purposes()
        return [ProcessingPurposeRead.model_validate(row) for row in rows]

    def create_processing_purpose(self, body: ProcessingPurposeCreate) -> ProcessingPurposeRead:
        """DM-006: purpose_code is the primary key, so a repeated code is a 409."""
        repo = ConsentRepository(self._session)
        try:
            row = repo.insert_purpose(
                purpose_code=body.purpose_code,
                description=body.description,
                lawful_basis=body.lawful_basis,
            )
            self._session.commit()
        except IntegrityError:
            self._session.rollback()
            raise Conflict(
                "processing_purpose_exists",
                f"A processing purpose with code '{body.purpose_code}' already exists.",
            )
        return ProcessingPurposeRead.model_validate(row)

    def list_privacy_notices(self) -> list[PrivacyNoticeRead]:
        """DM-008: every published version, newest first. Read-only, so no commit."""
        rows = PrivacyRepository(self._session).list_notices()
        return [PrivacyNoticeRead.model_validate(row) for row in rows]

    def get_privacy_notice(self, notice_version: int) -> PrivacyNoticeRead:
        """DM-008: one version, or 404 if it was never published."""
        row = PrivacyRepository(self._session).get_notice(notice_version)
        if row is None:
            raise NotFound("Privacy notice", notice_version)
        return PrivacyNoticeRead.model_validate(row)

    def publish_privacy_notice(self, body: PrivacyNoticeCreate) -> PrivacyNoticeRead:
        """DM-008: the database assigns the next version; published versions are never edited."""
        repo = PrivacyRepository(self._session)
        try:
            row = repo.insert_notice(body.body)
            self._session.commit()
        except IntegrityError:
            self._session.rollback()
            raise Conflict(
                "privacy_notice_version_taken",
                "Another privacy notice was published at the same moment. Please try again.",
            )
        return PrivacyNoticeRead.model_validate(row)

    def acknowledge_privacy_notice(self, patient_id: int, body: NoticeAckCreate, principal: Principal) -> NoticeAckRead:
        """DM-008: store which notice version the patient saw, and when (database time)."""
        if principal.role == Role.patient and principal.patient_id != patient_id:
            raise ApiError(403, "forbidden", "Patients may only acknowledge notices for themselves.")
        if PatientRepository(self._session).get(patient_id) is None:
            raise NotFound("Patient", patient_id)
        repo = PrivacyRepository(self._session)
        if repo.get_notice(body.notice_version) is None:
            raise NotFound("Privacy notice", body.notice_version)
        row = repo.insert_ack(patient_id, body.notice_version)
        if row is None:
            raise Conflict(
                "notice_already_acknowledged",
                f"Patient {patient_id} already acknowledged privacy notice version {body.notice_version}.",
            )
        self._session.commit()
        return NoticeAckRead.model_validate(row)

    # ------------------------------------------------------------ destruction (DM-003, DM-004)
    def list_destruction_requests(self, filters: DestructionRequestFilter) -> Page[DestructionRequestRead]:
        repo = RetentionRepository(self._session)
        status = filters.status.value if filters.status else None
        rows = repo.list_requests(status, filters.limit, filters.offset)
        return Page[DestructionRequestRead](
            items=[DestructionRequestRead(**row._mapping) for row in rows],
            total=repo.count_requests(status),
            limit=filters.limit,
            offset=filters.offset,
        )

    def get_destruction_request(self, request_id: int) -> DestructionRequestRead:
        row = RetentionRepository(self._session).get_request(request_id)
        if row is None:
            raise NotFound("destruction_request", request_id)
        return DestructionRequestRead(**row._mapping)

    def create_destruction_request(self, body: DestructionRequestCreate, principal: Principal) -> DestructionRequestRead:
        """DM-003: only records whose retention has ended can be requested."""
        repo = RetentionRepository(self._session)
        record_type = body.record_type.value
        record = repo.get_record_for_destruction(record_type, body.record_id)
        if record is None:
            raise NotFound(record_type, body.record_id)
        if record.under_retention:
            raise Conflict(
                "under_retention",
                f"{record_type} {body.record_id} (or one of its evidence files) is still under retention.",
            )
        if repo.has_open_request(record_type, body.record_id):
            raise Conflict("destruction_request_exists", f"{record_type} {body.record_id} already has an open request.")
        request_id = repo.insert_request(record_type, body.record_id, principal.user_id)
        self._session.commit()
        return self.get_destruction_request(request_id)

    def decide_destruction(self, request_id: int, body: DestructionDecision, ctx: AuditContext) -> DestructionRequestRead:
        """DM-003 / DM-004: on approval delete the rows and write destruction_log in one transaction, then
        the stored files. The deletions are logged in access_log under the custodian (RD-009)."""
        set_audit_context(self._session, ctx)
        principal = ctx.principal
        repo = RetentionRepository(self._session)
        request = repo.get_request(request_id, for_update=True)
        if request is None:
            raise NotFound("destruction_request", request_id)
        if request.status != DestructionStatus.pending:
            raise Conflict("already_decided", f"Destruction request {request_id} is already {request.status}.")

        if body.status == DestructionStatus.rejected:
            repo.set_request_status(request_id, DestructionStatus.rejected.value, principal.user_id)
            self._session.commit()
            return self.get_destruction_request(request_id)

        # Check again: the record may have changed since the request was made.
        record = repo.get_record_for_destruction(request.record_type, request.record_id)
        if record is None:
            raise NotFound(request.record_type, request.record_id)
        if record.under_retention:
            raise Conflict("under_retention", f"{request.record_type} {request.record_id} is still under retention.")

        repo.set_request_status(request_id, DestructionStatus.approved.value, principal.user_id)
        files = self._destroy(repo, request.record_type, record, principal.user_id)
        repo.set_request_status(request_id, DestructionStatus.done.value, principal.user_id)
        self._session.commit()  # rows deleted + destruction_log written in one transaction
        self._delete_files(files)
        return self.get_destruction_request(request_id)

    def _destroy(self, repo: RetentionRepository, record_type: str, record, approved_by: int) -> list[str]:
        """DM-004: delete the rows and log only IDs and hashes. Returns the stored files to delete once
        this is committed, so a rollback never leaves rows whose files are gone."""
        if record_type == "evidence":
            files = EvidenceStorageRepository(self._session).locations([record.record_id])
            repo.delete_evidence(record.record_id)
            repo.insert_log("evidence", record.record_id, record.file_sha256, approved_by, "file_and_row_deleted")
            return files
        # A diagnosis takes its evidence files with it (evidence_file.diagnosis_id is a FK).
        evidence = repo.list_diagnosis_evidence(record.record_id)
        files = EvidenceStorageRepository(self._session).locations([row.evidence_id for row in evidence])
        for row in evidence:
            repo.delete_evidence(row.evidence_id)
            repo.insert_log("evidence", row.evidence_id, row.sha256, approved_by, "file_and_row_deleted")
        repo.delete_diagnosis(record.record_id)
        repo.insert_log("diagnosis", record.record_id, record.file_sha256, approved_by, "row_deleted")
        return files

    def _delete_files(self, storage_uris: list[str]) -> None:
        """After the commit: a file that cannot be removed is reported, not raised (its rows are gone,
        and it stays encrypted); remove it by hand."""
        store = EvidenceStore.from_settings(self._settings)
        for storage_uri in storage_uris:
            try:
                store.delete(storage_uri)
            except OSError:
                log.exception("destruction: could not delete the stored file %s; remove it by hand", storage_uri)

    def list_destruction_logs(self, page: PageQuery) -> Page[DestructionLogRead]:
        repo = RetentionRepository(self._session)
        rows = repo.list_logs(page.limit, page.offset)
        return Page[DestructionLogRead](
            items=[DestructionLogRead(**row._mapping) for row in rows],
            total=repo.count_logs(),
            limit=page.limit,
            offset=page.offset,
        )

    # ------------------------------------------------------------ integrity (DM-010)
    def verify_integrity(self, evidence_id: int) -> IntegrityCheckRead:
        """DM-010: decrypt and re-hash the stored file; record integrity_status and last_verified_at."""
        row = EvidenceStorageRepository(self._session).get_active(evidence_id)
        if row is None:
            raise NotFound("evidence_file", evidence_id)
        try:
            status = check_file(EvidenceStore.from_settings(self._settings), row)
        except StoreNotConfigured as exc:
            raise ApiError(503, "storage_not_configured", str(exc)) from None
        EvidenceRepository(self._session).set_integrity(evidence_id, status.value)
        self._session.commit()
        return IntegrityCheckRead(
            evidence_id=evidence_id,
            expected_sha256=row.sha256,
            actual_sha256=row.sha256 if status == IntegrityStatus.ok else None,
            integrity_status=status,
            verified_at=datetime.now(UTC),
        )

    # ---------------------------------------------------------------- signatures (DM-005)
    def sign_diagnosis(self, diagnosis_id: int, body: SignatureCreate, ctx: AuditContext) -> SignatureRead:
        """Signing changes the record, so it is logged as an edit under the signer (RD-009)."""
        set_audit_context(self._session, ctx)
        principal = ctx.principal
        repo = SignatureRepository(self._session)
        row = repo.get_signature_state(diagnosis_id)
        if row is None:
            raise NotFound("Diagnosis", diagnosis_id)

        if principal.role == Role.doctor:
            if body.signature_type != "doctor":
                raise ApiError(403, "forbidden", "Doctors can only apply a doctor signature.")
            if principal.doctor_id != row.doctor_id:
                raise ApiError(403, "forbidden", "Only the diagnosing doctor can sign this record.")
        elif body.signature_type != "institutional":
            raise ApiError(403, "forbidden", "Administrators can only apply an institutional signature.")

        if row.signature_type == "doctor":
            raise Conflict("already_signed", f"Diagnosis {diagnosis_id} is already signed by the doctor.")
        if row.signature_type == "institutional" and body.signature_type == "institutional":
            raise Conflict("already_signed", f"Diagnosis {diagnosis_id} already has an institutional signature.")

        signed = repo.sign(diagnosis_id, body.signature_type, body.signature)
        if row.appointment_id is not None:
            # team update 2026-12-20: a signed diagnosis closes its appointment (status done), so the
            # doctor's and the patient's "Now serving" number moves on to the next appointment
            AppointmentRepository(self._session).mark_done(row.appointment_id)
        self._session.commit()
        return SignatureRead.model_validate(signed._mapping)

    def list_unsigned_diagnoses(self, query: UnsignedDiagnosisQuery, principal: Principal) -> list[UnsignedDiagnosis]:
        doctor_id = query.doctor_id
        if principal.role == Role.doctor:
            doctor_id = principal.doctor_id  # a doctor only sees their own records
        rows = SignatureRepository(self._session).list_unsigned(doctor_id, query.overdue_only)
        return [UnsignedDiagnosis.model_validate(r._mapping) for r in rows]


def check_file(store: EvidenceStore, row) -> IntegrityStatus:
    """Decrypt one stored file and compare its SHA-256. StoreNotConfigured: no key for its key id."""
    try:
        store.open_verified(row.storage_uri, row.sha256, row.encryption_key_id).close()
    except FileMissing:
        return IntegrityStatus.missing
    except IntegrityMismatch:
        return IntegrityStatus.mismatch
    return IntegrityStatus.ok
