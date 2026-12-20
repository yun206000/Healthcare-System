"""Auth controller (SY-002) and the patient's own sign-up (PAT-001)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy.orm import Session

from app.api.deps import allow
from app.core.audit import client_ip
from app.core.config import Settings, get_settings
from app.core.database import get_db_session
from app.core.errors import problem_responses
from app.core.security import Principal, get_current_principal
from app.schemas.auth import CurrentUserRead, LoginRequest, TokenResponse
from app.schemas.patients import PatientSignUp
from app.services.auth_service import AuthService

router = APIRouter(prefix="/auth", tags=["Auth"], responses=problem_responses(422))


def get_auth_service(
    session: Annotated[Session, Depends(get_db_session)], settings: Annotated[Settings, Depends(get_settings)]
) -> AuthService:
    return AuthService(session, settings)


Service = Annotated[AuthService, Depends(get_auth_service)]
CurrentPrincipal = Annotated[Principal, Depends(get_current_principal)]


@router.post("/login", responses=problem_responses(401, 429))
def login(body: LoginRequest, request: Request, service: Service) -> TokenResponse:
    """Exchange username and password for a bearer token. (SY-002)

    Verifies the Argon2 hash in `app_user` and refuses deactivated accounts. Every attempt is
    written to `auth_log`. After repeated failures for one username, attempts are refused with
    429 for a while (`LOGIN_MAX_FAILURES` within `LOGIN_LOCKOUT_MINUTES`). The token is valid until
    `expires_at` or logout, whichever comes first.
    """
    return service.login(body, client_ip(request))


@router.post("/sign-up", status_code=status.HTTP_201_CREATED, responses=problem_responses(409))
def sign_up(body: PatientSignUp, request: Request, service: Service) -> TokenResponse:
    """Create a patient account from the "Create an account" page. (PAT-001, DM-008, SD-001, SY-002)

    Anyone can create a patient account. Accounts for the other roles are still created by
    an administrator (`POST /api/users`). In one transaction this stores the patient, the
    acknowledgement of the privacy notice, the optional home location (geocoded when only the
    address is given) and the login (role `patient`, Argon2 hash).

    * `privacy_notice_version` must be the newest notice (the first one from
      `GET /api/privacy-notices`); show it, with an "I have read" checkbox, before the form (DM-008).
      If a newer one was published meanwhile, the answer is 409 `privacy_notice_outdated`.
    * A username already in use gives 409 `username_taken`.
    * There is no national ID field, and the identity is not verified yet: the doctor checks it at
      the first visit or video call (RD-004).

    The answer is the same as a login: the patient is signed in, and the login is written to
    `auth_log`.
    """
    return service.sign_up(body, client_ip(request))


@router.post(
    "/logout", status_code=status.HTTP_204_NO_CONTENT, dependencies=[allow()], responses=problem_responses(401)
)
def logout(request: Request, principal: CurrentPrincipal, service: Service) -> None:
    """End the session: the token stops working immediately, and the logout is logged. (SY-002)"""
    service.logout(principal, client_ip(request))


@router.get("/me", dependencies=[allow()], responses=problem_responses(401))
def get_me(principal: CurrentPrincipal, service: Service) -> CurrentUserRead:
    """Return the authenticated user and the patient/doctor/crew record it is linked to. (SY-002)

    `full_name` is the name on that record, for the top bar; it is null for admin and custodian
    accounts, which have none. A crew member cannot read crew records, so this is where the app
    gets their name. The login and sign-up answers carry the same `user`.
    """
    return service.current_user(principal)
