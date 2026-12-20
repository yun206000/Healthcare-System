"""PostgreSQL side of scheduling: care requests (PAT-002), booking with conflict re-check
(GFR-011, GFR-009), appointments of a day with car, crew and doctor (ADM-001), doctor slots.

The graph side (doctor/car candidates and booking options from Neo4j, GFR-007 ... GFR-010)
stays in `scheduling_service.py`.

Who may see what (SY-002): admin everything; a patient their own requests and appointments;
a doctor their own appointments; crew the appointments of a car they have a shift on.
Anything not visible is answered with 404.

FR v4 rules (agreed 2026-12-08): patients may request and book home visits, but never choose the patrol
car. The car of a home visit is the one the doctor rides in during the slot (ADM-002), or, for a
slot without a car (v2 data), the nearest eligible car. Only the administrator may name a car.
A care request's time window must lie within the 14-day booking horizon (PAT-002).

Team update 2026-12-20: a slot is a whole time window (morning 08:30-12:00, afternoon 13:30-17:00)
shared by up to 10 hospital + remote appointments or 5 home visits of the doctor. The booking takes
the window's times; the database gives hospital and remote bookings their queue number (booking
order), route planning gives home visits theirs. Home visits cannot be booked once their window has
started (the route is running); hospital and remote bookings can, until the window ends.
"""

import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.db_errors import database_errors
from app.core.errors import ApiError, Conflict, NotFound
from app.core.security import Principal
from app.core.timeutils import local_day_bounds
from app.core.timewindows import capacity
from app.repositories.postgres.appointment_repository import AppointmentRepository
from app.repositories.postgres.care_request_repository import CareRequestRepository
from app.repositories.postgres.crew_repository import CrewRepository
from app.repositories.postgres.doctor_repository import DoctorRepository
from app.repositories.postgres.patient_repository import PatientRepository
from app.repositories.postgres.patrol_car_repository import PatrolCarRepository
from app.repositories.postgres.plan_change_repository import PlanChangeRepository
from app.repositories.postgres.schema_version import has_video_link
from app.schemas.briefs import CrewBrief, DoctorBrief, PatrolCarBrief
from app.schemas.common import Page
from app.schemas.enums import AppointmentStatus, CareRequestStatus, Modality, Role, is_home_visit, slot_setting
from app.schemas.scheduling import (
    MAX_RESCHEDULE_DAYS,
    OPTION_SEARCH_DAYS,
    AppointmentCreate,
    AppointmentFilter,
    AppointmentRead,
    AppointmentUpdate,
    CareRequestCreate,
    CareRequestFilter,
    CareRequestRead,
    CareRequestUpdate,
    SlotFilter,
    SlotRead,
)
from app.schemas.spatial import LocationRead
from app.services.paging import to_page

# The hospital system's video-call address for remote appointments (PAT-002, GFR-011). Synthetic for the demo.
VIDEO_BASE = "https://video.ignis-terra.example/room/"   # same as db/seed/make_seed.py

BOOKING_HORIZON_DAYS = 14                 # PAT-002: book at most two weeks ahead (slots exist that far)
WINDOW_START_GRACE = timedelta(minutes=5)  # tolerate client clocks a little behind the server


APPOINTMENT_TRANSITIONS = {
    AppointmentStatus.requested: {AppointmentStatus.confirmed, AppointmentStatus.cancelled},
    AppointmentStatus.confirmed: {AppointmentStatus.done, AppointmentStatus.cancelled},
}

