"""GFR regression suite: booking, the graph sync, dispatch, traffic and routes, end to end.

Run it with backend/tests/run_gfr_integration.ps1 (add -Roads for the road-network tests). The runner
starts its own throwaway `test-db` and `test-neo4j` (Compose profile `test`) and Mailpit, loads
db/seed/seed_synthetic.sql, runs this file with RUN_GFR_INTEGRATION=1 and removes everything.
The suite commits rows and rewrites graph relations, so it refuses any other database.
"""

import json
import os
from functools import cache
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, time, timedelta
from threading import Barrier
from urllib.parse import urlencode
from urllib.request import urlopen

import pytest
from fastapi.testclient import TestClient
from neo4j.exceptions import ServiceUnavailable
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import create_db_engine
from app.core.graph import create_graph_driver
from app.core.security import Principal
from app.core.timewindows import capacity, window_bounds
from app.main import create_app
from app.repositories.postgres.plan_change_repository import PlanChangeRepository
from app.schemas.enums import Role
from app.services.auth_service import start_session
from app.workers.jobs.slot_generation import generate_slots
from app.workers.email_sender import EmailSender
from app.workers.outbox_sync import OutboxSyncWorker

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_GFR_INTEGRATION") != "1",
    reason="Run against freshly seeded local GFR test databases",
)


@cache
def session_store():
    """One engine for the sessions the helpers below open (the stack's settings)."""
    return create_db_engine(get_settings())


def user_headers(settings, user_id, role, username=None, **scope):
    """A token for this role and scope, with its stored session (SY-002 accepts no other)."""
    principal = Principal(user_id=user_id, username=username or f"fr-v3-{role}", role=role, **scope)
    with Session(session_store()) as db:
        issued = start_session(db, principal, settings, None)
        db.commit()
    return {"Authorization": f"Bearer {issued.token}"}


def headers(settings, role=Role.admin, **scope):
    return user_headers(settings, 1, role, username="gfr-test", **scope)


def drain(worker):
    while worker.process_batch():
        pass


@pytest.fixture(scope="module")
def stack():
    settings = get_settings()
    # only the runner's throwaway containers (see the module docstring), never the online databases
    assert settings.postgres_url.host == "test-db", settings.postgres_url.host
    assert settings.neo4j_uri == "bolt://test-neo4j:7687", settings.neo4j_uri
    engine = create_db_engine(settings)
    try:
        with create_graph_driver(settings) as graph, TestClient(create_app(settings)) as api:
            api.headers.update(headers(settings))
            worker = OutboxSyncWorker(engine, graph, settings)
            drain(worker)
            for event in api.get("/api/graph/sync-events", params={"status": "failed"}).json()["items"]:
                response = api.post(f"/api/graph/sync-events/{event['event_id']}/retries")
                assert response.status_code == 202, response.text
            drain(worker)
            yield settings, engine, graph, api, worker
    finally:
        engine.dispose()
        session_store().dispose()


# Seed rows these tests use, looked up instead of hard-coding ids (the seed generator decides the ids):
# the first open home-visit request (a North patient who needs the General department, GEN: doctor 1, car 1), and the
# last route-planning demo visit (patient 6, doctor 1, car 1, three days after loading).
OPEN_HOME_REQUEST = ("SELECT min(request_id) FROM care_request WHERE status = 'open' AND modality = 'Offline'")


def route_demo_visit(engine):
    with engine.connect() as conn:
        return conn.execute(text("SELECT max(appointment_id) FROM appointment WHERE patient_id = 6 "
                                 "AND doctor_id = 1 AND patrol_car_id = 1")).scalar_one()


def selection(option):
    car = option["patrol_car"]
    return {
        "doctor_id": option["doctor"]["doctor_id"],
        "slot_id": option["slot"]["slot_id"],
        "patrol_car_id": car["patrol_car_id"] if car else None,
    }


@pytest.fixture
def home_request(stack):
    _, engine, _, api, _ = stack
    with engine.begin() as conn:
        request_id = conn.execute(text("""
            INSERT INTO care_request (patient_id, location_id, modality, window_start,
                                     window_end, specialty_code, preferred_doctor_id, submitted_by)
            SELECT patient_id, location_id, modality, window_start, window_end,
                   specialty_code, preferred_doctor_id, submitted_by
            FROM care_request WHERE request_id = (""" + OPEN_HOME_REQUEST + """)
            RETURNING request_id
        """)).scalar_one()
    response = api.get(f"/api/care-requests/{request_id}/options")
    assert response.status_code == 200, response.text
    assert response.json()["options"]
    return request_id, selection(response.json()["options"][0])


def fill_window(engine, slot_id: int, places_left: int, keep_free: set[int]) -> list[int]:
    """Book home visits in the slot's time window directly until `places_left` places are left (other patients
    than `keep_free`). Returns the filler appointment ids (cancel them afterwards)."""
    with engine.begin() as conn:
        slot = conn.execute(text("SELECT doctor_id, starts_at, ends_at, setting, patrol_car_id FROM doctor_slot "
                                 "WHERE slot_id = :s"), {"s": slot_id}).one()
        taken = conn.execute(text("SELECT count(*) FROM appointment WHERE slot_id = :s "
                                  "AND status IN ('requested', 'confirmed', 'done')"), {"s": slot_id}).scalar_one()
        need = capacity(slot.setting) - places_left - taken
        patients = conn.execute(text("""
            SELECT pl.patient_id, pl.location_id FROM patient_location pl
             WHERE pl.valid_to IS NULL AND pl.is_primary AND pl.patient_id <> ALL(:keep)
               AND NOT EXISTS (SELECT 1 FROM appointment a WHERE a.patient_id = pl.patient_id
                                 AND a.status IN ('requested', 'confirmed')
                                 AND a.scheduled_start < :e AND a.scheduled_end > :s)
             ORDER BY pl.patient_id LIMIT :n"""),
            {"keep": list(keep_free), "s": slot.starts_at, "e": slot.ends_at, "n": max(need, 0)}).all()
        assert len(patients) == max(need, 0), "not enough free patients in the seed to fill the window"
        return [conn.execute(text("""
            INSERT INTO appointment (patient_id, doctor_id, patrol_car_id, location_id, slot_id, modality,
                                     scheduled_start, scheduled_end, status)
            VALUES (:p, :d, :car, :loc, :slot, 'Offline', :s, :e, 'confirmed') RETURNING appointment_id"""),
            {"p": p.patient_id, "d": slot.doctor_id, "car": slot.patrol_car_id, "loc": p.location_id, "slot": slot_id,
             "s": slot.starts_at, "e": slot.ends_at}).scalar_one() for p in patients]


def cancel(engine, appointment_ids) -> None:
    with engine.begin() as conn:
        conn.execute(text("UPDATE appointment SET status = 'cancelled' WHERE appointment_id = ANY(:ids)"),
                     {"ids": list(appointment_ids)})


@pytest.mark.parametrize("same_patient", [True, False], ids=["same-patient", "different-patients"])
def test_gfr_009_011_concurrent_bookings_for_the_last_place(stack, home_request, same_patient):
    """Team update 2026-12-20: a window holds several patients. Two bookings race for its last place: one wins
    (the same patient never gets two places in one window either)."""
    _, engine, _, api, _ = stack
    request_id, choice = home_request
    with engine.begin() as conn:
        second = conn.execute(text("""
            INSERT INTO care_request (patient_id, location_id, modality, window_start, window_end,
                                      specialty_code, preferred_doctor_id, submitted_by)
            SELECT CASE WHEN :same_patient THEN patient_id WHEN patient_id = 1 THEN 2 ELSE 1 END,
                   location_id, modality, window_start, window_end,
                   specialty_code, preferred_doctor_id, submitted_by
            FROM care_request WHERE request_id = :request_id RETURNING request_id
        """), {"request_id": request_id, "same_patient": same_patient}).scalar_one()
        patients = set(conn.execute(text("SELECT patient_id FROM care_request WHERE request_id = ANY(:ids)"),
                                    {"ids": [request_id, second]}).scalars())
    fillers = fill_window(engine, choice["slot_id"], 1, patients)
    barrier = Barrier(2, timeout=10)

    def book(id_):
        barrier.wait()
        return api.post("/api/appointments", json={"care_request_id": id_, **choice})

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(book, [request_id, second]))
        assert sorted(r.status_code for r in results) == [201, 409], [r.text for r in results]
        lost = next(r.json() for r in results if r.status_code == 409)
        assert lost["code"] in ("window_full", "booking_conflict"), lost
        with engine.connect() as conn:
            assert conn.execute(text("""
                SELECT count(*) FROM appointment WHERE care_request_id = ANY(:ids)
            """), {"ids": [request_id, second]}).scalar_one() == 1
        booked = next(r.json()["appointment_id"] for r in results if r.status_code == 201)
        assert api.patch(f"/api/appointments/{booked}", json={"status": "cancelled"}).status_code == 200
    finally:
        cancel(engine, fillers)


