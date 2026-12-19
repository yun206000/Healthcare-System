"""Live fleet map (RT-013): car positions and the GPS simulator.

* `PUT /patrol-cars/{id}/position`: a GPS fix from the car (or the simulator), with an optional
  status. The crew can report only for a car they are on shift with.
* `GET /patrol-car-positions`: one GeoJSON point per car with its status and active route.
* `simulate_step`: moves every car along its active route of today by the clock. Each stop is
  reached at its ETA and left after the visit length; between two stops the car is placed on the
  route line in proportion to the time driven (`ST_LineLocatePoint` / `ST_LineInterpolatePoint`).
  Status: `idle` before the first and after the last stop, `en_route` while driving, `on_visit` at
  a stop (which is then marked reached, `route_stop.arrived_at`). Unavailable cars do not move.
  Run it with `python -m app.workers gps` (compose service `gps-simulator`).
"""

from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.db_errors import database_errors
from app.core.errors import ApiError, NotFound
from app.core.security import Principal
from app.core.timeutils import now_in
from app.core.timewindows import HOME_VISIT_MINUTES
from app.repositories.postgres.patrol_car_repository import PatrolCarRepository
from app.repositories.postgres.route_repository import RouteRepository
from app.schemas.enums import Role
from app.schemas.realtime import PatrolCarPositionCollection, PatrolCarPositionUpdate

DEFAULT_STOP_MINUTES = 30   # emergency stops without an urgent appointment yet


