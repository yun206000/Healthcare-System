"""PostgreSQL repository for `doctor`, `specialty`, `doctor_availability`, `doctor_slot`.

Requirements: ADM-002, GFR-001, GFR-007

`doctor_slot` rows are generated for the next 14 days from `doctor_availability` (worker
job). Team update 2026-12-20: a regular slot is one whole time window, shared by up to 10 hospital +
remote appointments or 5 home visits; "free" means a place is left in it.
"""

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from sqlalchemy import Row, text

from app.repositories.postgres.base import PostgresRepository
from app.repositories.postgres.sql import delete_row, fetch_page, get_row, insert_row, update_row
from app.core.timewindows import HOME_VISIT_CAPACITY, HOSPITAL_CAPACITY
from app.schemas.enums import slot_setting

# places in one window of slot `s` and places taken (bookings that keep their place: booked, confirmed, done)
SLOT_CAPACITY = f"CASE WHEN s.setting = 'home_visit' THEN {HOME_VISIT_CAPACITY} ELSE {HOSPITAL_CAPACITY} END"
SLOT_TAKEN = ("(SELECT count(*) FROM appointment t WHERE t.slot_id = s.slot_id "
              "AND t.status IN ('requested', 'confirmed', 'done') "
              "AND t.appointment_id IS DISTINCT FROM CAST(:excluded_appointment_id AS bigint))")

DOCTOR_COLUMNS = (
    "doctor_id, full_name, license_no, specialty_code, phone, email, clinic_id, practice_area_id, updated_at"
)
SPECIALTY_COLUMNS = "specialty_code, name, required_equipment_type, updated_at"
AVAILABILITY_COLUMNS = (
    "availability_id, doctor_id, day_of_week, start_time, end_time, slot_type, setting, patrol_car_id, updated_at"
)


