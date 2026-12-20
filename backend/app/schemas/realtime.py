"""Real-time module (RT-001 ... RT-013) and the plan change log (SY-001)."""

from typing import Any, Literal

from geojson_pydantic import Feature, FeatureCollection
from pydantic import AwareDatetime, Field, model_validator

from app.schemas.briefs import AppointmentBrief, PatrolCarBrief
from app.schemas.common import ApiModel, ApiRequest, Id, PageQuery, Point, TimeWindowRequest, TrafficGeometry
from app.schemas.enums import (
    AlertSource,
    AlertStatus,
    CallerRelationship,
    DispatchStatus,
    NotificationKind,
    NotificationResponse,
    PatrolCarStatus,
    PlanTrigger,
    ResourceType,
    TrafficEventType,
    TrafficSource,
    UrgencyLevel,
)
from app.schemas.spatial import LocationCreate, LocationRead, PatrolCarPositionProps, RouteRead


# ---------------------------------------------------------------- traffic (RT-001 ... RT-004)
class TrafficEventCreate(ApiRequest):
    """A manual blockage report (RT-002). TDX incidents are added by the fetch job (RT-001)."""

    event_type: TrafficEventType
    is_blocked: bool = True
    severity: int | None = Field(default=None, ge=1, le=5)
    cost_factor: float = Field(default=1.0, ge=1.0, description="Travel-time multiplier when not fully blocked.")
    geometry: TrafficGeometry
    ends_at: AwareDatetime | None = Field(default=None, description="Expected end time.")


class TrafficEventUpdate(ApiRequest):
    is_blocked: bool | None = None
    severity: int | None = Field(default=None, ge=1, le=5)
    cost_factor: float | None = Field(default=None, ge=1.0)
    ends_at: AwareDatetime | None = Field(default=None, description="Set to now to clear the event.")


class TrafficEventRead(ApiModel):
    traffic_event_id: int
    event_type: TrafficEventType
    severity: int | None = None
    is_blocked: bool
    cost_factor: float
    geometry: TrafficGeometry
    starts_at: AwareDatetime
    ends_at: AwareDatetime | None = None
    source: TrafficSource
    external_id: str | None = None
    reported_by: int | None = None
    is_active: bool
    updated_at: AwareDatetime


class TrafficEventFilter(PageQuery):
    active_only: bool = True
    source: TrafficSource | None = None
    bbox: str | None = Field(
        default=None,
        pattern=r"^-?\d+(\.\d+)?,-?\d+(\.\d+)?,-?\d+(\.\d+)?,-?\d+(\.\d+)?$",
        description="min_lon,min_lat,max_lon,max_lat",
        examples=["120.9,24.7,121.1,24.9"],
    )


class TrafficEventProps(ApiModel):
    traffic_event_id: int
    event_type: TrafficEventType
    is_blocked: bool
    ends_at: AwareDatetime | None = None
    affected_route_ids: list[int]
    affected_patrol_car_ids: list[int]
    affected_appointment_ids: list[int]


class TrafficImpactFeature(Feature[TrafficGeometry, TrafficEventProps]):
    pass


class TrafficImpactCollection(FeatureCollection[TrafficImpactFeature]):
    """RT-004 map layer: active disruptions with the routes, cars and visits they affect."""


class TrafficFeedStatus(ApiModel):
    source: Literal["tdx", "simulated", "none"]
    interval_minutes: int
    last_observed_at: AwareDatetime | None = None
    edges_with_live_speed: int
    active_tdx_events: int
    is_stale: bool = Field(description="True when the last observation is older than two intervals.")


class TrafficFeedRefreshRead(ApiModel):
    accepted_at: AwareDatetime
    outcome: str | None = None   # started | fresh | running | backing_off | daily_limit | no_key


class RouteRecalculationCreate(ApiRequest):
    trigger_type: Literal[PlanTrigger.traffic, PlanTrigger.manual] = PlanTrigger.manual
    traffic_event_id: Id | None = None


class RouteRecalculationRead(ApiModel):
    previous_route_id: int
    route: RouteRead
    eta_change_minutes: float
    plan_change_id: int


