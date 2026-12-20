"""System requirements against PostgreSQL: login and roles (SY-002), the plan change log (SY-001),
time zones (SY-004). Runs inside the backend container; see conftest.py.
"""

import uuid
from dataclasses import dataclass, field

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.security import Principal, create_access_token, hash_password
from app.schemas.enums import PlanTrigger, Role
from app.services.plan_change_service import PlanChangeLog
from tests.support import bearer

PASSWORD = "correct horse battery staple"


@dataclass
class Accounts:
    tag: str
    ids: dict[str, int] = field(default_factory=dict)
    principals: dict[str, Principal] = field(default_factory=dict)

    def name(self, who: str) -> str:
        return f"{who}-{self.tag}"


@pytest.fixture
def accounts(db: Session) -> Accounts:
    """An admin, a patient (with a patient record) and a doctor without an account yet."""
    a = Accounts(uuid.uuid4().hex[:8])
    run = lambda sql, **params: db.execute(text(sql), params).scalar_one()  # noqa: E731
    a.ids["patient"] = run("INSERT INTO patient (full_name, birth_date) VALUES ('Login Patient', DATE '1970-01-01') RETURNING patient_id")
    location = run(
        "INSERT INTO location (location_type, geom) VALUES ('clinic', ST_SetSRID(ST_MakePoint(120.99, 24.79), 4326)) RETURNING location_id"
    )
    clinic = run("INSERT INTO clinic (name, location_id) VALUES ('Login clinic', :l) RETURNING clinic_id", l=location)
    run("INSERT INTO specialty (specialty_code, name) VALUES (:c, 'Login specialty') RETURNING specialty_code", c=f"L{a.tag}")
    a.ids["doctor"] = run(
        "INSERT INTO doctor (full_name, license_no, specialty_code, clinic_id) VALUES ('Dr Login', :lic, :s, :c) RETURNING doctor_id",
        lic=f"LOGIN-{a.tag}", s=f"L{a.tag}", c=clinic,
    )
    password_hash = hash_password(PASSWORD)
    for who, role, patient_id in (("admin", Role.admin, None), ("patient", Role.patient, a.ids["patient"])):
        user_id = run(
            "INSERT INTO app_user (username, password_hash, role, patient_id) VALUES (:u, :h, :r, :p) RETURNING user_id",
            u=a.name(who), h=password_hash, r=role.value, p=patient_id,
        )
        a.ids[f"{who}_user"] = user_id
        a.principals[who] = Principal(user_id=user_id, username=a.name(who), role=role, patient_id=patient_id)
    db.commit()
    return a


def login(client: TestClient, username: str, password: str = PASSWORD):
    return client.post("/api/auth/login", json={"username": username, "password": password})


def auth_events(db: Session, username: str) -> list[tuple]:
    rows = db.execute(
        text("SELECT event, user_id FROM auth_log WHERE username = :u ORDER BY auth_log_id"), {"u": username}
    )
    return [tuple(row) for row in rows]


# ---------------------------------------------------------------- SY-002 login and sessions
def test_login_issues_a_working_token_and_logs_it(client: TestClient, accounts: Accounts, db: Session) -> None:
    response = login(client, accounts.name("patient"))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["token_type"] == "bearer"
    assert body["user"] == {
        "user_id": accounts.ids["patient_user"],
        "username": accounts.name("patient"),
        "role": "patient",
        "patient_id": accounts.ids["patient"],
        "doctor_id": None,
        "crew_member_id": None,
        "full_name": "Login Patient",
    }
    me = client.get("/api/auth/me", headers={"Authorization": f"Bearer {body['access_token']}"})
    assert me.status_code == 200 and me.json() == body["user"]
    assert auth_events(db, accounts.name("patient")) == [("login", accounts.ids["patient_user"])]
    stored = db.execute(
        text("SELECT count(*) FROM auth_session WHERE user_id = :u AND revoked_at IS NULL"),
        {"u": accounts.ids["patient_user"]},
    ).scalar_one()
    assert stored == 1


