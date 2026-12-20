"""Login, logout, the current user (SY-002) and the patient's own sign-up (PAT-001).

* Every attempt is written to `auth_log` (login, login_failed, logout) and committed, also when
  the attempt is refused. A sign-up signs the new patient in, so it is logged as their first login.
* Unknown username, wrong password and deactivated account give the same 401, and take about
  the same time, so the response does not reveal which accounts exist.
* After `login_max_failures` failed attempts for one username within `login_lockout_minutes`,
  further attempts are refused with 429 (and logged as failed) until the window has passed.
* Each token gets an `auth_session` row; logout revokes it (see app.core.security).
"""

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.db_errors import database_errors
from app.core.errors import ApiError, Conflict, NotFound
from app.core.security import (
    IssuedToken,
    Principal,
    burn_password_check,
    create_access_token,
    hash_password,
    password_needs_rehash,
    verify_password,
)
from app.repositories.postgres.privacy_repository import PrivacyRepository
from app.repositories.postgres.user_repository import UserRepository
from app.schemas.auth import CurrentUserRead, LoginRequest, TokenResponse
from app.schemas.enums import AuthEvent, Role
from app.schemas.patients import PatientSignUp
from app.services.patient_service import PatientService


def principal_for(user) -> Principal:  # noqa: ANN001 - a Row with the app_user columns
    return Principal(
        user_id=user.user_id,
        username=user.username,
        role=Role(user.role),
        patient_id=user.patient_id,
        doctor_id=user.doctor_id,
        crew_member_id=user.crew_member_id,
    )


def start_session(session: Session, principal: Principal, settings: Settings, ip_address: str | None) -> IssuedToken:
    """Sign a token and store its session. The caller commits."""
    issued = create_access_token(principal, settings)
    UserRepository(session).open_session(issued.token_id, principal.user_id, issued.expires_at, ip_address)
    return issued


class AuthService:
    def __init__(self, session: Session, settings: Settings) -> None:
        self._session = session
        self._settings = settings
        self._users = UserRepository(session)

    def login(self, body: LoginRequest, ip_address: str | None) -> TokenResponse:
        password = body.password.get_secret_value()
        window = self._settings.login_lockout_minutes
        if self._users.recent_failures(body.username, window) >= self._settings.login_max_failures:
            burn_password_check(password)
            self._fail(body.username, None, ip_address)
            raise ApiError(
                429,
                "too_many_attempts",
                f"Too many failed logins for this account. Try again in {window} minutes.",
                headers={"Retry-After": str(window * 60)},
            )

        user = self._users.get_for_login(body.username)
        if user is None:
            burn_password_check(password)
        if user is None or not verify_password(password, user.password_hash) or not user.is_active:
            self._fail(body.username, user.user_id if user else None, ip_address)
            raise ApiError(401, "invalid_credentials", "Wrong username or password, or the account is deactivated.")

        if password_needs_rehash(user.password_hash):
            self._users.update(user.user_id, password_hash=hash_password(password))
        self._users.purge_expired_sessions()
        principal = principal_for(user)
        issued = start_session(self._session, principal, self._settings, ip_address)
        self._users.log_auth_event(user.username, user.user_id, AuthEvent.login.value, ip_address)
        self._session.commit()
        return TokenResponse(access_token=issued.token, expires_at=issued.expires_at, user=self._read(principal))

    def sign_up(self, body: PatientSignUp, ip_address: str | None) -> TokenResponse:
        """A patient creates their own account (PAT-001) and is signed in.

        One transaction: the patient, the acknowledgement of the newest privacy notice (DM-008),
        the optional home location, the login (role patient) and its session.
        """
        if self._users.username_taken(body.username):
            raise Conflict("username_taken", f"The username {body.username!r} is already in use.")
        newest = PrivacyRepository(self._session).latest_version()
        if newest is None:
            raise Conflict("no_privacy_notice", "No privacy notice is published yet, so no data can be collected (DM-008).")
        if body.privacy_notice_version != newest:
            raise Conflict(
                "privacy_notice_outdated",
                f"Privacy notice version {newest} is the current one: show it and accept it before signing up.",
            )
        password_hash = hash_password(body.password.get_secret_value())
        with database_errors(self._session):
            patient_id = PatientService(self._session, self._settings).add_patient(
                body, body.privacy_notice_version, body.home_location
            )
            user = self._users.create(
                username=body.username,
                password_hash=password_hash,
                role=Role.patient.value,
                doctor_id=None,
                crew_member_id=None,
                patient_id=patient_id,
            )
            principal = principal_for(user)
            issued = start_session(self._session, principal, self._settings, ip_address)
            self._users.log_auth_event(user.username, user.user_id, AuthEvent.login.value, ip_address)
            self._session.commit()
        return TokenResponse(access_token=issued.token, expires_at=issued.expires_at, user=self._read(principal))

    def logout(self, principal: Principal, ip_address: str | None) -> None:
        if principal.token_id:
            self._users.revoke_session(principal.token_id)
        self._users.log_auth_event(principal.username, principal.user_id, AuthEvent.logout.value, ip_address)
        self._session.commit()

    def current_user(self, principal: Principal) -> CurrentUserRead:
        user = self._users.get(principal.user_id)
        if user is None:
            raise NotFound("User", principal.user_id)
        return self._read(principal_for(user))

    # ---------------------------------------------------------------- helpers
    def _fail(self, username: str, user_id: int | None, ip_address: str | None) -> None:
        self._session.rollback()  # nothing else from this request may be committed with the log row
        self._users.log_auth_event(username, user_id, AuthEvent.login_failed.value, ip_address)
        self._session.commit()

    def _read(self, principal: Principal) -> CurrentUserRead:
        return CurrentUserRead(
            user_id=principal.user_id,
            username=principal.username,
            role=principal.role,
            patient_id=principal.patient_id,
            doctor_id=principal.doctor_id,
            crew_member_id=principal.crew_member_id,
            full_name=self._users.full_name(principal.patient_id, principal.doctor_id, principal.crew_member_id),
        )