# ---------------------------------------------------------------- alerts and dispatch (RT-005 ... RT-007)
class EmergencyAlertCreate(ApiRequest):
    """Give `location_id` or a new `location` (the patient's current position).

    Patients report emergencies by phone; the administrator enters them with `source: phone` and
    the caller. A doctor's alert has `source: doctor` and no caller.
    """

    patient_id: Id
    urgency_level: UrgencyLevel = Field(description="1 critical, 2 urgent, 3 normal.")
    description: str = Field(min_length=3, max_length=2000)
    location_id: Id | None = None
    location: LocationCreate | None = None
    source: AlertSource | None = Field(
        default=None, description="Default: `doctor` for a doctor's alert, `phone` when the administrator enters it.",
    )
    caller_name: str | None = Field(default=None, min_length=1, max_length=200, description="Required for phone reports.")
    caller_relationship: CallerRelationship | None = Field(default=None, description="Required for phone reports.")

    @model_validator(mode="after")
    def _one_location(self):
        if (self.location_id is None) == (self.location is None):
            raise ValueError("give exactly one of location_id or location")
        if self.source == AlertSource.doctor and (self.caller_name or self.caller_relationship):
            raise ValueError("caller_name and caller_relationship are only recorded for phone reports")
        return self


class EmergencyAlertUpdate(ApiRequest):
    status: Literal[AlertStatus.resolved, AlertStatus.cancelled] | None = None
    urgency_level: UrgencyLevel | None = None


class EmergencyAlertRead(ApiModel):
    alert_id: int
    patient_id: int
    location: LocationRead
    urgency_level: UrgencyLevel
    description: str
    raised_by: int
    reported_at: AwareDatetime
    status: AlertStatus
    source: AlertSource
    caller_name: str | None = None
    caller_relationship: CallerRelationship | None = None
    appointment_id: int | None = Field(default=None, description="GFR-013: the urgent home-visit appointment.")
    assigned_doctor_id: int | None = Field(default=None, description="GFR-013: the doctor who attends.")
    doctor_assigned_at: AwareDatetime | None = None
    updated_at: AwareDatetime


class EmergencyContactRead(ApiModel):
    """What the patient view shows instead of an alert form (RT-005)."""

    phone: str = Field(examples=["03-5326151"])
    instructions: str


class EmergencyAlertFilter(PageQuery):
    status: AlertStatus | None = None
    urgency_level: UrgencyLevel | None = None


class DispatchProposalCreate(ApiRequest):
    max_candidates: int = Field(default=3, ge=1, le=10)


class DispatchRead(ApiModel):
    dispatch_id: int
    alert_id: int
    patrol_car: PatrolCarBrief
    proposal_rank: int
    est_minutes: float = Field(description="Road travel time from SD-005, not straight-line distance.")
    doctor_id: int | None = Field(default=None, description="The doctor riding in the car now (GFR-013); "
                                                            "cars with a doctor are proposed first.")
    status: DispatchStatus
    proposed_at: AwareDatetime
    confirmed_by: int | None = None
    confirmed_at: AwareDatetime | None = None
    acknowledged_at: AwareDatetime | None = None


class DispatchUpdate(ApiRequest):
    """Admin: confirmed / rejected. Crew: acknowledged / completed."""

    status: Literal[DispatchStatus.confirmed, DispatchStatus.rejected, DispatchStatus.acknowledged, DispatchStatus.completed]


class DelayedAppointment(ApiModel):
    appointment: AppointmentBrief
    previous_eta: AwareDatetime | None = None
    new_eta: AwareDatetime | None = None
    delay_minutes: float
    exceeds_threshold: bool = Field(description="True when RT-011's notification threshold is exceeded.")


class DispatchUpdateRead(ApiModel):
    dispatch: DispatchRead
    route: RouteRead | None = Field(default=None, description="RT-007: the new route version with the alert stop first.")
    delayed_appointments: list[DelayedAppointment] = Field(default_factory=list)
    plan_change_id: int | None = None


class CrewDispatchRead(ApiModel):
    """RT-006: the minimum the crew needs; no clinical record content."""

    dispatch_id: int
    alert_id: int
    status: DispatchStatus
    urgency_level: UrgencyLevel
    location: LocationRead
    contact_phone: str | None = Field(default=None, description="Patient or emergency contact phone.")
    route: RouteRead | None = None


