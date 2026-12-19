"""Records management end to end against PostgreSQL (DM-001 ... DM-012).

Every request runs as the API's restricted role (RD-009), like the other database tests. The tests
set up their data as the database owner (TEST_OWNER_POSTGRES_URI), because some of it, such as a
retention date that has already passed, is something the role may not write. Each test is one
transaction that is rolled back, except the backup test: pg_dump sees only committed data, so it
commits and cleans up after itself.
"""

import hashlib
import os
import subprocess
import sys
import tarfile
import uuid
from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.api.routes import records
from app.core.config import Settings, get_settings
from app.core.database import create_db_engine, get_db_session, install_audit_context
from app.main import create_app
from app.repositories.postgres.evidence_storage_repository import (
    EvidenceStorageRepository,
)
from app.services.backup_service import BACKUP_LOCK, run_backup
from tests import test_remote_diagnosis
from tests.test_remote_diagnosis import (
    PNG,
    World,
    create_diagnosis,
    give_consent,
    log_rows,
    upload,
)

OWNER_URI = os.environ.get("TEST_OWNER_POSTGRES_URI", "")
APP_ROLE = make_url(os.environ.get("TEST_POSTGRES_URI") or "postgresql://healthcare_app@x/y").username
BACKEND = Path(__file__).resolve().parents[1]
SIGNATURE = "c2lnbmVkIGJ5IHRoZSB0ZXN0IGRvY3Rvcg=="

world = test_remote_diagnosis.world  # the same synthetic hospital, built on this module's `db`


@pytest.fixture(scope="module")
def owner_engine(engine: Engine) -> Iterator[Engine]:
    if not OWNER_URI:
        pytest.skip("no TEST_OWNER_POSTGRES_URI (docker compose --profile test run --rm tests sets it)")
    owner = create_db_engine(get_settings().model_copy(update={"postgres_uri": SecretStr(OWNER_URI)}))
    yield owner
    owner.dispose()


@pytest.fixture
def db(owner_engine: Engine) -> Iterator[Session]:
    """conftest's `db`, connected as the owner; `client` and `world` use it."""
    connection = owner_engine.connect()
    outer = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False)
    install_audit_context(session)
    yield session
    session.close()
    outer.rollback()
    connection.close()


@pytest.fixture
def client(db: Session, settings: Settings) -> Iterator[TestClient]:
    """conftest's `client`, but each request runs as the API's role: SET ROLE at the start of every
    transaction the request begins (a rollback undoes a SET ROLE), RESET ROLE at its end."""
    app = create_app(settings)
    set_role = text(f'SET ROLE "{APP_ROLE}"')

    def as_app_role(session: Session, transaction, connection) -> None:
        connection.execute(set_role)

    def request_session() -> Iterator[Session]:
        event.listen(db, "after_begin", as_app_role)
        db.execute(set_role)
        assert db.execute(text("SELECT current_user")).scalar_one() == APP_ROLE
        try:
            yield db
        finally:
            db.rollback()  # like the end of a real request: uncommitted work is dropped
            event.remove(db, "after_begin", as_app_role)
            db.execute(text("RESET ROLE"))
            db.commit()

    app.dependency_overrides[get_db_session] = request_session
    app.dependency_overrides[get_settings] = lambda: settings
    with TestClient(app) as test_client:
        yield test_client


def old_diagnosis(db: Session, w: World, years: int, days: int = 0) -> int:
    """A hospital diagnosis made `years` years and `days` days ago: the trigger sets its retention from that."""
    diagnosed = date.today() - timedelta(days=days)
    diagnosed = diagnosed.replace(year=diagnosed.year - years)
    diagnosis_id = db.execute(
        text(
            "INSERT INTO diagnosis (patient_id, doctor_id, modality, diagnosed_at, disease_name, identity_check_method)"
            " VALUES (:p, :d, 'Hospital', CAST(:at AS date) + time '10:00', 'Old record', 'NHI card checked in person')"
            " RETURNING diagnosis_id"
        ),
        {"p": w.ids["patient1"], "d": w.ids["doctor1"], "at": diagnosed},
    ).scalar_one()
    db.commit()
    return diagnosis_id


