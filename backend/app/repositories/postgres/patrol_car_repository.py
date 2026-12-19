"""PostgreSQL repository for `patrol_car`, `car_equipment`.

Requirements: ADM-002, RT-013, GFR-008

`current_geom` / `last_seen_at` are written with the database clock (SY-004).
"""

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from sqlalchemy import Row, text

from app.repositories.postgres.base import PostgresRepository
from app.repositories.postgres.sql import delete_row, fetch_page, get_row, insert_row, update_row

CAR_COLUMNS = (
    "patrol_car_id, plate_number, vehicle_model, status, ST_AsGeoJSON(current_geom)::json AS current_position, "
    "last_seen_at, depot_location_id, updated_at"
)
# car_equipment joined with its equipment row (flat; the service nests `equipment`).
CAR_EQUIPMENT_SELECT = (
    "SELECT ce.car_equipment_id, ce.patrol_car_id, ce.quantity, ce.expiration_date, ce.status, ce.updated_at, "
    "e.equipment_id, e.name, e.equipment_type, e.description, e.updated_at AS equipment_updated_at "
    "FROM car_equipment ce JOIN equipment e ON e.equipment_id = ce.equipment_id"
)


class PatrolCarRepository(PostgresRepository):
    """Data access only: no business rules, no commits (the service owns the transaction)."""

    # ------------------------------------------------------------ patrol cars
    def get(self, patrol_car_id: int) -> Row | None:
        return get_row(self.session, f"SELECT {CAR_COLUMNS} FROM patrol_car", "patrol_car_id", patrol_car_id)

    def search(self, status: str | None, limit: int, offset: int) -> tuple[list[Row], int]:
        where, params = [], {}
        if status:
            where.append("status = :status")
            params["status"] = status
        return fetch_page(
            self.session, f"SELECT {CAR_COLUMNS} FROM patrol_car", where, params, "patrol_car_id", limit, offset
        )

    def create(self, values: Mapping[str, Any]) -> Row:
        return insert_row(self.session, "patrol_car", values, CAR_COLUMNS)

    def update(self, patrol_car_id: int, values: Mapping[str, Any]) -> Row | None:
        return update_row(self.session, "patrol_car", "patrol_car_id", patrol_car_id, values, CAR_COLUMNS)

    def origin(self, patrol_car_id: int) -> Row | None:
        """Where the car starts from: its last GPS position, else its depot.

        Columns: lon, lat (NULL if neither is known), depot_location_id, from_gps.
        """
        return self.session.execute(
            text(
                "SELECT ST_X(coalesce(c.current_geom, l.geom)) AS lon, ST_Y(coalesce(c.current_geom, l.geom)) AS lat, "
                "       c.depot_location_id, (c.current_geom IS NOT NULL) AS from_gps "
                "  FROM patrol_car c LEFT JOIN location l ON l.location_id = c.depot_location_id "
                " WHERE c.patrol_car_id = :id"
            ),
            {"id": patrol_car_id},
        ).one_or_none()

    def depot(self, patrol_car_id: int) -> Row | None:
        """The car's depot location: location_id, lon, lat (None if the car has no depot)."""
        return self.session.execute(
            text(
                "SELECT l.location_id, ST_X(l.geom) AS lon, ST_Y(l.geom) AS lat "
                "  FROM patrol_car c JOIN location l ON l.location_id = c.depot_location_id WHERE c.patrol_car_id = :id"
            ),
            {"id": patrol_car_id},
        ).one_or_none()

    def first_shift_start(self, patrol_car_id: int, day_of_week: int):
        """Earliest routine schedule start of the car on that weekday (local TIME), or None."""
        return self.session.execute(
            text(
                "SELECT min(start_time) FROM patrol_schedule "
                "WHERE patrol_car_id = :id AND day_of_week = :dow AND coverage_type = 'routine'"
            ),
            {"id": patrol_car_id, "dow": day_of_week},
        ).scalar_one()

    def update_position(self, patrol_car_id: int, lon: float, lat: float, status: str | None) -> bool:
        """RT-013: last GPS position (database clock, SY-004) and optionally the status."""
        return self.session.execute(text("""
            UPDATE patrol_car SET current_geom = ST_SetSRID(ST_MakePoint(:lon, :lat), 4326), last_seen_at = now(),
                   status = coalesce(CAST(:status AS text), status), updated_at = now()
             WHERE patrol_car_id = :id
        """), {"id": patrol_car_id, "lon": lon, "lat": lat, "status": status}).rowcount > 0

    def positions(self, route_date) -> list[Row]:
        """RT-013 map layer: cars with a known position, and their active route that day."""
        return list(self.session.execute(text("""
            SELECT p.patrol_car_id, p.plate_number, p.status, p.last_seen_at,
                   ST_AsGeoJSON(p.current_geom)::json AS geometry,
                   (SELECT r.route_id FROM route r WHERE r.patrol_car_id = p.patrol_car_id AND r.route_date = :d
                       AND r.is_active) AS active_route_id
              FROM patrol_car AS p WHERE p.current_geom IS NOT NULL ORDER BY p.patrol_car_id
        """), {"d": route_date}).all())

    def available_for_visit(
        self, schedule_ids: list[int] | None, location_id: int, local_start: datetime, local_end: datetime,
        required_equipment_type: str | None, *, excluded_appointment_id: int | None = None,
        patrol_car_id: int | None = None,
    ) -> list[Row]:
        """Validate graph candidates against current resource commitments and rank by distance.

        Team update 2026-12-20: a car visits several patients in one time window. Bookings in a window slot of
        the doctor riding in the car then (and their route stops) do not make the car busy: the window's
        capacity limits them. Other bookings, open emergency stops and the car's own unavailability do."""
        if schedule_ids == [] or local_start.date() != local_end.date():
            return []
        return self.session.execute(
            text("""
                SELECT p.patrol_car_id, p.plate_number, p.status, schedule.area_id,
                       schedule.patrol_schedule_id, crew.members AS crew_on_shift,
                       ST_Distance(
                           COALESCE(CASE WHEN NOT ST_IsEmpty(p.current_geom) THEN p.current_geom END, depot.geom)::geography,
                           visit.geom::geography
                       ) AS distance_m
                FROM patrol_schedule AS schedule
                JOIN patrol_car AS p ON p.patrol_car_id = schedule.patrol_car_id
                JOIN area AS service_area ON service_area.area_id = schedule.area_id
                JOIN location AS visit ON visit.location_id = :location_id
                LEFT JOIN location AS depot ON depot.location_id = p.depot_location_id
                CROSS JOIN LATERAL (
                    SELECT jsonb_agg(jsonb_build_object('crew_member_id', c.crew_member_id,
                                                       'full_name', c.full_name, 'role', c.role)
                                     ORDER BY c.crew_member_id) AS members
                    FROM car_crew_assignment AS shift
                    JOIN crew_member AS c ON c.crew_member_id = shift.crew_member_id
                    WHERE shift.patrol_car_id = p.patrol_car_id AND c.status = 'active'
                      AND shift.shift_start <= :starts_at AND shift.shift_end >= :ends_at
                      AND NOT EXISTS (
                          SELECT 1 FROM resource_unavailability AS unavailable
                          WHERE unavailable.crew_member_id = c.crew_member_id
                            AND unavailable.starts_at < :ends_at AND unavailable.ends_at > :starts_at
                      )
                ) AS crew
                WHERE (CAST(:schedule_ids AS integer[]) IS NULL OR schedule.patrol_schedule_id = ANY(CAST(:schedule_ids AS integer[])))
                  AND (CAST(:patrol_car_id AS integer) IS NULL OR p.patrol_car_id = :patrol_car_id)
                  AND schedule.coverage_type = 'routine' AND schedule.day_of_week = :weekday
                  AND schedule.start_time <= :local_start AND schedule.end_time >= :local_end
                  AND ST_Covers(service_area.geom, visit.geom)
                  AND p.status <> 'unavailable' AND crew.members IS NOT NULL
                  AND (CAST(:equipment_type AS text) IS NULL OR EXISTS (
                      SELECT 1 FROM car_equipment AS loadout
                      JOIN equipment AS e ON e.equipment_id = loadout.equipment_id
                      WHERE loadout.patrol_car_id = p.patrol_car_id AND e.equipment_type = :equipment_type
                        AND loadout.status = 'ok' AND loadout.quantity > 0
                        AND (loadout.expiration_date IS NULL OR loadout.expiration_date >= :local_date)
                  ))
                  AND NOT EXISTS (
                      SELECT 1 FROM resource_unavailability AS unavailable
                      WHERE unavailable.patrol_car_id = p.patrol_car_id
                        AND unavailable.starts_at < :ends_at AND unavailable.ends_at > :starts_at
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM appointment AS booking
                      WHERE booking.patrol_car_id = p.patrol_car_id AND booking.status IN ('requested', 'confirmed')
                        AND booking.appointment_id IS DISTINCT FROM CAST(:excluded_appointment_id AS bigint)
                        AND booking.scheduled_start < :ends_at AND booking.scheduled_end > :starts_at
                        AND NOT EXISTS (SELECT 1 FROM doctor_slot AS window_slot
                                         WHERE window_slot.slot_id = booking.slot_id
                                           AND window_slot.patrol_car_id = p.patrol_car_id
                                           AND window_slot.setting = 'home_visit')
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM route AS planned
                      JOIN route_stop AS stop ON stop.route_id = planned.route_id
                      LEFT JOIN appointment AS booking ON booking.appointment_id = stop.appointment_id
                      LEFT JOIN emergency_alert AS alert ON alert.alert_id = stop.alert_id
                      WHERE planned.patrol_car_id = p.patrol_car_id AND planned.is_active
                        AND (stop.appointment_id IS NULL
                             OR stop.appointment_id IS DISTINCT FROM CAST(:excluded_appointment_id AS bigint))
                        AND stop.arrived_at IS NULL AND stop.reachable
                        AND (stop.appointment_id IS NOT NULL OR stop.alert_id IS NOT NULL)   -- not the depot
                        AND NOT EXISTS (SELECT 1 FROM doctor_slot AS window_slot
                                         WHERE window_slot.slot_id = booking.slot_id
                                           AND window_slot.patrol_car_id = p.patrol_car_id
                                           AND window_slot.setting = 'home_visit')
                        AND (booking.appointment_id IS NULL OR booking.status IN ('requested', 'confirmed'))
                        AND (alert.alert_id IS NULL OR alert.status IN ('open', 'dispatched'))
                        AND (
                            (stop.eta >= :starts_at AND stop.eta < :ends_at)
                            OR (booking.scheduled_start < :ends_at AND booking.scheduled_end > :starts_at)
                        )
                  )
                ORDER BY distance_m NULLS LAST, p.patrol_car_id, schedule.area_id, schedule.patrol_schedule_id
            """),
            {
                "schedule_ids": schedule_ids,
                "patrol_car_id": patrol_car_id,
                "location_id": location_id,
                "weekday": local_start.isoweekday() % 7,
                "local_start": local_start.time(),
                "local_end": local_end.time(),
                "local_date": local_end.date(),
                "starts_at": local_start,
                "ends_at": local_end,
                "equipment_type": required_equipment_type,
                "excluded_appointment_id": excluded_appointment_id,
            },
        ).all()

    # ------------------------------------------------------------ equipment carried by a car
    def list_equipment(self, patrol_car_id: int) -> list[Row]:
        return list(
            self.session.execute(
                text(f"{CAR_EQUIPMENT_SELECT} WHERE ce.patrol_car_id = :car ORDER BY e.equipment_type, e.name"),
                {"car": patrol_car_id},
            ).all()
        )

    def get_equipment(self, patrol_car_id: int, car_equipment_id: int) -> Row | None:
        return self.session.execute(
            text(f"{CAR_EQUIPMENT_SELECT} WHERE ce.patrol_car_id = :car AND ce.car_equipment_id = :id"),
            {"car": patrol_car_id, "id": car_equipment_id},
        ).one_or_none()

    def add_equipment(self, patrol_car_id: int, values: Mapping[str, Any]) -> Row:
        new_id = insert_row(
            self.session, "car_equipment", {**values, "patrol_car_id": patrol_car_id}, "car_equipment_id"
        ).car_equipment_id
        return self.get_equipment(patrol_car_id, new_id)  # type: ignore[return-value]

    def update_equipment(self, patrol_car_id: int, car_equipment_id: int, values: Mapping[str, Any]) -> Row | None:
        if update_row(self.session, "car_equipment", "car_equipment_id", car_equipment_id, values, "car_equipment_id"):
            return self.get_equipment(patrol_car_id, car_equipment_id)
        return None

    def remove_equipment(self, patrol_car_id: int, car_equipment_id: int) -> bool:
        return delete_row(
            self.session, "car_equipment", "car_equipment_id", car_equipment_id, "patrol_car_id = :car", car=patrol_car_id
        )