def test_gfr_009_011_a_window_holds_several_patients_until_full(stack, home_request):
    """Team update 2026-12-20: different patients share one window slot, each gets a queue number in booking
    order (hospital and remote) or none until the route is planned (home visits); a full window is refused,
    also by the database itself."""
    _, engine, _, api, _ = stack
    request_id, _ = home_request
    response = api.get(f"/api/care-requests/{request_id}/options")
    assert response.status_code == 200, response.text
    with engine.begin() as conn:
        first_patient = conn.execute(text("SELECT patient_id FROM care_request WHERE request_id = :r"),
                                     {"r": request_id}).scalar_one()

        def roomy(slot_id):   # two places left, and the first patient has no other booking in the window
            return conn.execute(text("""
                SELECT window_capacity(s.setting) - (SELECT count(*) FROM appointment a WHERE a.slot_id = s.slot_id
                                                       AND a.status IN ('requested', 'confirmed', 'done')) >= 2
                       AND NOT EXISTS (SELECT 1 FROM appointment a WHERE a.patient_id = :p
                                         AND a.status IN ('requested', 'confirmed')
                                         AND a.scheduled_start < s.ends_at AND a.scheduled_end > s.starts_at)
                  FROM doctor_slot s WHERE s.slot_id = :s"""), {"s": slot_id, "p": first_patient}).scalar_one()
        # the seed's route demo already fills most of one window, so look for a window with room
        choice = next((selection(o) for o in response.json()["options"] if roomy(o["slot"]["slot_id"])), None)
        if choice is None:
            pytest.skip("No option with two free places in this seed.")
        slot = conn.execute(text("SELECT starts_at, ends_at, setting FROM doctor_slot WHERE slot_id = :s"),
                            {"s": choice["slot_id"]}).one()
        second = conn.execute(text("""
            INSERT INTO care_request (patient_id, location_id, modality, window_start, window_end,
                                      specialty_code, preferred_doctor_id, submitted_by)
            SELECT (SELECT p.patient_id FROM patient p   -- another patient who is free in this window
                     WHERE p.patient_id <> :first AND NOT EXISTS (
                           SELECT 1 FROM appointment a WHERE a.patient_id = p.patient_id
                              AND a.status IN ('requested', 'confirmed') AND a.scheduled_start < :e AND a.scheduled_end > :s)
                     ORDER BY p.patient_id LIMIT 1),
                   location_id, modality, window_start, window_end, specialty_code, preferred_doctor_id, submitted_by
            FROM care_request WHERE request_id = :request_id RETURNING request_id
        """), {"request_id": request_id, "first": first_patient, "s": slot.starts_at, "e": slot.ends_at}).scalar_one()
        patients = set(conn.execute(text("SELECT patient_id FROM care_request WHERE request_id = ANY(:ids)"),
                                    {"ids": [request_id, second]}).scalars())
    fillers, booked = fill_window(engine, choice["slot_id"], 2, patients), []
    try:
        for id_ in (request_id, second):
            response = api.post("/api/appointments", json={"care_request_id": id_, **choice})
            assert response.status_code == 201, response.text
            booked.append(response.json())
        for appointment in booked:   # both hold the whole window; home visits get a number from the route
            assert (datetime.fromisoformat(appointment["scheduled_start"]),
                    datetime.fromisoformat(appointment["scheduled_end"])) == (slot.starts_at, slot.ends_at)
            assert appointment["time_window"] in ("morning", "afternoon") and appointment["queue_number"] is None
        response = api.get(f"/api/doctors/{choice['doctor_id']}/slots", params={
            "starts_from": slot.starts_at.isoformat(), "starts_before": (slot.starts_at + timedelta(minutes=1)).isoformat(),
            "free_only": "false"})
        assert response.status_code == 200, response.text
        [listed] = [s for s in response.json() if s["slot_id"] == choice["slot_id"]]
        assert (listed["capacity"], listed["booked"], listed["is_free"]) == (capacity(slot.setting), capacity(slot.setting), False)
        with engine.connect() as conn, conn.begin() as transaction:   # the database refuses a booking past capacity
            with pytest.raises(Exception, match="window is full"):
                conn.execute(text("""
                    INSERT INTO appointment (patient_id, doctor_id, patrol_car_id, location_id, slot_id, modality,
                                             scheduled_start, scheduled_end, status)
                    SELECT patient_id, doctor_id, patrol_car_id, location_id, slot_id, modality, scheduled_start,
                           scheduled_end, 'confirmed' FROM appointment WHERE appointment_id = :a"""),
                    {"a": booked[0]["appointment_id"]})
            transaction.rollback()
    finally:
        cancel(engine, fillers + [a["appointment_id"] for a in booked])


def test_gfr_011_hospital_queue_numbers_follow_booking_order(stack):
    """Team update 2026-12-20: hospital and remote bookings of one window are numbered in booking order;
    a cancellation closes the gap, and "now serving" is the lowest number still waiting."""
    settings, engine, _, api, worker = stack
    day = datetime.now(settings.tz).date() + timedelta(days=5)
    start, end = window_bounds(day, "afternoon", settings.tz)
    with engine.begin() as conn:
        specialty, clinic = conn.execute(text(
            "SELECT specialty_code, clinic_id FROM doctor ORDER BY doctor_id LIMIT 1")).one()
        doctor = conn.execute(text("""
            INSERT INTO doctor (full_name, license_no, specialty_code, clinic_id, practice_area_id)
            VALUES ('Queue doctor', 'queue-' || to_char(clock_timestamp(), 'HH24MISSUS'), :specialty, :clinic, NULL)
            RETURNING doctor_id"""), {"specialty": specialty, "clinic": clinic}).scalar_one()
        slot = conn.execute(text("""
            INSERT INTO doctor_slot (doctor_id, starts_at, ends_at, slot_type, setting)
            VALUES (:doctor, :start, :end, 'regular', 'hospital') RETURNING slot_id"""),
            {"doctor": doctor, "start": start, "end": end}).scalar_one()
        patients = conn.execute(text("""
            SELECT p.patient_id FROM patient p
             WHERE NOT EXISTS (SELECT 1 FROM appointment a WHERE a.patient_id = p.patient_id
                                 AND a.status IN ('requested', 'confirmed')
                                 AND a.scheduled_start < :e AND a.scheduled_end > :s)
             ORDER BY p.patient_id LIMIT 3"""), {"s": start, "e": end}).scalars().all()
    drain(worker)
    booked = []
    try:
        for patient_id in patients:
            body = {"patient_id": patient_id, "modality": "Hospital", "specialty_code": specialty,
                    "preferred_doctor_id": doctor, "window_start": start.isoformat(), "window_end": end.isoformat()}
            response = api.post("/api/care-requests", json=body)
            assert response.status_code == 201, response.text
            response = api.post("/api/appointments", json={"care_request_id": response.json()["request_id"],
                                                           "doctor_id": doctor, "slot_id": slot})
            assert response.status_code == 201, response.text
            booked.append(response.json()["appointment_id"])
        numbers = [api.get(f"/api/appointments/{a}").json() for a in booked]
        assert [(a["time_window"], a["queue_number"], a["now_serving"]) for a in numbers] == [
            ("afternoon", 1, 1), ("afternoon", 2, 1), ("afternoon", 3, 1)]
        assert api.patch(f"/api/appointments/{booked[0]}", json={"status": "cancelled"}).status_code == 200
        numbers = [api.get(f"/api/appointments/{a}").json() for a in booked]
        assert numbers[0]["queue_number"] is None   # cancelled: no place in the queue
        assert [(a["queue_number"], a["now_serving"]) for a in numbers[1:]] == [(1, 1), (2, 1)]
    finally:
        cancel(engine, booked)
        with engine.begin() as conn:
            conn.execute(text("UPDATE appointment SET slot_id = NULL WHERE slot_id = :s"), {"s": slot})
            conn.execute(text("DELETE FROM doctor_slot WHERE slot_id = :s"), {"s": slot})
        drain(worker)


def test_gfr_011_reschedule_rolls_back_after_replacement_insert(stack, home_request, monkeypatch):
    settings, engine, _, api, worker = stack
    request_id, choice = home_request
    response = api.post("/api/appointments", json={"care_request_id": request_id, **choice})
    assert response.status_code == 201, response.text
    appointment_id = response.json()["appointment_id"]
    drain(worker)
    response = api.get(f"/api/appointments/{appointment_id}/alternatives")
    assert response.status_code == 200 and response.json()["options"], response.text
    new_selection = selection(response.json()["options"][0])

    def state():
        with engine.connect() as conn:
            rows = conn.execute(text("""
                SELECT appointment_id, status FROM appointment WHERE care_request_id = :request_id
            """), {"request_id": request_id}).all()
            log_count = conn.execute(text("""
                SELECT count(*) FROM plan_change_log WHERE trigger_ref = :ref
            """), {"ref": f"appointment:{appointment_id}"}).scalar_one()
            outbox_count = conn.execute(text("""
                SELECT count(*) FROM graph_sync_outbox WHERE entity = 'appointment'
            """)).scalar_one()
            return rows, log_count, outbox_count

    before = state()

    def fail_after_writes(self, *args):
        raise RuntimeError("Injected plan log failure")

    with monkeypatch.context() as patch, TestClient(create_app(settings), raise_server_exceptions=False) as failing_api:
        patch.setattr(PlanChangeRepository, "append", fail_after_writes)
        failing_api.headers.update(api.headers)
        failed = failing_api.patch(f"/api/appointments/{appointment_id}", json=new_selection)
        assert failed.status_code == 500
    assert state() == before
    assert api.get(f"/api/appointments/{appointment_id}").json()["status"] == "confirmed"

    response = api.patch(f"/api/appointments/{appointment_id}", json=new_selection)
    assert response.status_code == 200, response.text
    replacement_id = response.json()["appointment_id"]
    assert replacement_id != appointment_id
    assert api.get(f"/api/appointments/{appointment_id}").json()["status"] == "rescheduled"
    assert state()[1] == before[1] + 1
    assert api.patch(f"/api/appointments/{replacement_id}", json={"status": "cancelled"}).status_code == 200


def test_gfr_010_011_alternatives_and_reschedule_skip_started_slots(stack, home_request, monkeypatch):
    _, _, _, api, worker = stack
    appointment_id = book_home_visit(api, home_request)["appointment_id"]
    drain(worker)
    try:
        response = api.get(f"/api/appointments/{appointment_id}/alternatives")
        assert response.status_code == 200 and response.json()["options"], response.text
        options = response.json()["options"]
        first = min(options, key=lambda option: option["slot"]["starts_at"])
        started_at = datetime.fromisoformat(first["slot"]["starts_at"])

        class Clock(datetime):  # "now" is the moment the earliest alternative starts
            @classmethod
            def now(cls, tz=None):
                return started_at.astimezone(tz)

        from app.services import booking_service, scheduling_service
        monkeypatch.setattr(booking_service, "datetime", Clock)
        monkeypatch.setattr(scheduling_service, "datetime", Clock)

        response = api.get(f"/api/appointments/{appointment_id}/alternatives")
        assert response.status_code == 200, response.text
        later = response.json()["options"]
        assert first["slot"]["slot_id"] not in {option["slot"]["slot_id"] for option in later}
        assert all(datetime.fromisoformat(option["slot"]["starts_at"]) > started_at for option in later)

        response = api.patch(f"/api/appointments/{appointment_id}", json=selection(first))
        assert response.status_code == 409, response.text
        assert response.json()["code"] == "window_started"   # home visits: not once the window has started
    finally:
        monkeypatch.undo()
        assert api.patch(f"/api/appointments/{appointment_id}", json={"status": "cancelled"}).status_code == 200


def test_gfr_010_011_options_and_booking_skip_started_slots(stack, home_request, monkeypatch):
    _, engine, _, api, _ = stack
    request_id, _ = home_request
    response = api.get(f"/api/care-requests/{request_id}/options")
    assert response.status_code == 200 and response.json()["options"], response.text
    first = min(response.json()["options"], key=lambda option: option["slot"]["starts_at"])
    started_at = datetime.fromisoformat(first["slot"]["starts_at"])

    class Clock(datetime):  # "now" is the moment the earliest option starts
        @classmethod
        def now(cls, tz=None):
            return started_at.astimezone(tz)

    from app.services import booking_service, scheduling_service
    monkeypatch.setattr(booking_service, "datetime", Clock)
    monkeypatch.setattr(scheduling_service, "datetime", Clock)

    response = api.get(f"/api/care-requests/{request_id}/options")
    assert response.status_code == 200, response.text
    later = response.json()["options"]
    assert first["slot"]["slot_id"] not in {option["slot"]["slot_id"] for option in later}
    assert all(datetime.fromisoformat(option["slot"]["starts_at"]) > started_at for option in later)

    response = api.post("/api/appointments", json={"care_request_id": request_id, **selection(first)})
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "window_started"   # home visits: not once the window has started
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM appointment WHERE care_request_id = :id"),
                            {"id": request_id}).scalar_one() == 0


