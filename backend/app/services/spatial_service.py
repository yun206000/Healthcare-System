"""Spatial use cases (SD-001 ... SD-006).

SD-001 (done): areas, locations and patrol schedules (car -> area assignments), with validation.
SD-002 (done): which areas and cars cover a point at a time. SD-004: every answer carries GeoJSON for the map.
SD-003, SD-005, SD-006 (done): route planning, travel time, coverage gaps.
RT-003 / RT-007: `replan_remaining` saves a new version of a car's route for the rest of the day
(after a traffic change, or with an emergency stop first). Road costs include live traffic (RT-001,
RT-002, see RoutingRepository).
"""

import json
from datetime import datetime, time, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.db_errors import database_errors
from app.core.errors import ApiError, NotFound
from app.core.region import check_in_region, geocode
from app.core.security import Principal
from app.core.timeutils import local_day_bounds, now_in, postgres_day_of_week
from app.core.timewindows import WINDOW_ORDER, visit_duration, window_at, window_bounds, window_of_start
from app.repositories.postgres.appointment_repository import AppointmentRepository
from app.repositories.postgres.area_repository import AreaRepository
from app.repositories.postgres.location_repository import LocationRepository
from app.repositories.postgres.notification_repository import NotificationRepository
from app.repositories.postgres.patrol_car_repository import PatrolCarRepository
from app.repositories.postgres.patrol_schedule_repository import PatrolScheduleRepository
from app.repositories.postgres.route_repository import RouteRepository
from app.repositories.postgres.routing_repository import RoutingRepository
from app.repositories.postgres.unavailability_repository import UnavailabilityRepository
from app.schemas.briefs import AppointmentBrief, PatrolCarBrief
from app.schemas.common import Page, TimePeriod
from app.schemas.enums import AreaType, Role
from app.schemas.spatial import (
    AreaCreate,
    AreaFilter,
    AreaRead,
    AreaUpdate,
    CoverageAreaRead,
    CoverageGap,
    CoverageGapQuery,
    CoverageGapReport,
    CoverageQuery,
    CoverageResult,
    CoveringPatrolCar,
    LocationCreate,
    LocationRead,
    PatrolScheduleCreate,
    PatrolScheduleFilter,
    PatrolScheduleRead,
    PatrolScheduleUpdate,
    RouteFilter,
    RoutePlanCreate,
    RouteRead,
    RouteStopRead,
    RouteSummary,
    TravelEstimate,
    TravelEstimateQuery,
    UnreachableStop,
)
from app.services.paging import to_page


def save_location(repo: LocationRepository, body: LocationCreate):
    """Insert a location from a point, or geocode the address when no point is given (SD-001, PAT-001).

    Returns the new `location` row. Does not commit. Shared with the patient service.
    """
    if body.geometry is not None:
        lon, lat = body.geometry.coordinates[0], body.geometry.coordinates[1]
    else:
        lon, lat = geocode(body.address or "")
    check_in_region(lon, lat)
    return repo.create(body.address, body.location_type.value, lon, lat)


def _check_required_hours(required_from, required_to) -> None:
    if (required_from is None) != (required_to is None):
        raise ApiError(422, "invalid_value", "Give both required_from and required_to, or neither.")
    if required_from is not None and required_to <= required_from:
        raise ApiError(422, "invalid_value", "required_to must be after required_from.")


