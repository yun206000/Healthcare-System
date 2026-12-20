"""PostgreSQL repository for `app_user`, `auth_session`, `auth_log`.

Requirements: SY-002, ADM-002

Passwords are stored only as Argon2 hashes. `auth_log` is append-only (the application role
has no UPDATE or DELETE on it). Times come from the database clock (SY-004).
"""

from datetime import datetime

from sqlalchemy import Row, text

from app.repositories.postgres.base import PostgresRepository

_USER_COLUMNS = "user_id, username, role, doctor_id, crew_member_id, patient_id, is_active, updated_at"


class UserRepository(PostgresRepository):
    """Data access only: no business rules, no commits (the service owns the transaction)."""

    # ---------------------------------------------------------------- accounts
    def get(self, user_id: int) -> Row | None:
        return self.session.execute(
            text(f"SELECT {_USER_COLUMNS} FROM app_user WHERE user_id = :user_id"), {"user_id": user_id}
        ).first()

    def get_for_login(self, username: str) -> Row | None:
        return self.session.execute(
            text(f"SELECT {_USER_COLUMNS}, password_hash FROM app_user WHERE username = :username"),
            {"username": username},
        ).first()

    def full_name(self, patient_id: int | None, doctor_id: int | None, crew_member_id: int | None) -> str | None:
        """The name on the patient, doctor or crew record the account is linked to (none for admin and custodian)."""
        return self.session.execute(
            text("""
                SELECT coalesce((SELECT full_name FROM patient WHERE patient_id = :patient_id),
                                (SELECT full_name FROM doctor WHERE doctor_id = :doctor_id),
                                (SELECT full_name FROM crew_member WHERE crew_member_id = :crew_member_id))
            """),
            {"patient_id": patient_id, "doctor_id": doctor_id, "crew_member_id": crew_member_id},
        ).scalar_one()

    def username_taken(self, username: str) -> bool:
        return self.session.execute(
            text("SELECT EXISTS (SELECT 1 FROM app_user WHERE username = :username)"), {"username": username}
        ).scalar_one()

    def linked_account(self, column: str, record_id: int) -> int | None:
        """The user already linked to this doctor / crew member / patient, if any."""
        if column not in ("doctor_id", "crew_member_id", "patient_id"):
            raise ValueError(column)
        return self.session.execute(
            text(f"SELECT user_id FROM app_user WHERE {column} = :record_id"), {"record_id": record_id}
        ).scalar_one_or_none()

    def record_exists(self, column: str, record_id: int) -> bool:
        table = {"doctor_id": "doctor", "crew_member_id": "crew_member", "patient_id": "patient"}[column]
        return self.session.execute(
            text(f"SELECT EXISTS (SELECT 1 FROM {table} WHERE {column} = :record_id)"), {"record_id": record_id}
        ).scalar_one()

    def create(
        self,
        *,
        username: str,
        password_hash: str,
        role: str,
        doctor_id: int | None,
        crew_member_id: int | None,
        patient_id: int | None,
    ) -> Row:
        return self.session.execute(
            text(
                "INSERT INTO app_user (username, password_hash, role, doctor_id, crew_member_id, patient_id)"
                " VALUES (:username, :password_hash, :role, :doctor_id, :crew_member_id, :patient_id)"
                f" RETURNING {_USER_COLUMNS}"
            ),
            {
                "username": username,
                "password_hash": password_hash,
                "role": role,
                "doctor_id": doctor_id,
                "crew_member_id": crew_member_id,
                "patient_id": patient_id,
            },
        ).one()

    def update(self, user_id: int, *, password_hash: str | None = None, is_active: bool | None = None) -> Row | None:
        return self.session.execute(
            text(
                "UPDATE app_user SET password_hash = coalesce(:password_hash, password_hash),"
                " is_active = coalesce(:is_active, is_active), updated_at = now()"
                f" WHERE user_id = :user_id RETURNING {_USER_COLUMNS}"
            ),
            {"user_id": user_id, "password_hash": password_hash, "is_active": is_active},
        ).first()

    def search(self, *, role: str | None, is_active: bool | None, limit: int, offset: int) -> tuple[list[Row], int]:
        where, params = _where({"role": role, "is_active": is_active})
        total = self.session.execute(text(f"SELECT count(*) FROM app_user{where}"), params).scalar_one()
        rows = self.session.execute(
            text(f"SELECT {_USER_COLUMNS} FROM app_user{where} ORDER BY user_id LIMIT :limit OFFSET :offset"),
            {**params, "limit": limit, "offset": offset},
        )
        return list(rows), total

    # ---------------------------------------------------------------- sessions (one per issued token)
    def open_session(self, session_id: str, user_id: int, expires_at: datetime, ip_address: str | None) -> None:
        self.session.execute(
            text(
                "INSERT INTO auth_session (session_id, user_id, expires_at, ip_address)"
                " VALUES (:session_id, :user_id, :expires_at, CAST(:ip_address AS inet))"
            ),
            {"session_id": session_id, "user_id": user_id, "expires_at": expires_at, "ip_address": ip_address},
        )

    def revoke_session(self, session_id: str) -> None:
        self.session.execute(
            text(
                "UPDATE auth_session SET revoked_at = now(), updated_at = now()"
                " WHERE session_id = :session_id AND revoked_at IS NULL"
            ),
            {"session_id": session_id},
        )

    def revoke_all_sessions(self, user_id: int) -> int:
        result = self.session.execute(
            text(
                "UPDATE auth_session SET revoked_at = now(), updated_at = now()"
                " WHERE user_id = :user_id AND revoked_at IS NULL AND expires_at > now()"
            ),
            {"user_id": user_id},
        )
        return result.rowcount

    def purge_expired_sessions(self) -> None:
        """Expired sessions can no longer be used; logins and logouts stay in auth_log."""
        self.session.execute(text("DELETE FROM auth_session WHERE expires_at < now() - interval '1 day'"))

    # ---------------------------------------------------------------- login log
    def log_auth_event(self, username: str, user_id: int | None, event: str, ip_address: str | None) -> None:
        self.session.execute(
            text(
                "INSERT INTO auth_log (username, user_id, event, ip_address)"
                " VALUES (:username, :user_id, :event, CAST(:ip_address AS inet))"
            ),
            {"username": username, "user_id": user_id, "event": event, "ip_address": ip_address},
        )

    def recent_failures(self, username: str, minutes: int) -> int:
        return self.session.execute(
            text(
                "SELECT count(*) FROM auth_log WHERE username = :username AND event = 'login_failed'"
                " AND at > now() - make_interval(mins => :minutes)"
            ),
            {"username": username, "minutes": minutes},
        ).scalar_one()

    def search_auth_log(
        self,
        *,
        username: str | None,
        event: str | None,
        at_from: datetime | None,
        at_before: datetime | None,
        limit: int,
        offset: int,
    ) -> tuple[list[Row], int]:
        where, params = _where(
            {"username": username, "event": event, "at_from": at_from, "at_before": at_before},
            {"at_from": "at >= :at_from", "at_before": "at < :at_before"},
        )
        total = self.session.execute(text(f"SELECT count(*) FROM auth_log{where}"), params).scalar_one()
        rows = self.session.execute(
            text(
                "SELECT auth_log_id, username, user_id, event, host(ip_address) AS ip_address, at"
                f" FROM auth_log{where} ORDER BY at DESC, auth_log_id DESC LIMIT :limit OFFSET :offset"
            ),
            {**params, "limit": limit, "offset": offset},
        )
        return list(rows), total


def _where(values: dict[str, object], clauses: dict[str, str] | None = None) -> tuple[str, dict[str, object]]:
    """WHERE clause and parameters for the filters that are set (default clause: `name = :name`)."""
    params = {name: value for name, value in values.items() if value is not None}
    conditions = [(clauses or {}).get(name, f"{name} = :{name}") for name in params]
    return (" WHERE " + " AND ".join(conditions) if conditions else ""), params