def test_gfr_004_005_retry_recovers_single_projection(stack, home_request, monkeypatch):
    _, engine, graph, api, worker = stack
    request_id, choice = home_request
    response = api.post("/api/appointments", json={"care_request_id": request_id, **choice})
    assert response.status_code == 201, response.text
    appointment_id = response.json()["appointment_id"]
    apply_event = worker._apply_event

    def unavailable(pg, entity, key):
        if (entity, key) == ("appointment", str(appointment_id)):
            raise ServiceUnavailable("Synthetic Neo4j connection failure")
        return apply_event(pg, entity, key)

    with monkeypatch.context() as patch:
        patch.setattr(worker, "_apply_event", unavailable)
        drain(worker)
    with engine.connect() as conn:
        failed = conn.execute(text("""
            SELECT event_id, status, attempts FROM graph_sync_outbox
            WHERE entity = 'appointment' AND entity_id = :id ORDER BY event_id DESC LIMIT 1
        """), {"id": str(appointment_id)}).one()
        assert (failed.status, failed.attempts) == ("failed", 1)
        assert conn.execute(text("SELECT status FROM appointment WHERE appointment_id = :id"),
                            {"id": appointment_id}).scalar_one() == "confirmed"
    retry = api.post(f"/api/graph/sync-events/{failed.event_id}/retries")
    assert retry.status_code == 202, retry.text
    drain(worker)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT status FROM graph_sync_outbox WHERE event_id = :id"),
                            {"id": failed.event_id}).scalar_one() == "done"
    records, _, _ = graph.execute_query("""
        MATCH (a:Appointment {appointment_id: $id})-[:USES]->(:TimeSlot)
        RETURN count(*) AS total
    """, id=appointment_id)
    assert records[0]["total"] == 1
    assert api.patch(f"/api/appointments/{appointment_id}", json={"status": "cancelled"}).status_code == 200


def test_gfr_004_repeated_events_for_one_row_are_applied_once(stack, monkeypatch):
    settings, engine, _, _, worker = stack
    drain(worker)
    visit = route_demo_visit(engine)
    with engine.begin() as conn:
        ids = [conn.execute(text("""
            INSERT INTO graph_sync_outbox (entity, entity_id, op)
            VALUES ('appointment', :id, 'upsert') RETURNING event_id
        """), {"id": str(visit)}).scalar_one() for _ in range(settings.outbox_batch_size + 5)]
    applied = []
    apply_event = worker._apply_event

    def counting(pg, entity, key):
        applied.append((entity, key))
        return apply_event(pg, entity, key)

    with monkeypatch.context() as patch:
        patch.setattr(worker, "_apply_event", counting)
        drain(worker)
    # more repeats than one batch holds, yet the row is read and projected once
    assert applied.count(("appointment", str(visit))) == 1
    with engine.connect() as conn:
        statuses = conn.execute(text("SELECT DISTINCT status FROM graph_sync_outbox WHERE event_id = ANY(:ids)"),
                                {"ids": ids}).scalars().all()
    assert statuses == ["done"]


def test_gfr_012_scoped_graph_and_ordered_http_paths(stack):
    settings, engine, _, api, worker = stack
    visit = route_demo_visit(engine)
    with engine.begin() as conn:
        conn.execute(text("""
            INSERT INTO graph_sync_outbox (entity, entity_id, op)
            VALUES ('appointment', :id, 'upsert')
        """), {"id": str(visit)})
    query = {"entity_type": "appointment", "entity_id": visit, "depth": 1}
    patient = headers(settings, Role.patient, patient_id=6)
    other_patient = headers(settings, Role.patient, patient_id=1)
    for requester, expected in [(patient, 200), (other_patient, 404)]:
        bolt = api.get("/api/graph/neighborhoods", params=query, headers=requester)
        http = api.post("/api/graph/queries", json=query, headers=requester)
        assert bolt.status_code == http.status_code == expected
        if expected == 200:
            graph = http.json()
            assert graph["graph_may_be_stale"] and bolt.json()["graph_may_be_stale"]
            assert {n["id"] for n in graph["nodes"]} == {n["id"] for n in bolt.json()["nodes"]}
            assert graph["paths"]
            edges = {edge["id"]: edge for edge in graph["edges"]}
            for path in graph["paths"]:
                assert path["node_ids"][0] == graph["center"]["id"]
                for source, target, edge_id in zip(path["node_ids"][:-1], path["node_ids"][1:],
                                                  path["edge_ids"], strict=True):
                    assert {source, target} == {edges[edge_id]["source"], edges[edge_id]["target"]}
    assert api.post("/api/graph/reconciliations", json={}, headers=patient).status_code == 403
    assert api.post("/api/graph/queries", json=query | {"statement": "RETURN 1"}).status_code == 422
    assert api.get("/api-test/").status_code == 404
    drain(worker)


def test_gfr_011_012_role_specific_appointment_and_graph_fields(stack):
    settings, engine, _, api, _ = stack
    visit_id = route_demo_visit(engine)
    with engine.connect() as conn:
        assigned, unassigned = conn.execute(text("""
            WITH visit AS (SELECT * FROM appointment WHERE appointment_id = :visit),
            eligible AS (
                SELECT DISTINCT shift.crew_member_id FROM car_crew_assignment shift, visit
                WHERE shift.patrol_car_id = visit.patrol_car_id
                  AND shift.shift_start <= visit.scheduled_start AND shift.shift_end >= visit.scheduled_end
            )
            SELECT (SELECT min(crew_member_id) FROM eligible),
                   (SELECT min(crew_member_id) FROM crew_member
                    WHERE crew_member_id NOT IN (SELECT crew_member_id FROM eligible))
        """), {"visit": visit_id}).one()
    assert assigned is not None and unassigned is not None
    crew = headers(settings, Role.crew, crew_member_id=assigned)
    other_crew = headers(settings, Role.crew, crew_member_id=unassigned)
    doctor = headers(settings, Role.doctor, doctor_id=1)
    patient = headers(settings, Role.patient, patient_id=6)
    detail = f"/api/appointments/{visit_id}"
    assert api.get(detail, headers=other_crew).status_code == 404
    for requester in (headers(settings), doctor, patient):
        response = api.get(detail, headers=requester)
        assert response.status_code == 200, response.text
        assert response.json()["patient_id"] == 6 and response.json()["doctor"]["doctor_id"] == 1
    response = api.get(detail, headers=crew)
    assert response.status_code == 200, response.text
    public = response.json()
    assert set(public) == {"appointment_id", "patrol_car", "location", "scheduled_start", "scheduled_end", "status"}
    response = api.get("/api/appointments", headers=crew, params={"patrol_car_id": 1, "limit": 200})
    assert response.status_code == 200, response.text
    assert public in response.json()["items"]
    for key in ("patient_id", "doctor_id"):
        assert api.get("/api/appointments", headers=crew, params={key: 1}).status_code == 403

    selector = {"entity_type": "appointment", "entity_id": visit_id, "depth": 1}
    for requester, expect_names in [(headers(settings), True), (doctor, True), (patient, True), (crew, False)]:
        for response in (api.get("/api/graph/neighborhoods", params=selector, headers=requester),
                         api.post("/api/graph/queries", json=selector, headers=requester)):
            assert response.status_code == 200, response.text
            nodes = {node["id"]: node for node in response.json()["nodes"]}
            for id_ in ("Patient:6", "Doctor:1"):
                if expect_names:
                    assert nodes[id_]["display_name"], nodes[id_]
                else:
                    assert nodes[id_]["display_name"] is None
                assert nodes[id_]["properties"] == {}


def test_gfr_006_repair_outdated_diagnosis_ids(stack):
    _, _, graph, api, worker = stack
    records, _, _ = graph.execute_query("""
        MATCH (d:Doctor)-[r:TREATED]->(p:Patient)
        WHERE size(r.diagnosis_ids) > 0
        WITH d, r, p LIMIT 1
        SET r.diagnosis_ids = []
        RETURN d.doctor_id AS doctor, p.patient_id AS patient
    """)
    pair = f"{records[0]['doctor']}:{records[0]['patient']}"
    body = {"labels": ["TREATED"]}
    response = api.post("/api/graph/reconciliations", json=body)
    assert response.status_code == 200, response.text
    assert response.json()["requeued_events"] == 0
    assert pair in response.json()["relationships"][0]["outdated_source_ids_in_graph"]
    response = api.post("/api/graph/reconciliations", json=body | {"requeue": True})
    assert response.status_code == 200 and response.json()["requeued_events"] >= 1, response.text
    drain(worker)
    response = api.post("/api/graph/reconciliations", json=body)
    assert response.status_code == 200, response.text
    assert response.json()["relationships"][0]["outdated_source_ids_in_graph"] == []



def test_gfr_001_slot_generation_fills_one_gap_without_duplicates(stack):
    settings, engine, _, _, _ = stack
    with engine.connect() as conn, conn.begin() as transaction:
        removed = conn.execute(text("""
            DELETE FROM doctor_slot WHERE slot_id = (
                SELECT s.slot_id FROM doctor_slot s
                WHERE s.starts_at > now() + interval '1 day' AND s.starts_at < now() + interval '9 days'
                  AND NOT EXISTS (SELECT FROM appointment a WHERE a.slot_id = s.slot_id)
                  AND EXISTS (
                      SELECT FROM doctor_availability d WHERE d.doctor_id = s.doctor_id
                        AND d.day_of_week = extract(dow FROM s.starts_at AT TIME ZONE :tz)
                        AND d.start_time <= (s.starts_at AT TIME ZONE :tz)::time
                        AND d.end_time >= (s.ends_at AT TIME ZONE :tz)::time
                        AND d.slot_type = s.slot_type
                  )
                ORDER BY s.slot_id LIMIT 1
            ) RETURNING slot_id
        """), {"tz": settings.tz.key}).scalar_one()
        assert removed > 0
        assert generate_slots(conn, settings.tz.key) == 1
        assert generate_slots(conn, settings.tz.key) == 0
        transaction.rollback()


# ---------------------------------------------------------------- FR v3 rules (2026-12-08)
def request_patient(engine, request_id):
    with engine.connect() as conn:
        return conn.execute(text("SELECT patient_id FROM care_request WHERE request_id = :id"),
                            {"id": request_id}).scalar_one()


def test_fr_v3_patient_books_home_visit_without_choosing_the_car(stack, home_request):
    settings, engine, _, api, worker = stack
    request_id, admin_choice = home_request
    patient = headers(settings, Role.patient, patient_id=request_patient(engine, request_id))

    response = api.get(f"/api/care-requests/{request_id}/options", headers=patient)
    assert response.status_code == 200, response.text
    options = response.json()["options"]
    assert options and all(option["patrol_car"] is None for option in options)
    pairs = [(o["doctor"]["doctor_id"], o["slot"]["slot_id"]) for o in options]
    assert len(pairs) == len(set(pairs))

    chosen = {"care_request_id": request_id, "doctor_id": admin_choice["doctor_id"], "slot_id": admin_choice["slot_id"]}
    response = api.post("/api/appointments", json={**chosen, "patrol_car_id": admin_choice["patrol_car_id"]},
                        headers=patient)
    assert response.status_code == 403, response.text
    assert response.json()["code"] == "car_assigned_by_system"

    response = api.post("/api/appointments", json=chosen, headers=patient)
    assert response.status_code == 201, response.text
    booked = response.json()
    assert booked["patrol_car"] is not None
    assert api.patch(f"/api/appointments/{booked['appointment_id']}", json={"status": "cancelled"}).status_code == 200
    drain(worker)