def test_me_gives_the_name_of_the_linked_record(client: TestClient, accounts: Accounts, db: Session) -> None:
    """A crew member may not read crew records, so /api/auth/me carries the name for the top bar; admin has none."""
    crew = db.execute(text(
        "INSERT INTO crew_member (full_name, role) VALUES ('Crew Login', 'nurse') RETURNING crew_member_id")).scalar_one()
    db.execute(text("INSERT INTO app_user (username, password_hash, role, crew_member_id) VALUES (:u, :h, 'crew', :c)"),
               {"u": accounts.name("crew"), "h": hash_password(PASSWORD), "c": crew})
    db.commit()
    response = login(client, accounts.name("crew"))
    assert response.status_code == 200, response.text
    assert (response.json()["user"]["crew_member_id"], response.json()["user"]["full_name"]) == (crew, "Crew Login")
    headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
    me = client.get("/api/auth/me", headers=headers).json()
    assert (me["role"], me["crew_member_id"], me["full_name"]) == ("crew", crew, "Crew Login")
    assert client.get(f"/api/crew-members/{crew}", headers=headers).status_code == 403   # why the name comes from here

    admin = client.get("/api/auth/me", headers={"Authorization": f"Bearer {login(client, accounts.name('admin')).json()['access_token']}"})
    assert admin.status_code == 200 and admin.json()["full_name"] is None


def test_failed_logins_look_the_same_and_are_logged(client: TestClient, accounts: Accounts, db: Session) -> None:
    wrong_password = login(client, accounts.name("patient"), "not the password")
    unknown_user = login(client, accounts.name("nobody"))
    db.execute(text("UPDATE app_user SET is_active = false WHERE user_id = :u"), {"u": accounts.ids["patient_user"]})
    db.commit()
    deactivated = login(client, accounts.name("patient"))
    for response in (wrong_password, unknown_user, deactivated):
        assert response.status_code == 401
        assert response.json()["code"] == "invalid_credentials"
        assert response.json()["detail"] == wrong_password.json()["detail"]
    assert auth_events(db, accounts.name("patient")) == [("login_failed", accounts.ids["patient_user"])] * 2
    assert auth_events(db, accounts.name("nobody")) == [("login_failed", None)]


def test_repeated_failures_lock_the_account_for_a_while(client: TestClient, accounts: Accounts, settings: Settings, db: Session) -> None:
    for _ in range(settings.login_max_failures):
        assert login(client, accounts.name("patient"), "guess").status_code == 401
    locked = login(client, accounts.name("patient"))  # even the right password
    assert locked.status_code == 429
    assert locked.json()["code"] == "too_many_attempts"
    assert locked.headers["Retry-After"] == str(settings.login_lockout_minutes * 60)
    events = auth_events(db, accounts.name("patient"))
    assert events.count(("login_failed", None)) == 1  # the refused attempt is logged too
    assert len(events) == settings.login_max_failures + 1


def test_logout_ends_the_session_at_once(client: TestClient, accounts: Accounts, db: Session) -> None:
    token = login(client, accounts.name("patient")).json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    assert client.post("/api/auth/logout", headers=headers).status_code == 204
    after = client.get("/api/auth/me", headers=headers)
    assert after.status_code == 401
    assert after.headers["WWW-Authenticate"] == "Bearer"
    assert [event for event, _ in auth_events(db, accounts.name("patient"))] == ["login", "logout"]


def test_tokens_need_a_stored_session_and_a_valid_signature(client: TestClient, accounts: Accounts, settings: Settings) -> None:
    unsaved = create_access_token(accounts.principals["patient"], settings)  # signed, but no session row
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {unsaved.token}"}).status_code == 401
    expired = create_access_token(accounts.principals["patient"], settings.model_copy(update={"jwt_expire_minutes": -1}))
    response = client.get("/api/auth/me", headers={"Authorization": f"Bearer {expired.token}"})
    assert response.status_code == 401 and response.json()["detail"] == "Token expired."
    forged = create_access_token(
        accounts.principals["patient"], settings.model_copy(update={"jwt_secret": settings.jwt_secret.__class__("x" * 40)})
    )
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {forged.token}"}).status_code == 401
    assert client.get("/api/auth/me").status_code == 401


