"""The patient's own sign-up, the "Create an account" page (PAT-001, DM-008, SY-002).

Runs inside the backend container against the throwaway test database; see conftest.py.
"""

import uuid
from datetime import date, timedelta
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.security import verify_password

PASSWORD = "a long enough password"
HOME = {"location_type": "home", "address": "Sign-up road 1", "geometry": {"type": "Point", "coordinates": [120.99, 24.79]}}


def newest_notice(client: TestClient) -> int:
    notices = client.get("/api/privacy-notices")
    assert notices.status_code == 200
    return notices.json()[0]["notice_version"]


def form(client: TestClient, **changes: Any) -> dict[str, Any]:
    body = {
        "username": f"new-patient-{uuid.uuid4().hex[:8]}",
        "password": PASSWORD,
        "full_name": f"Sign-up {uuid.uuid4().hex[:8]}",
        "birth_date": "1990-05-01",
        "phone": "0912-345-678",
        "email": "new.patient@example.com",
        "privacy_notice_version": newest_notice(client),
        "home_location": HOME,
    }
    return body | changes


def sign_up(client: TestClient, body: dict[str, Any]):
    return client.post("/api/auth/sign-up", json=body)


def patients_named(db: Session, full_name: str) -> int:
    return db.execute(text("SELECT count(*) FROM patient WHERE full_name = :n"), {"n": full_name}).scalar_one()


def test_a_patient_signs_up_and_is_signed_in(client: TestClient, db: Session) -> None:
    body = form(client)
    response = sign_up(client, body)
    assert response.status_code == 201, response.text
    user = response.json()["user"]
    assert user["role"] == "patient" and user["username"] == body["username"]
    assert user["doctor_id"] is None and user["crew_member_id"] is None
    patient_id = user["patient_id"]

    headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
    assert user["full_name"] == body["full_name"]
    me = client.get("/api/auth/me", headers=headers).json()
    assert (me["patient_id"], me["full_name"]) == (patient_id, body["full_name"])
    patient = client.get(f"/api/patients/{patient_id}", headers=headers).json()
    assert (patient["full_name"], patient["birth_date"], patient["email"]) == (body["full_name"], "1990-05-01", body["email"])
    assert patient["has_national_id"] is False and patient["identity_verified_at"] is None  # RD-004 checks it later
    home = patient["primary_location"]
    assert home["label"] == "home" and home["location"]["geometry"]["coordinates"] == [120.99, 24.79]

    # DM-008: the notice the patient accepted, with the database time.
    acks = db.execute(text("SELECT notice_version FROM notice_ack WHERE patient_id = :p"), {"p": patient_id})
    assert acks.scalars().all() == [body["privacy_notice_version"]]
    # SY-002: an Argon2 hash, and the sign-up is the account's first login.
    stored = db.execute(text("SELECT password_hash FROM app_user WHERE user_id = :u"), {"u": user["user_id"]}).scalar_one()
    assert stored.startswith("$argon2") and verify_password(PASSWORD, stored)
    events = db.execute(text("SELECT event FROM auth_log WHERE user_id = :u"), {"u": user["user_id"]}).scalars().all()
    assert events == ["login"]
    login = client.post("/api/auth/login", json={"username": body["username"], "password": PASSWORD})
    assert login.status_code == 200 and login.json()["user"]["patient_id"] == patient_id


def test_the_home_location_is_optional(client: TestClient) -> None:
    body = form(client)
    del body["home_location"], body["phone"], body["email"]
    response = sign_up(client, body)
    assert response.status_code == 201, response.text
    headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
    patient = client.get(f"/api/patients/{response.json()['user']['patient_id']}", headers=headers).json()
    assert patient["primary_location"] is None


def test_sign_up_makes_patients_only(client: TestClient) -> None:
    for extra in ({"role": "admin"}, {"doctor_id": 1}, {"national_id": "A123456789"}, {"identity_verified_at": "2026-01-01T00:00:00Z"}):
        response = sign_up(client, form(client, **extra))
        assert response.status_code == 422, extra

    first = sign_up(client, form(client)).json()
    second = sign_up(client, form(client)).json()
    headers = {"Authorization": f"Bearer {first['access_token']}"}
    assert client.get("/api/patients", headers=headers).status_code == 403
    assert client.get(f"/api/patients/{second['user']['patient_id']}", headers=headers).status_code == 404


def test_sign_up_needs_the_newest_privacy_notice(client: TestClient, db: Session) -> None:
    older = newest_notice(client)
    newer = db.execute(text(
        "INSERT INTO privacy_notice (notice_version, body) SELECT max(notice_version) + 1, 'A newer notice' FROM privacy_notice"
        " RETURNING notice_version"
    )).scalar_one()
    db.commit()

    for version in (older, newer + 1):
        body = form(client, privacy_notice_version=version)
        response = sign_up(client, body)
        assert response.status_code == 409 and response.json()["code"] == "privacy_notice_outdated"
        assert str(newer) in response.json()["detail"]
        assert patients_named(db, body["full_name"]) == 0

    body = form(client)
    assert body["privacy_notice_version"] == newer
    assert sign_up(client, body).status_code == 201


def test_taken_usernames_and_invalid_forms_store_nothing(client: TestClient, db: Session) -> None:
    taken = form(client)
    assert sign_up(client, taken).status_code == 201
    again = form(client, username=taken["username"])
    response = sign_up(client, again)
    assert response.status_code == 409 and response.json()["code"] == "username_taken"
    assert patients_named(db, again["full_name"]) == 0

    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    outside = {"location_type": "home", "geometry": {"type": "Point", "coordinates": [121.5, 25.05]}}  # Taipei
    for changes, code in (
        ({"password": "short"}, None),
        ({"username": "ab"}, None),
        ({"birth_date": tomorrow}, None),
        ({"email": "not an email"}, None),
        ({"privacy_notice_version": 0}, None),
        ({"home_location": outside}, "outside_study_region"),
    ):
        body = form(client, **changes)
        response = sign_up(client, body)
        assert response.status_code == 422, changes
        if code:
            assert response.json()["code"] == code
        assert patients_named(db, body["full_name"]) == 0

    body = form(client)
    del body["privacy_notice_version"]
    assert sign_up(client, body).status_code == 422
