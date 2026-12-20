"""Generate the next 14 local calendar days of doctor slots (GFR-001).

Each slot copies the setting of its weekly hours (hospital or home_visit) and, for home visits,
the patrol car the doctor rides in (ADM-002). A car carries one doctor at a time: a slot that
would put a second doctor in the same car is skipped (the admin API rejects such hours).

Team update 2026-12-20: regular hours are whole time windows (morning 08:30-12:00, afternoon
13:30-17:00) and each becomes ONE slot that several patients share (10 hospital + remote, 5 home
visits). Emergency (on-call) hours are still cut into 30-minute slots.
"""

import logging

from sqlalchemy import Connection, text

from app.core.config import Settings
from app.core.database import create_db_engine

log = logging.getLogger(__name__)
SLOT_MINUTES = 30
HORIZON_DAYS = 14


def generate_slots(connection: Connection, timezone: str) -> int:
    return connection.execute(text("""
        WITH local_days AS (
            SELECT (now() AT TIME ZONE :timezone)::date + day_offset AS day
            FROM generate_series(0, :last_day) AS days(day_offset)
        ),
        candidates AS (
            SELECT DISTINCT ON (availability.doctor_id, local_start)
                   availability.doctor_id, local_start, local_end, availability.slot_type,
                   availability.setting, availability.patrol_car_id
            FROM local_days
            JOIN doctor_availability AS availability
              ON availability.day_of_week = EXTRACT(DOW FROM local_days.day)
            CROSS JOIN LATERAL (
                SELECT local_start, CASE WHEN availability.slot_type = 'regular'
                                         THEN local_days.day + availability.end_time   -- one slot per window
                                         ELSE local_start + make_interval(mins => :minutes) END AS local_end
                  FROM generate_series(
                      local_days.day + availability.start_time,
                      local_days.day + availability.end_time - make_interval(mins => :minutes),
                      CASE WHEN availability.slot_type = 'regular'
                           THEN availability.end_time - availability.start_time   -- a single step
                           ELSE make_interval(mins => :minutes) END
                  ) AS steps(local_start)
            ) AS slots
            ORDER BY availability.doctor_id, local_start,
                     (availability.slot_type = 'emergency') DESC, availability.availability_id
        ),
        timed AS (
            SELECT doctor_id, slot_type, setting, patrol_car_id,
                   local_start AT TIME ZONE :timezone AS starts_at,
                   local_end AT TIME ZONE :timezone AS ends_at,
                   row_number() OVER (PARTITION BY patrol_car_id, local_start ORDER BY doctor_id) AS car_rank
            FROM candidates
        ),
        inserted AS (
            INSERT INTO doctor_slot (doctor_id, starts_at, ends_at, slot_type, setting, patrol_car_id)
            SELECT doctor_id, starts_at, ends_at, slot_type, setting, patrol_car_id
            FROM timed
            WHERE starts_at >= now() AND ends_at > starts_at
              AND (patrol_car_id IS NULL OR (car_rank = 1 AND NOT EXISTS (
                  SELECT 1 FROM doctor_slot AS taken
                  WHERE taken.patrol_car_id = timed.patrol_car_id
                    AND (taken.doctor_id, taken.starts_at) IS DISTINCT FROM (timed.doctor_id, timed.starts_at)
                    AND taken.starts_at < timed.ends_at AND taken.ends_at > timed.starts_at
              )))
            ORDER BY doctor_id, starts_at
            ON CONFLICT (doctor_id, starts_at) DO NOTHING
            RETURNING slot_id
        )
        SELECT count(*) FROM inserted
    """), {"timezone": timezone, "last_day": HORIZON_DAYS - 1, "minutes": SLOT_MINUTES}).scalar_one()


def run(settings: Settings) -> None:
    engine = create_db_engine(settings)
    try:
        with engine.begin() as connection:
            count = generate_slots(connection, settings.tz.key)
        log.info("slot_generation: inserted %d slots", count)
    finally:
        engine.dispose()
