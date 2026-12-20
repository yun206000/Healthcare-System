"""Real-time changes to the schedule (RT-008 ... RT-012) and the plan change log (SY-001).

* RT-008 / RT-009: a doctor (for themselves) or the administrator marks a doctor, patrol car or crew
  member unavailable for a window. Team update 2026-12-20: patients book time windows, so a doctor is
  unavailable for whole windows (08:30 or 13:30 to 12:00 or 17:00) or whole days; cars and crew for any
  times. The window is saved in `resource_unavailability`, which every
  search and booking already treats as busy (GFR-009). The answer lists the active appointments
  that need the resource during the window.
  - Doctor: each affected patient gets a `doctor_unavailable` notification with the best
    alternative (GFR-010). The appointment stays as it is until the patient answers (RT-012).
  - Patrol car: the car's status becomes `unavailable` while the window covers the present.
    Its visits are proposed to other cars (RT-010). A visit that no car can take gets a
    `reassignment` notification with an alternative for the patient (RT-012).
* RT-010: the administrator moves a visit to one of the proposed cars. The doctor moves with the
  visit: the doctor's home-visit slot gets the receiving car (ADM-002 one doctor per car).
* RT-007: a visit an emergency delays by >= ETA_CHANGE_NOTIFY_MINUTES can move to another car that
  carries a doctor with the same specialty who is free at that time: the visit is rebooked on that
  doctor's slot (GFR-011) at the same time. `GET /reassignment-proposals?route_id=` of the emergency
  route lists these visits (reason `delay_threshold`); `POST /reassignments` moves one. Visits no car
  can take get alternatives (RT-012) when the dispatch is confirmed (see DispatchService).
* RT-011: route planning (SD-003) notifies patients whose arrival time moved by at least
  `ETA_CHANGE_NOTIFY_MINUTES` (see `eta_changes` and `SpatialService.plan_route`).
* RT-012: the patient answers a notification: accept the proposed time, choose another option
  from the alternatives, cancel, or reject.
* SY-001: each change above writes a `plan_change_log` row in the same transaction
  (`PlanChangeRepository.append`); `GET /plan-changes` is served by `plan_change_service.PlanChangeLog`.
"""

from datetime import datetime

from neo4j import Driver
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.db_errors import database_errors
from app.core.errors import ApiError, Conflict, NotFound
from app.core.security import Principal
from app.core.timewindows import whole_windows
from app.repositories.postgres.appointment_repository import AppointmentRepository
from app.repositories.postgres.crew_repository import CrewRepository
from app.repositories.postgres.doctor_repository import DoctorRepository
from app.repositories.postgres.notification_repository import NotificationRepository
from app.repositories.postgres.patrol_car_repository import PatrolCarRepository
from app.repositories.postgres.plan_change_repository import PlanChangeRepository
from app.repositories.postgres.route_repository import RouteRepository
from app.repositories.postgres.unavailability_repository import UnavailabilityRepository
from app.schemas.briefs import AppointmentBrief, PatrolCarBrief
from app.schemas.common import Page
from app.schemas.enums import AppointmentStatus, NotificationResponse, ResourceType, Role, is_home_visit
from app.schemas.realtime import (
    NotificationFilter,
    NotificationRead,
    NotificationUpdate,
    ReassignmentCandidate,
    ReassignmentCreate,
    ReassignmentProposal,
    ReassignmentProposalFilter,
    ReassignmentRead,
    ResourceUnavailabilityCreate,
    ResourceUnavailabilityCreated,
    ResourceUnavailabilityFilter,
    ResourceUnavailabilityRead,
)
from app.schemas.scheduling import AlternativesQuery, AppointmentUpdate, BookingOption
from app.services.booking_service import BookingService
from app.services.paging import to_page

CITY_SPEED_KMH = 30.0   # RT-010 estimate of the extra driving time from the extra distance
TRIGGERS = {ResourceType.doctor: "doctor_unavailable", ResourceType.patrol_car: "car_unavailable",
            ResourceType.crew_member: "manual"}