class FleetService:
    def __init__(self, session: Session, settings: Settings) -> None:
        self._session = session
        self._settings = settings
        self._cars = PatrolCarRepository(session)
        self._routes = RouteRepository(session)

    def positions(self) -> PatrolCarPositionCollection:
        rows = self._cars.positions(now_in(self._settings.tz).date())
        return PatrolCarPositionCollection(type="FeatureCollection", features=[
            {"type": "Feature", "geometry": r.geometry,
             "properties": {"patrol_car_id": r.patrol_car_id, "plate_number": r.plate_number, "status": r.status,
                            "last_seen_at": r.last_seen_at, "active_route_id": r.active_route_id}}
            for r in rows
        ])

    def report_position(self, patrol_car_id: int, body: PatrolCarPositionUpdate, principal: Principal) -> None:
        if self._cars.get(patrol_car_id) is None:
            raise NotFound("Patrol car", patrol_car_id)
        if principal.role == Role.crew and not self._session.execute(text("""
                SELECT EXISTS (SELECT 1 FROM car_crew_assignment WHERE crew_member_id = :m AND patrol_car_id = :c
                                  AND shift_start <= now() AND shift_end > now())
            """), {"m": principal.crew_member_id, "c": patrol_car_id}).scalar_one():
            raise ApiError(403, "forbidden", "The crew can only report the position of their own car.")
        lon, lat = body.geometry.coordinates[0], body.geometry.coordinates[1]
        with database_errors(self._session):
            self._cars.update_position(patrol_car_id, lon, lat, body.status.value if body.status else None)
            self._session.commit()

    # ------------------------------------------------------------ simulator
    def _stops(self, route_id: int) -> list:
        """Reachable stops with ETA, place on the route line (0..1) and how long the car stays."""
        return list(self._session.execute(text(f"""
            SELECT s.stop_seq, s.eta, s.arrived_at, ST_X(l.geom) AS lon, ST_Y(l.geom) AS lat,
                   CASE WHEN r.geom IS NULL THEN 0 ELSE ST_LineLocatePoint(r.geom, l.geom) END AS at,
                   CASE WHEN s.appointment_id IS NOT NULL AND a.slot_id IS NOT NULL THEN {HOME_VISIT_MINUTES}   -- a booked visit (window)
                        WHEN s.appointment_id IS NOT NULL THEN extract(epoch FROM a.scheduled_end - a.scheduled_start) / 60
                        WHEN s.alert_id IS NOT NULL THEN coalesce(
                            (SELECT extract(epoch FROM u.scheduled_end - u.scheduled_start) / 60
                               FROM emergency_alert e JOIN appointment u ON u.appointment_id = e.appointment_id
                              WHERE e.alert_id = s.alert_id), {DEFAULT_STOP_MINUTES})
                        ELSE 0 END AS stay_minutes
              FROM route_stop s
              JOIN route r ON r.route_id = s.route_id
              JOIN location l ON l.location_id = s.location_id
              LEFT JOIN appointment a ON a.appointment_id = s.appointment_id
             WHERE s.route_id = :r AND s.reachable AND s.eta IS NOT NULL
             ORDER BY s.stop_seq
        """), {"r": route_id}).all())

    def _place(self, route_id: int, fraction: float):
        return self._session.execute(text(
            "SELECT ST_X(p) AS lon, ST_Y(p) AS lat FROM (SELECT ST_LineInterpolatePoint(geom, :f) AS p "
            "FROM route WHERE route_id = :r) x"), {"r": route_id, "f": min(max(fraction, 0.0), 1.0)}).one()

    def where_now(self, route_id: int, now: datetime):
        """(lon, lat, status, stop_seqs reached) of a car following the route at `now`, or None.

        The car leaves a place just in time to reach the next stop at its ETA (driving time = the
        share of the route line between the two places x the route's driving minutes) and waits
        there until then (`idle`). It stays at a stop for the visit length (`on_visit`)."""
        stops = self._stops(route_id)
        route = self._session.execute(text(
            "SELECT est_minutes::float AS est_minutes, geom IS NOT NULL AS has_line FROM route WHERE route_id = :r"),
            {"r": route_id}).one()
        if not stops:
            return None
        drive = float(route.est_minutes or 0)
        reached = [s.stop_seq for s in stops if s.eta <= now]
        start = self._place(route_id, 0.0) if route.has_line else (stops[0].lon, stops[0].lat)
        places = [(start[0], start[1], 0.0, now - timedelta(days=1))]   # (lon, lat, line share, leave time)
        for stop in stops:
            places.append((stop.lon, stop.lat, float(stop.at or 0), stop.eta + timedelta(minutes=float(stop.stay_minutes or 0))))
        for (lon, lat, at, leave), stop in zip(places, stops):
            leg = timedelta(minutes=max(float(stop.at or 0) - at, 0) * drive)
            depart = max(leave, stop.eta - leg)
            if now < depart:
                return lon, lat, "idle", reached
            if now < stop.eta:
                if not route.has_line:
                    return lon, lat, "en_route", reached
                share = (now - depart) / (stop.eta - depart) if stop.eta > depart else 1.0
                lon2, lat2 = self._place(route_id, at + (float(stop.at or 0) - at) * share)
                return lon2, lat2, "en_route", reached
            if now < stop.eta + timedelta(minutes=float(stop.stay_minutes or 0)):
                return stop.lon, stop.lat, "on_visit" if stop.stay_minutes else "idle", reached
        return stops[-1].lon, stops[-1].lat, "idle", reached

    def simulate_step(self) -> int:
        """Move every available car with an active route today. Commits; returns how many moved."""
        now = self._session.execute(text("SELECT now()")).scalar_one()
        moved = 0
        for row in self._cars.positions(now.astimezone(self._settings.tz).date()) + self._cars_without_position():
            car = self._cars.get(row.patrol_car_id)
            if car.status == "unavailable" or row.active_route_id is None:
                continue
            place = self.where_now(row.active_route_id, now)
            if place is None:
                continue
            lon, lat, status, reached = place
            for stop_seq in reached:
                self._routes.mark_arrived(row.active_route_id, stop_seq)
            self._cars.update_position(row.patrol_car_id, lon, lat, status)
            moved += 1
        self._session.commit()
        return moved

    def _cars_without_position(self) -> list:
        """Cars that never reported a position start at their route's first stop."""
        return list(self._session.execute(text("""
            SELECT p.patrol_car_id,
                   (SELECT r.route_id FROM route r WHERE r.patrol_car_id = p.patrol_car_id AND r.route_date = :d
                       AND r.is_active) AS active_route_id
              FROM patrol_car p WHERE p.current_geom IS NULL
        """), {"d": now_in(self._settings.tz).date()}).all())