def hospital_diagnosis(client: TestClient, w: World) -> int:
    return create_diagnosis(client, w, "hospital_appointment", identity_check_method="NHI card checked in person")[
        "diagnosis_id"
    ]


# ---------------------------------------------------------------- DM-012, DM-006, DM-008
def test_retention_rules_are_versioned_not_edited(client: TestClient, world: World) -> None:
    rules = client.get("/api/retention-rules", headers=world.auth("custodian"))
    assert rules.status_code == 200
    assert {"diagnosis", "image", "video"} <= {rule["record_kind"] for rule in rules.json()}

    rule = {"record_kind": "image", "min_years": 10, "basis": "Test basis for a new rule", "effective_from": "2031-01-01"}
    created = client.post("/api/retention-rules", headers=world.auth("custodian"), json=rule)
    assert created.status_code == 201, created.text
    assert created.json()["min_years"] == 10 and created.json()["years_after_majority"] == 7
    again = client.post("/api/retention-rules", headers=world.auth("custodian"), json=rule)
    assert again.status_code == 409 and again.json()["code"] == "retention_rule_exists"
    assert client.post("/api/retention-rules", headers=world.auth("admin"), json=rule).status_code == 403


def test_processing_purposes_and_privacy_notices(client: TestClient, world: World) -> None:
    purposes = client.get("/api/processing-purposes", headers=world.auth("patient1"))
    assert purposes.status_code == 200
    assert "telemedicine" in {purpose["purpose_code"] for purpose in purposes.json()}
    purpose = {"purpose_code": f"test_{uuid.uuid4().hex[:8]}", "description": "A test purpose", "lawful_basis": "PDPA Art. 6"}
    assert client.post("/api/processing-purposes", headers=world.auth("admin"), json=purpose).status_code == 201
    repeated = client.post("/api/processing-purposes", headers=world.auth("custodian"), json=purpose)
    assert repeated.status_code == 409 and repeated.json()["code"] == "processing_purpose_exists"
    assert client.post("/api/processing-purposes", headers=world.auth("doctor1"), json=purpose).status_code == 403

    body = {"body": "Purpose, data categories, use, retention and rights: a test notice."}
    published = client.post("/api/privacy-notices", headers=world.auth("admin"), json=body)
    assert published.status_code == 201, published.text
    version = published.json()["notice_version"]
    assert version in [notice["notice_version"] for notice in client.get("/api/privacy-notices").json()]
    assert client.get(f"/api/privacy-notices/{version}").json()["body"] == body["body"]
    assert client.get("/api/privacy-notices/999999").status_code == 404

    url = f"/api/patients/{world.ids['patient1']}/notice-acknowledgements"
    acknowledged = client.post(url, headers=world.auth("patient1"), json={"notice_version": version})
    assert acknowledged.status_code == 201, acknowledged.text
    assert acknowledged.json()["patient_id"] == world.ids["patient1"]
    twice = client.post(url, headers=world.auth("patient1"), json={"notice_version": version})
    assert twice.status_code == 409 and twice.json()["code"] == "notice_already_acknowledged"
    assert client.post(url, headers=world.auth("patient2"), json={"notice_version": version}).status_code == 403
    assert client.post(url, headers=world.auth("patient1"), json={"notice_version": 999999}).status_code == 404