ANSWERABLE = {"doctor_unavailable", "reassignment"}   # notifications that ask the patient to choose (RT-012)


def eta_changes(old: dict[int, datetime], new: dict[int, datetime], threshold_minutes: int) -> list[tuple[int, datetime, datetime]]:
    """RT-011: (appointment_id, old ETA, new ETA) for visits whose arrival moved by >= threshold.

    `old` / `new` map appointment ids to the planned arrival in the previous and the new route.
    Visits that are new to the route or dropped from it are not ETA changes.
    """
    changed = []
    for appointment_id, new_eta in new.items():
        old_eta = old.get(appointment_id)
        if old_eta is not None and new_eta is not None:
            if abs((new_eta - old_eta).total_seconds()) >= threshold_minutes * 60:
                changed.append((appointment_id, old_eta, new_eta))
    return changed


def _brief(row) -> AppointmentBrief:
    return AppointmentBrief(
        appointment_id=row.appointment_id, patient_id=row.patient_id, doctor_id=row.doctor_id,
        patrol_car_id=row.patrol_car_id, location_id=row.location_id, modality=row.modality,
        scheduled_start=row.scheduled_start, scheduled_end=row.scheduled_end, status=row.status,
    )


def _option_payload(option: BookingOption | None) -> dict | None:
    if option is None:
        return None
    return {"option_id": option.option_id, "doctor_id": option.doctor.doctor_id, "doctor_name": option.doctor.full_name,
            "slot_id": option.slot.slot_id, "starts_at": option.slot.starts_at, "ends_at": option.slot.ends_at}


