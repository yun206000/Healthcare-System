"""PostgreSQL repository for `appointment`.

Requirements: GFR-011, GFR-009, ADM-001, SD-003

Team update 2026-12-20: a booking holds a time window (one regular doctor slot), shared by up to
10 hospital + remote appointments or 5 home visits. The database limits each window and keeps the
queue numbers (`check_window_capacity`, `renumber_window_queue` triggers); a full window raises
SQLSTATE P0001, which `database_errors` turns into 409.
"""

from collections.abc import Collection, Mapping
from datetime import datetime
from typing import Any

from sqlalchemy import Row, text

from app.repositories.postgres.base import PostgresRepository
from app.repositories.postgres.sql import fetch_page, update_row
from app.schemas.enums import Modality

# One appointment with its doctor, car and location (flat; the service nests them).
APPOINTMENT_SELECT = """
SELECT a.appointment_id, a.patient_id, a.doctor_id, a.patrol_car_id, a.location_id, a.slot_id, a.care_request_id,
       a.modality, a.scheduled_start, a.scheduled_end, a.triage_level, a.status, a.updated_at,
       a.scheduled_end >= now() AS not_ended,  -- RD-008: uploads only until the appointment ends
       to_jsonb(a) ->> 'video_link' AS video_link,  -- NULL until the column exists (v2 before the video-link migration)
       a.time_window, a.queue_number,
       -- "Now serving": the lowest number still waiting in the same doctor's window (same queue kind)
       (SELECT min(w.queue_number) FROM appointment w
         WHERE w.doctor_id = a.doctor_id AND w.time_window = a.time_window
           AND (w.scheduled_start AT TIME ZONE 'Asia/Taipei')::date = (a.scheduled_start AT TIME ZONE 'Asia/Taipei')::date
           AND (w.modality = 'Offline') = (a.modality = 'Offline')
           AND w.status IN ('requested', 'confirmed') AND w.queue_number IS NOT NULL) AS now_serving,
       -- home visits: the planned arrival on the car's active route (the same ETA as the live map)
       (SELECT rs.eta FROM route_stop rs JOIN route r ON r.route_id = rs.route_id AND r.is_active
         WHERE rs.appointment_id = a.appointment_id AND rs.reachable
         ORDER BY r.route_id DESC LIMIT 1) AS eta,
       EXISTS (SELECT 1 FROM diagnosis dg WHERE dg.appointment_id = a.appointment_id) AS has_diagnosis,
       d.full_name AS doctor_name, d.specialty_code, sp.name AS specialty_name,
       c.plate_number, c.status AS car_status,
       l.address, l.location_type, ST_AsGeoJSON(l.geom)::json AS geometry, l.updated_at AS location_updated_at
  FROM appointment a
  JOIN doctor d ON d.doctor_id = a.doctor_id
  JOIN specialty sp ON sp.specialty_code = d.specialty_code
  JOIN location l ON l.location_id = a.location_id
  LEFT JOIN patrol_car c ON c.patrol_car_id = a.patrol_car_id"""

# Doctor "Today" and patient pages: by day, then morning before afternoon, then queue number
QUEUE_ORDER = """(a.scheduled_start AT TIME ZONE 'Asia/Taipei')::date,
       CASE a.time_window WHEN 'morning' THEN 0 WHEN 'afternoon' THEN 1 ELSE 2 END,
       a.queue_number NULLS LAST, a.scheduled_start, a.appointment_id"""

ACTIVE = "('requested', 'confirmed')"   # statuses that hold the doctor's and the car's time


