"""Neo4j read queries for scheduling options (GFR-007 ... GFR-010).

Starting point: the GFR-010 sketch at the end of `design/graph_schema.cypher`.
All queries run in READ transactions (`app.core.graph.read_session`).

GFR-007 (FR v4): every request needs a slot in the setting of its modality (`home_visit` for home
visits, `hospital` for remote diagnosis; slots without a setting are v2 data and fit both). Only a
home visit also needs a doctor who practises in the patient's area.

Team update 2026-12-20: a regular TimeSlot is a whole time window shared by up to 10 hospital + remote
appointments or 5 home visits, so a slot stays a candidate while places are left. PostgreSQL re-checks
the same rule when booking (GFR-009, GFR-011).
"""

from datetime import datetime
from typing import Any

from neo4j import Driver

from app.core.graph import read_session
from app.core.timewindows import HOME_VISIT_CAPACITY, HOSPITAL_CAPACITY
from app.schemas.enums import slot_setting


DOCTOR_SLOT_SCOPE = """
MATCH (p:Patient {patient_id: $patient_id})
OPTIONAL MATCH (selected:Location {location_id: $location_id})
OPTIONAL MATCH (p)-[home:LIVES_AT]->(primary:Location)
WHERE $location_id IS NULL AND home.is_primary AND home.valid_to IS NULL
WITH p, coalesce(selected, primary) AS location,
     datetime({datetime: datetime($window_start), timezone: 'UTC'}) AS window_start,
     datetime({datetime: datetime($window_end), timezone: 'UTC'}) AS window_end
MATCH (d:Doctor)-[:HAS_SPECIALTY]->(sp:Specialty), (d)-[:WORKS_AT]->(c:Clinic)
WHERE $specialty_code IS NULL OR sp.specialty_code = $specialty_code
OPTIONAL MATCH (location)-[:IN_AREA]->(area:Area)<-[:PRACTICES_IN]-(d)
WITH p, location, area, d, sp, c, window_start, window_end
WHERE area IS NOT NULL OR NOT $home_visit
MATCH (d)-[:HAS_SLOT]->(s:TimeSlot {slot_type: 'regular'})
WHERE ($slot_id IS NULL OR s.slot_id = $slot_id) AND (s.setting IS NULL OR s.setting = $setting)
WITH DISTINCT p, area, d, sp, c, s, window_start, window_end,
     CASE WHEN s.starts_at IS NOT NULL THEN datetime({datetime: s.starts_at, timezone: 'UTC'}) END AS starts_at,
     CASE WHEN s.ends_at IS NOT NULL THEN datetime({datetime: s.ends_at, timezone: 'UTC'}) END AS ends_at
WHERE starts_at >= window_start - duration({days: $search_days})
  AND ends_at <= window_end + duration({days: $search_days})
"""

DOCTOR_CANDIDATES = DOCTOR_SLOT_SCOPE + """
  AND NOT EXISTS {
      MATCH (d)-[:HAS_UNAVAILABILITY]->(u:Unavailability)
      WHERE CASE WHEN u.starts_at IS NOT NULL AND u.ends_at IS NOT NULL THEN
          datetime({datetime: u.starts_at, timezone: 'UTC'}) < ends_at
          AND datetime({datetime: u.ends_at, timezone: 'UTC'}) > starts_at
      END
  }
  AND NOT EXISTS {
      MATCH (a:Appointment)-[:`WITH`]->(d)
      WHERE a.status IN ['requested', 'confirmed']
        AND ($excluded_appointment_id IS NULL OR a.appointment_id <> $excluded_appointment_id)
        AND NOT (a)-[:USES]->(s)
        AND CASE WHEN a.scheduled_start IS NOT NULL AND a.scheduled_end IS NOT NULL THEN
            datetime({datetime: a.scheduled_start, timezone: 'UTC'}) < ends_at
            AND datetime({datetime: a.scheduled_end, timezone: 'UTC'}) > starts_at
        END
  }
  AND COUNT {
      MATCH (a:Appointment)-[:USES]->(s)
      WHERE a.status IN ['requested', 'confirmed', 'done']
        AND ($excluded_appointment_id IS NULL OR a.appointment_id <> $excluded_appointment_id)
  } < CASE WHEN s.setting = 'home_visit' THEN __HOME_CAP__ ELSE __HOSP_CAP__ END
  AND NOT EXISTS {
      MATCH (a:Appointment)-[:FOR]->(p)
      WHERE a.status IN ['requested', 'confirmed']
        AND ($excluded_appointment_id IS NULL OR a.appointment_id <> $excluded_appointment_id)
        AND CASE WHEN a.scheduled_start IS NOT NULL AND a.scheduled_end IS NOT NULL THEN
            datetime({datetime: a.scheduled_start, timezone: 'UTC'}) < ends_at
            AND datetime({datetime: a.scheduled_end, timezone: 'UTC'}) > starts_at
        END
  }
WITH p, d, sp, c, s, starts_at,
     starts_at >= window_start AND ends_at <= window_end AS fits_requested_window,
     EXISTS { MATCH (d)-[:TREATED]->(p) } AS previous_doctor,
     coalesce(d.doctor_id = $preferred_doctor_id, false) AS preferred_doctor,
     CASE WHEN starts_at < window_start THEN window_start.epochMillis - starts_at.epochMillis ELSE 0 END
       + CASE WHEN ends_at > window_end THEN ends_at.epochMillis - window_end.epochMillis ELSE 0 END AS distance
ORDER BY fits_requested_window DESC, distance, previous_doctor DESC, preferred_doctor DESC,
         starts_at, d.doctor_id, s.slot_id
RETURN {doctor_id: d.doctor_id, full_name: d.full_name, specialty_code: sp.specialty_code} AS doctor,
       c.clinic_id AS clinic_id,
       {slot_id: s.slot_id, doctor_id: d.doctor_id, starts_at: toString(s.starts_at),
        ends_at: toString(s.ends_at), slot_type: s.slot_type, setting: s.setting,
        patrol_car_id: COLLECT { MATCH (s)-[:IN_CAR]->(car:PatrolCar) RETURN car.patrol_car_id }[0],
        is_free: true} AS slot,
       fits_requested_window, previous_doctor
"""