def test_fr_v3_slot_car_is_the_visit_car_and_setting_is_checked(stack, home_request):
    settings, engine, graph, api, worker = stack
    request_id, choice = home_request
    slot_id, car_id = choice["slot_id"], choice["patrol_car_id"]
    with engine.begin() as conn:
        conn.execute(text("UPDATE doctor_slot SET setting = 'home_visit', patrol_car_id = :car WHERE slot_id = :slot"),
                     {"car": car_id, "slot": slot_id})
    drain(worker)
    try:
        records, _, _ = graph.execute_query(
            "MATCH (:TimeSlot {slot_id: $slot, setting: 'home_visit'})-[:IN_CAR]->(c:PatrolCar) RETURN c.patrol_car_id AS car",
            slot=slot_id,
        )
        assert [record["car"] for record in records] == [car_id]

        response = api.get(f"/api/care-requests/{request_id}/options")
        assert response.status_code == 200, response.text
        cars = {o["patrol_car"]["patrol_car_id"] for o in response.json()["options"] if o["slot"]["slot_id"] == slot_id}
        assert cars == {car_id}

        patient = headers(settings, Role.patient, patient_id=request_patient(engine, request_id))
        response = api.post("/api/appointments", headers=patient, json={
            "care_request_id": request_id, "doctor_id": choice["doctor_id"], "slot_id": slot_id,
        })
        assert response.status_code == 201, response.text
        assert response.json()["patrol_car"]["patrol_car_id"] == car_id
        appointment_id = response.json()["appointment_id"]
        assert api.patch(f"/api/appointments/{appointment_id}", json={"status": "cancelled"}).status_code == 200

        with engine.begin() as conn:
            conn.execute(text("UPDATE doctor_slot SET setting = 'hospital', patrol_car_id = NULL WHERE slot_id = :slot"),
                         {"slot": slot_id})
            retry = conn.execute(text("""
                INSERT INTO care_request (patient_id, location_id, modality, window_start, window_end,
                                          specialty_code, preferred_doctor_id, submitted_by)
                SELECT patient_id, location_id, modality, window_start, window_end, specialty_code,
                       preferred_doctor_id, submitted_by
                FROM care_request WHERE request_id = :id RETURNING request_id
            """), {"id": request_id}).scalar_one()
        response = api.post("/api/appointments", json={
            "care_request_id": retry, "doctor_id": choice["doctor_id"], "slot_id": slot_id, "patrol_car_id": car_id,
        })
        assert response.status_code == 422, response.text
        assert response.json()["code"] == "wrong_slot_setting"
    finally:
        with engine.begin() as conn:
            conn.execute(text("UPDATE doctor_slot SET setting = NULL, patrol_car_id = NULL WHERE slot_id = :slot"),
                         {"slot": slot_id})
        drain(worker)


def test_fr_v3_remote_search_uses_hospital_slots_without_area(stack):
    settings, engine, _, api, worker = stack
    local_day = datetime.now(settings.tz).date() + timedelta(days=2)
    start = datetime.combine(local_day, datetime.min.time(), tzinfo=settings.tz).replace(hour=3)
    with engine.begin() as conn:
        specialty, clinic = conn.execute(text(
            "SELECT specialty_code, clinic_id FROM doctor ORDER BY doctor_id LIMIT 1"
        )).one()
        doctor = conn.execute(text("""
            INSERT INTO doctor (full_name, license_no, specialty_code, clinic_id, practice_area_id)
            VALUES ('FR v3 hospital doctor', 'fr-v3-hospital', :specialty, :clinic, NULL) RETURNING doctor_id
        """), {"specialty": specialty, "clinic": clinic}).scalar_one()
        hospital_slot = conn.execute(text("""
            INSERT INTO doctor_slot (doctor_id, starts_at, ends_at, slot_type, setting)
            VALUES (:doctor, :start, :end, 'regular', 'hospital') RETURNING slot_id
        """), {"doctor": doctor, "start": start, "end": start + timedelta(minutes=30)}).scalar_one()
    drain(worker)

    patient = headers(settings, Role.patient, patient_id=1)
    body = {"patient_id": 1, "modality": "Remote", "specialty_code": specialty, "preferred_doctor_id": doctor,
            "window_start": start.isoformat(), "window_end": (start + timedelta(hours=1)).isoformat()}
    response = api.post("/api/care-requests", json=body, headers=patient)
    assert response.status_code == 201, response.text
    remote = response.json()["request_id"]
    response = api.get(f"/api/care-requests/{remote}/options", headers=patient)
    assert response.status_code == 200, response.text
    remote_slots = {o["slot"]["slot_id"] for o in response.json()["options"] if o["doctor"]["doctor_id"] == doctor}
    assert hospital_slot in remote_slots   # no area check for remote diagnosis

    response = api.post("/api/care-requests", json=body | {"modality": "Offline"}, headers=patient)
    assert response.status_code == 201, response.text
    home = response.json()["request_id"]
    response = api.get(f"/api/care-requests/{home}/options", headers=patient)
    assert response.status_code == 200, response.text
    assert all(o["doctor"]["doctor_id"] != doctor for o in response.json()["options"])   # hospital slot, no area

    for request_id in (remote, home):
        assert api.patch(f"/api/care-requests/{request_id}", json={"status": "cancelled"}).status_code == 200


def test_pat_002_hospital_appointment_at_the_hospital_without_a_car(stack):
    settings, engine, _, api, worker = stack
    local_day = datetime.now(settings.tz).date() + timedelta(days=3)
    start = datetime.combine(local_day, datetime.min.time(), tzinfo=settings.tz).replace(hour=4)
    with engine.begin() as conn:
        specialty, clinic = conn.execute(text(
            "SELECT specialty_code, clinic_id FROM doctor ORDER BY doctor_id LIMIT 1"
        )).one()
        hospital = conn.execute(text("SELECT min(location_id) FROM clinic")).scalar_one()
        doctor = conn.execute(text("""
            INSERT INTO doctor (full_name, license_no, specialty_code, clinic_id, practice_area_id)
            VALUES ('PAT-002 hospital doctor', 'pat-002-hospital', :specialty, :clinic, NULL) RETURNING doctor_id
        """), {"specialty": specialty, "clinic": clinic}).scalar_one()
        slot = conn.execute(text("""
            INSERT INTO doctor_slot (doctor_id, starts_at, ends_at, slot_type, setting)
            VALUES (:doctor, :start, :end, 'regular', 'hospital') RETURNING slot_id
        """), {"doctor": doctor, "start": start, "end": start + timedelta(minutes=30)}).scalar_one()
    drain(worker)

    patient = headers(settings, Role.patient, patient_id=1)
    body = {"patient_id": 1, "modality": "Hospital", "specialty_code": specialty, "preferred_doctor_id": doctor,
            "window_start": start.isoformat(), "window_end": (start + timedelta(hours=1)).isoformat()}
    response = api.post("/api/care-requests", json=body | {"location_id": 8}, headers=patient)   # the patient's home
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "not_the_hospital"

    response = api.post("/api/care-requests", json=body, headers=patient)
    assert response.status_code == 201, response.text   # the database CHECK accepts 'Hospital'
    request = response.json()
    assert request["modality"] == "Hospital" and request["location_id"] == hospital

    response = api.get(f"/api/care-requests/{request['request_id']}/options", headers=patient)
    assert response.status_code == 200, response.text
    options = [o for o in response.json()["options"] if o["doctor"]["doctor_id"] == doctor]
    assert [o["slot"]["slot_id"] for o in options] == [slot] and options[0]["patrol_car"] is None

    response = api.post("/api/appointments", json={"care_request_id": request["request_id"], "doctor_id": doctor,
                                                   "slot_id": slot}, headers=patient)
    assert response.status_code == 201, response.text
    booked = response.json()
    assert booked["modality"] == "Hospital" and booked["patrol_car"] is None
    with engine.connect() as conn:
        row = conn.execute(text("SELECT location_id, patrol_car_id, slot_id FROM appointment WHERE appointment_id = :a"),
                           {"a": booked["appointment_id"]}).one()
    assert (row.location_id, row.patrol_car_id, row.slot_id) == (hospital, None, slot)

    response = api.patch(f"/api/appointments/{booked['appointment_id']}", json={"status": "cancelled"}, headers=patient)
    assert response.status_code == 200, response.text


def test_pat_002_remote_appointment_gets_a_video_link(stack):
    """PAT-002 / GFR-011: a booked remote diagnosis stores the hospital system's call link; other services get none."""
    settings, engine, _, api, worker = stack
    local_day = datetime.now(settings.tz).date() + timedelta(days=4)
    start = datetime.combine(local_day, datetime.min.time(), tzinfo=settings.tz).replace(hour=5)
    with engine.begin() as conn:
        specialty, clinic = conn.execute(text(
            "SELECT specialty_code, clinic_id FROM doctor ORDER BY doctor_id LIMIT 1"
        )).one()
        doctor = conn.execute(text("""
            INSERT INTO doctor (full_name, license_no, specialty_code, clinic_id, practice_area_id)
            VALUES ('PAT-002 remote doctor', 'pat-002-remote', :specialty, :clinic, NULL) RETURNING doctor_id
        """), {"specialty": specialty, "clinic": clinic}).scalar_one()
        slot = conn.execute(text("""
            INSERT INTO doctor_slot (doctor_id, starts_at, ends_at, slot_type, setting)
            VALUES (:doctor, :start, :end, 'regular', 'hospital') RETURNING slot_id
        """), {"doctor": doctor, "start": start, "end": start + timedelta(minutes=30)}).scalar_one()
    drain(worker)

    patient = headers(settings, Role.patient, patient_id=1)
    response = api.post("/api/care-requests", headers=patient, json={
        "patient_id": 1, "modality": "Remote", "specialty_code": specialty, "preferred_doctor_id": doctor,
        "window_start": start.isoformat(), "window_end": (start + timedelta(hours=1)).isoformat()})
    assert response.status_code == 201, response.text
    request_id = response.json()["request_id"]
    response = api.post("/api/appointments", headers=patient,
                        json={"care_request_id": request_id, "doctor_id": doctor, "slot_id": slot})
    assert response.status_code == 201, response.text
    booked = response.json()
    assert booked["modality"] == "Remote" and booked["patrol_car"] is None
    assert booked["video_link"] and booked["video_link"].startswith("https://")
    with engine.connect() as conn, conn.begin() as transaction:   # the database refuses a link on another service
        with pytest.raises(Exception, match="video_link"):
            conn.execute(text("UPDATE appointment SET video_link = 'https://x.example/1' "
                              "WHERE modality <> 'Remote' AND appointment_id = (SELECT min(appointment_id) "
                              "FROM appointment WHERE modality <> 'Remote')"))
        transaction.rollback()
    response = api.patch(f"/api/appointments/{booked['appointment_id']}", json={"status": "cancelled"}, headers=patient)
    assert response.status_code == 200, response.text