class AppointmentRepository(PostgresRepository):
    """Data access only: no business rules, no commits (the service owns the transaction)."""

    def get(self, appointment_id: int, *, for_update: bool = False) -> Row | None:
        lock = " FOR UPDATE OF a" if for_update else ""
        return self.session.execute(
            text(f"{APPOINTMENT_SELECT} WHERE a.appointment_id = :id{lock}"), {"id": appointment_id}
        ).one_or_none()

    def video_links(self, appointment_ids: Collection[int]) -> dict[int, str]:
        """RD-002: the hospital system's video-call links of these appointments (only remote ones have one)."""
        if not appointment_ids:
            return {}
        rows = self.session.execute(
            text(
                "SELECT appointment_id, video_link FROM appointment"
                " WHERE appointment_id = ANY (:ids) AND video_link IS NOT NULL"
            ),
            {"ids": list(appointment_ids)},
        )
        return {row.appointment_id: row.video_link for row in rows}

    def doctor_has_patient(self, doctor_id: int, patient_id: int) -> bool:
        """SY-002 row rule: a doctor sees the records of patients they have appointments with or treated."""
        return bool(
            self.session.execute(
                text(
                    "SELECT EXISTS (SELECT 1 FROM appointment WHERE doctor_id = :doctor_id AND patient_id = :patient_id"
                    "               AND status <> 'cancelled')"
                    " OR EXISTS (SELECT 1 FROM diagnosis WHERE doctor_id = :doctor_id AND patient_id = :patient_id)"
                ),
                {"doctor_id": doctor_id, "patient_id": patient_id},
            ).scalar_one()
        )

    def graph_visibility(self, scope: Mapping[str, int]) -> dict[str, list[int]]:
        """IDs for the same appointment scopes used by booking and detail reads."""
        patient_id = scope.get("patient_id")
        doctor_id = scope.get("doctor_id")
        crew_member_id = scope.get("crew_member_id")
        row = self.session.execute(text("""
            WITH visible AS (
                SELECT a.appointment_id, a.patient_id, a.patrol_car_id, a.location_id
                FROM appointment AS a
                WHERE a.patient_id = CAST(:patient AS int) OR a.doctor_id = CAST(:doctor AS int)
                   OR EXISTS (
                       SELECT 1 FROM car_crew_assignment AS shift
                       WHERE shift.crew_member_id = CAST(:crew AS int)
                         AND shift.patrol_car_id = a.patrol_car_id
                         AND shift.shift_start <= a.scheduled_start AND shift.shift_end >= a.scheduled_end
                   )
            )
            SELECT ARRAY(SELECT appointment_id FROM visible) AS appointments,
                   ARRAY(SELECT patient_id FROM visible UNION SELECT CAST(:patient AS int)
                         WHERE CAST(:patient AS int) IS NOT NULL) AS patients,
                   ARRAY(SELECT patrol_car_id FROM visible WHERE patrol_car_id IS NOT NULL
                         UNION SELECT patrol_car_id FROM car_crew_assignment
                         WHERE crew_member_id = CAST(:crew AS int) AND now() >= shift_start AND now() < shift_end) AS cars,
                   ARRAY(SELECT location_id FROM visible UNION SELECT location_id FROM patient_location
                         WHERE patient_id = CAST(:patient AS int)) AS locations,
                   ARRAY(SELECT alert_id FROM emergency_alert WHERE patient_id = CAST(:patient AS int)) AS alerts
        """), {"patient": patient_id, "doctor": doctor_id, "crew": crew_member_id}).one()
        return {
            "Appointment": row.appointments, "Patient": row.patients, "PatrolCar": row.cars,
            "Location": row.locations, "EmergencyAlert": row.alerts,
            "CrewMember": [crew_member_id] if crew_member_id is not None else [],
            "Route": [], "Unavailability": [],
        }

    def search(
        self,
        day_start: datetime | None,
        day_end: datetime | None,
        area_id: int | None,
        patient_id: int | None,
        doctor_id: int | None,
        patrol_car_id: int | None,
        modality: str | None,
        status: str | None,
        limit: int,
        offset: int,
        *,
        crew_member_id: int | None = None,
        hide_cancelled: bool = False,
    ) -> tuple[list[Row], int]:
        where, params = [], {}
        if hide_cancelled:   # e.g. the New diagnosis tab: no cancelled or replaced bookings
            where.append("a.status NOT IN ('cancelled', 'rescheduled')")
        if crew_member_id is not None:
            where.append("""EXISTS (
                SELECT 1 FROM car_crew_assignment AS shift
                WHERE shift.crew_member_id = :crew_member_id
                  AND shift.patrol_car_id = a.patrol_car_id
                  AND tstzrange(shift.shift_start, shift.shift_end) && tstzrange(a.scheduled_start, a.scheduled_end)
            )""")
            params["crew_member_id"] = crew_member_id
        if day_start is not None and day_end is not None:
            where.append("a.scheduled_start >= :day_start AND a.scheduled_start < :day_end")
            params.update(day_start=day_start, day_end=day_end)
        if area_id is not None:
            where.append("EXISTS (SELECT 1 FROM area ar WHERE ar.area_id = :area_id AND ST_Covers(ar.geom, l.geom))")
            params["area_id"] = area_id
        for column, value in (
            ("a.patient_id", patient_id), ("a.doctor_id", doctor_id), ("a.patrol_car_id", patrol_car_id),
            ("a.modality", modality), ("a.status", status),
        ):
            if value is not None:
                key = column.split(".")[1]
                where.append(f"{column} = :{key}")
                params[key] = value
        return fetch_page(
            self.session, APPOINTMENT_SELECT, where, params, QUEUE_ORDER, limit, offset
        )

    def insert(self, values: Mapping[str, Any]) -> int:
        columns = list(values)
        return self.session.execute(
            text(
                f"INSERT INTO appointment ({', '.join(columns)}) VALUES ({', '.join(':' + c for c in columns)}) "
                "RETURNING appointment_id"
            ),
            values,
        ).scalar_one()

    def update(self, appointment_id: int, values: Mapping[str, Any]) -> bool:
        return update_row(
            self.session, "appointment", "appointment_id", appointment_id, values, "appointment_id"
        ) is not None

    def list_for_day(self, start: datetime, end: datetime, area_id: int | None) -> list[Row]:
        rows, _ = self.search(start, end, area_id, None, None, None, None, None, 10_000, 0)
        return rows

    def overlapping(
        self, resource_column: str, resource_id: int, start: datetime, end: datetime, except_id: int | None = None
    ) -> list[Row]:
        """Active appointments of a doctor or car (`resource_column`) that overlap [start, end) (GFR-009)."""
        assert resource_column in ("doctor_id", "patrol_car_id", "patient_id")
        return list(
            self.session.execute(
                text(
                    f"SELECT appointment_id, scheduled_start, scheduled_end FROM appointment "
                    f"WHERE {resource_column} = :rid AND status IN {ACTIVE} "
                    "AND tstzrange(scheduled_start, scheduled_end) && tstzrange(:s, :e) "
                    "AND appointment_id IS DISTINCT FROM :except_id"
                ),
                {"rid": resource_id, "s": start, "e": end, "except_id": except_id},
            ).all()
        )

    def visits_for_route(
        self, patrol_car_id: int, day_start: datetime, day_end: datetime, area_id: int, ids: list[int] | None
    ) -> list[Row]:
        """Home visits to plan (SD-003): the car's active appointments that day inside the area,
        or exactly `ids` if given. Columns: appointment_id, location_id, lon, lat, scheduled_start, scheduled_end,
        triage_level (RT-007 orders by urgency), doctor_id, patient_id, slot_id, time_window, status."""
        if ids:
            where, params = "a.appointment_id = ANY(CAST(:ids AS int[]))", {"ids": ids}
        else:
            where = (
                f"a.patrol_car_id = :car AND a.status IN {ACTIVE} "
                "AND a.scheduled_start >= :s AND a.scheduled_start < :e "
                "AND EXISTS (SELECT 1 FROM area ar WHERE ar.area_id = :area AND ST_Covers(ar.geom, l.geom))"
            )
            params = {"car": patrol_car_id, "s": day_start, "e": day_end, "area": area_id}
        return list(
            self.session.execute(
                text(
                    "SELECT a.appointment_id, a.location_id, ST_X(l.geom) AS lon, ST_Y(l.geom) AS lat, "
                    "       a.scheduled_start, a.scheduled_end, a.triage_level, a.doctor_id, a.patient_id, a.slot_id, "
                    "       a.time_window, a.status "
                    "  FROM appointment a JOIN location l ON l.location_id = a.location_id "
                    f" WHERE {where} ORDER BY a.scheduled_start"
                ),
                params,
            ).all()
        )

    def car_visit_ids(self, patrol_car_id: int, day_start: datetime, day_end: datetime) -> list[int]:
        """The car's active booked home visits that day, in any area (RT-003, RT-007). Urgent visits
        (GFR-013, no slot) are left out: the route shows them as the alert's stop."""
        return list(self.session.execute(
            text(f"SELECT appointment_id FROM appointment WHERE patrol_car_id = :car AND status IN {ACTIVE} "
                 "AND slot_id IS NOT NULL AND scheduled_start >= :s AND scheduled_start < :e ORDER BY scheduled_start"),
            {"car": patrol_car_id, "s": day_start, "e": day_end},
        ).scalars())

    def home_visits_in_area(self, area_id: int, start: datetime, end: datetime) -> list[Row]:
        """Active home visits whose place lies in the area and whose time overlaps [start, end) (SD-006)."""
        return list(
            self.session.execute(
                text(
                    "SELECT a.appointment_id, a.patient_id, a.doctor_id, a.patrol_car_id, a.location_id, a.modality, "
                    "       a.scheduled_start, a.scheduled_end, a.status "
                    "  FROM appointment a JOIN location l ON l.location_id = a.location_id "
                    "  JOIN area ar ON ar.area_id = :area AND ST_Covers(ar.geom, l.geom) "
                    f" WHERE a.modality = :modality AND a.status IN {ACTIVE} "
                    "   AND tstzrange(a.scheduled_start, a.scheduled_end) && tstzrange(:s, :e) "
                    " ORDER BY a.scheduled_start"
                ),
                {"area": area_id, "s": start, "e": end, "modality": Modality.offline.value},
            ).all()
        )

    # ------------------------------------------------------------ queue numbers (team update 2026-12-20)
    def window_group(self, doctor_id: int, day_start: datetime, day_end: datetime, time_window: str) -> list[Row]:
        """The home visits of one doctor's window that keep a place in the queue (booked, confirmed, done),
        urgent visits included. Columns: appointment_id, status, queue_number, slot_id."""
        return list(self.session.execute(text("""
            SELECT appointment_id, status, queue_number, slot_id FROM appointment
             WHERE doctor_id = :d AND time_window = :w AND modality = 'Offline'
               AND scheduled_start >= :s AND scheduled_start < :e
               AND status IN ('requested', 'confirmed', 'done')
             ORDER BY queue_number NULLS LAST, appointment_id
        """), {"d": doctor_id, "w": time_window, "s": day_start, "e": day_end}).all())

    def set_queue_numbers(self, numbers: Mapping[int, int | None]) -> None:
        """Write queue numbers (home visits, from the route order). Only changed rows are updated."""
        for appointment_id, number in numbers.items():
            self.session.execute(text(
                "UPDATE appointment SET queue_number = :q, updated_at = now() "
                "WHERE appointment_id = :id AND queue_number IS DISTINCT FROM :q"
            ), {"id": appointment_id, "q": number})

    def mark_done(self, appointment_id: int) -> bool:
        """A signed diagnosis closes its appointment: the queue moves on to the next number."""
        return self.session.execute(text(
            "UPDATE appointment SET status = 'done', updated_at = now() "
            "WHERE appointment_id = :id AND status IN ('requested', 'confirmed') RETURNING appointment_id"
        ), {"id": appointment_id}).first() is not None