DOCTOR_CANDIDATES = DOCTOR_CANDIDATES.replace("__HOME_CAP__", str(HOME_VISIT_CAPACITY)).replace(
    "__HOSP_CAP__", str(HOSPITAL_CAPACITY))

PROJECTED_DOCTOR_KEYS = DOCTOR_SLOT_SCOPE + """
OPTIONAL MATCH (d)-[treated:TREATED]->(p)
RETURN ['doctor:' + toString(d.doctor_id),
        'specialty:' + sp.specialty_code, 'clinic:' + toString(c.clinic_id),
        'doctor_slot:' + toString(s.slot_id),
        'diagnosis_pair:' + toString(d.doctor_id) + ':' + toString(p.patient_id)]
       + CASE WHEN area IS NULL THEN [] ELSE ['area:' + toString(area.area_id)] END AS base_keys,
       coalesce(treated.diagnosis_ids, []) AS diagnosis_ids,
       COLLECT {
           MATCH (d)-[:HAS_UNAVAILABILITY]->(u:Unavailability)
           WHERE u.starts_at < ends_at AND u.ends_at > starts_at
           RETURN 'resource_unavailability:' + toString(u.unavailability_id)
       } AS unavailability_keys,
       COLLECT {
           UNWIND [d, s, p] AS resource
           MATCH (a:Appointment)-[:`WITH`|USES|FOR]->(resource)
           WHERE a.status IN ['requested', 'confirmed'] AND
                 (resource = s OR (a.scheduled_start < ends_at AND a.scheduled_end > starts_at))
           RETURN DISTINCT 'appointment:' + toString(a.appointment_id)
       } AS appointment_keys
"""

PATROL_CAR_CANDIDATES = """
MATCH (:Location {location_id: $location_id})-[:IN_AREA]->(:Area)<-[schedule:COVERS]-(car:PatrolCar)
WHERE schedule.coverage_type = 'routine' AND schedule.day_of_week = $weekday
  AND schedule.start_time <= localtime($starts_at) AND schedule.end_time >= localtime($ends_at)
  AND EXISTS { MATCH (car)-[:STAFFED_BY]->(:CrewMember) }
  AND ($required_equipment_type IS NULL OR EXISTS {
      MATCH (car)-[:CARRIES]->(equipment:Equipment)
      WHERE equipment.equipment_type = $required_equipment_type
  })
RETURN DISTINCT schedule.patrol_schedule_id AS schedule_id
"""


class SchedulingGraphRepository:
    def __init__(self, driver: Driver, database: str | None) -> None:
        self._driver = driver
        self._database = database

    def doctor_candidates(
        self, patient_id: int, window_start: datetime, window_end: datetime, specialty_code: str | None,
        preferred_doctor_id: int | None, search_days: int, *, location_id: int | None = None,
        excluded_appointment_id: int | None = None, slot_id: int | None = None, home_visit: bool = True,
    ) -> list[dict[str, Any]]:
        """Find free doctor/slot pairs in the right setting (and, for home visits, area) near the window."""
        with read_session(self._driver, self._database) as session:
            return session.run(
                DOCTOR_CANDIDATES,
                patient_id=patient_id,
                location_id=location_id,
                home_visit=home_visit,
                setting=slot_setting(home_visit),
                window_start=window_start.isoformat(),
                window_end=window_end.isoformat(),
                specialty_code=specialty_code,
                preferred_doctor_id=preferred_doctor_id,
                search_days=search_days,
                excluded_appointment_id=excluded_appointment_id,
                slot_id=slot_id,
            ).data()

    def projected_doctor_keys(
        self, patient_id: int, location_id: int, specialty_code: str | None,
        window_start: datetime, window_end: datetime, search_days: int, slot_id: int | None,
        *, home_visit: bool = True,
    ) -> set[str]:
        """Find records that can affect candidates through their previously synced links."""
        with read_session(self._driver, self._database) as session:
            rows = session.run(
                PROJECTED_DOCTOR_KEYS,
                patient_id=patient_id, location_id=location_id, specialty_code=specialty_code,
                window_start=window_start.isoformat(), window_end=window_end.isoformat(),
                search_days=search_days, slot_id=slot_id,
                home_visit=home_visit, setting=slot_setting(home_visit),
            )
            keys = set()
            for row in rows:
                keys.update(row["base_keys"], row["unavailability_keys"], row["appointment_keys"])
                keys.update(f"diagnosis:{diagnosis_id}" for diagnosis_id in row["diagnosis_ids"])
            return keys

    def patrol_car_candidates(
        self, location_id: int, local_start: datetime, local_end: datetime, required_equipment_type: str | None
    ) -> list[int]:
        """Find routine coverage schedules connected to the stop, crew and equipment."""
        with read_session(self._driver, self._database) as session:
            records = session.run(
                PATROL_CAR_CANDIDATES,
                location_id=location_id,
                weekday=local_start.isoweekday() % 7,
                starts_at=local_start.time().isoformat(),
                ends_at=local_end.time().isoformat(),
                required_equipment_type=required_equipment_type,
            )
            return [record["schedule_id"] for record in records]