def test_fr_v3_care_request_window_within_14_days(stack):
    settings, _, _, api, _ = stack
    now = datetime.now(UTC)
    base = {"patient_id": 1, "modality": "Remote"}
    for start, end in [(now - timedelta(days=1), now + timedelta(days=1)),
                       (now + timedelta(days=10), now + timedelta(days=20))]:
        response = api.post("/api/care-requests", json=base | {
            "window_start": start.isoformat(), "window_end": end.isoformat(),
        })
        assert response.status_code == 422, response.text
        assert response.json()["code"] == "outside_booking_horizon"


def test_fr_v3_emergency_alerts_entered_by_admin_or_doctor(stack):
    settings, engine, _, api, _ = stack
    with engine.connect() as conn:
        location = conn.execute(text("""
            SELECT location_id FROM patient_location WHERE patient_id = 1 AND valid_to IS NULL ORDER BY is_primary DESC LIMIT 1
        """)).scalar_one()
    alert = {"patient_id": 1, "urgency_level": 1, "description": "Chest pain, short of breath", "location_id": location}
    patient = headers(settings, Role.patient, patient_id=1)
    doctor = user_headers(settings, 3, Role.doctor, doctor_id=1)

    assert api.post("/api/emergency-alerts", json=alert, headers=patient).status_code == 403
    response = api.get("/api/emergency-contact", headers=patient)
    assert response.status_code == 200 and response.json()["phone"], response.text

    response = api.post("/api/emergency-alerts", json=alert)
    assert response.status_code == 422 and response.json()["code"] == "caller_required", response.text
    response = api.post("/api/emergency-alerts", json=alert | {"caller_name": "Lin Mei", "caller_relationship": "guardian"})
    assert response.status_code == 201, response.text
    phoned = response.json()
    assert (phoned["source"], phoned["caller_name"], phoned["caller_relationship"]) == ("phone", "Lin Mei", "guardian")

    assert api.post("/api/emergency-alerts", json=alert | {"source": "phone", "caller_name": "X",
                                                            "caller_relationship": "self"}, headers=doctor).status_code == 403
    response = api.post("/api/emergency-alerts", json=alert, headers=doctor)
    assert response.status_code == 201, response.text
    raised = response.json()
    assert raised["source"] == "doctor" and raised["caller_name"] is None

    assert api.get(f"/api/emergency-alerts/{phoned['alert_id']}", headers=patient).status_code == 200
    other = headers(settings, Role.patient, patient_id=2)
    assert api.get(f"/api/emergency-alerts/{phoned['alert_id']}", headers=other).status_code == 404
    listed = api.get("/api/emergency-alerts", params={"status": "open", "limit": 200}, headers=doctor)
    assert listed.status_code == 200 and raised["alert_id"] in {a["alert_id"] for a in listed.json()["items"]}

    for created in (phoned, raised):
        response = api.patch(f"/api/emergency-alerts/{created['alert_id']}", json={"status": "resolved"})
        assert response.status_code == 200 and response.json()["status"] == "resolved", response.text
    assert api.patch(f"/api/emergency-alerts/{raised['alert_id']}", json={"status": "cancelled"}).status_code == 409


def test_fr_v3_home_visit_hours_name_one_doctor_per_car(stack):
    """ADM-002: home-visit hours name the car, and a car carries one doctor at a time. Team update 2026-12-20:
    regular hours are a whole time window, and each becomes one slot."""
    settings, engine, _, api, _ = stack
    with engine.begin() as conn:   # two doctors and a car of their own, so the seed's hours don't matter
        specialty, clinic = conn.execute(text(
            "SELECT specialty_code, clinic_id FROM doctor ORDER BY doctor_id LIMIT 1")).one()
        first, second = (conn.execute(text("""
            INSERT INTO doctor (full_name, license_no, specialty_code, clinic_id, practice_area_id)
            VALUES (:name, :name || to_char(clock_timestamp(), 'HH24MISSUS'), :specialty, :clinic, NULL)
            RETURNING doctor_id"""), {"name": f"ADM-002 doctor {k}", "specialty": specialty, "clinic": clinic}).scalar_one()
            for k in (1, 2))
        car = conn.execute(text("""
            INSERT INTO patrol_car (plate_number, vehicle_model, status)
            VALUES ('ADM2-' || to_char(clock_timestamp(), 'HH24MISSUS'), 'test van', 'idle') RETURNING patrol_car_id
        """)).scalar_one()
    weekday = 3
    hours = {"day_of_week": weekday, "start_time": "08:30", "end_time": "12:00",
             "setting": "home_visit", "patrol_car_id": car}
    assert api.post(f"/api/doctors/{first}/availabilities",
                    json=hours | {"patrol_car_id": None}).status_code == 422
    response = api.post(f"/api/doctors/{first}/availabilities", json=hours | {"start_time": "09:00"})
    assert response.status_code == 422 and "time window" in response.text, response.text   # not a whole window
    response = api.post(f"/api/doctors/{first}/availabilities", json=hours)
    assert response.status_code == 201, response.text
    created = response.json()
    try:
        assert (created["setting"], created["patrol_car_id"]) == ("home_visit", car)
        response = api.post(f"/api/doctors/{second}/availabilities", json=hours)
        assert response.status_code == 409 and response.json()["code"] == "car_has_doctor", response.text
        with engine.connect() as conn, conn.begin() as transaction:
            generate_slots(conn, settings.tz.key)
            slots = conn.execute(text("""
                SELECT DISTINCT setting, patrol_car_id, (starts_at AT TIME ZONE :tz)::time AS starts,
                       (ends_at AT TIME ZONE :tz)::time AS ends
                  FROM doctor_slot WHERE doctor_id = :d AND extract(dow FROM starts_at AT TIME ZONE :tz) = :dow
            """), {"d": first, "tz": settings.tz.key, "dow": weekday}).all()
            assert [tuple(row) for row in slots] == [("home_visit", car, time(8, 30), time(12, 0))]   # one slot per window
            transaction.rollback()
    finally:
        api.delete(f"/api/doctors/{first}/availabilities/{created['availability_id']}")


# ---------------------------------------------------------------- SY, scheduling RT and GFR-013
def user_of(engine, column, value):
    with engine.connect() as conn:
        return conn.execute(text(f"SELECT user_id FROM app_user WHERE {column} = :v AND is_active"),
                            {"v": value}).scalar_one_or_none()


def notifications_for(api, auth, appointment_id, kind):
    response = api.get("/api/notifications", params={"limit": 200}, headers=auth)
    assert response.status_code == 200, response.text
    return [n for n in response.json()["items"] if n["appointment_id"] == appointment_id and n["kind"] == kind]


def book_home_visit(api, home_request):
    request_id, choice = home_request
    response = api.post("/api/appointments", json={"care_request_id": request_id, **choice})
    assert response.status_code == 201, response.text
    return response.json()


def mailpit(settings, path: str, **params) -> dict:
    """GET the local Mailpit API (the test inbox) and return the JSON."""
    url = f"http://{settings.smtp_host}:8025/api/v1/{path}" + (f"?{urlencode(params)}" if params else "")
    with urlopen(url, timeout=10) as response:
        return json.load(response)


def check_patient_email(settings, engine, note, patient_id):
    """RT-008 email: queued with the notification, a failed send is retried, then it reaches the inbox."""
    with engine.connect() as conn:
        address = conn.execute(text("SELECT email FROM patient WHERE patient_id = :p"), {"p": patient_id}).scalar_one()
        queued = conn.execute(text("SELECT * FROM email_outbox WHERE notification_id = :n"),
                              {"n": note["notification_id"]}).mappings().one()
    assert address and queued["to_address"] == address and queued["status"] == "pending"
    assert "unavailable" in queued["subject"] and "/notifications" in queued["body"]
    assert note["payload"]["proposed_option"]["doctor_name"] in queued["body"]

    def smtp_down(*args, **kwargs):
        raise ConnectionRefusedError("mail server down (test)")

    EmailSender(engine, settings, smtp_factory=smtp_down).process_batch()
    with engine.begin() as conn:
        failed = conn.execute(text("SELECT status, attempts, last_error FROM email_outbox WHERE email_id = :e"),
                              {"e": queued["email_id"]}).one()
        assert failed.status == "failed" and failed.attempts == 1 and "down" in failed.last_error
        conn.execute(text("UPDATE email_outbox SET updated_at = now() - interval '1 minute' WHERE email_id = :e"),
                     {"e": queued["email_id"]})   # skip the 30-second pause before a retry
    assert settings.smtp_host, "the test stack sends to Mailpit"
    while EmailSender(engine, settings).process_batch():
        pass
    with engine.connect() as conn:
        sent = conn.execute(text("SELECT status, attempts, sent_at FROM email_outbox WHERE email_id = :e"),
                            {"e": queued["email_id"]}).one()
    assert sent.status == "sent" and sent.attempts == 2 and sent.sent_at
    inbox = mailpit(settings, "search", query=f'to:"{address}"')
    assert any(m["Subject"] == queued["subject"] for m in inbox["messages"]), inbox