# ---------------------------------------------------------------- unavailability and reassignment (RT-007 ... RT-010)
class ResourceUnavailabilityCreate(TimeWindowRequest):
    """A doctor is unavailable for whole time windows (from 08:30 or 13:30 to 12:00 or 17:00, Asia/Taipei) or whole
    days (00:00 to 00:00); otherwise 422 `not_a_time_window`. Patrol cars and crew members: any times."""

    resource_type: ResourceType
    resource_id: Id
    reason: str = Field(min_length=3, max_length=500, examples=["breakdown", "sick leave"])


class ResourceUnavailabilityRead(ApiModel):
    unavailability_id: int
    resource_type: ResourceType
    resource_id: int
    starts_at: AwareDatetime
    ends_at: AwareDatetime
    reason: str
    created_by: int
    updated_at: AwareDatetime


class ResourceUnavailabilityCreated(ApiModel):
    unavailability: ResourceUnavailabilityRead
    affected_appointments: list[AppointmentBrief]


class ResourceUnavailabilityFilter(PageQuery):
    resource_type: ResourceType | None = None
    resource_id: Id | None = None
    active_at: AwareDatetime | None = None


class ReassignmentProposalFilter(PageQuery):
    patrol_car_id: Id | None = None
    route_id: Id | None = None


class ReassignmentCandidate(ApiModel):
    rank: int
    patrol_car: PatrolCarBrief
    added_distance_km: float
    added_minutes: float
    doctor_id: int | None = Field(default=None, description="RT-007: the doctor riding in that car who would take "
                                                            "the delayed visit (same specialty).")


class ReassignmentProposal(ApiModel):
    appointment: AppointmentBrief
    from_patrol_car_id: int
    reason: Literal["car_unavailable", "delay_threshold"]
    candidates: list[ReassignmentCandidate]
    reassignable: bool
    not_reassignable_reason: str | None = None


class ReassignmentCreate(ApiRequest):
    appointment_id: Id
    to_patrol_car_id: Id


class ReassignmentRead(ApiModel):
    appointment: AppointmentBrief
    from_patrol_car_id: int
    from_route_id: int | None = Field(default=None, description="The old car's active route that day, if one was planned.")
    to_route: RouteRead | None = Field(default=None, description="New SD-003 route version of the receiving car, when it could be planned.")
    route_note: str | None = Field(default=None, description="Why no new route was planned (e.g. no road network loaded).")
    plan_change_id: int
    notifications_sent: int


# ---------------------------------------------------------------- notifications (RT-011, RT-012)
class NotificationFilter(PageQuery):
    unread_only: bool = False


class NotificationRead(ApiModel):
    notification_id: int
    kind: NotificationKind
    appointment_id: int | None = None
    payload: dict[str, Any]
    created_at: AwareDatetime
    read_at: AwareDatetime | None = None
    response: NotificationResponse | None = None


class NotificationUpdate(ApiRequest):
    read: bool | None = Field(default=None, description="true marks the notification as read.")
    response: NotificationResponse | None = Field(default=None, description="RT-012 answer to a proposed change.")
    selected_option_id: str | None = Field(default=None, description="RT-012: another option from GFR-010 to book instead.")


# ---------------------------------------------------------------- fleet positions (RT-013)
class PatrolCarPositionUpdate(ApiRequest):
    """`last_seen_at` is set from the database clock (SY-004)."""

    geometry: Point
    status: PatrolCarStatus | None = None


class PatrolCarPositionFeature(Feature[Point, PatrolCarPositionProps]):
    pass


class PatrolCarPositionCollection(FeatureCollection[PatrolCarPositionFeature]):
    """RT-013 map layer: one Point feature per car with a known position."""


# ---------------------------------------------------------------- plan change log (SY-001)
class PlanChangeFilter(PageQuery):
    trigger_type: PlanTrigger | None = None
    changed_from: AwareDatetime | None = None
    changed_before: AwareDatetime | None = None


class PlanChangeRead(ApiModel):
    change_id: int
    trigger_type: PlanTrigger
    trigger_ref: str | None = None
    old_plan: dict[str, Any] | None = None
    new_plan: dict[str, Any]
    approved_by: int | None = Field(default=None, description="Null = applied automatically by the system.")
    changed_at: AwareDatetime
