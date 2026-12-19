"""PostgreSQL repository for `retention_rule`, `destruction_request`, `destruction_log`.

Requirements: DM-001, DM-002, DM-003, DM-004, DM-012

The `block_early_delete` trigger refuses deletes before `retention_until`, and when there is none
(DM-003): an evidence file follows its own date, set by the `evidence_retention` trigger.
Where the files are stored comes from evidence_storage_repository.py (RD-009).
"""

from datetime import date

from sqlalchemy import Row, text

from app.repositories.postgres.base import PostgresRepository


class RetentionRepository(PostgresRepository):
    """Data access only: no business rules, no commits (the service owns the transaction)."""

    def expiring_within(self, days: int, include_expired: bool = False) -> list[Row]:
        sql = text(
            "SELECT 'diagnosis' AS record_type, d.diagnosis_id AS record_id, d.patient_id, "
            "p.full_name AS patient_name, "
            "NULL AS file_type, d.retention_until, "
            "d.retention_until - current_date AS days_left, "
            "dr.request_id AS pending_destruction_request_id "
            "FROM diagnosis d "
            "JOIN patient p ON p.patient_id = d.patient_id "
            "LEFT JOIN destruction_request dr "
            "ON dr.diagnosis_id = d.diagnosis_id AND dr.status = 'pending' "
            "WHERE d.retention_until <= current_date + CAST(:days AS int) "
            "AND (CAST(:expired AS boolean) OR d.retention_until >= current_date) "
            "UNION ALL "
            "SELECT 'evidence', e.evidence_id, COALESCE(d.patient_id, a.patient_id), "
            "p.full_name, e.file_type, e.retention_until, e.retention_until - current_date, "
            "dr.request_id "
            "FROM evidence_file e "
            "LEFT JOIN diagnosis d ON d.diagnosis_id = e.diagnosis_id "
            "LEFT JOIN appointment a ON a.appointment_id = e.appointment_id "
            "JOIN patient p ON p.patient_id = COALESCE(d.patient_id, a.patient_id) "
            "LEFT JOIN destruction_request dr "
            "ON dr.evidence_id = e.evidence_id AND dr.status = 'pending' "
            "WHERE e.deleted_at IS NULL "
            "AND e.retention_until <= current_date + CAST(:days AS int) "
            "AND (CAST(:expired AS boolean) OR e.retention_until >= current_date) "
            "ORDER BY days_left"
        )
        return list(self.session.execute(sql, {"days": days, "expired": include_expired}).all())

    def list_rules(self) -> list[Row]:
        """ All retention rules, grouped by kind, oldest first (DM-012). """
        sql = text(
            """
            SELECT rule_id, record_kind, min_years, years_after_majority, basis, effective_from, updated_at
            FROM retention_rule
            ORDER BY record_kind, effective_from
            """
        )
        result = self.session.execute(sql)
        return list(result.all())

    def insert_rule(self, record_kind: str, min_years: int, years_after_majority: int, basis: str, effective_from: date) -> Row:
        """ Insert a new retention rule and return the created row (DM-012). """
        sql = text(
            """
            INSERT INTO retention_rule (record_kind, min_years, years_after_majority, basis, effective_from)
            VALUES(:record_kind, :min_years, :years_after_majority, :basis, :effective_from)
            RETURNING rule_id, record_kind, min_years, years_after_majority, basis, effective_from, updated_at
            """
        )
        result = self.session.execute(sql,{"record_kind": record_kind, "min_years": min_years, "years_after_majority": years_after_majority, "basis": basis, "effective_from": effective_from})
        return result.one()

    # ------------------------------------------------------------ destruction (DM-003, DM-004)
    _REQUEST_SELECT = (
        "SELECT r.request_id, "
        "CASE WHEN r.diagnosis_id IS NOT NULL THEN 'diagnosis' ELSE 'evidence' END AS record_type, "
        "COALESCE(r.diagnosis_id, r.evidence_id) AS record_id, "
        "r.requested_by, r.requested_at, r.status, r.decided_by, r.decided_at, "
        "(SELECT l.destruction_id FROM destruction_log l "
        "WHERE r.status = 'done' "
        "AND l.record_type = CASE WHEN r.diagnosis_id IS NOT NULL THEN 'diagnosis' ELSE 'evidence' END "
        "AND l.record_id = COALESCE(r.diagnosis_id, r.evidence_id) "
        "ORDER BY l.destruction_id DESC LIMIT 1) AS destruction_id "
        "FROM destruction_request r "
    )

    def get_record_for_destruction(self, record_type: str, record_id: int) -> Row | None:
        """The record's retention state; under_retention is TRUE if it (or one of its files) cannot be deleted yet."""
        if record_type == "diagnosis":
            sql = text(
                "SELECT d.diagnosis_id AS record_id, d.retention_until, d.record_hash AS file_sha256, "
                "(d.retention_until IS NULL OR d.retention_until > current_date "
                "OR EXISTS (SELECT 1 FROM evidence_file e WHERE e.diagnosis_id = d.diagnosis_id "
                "AND (e.retention_until IS NULL OR e.retention_until > current_date))) AS under_retention "
                "FROM diagnosis d "
                "WHERE d.diagnosis_id = :record_id"
            )
        else:
            sql = text(
                "SELECT e.evidence_id AS record_id, e.retention_until, e.sha256::text AS file_sha256, "
                "(e.retention_until IS NULL OR e.retention_until > current_date) AS under_retention "
                "FROM evidence_file e "
                "WHERE e.evidence_id = :record_id AND e.deleted_at IS NULL"
            )
        return self.session.execute(sql, {"record_id": record_id}).first()

    def has_open_request(self, record_type: str, record_id: int) -> bool:
        column = "diagnosis_id" if record_type == "diagnosis" else "evidence_id"
        sql = text(
            f"SELECT 1 FROM destruction_request "
            f"WHERE {column} = :record_id AND status IN ('pending', 'approved') "
            f"LIMIT 1"
        )
        return self.session.execute(sql, {"record_id": record_id}).first() is not None

    def insert_request(self, record_type: str, record_id: int, requested_by: int) -> int:
        column = "diagnosis_id" if record_type == "diagnosis" else "evidence_id"
        sql = text(
            f"INSERT INTO destruction_request ({column}, requested_by) "
            f"VALUES (:record_id, :requested_by) "
            f"RETURNING request_id"
        )
        params = {"record_id": record_id, "requested_by": requested_by}
        return self.session.execute(sql, params).scalar_one()

    def get_request(self, request_id: int, for_update: bool = False) -> Row | None:
        lock = " FOR UPDATE OF r" if for_update else ""
        sql = text(self._REQUEST_SELECT + "WHERE r.request_id = :request_id" + lock)
        return self.session.execute(sql, {"request_id": request_id}).first()

    def list_requests(self, status: str | None, limit: int, offset: int) -> list[Row]:
        sql = text(
            self._REQUEST_SELECT
            + "WHERE (CAST(:status AS text) IS NULL OR r.status = CAST(:status AS text)) "
            + "ORDER BY r.request_id DESC "
            + "LIMIT :limit OFFSET :offset"
        )
        params = {"status": status, "limit": limit, "offset": offset}
        return list(self.session.execute(sql, params).all())

    def count_requests(self, status: str | None) -> int:
        sql = text(
            "SELECT COUNT(*) FROM destruction_request "
            "WHERE (CAST(:status AS text) IS NULL OR status = CAST(:status AS text))"
        )
        return self.session.execute(sql, {"status": status}).scalar_one()

    def set_request_status(self, request_id: int, status: str, decided_by: int) -> None:
        sql = text(
            "UPDATE destruction_request "
            "SET status = :status, "
            "decided_by = COALESCE(decided_by, :decided_by), "
            "decided_at = COALESCE(decided_at, now()), "
            "updated_at = now() "
            "WHERE request_id = :request_id"
        )
        params = {"request_id": request_id, "status": status, "decided_by": decided_by}
        self.session.execute(sql, params)

    def list_diagnosis_evidence(self, diagnosis_id: int) -> list[Row]:
        """Every file of the diagnosis, soft-deleted ones included: destruction removes them all."""
        sql = text(
            "SELECT evidence_id, sha256::text AS sha256 FROM evidence_file "
            "WHERE diagnosis_id = :diagnosis_id ORDER BY evidence_id"
        )
        return list(self.session.execute(sql, {"diagnosis_id": diagnosis_id}).all())

    def delete_evidence(self, evidence_id: int) -> None:
        self.session.execute(text("DELETE FROM evidence_file WHERE evidence_id = :evidence_id"), {"evidence_id": evidence_id})

    def delete_diagnosis(self, diagnosis_id: int) -> None:
        sql = text("DELETE FROM diagnosis WHERE diagnosis_id = :diagnosis_id")
        self.session.execute(sql, {"diagnosis_id": diagnosis_id})

    def insert_log(self, record_type: str, record_id: int, file_sha256: str | None, approved_by: int, method: str) -> int:
        sql = text(
            "INSERT INTO destruction_log (record_type, record_id, file_sha256, approved_by, method) "
            "VALUES (:record_type, :record_id, :file_sha256, :approved_by, :method) "
            "RETURNING destruction_id"
        )
        params = {
            "record_type": record_type,
            "record_id": record_id,
            "file_sha256": file_sha256,
            "approved_by": approved_by,
            "method": method,
        }
        return self.session.execute(sql, params).scalar_one()

    def list_logs(self, limit: int, offset: int) -> list[Row]:
        sql = text(
            "SELECT destruction_id, record_type, record_id, file_sha256, destroyed_at, approved_by, method "
            "FROM destruction_log "
            "ORDER BY destruction_id DESC "
            "LIMIT :limit OFFSET :offset"
        )
        return list(self.session.execute(sql, {"limit": limit, "offset": offset}).all())

    def count_logs(self) -> int:
        return self.session.execute(text("SELECT COUNT(*) FROM destruction_log")).scalar_one()