def test_rt_008_012_doctor_unavailable_patient_accepts_alternative(stack, home_request):
    settings, engine, _, api, worker = stack
    booked = book_home_visit(api, home_request)
    doctor_id, patient_id = booked["doctor"]["doctor_id"], booked["patient_id"]
    doctor_user, patient_user = user_of(engine, "doctor_id", doctor_id), user_of(engine, "patient_id", patient_id)
    assert doctor_user and patient_user, "the seed gives every doctor and this patient a login"
    doctor = user_headers(settings, doctor_user, Role.doctor, doctor_id=doctor_id)
    patient = user_headers(settings, patient_user, Role.patient, patient_id=patient_id)
    # team update 2026-12-20: a doctor is unavailable for whole time windows, here the booked one
    window = {"resource_type": "doctor", "resource_id": doctor_id, "reason": "sick leave",
              "starts_at": booked["scheduled_start"], "ends_at": booked["scheduled_end"]}
    assert api.post("/api/resource-unavailabilities", json=window | {"resource_id": doctor_id + 1},
                    headers=doctor).status_code == 403
    part = window | {"ends_at": (datetime.fromisoformat(booked["scheduled_start"]) + timedelta(minutes=40)).isoformat()}
    response = api.post("/api/resource-unavailabilities", json=part, headers=doctor)   # part of a window only
    assert response.status_code == 422 and response.json()["code"] == "not_a_time_window", response.text
    with engine.connect() as conn, conn.begin() as transaction:   # the database refuses it too
        with pytest.raises(Exception, match="resource_unavailability_doctor_window_check"):
            conn.execute(text("INSERT INTO resource_unavailability (doctor_id, starts_at, ends_at, reason, created_by) "
                              "VALUES (:d, :s, :e, 'test', :u)"),
                         {"d": doctor_id, "s": part["starts_at"], "e": part["ends_at"], "u": doctor_user})
        transaction.rollback()
    response = api.post("/api/resource-unavailabilities", json=window, headers=doctor)
    assert response.status_code == 201, response.text
    created = response.json()
    window_id = created["unavailability"]["unavailability_id"]
    new_id = None
    try:
        assert booked["appointment_id"] in {a["appointment_id"] for a in created["affected_appointments"]}
        [note] = notifications_for(api, patient, booked["appointment_id"], "doctor_unavailable")
        assert note["payload"]["needs_choice"] and note["payload"]["proposed_option"], note
        proposed = note["payload"]["proposed_option"]
        assert not (proposed["doctor_id"] == doctor_id
                    and proposed["starts_at"] < window["ends_at"] and proposed["ends_at"] > window["starts_at"])
        check_patient_email(settings, engine, note, patient_id)

        assert api.patch(f"/api/notifications/{note['notification_id']}", json={"response": "accepted"},
                         headers=doctor).status_code == 404   # not the doctor's notification
        response = api.patch(f"/api/notifications/{note['notification_id']}", json={"response": "accepted"}, headers=patient)
        assert response.status_code == 200, response.text
        answered = response.json()
        assert answered["response"] == "accepted" and answered["read_at"]
        new_id = answered["payload"]["new_appointment_id"]
        old = api.get(f"/api/appointments/{booked['appointment_id']}").json()
        new = api.get(f"/api/appointments/{new_id}").json()
        assert old["status"] == "rescheduled" and new["slot_id"] == proposed["slot_id"]
        again = api.patch(f"/api/notifications/{note['notification_id']}", json={"response": "cancelled"}, headers=patient)
        assert again.status_code == 409 and again.json()["code"] == "already_answered"

        changes = api.get("/api/plan-changes", params={"trigger_type": "doctor_unavailable", "limit": 50})
        assert changes.status_code == 200, changes.text
        [logged] = [c for c in changes.json()["items"] if c["trigger_ref"] == f"resource_unavailability:{window_id}"]
        # one notification per affected booking (the window can also catch an adjacent seed booking)
        assert api.get(f"/api/plan-changes/{logged['change_id']}").json()["new_plan"]["patients_notified"] \
            == len(created["affected_appointments"])
        mine = api.get("/api/resource-unavailabilities", headers=doctor).json()["items"]
        assert {w["resource_id"] for w in mine} == {doctor_id}
    finally:
        if new_id:
            api.patch(f"/api/appointments/{new_id}", json={"status": "cancelled"})
        api.patch(f"/api/appointments/{booked['appointment_id']}", json={"status": "cancelled"})
        assert api.delete(f"/api/resource-unavailabilities/{window_id}", headers=doctor).status_code == 204
        drain(worker)


def test_rt_008_doctor_marks_time_windows_as_the_schedule_page_does(stack):
    """Team update 2026-12-20: the doctor's schedule page marks whole time windows (or a whole day) unavailable,
    sending Taipei times as `YYYY-MM-DDTHH:MM:00+08:00`. The window's slot is then not free and cannot be booked;
    making it available again frees it; part of a window is refused."""
    settings, engine, _, api, worker = stack
    day = (datetime.now(settings.tz).date() + timedelta(days=6)).isoformat()
    next_day = (datetime.now(settings.tz).date() + timedelta(days=7)).isoformat()

    def tpe(on: str, hhmm: str) -> str:   # the frontend's tpeIso()
        return f"{on}T{hhmm}:00+08:00"

    with engine.begin() as conn:   # a doctor of their own with both windows at the hospital that day
        specialty, clinic = conn.execute(text(
            "SELECT specialty_code, clinic_id FROM doctor ORDER BY doctor_id LIMIT 1")).one()
        doctor = conn.execute(text("""
            INSERT INTO doctor (full_name, license_no, specialty_code, clinic_id, practice_area_id)
            VALUES ('RT-008 window doctor', 'rt008-' || to_char(clock_timestamp(), 'HH24MISSUS'), :specialty, :clinic, NULL)
            RETURNING doctor_id"""), {"specialty": specialty, "clinic": clinic}).scalar_one()
        slots = {name: conn.execute(text("""
            INSERT INTO doctor_slot (doctor_id, starts_at, ends_at, slot_type, setting)
            VALUES (:d, :s, :e, 'regular', 'hospital') RETURNING slot_id"""),
            {"d": doctor, "s": tpe(day, start), "e": tpe(day, end)}).scalar_one()
            for name, (start, end) in {"morning": ("08:30", "12:00"), "afternoon": ("13:30", "17:00")}.items()}
        patient = conn.execute(text("""
            SELECT p.patient_id FROM patient p WHERE NOT EXISTS (
                SELECT 1 FROM appointment a WHERE a.patient_id = p.patient_id AND a.status IN ('requested', 'confirmed')
                   AND a.scheduled_start < CAST(:e AS timestamptz) AND a.scheduled_end > CAST(:s AS timestamptz))
             ORDER BY p.patient_id LIMIT 1"""), {"s": tpe(day, "08:30"), "e": tpe(day, "12:00")}).scalar_one()
    drain(worker)

    def free() -> dict[str, bool]:
        response = api.get(f"/api/doctors/{doctor}/slots", params={
            "starts_from": tpe(day, "00:00"), "starts_before": tpe(next_day, "00:00"), "free_only": "false"})
        assert response.status_code == 200, response.text
        by_id = {s["slot_id"]: s["is_free"] for s in response.json()}
        return {name: by_id[slot_id] for name, slot_id in slots.items()}

    def mark(start: str, end: str):
        return api.post("/api/resource-unavailabilities", json={
            "resource_type": "doctor", "resource_id": doctor, "reason": "conference", "starts_at": start, "ends_at": end})

    windows = []
    try:
        assert free() == {"morning": True, "afternoon": True}
        for start, end in (("09:00", "12:00"), ("08:30", "11:00"), ("12:00", "13:30")):   # not whole windows
            response = mark(tpe(day, start), tpe(day, end))
            assert response.status_code == 422 and response.json()["code"] == "not_a_time_window", response.text

        response = mark(tpe(day, "08:30"), tpe(day, "12:00"))   # the morning window
        assert response.status_code == 201, response.text
        windows.append(response.json()["unavailability"]["unavailability_id"])
        assert response.json()["affected_appointments"] == []
        assert free() == {"morning": False, "afternoon": True}

        body = {"patient_id": patient, "modality": "Hospital", "specialty_code": specialty, "preferred_doctor_id": doctor,
                "window_start": tpe(day, "08:30"), "window_end": tpe(day, "12:00")}
        response = api.post("/api/care-requests", json=body)
        assert response.status_code == 201, response.text
        response = api.post("/api/appointments", json={"care_request_id": response.json()["request_id"],
                                                       "doctor_id": doctor, "slot_id": slots["morning"]})
        assert response.status_code == 409, response.text   # the doctor is away for that window

        response = mark(tpe(day, "00:00"), tpe(next_day, "00:00"))   # a whole day
        assert response.status_code == 201, response.text
        windows.append(response.json()["unavailability"]["unavailability_id"])
        assert free() == {"morning": False, "afternoon": False}

        for window_id in windows:   # "Available" again
            assert api.delete(f"/api/resource-unavailabilities/{window_id}").status_code == 204
        windows = []
        assert free() == {"morning": True, "afternoon": True}
    finally:
        for window_id in windows:
            api.delete(f"/api/resource-unavailabilities/{window_id}")
        with engine.begin() as conn:
            conn.execute(text("UPDATE care_request SET status = 'cancelled' WHERE preferred_doctor_id = :d AND status = 'open'"),
                         {"d": doctor})
            conn.execute(text("DELETE FROM doctor_slot WHERE doctor_id = :d"), {"d": doctor})
        drain(worker)


def test_rt_009_010_car_unavailable_visits_are_reassigned_or_offered_alternatives(stack, home_request):
    settings, engine, _, api, worker = stack
    booked = book_home_visit(api, home_request)
    car = booked["patrol_car"]["patrol_car_id"]
    with engine.connect() as conn:
        status_before = conn.execute(text("SELECT status FROM patrol_car WHERE patrol_car_id = :c"), {"c": car}).scalar_one()
    start = datetime.fromisoformat(booked["scheduled_start"]) - timedelta(minutes=5)
    window = {"resource_type": "patrol_car", "resource_id": car, "reason": "breakdown",
              "starts_at": start.isoformat(), "ends_at": (start + timedelta(minutes=40)).isoformat()}
    now_window = {**window, "starts_at": datetime.now(UTC).isoformat(),
                  "ends_at": (datetime.now(UTC) + timedelta(minutes=30)).isoformat()}
    windows = []
    try:
        response = api.post("/api/resource-unavailabilities", json=window)
        assert response.status_code == 201, response.text
        windows.append(response.json()["unavailability"]["unavailability_id"])
        assert booked["appointment_id"] in {a["appointment_id"] for a in response.json()["affected_appointments"]}

        response = api.get("/api/reassignment-proposals", params={"patrol_car_id": car})
        assert response.status_code == 200, response.text
        [proposal] = [p for p in response.json() if p["appointment"]["appointment_id"] == booked["appointment_id"]]
        if proposal["reassignable"]:
            target = proposal["candidates"][0]["patrol_car"]["patrol_car_id"]
            assert target != car
            response = api.post("/api/reassignments", json={"appointment_id": booked["appointment_id"],
                                                            "to_patrol_car_id": car})
            assert response.status_code == 409, response.text
            response = api.post("/api/reassignments", json={"appointment_id": booked["appointment_id"],
                                                            "to_patrol_car_id": target})
            assert response.status_code == 201, response.text
            moved = response.json()
            assert moved["appointment"]["patrol_car_id"] == target and moved["from_patrol_car_id"] == car
            if has_roads(engine):   # the receiving car's day is planned again with the visit
                assert moved["to_route"]["patrol_car_id"] == target, moved["to_route"]
            else:                   # no road map loaded: no route can be planned
                assert moved["to_route"] is None and moved["route_note"]
            assert api.get(f"/api/plan-changes/{moved['plan_change_id']}").json()["new_plan"]["patrol_car_id"] == target
        else:
            assert proposal["not_reassignable_reason"]
            patient = user_headers(settings, user_of(engine, "patient_id", booked["patient_id"]), Role.patient,
                                   patient_id=booked["patient_id"])
            [note] = notifications_for(api, patient, booked["appointment_id"], "reassignment")
            assert note["payload"]["needs_choice"]

        response = api.post("/api/resource-unavailabilities", json=now_window)
        assert response.status_code == 201, response.text
        windows.append(response.json()["unavailability"]["unavailability_id"])
        assert api.get(f"/api/patrol-cars/{car}").json()["status"] == "unavailable"
    finally:
        for window_id in windows:
            assert api.delete(f"/api/resource-unavailabilities/{window_id}").status_code == 204
        api.patch(f"/api/appointments/{booked['appointment_id']}", json={"status": "cancelled"})
        with engine.begin() as conn:
            conn.execute(text("UPDATE patrol_car SET status = :s WHERE patrol_car_id = :c"), {"s": status_before, "c": car})
        drain(worker)