class RealtimeService:
    def __init__(self, session: Session, settings: Settings, graph: Driver | None = None) -> None:
        self._session = session
        self._settings = settings
        self._graph = graph
        self._windows = UnavailabilityRepository(session)
        self._notes = NotificationRepository(session)
        self._plans = PlanChangeRepository(session)
        self._appointments = AppointmentRepository(session)
        self._doctors = DoctorRepository(session)
        self._cars = PatrolCarRepository(session)

    # ------------------------------------------------------------ helpers
    def _db_now(self) -> datetime:
        return self._session.execute(text("SELECT now()")).scalar_one()

    def _best_alternative(self, appointment_id: int, principal: Principal) -> BookingOption | None:
        """The first GFR-010 alternative for an appointment (needs Neo4j), or None."""
        if self._graph is None:
            return None
        from app.services.scheduling_service import SchedulingService   # scheduling imports booking; avoid a cycle
        options = SchedulingService(self._session, self._graph, self._settings).list_appointment_alternatives(
            appointment_id, AlternativesQuery(), principal,
        ).options
        return options[0] if options else None

    def _check_resource(self, body: ResourceUnavailabilityCreate, principal: Principal) -> None:
        if principal.role == Role.doctor:
            if body.resource_type != ResourceType.doctor or body.resource_id != principal.doctor_id:
                raise ApiError(403, "forbidden", "A doctor can only mark themselves unavailable.")
        lookup = {
            ResourceType.doctor: (self._doctors.get, "Doctor"),
            ResourceType.patrol_car: (self._cars.get, "Patrol car"),
            ResourceType.crew_member: (CrewRepository(self._session).get, "Crew member"),
        }
        get, what = lookup[body.resource_type]
        if get(body.resource_id) is None:
            raise NotFound(what, body.resource_id)

    # ------------------------------------------------------------ RT-008 / RT-009 unavailability
    def mark_unavailable(self, body: ResourceUnavailabilityCreate, principal: Principal) -> ResourceUnavailabilityCreated:
        self._check_resource(body, principal)
        if body.resource_type == ResourceType.doctor and not whole_windows(body.starts_at, body.ends_at, self._settings.tz):
            raise ApiError(422, "not_a_time_window",
                           "A doctor is unavailable for whole time windows: from 08:30 or 13:30 to 12:00 or 17:00 "
                           "(or whole days, from 00:00 to 00:00).")
        now = self._db_now()
        if body.ends_at <= now:
            raise ApiError(422, "window_in_past", "The unavailability window has already ended.")
        kind = body.resource_type.value
        with database_errors(self._session):
            window_id = self._windows.create(kind, body.resource_id, body.starts_at, body.ends_at, body.reason,
                                             principal.user_id)
            affected = self._windows.affected_appointments(kind, body.resource_id, body.starts_at, body.ends_at)
            notified = 0
            if body.resource_type == ResourceType.doctor:
                for row in affected:   # RT-008 -> RT-012: propose the best alternative, the patient decides
                    option = self._best_alternative(row.appointment_id, principal)
                    notified += self._notes.notify(
                        self._notes.user_of_patient(row.patient_id), "doctor_unavailable",
                        {"reason": "doctor_unavailable", "unavailability_id": window_id,
                         "appointment_id": row.appointment_id, "scheduled_start": row.scheduled_start,
                         "needs_choice": True, "proposed_option": _option_payload(option),
                         "message": "Your doctor is unavailable at this time. Accept the proposed time, "
                                    "choose another option, or cancel."},
                        row.appointment_id,
                    )
            elif body.resource_type == ResourceType.patrol_car:
                if body.starts_at <= now < body.ends_at:
                    self._cars.update(body.resource_id, {"status": "unavailable"})
                for row in affected:   # RT-010: visits no car can take get alternatives (RT-012)
                    if is_home_visit(row.modality) and not self._candidates(row):
                        option = self._best_alternative(row.appointment_id, principal)
                        notified += self._notes.notify(
                            self._notes.user_of_patient(row.patient_id), "reassignment",
                            {"reason": "no_patrol_car", "unavailability_id": window_id,
                             "appointment_id": row.appointment_id, "scheduled_start": row.scheduled_start,
                             "needs_choice": True, "proposed_option": _option_payload(option),
                             "message": "No patrol car can take your home visit at this time. Accept the "
                                        "proposed time, choose another option, or cancel."},
                            row.appointment_id,
                        )
            self._plans.append(
                TRIGGERS[body.resource_type], f"resource_unavailability:{window_id}",
                {"appointments": [_brief(r).model_dump(mode="json") for r in affected]},
                {"unavailability_id": window_id, "resource_type": kind, "resource_id": body.resource_id,
                 "starts_at": body.starts_at, "ends_at": body.ends_at, "patients_notified": notified},
                principal.user_id,
            )
            self._session.commit()
        return ResourceUnavailabilityCreated(
            unavailability=ResourceUnavailabilityRead.model_validate(self._windows.get(window_id)),
            affected_appointments=[_brief(r) for r in affected],
        )

    def list_unavailabilities(self, filters: ResourceUnavailabilityFilter, principal: Principal) -> Page[ResourceUnavailabilityRead]:
        resource_type = filters.resource_type.value if filters.resource_type else None
        resource_id = filters.resource_id
        if principal.role == Role.doctor:   # a doctor sees their own windows
            resource_type, resource_id = "doctor", principal.doctor_id
        rows, total = self._windows.search(resource_type, resource_id, filters.active_at, filters.limit, filters.offset)
        return to_page(rows, total, filters, ResourceUnavailabilityRead)

    def delete_unavailability(self, unavailability_id: int, principal: Principal) -> None:
        row = self._windows.get(unavailability_id)
        if row is None or (principal.role == Role.doctor and
                           (row.resource_type != "doctor" or row.resource_id != principal.doctor_id)):
            raise NotFound("Unavailability", unavailability_id)
        with database_errors(self._session):
            self._windows.delete(unavailability_id)
            if row.resource_type == "patrol_car":   # back in service when no other window covers now
                car = self._cars.get(row.resource_id)
                if car.status == "unavailable" and not self._windows.car_has_active_window(row.resource_id, self._db_now()):
                    self._cars.update(row.resource_id, {"status": "idle"})
            self._session.commit()

    # ------------------------------------------------------------ RT-010 reassignment
    def _candidates(self, visit) -> list[ReassignmentCandidate]:
        """Other cars that can take the visit: GFR-008 eligibility (area, schedule, crew, equipment,
        not busy, not unavailable), and no other doctor riding in them at that time."""
        tz = self._settings.tz
        rows = self._cars.available_for_visit(
            None, visit.location_id, visit.scheduled_start.astimezone(tz), visit.scheduled_end.astimezone(tz),
            self._doctors.required_equipment(visit.doctor_id), excluded_appointment_id=visit.appointment_id,
        )
        seen, candidates = set(), []
        for row in rows:
            if row.patrol_car_id == visit.patrol_car_id or row.patrol_car_id in seen:
                continue
            if self._doctors.other_doctor_in_car(row.patrol_car_id, visit.doctor_id, visit.scheduled_start,
                                                 visit.scheduled_end):
                continue
            seen.add(row.patrol_car_id)
            km = round(2 * float(row.distance_m or 0) / 1000, 2)   # out to the visit and back
            candidates.append(ReassignmentCandidate(
                rank=len(candidates) + 1,
                patrol_car=PatrolCarBrief(patrol_car_id=row.patrol_car_id, plate_number=row.plate_number, status=row.status),
                added_distance_km=km, added_minutes=round(km / CITY_SPEED_KMH * 60, 1),
            ))
        return candidates

    # ------------------------------------------------------------ RT-007 delayed visits
    def delay_candidates(self, visit) -> list[ReassignmentCandidate]:
        """Other cars free at the visit's time that carry a doctor with the same specialty, who is free
        then (GFR-008, GFR-009); nearest first."""
        tz = self._settings.tz
        doctor = self._doctors.get(visit.doctor_id)
        rows = self._cars.available_for_visit(
            None, visit.location_id, visit.scheduled_start.astimezone(tz), visit.scheduled_end.astimezone(tz),
            self._doctors.required_equipment(visit.doctor_id), excluded_appointment_id=visit.appointment_id,
        )
        seen, candidates = set(), []
        for row in rows:
            if row.patrol_car_id == visit.patrol_car_id or row.patrol_car_id in seen:
                continue
            seen.add(row.patrol_car_id)
            slot = self._doctors.free_car_slot_at(row.patrol_car_id, doctor.specialty_code, visit.location_id,
                                                  visit.scheduled_start, visit.scheduled_end)
            if slot is None:
                continue
            km = round(2 * float(row.distance_m or 0) / 1000, 2)
            candidates.append(ReassignmentCandidate(
                rank=len(candidates) + 1,
                patrol_car=PatrolCarBrief(patrol_car_id=row.patrol_car_id, plate_number=row.plate_number, status=row.status),
                added_distance_km=km, added_minutes=round(km / CITY_SPEED_KMH * 60, 1), doctor_id=slot.doctor_id,
            ))
        return candidates

    def offer_alternatives(self, visit, principal: Principal, reason: str, message: str) -> int:
        """RT-012: notify the patient with the best GFR-010 alternative; the visit stays until they answer.
        Not twice for the same visit while the first question is open."""
        if self._notes.open_choice_exists(visit.appointment_id, "reassignment"):
            return 0
        option = self._best_alternative(visit.appointment_id, principal)
        return self._notes.notify(
            self._notes.user_of_patient(visit.patient_id), "reassignment",
            {"reason": reason, "appointment_id": visit.appointment_id, "scheduled_start": visit.scheduled_start,
             "needs_choice": True, "proposed_option": _option_payload(option), "message": message},
            visit.appointment_id,
        )

    def _delay_proposals(self, route_id: int, filters: ReassignmentProposalFilter) -> list[ReassignmentProposal]:
        threshold = self._settings.eta_change_notify_minutes
        proposals = []
        for stop in RouteRepository(self._session).stops(route_id):
            if stop.appointment_id is None or (stop.delay_minutes or 0) < threshold:
                continue
            visit = self._appointments.get(stop.appointment_id)
            if visit.status not in (AppointmentStatus.requested, AppointmentStatus.confirmed):
                continue
            candidates = self.delay_candidates(visit)
            proposals.append(ReassignmentProposal(
                appointment=_brief(visit), from_patrol_car_id=visit.patrol_car_id, reason="delay_threshold",
                candidates=candidates, reassignable=bool(candidates),
                not_reassignable_reason=None if candidates else
                "No other car carries a free doctor with this specialty at that time; the patient was offered alternatives.",
            ))
        return proposals[filters.offset:filters.offset + filters.limit]

    def reassignment_proposals(self, filters: ReassignmentProposalFilter) -> list[ReassignmentProposal]:
        if filters.route_id is not None:
            route = RouteRepository(self._session).get(filters.route_id)
            if route is None:
                raise NotFound("Route", filters.route_id)
            if route.reason == "emergency":
                return self._delay_proposals(filters.route_id, filters)
        car_id = filters.patrol_car_id
        visits = self._windows.car_unavailable_visits(car_id)
        if filters.route_id is not None:
            stops = {s.appointment_id for s in RouteRepository(self._session).stops(filters.route_id)}
            visits = [v for v in visits if v.appointment_id in stops]
        proposals = []
        for visit in visits[filters.offset:filters.offset + filters.limit]:
            candidates = self._candidates(visit)
            proposals.append(ReassignmentProposal(
                appointment=_brief(visit), from_patrol_car_id=visit.patrol_car_id, reason="car_unavailable",
                candidates=candidates, reassignable=bool(candidates),
                not_reassignable_reason=None if candidates else
                "No other patrol car covers the area with crew and equipment at that time; the patient was offered alternatives.",
            ))
        return proposals

    def reassign(self, body: ReassignmentCreate, principal: Principal) -> ReassignmentRead:
        with database_errors(self._session, overlap_code="booking_conflict"):
            visit = self._appointments.get(body.appointment_id, for_update=True)
            if visit is None:
                raise NotFound("Appointment", body.appointment_id)
            if visit.status not in (AppointmentStatus.requested, AppointmentStatus.confirmed) or visit.patrol_car_id is None:
                raise Conflict("not_reassignable", "Only active home visits with a patrol car can be reassigned.")
            if body.to_patrol_car_id == visit.patrol_car_id:
                raise Conflict("same_car", "The visit is already served by this car.")
            if not self._windows.active_for("patrol_car_id", visit.patrol_car_id, visit.scheduled_start,
                                            visit.scheduled_end):
                return self._move_delayed(visit, body, principal)   # RT-007: the car is fine, the visit is late
            if body.to_patrol_car_id not in {c.patrol_car.patrol_car_id for c in self._candidates(visit)}:
                raise Conflict("car_not_eligible", f"Patrol car {body.to_patrol_car_id} cannot take this visit at that time.")

            from_car = visit.patrol_car_id
            self._appointments.update(visit.appointment_id, {"patrol_car_id": body.to_patrol_car_id})
            if visit.slot_id is not None:
                # the doctor moves to the receiving car for the whole time window, and so do the other home
                # visits of that window (team update 2026-12-20: one slot = one window)
                self._doctors.move_slot_to_car(visit.slot_id, body.to_patrol_car_id)
                self._session.execute(text(
                    "UPDATE appointment SET patrol_car_id = :car, updated_at = now() "
                    "WHERE slot_id = :slot AND status IN ('requested', 'confirmed') AND patrol_car_id IS DISTINCT FROM :car"
                ), {"slot": visit.slot_id, "car": body.to_patrol_car_id})

            message = {"appointment_id": visit.appointment_id, "from_patrol_car_id": from_car,
                       "to_patrol_car_id": body.to_patrol_car_id, "scheduled_start": visit.scheduled_start}
            sent = self._notes.notify(self._notes.user_of_patient(visit.patient_id), "reassignment",
                                      {**message, "message": "Another patrol car will bring your doctor at the same time."},
                                      visit.appointment_id)
            sent += self._notes.notify(self._notes.user_of_doctor(visit.doctor_id), "reassignment",
                                       {**message, "message": "You ride in another patrol car for this visit."},
                                       visit.appointment_id)
            for user_id in self._notes.crew_users_of_car(body.to_patrol_car_id, visit.scheduled_start, visit.scheduled_end):
                sent += self._notes.notify(user_id, "reassignment", {**message, "message": "A visit was added to your car."},
                                           visit.appointment_id)
            route_date = visit.scheduled_start.astimezone(self._settings.tz).date()
            routes = RouteRepository(self._session)
            old_route = routes.active_for(from_car, route_date)
            change_id = self._plans.append(
                "car_unavailable", f"appointment:{visit.appointment_id}",
                {"appointment_id": visit.appointment_id, "patrol_car_id": from_car,
                 "route_id": old_route.route_id if old_route else None},
                {"appointment_id": visit.appointment_id, "patrol_car_id": body.to_patrol_car_id},
                principal.user_id,
            )
            self._session.commit()

        to_route, note = self._replan(body.to_patrol_car_id, route_date)
        return ReassignmentRead(
            appointment=_brief(self._appointments.get(visit.appointment_id)), from_patrol_car_id=from_car,
            from_route_id=old_route.route_id if old_route else None, to_route=to_route, route_note=note,
            plan_change_id=change_id, notifications_sent=sent,
        )

    def _move_delayed(self, visit, body: ReassignmentCreate, principal: Principal) -> ReassignmentRead:
        """RT-007: rebook a delayed visit at the same time with the doctor riding in the chosen car."""
        candidate = next((c for c in self.delay_candidates(visit)
                          if c.patrol_car.patrol_car_id == body.to_patrol_car_id), None)
        if candidate is None:
            raise Conflict("car_not_eligible", f"Patrol car {body.to_patrol_car_id} has no free doctor with this "
                                               "specialty at that time.")
        slot = self._doctors.free_car_slot_at(body.to_patrol_car_id, self._doctors.get(visit.doctor_id).specialty_code,
                                              visit.location_id, visit.scheduled_start, visit.scheduled_end)
        new_id = BookingService(self._session, self._settings).reschedule_in_transaction(
            visit.appointment_id, slot.slot_id, slot.doctor_id, principal)
        message = {"appointment_id": new_id, "moved_from": visit.appointment_id, "from_patrol_car_id": visit.patrol_car_id,
                   "to_patrol_car_id": body.to_patrol_car_id, "doctor_id": slot.doctor_id,
                   "scheduled_start": visit.scheduled_start}
        sent = self._notes.notify(self._notes.user_of_patient(visit.patient_id), "reassignment",
                                  {**message, "message": "Your doctor was called to an emergency. Another doctor with the "
                                                         "same specialty comes at the same time."}, new_id)
        sent += self._notes.notify(self._notes.user_of_doctor(slot.doctor_id), "reassignment",
                                   {**message, "message": "A delayed visit was added to your home visits."}, new_id)
        for user_id in self._notes.crew_users_of_car(body.to_patrol_car_id, visit.scheduled_start, visit.scheduled_end):
            sent += self._notes.notify(user_id, "reassignment", {**message, "message": "A visit was added to your car."},
                                       new_id)
        route_date = visit.scheduled_start.astimezone(self._settings.tz).date()
        old_route = RouteRepository(self._session).active_for(visit.patrol_car_id, route_date)
        change_id = self._plans.append(
            "alert", f"appointment:{visit.appointment_id}",
            {"appointment_id": visit.appointment_id, "patrol_car_id": visit.patrol_car_id, "doctor_id": visit.doctor_id,
             "route_id": old_route.route_id if old_route else None},
            {"appointment_id": new_id, "patrol_car_id": body.to_patrol_car_id, "doctor_id": slot.doctor_id},
            principal.user_id,
        )
        self._session.commit()
        to_route, note = self._replan(body.to_patrol_car_id, route_date)
        self._replan(visit.patrol_car_id, route_date)   # the old car's route drops the visit, keeps the emergency
        return ReassignmentRead(
            appointment=_brief(self._appointments.get(new_id)), from_patrol_car_id=visit.patrol_car_id,
            from_route_id=old_route.route_id if old_route else None, to_route=to_route, route_note=note,
            plan_change_id=change_id, notifications_sent=sent,
        )

    def _replan(self, patrol_car_id: int, route_date):
        """New route version for the receiving car (reason `reassignment`; needs the road network)."""
        from app.services.spatial_service import SpatialService
        spatial = SpatialService(self._session, self._settings)
        try:
            result = spatial.replan_remaining(patrol_car_id, route_date, "reassignment")
        except ApiError as error:
            self._session.rollback()
            return None, f"No new route was planned: {error.detail}"
        if result is None:
            return None, "The receiving car has no visits left to plan that day."
        self._session.commit()
        return spatial.get_route(result["route_id"], None), None

    # ------------------------------------------------------------ RT-011 / RT-012 notifications
    def list_notifications(self, filters: NotificationFilter, principal: Principal) -> Page[NotificationRead]:
        rows, total = self._notes.search(principal.user_id, filters.unread_only, filters.limit, filters.offset)
        return to_page(rows, total, filters, NotificationRead)

    def respond(self, notification_id: int, body: NotificationUpdate, principal: Principal) -> NotificationRead:
        note = self._notes.get(notification_id, for_update=True)
        if note is None or note.recipient_user_id != principal.user_id:
            raise NotFound("Notification", notification_id)
        answer = body.response
        if body.selected_option_id is not None and answer is None:
            answer = NotificationResponse.accepted
        if answer is None:   # only marking it read
            self._notes.answer(notification_id, None, bool(body.read), None)
            self._session.commit()
            return NotificationRead.model_validate(self._notes.get(notification_id))

        if note.response is not None:
            raise Conflict("already_answered", f"Notification {notification_id} was already answered ({note.response}).")
        payload = note.payload or {}
        if note.kind not in ANSWERABLE or not payload.get("needs_choice") or note.appointment_id is None:
            raise Conflict("nothing_to_answer", "This notification does not ask for a choice.")

        booking = BookingService(self._session, self._settings)
        result: dict = {"answered_by": principal.user_id}
        if answer == NotificationResponse.cancelled:
            booking.update_appointment(note.appointment_id, AppointmentUpdate(status=AppointmentStatus.cancelled), principal)
            result["appointment_id"] = note.appointment_id
        elif answer == NotificationResponse.accepted:
            option = self._chosen_option(note, payload, body.selected_option_id, principal)
            if option is None:   # the system already moved the visit (GFR-013): accepting keeps it
                result["appointment_id"] = note.appointment_id
            else:
                moved = booking.update_appointment(
                    note.appointment_id, AppointmentUpdate(slot_id=option["slot_id"], doctor_id=option["doctor_id"]), principal,
                )
                result.update(new_appointment_id=moved.appointment_id, chosen_option=option)
        # rejected: the answer is recorded; the administrator follows up
        self._notes.answer(notification_id, answer.value, True, result)
        self._session.commit()
        return NotificationRead.model_validate(self._notes.get(notification_id))

    def _chosen_option(self, note, payload: dict, selected_option_id: str | None, principal: Principal) -> dict | None:
        if selected_option_id is None:
            if payload.get("already_moved"):
                return None
            if payload.get("proposed_option") is None:
                raise Conflict("no_proposal", "There is no proposed time; choose an option from the alternatives.")
            return payload["proposed_option"]
        from app.services.scheduling_service import SchedulingService
        if self._graph is None:
            raise ApiError(503, "graph_unavailable", "Alternatives need the graph database.")
        options = SchedulingService(self._session, self._graph, self._settings).list_appointment_alternatives(
            note.appointment_id, AlternativesQuery(), principal).options
        match = next((o for o in options if o.option_id == selected_option_id), None)
        if match is None:
            raise Conflict("option_not_available", f"Option {selected_option_id} is not among the current alternatives.")
        return _option_payload(match)
