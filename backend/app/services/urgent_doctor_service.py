"""Urgent doctor for an emergency (GFR-013).

FR v4: an emergency (RT-005) brings a patrol car and a doctor to the patient.

* The administrator picks the car to send (RT-006 proposes cars by travel time).
* If a doctor rides in that car now (it is out on home visits: a home-visit slot names the car),
  that doctor attends and is proposed first. Otherwise the system proposes doctors on duty now:
  weekly hours cover the present, not unavailable, the right specialty when one is given. Free
  doctors come first. The administrator assigns one, who joins the car.
* Bookings of the attending doctor during the urgent visit are moved out of the way: each gets a
  replacement at its best alternative time (GFR-010, GFR-011). If there is none, it is cancelled.
  Either way the patient is notified and can accept, choose another option or cancel (RT-012).
  Team update 2026-12-20: the home visits of the dispatched car itself are NOT moved. They stay on the
  car's route after the emergency stop (RT-007): the emergency takes a queue number, everyone after it
  moves down one, and patients whose arrival moves by more than the threshold are notified (RT-011).
* The emergency becomes an urgent home-visit appointment: the alert's patient and location, the
  doctor and the car, triage level = the alert's urgency level, starting now.
* The alert records the attending doctor (`assigned_doctor_id`, which Neo4j shows as
  EmergencyAlert-[:ASSIGNED_TO]->Doctor) and becomes `dispatched`. The doctor and the car's crew are
  notified. Everything is logged in `plan_change_log` (SY-001) in one transaction.
"""

import logging
from datetime import datetime, timedelta

from neo4j import Driver
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.db_errors import database_errors
from app.core.errors import ApiError, Conflict, NotFound
from app.core.security import Principal
from app.core.timeutils import postgres_day_of_week
from app.core.timewindows import window_at
from app.repositories.postgres.alert_repository import AlertRepository
from app.repositories.postgres.appointment_repository import AppointmentRepository
from app.repositories.postgres.doctor_repository import DoctorRepository
from app.repositories.postgres.notification_repository import NotificationRepository
from app.repositories.postgres.patrol_car_repository import PatrolCarRepository
from app.repositories.postgres.plan_change_repository import PlanChangeRepository
from app.repositories.postgres.unavailability_repository import UnavailabilityRepository
from app.schemas.briefs import DoctorBrief
from app.schemas.enums import Modality
from app.schemas.scheduling import AlternativesQuery
from app.schemas.urgent_doctor import (
    DoctorAssignmentCreate,
    DoctorAssignmentRead,
    MovedBooking,
    UrgentDoctorCandidate,
    UrgentDoctorCandidateList,
    UrgentDoctorQuery,
)
from app.services.booking_service import BookingService

OPEN = ("open", "dispatched")
log = logging.getLogger(__name__)