def test_roles_are_checked_on_every_endpoint(client: TestClient, accounts: Accounts, settings: Settings, db: Session) -> None:
    patient = bearer(db, accounts.principals["patient"], settings)
    for path in ("/api/users", "/api/auth-logs", "/api/plan-changes", "/api/access-logs"):
        response = client.get(path, headers=patient)
        assert response.status_code == 403, path
    assert client.get("/api/users").status_code == 401


# ---------------------------------------------------------------- SY-002 account management
def test_admin_creates_accounts_and_resets_passwords(client: TestClient, accounts: Accounts, settings: Settings, db: Session) -> None:
    admin = bearer(db, accounts.principals["admin"], settings)
    doctor_account = {
        "username": accounts.name("doctor"),
        "password": "a-new-doctor-password",
        "role": "doctor",
        "doctor_id": accounts.ids["doctor"],
    }
    created = client.post("/api/users", headers=admin, json=doctor_account)
    assert created.status_code == 201, created.text
    doctor_user = created.json()
    assert doctor_user["role"] == "doctor" and doctor_user["is_active"] is True
    hashed = db.execute(text("SELECT password_hash FROM app_user WHERE user_id = :u"), {"u": doctor_user["user_id"]}).scalar_one()
    assert hashed.startswith("$argon2id$")

    duplicate_name = client.post("/api/users", headers=admin, json=doctor_account)
    assert duplicate_name.status_code == 409 and duplicate_name.json()["code"] == "username_taken"
    second_account = client.post("/api/users", headers=admin, json={**doctor_account, "username": accounts.name("doctor2")})
    assert second_account.status_code == 409 and second_account.json()["code"] == "account_exists"
    missing_doctor = client.post(
        "/api/users", headers=admin, json={**doctor_account, "username": accounts.name("doctor3"), "doctor_id": 2_000_000_000}
    )
    assert missing_doctor.status_code == 404
    wrong_link = client.post("/api/users", headers=admin, json={**doctor_account, "role": "patient"})
    assert wrong_link.status_code == 422

    token = login(client, accounts.name("doctor"), "a-new-doctor-password").json()["access_token"]
    doctor = {"Authorization": f"Bearer {token}"}
    me = client.get("/api/auth/me", headers=doctor).json()
    assert (me["doctor_id"], me["full_name"]) == (accounts.ids["doctor"], "Dr Login")

    reset = client.patch(f"/api/users/{doctor_user['user_id']}", headers=admin, json={"password": "another-password-1"})
    assert reset.status_code == 200
    assert client.get("/api/auth/me", headers=doctor).status_code == 401  # the old session ended
    assert login(client, accounts.name("doctor"), "a-new-doctor-password").status_code == 401
    assert login(client, accounts.name("doctor"), "another-password-1").status_code == 200


def test_deactivation_ends_sessions_and_admins_cannot_lock_themselves_out(client: TestClient, accounts: Accounts, settings: Settings, db: Session) -> None:
    admin = bearer(db, accounts.principals["admin"], settings)
    patient = bearer(db, accounts.principals["patient"], settings)
    assert client.get("/api/auth/me", headers=patient).status_code == 200
    response = client.patch(f"/api/users/{accounts.ids['patient_user']}", headers=admin, json={"is_active": False})
    assert response.status_code == 200 and response.json()["is_active"] is False
    assert client.get("/api/auth/me", headers=patient).status_code == 401

    itself = client.patch(f"/api/users/{accounts.ids['admin_user']}", headers=admin, json={"is_active": False})
    assert itself.status_code == 409 and itself.json()["code"] == "cannot_deactivate_self"
    assert client.patch("/api/users/2000000000", headers=admin, json={"is_active": True}).status_code == 404

    listed = client.get("/api/users", headers=admin, params={"role": "patient", "is_active": False, "limit": 500}).json()
    assert accounts.ids["patient_user"] in [user["user_id"] for user in listed["items"]]
    assert all(user["role"] == "patient" and not user["is_active"] for user in listed["items"])