class SpatialService:
    """Uses area, location, patrol_schedule, unavailability, routing and route repositories."""

    def __init__(self, session: Session, settings: Settings) -> None:
        self._session = session
        self._settings = settings
        self._areas = AreaRepository(session)
        self._locations = LocationRepository(session)
        self._schedules = PatrolScheduleRepository(session)
        self._cars = PatrolCarRepository(session)
        self._appointments = AppointmentRepository(session)
        self._routes = RouteRepository(session)
        self._routing = RoutingRepository(session)
        self._unavailability = UnavailabilityRepository(session)

    # ------------------------------------------------------------ SD-001 areas
    def list_areas(self, filters: AreaFilter) -> Page[AreaRead]:
        area_type = filters.area_type.value if filters.area_type else None
        rows, total = self._areas.search(area_type, filters.limit, filters.offset)
        return to_page(rows, total, filters, AreaRead)

    def get_area(self, area_id: int) -> AreaRead:
        row = self._areas.get(area_id)
        if row is None:
            raise NotFound("Area", area_id)
        return AreaRead.model_validate(row)

    def _check_polygon(self, geojson: str) -> None:
        problem = self._areas.geometry_problem(geojson)
        if problem:
            raise ApiError(422, "invalid_geometry", f"The area boundary is not a valid polygon: {problem}.")

    def create_area(self, body: AreaCreate) -> AreaRead:
        _check_required_hours(body.required_from, body.required_to)
        geojson = body.geometry.model_dump_json(exclude_none=True)
        self._check_polygon(geojson)
        values = body.model_dump(exclude={"geometry"}, mode="json")
        with database_errors(self._session):
            row = self._areas.create(values, geojson)
            self._session.commit()
        return AreaRead.model_validate(row)

    def update_area(self, area_id: int, body: AreaUpdate) -> AreaRead:
        current = self._areas.get(area_id)
        if current is None:
            raise NotFound("Area", area_id)
        changes = body.model_dump(exclude_unset=True, exclude={"geometry"})
        _check_required_hours(
            changes.get("required_from", current.required_from), changes.get("required_to", current.required_to)
        )
        geojson = body.geometry.model_dump_json(exclude_none=True) if body.geometry is not None else None
        if geojson:
            self._check_polygon(geojson)
        with database_errors(self._session):
            row = self._areas.update(area_id, changes, geojson)
            self._session.commit()
        return AreaRead.model_validate(row)

    # ------------------------------------------------------------ SD-001 locations
    def create_location(self, body: LocationCreate) -> LocationRead:
        with database_errors(self._session):
            row = save_location(self._locations, body)
            self._session.commit()
        return LocationRead.model_validate(row)

    def get_location(self, location_id: int, principal: Principal) -> LocationRead:
        row = self._locations.get(location_id)
        if row is None:
            raise NotFound("Location", location_id)
        # Patients may read clinics, depots and their own addresses, not other patients' homes.
        if principal.role == Role.patient and row.location_type not in ("clinic", "depot"):
            if not self._is_patients_location(principal.patient_id, location_id):
                raise NotFound("Location", location_id)
        return LocationRead.model_validate(row)

    def _is_patients_location(self, patient_id: int | None, location_id: int) -> bool:
        return bool(
            patient_id
            and self._session.execute(
                text("SELECT EXISTS (SELECT 1 FROM patient_location WHERE patient_id = :p AND location_id = :l)"),
                {"p": patient_id, "l": location_id},
            ).scalar_one()
        )

    # ------------------------------------------------------------ SD-001 patrol schedules
    def list_patrol_schedules(self, filters: PatrolScheduleFilter) -> Page[PatrolScheduleRead]:
        rows, total = self._schedules.search(
            filters.patrol_car_id, filters.area_id, filters.day_of_week, filters.limit, filters.offset
        )
        return to_page(rows, total, filters, PatrolScheduleRead)

    def get_patrol_schedule(self, patrol_schedule_id: int) -> PatrolScheduleRead:
        row = self._schedules.get(patrol_schedule_id)
        if row is None:
            raise NotFound("Patrol schedule", patrol_schedule_id)
        return PatrolScheduleRead.model_validate(row)

    def _check_patrol_area(self, area_id: int) -> None:
        area = self._areas.get(area_id)
        if area is None:
            raise NotFound("Area", area_id)
        if area.area_type != AreaType.patrol.value:
            raise ApiError(422, "not_a_patrol_area", f"Area {area_id} is a {area.area_type} area, not a patrol area.")

    def create_patrol_schedule(self, body: PatrolScheduleCreate) -> PatrolScheduleRead:
        if self._cars.get(body.patrol_car_id) is None:
            raise NotFound("Patrol car", body.patrol_car_id)
        self._check_patrol_area(body.area_id)
        with database_errors(self._session):
            row = self._schedules.create(body.model_dump(mode="json"))
            self._session.commit()
        return PatrolScheduleRead.model_validate(row)

    def update_patrol_schedule(self, patrol_schedule_id: int, body: PatrolScheduleUpdate) -> PatrolScheduleRead:
        current = self._schedules.get(patrol_schedule_id)
        if current is None:
            raise NotFound("Patrol schedule", patrol_schedule_id)
        changes = body.model_dump(exclude_unset=True, mode="json")
        if "area_id" in changes:
            self._check_patrol_area(changes["area_id"])
        start = body.start_time if body.start_time is not None else current.start_time
        end = body.end_time if body.end_time is not None else current.end_time
        if end <= start:
            raise ApiError(422, "invalid_value", "end_time must be after start_time.")
        with database_errors(self._session):
            row = self._schedules.update(patrol_schedule_id, changes)
            self._session.commit()
        return PatrolScheduleRead.model_validate(row)

    def delete_patrol_schedule(self, patrol_schedule_id: int) -> None:
        with database_errors(self._session):
            deleted = self._schedules.delete(patrol_schedule_id)
            self._session.commit()
        if not deleted:
            raise NotFound("Patrol schedule", patrol_schedule_id)

    # ------------------------------------------------------------ SD-002 ... SD-006 (next steps)
    def find_coverage(self, query: CoverageQuery, principal: Principal) -> CoverageResult:
        """SD-002: areas covering the point (ST_Covers) and the cars scheduled there at that
        weekday and local time, minus cars with an unavailability window (RT-009)."""
        from app.services.patient_service import PatientService  # here: patient_service imports this module

        location_id = None
        if query.patient_id is not None:
            patients = PatientService(self._session, self._settings)
            patients.check_access(query.patient_id, principal)
            lon, lat, location_id = patients.current_point(query.patient_id)
        elif query.location_id is not None:
            location = self.get_location(query.location_id, principal)
            lon, lat = location.geometry.coordinates[0], location.geometry.coordinates[1]
            location_id = query.location_id
        else:
            lon, lat = query.lon, query.lat

        local = query.at.astimezone(self._settings.tz)
        day, clock = postgres_day_of_week(local), local.time().replace(tzinfo=None)
        areas = self._areas.areas_covering(lon, lat)
        patrol_ids = [a.area_id for a in areas if a.area_type == AreaType.patrol.value]
        schedules = self._schedules.cars_covering(patrol_ids, day, clock, query.at)
        available = [r for r in schedules if not r.unavailable]
        when = f"{local:%A %Y-%m-%d %H:%M} ({self._settings.app_timezone})"

        message = None
        if not patrol_ids:
            message = "No patrol area covers this location."
        elif not available:
            names = ", ".join(a.area_name for a in areas if a.area_id in patrol_ids)
            message = f"No assigned patrol car covers {names} on {when}."
        unavailable = sorted({r.patrol_car_id for r in schedules if r.unavailable})
        if unavailable:
            cars = ", ".join(f"car {c}" for c in unavailable)
            message = ((message + " ") if message else "") + f"Left out because unavailable at that time: {cars}."

        return CoverageResult(
            at=query.at,
            point={"type": "Point", "coordinates": [lon, lat]},
            location_id=location_id,
            covered=bool(available),
            message=message,
            areas=[
                CoverageAreaRead(area_id=a.area_id, area_name=a.area_name, area_type=a.area_type, geometry=a.geometry)
                for a in areas
            ],
            patrol_cars=[
                CoveringPatrolCar(
                    patrol_car=PatrolCarBrief(patrol_car_id=r.patrol_car_id, plate_number=r.plate_number, status=r.status),
                    area_id=r.area_id,
                    patrol_schedule_id=r.patrol_schedule_id,
                    coverage_type=r.coverage_type,
                    start_time=r.start_time,
                    end_time=r.end_time,
                )
                for r in available
            ],
        )

    # ------------------------------------------------------------ SD-005 fastest route for one car
    def _need_roads(self) -> None:
        if not self._routing.has_road_network():
            raise ApiError(503, "no_road_network", "The road network is not loaded (run db/roads/osm_to_pgrouting.py).")

    def _snap(self, lon: float, lat: float) -> int:
        vertex = self._routing.nearest_vertex(lon, lat)
        if vertex is None:
            raise ApiError(503, "no_road_network", "The road network has no junctions.")
        return vertex

    def estimate_travel(self, query: TravelEstimateQuery, principal: Principal) -> TravelEstimate:
        """SD-005: pgr_dijkstra with travel-time cost from the car (last GPS, else depot) to the patient.

        The costs include live speeds and active traffic events (RT-001, RT-002) when there are any.
        """
        from app.services.patient_service import PatientService  # here: patient_service imports this module

        self._need_roads()
        car = self._cars.get(query.patrol_car_id)
        if car is None:
            raise NotFound("Patrol car", query.patrol_car_id)
        origin = self._cars.origin(query.patrol_car_id)
        if origin is None or origin.lon is None:
            raise ApiError(422, "car_position_unknown", f"Patrol car {query.patrol_car_id} has no GPS position and no depot.")
        if query.patient_id is not None:
            patients = PatientService(self._session, self._settings)
            patients.check_access(query.patient_id, principal)
            lon, lat, location_id = patients.current_point(query.patient_id)
        else:
            location = self.get_location(query.location_id, principal)
            lon, lat = location.geometry.coordinates[0], location.geometry.coordinates[1]
            location_id = query.location_id

        source, target = self._snap(origin.lon, origin.lat), self._snap(lon, lat)
        path = self._routing.shortest_path(source, target, "time")
        if path is None:
            raise ApiError(409, "unreachable", "No road route connects the car and the destination.")
        line = path.geometry or {"type": "LineString", "coordinates": [[origin.lon, origin.lat], [lon, lat]]}
        return TravelEstimate(
            patrol_car=PatrolCarBrief(patrol_car_id=car.patrol_car_id, plate_number=car.plate_number, status=car.status),
            origin={"type": "Point", "coordinates": [origin.lon, origin.lat]},
            destination={"type": "Point", "coordinates": [lon, lat]},
            destination_location_id=location_id,
            travel_minutes=round(float(path.seconds) / 60, 1),
            distance_km=round(float(path.meters) / 1000, 2),
            uses_live_traffic=self._routing.has_live_traffic(),
            computed_at=now_in(self._settings.tz),
            geometry=line,
        )

    # ------------------------------------------------------------ SD-003 visit order and route for one car and day
    def plan_route(self, body: RoutePlanCreate) -> RouteRead:
        """SD-003: the car's day, saved as a new route version.

        * Home visits are planned per booked time window (morning 08:30-12:00, afternoon 13:30-17:00).
          Each window is a round trip: the car leaves the depot when the window starts, visits the
          window's patients in the order with the shortest total road distance (stops snapped to
          junctions, distance matrix pgr_dijkstraCostMatrix, order pgr_TSP) and drives back to the
          depot. Between the windows there is a lunch break and the doctor in the car can change, so
          the afternoon starts from the depot again (team update 2026-12-20).
        * Each visit takes HOME_VISIT_MINUTES; the road path between stops comes from pgr_dijkstra.
        * The route order gives the home visits their queue numbers (per doctor and window).
        * RT-011: patients whose arrival moved by >= ETA_CHANGE_NOTIFY_MINUTES against the previous
          version are notified (`eta_change`).
        """
        self._need_roads()
        if self._cars.get(body.patrol_car_id) is None:
            raise NotFound("Patrol car", body.patrol_car_id)
        if self._areas.get(body.area_id) is None:
            raise NotFound("Area", body.area_id)

        tz = self._settings.tz
        day_start, day_end = local_day_bounds(body.route_date, tz)
        visits = self._appointments.visits_for_route(
            body.patrol_car_id, day_start, day_end, body.area_id, body.appointment_ids
        )
        if body.appointment_ids:
            missing = set(body.appointment_ids) - {v.appointment_id for v in visits}
            if missing:
                raise NotFound("Appointment", ", ".join(str(m) for m in sorted(missing)))
        if not visits:
            raise ApiError(409, "nothing_to_plan", "The car has no home visits in this area on that day.")

        # start point: the given point, else the car's depot (a depot stop is saved only for the depot)
        depot = self._cars.depot(body.patrol_car_id)
        if body.departure is not None:
            start_lon, start_lat = body.departure.coordinates[0], body.departure.coordinates[1]
            start_location_id = None
        elif depot is not None:
            start_lon, start_lat, start_location_id = depot.lon, depot.lat, depot.location_id
        else:
            raise ApiError(422, "no_departure", "The car has no depot; give a departure point.")

        start_vid = self._snap(start_lon, start_lat)
        visit_vid = {v.appointment_id: self._snap(v.lon, v.lat) for v in visits}

        # junctions that the road network connects to the start; other visits are unreachable
        vertices = sorted({start_vid, *visit_vid.values()})
        matrix = self._routing.cost_matrix(vertices, "length") if len(vertices) > 1 else []
        connected = {start_vid} | {r.end_vid for r in matrix if r.start_vid == start_vid}
        reachable = [v for v in visits if visit_vid[v.appointment_id] in connected]
        unreachable = [v for v in visits if visit_vid[v.appointment_id] not in connected]

        # one round trip per time window: depot -> visits in pgr_TSP order -> depot
        items: list[dict] = []
        for name in WINDOW_ORDER:
            block = [v for v in reachable if self._window(v) == name]
            if not block:
                continue
            leave = window_bounds(body.route_date, name, tz)[0]
            order = self._tsp_block(start_vid, block, visit_vid)
            items += [self._visit_item(v, visit_vid, leave if i == 0 else None) for i, v in enumerate(order)]
            if start_location_id is not None:
                items.append(self._depot_item(start_vid, start_location_id))

        # the day starts at the car's first shift (08:00 without one)
        clock0 = datetime.combine(
            body.route_date, self._cars.first_shift_start(body.patrol_car_id, postgres_day_of_week(day_start)) or time(8, 0),
            tzinfo=tz,
        )
        stops, coordinates, meters, seconds = self._timeline(items, start_vid, start_location_id, clock0, unreachable)
        with database_errors(self._session):
            route_id = self._store(body.patrol_car_id, body.route_date, "planned", stops, coordinates, meters, seconds)
            self._number_queue(body.route_date, stops)
            self._session.commit()
        return self.get_route(route_id, None)

    # ------------------------------------------------------------ time windows and queue numbers
    def _window(self, visit) -> str:
        """The booked window of a visit (an urgent visit without one: by its start time)."""
        return visit.time_window or window_of_start(visit.scheduled_start, self._settings.tz)

    @staticmethod
    def _visit_item(visit, visit_vid: dict, leave_at) -> dict:
        """A home visit stop. `leave_at`: the first visit of a window; the car leaves for it no earlier
        than the window's start. A booked visit takes HOME_VISIT_MINUTES; an urgent one (no slot) its own time."""
        duration = visit.scheduled_end - visit.scheduled_start if visit.slot_id is None else visit_duration()
        return dict(kind="home_visit", vid=visit_vid[visit.appointment_id], location_id=visit.location_id,
                    appointment_id=visit.appointment_id, alert_id=None, not_before=None, leave_at=leave_at,
                    duration=duration)

    @staticmethod
    def _depot_item(depot_vid: int, depot_location_id: int) -> dict:
        """Back to the depot at the end of a window (team update 2026-12-20)."""
        return dict(kind="depot", vid=depot_vid, location_id=depot_location_id, appointment_id=None, alert_id=None,
                    not_before=None, duration=timedelta(0))

    def _number_queue(self, route_date, stops: list[dict]) -> None:
        """Queue numbers of the home visits on the route, per doctor and window, in route order. Visits of the
        window that are no longer on the route (already visited) keep their place before the rest; an
        emergency stop counts as its urgent visit, so everyone after it moves down one number. Visits that
        no route plans yet keep no number. Does not commit."""
        tz = self._settings.tz
        day_start, day_end = local_day_bounds(route_date, tz)
        position: dict[int, int] = {}
        for stop in stops:
            appointment_id = stop["appointment_id"]
            if appointment_id is None and stop["alert_id"] is not None:
                appointment_id = self._session.execute(
                    text("SELECT appointment_id FROM emergency_alert WHERE alert_id = :a"), {"a": stop["alert_id"]}
                ).scalar_one_or_none()
            if appointment_id is not None and appointment_id not in position:
                position[appointment_id] = len(position)
        groups: set[tuple[int, str]] = set()
        for appointment_id in position:
            row = self._appointments.get(appointment_id)
            if row is None or row.status not in ("requested", "confirmed", "done"):
                continue
            window = row.time_window
            if window is None:   # an urgent visit: the window it happens in
                window = window_at(row.scheduled_start, tz)
                if window is None:
                    continue
                self._appointments.update(appointment_id, {"time_window": window})
            groups.add((row.doctor_id, window))
        numbers: dict[int, int | None] = {}
        for doctor_id, window in groups:
            members = self._appointments.window_group(doctor_id, day_start, day_end, window)
            earlier = [m for m in members if m.appointment_id not in position and m.queue_number is not None]
            planned = sorted((m for m in members if m.appointment_id in position), key=lambda m: position[m.appointment_id])
            for number, member in enumerate(earlier + planned, 1):
                numbers[member.appointment_id] = number
        self._appointments.set_queue_numbers(numbers)

    # ------------------------------------------------------------ shared by SD-003, RT-003, RT-007
    def _timeline(self, items: list[dict], start_vid: int, start_location_id: int | None, clock, unreachable: list):
        """Drive the items in order and build the route_stop rows (depot first, unreachable visits last)."""
        etas, coordinates, meters, seconds = self._drive(items, start_vid, clock)
        stops: list[dict] = []
        if start_location_id is not None:   # leaves the depot when the first window opens (not before)
            leave = items[0].get("leave_at") if items else None
            stops.append(dict(stop_seq=0, location_id=start_location_id, appointment_id=None, alert_id=None,
                              eta=max(clock, leave) if leave else clock, delay_minutes=None, reachable=True))
        for item, eta in zip(items, etas):
            stops.append(dict(stop_seq=len(stops), location_id=item["location_id"], appointment_id=item["appointment_id"],
                              alert_id=item["alert_id"], eta=eta, delay_minutes=None, reachable=True))
        for visit in unreachable:
            stops.append(dict(stop_seq=len(stops), location_id=visit.location_id, appointment_id=visit.appointment_id,
                              alert_id=None, eta=None, delay_minutes=None, reachable=False))
        return stops, coordinates, meters, seconds

    def _store(self, patrol_car_id: int, route_date, reason: str, stops: list[dict], coordinates: list,
               meters: float, seconds: float) -> int:
        """Save the stops as the car's new active route version (the old one stays as history) and
        tell patients whose arrival moved by >= ETA_CHANGE_NOTIFY_MINUTES (RT-011). Does not commit."""
        geojson = json.dumps({"type": "LineString", "coordinates": coordinates}) if len(coordinates) >= 2 else None
        previous = self._routes.active_for(patrol_car_id, route_date)
        old_etas = {}
        if previous is not None:
            old_etas = {s.appointment_id: s.eta for s in self._routes.stops(previous.route_id) if s.appointment_id}
            self._routes.deactivate(previous.route_id)
        route_id = self._routes.insert_version(
            dict(patrol_car_id=patrol_car_id, route_date=route_date,
                 version=self._routes.next_version(patrol_car_id, route_date), reason=reason,
                 supersedes_route_id=previous.route_id if previous else None, geojson=geojson,
                 distance_km=round(meters / 1000, 2), est_minutes=round(seconds / 60, 1)),
            stops,
        )
        self._notify_eta_changes(old_etas, stops, route_id)
        return route_id

    def _connected(self, start_vid: int, vids: set[int]) -> set[int]:
        """Junctions the road network (with today's blocked roads) connects to the start."""
        vertices = sorted({start_vid, *vids})
        matrix = self._routing.cost_matrix(vertices, "length") if len(vertices) > 1 else []
        return {start_vid} | {r.end_vid for r in matrix if r.start_vid == start_vid}

    def replan_remaining(self, patrol_car_id: int, route_date, reason: str, *, alert=None,
                         min_slower_minutes: float | None = None, force: bool = False) -> dict | None:
        """New version of the car's route for the rest of the day (RT-003, RT-007). Does not commit.

        * Start: today, the car's last GPS position (else its depot) at the current time; another
          day, the depot at the start of the car's shift.
        * Stops: the car's active home visits that day that it has not reached yet, plus open
          emergency stops of the previous version.
        * `alert` (RT-007): the alert's place comes first; the visits after it are re-ordered:
          most urgent triage level first, then shortest road distance (pgr_TSP), per time window.
          Without it (RT-003) the order is kept and only the roads and ETAs change.
        * Each window ends back at the depot; a later window starts from the depot when it opens.
        * The new order gives new queue numbers (an emergency stop moves the visits after it down one),
          and patients whose arrival moved by >= ETA_CHANGE_NOTIFY_MINUTES are notified (RT-011).
        * `min_slower_minutes` (RT-003): save only when the last remaining arrival is at least this many
          minutes (or 20 %) later than in the previous version, or when `force` (a blocked road on it).

        Returns None when nothing was saved, else {"route_id", "delays": [(appointment_id, previous eta,
        new eta, minutes later)]}. The previous eta is the old route's (a visit without one has no delay:
        its patient was told only the window).
        """
        self._need_roads()
        tz = self._settings.tz
        now = self._session.execute(text("SELECT now()")).scalar_one()
        today = now.astimezone(tz).date() == route_date
        day_start, day_end = local_day_bounds(route_date, tz)
        previous = self._routes.active_for(patrol_car_id, route_date)
        old_stops = self._routes.stops(previous.route_id) if previous else []
        old = {s.appointment_id: s for s in old_stops if s.appointment_id}

        ids = self._appointments.car_visit_ids(patrol_car_id, day_start, day_end)
        visits = self._appointments.visits_for_route(patrol_car_id, day_start, day_end, 0, ids) if ids else []

        def done(v) -> bool:
            stop = old.get(v.appointment_id)
            if v.status == "done" or (stop is not None and stop.arrived_at is not None):
                return True
            if stop is None or stop.eta is None:   # not planned yet: still to visit
                return False
            stay = v.scheduled_end - v.scheduled_start if v.slot_id is None else visit_duration()
            return today and stop.eta + stay <= now

        visits = [v for v in visits if not done(v)]
        alert_stops = [s for s in old_stops if s.alert_id and s.arrived_at is None and s.reachable
                       and (alert is None or s.alert_id != alert.alert_id)
                       and self._session.execute(text("SELECT status IN ('open', 'dispatched') FROM emergency_alert "
                                                      "WHERE alert_id = :a"), {"a": s.alert_id}).scalar_one()]
        if not visits and not alert_stops and alert is None:
            return None

        origin = self._cars.origin(patrol_car_id) if today else None
        if origin is not None and origin.lon is not None and origin.from_gps:
            start_lon, start_lat, start_location_id = origin.lon, origin.lat, None
        else:
            depot = self._cars.depot(patrol_car_id)
            if depot is None:
                raise ApiError(422, "no_departure", "The car has no GPS position and no depot.")
            start_lon, start_lat, start_location_id = depot.lon, depot.lat, depot.location_id
        if today:
            clock0 = now.astimezone(tz)
        else:
            clock0 = datetime.combine(route_date, self._cars.first_shift_start(
                patrol_car_id, postgres_day_of_week(day_start)) or time(8, 0), tzinfo=tz)

        start_vid = self._snap(start_lon, start_lat)
        depot = self._cars.depot(patrol_car_id)
        depot_vid = self._snap(depot.lon, depot.lat) if depot is not None else None
        visit_vid = {v.appointment_id: self._snap(v.lon, v.lat) for v in visits}
        first: list[dict] = []
        if alert is not None:
            lon, lat = alert.geometry["coordinates"][0], alert.geometry["coordinates"][1]
            minutes = 40
            if alert.appointment_id:
                urgent = self._appointments.get(alert.appointment_id)
                minutes = (urgent.scheduled_end - urgent.scheduled_start).total_seconds() / 60
            first.append(dict(kind="alert", vid=self._snap(lon, lat), location_id=alert.location_id, appointment_id=None,
                              alert_id=alert.alert_id, not_before=None,
                              duration=timedelta(minutes=minutes)))
        others = [dict(kind="alert", vid=self._snap(s.point["coordinates"][0], s.point["coordinates"][1]),
                       location_id=s.location_id, appointment_id=None, alert_id=s.alert_id,
                       not_before=None, duration=timedelta(minutes=40), seq=s.stop_seq) for s in alert_stops]

        connected = self._connected(start_vid, set(visit_vid.values()) | {i["vid"] for i in first + others}
                                    | ({depot_vid} if depot_vid is not None else set()))
        reachable = [v for v in visits if visit_vid[v.appointment_id] in connected]
        unreachable = [v for v in visits if visit_vid[v.appointment_id] not in connected]
        first = [i for i in first if i["vid"] in connected]
        others = [i for i in others if i["vid"] in connected]

        back = depot is not None and depot_vid in connected
        items = list(first)
        if others:   # earlier emergencies still open keep their place before the visits
            items += sorted(others, key=lambda i: i["seq"])
        here = items[-1]["vid"] if items else start_vid
        for name in WINDOW_ORDER:   # one trip per window, back to the depot at its end
            block = [v for v in reachable if self._window(v) == name]
            if not block:
                continue
            leave = window_bounds(route_date, name, tz)[0]
            if alert is not None:   # RT-007: urgency first, then road distance
                order = []
                for level in sorted({v.triage_level or 3 for v in block}):
                    group = self._tsp_block(here, [v for v in block if (v.triage_level or 3) == level], visit_vid)
                    order += group
                    if group:
                        here = visit_vid[group[-1].appointment_id]
            else:                   # RT-003: same order as before, new roads and times
                seq = {a: s.stop_seq for a, s in old.items()}
                order = sorted(block, key=lambda v: (seq.get(v.appointment_id, 10_000), v.appointment_id))
            items += [self._visit_item(v, visit_vid, leave if i == 0 else None) for i, v in enumerate(order)]
            if back:
                items.append(self._depot_item(depot_vid, depot.location_id))
                here = depot_vid
        if back and items and items[-1]["kind"] != "depot":   # only emergency stops: back to the depot after them
            items.append(self._depot_item(depot_vid, depot.location_id))

        stops, coordinates, meters, seconds = self._timeline(items, start_vid, start_location_id, clock0, unreachable)
        delays = []
        for stop in stops:
            visit = next((v for v in visits if v.appointment_id == stop["appointment_id"]), None)
            if visit is None or stop["eta"] is None:
                continue
            # late against the arrival the old route planned (patients were told only the window before that)
            if visit.appointment_id not in old or old[visit.appointment_id].eta is None:
                continue
            before = old[visit.appointment_id].eta
            late = (stop["eta"] - before).total_seconds() / 60
            if late >= 1:
                stop["delay_minutes"] = round(late, 1)
                delays.append((visit.appointment_id, before, stop["eta"], round(late, 1)))

        old_last = max((s.eta for s in old_stops if s.eta and s.arrived_at is None
                        and (s.appointment_id in visit_vid or s.alert_id)), default=None)
        new_last = max((s["eta"] for s in stops if s["eta"] and (s["appointment_id"] or s["alert_id"])), default=None)
        slower = round((new_last - old_last).total_seconds() / 60, 1) if old_last and new_last else 0.0
        if min_slower_minutes is not None and not force:
            remaining = max((old_last - clock0).total_seconds() / 60, 1) if old_last else 1
            if old_last is None or (slower < min_slower_minutes and slower < 0.2 * remaining):
                return None
        route_id = self._store(patrol_car_id, route_date, reason, stops, coordinates, meters, seconds)
        if alert is not None or reason != "traffic":   # a new order: new queue numbers (traffic keeps the order)
            self._number_queue(route_date, stops)
        return {"route_id": route_id, "delays": delays, "slower_minutes": slower}

    def _notify_eta_changes(self, old_etas: dict, stops: list[dict], route_id: int) -> int:
        """RT-011: tell each patient whose planned arrival moved by >= ETA_CHANGE_NOTIFY_MINUTES."""
        from app.services.realtime_service import eta_changes   # realtime uses this service for RT-010
        new_etas = {s["appointment_id"]: s["eta"] for s in stops if s["appointment_id"]}
        notes = NotificationRepository(self._session)
        sent = 0
        for appointment_id, old_eta, new_eta in eta_changes(old_etas, new_etas, self._settings.eta_change_notify_minutes):
            visit = self._appointments.get(appointment_id)
            sent += notes.notify(
                notes.user_of_patient(visit.patient_id), "eta_change",
                {"appointment_id": appointment_id, "route_id": route_id, "old_eta": old_eta, "new_eta": new_eta,
                 "message": "The patrol car's planned arrival time changed."},
                appointment_id,
            )
        return sent

    def _tsp_block(self, start_vid: int, block: list, visit_vid: dict) -> list:
        """Visits of one block in pgr_TSP order (shortest total road distance) starting at `start_vid`."""
        tour = sorted({visit_vid[v.appointment_id] for v in block} - {start_vid})
        if len(tour) <= 1:
            order = tour
        else:
            order = [n for n in self._routing.tsp_order([start_vid, *tour], start_vid) if n != start_vid]
        rank = {vid: i for i, vid in enumerate(order)}
        return sorted(block, key=lambda v: (rank.get(visit_vid[v.appointment_id], -1), v.scheduled_start))

    def _drive(self, items: list[dict], start_vid: int, clock):
        """Drive the stops in order: road path per leg, ETA per stop.

        The first visit of a time window is left for no earlier than the window's start (`leave_at`);
        other visits, emergency stops and the return to the depot follow without waiting. Returns (ETA
        per stop, line coordinates, metres, seconds)."""
        here, coordinates, meters, seconds, out = start_vid, [], 0.0, 0.0, []
        for item in items:
            if item.get("leave_at") is not None:
                clock = max(clock, item["leave_at"])
            leg = self._routing.shortest_path(here, item["vid"], "length") if here != item["vid"] else None
            if leg is not None and leg.geometry:
                coordinates += leg.geometry["coordinates"][1 if coordinates else 0:]
            leg_s = float(leg.seconds) if leg else 0.0
            meters += float(leg.meters) if leg else 0.0
            seconds += leg_s
            arrival = clock + timedelta(seconds=leg_s)
            eta = max(arrival, item["not_before"]) if item["not_before"] else arrival
            clock = eta + item["duration"]
            out.append(eta)
            here = item["vid"]
        return out, coordinates, meters, seconds

    # ------------------------------------------------------------ SD-004 routes for the map
    def _crew_may_see(self, principal: Principal | None, patrol_car_id: int, route_date) -> bool:
        if principal is None or principal.role != Role.crew:
            return True
        start, end = local_day_bounds(route_date, self._settings.tz)
        return bool(self._session.execute(
            text("SELECT EXISTS (SELECT 1 FROM car_crew_assignment WHERE crew_member_id = :m AND patrol_car_id = :c "
                 "AND tstzrange(shift_start, shift_end) && tstzrange(:s, :e))"),
            {"m": principal.crew_member_id, "c": patrol_car_id, "s": start, "e": end},
        ).scalar_one())

    def list_routes(self, filters: RouteFilter, principal: Principal) -> Page[RouteSummary]:
        rows, total = self._routes.search(
            filters.patrol_car_id, filters.route_date, filters.active_only, filters.limit, filters.offset
        )
        if principal.role == Role.crew:   # crew see only their own car's routes
            rows = [r for r in rows if self._crew_may_see(principal, r.patrol_car_id, r.route_date)]
            total = len(rows)
        return to_page(rows, total, filters, RouteSummary)

    def get_route(self, route_id: int, principal: Principal | None) -> RouteRead:
        found = self._routes.get_with_stops(route_id)
        if found is None or not self._crew_may_see(principal, found[0].patrol_car_id, found[0].route_date):
            raise NotFound("Route", route_id)
        route, stops = found
        return RouteRead(
            **{k: v for k, v in route._mapping.items() if k != "geometry"},
            geometry=route.geometry,
            stops=[RouteStopRead.model_validate(s) for s in stops],
            unreachable=[
                UnreachableStop(appointment_id=s.appointment_id, alert_id=s.alert_id, location_id=s.location_id,
                                reason="Not connected to the start by the road network.")
                for s in stops if not s.reachable
            ],
        )

    def find_coverage_gaps(self, query: CoverageGapQuery) -> CoverageGapReport:
        """SD-006: for each patrol area with required hours, the required period of that day minus the
        union of the cars' schedules (minus each car's unavailability, RT-009). Lists the home visits
        in the area that overlap an uncovered period."""
        tz = self._settings.tz
        day_start, day_end = local_day_bounds(query.date, tz)
        schedules = self._schedules.list_for_day(postgres_day_of_week(day_start))
        areas, _ = self._areas.search(AreaType.patrol.value, 500, 0)
        if query.area_ids:
            unknown = set(query.area_ids) - {a.area_id for a in areas}
            if unknown:
                raise NotFound("Patrol area", ", ".join(str(u) for u in sorted(unknown)))
            areas = [a for a in areas if a.area_id in query.area_ids]
        areas = [a for a in areas if a.required_from is not None and a.required_to is not None]

        def at(clock: time) -> datetime:
            return datetime.combine(query.date, clock, tzinfo=tz)

        gaps, fully_covered = [], []
        for area in areas:
            required = (at(area.required_from), at(area.required_to))
            covered = []
            for sch in (x for x in schedules if x.area_id == area.area_id):
                window = (at(sch.start_time), at(sch.end_time))
                away = [(u.starts_at, u.ends_at) for u in self._unavailability.active_for("patrol_car_id", sch.patrol_car_id, *window)]
                covered += _subtract([window], away)
            uncovered = _subtract([required], _union(covered))
            if not uncovered:
                fully_covered.append(area.area_id)
                continue
            affected = {}
            for start, end in uncovered:
                for visit in self._appointments.home_visits_in_area(area.area_id, start, end):
                    affected[visit.appointment_id] = visit
            gaps.append(CoverageGap(
                area=CoverageAreaRead(area_id=area.area_id, area_name=area.area_name, area_type=area.area_type,
                                      geometry=area.geometry),
                required_from=area.required_from,
                required_to=area.required_to,
                uncovered_periods=[TimePeriod(starts_at=a, ends_at=b) for a, b in uncovered],
                affected_appointments=[AppointmentBrief.model_validate(v) for v in affected.values()],
            ))
        return CoverageGapReport(date=query.date, computed_at=now_in(tz), gaps=gaps, fully_covered_area_ids=fully_covered)




def _union(periods: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    """Merge overlapping or touching periods."""
    merged: list[tuple[datetime, datetime]] = []
    for start, end in sorted(periods):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _subtract(periods: list[tuple[datetime, datetime]], holes: list[tuple[datetime, datetime]]):
    """`periods` minus every period in `holes`."""
    result = list(periods)
    for h_start, h_end in holes:
        nxt = []
        for start, end in result:
            if h_end <= start or h_start >= end:
                nxt.append((start, end))
                continue
            if start < h_start:
                nxt.append((start, h_start))
            if h_end < end:
                nxt.append((h_end, end))
        result = nxt
    return result
