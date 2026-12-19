"""Graph-backed scheduling: care requests (PAT-002), options (GFR-007..010), booking (GFR-011)."""

import datetime as dt
from typing import Literal

from pydantic import AwareDatetime, Field, model_validator

from app.schemas.briefs import CrewBrief, DoctorBrief, PatrolCarBrief
from app.schemas.common import ApiModel, ApiRequest, Id, PageQuery, QueryModel
from app.schemas.enums import AppointmentStatus, CareRequestStatus, Modality, SlotSetting, SlotType, TimeWindow, UrgencyLevel
from app.schemas.spatial import LocationRead


class GraphFreshness(ApiModel):
    """GFR-005: set when failed/pending outbox rows exist for entities used in the answer."""

    graph_may_be_stale: bool = False
    stale_entities: list[str] = Field(default_factory=list, examples=[["doctor:12", "appointment:301"]])


# ---------------------------------------------------------------- care requests (PAT-002)
class CareRequestCreate(ApiRequest):
    patient_id: Id
    location_id: Id | None = Field(default=None, description="Default: the patient's primary home location.")
    modality: Modality
    window_start: AwareDatetime
    window_end: AwareDatetime
    specialty_code: str | None = None
    preferred_doctor_id: Id | None = None
    notes: str | None = Field(default=None, max_length=2000)

    @model_validator(mode="after")
    def _check_window(self):
        if self.window_end <= self.window_start:
            raise ValueError("window_end must be after window_start")
        return self


class CareRequestUpdate(ApiRequest):
    status: Literal[CareRequestStatus.cancelled] | None = Field(default=None, description="Only cancellation.")
    notes: str | None = Field(default=None, max_length=2000)


class CareRequestRead(ApiModel):
    request_id: int
    patient_id: int
    location_id: int
    modality: Modality
    window_start: AwareDatetime
    window_end: AwareDatetime
    specialty_code: str | None = None
    preferred_doctor_id: int | None = None
    notes: str | None = None
    status: CareRequestStatus
    submitted_by: int
    submitted_at: AwareDatetime
    updated_at: AwareDatetime


class CareRequestFilter(PageQuery):
    patient_id: Id | None = None
    status: CareRequestStatus | None = None


# ---------------------------------------------------------------- slots
class SlotRead(ApiModel):
    slot_id: int
    doctor_id: int
    starts_at: AwareDatetime
    ends_at: AwareDatetime
    slot_type: SlotType
    setting: SlotSetting | None = Field(default=None, description="hospital or home_visit; None: v2 data, either setting.")
    patrol_car_id: int | None = Field(default=None, description="The car the doctor rides in (home_visit slots).")
    is_free: bool = Field(description="A place is left in the window and the doctor is not unavailable.")
    time_window: TimeWindow | None = Field(default=None, description="Regular slots: the window the slot is.")
    capacity: int | None = Field(default=None, description="Places in the window: 10 hospital + remote, 5 home visits.")
    booked: int | None = Field(default=None, description="Places taken (booked, confirmed or done).")


class SlotFilter(QueryModel):
    starts_from: AwareDatetime
    starts_before: AwareDatetime
    free_only: bool = True


# ---------------------------------------------------------------- candidates and options (GFR-007..010)
class DoctorCandidate(ApiModel):
    rank: int
    doctor: DoctorBrief
    clinic_id: int
    slot: SlotRead
    fits_requested_window: bool
    previous_doctor: bool = Field(description="Doctor-TREATED-patient exists in the graph.")


class DoctorCandidateList(GraphFreshness):
    request_id: int
    candidates: list[DoctorCandidate]
    no_match_reason: str | None = None


class PatrolCarCandidate(ApiModel):
    rank: int
    patrol_car: PatrolCarBrief
    area_id: int
    patrol_schedule_id: int
    crew_on_shift: list[CrewBrief]
    has_required_equipment: bool
    travel_minutes: float | None = Field(default=None, description="Tie-break from SD-005, when available.")


class PatrolCarCandidateList(GraphFreshness):
    request_id: int
    slot_id: int
    candidates: list[PatrolCarCandidate]
    no_match_reason: str | None = None


class PatrolCarCandidateQuery(QueryModel):
    slot_id: Id


