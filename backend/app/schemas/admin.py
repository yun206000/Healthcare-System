"""Administration (ADM-002) and user accounts (SY-002)."""

import datetime as dt
from datetime import date, time
from ipaddress import IPv4Address, IPv6Address

from pydantic import AwareDatetime, EmailStr, Field, SecretStr, model_validator

from app.core.timewindows import WINDOWS
from app.schemas.common import ApiModel, ApiRequest, DayOfWeek, Id, PageQuery, Point, TimeWindowRequest
from app.schemas.enums import AuthEvent, CrewRole, CrewStatus, EquipmentStatus, PatrolCarStatus, Role, SlotSetting, SlotType


# ---------------------------------------------------------------- specialties
class SpecialtyCreate(ApiRequest):
    specialty_code: str = Field(pattern=r"^[A-Z][A-Z0-9_]{1,19}$", examples=["CARDIO"])
    name: str = Field(min_length=1, max_length=200)
    required_equipment_type: str | None = Field(default=None, description="GFR-008: a car must carry this type.")


class SpecialtyRead(ApiModel):
    specialty_code: str
    name: str
    required_equipment_type: str | None = None
    updated_at: AwareDatetime


# ---------------------------------------------------------------- clinics
class ClinicCreate(ApiRequest):
    name: str = Field(min_length=1, max_length=200)
    phone: str | None = Field(default=None, max_length=30)
    location_id: Id


class ClinicUpdate(ApiRequest):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    phone: str | None = Field(default=None, max_length=30)
    location_id: Id | None = None


class ClinicRead(ApiModel):
    clinic_id: int
    name: str
    phone: str | None = None
    location_id: int
    updated_at: AwareDatetime


# ---------------------------------------------------------------- doctors and weekly availability
class DoctorCreate(ApiRequest):
    full_name: str = Field(min_length=1, max_length=200)
    license_no: str = Field(min_length=1, max_length=50)
    specialty_code: str
    phone: str | None = Field(default=None, max_length=30)
    email: EmailStr | None = None
    clinic_id: Id
    practice_area_id: Id | None = None


class DoctorUpdate(ApiRequest):
    full_name: str | None = Field(default=None, min_length=1, max_length=200)
    specialty_code: str | None = None
    phone: str | None = Field(default=None, max_length=30)
    email: EmailStr | None = None
    clinic_id: Id | None = None
    practice_area_id: Id | None = None


class DoctorRead(ApiModel):
    doctor_id: int
    full_name: str
    license_no: str
    specialty_code: str
    phone: str | None = None
    email: str | None = None
    clinic_id: int
    practice_area_id: int | None = None
    updated_at: AwareDatetime


class DoctorFilter(PageQuery):
    specialty_code: str | None = None
    clinic_id: Id | None = None
    practice_area_id: Id | None = None


class DoctorAvailabilityCreate(ApiRequest):
    day_of_week: DayOfWeek
    start_time: time = Field(description="Regular hours: 08:30 (morning window) or 13:30 (afternoon window).")
    end_time: time = Field(description="Regular hours: 12:00 (morning window) or 17:00 (afternoon window).")
    slot_type: SlotType = Field(default=SlotType.regular,
                                description="regular: one whole time window. emergency: on-call hours, any times.")
    setting: SlotSetting = Field(
        default=SlotSetting.hospital,
        description="hospital: hospital appointments and remote diagnosis. home_visit: the doctor rides in patrol_car_id.",
    )
    patrol_car_id: Id | None = Field(default=None, description="Required for home_visit hours, not allowed otherwise.")

    @model_validator(mode="after")
    def _check_times(self):
        if self.end_time <= self.start_time:
            raise ValueError("end_time must be after start_time")
        # team update 2026-12-20: patients book a time window, so regular hours are exactly one window
        if self.slot_type == SlotType.regular and (self.start_time, self.end_time) not in WINDOWS.values():
            raise ValueError("regular hours must be a whole time window: 08:30-12:00 (morning) or 13:30-17:00 (afternoon)")
        if (self.setting == SlotSetting.home_visit) != (self.patrol_car_id is not None):
            raise ValueError("patrol_car_id is required for home_visit hours and not allowed for hospital hours")
        return self


class DoctorAvailabilityRead(ApiModel):
    availability_id: int
    doctor_id: int
    day_of_week: int
    start_time: time
    end_time: time
    slot_type: SlotType
    setting: SlotSetting | None = Field(default=None, description="None: hours entered before settings existed (either setting).")
    patrol_car_id: int | None = None
    updated_at: AwareDatetime


# ---------------------------------------------------------------- patrol cars
class PatrolCarCreate(ApiRequest):
    plate_number: str = Field(min_length=2, max_length=20)
    vehicle_model: str | None = Field(default=None, max_length=100)
    depot_location_id: Id | None = None


class PatrolCarUpdate(ApiRequest):
    vehicle_model: str | None = Field(default=None, max_length=100)
    status: PatrolCarStatus | None = None
    depot_location_id: Id | None = None