class DoctorRepository(PostgresRepository):
    """Data access only: no business rules, no commits (the service owns the transaction)."""

    # ------------------------------------------------------------ doctors
    def display_names(self, doctor_ids: set[int], *, patient_id: int | None = None) -> dict[int, str]:
        if not doctor_ids:
            return {}
        rows = self.session.execute(text("""
            SELECT d.doctor_id, d.full_name FROM doctor AS d WHERE d.doctor_id = ANY(:ids)
              AND (CAST(:patient_id AS int) IS NULL OR EXISTS (
                  SELECT 1 FROM appointment a WHERE a.doctor_id = d.doctor_id AND a.patient_id = :patient_id
              ))
        """), {"ids": sorted(doctor_ids), "patient_id": patient_id})
        return {doctor_id: name for doctor_id, name in rows}

    def get(self, doctor_id: int) -> Row | None:
        return get_row(self.session, f"SELECT {DOCTOR_COLUMNS} FROM doctor", "doctor_id", doctor_id)

    def search(
        self,
        specialty_code: str | None,
        clinic_id: int | None,
        practice_area_id: int | None,
        limit: int,
        offset: int,
    ) -> tuple[list[Row], int]:
        where, params = [], {}
        for column, value in (
            ("specialty_code", specialty_code),
            ("clinic_id", clinic_id),
            ("practice_area_id", practice_area_id),
        ):
            if value is not None:
                where.append(f"{column} = :{column}")
                params[column] = value
        return fetch_page(self.session, f"SELECT {DOCTOR_COLUMNS} FROM doctor", where, params, "doctor_id", limit, offset)

    def create(self, values: Mapping[str, Any]) -> Row:
        return insert_row(self.session, "doctor", values, DOCTOR_COLUMNS)

    def update(self, doctor_id: int, values: Mapping[str, Any]) -> Row | None:
        return update_row(self.session, "doctor", "doctor_id", doctor_id, values, DOCTOR_COLUMNS)

    # ------------------------------------------------------------ specialties
    def list_specialties(self) -> list[Row]:
        return list(self.session.execute(text(f"SELECT {SPECIALTY_COLUMNS} FROM specialty ORDER BY specialty_code")).all())

    def create_specialty(self, values: Mapping[str, Any]) -> Row:
        return insert_row(self.session, "specialty", values, SPECIALTY_COLUMNS)

    # ------------------------------------------------------------ weekly availability
    def list_availabilities(self, doctor_id: int) -> list[Row]:
        return list(
            self.session.execute(
                text(
                    f"SELECT {AVAILABILITY_COLUMNS} FROM doctor_availability WHERE doctor_id = :d "
                    "ORDER BY day_of_week, start_time"
                ),
                {"d": doctor_id},
            ).all()
        )

    def availability_overlaps(self, doctor_id: int, day_of_week: int, start_time: Any, end_time: Any) -> bool:
        return self.session.execute(
            text(
                "SELECT EXISTS (SELECT 1 FROM doctor_availability WHERE doctor_id = :d AND day_of_week = :dow "
                "AND start_time < :end_time AND end_time > :start_time)"
            ),
            {"d": doctor_id, "dow": day_of_week, "start_time": start_time, "end_time": end_time},
        ).scalar_one()

    def car_hours_overlap(self, patrol_car_id: int, doctor_id: int, day_of_week: int, start_time: Any, end_time: Any) -> bool:
        """Another doctor already rides in this car during part of these weekly hours (GFR-009)."""
        return self.session.execute(
            text(
                "SELECT EXISTS (SELECT 1 FROM doctor_availability WHERE patrol_car_id = :car AND doctor_id <> :d "
                "AND day_of_week = :dow AND start_time < :end_time AND end_time > :start_time)"
            ),
            {"car": patrol_car_id, "d": doctor_id, "dow": day_of_week, "start_time": start_time, "end_time": end_time},
        ).scalar_one()

    def add_availability(self, doctor_id: int, values: Mapping[str, Any]) -> Row:
        return insert_row(self.session, "doctor_availability", {**values, "doctor_id": doctor_id}, AVAILABILITY_COLUMNS)

    def delete_availability(self, doctor_id: int, availability_id: int) -> bool:
        return delete_row(
            self.session, "doctor_availability", "availability_id", availability_id, "doctor_id = :d", d=doctor_id
        )

    # ------------------------------------------------------------ slots
    def slots(self, doctor_id: int, starts_from: datetime, starts_before: datetime, free_only: bool) -> list[Row]:
        """The doctor's slots in the range, with places (`capacity`, `booked`) and `is_free` = a place is left,
        no other booking of the doctor overlaps it (e.g. an urgent visit) and no unavailability window
        overlaps it (GFR-009)."""
        rows = self.session.execute(
            text(f"""
                SELECT s.slot_id, s.doctor_id, s.starts_at, s.ends_at, s.slot_type, s.setting, s.patrol_car_id,
                       CASE WHEN s.slot_type = 'regular' THEN time_window_of(s.starts_at) END AS time_window,
                       {SLOT_CAPACITY} AS capacity, {SLOT_TAKEN} AS booked,
                       {SLOT_TAKEN} < {SLOT_CAPACITY}
                   AND NOT EXISTS (SELECT 1 FROM appointment a WHERE a.doctor_id = s.doctor_id
                                     AND a.slot_id IS DISTINCT FROM s.slot_id
                                     AND a.status IN ('requested', 'confirmed')
                                     AND tstzrange(a.scheduled_start, a.scheduled_end) && tstzrange(s.starts_at, s.ends_at))
                   AND NOT EXISTS (SELECT 1 FROM resource_unavailability u WHERE u.doctor_id = s.doctor_id
                                     AND tstzrange(u.starts_at, u.ends_at) && tstzrange(s.starts_at, s.ends_at)) AS is_free
                  FROM doctor_slot s
                 WHERE s.doctor_id = :d AND s.starts_at >= :f AND s.starts_at < :b ORDER BY s.starts_at"""),
            {"d": doctor_id, "f": starts_from, "b": starts_before, "excluded_appointment_id": None},
        ).all()
        return [r for r in rows if r.is_free] if free_only else list(rows)

    def window_bookings(self, slot_id: int, *, excluded_appointment_id: int | None = None) -> int:
        """Places taken in the slot's window: bookings that keep their place (booked, confirmed, done)."""
        return self.session.execute(text(f"SELECT {SLOT_TAKEN} FROM doctor_slot s WHERE s.slot_id = :slot"),
                                    {"slot": slot_id, "excluded_appointment_id": excluded_appointment_id}).scalar_one()

    def get_slot(self, slot_id: int) -> Row | None:
        return self.session.execute(
            text(
                "SELECT slot_id, doctor_id, starts_at, ends_at, slot_type, setting, patrol_car_id "
                "FROM doctor_slot WHERE slot_id = :id"
            ),
            {"id": slot_id},
        ).one_or_none()

    def lock_bookable_slot(
        self, slot_id: int, doctor_id: int, location_id: int, starts_from: datetime, ends_before: datetime,
        *, home_visit: bool = True,
    ) -> Row | None:
        """Lock a regular slot in the setting the visit needs. Only a home visit also needs a doctor
        practising in the area that covers the visit location (GFR-007). The slot row is locked FOR UPDATE:
        bookings of one window wait for each other (the capacity trigger locks the same row)."""
        area_join, locked = (
            "JOIN area AS a ON a.area_id = d.practice_area_id "
            "JOIN location AS l ON l.location_id = :location AND ST_Covers(a.geom, l.geom)",
            "d, sp, a, l",
        ) if home_visit else ("", "d, sp")
        return self.session.execute(text(f"""
            SELECT s.slot_id, s.doctor_id, s.starts_at, s.ends_at, s.setting, s.patrol_car_id,
                   sp.required_equipment_type
            FROM doctor_slot AS s
            JOIN doctor AS d ON d.doctor_id = s.doctor_id
            JOIN specialty AS sp ON sp.specialty_code = d.specialty_code
            {area_join}
            WHERE s.slot_id = :slot AND s.doctor_id = :doctor AND s.slot_type = 'regular'
              AND s.starts_at >= :starts_from AND s.ends_at <= :ends_before
              AND (s.setting IS NULL OR s.setting = :setting)
            FOR UPDATE OF s FOR SHARE OF {locked}
        """), {"slot": slot_id, "doctor": doctor_id, "location": location_id,
                 "starts_from": starts_from, "ends_before": ends_before,
                 "setting": slot_setting(home_visit)}).one_or_none()

    def free_regular_slots_for_request(
        self, slot_ids: list[int], patient_id: int, *, excluded_appointment_id: int | None = None,
    ) -> dict[int, Row]:
        if not slot_ids:
            return {}
        # a place left in the window; the doctor has no other booking then (an urgent visit, another slot);
        # the patient has no booking in an overlapping window (one place per patient per window)
        rows = self.session.execute(text(f"""
            SELECT s.slot_id, s.doctor_id, s.starts_at, s.ends_at
            FROM doctor_slot AS s
            WHERE s.slot_id = ANY(:slot_ids) AND s.slot_type = 'regular'
              AND {SLOT_TAKEN} < {SLOT_CAPACITY}
              AND NOT EXISTS (
                  SELECT 1 FROM appointment AS a
                  WHERE a.status IN ('requested', 'confirmed')
                    AND a.appointment_id IS DISTINCT FROM CAST(:excluded_appointment_id AS bigint)
                    AND ((a.doctor_id = s.doctor_id AND a.slot_id IS DISTINCT FROM s.slot_id)
                         OR a.patient_id = :patient_id)
                    AND a.scheduled_start < s.ends_at AND a.scheduled_end > s.starts_at
              )
              AND NOT EXISTS (
                  SELECT 1 FROM resource_unavailability AS u
                  WHERE u.doctor_id = s.doctor_id AND u.starts_at < s.ends_at AND u.ends_at > s.starts_at
              )
        """), {"slot_ids": slot_ids, "patient_id": patient_id,
                 "excluded_appointment_id": excluded_appointment_id})
        return {row.slot_id: row for row in rows}

    def get_visit_slot(self, slot_id: int) -> Row | None:
        return self.session.execute(text("""
            SELECT s.slot_id, s.doctor_id, s.starts_at, s.ends_at, s.setting, s.patrol_car_id,
                   sp.required_equipment_type
            FROM doctor_slot AS s
            JOIN doctor AS d ON d.doctor_id = s.doctor_id
            JOIN specialty AS sp ON sp.specialty_code = d.specialty_code
            WHERE s.slot_id = :id
        """), {"id": slot_id}).one_or_none()

    def free_slots(self, doctor_id: int, starts_from: datetime, starts_before: datetime) -> list[Row]:
        return self.slots(doctor_id, starts_from, starts_before, free_only=True)

    # ------------------------------------------------------------ doctors and patrol cars (RT-010, GFR-013)
    def required_equipment(self, doctor_id: int) -> str | None:
        """Equipment type a visit of this doctor's specialty needs in the car (GFR-008)."""
        return self.session.execute(text("""
            SELECT sp.required_equipment_type FROM doctor AS d
            JOIN specialty AS sp ON sp.specialty_code = d.specialty_code WHERE d.doctor_id = :d
        """), {"d": doctor_id}).scalar_one_or_none()

    def other_doctor_in_car(self, patrol_car_id: int, doctor_id: int, start: datetime, end: datetime) -> bool:
        """Does another doctor ride in the car during [start, end)? (one doctor per car, ADM-002)"""
        return self.session.execute(text("""
            SELECT EXISTS (SELECT 1 FROM doctor_slot
                            WHERE patrol_car_id = :car AND doctor_id <> :d
                              AND starts_at < :e AND ends_at > :s)
        """), {"car": patrol_car_id, "d": doctor_id, "s": start, "e": end}).scalar_one()

    def move_slot_to_car(self, slot_id: int, patrol_car_id: int) -> None:
        """The doctor moves with the visit to the receiving car (RT-010). Only home-visit slots name a car."""
        self.session.execute(text("""
            UPDATE doctor_slot SET patrol_car_id = :car, updated_at = now()
             WHERE slot_id = :id AND setting = 'home_visit'
        """), {"id": slot_id, "car": patrol_car_id})

    def doctor_in_car(self, patrol_car_id: int, start: datetime, end: datetime) -> int | None:
        """The doctor riding in the car during [start, end), from the home-visit slots (GFR-013)."""
        return self.session.execute(text("""
            SELECT doctor_id FROM doctor_slot
             WHERE patrol_car_id = :car AND starts_at < :e AND ends_at > :s
             ORDER BY starts_at LIMIT 1
        """), {"car": patrol_car_id, "s": start, "e": end}).scalar_one_or_none()

    def on_duty(self, day_of_week: int, local_time, start: datetime, end: datetime,
                specialty_code: str | None, include_doctor_id: int | None = None,
                patrol_car_id: int | None = None) -> list[Row]:
        """GFR-013 candidates: doctors whose weekly hours cover the local time (or `include_doctor_id`,
        the doctor riding in the car), not unavailable in [start, end), with the active bookings they
        have in [start, end) (these would be moved). Home visits in `patrol_car_id` itself are not moved:
        they stay on the car's route after the emergency stop (RT-007, team update 2026-12-20)."""
        return list(self.session.execute(text("""
            SELECT d.doctor_id, d.full_name, d.specialty_code,
                   coalesce((SELECT array_agg(a.appointment_id ORDER BY a.scheduled_start) FROM appointment AS a
                              WHERE a.doctor_id = d.doctor_id AND a.status IN ('requested', 'confirmed')
                                AND a.patrol_car_id IS DISTINCT FROM CAST(:car AS int)
                                AND tstzrange(a.scheduled_start, a.scheduled_end) && tstzrange(:s, :e)),
                            '{}') AS bookings
              FROM doctor AS d
             WHERE (d.doctor_id = CAST(:include AS int)
                    OR EXISTS (SELECT 1 FROM doctor_availability AS av
                                WHERE av.doctor_id = d.doctor_id AND av.day_of_week = :dow
                                  AND av.start_time <= :t AND av.end_time > :t))
               AND NOT EXISTS (SELECT 1 FROM resource_unavailability AS u
                                WHERE u.doctor_id = d.doctor_id
                                  AND tstzrange(u.starts_at, u.ends_at) && tstzrange(:s, :e))
               AND (CAST(:spec AS text) IS NULL OR d.specialty_code = :spec
                    OR d.doctor_id = CAST(:include AS int))
             ORDER BY d.doctor_id
        """), {"dow": day_of_week, "t": local_time, "s": start, "e": end, "spec": specialty_code,
               "include": include_doctor_id, "car": patrol_car_id}).all())

    def free_car_slot_at(self, patrol_car_id: int, specialty_code: str, location_id: int,
                         start: datetime, end: datetime) -> Row | None:
        """RT-007: a regular home-visit slot covering [start, end) with a place left, of a doctor with this
        specialty who rides in the car then, practises in the area of the visit (GFR-007), is not unavailable
        and has no other booking then. Columns: slot_id, doctor_id."""
        return self.session.execute(text(f"""
            SELECT s.slot_id, s.doctor_id FROM doctor_slot AS s
              JOIN doctor AS d ON d.doctor_id = s.doctor_id AND d.specialty_code = :spec
              JOIN area AS a ON a.area_id = d.practice_area_id
              JOIN location AS l ON l.location_id = :loc AND ST_Covers(a.geom, l.geom)
             WHERE s.patrol_car_id = :car AND s.setting = 'home_visit' AND s.slot_type = 'regular'
               AND s.starts_at <= :s AND s.ends_at >= :e
               AND {SLOT_TAKEN} < {SLOT_CAPACITY}
               AND NOT EXISTS (SELECT 1 FROM appointment AS a
                                WHERE a.doctor_id = s.doctor_id AND a.status IN ('requested', 'confirmed')
                                  AND a.slot_id IS DISTINCT FROM s.slot_id
                                  AND tstzrange(a.scheduled_start, a.scheduled_end) && tstzrange(:s, :e))
               AND NOT EXISTS (SELECT 1 FROM resource_unavailability AS u
                                WHERE u.doctor_id = s.doctor_id AND tstzrange(u.starts_at, u.ends_at) && tstzrange(:s, :e))
             ORDER BY s.starts_at LIMIT 1
        """), {"car": patrol_car_id, "spec": specialty_code, "loc": location_id, "s": start, "e": end,
               "excluded_appointment_id": None}).one_or_none()