def test_gfr_013_emergency_doctor_rides_in_the_dispatched_car(stack):
    settings, engine, graph, api, worker = stack
    with engine.begin() as conn:
        now = conn.execute(text("SELECT now()")).scalar_one()
        busy = "tstzrange(a.scheduled_start, a.scheduled_end) && tstzrange(:s, :e) AND a.status IN ('requested','confirmed')"
        span = {"s": now - timedelta(minutes=15), "e": now + timedelta(hours=1)}
        # a car of its own, so the seed's bookings around "now" (whenever the suite runs) don't matter
        car = conn.execute(text("""
            INSERT INTO patrol_car (plate_number, vehicle_model, status)
            VALUES ('GFR13-' || to_char(clock_timestamp(), 'HH24MISSUS'), 'test van', 'idle') RETURNING patrol_car_id
        """)).scalar_one()
        car_doctor, other_doctor = conn.execute(text(f"""
            SELECT d.doctor_id FROM doctor d JOIN app_user u ON u.doctor_id = d.doctor_id
             WHERE NOT EXISTS (SELECT 1 FROM appointment a WHERE a.doctor_id = d.doctor_id AND {busy})
               AND NOT EXISTS (SELECT 1 FROM resource_unavailability r WHERE r.doctor_id = d.doctor_id
                                 AND tstzrange(r.starts_at, r.ends_at) && tstzrange(:s, :e))
             ORDER BY d.doctor_id LIMIT 2"""), span).scalars()
        location = conn.execute(text(
            "SELECT location_id FROM patient_location WHERE patient_id = 2 AND valid_to IS NULL LIMIT 1")).scalar_one()
        # the car is out on home visits: a home-visit slot puts car_doctor in it now, with one booking
        slot = conn.execute(text("""
            INSERT INTO doctor_slot (doctor_id, starts_at, ends_at, slot_type, setting, patrol_car_id)
            VALUES (:d, :s, :e, 'regular', 'home_visit', :car) RETURNING slot_id"""),
            {"d": car_doctor, "car": car, "s": now - timedelta(minutes=10), "e": now + timedelta(minutes=50)}).scalar_one()
        booking = conn.execute(text("""
            INSERT INTO appointment (patient_id, doctor_id, patrol_car_id, location_id, slot_id, modality,
                                     scheduled_start, scheduled_end, status)
            VALUES (2, :d, :car, :loc, :slot, 'Offline', :s, :e, 'confirmed') RETURNING appointment_id"""),
            {"d": car_doctor, "car": car, "loc": location, "slot": slot,
             "s": now + timedelta(minutes=10), "e": now + timedelta(minutes=25)}).scalar_one()
        # other_doctor is on duty now (on-call hours: regular hours are only the two booking windows), not in a car
        local = now.astimezone(settings.tz)
        hours = conn.execute(text("""
            INSERT INTO doctor_availability (doctor_id, day_of_week, start_time, end_time, slot_type)
            VALUES (:d, :dow, '00:00', '23:59:59', 'emergency') RETURNING availability_id"""),
            {"d": other_doctor, "dow": local.isoweekday() % 7}).scalar_one()
    drain(worker)
    response = api.post("/api/emergency-alerts", json={
        "patient_id": 1, "urgency_level": 1, "description": "Collapsed at home",
        "location_id": location, "caller_name": "Chen Wei", "caller_relationship": "family"})
    assert response.status_code == 201, response.text
    alert_id = response.json()["alert_id"]
    urgent_id = None
    moved = []
    try:
        response = api.get(f"/api/emergency-alerts/{alert_id}/doctor-candidates", params={"patrol_car_id": car})
        assert response.status_code == 200, response.text
        candidates = response.json()["candidates"]
        assert candidates[0]["doctor"]["doctor_id"] == car_doctor and candidates[0]["rides_in_car"]
        # team update 2026-12-20: the car's own home visits are not moved, they stay on its route (RT-007)
        assert booking not in candidates[0]["bookings_to_move"]
        assert other_doctor in {c["doctor"]["doctor_id"] for c in candidates if not c["rides_in_car"]}

        response = api.post(f"/api/emergency-alerts/{alert_id}/doctor-assignment",
                            json={"doctor_id": car_doctor, "patrol_car_id": car})
        assert response.status_code == 201, response.text
        assigned = response.json()
        urgent = assigned["urgent_appointment"]
        urgent_id = urgent["appointment_id"]
        moved = assigned["moved"]
        assert (urgent["doctor"]["doctor_id"], urgent["patrol_car"]["patrol_car_id"], urgent["triage_level"],
                urgent["modality"], urgent["status"]) == (car_doctor, car, 1, "Offline", "confirmed")
        assert booking not in assigned["moved_appointment_ids"]
        assert api.get(f"/api/appointments/{booking}").json()["status"] == "confirmed"
        alert = api.get(f"/api/emergency-alerts/{alert_id}").json()
        assert (alert["status"], alert["assigned_doctor_id"], alert["appointment_id"]) == ("dispatched", car_doctor, urgent_id)
        again = api.post(f"/api/emergency-alerts/{alert_id}/doctor-assignment",
                         json={"doctor_id": other_doctor, "patrol_car_id": car})
        assert again.status_code == 409 and again.json()["code"] == "alert_not_open"

        drain(worker)
        records, _, _ = graph.execute_query(
            "MATCH (:EmergencyAlert {alert_id: $a})-[:ASSIGNED_TO]->(d:Doctor) RETURN d.doctor_id AS d", a=alert_id)
        assert [r["d"] for r in records] == [car_doctor]
        changes = api.get("/api/plan-changes", params={"trigger_type": "alert", "limit": 20}).json()["items"]
        assert any(c["trigger_ref"] == f"emergency_alert:{alert_id}" for c in changes)
    finally:
        for appointment_id in [urgent_id, booking, *[m["replacement_appointment_id"] for m in moved]]:
            if appointment_id:
                api.patch(f"/api/appointments/{appointment_id}", json={"status": "cancelled"})
        api.patch(f"/api/emergency-alerts/{alert_id}", json={"status": "resolved"})
        with engine.begin() as conn:
            conn.execute(text("UPDATE appointment SET slot_id = NULL WHERE slot_id = :s"), {"s": slot})
            conn.execute(text("DELETE FROM doctor_slot WHERE slot_id = :s"), {"s": slot})
            conn.execute(text("DELETE FROM doctor_availability WHERE availability_id = :h"), {"h": hours})
        drain(worker)