class PatrolCarRead(ApiModel):
    patrol_car_id: int
    plate_number: str
    vehicle_model: str | None = None
    status: PatrolCarStatus
    current_position: Point | None = None
    last_seen_at: AwareDatetime | None = None
    depot_location_id: int | None = None
    updated_at: AwareDatetime


class PatrolCarFilter(PageQuery):
    status: PatrolCarStatus | None = None


# ---------------------------------------------------------------- crew members and shifts
class CrewMemberCreate(ApiRequest):
    full_name: str = Field(min_length=1, max_length=200)
    role: CrewRole
    license_no: str | None = Field(default=None, max_length=50)
    phone: str | None = Field(default=None, max_length=30)


class CrewMemberUpdate(ApiRequest):
    full_name: str | None = Field(default=None, min_length=1, max_length=200)
    role: CrewRole | None = None
    license_no: str | None = Field(default=None, max_length=50)
    phone: str | None = Field(default=None, max_length=30)
    status: CrewStatus | None = None


class CrewMemberRead(ApiModel):
    crew_member_id: int
    full_name: str
    role: CrewRole
    license_no: str | None = None
    phone: str | None = None
    status: CrewStatus
    updated_at: AwareDatetime


class CrewMemberFilter(PageQuery):
    role: CrewRole | None = None
    status: CrewStatus | None = None


class CrewAssignmentCreate(TimeWindowRequest):
    """A crew shift on a car: [starts_at, ends_at) -> car_crew_assignment.shift_start/shift_end."""

    patrol_car_id: Id
    crew_member_id: Id


class CrewAssignmentRead(ApiModel):
    assignment_id: int
    patrol_car_id: int
    crew_member_id: int
    shift_start: AwareDatetime
    shift_end: AwareDatetime
    updated_at: AwareDatetime


class CrewAssignmentFilter(PageQuery):
    patrol_car_id: Id | None = None
    crew_member_id: Id | None = None
    date: dt.date | None = Field(default=None, description="Shifts overlapping this day (application time zone).")


# ---------------------------------------------------------------- equipment and car equipment
class EquipmentCreate(ApiRequest):
    name: str = Field(min_length=1, max_length=200)
    equipment_type: str = Field(min_length=1, max_length=100, examples=["ECG", "oxygen"])
    description: str | None = Field(default=None, max_length=2000)


class EquipmentUpdate(ApiRequest):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    equipment_type: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=2000)


class EquipmentRead(ApiModel):
    equipment_id: int
    name: str
    equipment_type: str
    description: str | None = None
    updated_at: AwareDatetime


class EquipmentFilter(PageQuery):
    equipment_type: str | None = None


class CarEquipmentCreate(ApiRequest):
    equipment_id: Id
    quantity: int = Field(ge=0)
    expiration_date: date | None = None
    status: EquipmentStatus = EquipmentStatus.ok


class CarEquipmentUpdate(ApiRequest):
    quantity: int | None = Field(default=None, ge=0)
    expiration_date: date | None = None
    status: EquipmentStatus | None = None


class CarEquipmentRead(ApiModel):
    car_equipment_id: int
    patrol_car_id: int
    equipment: EquipmentRead
    quantity: int
    expiration_date: date | None = None
    status: EquipmentStatus
    updated_at: AwareDatetime


# ---------------------------------------------------------------- user accounts (SY-002)
class UserCreate(ApiRequest):
    """`doctor_id` / `crew_member_id` / `patient_id` must match the role (schema CHECK)."""

    username: str = Field(min_length=3, max_length=100)
    password: SecretStr = Field(min_length=8)
    role: Role
    doctor_id: Id | None = None
    crew_member_id: Id | None = None
    patient_id: Id | None = None

    @model_validator(mode="after")
    def _link_matches_role(self):
        links = {Role.doctor: self.doctor_id, Role.crew: self.crew_member_id, Role.patient: self.patient_id}
        for role, value in links.items():
            if (self.role == role) != (value is not None):
                raise ValueError(f"role '{self.role}' requires exactly the matching id (doctor_id/crew_member_id/patient_id)")
        return self


class UserUpdate(ApiRequest):
    password: SecretStr | None = Field(default=None, min_length=8)
    is_active: bool | None = None


class UserRead(ApiModel):
    user_id: int
    username: str
    role: Role
    doctor_id: int | None = None
    crew_member_id: int | None = None
    patient_id: int | None = None
    is_active: bool
    updated_at: AwareDatetime


class UserFilter(PageQuery):
    role: Role | None = None
    is_active: bool | None = None


class AuthLogFilter(PageQuery):
    username: str | None = None
    event: AuthEvent | None = None
    at_from: AwareDatetime | None = None
    at_before: AwareDatetime | None = None


class AuthLogRead(ApiModel):
    auth_log_id: int
    username: str
    user_id: int | None = None
    event: AuthEvent
    ip_address: IPv4Address | IPv6Address | None = None
    at: AwareDatetime