# ---------------------------------------------------------------- DM-005
def test_signatures_and_the_unsigned_list(client: TestClient, world: World, db: Session) -> None:
    diagnosis_id = hospital_diagnosis(client, world)
    url = f"/api/diagnoses/{diagnosis_id}/signatures"

    def unsigned(user: str, **params) -> dict[int, dict]:
        response = client.get("/api/unsigned-diagnoses", headers=world.auth(user), params=params)
        assert response.status_code == 200, response.text
        return {row["diagnosis_id"]: row for row in response.json()}

    mine = unsigned("doctor1")
    assert diagnosis_id in mine and not mine[diagnosis_id]["overdue"] and mine[diagnosis_id]["signature_type"] is None
    assert diagnosis_id not in unsigned("doctor2")  # a doctor sees only their own records

    institutional = client.post(url, headers=world.auth("admin"), json={"signature_type": "institutional", "signature": SIGNATURE})
    assert institutional.status_code == 201, institutional.text
    record_hash = institutional.json()["record_hash"]
    assert len(record_hash) == 64 and institutional.json()["signature_type"] == "institutional"
    repeated = client.post(url, headers=world.auth("admin"), json={"signature_type": "institutional", "signature": SIGNATURE})
    assert repeated.status_code == 409 and repeated.json()["code"] == "already_signed"
    assert unsigned("admin")[diagnosis_id]["signature_type"] == "institutional"  # still waits for the doctor

    for user, kind in (("doctor2", "doctor"), ("doctor1", "institutional"), ("admin", "doctor")):
        response = client.post(url, headers=world.auth(user), json={"signature_type": kind, "signature": SIGNATURE})
        assert response.status_code == 403, (user, kind)
    signed = client.post(url, headers=world.auth("doctor1"), json={"signature_type": "doctor", "signature": SIGNATURE})
    assert signed.status_code == 201, signed.text
    assert signed.json()["signature_type"] == "doctor" and signed.json()["record_hash"] == record_hash
    again = client.post(url, headers=world.auth("doctor1"), json={"signature_type": "doctor", "signature": SIGNATURE})
    assert again.status_code == 409 and again.json()["code"] == "already_signed"
    assert diagnosis_id not in unsigned("doctor1")

    edit = client.patch(f"/api/diagnoses/{diagnosis_id}", headers=world.auth("doctor1"), json={"summary": "changed"})
    assert edit.status_code == 409 and edit.json()["code"] == "record_signed"
    editors = {row[0] for row in log_rows(db, diagnosis_id=diagnosis_id, action="edit")}
    assert {world.users["admin"].user_id, world.users["doctor1"].user_id} <= editors  # RD-009: signing is logged

    late = old_diagnosis(db, world, years=0, days=2)
    assert late in unsigned("admin") and late not in unsigned("admin", overdue_only="true")  # written just now
    db.execute(text("UPDATE diagnosis SET created_at = now() - interval '30 hours' WHERE diagnosis_id = :id"), {"id": late})
    db.commit()
    overdue = unsigned("admin", overdue_only="true")
    assert overdue[late]["overdue"] and overdue[late]["hours_unsigned"] >= 30  # unsigned for over 24 hours