class BookingService:
    def __init__(self, session: Session, settings: Settings) -> None:
        self._session = session
        self._settings = settings
        self._requests = CareRequestRepository(session)
        self._appointments = AppointmentRepository(session)
        self._crew = CrewRepository(session)
        self._doctors = DoctorRepository(session)
        self._patients = PatientRepository(session)

    # ------------------------------------------------------------ helpers
    @staticmethod
    def _own_patient(principal: Principal, patient_id: int) -> bool:
        return principal.role == Role.admin or (principal.role == Role.patient and principal.patient_id == patient_id)

    def _request_visible(self, request_id: int, principal: Principal):
        row = self._requests.get(request_id)
        if row is None or not self._own_patient(principal, row.patient_id):
            raise NotFound("Care request", request_id)
        return row

    def _appointment_visible(self, row, principal: Principal) -> bool:
        if principal.role == Role.admin:
            return True
        if principal.role == Role.patient:
            return principal.patient_id == row.patient_id
        if principal.role == Role.doctor:
            return principal.doctor_id == row.doctor_id
        if principal.role == Role.crew and row.patrol_car_id is not None and principal.crew_member_id:
            return self._crew.works_on_car(principal.crew_member_id, row.patrol_car_id, row.scheduled_start, row.scheduled_end)
        return False

    def _to_read(self, row) -> AppointmentRead:
        crew = self._crew.crew_on_shift(row.patrol_car_id, row.scheduled_start) if row.patrol_car_id else []
        return AppointmentRead(
            appointment_id=row.appointment_id,
            patient_id=row.patient_id,
            doctor=DoctorBrief(doctor_id=row.doctor_id, full_name=row.doctor_name, specialty_code=row.specialty_code,
                               specialty_name=row.specialty_name),
            patrol_car=PatrolCarBrief(patrol_car_id=row.patrol_car_id, plate_number=row.plate_number, status=row.car_status)
            if row.patrol_car_id else None,
            crew=[CrewBrief.model_validate(c) for c in crew],
            location=LocationRead(location_id=row.location_id, address=row.address, location_type=row.location_type,
                                  geometry=row.geometry, updated_at=row.location_updated_at),
            slot_id=row.slot_id,
            care_request_id=row.care_request_id,
            modality=row.modality,
            scheduled_start=row.scheduled_start,
            scheduled_end=row.scheduled_end,
            video_link=row.video_link,
            triage_level=row.triage_level,
            status=row.status,
            updated_at=row.updated_at,
            time_window=row.time_window,
            queue_number=row.queue_number,
            now_serving=row.now_serving if row.time_window else None,
            eta=row.eta if is_home_visit(row.modality) and row.status in ("requested", "confirmed") else None,
            has_diagnosis=row.has_diagnosis,
        )

    # ------------------------------------------------------------ care requests (PAT-002)
    def create_care_request(self, body: CareRequestCreate, principal: Principal) -> CareRequestRead:
        if not self._own_patient(principal, body.patient_id) or self._patients.get(body.patient_id) is None:
            raise NotFound("Patient", body.patient_id)
        now = datetime.now(UTC)
        horizon_end = local_day_bounds(now.astimezone(self._settings.tz).date(), self._settings.tz)[0] + timedelta(
            days=BOOKING_HORIZON_DAYS
        )
        if body.window_start < now - WINDOW_START_GRACE or body.window_end > horizon_end:
            raise ApiError(
                422, "outside_booking_horizon",
                f"The time window must start now or later and end by {horizon_end.isoformat()} "
                f"({BOOKING_HORIZON_DAYS} days ahead).",
            )
        modality = body.modality.value
        location_id = body.location_id
        if location_id is None:
            if modality == Modality.hospital:   # hospital appointments take place at the one hospital
                location_id = self._session.execute(text("SELECT min(location_id) FROM clinic")).scalar_one()
            else:                               # home visits and remote diagnosis: the patient's home
                home = self._patients.primary_location(body.patient_id)
                if home is None:
                    raise ApiError(422, "no_home_location", "The patient has no current home location; give location_id.")
                location_id = home.location_id
        elif modality == Modality.hospital and not self._session.execute(
            text("SELECT EXISTS (SELECT 1 FROM clinic WHERE location_id = :l)"), {"l": location_id}
        ).scalar_one():                  # a hospital appointment cannot take place at someone's home
            raise ApiError(422, "not_the_hospital", f"Location {location_id} is not the hospital; leave location_id out.")
        values = body.model_dump(mode="json", exclude={"location_id"})
        values.update(location_id=location_id, submitted_by=principal.user_id)
        with database_errors(self._session):
            row = self._requests.create(values)
            self._session.commit()
        return CareRequestRead.model_validate(row)

    def list_care_requests(self, filters: CareRequestFilter, principal: Principal) -> Page[CareRequestRead]:
        patient_id = principal.patient_id if principal.role == Role.patient else filters.patient_id
        status = filters.status.value if filters.status else None
        rows, total = self._requests.search(patient_id, status, filters.limit, filters.offset)
        return to_page(rows, total, filters, CareRequestRead)

    def get_care_request(self, request_id: int, principal: Principal) -> CareRequestRead:
        return CareRequestRead.model_validate(self._request_visible(request_id, principal))

    def update_care_request(self, request_id: int, body: CareRequestUpdate, principal: Principal) -> CareRequestRead:
        current = self._request_visible(request_id, principal)
        changes = body.model_dump(exclude_unset=True, mode="json")
        if changes.get("status") == CareRequestStatus.cancelled and current.status != CareRequestStatus.open:
            raise Conflict("request_not_open", f"Care request {request_id} is {current.status}; only open requests can be cancelled.")
        if not changes:
            return CareRequestRead.model_validate(current)
        with database_errors(self._session):
            row = self._requests.update(request_id, changes)
            self._session.commit()
        return CareRequestRead.model_validate(row)

    # ------------------------------------------------------------ booking (GFR-011 with the GFR-009 re-check)
    def book(self, body: AppointmentCreate, principal: Principal) -> AppointmentRead:
        request = self._request_visible(body.care_request_id, principal)
        doctor = self._doctors.get(body.doctor_id)
        if doctor is None:
            raise NotFound("Doctor", body.doctor_id)
        slot = self._doctors.get_slot(body.slot_id)
        if slot is None:
            raise NotFound("Slot", body.slot_id)
        home_visit = is_home_visit(request.modality)
        self._check_window_open(slot, home_visit)
        if slot.doctor_id != body.doctor_id:
            raise ApiError(422, "slot_not_of_doctor", f"Slot {body.slot_id} belongs to doctor {slot.doctor_id}.")
        if request.specialty_code and doctor.specialty_code != request.specialty_code:
            raise ApiError(422, "wrong_specialty", f"Doctor {body.doctor_id} is not a {request.specialty_code} doctor.")
        if not home_visit and body.patrol_car_id is not None:
            raise ApiError(422, "car_not_allowed", "Only home visits use a patrol car.")
        self._check_car_choice(principal, body.patrol_car_id)
        self._check_setting(slot, home_visit)
        car_id = body.patrol_car_id

        start, end = slot.starts_at, slot.ends_at
        if slot.slot_type != "regular":
            raise Conflict("unavailable", "Only regular slots can be selected for a care request.")
        with database_errors(self._session, overlap_code="booking_conflict"):
            # lock the request so two people cannot book it at the same moment
            status = self._session.execute(
                text("SELECT status FROM care_request WHERE request_id = :id FOR UPDATE"), {"id": request.request_id}
            ).scalar_one()
            if status != CareRequestStatus.open:
                raise Conflict("request_not_open", f"Care request {request.request_id} is already {status}.")
            start, end, car_id = self._validate_selection(
                slot.slot_id, body.doctor_id, request.patient_id, request.location_id, body.patrol_car_id,
                request.window_start, request.window_end, request.specialty_code, OPTION_SEARCH_DAYS,
                home_visit=home_visit,
            )
            values = dict(
                patient_id=request.patient_id, doctor_id=body.doctor_id, patrol_car_id=car_id,
                location_id=request.location_id, slot_id=body.slot_id, care_request_id=request.request_id,
                modality=request.modality, scheduled_start=start, scheduled_end=end,
                status=AppointmentStatus.confirmed.value,   # booked = confirmed: no step in this hospital approves bookings by hand
            )
            if request.modality == Modality.remote and has_video_link(self._session):   # PAT-002, GFR-011
                values["video_link"] = VIDEO_BASE + secrets.token_hex(5)
            appointment_id = self._appointments.insert(values)
            self._requests.update(request.request_id, {"status": CareRequestStatus.booked.value})
            self._session.commit()
        return self._to_read(self._appointments.get(appointment_id))

    def _validate_selection(
        self, slot_id: int, doctor_id: int, patient_id: int, location_id: int, car_id: int | None,
        window_start: datetime, window_end: datetime, specialty_code: str | None, search_days: int,
        *, except_id: int | None = None, home_visit: bool = True, preferred_car_id: int | None = None,
    ) -> tuple[datetime, datetime, int | None]:
        """Re-check the selection inside the booking transaction and return (start, end, car).

        `car_id` is the administrator's explicit choice (None: assign one). For a home visit the car is
        the one named on the slot, else `preferred_car_id` if still eligible, else the nearest eligible car.
        """
        # Serialize reservations for this patient across different care requests.
        self._session.execute(text("SELECT patient_id FROM patient WHERE patient_id = :id FOR NO KEY UPDATE"),
                              {"id": patient_id}).one()
        margin = timedelta(days=search_days)
        slot = self._doctors.lock_bookable_slot(
            slot_id, doctor_id, location_id, window_start.astimezone(UTC) - margin,
            window_end.astimezone(UTC) + margin, home_visit=home_visit,
        )
        doctor = self._doctors.get(doctor_id) if specialty_code is not None else None
        if slot is None or (specialty_code is not None and (doctor is None or doctor.specialty_code != specialty_code)):
            raise Conflict("booking_conflict", "The doctor or slot no longer fits the request's area, specialty or time window.")
        taken = self._doctors.window_bookings(slot_id, excluded_appointment_id=except_id)
        if taken >= capacity(slot.setting):
            raise Conflict("window_full", f"This time window is full ({taken} of {capacity(slot.setting)} places taken); "
                                          "choose another window.")
        free = self._doctors.free_regular_slots_for_request([slot_id], patient_id, excluded_appointment_id=except_id)
        if slot_id not in free:
            raise Conflict("booking_conflict", "The doctor or the patient is no longer available in this time window.")
        if not home_visit:
            return slot.starts_at, slot.ends_at, None
        if slot.patrol_car_id is not None:
            if car_id is not None and car_id != slot.patrol_car_id:
                raise ApiError(422, "car_not_of_slot",
                               f"During this slot the doctor rides in patrol car {slot.patrol_car_id}.")
            car_id = slot.patrol_car_id
        eligible = [row.patrol_car_id for row in PatrolCarRepository(self._session).available_for_visit(
            None, location_id, slot.starts_at.astimezone(self._settings.tz),
            slot.ends_at.astimezone(self._settings.tz), slot.required_equipment_type,
            patrol_car_id=car_id, excluded_appointment_id=except_id,
        )]
        if car_id is not None:
            if car_id not in eligible:
                raise Conflict("booking_conflict", "The patrol car, route, crew or equipment is no longer eligible.")
            return slot.starts_at, slot.ends_at, car_id
        if not eligible:
            raise Conflict("no_patrol_car", "No patrol car can take this home visit at that time.")
        chosen = preferred_car_id if preferred_car_id in eligible else eligible[0]
        return slot.starts_at, slot.ends_at, chosen

    @staticmethod
    def _check_window_open(slot, home_visit: bool) -> None:
        """Home visits: not once the window has started (the car's route is running; only emergencies change
        it). Hospital and remote: until the window ends (they join the end of the queue)."""
        now = datetime.now(UTC)
        if home_visit and slot.starts_at <= now:
            raise Conflict("window_started", f"Slot {slot.slot_id}: home visits for this time window can no longer be "
                                             "booked because the window has started; choose a later window.")
        if slot.ends_at <= now:
            raise Conflict("slot_in_past", f"Slot {slot.slot_id} has already ended; choose a later window.")

    @staticmethod
    def _check_car_choice(principal: Principal, car_id: int | None) -> None:
        """Patients book home visits but never choose the patrol car (FR v4)."""
        if car_id is not None and principal.role != Role.admin:
            raise ApiError(403, "car_assigned_by_system",
                           "The patrol car is assigned by the system or the administrator; leave patrol_car_id out.")

    @staticmethod
    def _check_setting(slot, home_visit: bool) -> None:
        """ADM-002: home visits use home_visit slots; hospital and remote use hospital slots."""
        needed = slot_setting(home_visit)
        setting = getattr(slot, "setting", None)
        if setting is not None and setting != needed:
            raise ApiError(422, "wrong_slot_setting", f"Slot {slot.slot_id} is a {setting} slot; this visit needs a {needed} slot.")

    # ------------------------------------------------------------ appointments (ADM-001)
    def list_appointments(self, filters: AppointmentFilter, principal: Principal) -> Page[AppointmentRead]:
        day_start = day_end = None
        if filters.date is not None:
            day_start, day_end = local_day_bounds(filters.date, self._settings.tz)
        patient_id, doctor_id = filters.patient_id, filters.doctor_id
        crew_member_id = None
        if principal.role == Role.patient:
            patient_id = principal.patient_id
            if patient_id is None:
                raise ApiError(403, "forbidden", "A linked patient is required.")
        elif principal.role == Role.doctor:
            doctor_id = principal.doctor_id
            if doctor_id is None:
                raise ApiError(403, "forbidden", "A linked doctor is required.")
        elif principal.role == Role.crew:
            crew_member_id = principal.crew_member_id
            if crew_member_id is None:
                raise ApiError(403, "forbidden", "A linked crew member is required.")
            if patient_id is not None or doctor_id is not None:
                raise ApiError(403, "forbidden", "Crew cannot filter visits by patient or doctor.")
        rows, total = self._appointments.search(
            day_start, day_end, filters.area_id, patient_id, doctor_id, filters.patrol_car_id,
            filters.modality.value if filters.modality else None, filters.status.value if filters.status else None,
            filters.limit, filters.offset, crew_member_id=crew_member_id, hide_cancelled=filters.hide_cancelled,
        )
        return to_page(rows, total, filters, AppointmentRead, self._to_read)

    def get_appointment(self, appointment_id: int, principal: Principal) -> AppointmentRead:
        row = self._appointments.get(appointment_id)
        if row is None or not self._appointment_visible(row, principal):
            raise NotFound("Appointment", appointment_id)
        return self._to_read(row)

    def update_appointment(self, appointment_id: int, body: AppointmentUpdate, principal: Principal) -> AppointmentRead:
        with database_errors(self._session, overlap_code="booking_conflict"):
            row = self._appointments.get(appointment_id, for_update=True)
            if row is None or not self._appointment_visible(row, principal):
                raise NotFound("Appointment", appointment_id)
            status = AppointmentStatus(row.status)
            new_status = body.status or status
            has_triage = "triage_level" in body.model_fields_set
            if principal.role == Role.patient and (
                has_triage or (body.slot_id is None and body.status != AppointmentStatus.cancelled)
            ):
                raise ApiError(403, "forbidden", "Patients can only cancel or reschedule their own appointments.")
            triage = body.triage_level if has_triage else row.triage_level
            result_id = appointment_id
            if body.slot_id is not None:
                result_id = self._replace_appointment(row, body, principal, triage)
            else:
                if new_status != status and new_status not in APPOINTMENT_TRANSITIONS.get(status, set()):
                    raise Conflict("invalid_appointment_status", "This appointment cannot move to the requested status.")
                if triage != row.triage_level and status not in APPOINTMENT_TRANSITIONS:
                    raise Conflict("appointment_not_active", "Only active appointments can be re-triaged.")
                if new_status != status or triage != row.triage_level:
                    self._appointments.update(appointment_id, {"status": new_status.value, "triage_level": triage})
                if new_status != status and new_status == AppointmentStatus.cancelled:
                    self._log_plan_change(row, self._appointments.get(appointment_id), principal)
            self._session.commit()
        return self._to_read(self._appointments.get(result_id))

    def reschedule_in_transaction(self, appointment_id: int, slot_id: int, doctor_id: int, principal: Principal) -> int:
        """Move an active appointment to another slot without committing; returns the replacement id.

        Used when the system moves bookings for an emergency (GFR-013). Same checks as a reschedule.
        """
        row = self._appointments.get(appointment_id, for_update=True)
        if row is None:
            raise NotFound("Appointment", appointment_id)
        return self._replace_appointment(row, AppointmentUpdate(slot_id=slot_id, doctor_id=doctor_id), principal,
                                         row.triage_level)

    def _replace_appointment(self, row, body: AppointmentUpdate, principal: Principal, triage: int | None) -> int:
        if row.status not in APPOINTMENT_TRANSITIONS:
            raise Conflict("appointment_not_active", "Only active appointments can be rescheduled.")
        if body.slot_id == row.slot_id:
            raise Conflict("booking_conflict", "Choose a different slot for the replacement.")
        doctor_id = body.doctor_id or row.doctor_id
        if principal.role == Role.doctor and doctor_id != principal.doctor_id:
            raise ApiError(403, "forbidden", "Doctors can only reschedule to their own slots.")
        home_visit = is_home_visit(row.modality)
        if not home_visit and body.patrol_car_id is not None:
            raise ApiError(422, "invalid_car_selection", "A patrol car is required for home visits only.")
        self._check_car_choice(principal, body.patrol_car_id)
        new_slot = self._doctors.get_slot(body.slot_id)
        if new_slot is None:
            raise NotFound("Slot", body.slot_id)
        self._check_window_open(new_slot, home_visit)
        self._check_setting(new_slot, home_visit)
        request = self._requests.get(row.care_request_id) if row.care_request_id is not None else None
        specialty = request.specialty_code if request is not None else row.specialty_code
        start, end, car_id = self._validate_selection(
            body.slot_id, doctor_id, row.patient_id, row.location_id, body.patrol_car_id, row.scheduled_start,
            row.scheduled_end, specialty, MAX_RESCHEDULE_DAYS, except_id=row.appointment_id,
            home_visit=home_visit, preferred_car_id=row.patrol_car_id,
        )
        self._appointments.update(row.appointment_id, {"status": AppointmentStatus.rescheduled.value})
        replacement_id = self._appointments.insert({
            "patient_id": row.patient_id, "doctor_id": doctor_id, "patrol_car_id": car_id,
            "location_id": row.location_id, "slot_id": body.slot_id, "care_request_id": row.care_request_id,
            "modality": row.modality, "scheduled_start": start, "scheduled_end": end, "triage_level": triage,
            "status": AppointmentStatus.confirmed.value,   # the new time is confirmed at once, like a new booking
            **({"video_link": row.video_link or VIDEO_BASE + secrets.token_hex(5)}
               if row.modality == Modality.remote and has_video_link(self._session) else {}),   # the call link moves along
        })
        self._log_plan_change(row, self._appointments.get(replacement_id), principal)
        return replacement_id

    def _log_plan_change(self, old, new, principal: Principal) -> None:
        fields = {"appointment_id", "slot_id", "scheduled_start", "scheduled_end", "status", "triage_level",
                  "time_window", "queue_number"}
        old_plan = self._to_read(old).model_dump(mode="json", include=fields)
        new_plan = self._to_read(new).model_dump(mode="json", include=fields)
        old_plan.update(doctor_id=old.doctor_id, patrol_car_id=old.patrol_car_id)
        new_plan.update(doctor_id=new.doctor_id, patrol_car_id=new.patrol_car_id)
        PlanChangeRepository(self._session).append("manual", f"appointment:{old.appointment_id}",
                                                   old_plan, new_plan, principal.user_id)

    # ------------------------------------------------------------ doctor slots
    def list_slots(self, doctor_id: int, filters: SlotFilter) -> list[SlotRead]:
        if self._doctors.get(doctor_id) is None:
            raise NotFound("Doctor", doctor_id)
        rows = self._doctors.slots(doctor_id, filters.starts_from, filters.starts_before, filters.free_only)
        return [SlotRead.model_validate(r) for r in rows]
