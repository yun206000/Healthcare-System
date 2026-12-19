"""Enumerations shared by request/response models.

Every value set mirrors a CHECK constraint in `design/schema_tables.sql`, so the API
rejects (422) anything the database would reject. Keep them in sync with `design/model.py`.
"""

from enum import IntEnum, StrEnum


class Role(StrEnum):  # app_user.role
    patient = "patient"
    doctor = "doctor"
    crew = "crew"
    admin = "admin"
    custodian = "custodian"


class AuthEvent(StrEnum):  # auth_log.event
    login = "login"
    logout = "logout"
    login_failed = "login_failed"


class Modality(StrEnum):  # appointment / care_request / diagnosis .modality
    """The three services of FR v4 (PAT-002); the database CHECK accepts exactly these."""

    hospital = "Hospital"  # at the hospital; no patrol car
    offline = "Offline"    # home care visit: the doctor rides in the patrol car (an emergency is an urgent one, GFR-013)
    remote = "Remote"      # video call; the appointment carries the hospital system's video_link


class AreaType(StrEnum):
    patrol = "patrol"
    practice = "practice"


class LocationType(StrEnum):
    home = "home"
    clinic = "clinic"
    depot = "depot"
    emergency = "emergency"
    other = "other"


class PatrolCarStatus(StrEnum):
    idle = "idle"
    en_route = "en_route"
    on_visit = "on_visit"
    unavailable = "unavailable"


class CrewRole(StrEnum):
    driver = "driver"
    paramedic = "paramedic"
    nurse = "nurse"


class CrewStatus(StrEnum):
    active = "active"
    inactive = "inactive"


class CoverageType(StrEnum):  # patrol_schedule.coverage_type
    routine = "routine"
    emergency = "emergency"


class SlotType(StrEnum):  # doctor_availability / doctor_slot .slot_type
    regular = "regular"
    emergency = "emergency"


class SlotSetting(StrEnum):  # doctor_availability / doctor_slot .setting (ADM-002)
    """Where the doctor works during these hours. NULL in the database: v2 data, either setting."""

    hospital = "hospital"      # hospital appointments and remote diagnosis
    home_visit = "home_visit"  # the doctor rides in a patrol car


# The one place that decides what a home visit is; every service and repository uses these two.
class TimeWindow(StrEnum):  # appointment.time_window (team update 2026-12-20)
    """Patients book a window, the same for every doctor: morning 08:30-12:00, afternoon 13:30-17:00."""

    morning = "morning"
    afternoon = "afternoon"


def is_home_visit(modality: Modality | str) -> bool:
    """A home care visit (`Offline`): it needs a patrol car, a `home_visit` slot and a patient in the
    doctor's area. `Hospital` and `Remote` need none of these."""
    return modality == Modality.offline


def slot_setting(home_visit: bool) -> str:
    """The doctor slot setting a visit needs (GFR-007, ADM-002); slots without a setting fit both."""
    return (SlotSetting.home_visit if home_visit else SlotSetting.hospital).value


class AlertSource(StrEnum):  # emergency_alert.source (RT-005)
    phone = "phone"    # the patient or a guardian phoned; the administrator entered it
    doctor = "doctor"  # raised by a doctor (or by the administrator for a doctor)


class CallerRelationship(StrEnum):  # emergency_alert.caller_relationship
    self_ = "self"
    guardian = "guardian"
    family = "family"
    other = "other"


class EquipmentStatus(StrEnum):  # car_equipment.status
    ok = "ok"
    expired = "expired"
    broken = "broken"


class CareRequestStatus(StrEnum):
    open = "open"
    booked = "booked"
    cancelled = "cancelled"


class AppointmentStatus(StrEnum):
    requested = "requested"
    confirmed = "confirmed"
    done = "done"
    cancelled = "cancelled"
    rescheduled = "rescheduled"


class UrgencyLevel(IntEnum):  # emergency_alert.urgency_level, appointment.triage_level (RT-005)
    critical = 1
    urgent = 2
    normal = 3


class AlertStatus(StrEnum):
    open = "open"
    dispatched = "dispatched"
    resolved = "resolved"
    cancelled = "cancelled"


class DispatchStatus(StrEnum):
    proposed = "proposed"
    confirmed = "confirmed"
    rejected = "rejected"
    acknowledged = "acknowledged"
    completed = "completed"


class NotificationKind(StrEnum):
    eta_change = "eta_change"
    doctor_unavailable = "doctor_unavailable"
    dispatch = "dispatch"
    reassignment = "reassignment"
    pickup = "pickup"  # v3
    urgent_assignment = "urgent_assignment"  # v3
    other = "other"


class NotificationResponse(StrEnum):
    accepted = "accepted"
    rejected = "rejected"
    cancelled = "cancelled"


class PlanTrigger(StrEnum):  # plan_change_log.trigger_type
    traffic = "traffic"
    alert = "alert"
    urgent_case = "urgent_case"  # v3
    doctor_unavailable = "doctor_unavailable"
    car_unavailable = "car_unavailable"
    manual = "manual"


class RouteReason(StrEnum):
    planned = "planned"
    traffic = "traffic"
    emergency = "emergency"
    reassignment = "reassignment"


class TrafficEventType(StrEnum):
    accident = "accident"
    roadblock = "roadblock"
    construction = "construction"
    congestion = "congestion"
    other = "other"


class TrafficSource(StrEnum):
    manual = "manual"
    tdx = "tdx"
    simulated = "simulated"


class ResourceType(StrEnum):  # which FK of resource_unavailability is set
    doctor = "doctor"
    patrol_car = "patrol_car"
    crew_member = "crew_member"


class ConsentType(StrEnum):
    diagnosis = "diagnosis"
    recording = "recording"
    sharing = "sharing"


class ConsentRelationship(StrEnum):
    self_ = "self"
    guardian = "guardian"
    agent = "agent"


class ConsentMethod(StrEnum):
    e_signature = "e_signature"
    checkbox = "checkbox"
    verbal_recorded = "verbal_recorded"
    paper_scanned = "paper_scanned"


class DiagnosisStatus(StrEnum):
    current = "current"
    past = "past"


class SignatureType(StrEnum):
    doctor = "doctor"
    institutional = "institutional"


class EvidenceFileType(StrEnum):
    video = "video"
    image = "image"


class IntegrityStatus(StrEnum):
    ok = "ok"
    mismatch = "mismatch"
    missing = "missing"


class AccessAction(StrEnum):  # access_log.action (RD-009)
    view = "view"
    edit = "edit"
    upload = "upload"
    download = "download"
    copy = "copy"
    delete = "delete"


class AccessOutcome(StrEnum):
    allowed = "allowed"
    denied = "denied"


class DestructionStatus(StrEnum):
    pending = "pending"
    approved = "approved"
    rejected = "rejected"
    done = "done"


class RecordType(StrEnum):  # destruction_log.record_type
    diagnosis = "diagnosis"
    evidence = "evidence"


class RetentionRecordKind(StrEnum):  # retention_rule.record_kind (DM-012)
    diagnosis = "diagnosis"
    image = "image"
    video = "video"


class BackupStatus(StrEnum):
    running = "running"
    ok = "ok"
    failed = "failed"


class SyncStatus(StrEnum):  # graph_sync_outbox.status (GFR-004)
    pending = "pending"
    done = "done"
    failed = "failed"


class SyncOp(StrEnum):
    upsert = "upsert"
    delete = "delete"


class GraphEntityType(StrEnum):  # GFR-012 starting points
    patient = "patient"
    appointment = "appointment"
    patrol_car = "patrol_car"