class BookingOption(ApiModel):
    option_id: str = Field(description="Stable display key. Submit the doctor, slot and optional car IDs to book.", examples=["d12-s3401-c3"])
    rank: int
    kind: Literal["as_requested", "alternative"]
    alternative_reason: Literal["other_time_same_doctor", "other_doctor_same_time", "other_time_other_doctor"] | None = None
    doctor: DoctorBrief
    slot: SlotRead
    patrol_car: PatrolCarBrief | None = Field(default=None, description="Set for offline (home visit) requests.")
    previous_doctor: bool


class BookingOptionList(GraphFreshness):
    request_id: int | None = None
    appointment_id: int | None = Field(default=None, description="Set when listing alternatives for an appointment.")
    options: list[BookingOption]
    no_match_reason: str | None = Field(default=None, description="Why nothing matched the requested time, if so.")


OPTION_SEARCH_DAYS = 3
MAX_RESCHEDULE_DAYS = 14


class AlternativesQuery(QueryModel):
    search_days: int = Field(default=OPTION_SEARCH_DAYS, ge=0, le=MAX_RESCHEDULE_DAYS, description="How far around the original time to look.")


# ---------------------------------------------------------------- appointments (GFR-011, ADM-001)
class AppointmentCreate(ApiRequest):
    """Book one option of a care request. The doctor, slot and car are re-checked for conflicts."""

    care_request_id: Id
    doctor_id: Id
    slot_id: Id
    patrol_car_id: Id | None = Field(default=None, description="Required for offline (home visit) requests.")


class AppointmentUpdate(ApiRequest):
    status: AppointmentStatus | None = None
    triage_level: UrgencyLevel | None = None
    slot_id: Id | None = Field(default=None, description="Choose a replacement slot from the alternatives.")
    doctor_id: Id | None = Field(default=None, description="Defaults to the original doctor.")
    patrol_car_id: Id | None = Field(default=None, description="Defaults to the original car for a home visit.")

    @model_validator(mode="after")
    def _check_reschedule(self):
        if self.slot_id is None:
            if self.doctor_id is not None or self.patrol_car_id is not None or self.status == AppointmentStatus.rescheduled:
                raise ValueError("Rescheduling requires slot_id.")
        elif self.status not in (None, AppointmentStatus.rescheduled):
            raise ValueError("A replacement slot cannot be combined with another status change.")
        return self


class AppointmentRead(ApiModel):
    appointment_id: int
    patient_id: int
    doctor: DoctorBrief
    patrol_car: PatrolCarBrief | None = None
    crew: list[CrewBrief] = Field(default_factory=list, description="Crew on shift on the car at the visit time.")
    location: LocationRead
    slot_id: int | None = None
    care_request_id: int | None = None
    modality: Modality
    scheduled_start: AwareDatetime
    scheduled_end: AwareDatetime
    video_link: str | None = Field(default=None, description="v3: video-call link from the hospital system (remote only).")
    triage_level: UrgencyLevel | None = None
    status: AppointmentStatus
    updated_at: AwareDatetime
    time_window: TimeWindow | None = Field(
        default=None, description="The booked window (morning 08:30-12:00, afternoon 13:30-17:00); scheduled_start/end are its times.")
    queue_number: int | None = Field(
        default=None, description="Place in the doctor's queue for this window. Hospital and remote: booking order. "
                                  "Home visits: route order, None until the route is planned (show only the window).")
    now_serving: int | None = Field(
        default=None, description="The current number of the same doctor's window (lowest number still waiting).")
    eta: AwareDatetime | None = Field(
        default=None, description="Home visits: planned arrival on the car's active route (same as the live map).")
    has_diagnosis: bool = Field(default=False, description="A diagnosis exists for this appointment (New diagnosis disabled).")


class CrewAppointmentRead(ApiModel):
    """Visit information for crew working on the appointment's patrol car."""

    appointment_id: int
    patrol_car: PatrolCarBrief
    location: LocationRead
    scheduled_start: AwareDatetime
    scheduled_end: AwareDatetime
    status: AppointmentStatus


class AppointmentFilter(PageQuery):
    date: dt.date | None = Field(default=None, description="Calendar day in the application time zone.")
    area_id: Id | None = None
    patient_id: Id | None = None
    doctor_id: Id | None = None
    patrol_car_id: Id | None = None
    modality: Modality | None = None
    status: AppointmentStatus | None = None
    hide_cancelled: bool = Field(default=False, description="Leave out cancelled and rescheduled bookings (New diagnosis tab).")