# ---------------------------------------------------------------- DM-002, DM-003, DM-004
def test_expiring_records_and_destruction(client: TestClient, world: World, db: Session, settings: Settings) -> None:
    expiring = old_diagnosis(db, world, years=7, days=-10)  # retention ends in 10 days
    expired = old_diagnosis(db, world, years=8)
    listed = client.get("/api/expiring-records", headers=world.auth("custodian"), params={"within_days": 30})
    assert listed.status_code == 200, listed.text
    rows = {(row["record_type"], row["record_id"]): row for row in listed.json()}
    assert rows[("diagnosis", expiring)]["days_left"] == 10 and rows[("diagnosis", expiring)]["patient_name"] == "Patient One"
    assert rows[("diagnosis", expired)]["days_left"] < 0  # already past: listed so the custodian can remove it
    strict = client.get("/api/expiring-records", headers=world.auth("custodian"),
                        params={"within_days": 30, "include_expired": "false"})
    strict_ids = {(row["record_type"], row["record_id"]) for row in strict.json()}
    assert ("diagnosis", expiring) in strict_ids and ("diagnosis", expired) not in strict_ids  # DM-002 as written
    evidence_only = client.get("/api/expiring-records", headers=world.auth("custodian"), params={"record_type": "evidence"})
    assert all(row["record_type"] == "evidence" for row in evidence_only.json())

    def request(record_type: str, record_id: int, user: str = "custodian"):
        return client.post(
            "/api/destruction-requests", headers=world.auth(user), json={"record_type": record_type, "record_id": record_id}
        )

    assert request("diagnosis", expiring).json()["code"] == "under_retention"
    assert request("diagnosis", expired, "doctor1").status_code == 403
    give_consent(client, world, "recording", appointment=None)
    evidence = upload(client, world, f"/api/diagnoses/{expired}/evidence-files", "doctor1")
    assert evidence.status_code == 201, evidence.text
    evidence_id, sha256 = evidence.json()["evidence_id"], evidence.json()["sha256"]
    blocked = request("diagnosis", expired)
    assert blocked.status_code == 409 and blocked.json()["code"] == "under_retention"  # its file is kept 7 more years

    db.execute(text("UPDATE evidence_file SET retention_until = current_date - 1 WHERE evidence_id = :id"), {"id": evidence_id})
    db.commit()
    created = request("diagnosis", expired)
    assert created.status_code == 201, created.text
    request_id = created.json()["request_id"]
    assert created.json()["status"] == "pending" and created.json()["requested_by"] == world.users["custodian"].user_id
    assert request("diagnosis", expired).json()["code"] == "destruction_request_exists"
    pending = client.get("/api/destruction-requests", headers=world.auth("custodian"), params={"status": "pending"})
    assert request_id in [item["request_id"] for item in pending.json()["items"]]

    stored = list(settings.evidence_dir.rglob("*.enc"))
    assert len(stored) == 1
    approved = client.patch(f"/api/destruction-requests/{request_id}", headers=world.auth("custodian"), json={"status": "approved"})
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "done" and approved.json()["destruction_id"] is not None
    assert not stored[0].exists()  # the file goes after the rows are committed
    remaining = db.execute(
        text("SELECT (SELECT count(*) FROM diagnosis WHERE diagnosis_id = :d) + (SELECT count(*) FROM evidence_file WHERE evidence_id = :e)"),
        {"d": expired, "e": evidence_id},
    )
    assert remaining.scalar_one() == 0

    logs = client.get("/api/destruction-logs", headers=world.auth("custodian")).json()["items"]
    logged = {(row["record_type"], row["record_id"]): row for row in logs}
    assert logged[("evidence", evidence_id)]["file_sha256"] == sha256
    assert logged[("evidence", evidence_id)]["method"] == "file_and_row_deleted"
    assert logged[("diagnosis", expired)]["method"] == "row_deleted"
    assert logged[("diagnosis", expired)]["approved_by"] == world.users["custodian"].user_id
    deleted_by = {(row[1], row[2]) for row in log_rows(db, action="delete", user_id=world.users["custodian"].user_id)}
    assert {(expired, evidence_id), (expired, None)} <= deleted_by  # RD-009: the deletions are logged

    decided = client.patch(f"/api/destruction-requests/{request_id}", headers=world.auth("custodian"), json={"status": "approved"})
    assert decided.status_code == 409 and decided.json()["code"] == "already_decided"

    other = old_diagnosis(db, world, years=9)
    rejected_id = request("diagnosis", other).json()["request_id"]
    rejected = client.patch(f"/api/destruction-requests/{rejected_id}", headers=world.auth("custodian"), json={"status": "rejected"})
    assert rejected.json()["status"] == "rejected"
    kept = db.execute(text("SELECT count(*) FROM diagnosis WHERE diagnosis_id = :d"), {"d": other}).scalar_one()
    assert kept == 1


