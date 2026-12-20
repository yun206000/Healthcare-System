"""PostgreSQL repository for diagnosis signatures (DM-005).

Reads only the signature columns of `diagnosis`. Signing goes through the `sign_diagnosis`
function: the record hash covers clinical columns that the API's role may not read (RD-009).
"""

from sqlalchemy import Row, text

from app.repositories.postgres.base import PostgresRepository


class SignatureRepository(PostgresRepository):
    """Data access only: no business rules, no commits (the service owns the transaction)."""

    def get_signature_state(self, diagnosis_id: int) -> Row | None:
        sql = text(
            "SELECT diagnosis_id, doctor_id, appointment_id, signature_type "
            "FROM diagnosis "
            "WHERE diagnosis_id = :diagnosis_id "
            "FOR UPDATE"
        )
        return self.session.execute(sql, {"diagnosis_id": diagnosis_id}).first()

    def sign(self, diagnosis_id: int, signature_type: str, signature: str) -> Row:
        sql = text("SELECT * FROM sign_diagnosis(:diagnosis_id, :signature_type, :signature)")
        params = {"diagnosis_id": diagnosis_id, "signature_type": signature_type, "signature": signature}
        return self.session.execute(sql, params).one()

    def list_unsigned(self, doctor_id: int | None, overdue_only: bool) -> list[Row]:
        sql = text(
            "SELECT diagnosis_id, doctor_id, patient_id, created_at, signature_type, "
            "       EXTRACT(EPOCH FROM (now() - created_at)) / 3600 AS hours_unsigned, "
            "       created_at < now() - INTERVAL '24 hours' AS overdue "
            "FROM diagnosis "
            "WHERE (signature_type IS NULL OR signature_type = 'institutional') "
            "  AND (CAST(:doctor_id AS int) IS NULL OR doctor_id = :doctor_id) "
            "  AND (NOT :overdue_only OR created_at < now() - INTERVAL '24 hours') "
            "ORDER BY created_at"
        )
        params = {"doctor_id": doctor_id, "overdue_only": overdue_only}
        return list(self.session.execute(sql, params).all())