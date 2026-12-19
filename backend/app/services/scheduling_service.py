"""Read-only graph candidate and alternative queries (GFR-007 through GFR-010).

FR v3 rules applied here:
* A home visit needs a `home_visit` slot of a doctor practising in the patient's area; remote
  diagnosis needs a `hospital` slot of any doctor with the specialty (no area check).
* The patrol car of a home visit is the car the doctor rides in during the slot (ADM-002), checked
  for eligibility (GFR-008). Slots without a car (v2 data) fall back to every eligible car.
* Patients never choose the car: their options list one row per doctor and slot, without a car,
  and the car is assigned when they book.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from neo4j import Driver
from sqlalchemy import Row
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.errors import ApiError, NotFound
from app.core.security import Principal
from app.repositories.graph.scheduling_repository import SchedulingGraphRepository
from app.repositories.postgres.care_request_repository import CareRequestRepository
from app.repositories.postgres.doctor_repository import DoctorRepository
from app.repositories.postgres.graph_scope_repository import GraphScopeRepository
from app.repositories.postgres.outbox_repository import OutboxRepository
from app.repositories.postgres.patrol_car_repository import PatrolCarRepository
from app.schemas.briefs import PatrolCarBrief
from app.schemas.enums import AppointmentStatus, Modality, Role, is_home_visit
from app.schemas.scheduling import (
    OPTION_SEARCH_DAYS,
    AlternativesQuery,
    AppointmentRead,
    BookingOption,
    BookingOptionList,
    CareRequestRead,
    DoctorCandidate,
    DoctorCandidateList,
    GraphFreshness,
    PatrolCarCandidate,
    PatrolCarCandidateList,
)
from app.services.booking_service import BookingService

ACTIVE_APPOINTMENTS = {AppointmentStatus.requested, AppointmentStatus.confirmed}
FLEET_GRAPH_ENTITIES = (
    "area", "patrol_car", "patrol_schedule", "crew_member", "car_crew_assignment", "equipment", "car_equipment",
)


@dataclass(frozen=True)
class DoctorSearch:
    patient_id: int
    location_id: int
    window_start: datetime
    window_end: datetime
    specialty_code: str | None
    preferred_doctor_id: int | None
    modality: Modality


class SchedulingService:
    def __init__(self, session: Session, graph: Driver, settings: Settings) -> None:
        self._session = session
        self._graph = graph
        self._settings = settings

    def _visible_request(self, request_id: int, principal: Principal) -> CareRequestRead:
        return BookingService(self._session, self._settings).get_care_request(request_id, principal)

    def _doctor_candidates(
        self, request: CareRequestRead | DoctorSearch, *, search_days: int = OPTION_SEARCH_DAYS,
        excluded_appointment_id: int | None = None, slot_id: int | None = None,
    ) -> tuple[list[DoctorCandidate], set[str]]:
        outbox = OutboxRepository(self._session)
        scope = GraphScopeRepository(self._session)
        graph = SchedulingGraphRepository(self._graph, self._settings.neo4j_database)
        days = timedelta(days=search_days)
        home_visit = is_home_visit(request.modality)
        scope_args = (
            request.patient_id, request.location_id, request.specialty_code,
            request.window_start.astimezone(UTC) - days, request.window_end.astimezone(UTC) + days,
        )

        def affected_keys(unresolved: set[str]) -> set[str]:
            if not unresolved:
                return set()
            current = scope.doctor_keys(
                *scope_args, slot_id=slot_id, appointment_id=excluded_appointment_id, home_visit=home_visit,
            )
            projected = graph.projected_doctor_keys(
                request.patient_id, request.location_id, request.specialty_code,
                request.window_start, request.window_end, search_days, slot_id, home_visit=home_visit,
            )
            return unresolved & (current | projected)

        # A pending event can finish while Neo4j is being read. Keep both observations.
        changes = affected_keys(outbox.unresolved_keys())
        rows = graph.doctor_candidates(
            request.patient_id,
            request.window_start,
            request.window_end,
            request.specialty_code,
            request.preferred_doctor_id,
            search_days=search_days,
            location_id=request.location_id,
            excluded_appointment_id=excluded_appointment_id,
            slot_id=slot_id,
            home_visit=home_visit,
        )
        free_slots = DoctorRepository(self._session).free_regular_slots_for_request(
            [row["slot"]["slot_id"] for row in rows], request.patient_id,
            excluded_appointment_id=excluded_appointment_id,
        )
        now = datetime.now(UTC)
        candidates = []
        for row in rows:
            candidate = DoctorCandidate(rank=len(candidates) + 1, **row)
            slot = candidate.slot
            # home visits: never a window that has started (its route is running); hospital and remote:
            # a window that has not ended yet (they join the end of its queue). Team update 2026-12-20.
            if (slot.starts_at if home_visit else slot.ends_at) <= now:
                continue
            current = free_slots.get(slot.slot_id)
            if current is not None and (slot.doctor_id, slot.starts_at, slot.ends_at) == (
                current.doctor_id, current.starts_at, current.ends_at,
            ):
                candidates.append(candidate)
        changes.update(affected_keys(outbox.unresolved_keys()))
        return candidates, changes

    @staticmethod
    def _graph_freshness(
        request: CareRequestRead | DoctorSearch, candidates: list[DoctorCandidate], changes: set[str],
        *, options: list[BookingOption] | None = None,
    ) -> GraphFreshness:
        # Do not expose unrelated patient or appointment IDs from the outbox.
        visible_entities = {f"patient:{request.patient_id}", f"location:{request.location_id}"}
        if request.specialty_code is not None:
            visible_entities.add(f"specialty:{request.specialty_code}")
        if request.preferred_doctor_id is not None:
            visible_entities.add(f"doctor:{request.preferred_doctor_id}")
        for candidate in candidates:
            visible_entities.update((
                f"doctor:{candidate.doctor.doctor_id}",
                f"specialty:{candidate.doctor.specialty_code}",
                f"clinic:{candidate.clinic_id}",
                f"doctor_slot:{candidate.slot.slot_id}",
            ))
        if options is not None:
            visible_entities.update(
                f"patrol_car:{option.patrol_car.patrol_car_id}" for option in options if option.patrol_car is not None
            )

        return GraphFreshness(
            graph_may_be_stale=bool(changes),
            stale_entities=sorted(changes & visible_entities),
        )

    @staticmethod
    def _no_match_reason(changes: set[str], *, for_preferred_doctor: bool = False) -> str:
        if changes:
            return "No matching slot is visible while graph synchronization is incomplete."
        if for_preferred_doctor:
            return "The preferred doctor has no eligible free slot in the requested window."
        return "No eligible doctor has a free slot in the requested window."

    def list_doctor_candidates(self, request_id: int, principal: Principal) -> DoctorCandidateList:
        request = self._visible_request(request_id, principal)
        candidates, changes = self._doctor_candidates(request)
        matching = [candidate for candidate in candidates if candidate.fits_requested_window]
        visible_candidates = matching or candidates
        freshness = self._graph_freshness(request, visible_candidates, changes)
        return DoctorCandidateList(
            request_id=request_id,
            candidates=visible_candidates,
            no_match_reason=None if matching else self._no_match_reason(changes),
            **freshness.model_dump(),
        )

    def list_patrol_car_candidates(self, request_id: int, slot_id: int, principal: Principal) -> PatrolCarCandidateList:
        request = self._visible_request(request_id, principal)
        if not is_home_visit(request.modality):
            raise ApiError(422, "offline_request_required", "Patrol car candidates apply to home visits.")

        slot = DoctorRepository(self._session).get_visit_slot(slot_id)
        if slot is None:
            raise NotFound("Time slot", slot_id)

        doctors, changes = self._doctor_candidates(request, slot_id=slot_id)
        eligible_doctors = [
            candidate for candidate in doctors
            if candidate.doctor.doctor_id == slot.doctor_id
            and candidate.slot.starts_at.astimezone(UTC) == slot.starts_at.astimezone(UTC)
            and candidate.slot.ends_at.astimezone(UTC) == slot.ends_at.astimezone(UTC)
        ]

        candidates: list[PatrolCarCandidate] = []
        fleet_changes: set[str] = set()
        if eligible_doctors:
            fleet_changes = self._fleet_changes(request.location_id, [slot])
            cars = self._visit_cars(request.location_id, slot)
            fleet_changes.update(self._fleet_changes(request.location_id, [slot]))
            candidates = [
                PatrolCarCandidate(
                    rank=rank, patrol_car=PatrolCarBrief.model_validate(row), area_id=row.area_id,
                    patrol_schedule_id=row.patrol_schedule_id, crew_on_shift=row.crew_on_shift, has_required_equipment=True,
                )
                for rank, row in enumerate(cars, 1)
            ]

        freshness = self._graph_freshness(request, eligible_doctors, changes | fleet_changes)
        visible_fleet = set()
        for candidate in candidates:
            visible_fleet.update((
                f"patrol_car:{candidate.patrol_car.patrol_car_id}",
                f"patrol_schedule:{candidate.patrol_schedule_id}",
            ))
            visible_fleet.update(f"crew_member:{member.crew_member_id}" for member in candidate.crew_on_shift)
        stale_entities = sorted(set(freshness.stale_entities) | (fleet_changes & visible_fleet))

        no_match_reason = None
        if not candidates:
            if freshness.graph_may_be_stale:
                no_match_reason = "No matching patrol car is visible while graph synchronization is incomplete."
            elif not eligible_doctors:
                no_match_reason = "The selected doctor slot is not available for this request."
            else:
                no_match_reason = "No eligible patrol car covers this visit for the selected slot."

        return PatrolCarCandidateList(
            request_id=request_id, slot_id=slot_id, candidates=candidates,
            graph_may_be_stale=freshness.graph_may_be_stale, stale_entities=stale_entities,
            no_match_reason=no_match_reason,
        )

    def _fleet_changes(self, location_id: int, slots: list[Row]) -> set[str]:
        if not slots:
            return set()
        unresolved = OutboxRepository(self._session).unresolved_keys(FLEET_GRAPH_ENTITIES)
        if not unresolved:
            return set()
        zone = self._settings.tz
        visits = {
            (slot.starts_at.astimezone(zone), slot.ends_at.astimezone(zone), slot.required_equipment_type)
            for slot in slots
        }
        return unresolved & GraphScopeRepository(self._session).fleet_keys(location_id, visits)

    def _visit_cars(
        self, location_id: int, slot: Row, *, excluded_appointment_id: int | None = None,
    ) -> list[Row]:
        local_start = slot.starts_at.astimezone(self._settings.tz)
        local_end = slot.ends_at.astimezone(self._settings.tz)
        if local_start.date() != local_end.date():
            return []
        schedule_ids = SchedulingGraphRepository(self._graph, self._settings.neo4j_database).patrol_car_candidates(
            location_id, local_start, local_end, slot.required_equipment_type,
        )
        rows = PatrolCarRepository(self._session).available_for_visit(
            schedule_ids, location_id, local_start, local_end, slot.required_equipment_type,
            excluded_appointment_id=excluded_appointment_id,
            patrol_car_id=slot.patrol_car_id,   # the car the doctor rides in, if the slot names one
        )
        cars: dict[int, Row] = {}
        for row in rows:
            cars.setdefault(row.patrol_car_id, row)
        return list(cars.values())

    def _offline_options(
        self, location_id: int, options: list[BookingOption], *, excluded_appointment_id: int | None = None,
    ) -> tuple[list[BookingOption], set[str]]:
        doctors = DoctorRepository(self._session)
        visits: list[tuple[BookingOption, Row]] = []
        for option in options:
            slot = doctors.get_visit_slot(option.slot.slot_id)
            if slot is None or (slot.doctor_id, slot.starts_at, slot.ends_at) != (
                option.doctor.doctor_id, option.slot.starts_at, option.slot.ends_at,
            ):
                continue
            visits.append((option, slot))
        slots = [slot for _, slot in visits]
        changes = self._fleet_changes(location_id, slots)
        combinations: list[BookingOption] = []
        for option, slot in visits:
            for car in self._visit_cars(location_id, slot, excluded_appointment_id=excluded_appointment_id):
                combinations.append(option.model_copy(update={
                    "option_id": f"{option.option_id}-c{car.patrol_car_id}",
                    "rank": len(combinations) + 1,
                    "patrol_car": PatrolCarBrief.model_validate(car),
                }))
        changes.update(self._fleet_changes(location_id, slots))
        return combinations, changes

    @staticmethod
    def _without_cars(options: list[BookingOption]) -> list[BookingOption]:
        """Patients see each doctor and slot once, with no car: the car is assigned at booking."""
        seen: set[tuple[int, int]] = set()
        visible: list[BookingOption] = []
        for option in options:
            key = (option.doctor.doctor_id, option.slot.slot_id)
            if key in seen:
                continue
            seen.add(key)
            visible.append(option.model_copy(update={
                "option_id": f"d{key[0]}-s{key[1]}", "rank": len(visible) + 1, "patrol_car": None,
            }))
        return visible

    @staticmethod
    def _rank_options(
        request: CareRequestRead | DoctorSearch, candidates: list[DoctorCandidate], *, alternatives_only: bool = False
    ) -> list[BookingOption]:
        window_start = request.window_start.astimezone(UTC)
        window_end = request.window_end.astimezone(UTC)
        preferred_id = request.preferred_doctor_id

        def option_order(candidate: DoctorCandidate) -> tuple[bool, bool, timedelta, int]:
            different_doctor = preferred_id is not None and candidate.doctor.doctor_id != preferred_id
            distance = max(window_start - candidate.slot.starts_at.astimezone(UTC), timedelta()) + max(
                candidate.slot.ends_at.astimezone(UTC) - window_end, timedelta()
            )
            return (not candidate.fits_requested_window, different_doctor, distance, candidate.rank)

        options: list[BookingOption] = []
        for rank, candidate in enumerate(sorted(candidates, key=option_order), 1):
            doctor_id = candidate.doctor.doctor_id
            fits_time = candidate.fits_requested_window
            as_requested = fits_time and (preferred_id is None or doctor_id == preferred_id) and not alternatives_only
            reason = None
            if preferred_id is not None and not as_requested:
                if fits_time and doctor_id != preferred_id:
                    reason = "other_doctor_same_time"
                else:
                    reason = "other_time_same_doctor" if doctor_id == preferred_id else "other_time_other_doctor"

            options.append(BookingOption(
                option_id=f"d{doctor_id}-s{candidate.slot.slot_id}",
                rank=rank,
                kind="as_requested" if as_requested else "alternative",
                alternative_reason=reason,
                doctor=candidate.doctor,
                slot=candidate.slot,
                previous_doctor=candidate.previous_doctor,
            ))

        return options

    def list_options(self, request_id: int, principal: Principal) -> BookingOptionList:
        request = self._visible_request(request_id, principal)
        candidates, changes = self._doctor_candidates(request)
        options = self._rank_options(request, candidates)
        home_visit = is_home_visit(request.modality)
        if home_visit:
            options, fleet_changes = self._offline_options(request.location_id, options)
            changes.update(fleet_changes)
            if principal.role == Role.patient:
                options = self._without_cars(options)
        freshness = self._graph_freshness(request, candidates, changes, options=options)
        no_match_reason = None
        if not options or options[0].kind != "as_requested":
            if home_visit:
                no_match_reason = (
                    "No home visit option is visible while graph synchronization is incomplete." if changes
                    else "No eligible doctor and patrol car combination covers the requested visit."
                )
            else:
                no_match_reason = self._no_match_reason(
                    changes, for_preferred_doctor=request.preferred_doctor_id is not None,
                )
        return BookingOptionList(
            request_id=request_id,
            options=options,
            no_match_reason=no_match_reason,
            **freshness.model_dump(),
        )

    def _reschedule_search(self, appointment: AppointmentRead) -> DoctorSearch:
        request = None
        if appointment.care_request_id is not None:
            request = CareRequestRepository(self._session).get(appointment.care_request_id)
        return DoctorSearch(
            patient_id=appointment.patient_id,
            location_id=appointment.location.location_id,
            window_start=appointment.scheduled_start,
            window_end=appointment.scheduled_end,
            specialty_code=request.specialty_code if request is not None else appointment.doctor.specialty_code,
            preferred_doctor_id=appointment.doctor.doctor_id,
            modality=appointment.modality,
        )

    def list_appointment_alternatives(
        self, appointment_id: int, query: AlternativesQuery, principal: Principal
    ) -> BookingOptionList:
        appointment = BookingService(self._session, self._settings).get_appointment(appointment_id, principal)
        if appointment.status not in ACTIVE_APPOINTMENTS:
            return BookingOptionList(
                appointment_id=appointment_id, options=[], no_match_reason="This appointment is no longer active.",
            )

        search = self._reschedule_search(appointment)
        candidates, changes = self._doctor_candidates(
            search, search_days=query.search_days, excluded_appointment_id=appointment_id,
        )
        candidates = [candidate for candidate in candidates if candidate.slot.slot_id != appointment.slot_id]
        options = self._rank_options(search, candidates, alternatives_only=True)
        no_match_reason = self._no_match_reason(changes)
        if is_home_visit(appointment.modality):
            options, fleet_changes = self._offline_options(
                search.location_id, options, excluded_appointment_id=appointment_id,
            )
            changes.update(fleet_changes)
            if principal.role == Role.patient:
                options = self._without_cars(options)
            no_match_reason = (
                "No home visit option is visible while graph synchronization is incomplete." if changes
                else "No eligible doctor and patrol car combination covers the alternate visit."
            )
        return BookingOptionList(
            appointment_id=appointment_id,
            options=options,
            no_match_reason=None if options else no_match_reason,
            **self._graph_freshness(search, candidates, changes, options=options).model_dump(),
        )