def test_failed_destruction_keeps_the_files(
    client: TestClient, world: World, db: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rows and files go together: if the transaction fails, no file has been deleted yet."""
    expired = old_diagnosis(db, world, years=8)
    give_consent(client, world, "recording", appointment=None)
    evidence_id = upload(client, world, f"/api/diagnoses/{expired}/evidence-files", "doctor1").json()["evidence_id"]
    db.execute(text("UPDATE evidence_file SET retention_until = current_date - 1 WHERE evidence_id = :id"), {"id": evidence_id})
    db.commit()
    request_id = client.post(
        "/api/destruction-requests", headers=world.auth("custodian"), json={"record_type": "diagnosis", "record_id": expired}
    ).json()["request_id"]

    def broken_delete(self, diagnosis_id: int) -> None:
        raise RuntimeError("the database failed halfway")

    monkeypatch.setattr("app.repositories.postgres.retention_repository.RetentionRepository.delete_diagnosis", broken_delete)
    with pytest.raises(RuntimeError):
        client.patch(f"/api/destruction-requests/{request_id}", headers=world.auth("custodian"), json={"status": "approved"})
    assert len(list(settings.evidence_dir.rglob("*.enc"))) == 1
    assert db.execute(text("SELECT count(*) FROM evidence_file WHERE evidence_id = :e"), {"e": evidence_id}).scalar_one() == 1


# ---------------------------------------------------------------- DM-010
def test_integrity_check_finds_changed_and_missing_files(client: TestClient, world: World, db: Session, settings: Settings) -> None:
    diagnosis_id = hospital_diagnosis(client, world)
    give_consent(client, world, "recording", "hospital_appointment")
    evidence = upload(client, world, f"/api/diagnoses/{diagnosis_id}/evidence-files", "doctor1").json()
    url = f"/api/evidence-files/{evidence['evidence_id']}/integrity-checks"
    assert evidence["evidence_id"] in EvidenceStorageRepository(db).list_active_ids()  # what the nightly job checks

    ok = client.post(url, headers=world.auth("custodian"))
    assert ok.status_code == 200, ok.text
    assert ok.json()["integrity_status"] == "ok" and ok.json()["actual_sha256"] == hashlib.sha256(PNG).hexdigest()

    [stored] = settings.evidence_dir.rglob("*.enc")
    raw = bytearray(stored.read_bytes())
    raw[-1] ^= 0x01
    stored.write_bytes(bytes(raw))
    changed = client.post(url, headers=world.auth("doctor1")).json()
    assert changed["integrity_status"] == "mismatch" and changed["actual_sha256"] is None
    metadata = client.get(f"/api/evidence-files/{evidence['evidence_id']}", headers=world.auth("custodian")).json()
    assert metadata["integrity_status"] == "mismatch"

    stored.unlink()
    assert client.post(url, headers=world.auth("admin")).json()["integrity_status"] == "missing"
    assert client.post("/api/evidence-files/999999/integrity-checks", headers=world.auth("custodian")).status_code == 404
    assert client.post(url, headers=world.auth("patient1")).status_code == 403


# ---------------------------------------------------------------- DM-009
def test_backup_requests_run_after_the_answer(
    client: TestClient, world: World, owner_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[tuple] = []
    monkeypatch.setattr(records, "run_backup", lambda engine, settings: started.append((engine, settings)))

    accepted = client.post("/api/backups", headers=world.auth("admin"))
    assert accepted.status_code == 202, accepted.text
    assert accepted.json()["status"] == "running" and len(started) == 1  # TestClient runs background tasks at once
    assert client.post("/api/backups", headers=world.auth("custodian")).status_code == 403

    with owner_engine.connect() as other:
        other.execute(text("SELECT pg_advisory_lock(:key)"), {"key": BACKUP_LOCK})
        try:
            busy = client.post("/api/backups", headers=world.auth("admin"))
            assert busy.status_code == 409 and busy.json()["code"] == "backup_running"
        finally:
            other.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": BACKUP_LOCK})
    assert len(started) == 1

    listed = client.get("/api/backups", headers=world.auth("custodian"))
    assert listed.status_code == 200 and "items" in listed.json()


def test_backup_and_restore(engine: Engine, owner_engine: Engine, settings: Settings, tmp_path: Path) -> None:
    """DM-009 end to end: pg_dump + evidence into one .tar, an append-only backup_log row, then
    scripts/restore_backup.py into a fresh database with the files copied back."""
    tag = uuid.uuid4().hex[:8]
    restore_db = f"restore_test_{tag}"
    evidence_file = tmp_path / "evidence" / "ab" / f"ab{tag}.enc"
    evidence_file.parent.mkdir(parents=True)
    evidence_file.write_bytes(os.urandom(4096))
    backup_settings = settings.model_copy(
        update={
            "backup_dir": tmp_path / "backups",
            "evidence_dir": tmp_path / "evidence",
            "backup_postgres_uri": SecretStr(OWNER_URI),
        }
    )
    marker = f"backup_marker_{tag}"
    with owner_engine.begin() as connection:  # committed, so that pg_dump sees it
        connection.execute(
            text("INSERT INTO processing_purpose (purpose_code, description, lawful_basis) VALUES (:c, 'Backup test', 'Test')"),
            {"c": marker},
        )
    backup_ids: list[int] = []
    try:
        result = run_backup(engine, backup_settings)  # the API's role writes backup_log; pg_dump runs as the owner
        assert result is not None and result.status == "ok", result
        backup_ids.append(result.backup_id)
        archive = Path(result.target_uri.removeprefix("file://"))
        assert archive.parent == tmp_path / "backups"
        assert result.size_bytes == archive.stat().st_size
        assert result.checksum == hashlib.sha256(archive.read_bytes()).hexdigest()
        assert result.started_at <= result.finished_at
        with tarfile.open(archive) as tar:
            assert {"database.dump", f"evidence/ab/ab{tag}.enc"} <= set(tar.getnames())

        with owner_engine.connect() as other:  # one backup at a time
            other.execute(text("SELECT pg_advisory_lock(:key)"), {"key": BACKUP_LOCK})
            try:
                assert run_backup(engine, backup_settings) is None
            finally:
                other.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": BACKUP_LOCK})

        wrong = make_url(OWNER_URI).set(password="wrong-password").render_as_string(hide_password=False)
        failed = run_backup(engine, backup_settings.model_copy(update={"backup_postgres_uri": SecretStr(wrong)}))
        assert failed is not None and failed.status == "failed" and failed.size_bytes is None
        backup_ids.append(failed.backup_id)
        assert sorted(p.name for p in (tmp_path / "backups").iterdir()) == [archive.name]  # nothing half-written kept

        target = make_url(OWNER_URI).set(database=restore_db).render_as_string(hide_password=False)
        restored_dir = tmp_path / "restored"

        def restore(*args: str) -> subprocess.CompletedProcess:
            return subprocess.run(
                [sys.executable, "scripts/restore_backup.py", "--archive", str(archive), "--evidence-dir", str(restored_dir), *args],
                cwd=BACKEND, capture_output=True, text=True, timeout=600,
            )

        live = restore("--target-uri", OWNER_URI, "--checksum", result.checksum)
        assert live.returncode != 0 and "Refusing" in live.stderr
        tampered = restore("--target-uri", target, "--checksum", "0" * 64)
        assert tampered.returncode != 0 and "Checksum mismatch" in tampered.stderr

        restored = restore("--target-uri", target, "--checksum", result.checksum)
        assert restored.returncode == 0, restored.stdout + restored.stderr
        assert (restored_dir / "ab" / f"ab{tag}.enc").read_bytes() == evidence_file.read_bytes()
        copy = create_engine(make_url(target).set(drivername="postgresql+psycopg"))
        try:
            with copy.connect() as connection:
                found = connection.execute(text("SELECT description FROM processing_purpose WHERE purpose_code = :c"), {"c": marker})
                assert found.scalar_one() == "Backup test"
                assert connection.execute(text("SELECT count(*) FROM retention_rule")).scalar_one() >= 3
                assert connection.execute(text("SELECT postgis_version()")).scalar_one()
        finally:
            copy.dispose()
    finally:
        with owner_engine.begin() as connection:
            connection.execute(text("DELETE FROM backup_log WHERE backup_id = ANY(:ids)"), {"ids": backup_ids})
            connection.execute(text("DELETE FROM processing_purpose WHERE purpose_code = :c"), {"c": marker})
        with owner_engine.execution_options(isolation_level="AUTOCOMMIT").connect() as connection:
            connection.exec_driver_sql(f'DROP DATABASE IF EXISTS "{restore_db}" WITH (FORCE)')