# ---------------------------------------------------------------- RT-002 ... RT-007, RT-013 (no road map in the test stack)
def test_rt_002_004_report_list_and_clear_a_traffic_event(stack):
    _, engine, _, api, worker = stack
    response = api.post("/api/traffic-events", json={
        "event_type": "accident", "is_blocked": True, "geometry": {"type": "Point", "coordinates": [120.968, 24.806]},
        "ends_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat()})
    assert response.status_code == 201, response.text
    event = response.json()
    assert (event["source"], event["is_active"], event["is_blocked"]) == ("manual", True, True)
    event_id = event["traffic_event_id"]
    assert api.get(f"/api/traffic-events/{event_id}").json()["event_type"] == "accident"
    active = api.get("/api/traffic-events", params={"limit": 100}).json()["items"]
    assert event_id in {e["traffic_event_id"] for e in active}
    layer = api.get("/api/traffic-impacts").json()
    [feature] = [f for f in layer["features"] if f["properties"]["traffic_event_id"] == event_id]
    # with the road map a reported point is saved as its nearest road segment
    assert feature["geometry"]["type"] == ("LineString" if has_roads(engine) else "Point")
    assert "affected_route_ids" in feature["properties"]
    status = api.get("/api/traffic-feed/status").json()
    assert status["source"] in ("none", "tdx") and status["interval_minutes"] >= 1

    response = api.patch(f"/api/traffic-events/{event_id}", json={"ends_at": datetime.now(UTC).isoformat()})
    assert response.status_code == 200 and response.json()["is_active"] is False
    active = api.get("/api/traffic-events", params={"limit": 100}).json()["items"]
    assert event_id not in {e["traffic_event_id"] for e in active}
    assert api.post("/api/traffic-events", json={
        "event_type": "roadblock", "geometry": {"type": "Point", "coordinates": [120.968, 24.806]},
        "ends_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat()}).status_code == 422
    drain(worker)


@pytest.fixture
def car_with_doctor_now(stack):
    """A test car at patient 2's home, with crew on shift and a test doctor riding in it now (no practice
    area, so booking searches never offer it)."""
    _, engine, _, _, worker = stack
    with engine.begin() as conn:
        now = conn.execute(text("SELECT now()")).scalar_one()
        location = conn.execute(text(
            "SELECT location_id FROM patient_location WHERE patient_id = 2 AND valid_to IS NULL LIMIT 1")).scalar_one()
        car = conn.execute(text("""
            INSERT INTO patrol_car (plate_number, vehicle_model, status, current_geom, last_seen_at)
            SELECT 'RT06-' || to_char(clock_timestamp(), 'HH24MISSUS'), 'test van', 'idle', geom, now()
              FROM location WHERE location_id = :l RETURNING patrol_car_id"""), {"l": location}).scalar_one()
        crew = conn.execute(text(
            "INSERT INTO crew_member (full_name, role) VALUES ('Test Driver', 'driver') RETURNING crew_member_id")).scalar_one()
        conn.execute(text("""
            INSERT INTO car_crew_assignment (patrol_car_id, crew_member_id, shift_start, shift_end)
            VALUES (:c, :m, :s, :e)"""), {"c": car, "m": crew, "s": now - timedelta(hours=1), "e": now + timedelta(hours=3)})
        doctor = conn.execute(text("""
            INSERT INTO doctor (full_name, license_no, specialty_code, clinic_id)
            VALUES ('Test Doctor', 'RT06-' || to_char(clock_timestamp(), 'HH24MISSUS'), 'GEN',
                    (SELECT min(clinic_id) FROM clinic)) RETURNING doctor_id""")).scalar_one()
        slot = conn.execute(text("""
            INSERT INTO doctor_slot (doctor_id, starts_at, ends_at, slot_type, setting, patrol_car_id)
            VALUES (:d, :s, :e, 'regular', 'home_visit', :c) RETURNING slot_id"""),
            {"d": doctor, "c": car, "s": now - timedelta(minutes=10), "e": now + timedelta(hours=1)}).scalar_one()
    drain(worker)
    yield {"car": car, "crew": crew, "doctor": doctor, "location": location}
    with engine.begin() as conn:
        conn.execute(text("UPDATE patrol_car SET status = 'unavailable' WHERE patrol_car_id = :c"), {"c": car})
        conn.execute(text("DELETE FROM doctor_slot WHERE slot_id = :s"), {"s": slot})
    drain(worker)


def test_rt_006_007_dispatch_proposes_cars_with_a_doctor_and_crew_follows_it(stack, car_with_doctor_now):
    settings, _, _, api, worker = stack
    car, crew = car_with_doctor_now["car"], car_with_doctor_now["crew"]
    response = api.post("/api/emergency-alerts", json={
        "patient_id": 2, "urgency_level": 1, "description": "Chest pain at home",
        "location_id": car_with_doctor_now["location"], "caller_name": "Wang Li", "caller_relationship": "family"})
    assert response.status_code == 201, response.text
    alert_id = response.json()["alert_id"]
    try:
        response = api.post(f"/api/emergency-alerts/{alert_id}/dispatches", json={"max_candidates": 3})
        assert response.status_code == 201, response.text
        proposals = response.json()
        assert 1 <= len(proposals) <= 3 and [p["proposal_rank"] for p in proposals] == list(range(1, len(proposals) + 1))
        first = proposals[0]
        assert first["patrol_car"]["patrol_car_id"] == car and first["doctor_id"] == car_with_doctor_now["doctor"]
        assert all(p["doctor_id"] is not None for p in proposals[:1]) and first["est_minutes"] <= 1

        crew_auth = user_headers(settings, 1, Role.crew, crew_member_id=crew)
        assert api.patch(f"/api/dispatches/{first['dispatch_id']}", json={"status": "confirmed"},
                         headers=crew_auth).status_code == 403
        response = api.patch(f"/api/dispatches/{first['dispatch_id']}", json={"status": "confirmed"})
        assert response.status_code == 200, response.text
        confirmed = response.json()
        assert confirmed["dispatch"]["status"] == "confirmed" and confirmed["plan_change_id"]
        if has_roads(stack[1]):   # RT-007: a new route version with the emergency as the first stop
            assert confirmed["route"]["reason"] == "emergency", confirmed["route"]
            assert [s["alert_id"] for s in confirmed["route"]["stops"] if s["alert_id"]][:1] == [alert_id]
        else:
            assert confirmed["route"] is None   # no road map loaded: no route can be planned
        assert api.get(f"/api/emergency-alerts/{alert_id}").json()["status"] == "dispatched"
        assert api.get(f"/api/patrol-cars/{car}").json()["status"] == "en_route"
        statuses = {d["dispatch_id"]: d["status"] for d in api.get(f"/api/emergency-alerts/{alert_id}/dispatches").json()}
        assert statuses[first["dispatch_id"]] == "confirmed"
        assert all(s == "rejected" for d, s in statuses.items() if d != first["dispatch_id"])
        again = api.post(f"/api/emergency-alerts/{alert_id}/dispatches", json={})
        assert again.status_code == 409

        view = api.get(f"/api/dispatches/{first['dispatch_id']}", headers=crew_auth)
        assert view.status_code == 200, view.text
        assert view.json()["urgency_level"] == 1 and view.json()["contact_phone"]
        assert "description" not in view.json()   # minimum data only
        assert api.get(f"/api/dispatches/{first['dispatch_id']}",
                       headers=user_headers(settings, 1, Role.crew, crew_member_id=1)).status_code == 404
        for step in ("acknowledged", "completed"):
            response = api.patch(f"/api/dispatches/{first['dispatch_id']}", json={"status": step}, headers=crew_auth)
            assert response.status_code == 200, response.text
        assert api.patch(f"/api/dispatches/{first['dispatch_id']}", json={"status": "confirmed"}).status_code == 409
    finally:
        api.patch(f"/api/emergency-alerts/{alert_id}", json={"status": "resolved"})
        drain(worker)


def test_rt_013_car_positions_for_the_live_map(stack, car_with_doctor_now):
    settings, _, _, api, worker = stack
    car, crew = car_with_doctor_now["car"], car_with_doctor_now["crew"]
    point = {"type": "Point", "coordinates": [120.9701, 24.8012]}
    crew_auth = user_headers(settings, 1, Role.crew, crew_member_id=crew)
    response = api.put(f"/api/patrol-cars/{car}/position", json={"geometry": point, "status": "en_route"},
                       headers=crew_auth)
    assert response.status_code == 204, response.text
    other_crew = user_headers(settings, 1, Role.crew, crew_member_id=1)
    assert api.put(f"/api/patrol-cars/{car}/position", json={"geometry": point}, headers=other_crew).status_code == 403
    layer = api.get("/api/patrol-car-positions").json()
    [feature] = [f for f in layer["features"] if f["properties"]["patrol_car_id"] == car]
    assert feature["geometry"]["coordinates"] == point["coordinates"]
    assert feature["properties"]["status"] == "en_route" and feature["properties"]["last_seen_at"]
    drain(worker)


# ---------------------------------------------------------------- SD-003 and RT-003 on the real road map
def has_roads(engine) -> bool:
    with engine.connect() as conn:
        return conn.execute(text("SELECT to_regclass('ways') IS NOT NULL")).scalar_one()


@pytest.fixture
def roads(stack):
    """Skip unless db/roads/hsinchu_roads.sql was loaded before the seed (run_gfr_integration.ps1 -Roads)."""
    if not has_roads(stack[1]):
        pytest.skip("No road network: build db/roads/hsinchu_roads.sql and run with -Roads")


def test_sd_003_plan_a_car_day_on_real_roads(stack, roads):
    settings, engine, _, api, worker = stack
    with engine.connect() as conn:
        visit = conn.execute(text("""
            SELECT a.appointment_id, (a.scheduled_start AT TIME ZONE :tz)::date AS day, ar.area_id
              FROM appointment a JOIN location l ON l.location_id = a.location_id
              JOIN area ar ON ar.area_type = 'patrol' AND ST_Covers(ar.geom, l.geom)
             WHERE a.appointment_id = :id ORDER BY ar.area_id LIMIT 1"""),
            {"id": route_demo_visit(engine), "tz": settings.app_timezone}).one()
    body = {"route_date": visit.day.isoformat(), "area_id": visit.area_id, "patrol_car_id": 1}
    response = api.post("/api/routes", json=body)
    assert response.status_code == 201, response.text
    route = response.json()
    assert route["reason"] == "planned" and route["is_active"]
    visits = [s for s in route["stops"] if s["appointment_id"]]
    assert visit.appointment_id in {s["appointment_id"] for s in visits}
    assert visits and all(s["reachable"] for s in visits) and not route["unreachable"]
    assert all("stop_type" not in s and "trip_id" not in s for s in route["stops"])   # FR v4: no pickups
    etas = [datetime.fromisoformat(s["eta"]) for s in route["stops"] if s["eta"]]
    assert etas == sorted(etas)
    assert route["geometry"]["type"] == "LineString" and len(route["geometry"]["coordinates"]) > 2
    assert route["distance_km"] > 0 and route["est_minutes"] > 0

    again = api.post("/api/routes", json=body)   # planning again makes a new version
    assert again.status_code == 201, again.text
    assert (again.json()["version"], again.json()["supersedes_route_id"]) == (route["version"] + 1, route["route_id"])
    assert api.get(f"/api/routes/{route['route_id']}").json()["is_active"] is False
    drain(worker)


def test_rt_003_blocked_road_replans_only_the_routes_on_it(stack, roads):
    settings, engine, _, api, worker = stack
    today = {"tz": settings.app_timezone}
    with engine.connect() as conn:
        target = conn.execute(text("""
            SELECT r.route_id, r.patrol_car_id
              FROM route r
              JOIN route_stop s ON s.route_id = r.route_id AND s.arrived_at IS NULL AND s.reachable
              JOIN appointment a ON a.appointment_id = s.appointment_id
                   AND a.status IN ('requested', 'confirmed') AND a.scheduled_end > now() + interval '30 minutes'
             WHERE r.is_active AND r.route_date = (now() AT TIME ZONE :tz)::date AND r.geom IS NOT NULL
             GROUP BY r.route_id, r.patrol_car_id ORDER BY count(*) DESC, r.route_id LIMIT 1"""), today).one_or_none()
        if target is None:
            pytest.skip("No route has visits left today (the seed's visits end in the afternoon)")
        # a road segment the route drives along, near the middle of the route
        road = conn.execute(text("""
            SELECT ST_X(e.mid) AS lon, ST_Y(e.mid) AS lat
              FROM route r,
                   LATERAL (SELECT ST_LineInterpolatePoint(w.the_geom, 0.5) AS mid, w.length_m
                              FROM ways w WHERE ST_DWithin(w.the_geom, r.geom, 0.00005)) AS e
             WHERE r.route_id = :r AND e.length_m > 50 AND ST_DWithin(r.geom, e.mid, 0.000005)
             ORDER BY abs(ST_LineLocatePoint(r.geom, e.mid) - 0.5) LIMIT 1"""), {"r": target.route_id}).one()
        active_before = set(conn.execute(text(
            "SELECT route_id FROM route WHERE is_active AND route_date = (now() AT TIME ZONE :tz)::date"), today).scalars())

    response = api.post("/api/traffic-events", json={
        "event_type": "roadblock", "is_blocked": True,
        "geometry": {"type": "Point", "coordinates": [road.lon, road.lat]},
        "ends_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat()})
    assert response.status_code == 201, response.text
    event_id = response.json()["traffic_event_id"]
    try:   # the re-plan runs as a background task after the answer; TestClient waits for it
        changes = api.get("/api/plan-changes", params={"trigger_type": "traffic", "limit": 100}).json()["items"]
        replanned = {c["old_plan"]["route_id"]: c["new_plan"]["route_id"] for c in changes
                     if c["trigger_ref"] == f"traffic_event:{event_id}"}
        assert target.route_id in replanned, changes
        new = api.get(f"/api/routes/{replanned[target.route_id]}").json()
        assert (new["reason"], new["is_active"], new["supersedes_route_id"]) == ("traffic", True, target.route_id)
        with engine.connect() as conn:
            for old_id in replanned:   # every re-planned route used the blocked road
                assert conn.execute(text("""
                    SELECT ST_DWithin(r.geom, e.geom, 0.00031) FROM route r, traffic_event e
                     WHERE r.route_id = :r AND e.traffic_event_id = :e"""), {"r": old_id, "e": event_id}).scalar_one(), old_id
            still_active = set(conn.execute(text(
                "SELECT route_id FROM route WHERE is_active AND route_id = ANY(:ids)"), {"ids": list(active_before)}).scalars())
        assert still_active == active_before - set(replanned)   # the other routes were left alone
    finally:
        api.patch(f"/api/traffic-events/{event_id}", json={"ends_at": datetime.now(UTC).isoformat()})
        drain(worker)