def test_admin_reads_the_login_log(client: TestClient, accounts: Accounts, settings: Settings) -> None:
    login(client, accounts.name("patient"), "wrong")
    login(client, accounts.name("patient"))
    token = login(client, accounts.name("admin")).json()["access_token"]
    response = client.get(
        "/api/auth-logs", headers={"Authorization": f"Bearer {token}"}, params={"username": accounts.name("patient")}
    )
    assert response.status_code == 200
    page = response.json()
    assert page["total"] == 2
    assert {item["event"] for item in page["items"]} == {"login", "login_failed"}
    assert all(item["username"] == accounts.name("patient") for item in page["items"])


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE auth_log SET event = 'login'",
        "DELETE FROM auth_log",
        "UPDATE plan_change_log SET trigger_ref = 'x'",
        "DELETE FROM plan_change_log",
    ],
)
def test_logs_are_append_only_for_the_api(db: Session, statement: str) -> None:
    with pytest.raises(DBAPIError) as error:
        db.execute(text(statement))
    assert error.value.orig.sqlstate == "42501"  # insufficient_privilege


# ---------------------------------------------------------------- SY-001 plan change log
def test_plan_changes_are_logged_and_listed(client: TestClient, accounts: Accounts, settings: Settings, db: Session) -> None:
    log = PlanChangeLog(db)
    automatic = log.record(
        PlanTrigger.traffic,
        "traffic_event:7",
        old_plan={"route_id": 1, "version": 1, "stops": [{"appointment_id": 3, "eta": "2026-12-04T10:00:00+08:00"}]},
        new_plan={"route_id": 2, "version": 2, "stops": [{"appointment_id": 3, "eta": "2026-12-04T10:12:00+08:00"}]},
        approved_by=None,
    )
    approved = log.record(
        PlanTrigger.car_unavailable, "patrol_car:2", old_plan=None, new_plan={"moved": [3]},
        approved_by=accounts.ids["admin_user"],
    )
    db.commit()

    admin = bearer(db, accounts.principals["admin"], settings)
    one = client.get(f"/api/plan-changes/{automatic}", headers=admin)
    assert one.status_code == 200
    assert one.json()["approved_by"] is None  # applied by the system
    assert one.json()["new_plan"]["stops"][0]["eta"] == "2026-12-04T10:12:00+08:00"
    assert one.json()["trigger_ref"] == "traffic_event:7"

    filtered = client.get("/api/plan-changes", headers=admin, params={"trigger_type": "car_unavailable", "limit": 500}).json()
    assert approved in [item["change_id"] for item in filtered["items"]]
    assert all(item["trigger_type"] == "car_unavailable" for item in filtered["items"])
    assert client.get("/api/plan-changes/9999999999", headers=admin).status_code == 404


# ---------------------------------------------------------------- SY-004 time
def test_all_timestamps_have_a_time_zone(db: Session, settings: Settings) -> None:
    naive = db.execute(
        text(
            "SELECT table_name || '.' || column_name FROM information_schema.columns"
            " WHERE table_schema = 'public' AND data_type = 'timestamp without time zone'"
        )
    ).scalars().all()
    assert naive == []
    assert db.execute(text("SELECT current_setting('TimeZone')")).scalar_one() == settings.app_timezone


def test_the_api_rejects_timestamps_without_an_offset(client: TestClient, accounts: Accounts, settings: Settings, db: Session) -> None:
    admin = bearer(db, accounts.principals["admin"], settings)
    naive = client.get("/api/plan-changes", headers=admin, params={"changed_from": "2026-12-01T08:00:00"})
    assert naive.status_code == 422
    aware = client.get("/api/plan-changes", headers=admin, params={"changed_from": "2026-12-01T08:00:00+08:00"})
    assert aware.status_code == 200