class UrgentDoctorService:
    def __init__(self, session: Session, settings: Settings, graph: Driver | None = None) -> None:
        self._session = session
        self._settings = settings
        self._graph = graph
        self._alerts = AlertRepository(session)
        self._doctors = DoctorRepository(session)
        self._cars = PatrolCarRepository(session)
        self._appointments = AppointmentRepository(session)
        self._notes = NotificationRepository(session)

    def _db_now(self) -> datetime:
        return self._session.execute(text("SELECT now()")).scalar_one()

    def _alert(self, alert_id: int, *, for_update: bool = False):
        alert = self._alerts.get(alert_id, for_update=for_update)
        if alert is None:
            raise NotFound("Emergency alert", alert_id)
        return alert

    def _ranked(self, patrol_car_id: int | None, specialty_code: str | None, start: datetime, end: datetime):
        """(doctor riding in the car or None, candidates: car doctor first, then free doctors, then fewest bookings)."""
        car_doctor = self._doctors.doctor_in_car(patrol_car_id, start, end) if patrol_car_id else None
        local = start.astimezone(self._settings.tz)
        rows = self._doctors.on_duty(postgres_day_of_week(local), local.time(), start, end, specialty_code,
                                     include_doctor_id=car_doctor, patrol_car_id=patrol_car_id)
        return car_doctor, sorted(rows, key=lambda r: (r.doctor_id != car_doctor, len(r.bookings), r.doctor_id))

    # ------------------------------------------------------------ proposals
    def candidates(self, alert_id: int, query: UrgentDoctorQuery) -> UrgentDoctorCandidateList:
        alert = self._alert(alert_id)
        if query.patrol_car_id is not None and self._cars.get(query.patrol_car_id) is None:
            raise NotFound("Patrol car", query.patrol_car_id)
        start = self._db_now()
        end = start + timedelta(minutes=query.duration_minutes)
        car_doctor, ranked = self._ranked(query.patrol_car_id, query.specialty_code, start, end)
        reason = None
        if alert.status not in OPEN or alert.assigned_doctor_id is not None:
            reason = f"Alert {alert_id} is {alert.status} and already has doctor {alert.assigned_doctor_id}."
        elif not ranked:
            reason = "No doctor is on duty and available right now."
        return UrgentDoctorCandidateList(
            alert_id=alert_id, patrol_car_id=query.patrol_car_id, starts_at=start, ends_at=end,
            candidates=[
                UrgentDoctorCandidate(
                    rank=i, doctor=DoctorBrief(doctor_id=r.doctor_id, full_name=r.full_name, specialty_code=r.specialty_code),
                    rides_in_car=r.doctor_id == car_doctor, free_now=not r.bookings, bookings_to_move=list(r.bookings),
                )
                for i, r in enumerate(ranked, 1)
            ],
            no_match_reason=reason,
        )

    # ------------------------------------------------------------ assignment
    def _move_out_of_the_way(self, appointment_id: int, start: datetime, end: datetime, principal: Principal):
        """Rebook one booking at its best alternative outside [start, end); cancel it if there is none.

        Returns (appointment the patient now has, or the cancelled one; replacement id or None).
        """
        replacement = None
        if self._graph is not None:
            from app.services.scheduling_service import SchedulingService   # avoids an import cycle
            options = SchedulingService(self._session, self._graph, self._settings).list_appointment_alternatives(
                appointment_id, AlternativesQuery(), principal).options
            for option in options:
                if option.slot.starts_at < end and option.slot.ends_at > start:
                    continue   # the urgent visit needs the doctor and the car then
                savepoint = self._session.begin_nested()
                try:
                    replacement = BookingService(self._session, self._settings).reschedule_in_transaction(
                        appointment_id, option.slot.slot_id, option.doctor.doctor_id, principal)
                    savepoint.commit()
                    break
                except (ApiError, DBAPIError):
                    savepoint.rollback()   # that option was taken meanwhile; try the next one
        if replacement is None:
            self._appointments.update(appointment_id, {"status": "cancelled"})
        return replacement

    def _refresh_route(self, alert_id: int, patrol_car_id: int, principal: Principal) -> None:
        """RT-007: after the moves, the car's route drops the moved bookings; the emergency stays first."""
        from app.repositories.postgres.routing_repository import RoutingRepository
        from app.services.dispatch_service import DispatchService

        dispatch = self._alerts.confirmed_dispatch(alert_id)
        if dispatch is None or dispatch.patrol_car_id != patrol_car_id or not RoutingRepository(self._session).has_road_network():
            return
        try:
            DispatchService(self._session, self._settings, self._graph).insert_alert_stop(
                patrol_car_id, self._alerts.get(alert_id), principal)
            self._session.commit()
        except ApiError as error:
            self._session.rollback()
            log.warning("GFR-013: route of car %s not refreshed: %s", patrol_car_id, error.detail)

    def assign(self, alert_id: int, body: DoctorAssignmentCreate, principal: Principal) -> DoctorAssignmentRead:
        with database_errors(self._session, overlap_code="booking_conflict"):
            alert = self._alert(alert_id, for_update=True)   # locked until commit
            if alert.status not in OPEN or alert.assigned_doctor_id is not None:
                raise Conflict("alert_not_open", f"Alert {alert_id} is {alert.status} and cannot get a doctor now.")
            doctor = self._doctors.get(body.doctor_id)
            if doctor is None:
                raise NotFound("Doctor", body.doctor_id)
            car = self._cars.get(body.patrol_car_id)
            if car is None:
                raise NotFound("Patrol car", body.patrol_car_id)
            start = self._db_now()
            end = start + timedelta(minutes=body.duration_minutes)
            if car.status == "unavailable" or UnavailabilityRepository(self._session).active_for(
                    "patrol_car_id", body.patrol_car_id, start, end):
                raise Conflict("car_unavailable", f"Patrol car {body.patrol_car_id} is unavailable now.")
            car_doctor, ranked = self._ranked(body.patrol_car_id, None, start, end)
            match = next((r for r in ranked if r.doctor_id == body.doctor_id), None)
            if match is None:
                raise Conflict("doctor_not_available", f"Doctor {body.doctor_id} is not on duty or is unavailable now.")

            # bookings of the doctor elsewhere during the urgent visit (the car's own home visits stay on its
            # route after the emergency stop and are renumbered, RT-007)
            in_the_way = sorted(set(match.bookings))
            moved, sent = [], 0
            for appointment_id in in_the_way:
                original = self._appointments.get(appointment_id)
                replacement = self._move_out_of_the_way(appointment_id, start, end, principal)
                moved.append(MovedBooking(appointment_id=appointment_id, replacement_appointment_id=replacement))
                new_row = self._appointments.get(replacement) if replacement else None
                sent += self._notes.notify(
                    self._notes.user_of_patient(original.patient_id), "doctor_unavailable",
                    {"reason": "urgent_case", "moved_from": appointment_id, "appointment_id": replacement or appointment_id,
                     "old_start": original.scheduled_start, "new_start": new_row.scheduled_start if new_row else None,
                     "needs_choice": replacement is not None, "already_moved": True,
                     "message": ("Your doctor was called to an emergency. Your visit was moved to the new time; "
                                 "accept it, choose another option, or cancel.") if replacement else
                                ("Your doctor was called to an emergency and no other time was free. "
                                 "Your visit was cancelled; please send a new request.")},
                    replacement or appointment_id,
                )

            urgent_id = self._appointments.insert(dict(
                patient_id=alert.patient_id, doctor_id=body.doctor_id, patrol_car_id=body.patrol_car_id,
                location_id=alert.location_id, modality=Modality.offline.value,
                scheduled_start=start, scheduled_end=end, triage_level=alert.urgency_level, status="confirmed",
                time_window=window_at(start, self._settings.tz),   # its queue number comes with the route (RT-007)
            ))
            self._alerts.assign_doctor(alert_id, body.doctor_id, urgent_id)
            dispatch = {"alert_id": alert_id, "appointment_id": urgent_id, "patrol_car_id": body.patrol_car_id,
                        "address": alert.address, "urgency_level": alert.urgency_level, "starts_at": start}
            sent += self._notes.notify(self._notes.user_of_doctor(body.doctor_id), "dispatch",
                                       {**dispatch, "message": "Emergency: join the patrol car for an urgent home visit."},
                                       urgent_id)
            for user_id in self._notes.crew_users_of_car(body.patrol_car_id, start, end):
                sent += self._notes.notify(user_id, "dispatch",
                                           {**dispatch, "doctor_id": body.doctor_id, "message": "Emergency dispatch."},
                                           urgent_id)
            PlanChangeRepository(self._session).append(
                "alert", f"emergency_alert:{alert_id}",
                {"doctor_id": body.doctor_id, "patrol_car_id": body.patrol_car_id, "bookings": in_the_way},
                {"urgent_appointment_id": urgent_id, "doctor_id": body.doctor_id, "patrol_car_id": body.patrol_car_id,
                 "doctor_was_in_car": body.doctor_id == car_doctor,
                 "moved": [m.model_dump() for m in moved]},
                principal.user_id,
            )
            self._session.commit()
        self._refresh_route(alert_id, body.patrol_car_id, principal)
        appointment = BookingService(self._session, self._settings).get_appointment(urgent_id, principal)
        return DoctorAssignmentRead(
            alert_id=alert_id,
            doctor=DoctorBrief(doctor_id=doctor.doctor_id, full_name=doctor.full_name, specialty_code=doctor.specialty_code),
            patrol_car_id=body.patrol_car_id, urgent_appointment=appointment,
            moved_appointment_ids=[m.appointment_id for m in moved], moved=moved, notifications_sent=sent,
        )
