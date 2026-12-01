"""Electric shuttle fleet scheduling domain.

The dispatcher registers, per operating day, the electric vehicles and yard
chargers available that day, then submits *plans* (排班): a numbered plan for
one operating day names a set of already registered trips and receives, for
every trip, the vehicle that runs it and, per used vehicle, its charger and
continuous charging windows.

Rules implemented here (all times are integer day minutes in ``[0, 1440)``,
all windows are half-open ``[start, end)``):

* a trip has at least two stops, departs the yard at its first stop minute and
  returns to the same yard at its last stop minute;
* every planned trip carries a non-negative integer energy draw;
* a vehicle only fits a trip when it supports every wheelchair slot code of
  the trip with the exact equipment type registered on the trip;
* one vehicle never runs two trips at once (driving windows may only meet at a
  boundary minute); it may charge once before its first trip and once between
  every pair of adjacent trips, each session one continuous window, gaining
  one energy unit per minute without exceeding its battery cap;
* a vehicle must hold enough energy before each departure to finish the trip;
* charging only happens in the yard on a charger; one charger never charges
  two vehicles simultaneously and never inside a registered downtime window;
* several plans may be active on the same day, but a trip belongs to at most
  one active plan and a vehicle is used by at most one plan of the day; a
  charger may serve different plans in disjoint windows;
* the feasible plan using the fewest vehicles is chosen (ties arbitrary).

Plans are optimistic-concurrency documents identified by operating day and
plan number.  A first submission carries ``version: 0`` (the implicit base of a
missing plan); every accepted commit — create, whole-document replacement or
empty-trip clear — stores and returns the next integer version (so the first
published arrangement is version 1).  Later submissions must carry the version
read from ``GET``; a stale version and an infeasible submission leave the
stored plan untouched and return ``409`` / ``422``.  An empty trip list
clears the plan but keeps its version history.

Every accepted command is journaled through the same append-only JSONL log as
booking and settlement, so restarts rebuild byte-identical registries, plans,
versions and charger downtimes.
"""

from __future__ import annotations

import itertools
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .persistence import FLEET_EVENT_TYPES, Journal
from .service import ConflictError, NotFoundError, ValidationError

DAY_START = 0
DAY_END = 1440
MAX_VEHICLES_PER_DAY = 6
MAX_TRIPS_PER_PLAN = 12

# Event kinds owned by this domain are declared in :mod:`app.persistence` so
# the booking replay loop can ignore them without a circular import.


# ---------------------------------------------------------------------------
# Domain records
# ---------------------------------------------------------------------------


@dataclass
class Vehicle:
    id: str
    operating_day: str
    # Wheelchair slot support keyed by slot code -> equipment type.
    slots: Dict[str, str]
    battery_cap: int
    midnight_charge: int


@dataclass
class Charger:
    id: str
    operating_day: str


@dataclass
class ChargerBlock:
    id: str
    operating_day: str
    charger_id: str
    start_minute: int
    end_minute: int
    active: bool = True


@dataclass
class ChargeSession:
    charger_id: str
    start_minute: int
    end_minute: int


@dataclass
class FleetPlan:
    operating_day: str
    plan_no: int
    version: int
    # Submitted trip ids in request order.
    trip_ids: List[str] = field(default_factory=list)
    # Trip id -> energy draw.
    energy: Dict[str, int] = field(default_factory=dict)
    # Trip id -> vehicle id.
    assignment: Dict[str, str] = field(default_factory=dict)
    # Vehicle id -> charging sessions in chronological order.
    charging: Dict[str, List[ChargeSession]] = field(default_factory=dict)
    # Cleared plans keep their version history but hold no trips.
    cleared: bool = False


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class FleetService:
    def __init__(self, booking: Any, journal_path: Optional[str] = None) -> None:
        self._booking = booking
        # Share the booking domain's re-entrant lock so plans observe the same
        # consistent trip registry and every mutating command serialises with
        # bookings, closures, handovers and each other.
        self._lock = getattr(booking, "_lock", None) or threading.RLock()
        self._journal = Journal(journal_path) if journal_path else None
        # operating_day -> vehicle id -> Vehicle
        self.vehicles: Dict[str, Dict[str, Vehicle]] = {}
        # operating_day -> charger id -> Charger
        self.chargers: Dict[str, Dict[str, Charger]] = {}
        # block id -> ChargerBlock (ids are globally unique)
        self.blocks: Dict[str, ChargerBlock] = {}
        # (operating_day, plan_no) -> FleetPlan
        self.plans: Dict[Tuple[str, int], FleetPlan] = {}
        self._counters = {"block": 0, "plan": 0}
        if self._journal is not None:
            self._replay()

    # ------------------------------------------------------------------
    # Registration: vehicles and chargers
    # ------------------------------------------------------------------

    def register_vehicle(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            vehicle_id = self._first_str(
                payload, "vehicle id", "id", "vehicle_id", "vehicle"
            )
            operating_day = self._first_str(
                payload, "operating_day", "operating_day", "day"
            )
            day_vehicles = self.vehicles.setdefault(operating_day, {})
            if vehicle_id in day_vehicles:
                raise ValidationError(
                    f"vehicle {vehicle_id} is already registered for {operating_day}"
                )
            if len(day_vehicles) >= MAX_VEHICLES_PER_DAY:
                raise ValidationError(
                    f"at most {MAX_VEHICLES_PER_DAY} vehicles may be registered per day"
                )
            battery_cap = self._first_int(
                payload, "battery_cap",
                "battery_cap", "battery_capacity", "capacity", "cap",
            )
            if battery_cap <= 0:
                raise ValidationError("battery_cap must be a positive integer")
            midnight_charge = self._first_int(
                payload, "midnight_charge",
                "midnight_charge", "midnight_battery",
                "initial_charge", "charge_at_midnight",
            )
            if not 0 <= midnight_charge <= battery_cap:
                raise ValidationError(
                    "midnight_charge must satisfy 0 <= midnight_charge <= battery_cap"
                )
            raw_slots = payload.get("slots")
            if raw_slots is None:
                raw_slots = payload.get("wheelchair_slots")
            if not isinstance(raw_slots, list) or not raw_slots:
                raise ValidationError("slots must be a non-empty list")
            slots: Dict[str, str] = {}
            for index, raw in enumerate(raw_slots):
                if not isinstance(raw, dict):
                    raise ValidationError(f"slots[{index}] must be an object")
                code = self._first_str(
                    raw, f"slots[{index}].code",
                    "code", "slot_code", "position_code",
                )
                if code in slots:
                    raise ValidationError(f"duplicate slot code {code} on vehicle")
                equipment = self._first_str(
                    raw, f"slots[{index}].equipment",
                    "equipment", "equipment_type", "device_type", "type",
                )
                slots[code] = equipment
            vehicle = Vehicle(
                id=vehicle_id,
                operating_day=operating_day,
                slots=dict(slots),
                battery_cap=battery_cap,
                midnight_charge=midnight_charge,
            )
            self._record(
                {
                    "type": "vehicle_registered",
                    "vehicle_id": vehicle_id,
                    "operating_day": operating_day,
                    "slots": [
                        {"code": code, "equipment": equipment}
                        for code, equipment in slots.items()
                    ],
                    "battery_cap": battery_cap,
                    "midnight_charge": midnight_charge,
                }
            )
            day_vehicles[vehicle_id] = vehicle
            return self._render_vehicle(vehicle)

    def register_charger(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            charger_id = self._first_str(
                payload, "charger id", "id", "charger_id", "charger"
            )
            operating_day = self._first_str(
                payload, "operating_day", "operating_day", "day"
            )
            day_chargers = self.chargers.setdefault(operating_day, {})
            if charger_id in day_chargers:
                raise ValidationError(
                    f"charger {charger_id} is already registered for {operating_day}"
                )
            charger = Charger(id=charger_id, operating_day=operating_day)
            self._record(
                {
                    "type": "charger_registered",
                    "charger_id": charger_id,
                    "operating_day": operating_day,
                }
            )
            day_chargers[charger_id] = charger
            return self._render_charger(charger)

    # ------------------------------------------------------------------
    # Charger downtime windows
    # ------------------------------------------------------------------

    def register_block(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            block_id = payload.get("block_id")
            if block_id is None:
                block_id = payload.get("id")
            if block_id is not None:
                if not isinstance(block_id, str) or not block_id.strip():
                    raise ValidationError("block id must be a non-empty string")
                if block_id in self.blocks:
                    raise ValidationError(f"charger block {block_id} already exists")
            else:
                self._counters["block"] += 1
                block_id = f"b-{self._counters['block']}"

            operating_day = self._first_str(
                payload, "operating_day", "operating_day", "day"
            )
            charger_id = self._first_str(
                payload, "charger_id", "charger_id", "charger"
            )
            day_chargers = self.chargers.get(operating_day, {})
            if charger_id not in day_chargers:
                raise ValidationError(
                    f"charger {charger_id} is not registered for {operating_day}"
                )
            start = self._first_int(
                payload, "start_minute", "start_minute", "start", "from_minute"
            )
            end = self._first_int(
                payload, "end_minute", "end_minute", "end", "to_minute"
            )
            if not DAY_START <= start < end <= DAY_END:
                raise ValidationError(
                    "downtime window must satisfy 0 <= start_minute < end_minute <= 1440"
                )
            block = ChargerBlock(
                id=block_id,
                operating_day=operating_day,
                charger_id=charger_id,
                start_minute=start,
                end_minute=end,
            )
            # A new downtime must not collide with any already active charging
            # session of an effective plan; reject before touching any state.
            conflicts = self._session_conflicts(
                operating_day, charger_id, start, end
            )
            if conflicts:
                raise ConflictError(
                    "downtime window overlaps active charging session(s): "
                    + ", ".join(conflicts)
                )
            self._record(
                {
                    "type": "charger_block_registered",
                    "block_id": block_id,
                    "operating_day": operating_day,
                    "charger_id": charger_id,
                    "start_minute": start,
                    "end_minute": end,
                }
            )
            self.blocks[block_id] = block
            return self._render_block(block)

    def revoke_block(self, block_id: str) -> Dict[str, Any]:
        with self._lock:
            block = self.blocks.get(block_id)
            if block is None:
                raise NotFoundError(f"charger block {block_id} does not exist")
            if not block.active:
                return {"block_id": block_id, "status": "revoked"}
            block.active = False
            self._record(
                {"type": "charger_block_revoked", "block_id": block_id}
            )
            return {"block_id": block_id, "status": "revoked"}

    # ------------------------------------------------------------------
    # Plans
    # ------------------------------------------------------------------

    def submit_plan(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            operating_day = self._first_str(
                payload, "operating_day", "operating_day", "day"
            )
            plan_no = self._first_int(
                payload, "plan_no",
                "plan_no", "plan_id", "schedule_no", "schedule_id", "plan",
            )
            if plan_no <= 0:
                raise ValidationError("plan_no must be a positive integer")
            seen_version = self._first_int(
                payload, "version",
                "version", "seen_version", "plan_version", "schedule_version",
            )
            if seen_version < 0:
                raise ValidationError("version must be a non-negative integer")

            key = (operating_day, plan_no)
            existing = self.plans.get(key)
            if existing is None:
                # A never-created plan has the implicit base version 0, so the
                # first submission must carry version 0; every accepted commit
                # (create / replace / clear) then advances the document.
                if seen_version != 0:
                    raise ConflictError(
                        f"plan {plan_no} of {operating_day} does not exist yet; "
                        f"the first submission must use version 0 (got {seen_version})"
                    )
                new_version = 1
            else:
                if existing.version != seen_version:
                    raise ConflictError(
                        f"plan {plan_no} of {operating_day} is at version "
                        f"{existing.version}, not the seen version {seen_version}; "
                        "re-read the plan and resubmit"
                    )
                new_version = existing.version + 1

            raw_trips = payload.get("trips")
            if not isinstance(raw_trips, list):
                raise ValidationError("trips must be a list")
            if len(raw_trips) > MAX_TRIPS_PER_PLAN:
                raise ValidationError(
                    f"a plan covers at most {MAX_TRIPS_PER_PLAN} trips"
                )

            # Empty submission clears the plan; the version still advances.
            if not raw_trips:
                return self._apply_clear(
                    key, operating_day, plan_no, new_version
                )

            trip_energies = self._parse_plan_trips(raw_trips, operating_day)
            trip_ids = list(trip_energies)
            self._check_trip_availability(operating_day, plan_no, trip_ids)

            vehicles = self.vehicles.get(operating_day, {})
            if not vehicles:
                raise ValidationError(
                    f"no vehicles registered for {operating_day}; cannot schedule any trip"
                )
            chargers = self.chargers.get(operating_day, {})
            blocks = self._active_blocks(operating_day)
            # Replacement semantics: the candidate document whole-replaces
            # ``existing``, so the old version's own vehicles and charger
            # windows are freed for the new solution.  Only *other* active
            # plans count as contention.  The stored plan is not mutated
            # until the new solution is fully solved and journaled, so a
            # failed replacement leaves the original arrangement intact.
            other_usage = self._other_plan_usage(operating_day, plan_no)
            # Vehicles already committed to another plan of the day are off
            # limits; charger windows stay available when disjoint.
            available_vehicles = {
                vid: vehicle
                for vid, vehicle in vehicles.items()
                if vid not in other_usage["vehicles"]
            }
            if not available_vehicles:
                raise ValidationError(
                    "every registered vehicle is already committed to another plan"
                )

            solver = _PlanSolver(
                booking=self._booking,
                vehicles=available_vehicles,
                chargers=chargers,
                blocks=blocks,
                charger_busy=other_usage["charger_windows"],
                trip_energies=trip_energies,
            )
            solution = solver.solve()
            if solution is None:
                raise ValidationError(
                    "no feasible fleet assignment exists for the submitted trips"
                )
            return self._apply_solution(
                key, operating_day, plan_no, new_version,
                trip_energies, solution
            )

    def get_plan(self, operating_day: str, plan_no: int) -> Dict[str, Any]:
        with self._lock:
            plan = self.plans.get((operating_day, plan_no))
            if plan is None:
                raise NotFoundError(
                    f"plan {plan_no} of {operating_day} does not exist"
                )
            return self._render_plan(plan)

    def list_plans(self, operating_day: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            plans = sorted(
                self.plans.values(),
                key=lambda p: (p.operating_day, p.plan_no),
            )
            if operating_day is not None:
                plans = [p for p in plans if p.operating_day == operating_day]
            return {"plans": [self._render_plan(p) for p in plans]}

    def list_vehicles(self, operating_day: str) -> Dict[str, Any]:
        with self._lock:
            vehicles = sorted(
                self.vehicles.get(operating_day, {}).values(), key=lambda v: v.id
            )
            return {"operating_day": operating_day,
                    "vehicles": [self._render_vehicle(v) for v in vehicles]}

    def list_chargers(self, operating_day: str) -> Dict[str, Any]:
        with self._lock:
            chargers = sorted(
                self.chargers.get(operating_day, {}).values(), key=lambda c: c.id
            )
            rendered = []
            for charger in chargers:
                view = self._render_charger(charger)
                view["blocks"] = [
                    self._render_block(block)
                    for block in self.blocks.values()
                    if block.active
                    and block.operating_day == operating_day
                    and block.charger_id == charger.id
                ]
                rendered.append(view)
            return {"operating_day": operating_day, "chargers": rendered}

    def list_blocks(self, operating_day: Optional[str] = None,
                    charger_id: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            blocks = sorted(self.blocks.values(), key=lambda b: b.id)
            rendered = [self._render_block(b) for b in blocks if b.active]
            if operating_day is not None:
                rendered = [b for b in rendered if b["operating_day"] == operating_day]
            if charger_id is not None:
                rendered = [b for b in rendered if b["charger_id"] == charger_id]
            return {"blocks": rendered}

    def get_block(self, block_id: str) -> Dict[str, Any]:
        with self._lock:
            block = self.blocks.get(block_id)
            if block is None:
                raise NotFoundError(f"charger block {block_id} does not exist")
            return self._render_block(block)

    # ------------------------------------------------------------------
    # Internal: plan submission helpers
    # ------------------------------------------------------------------

    def _parse_plan_trips(
        self, raw_trips: List[Any], operating_day: str
    ) -> Dict[str, int]:
        trip_energies: Dict[str, int] = {}
        for index, raw in enumerate(raw_trips):
            if not isinstance(raw, dict):
                raise ValidationError(f"trips[{index}] must be an object")
            trip_id = self._first_str(
                raw, f"trips[{index}].trip_id",
                "trip_id", "trip", "id",
            )
            if trip_id in trip_energies:
                raise ValidationError(f"trip {trip_id} appears twice in the plan")
            trip = self._booking.trips.get(trip_id)
            if trip is None:
                raise ValidationError(
                    f"trips[{index}]: trip {trip_id} is not registered"
                )
            if trip.operating_day != operating_day:
                raise ValidationError(
                    f"trips[{index}]: trip {trip_id} runs on {trip.operating_day}, "
                    f"not the plan day {operating_day}"
                )
            if len(trip.stops) < 2:
                raise ValidationError(
                    f"trip {trip_id} must have at least two stops"
                )
            for stop in trip.stops:
                if not DAY_START <= stop.minute <= DAY_END:
                    raise ValidationError(
                        f"trip {trip_id} stop minute {stop.minute} is outside "
                        "the operating day range [0, 1440]"
                    )
            first_site = trip.stops[0].site_id
            last_site = trip.stops[-1].site_id
            if first_site != last_site:
                raise ValidationError(
                    f"trip {trip_id} must depart and return to the same yard; "
                    f"first stop site {first_site} != last stop site {last_site}"
                )
            energy = self._first_int(
                raw, f"trips[{index}].energy",
                "energy", "energy_units", "consumption", "energy_cost",
            )
            if energy < 0:
                raise ValidationError(
                    f"trips[{index}].energy must be a non-negative integer"
                )
            trip_energies[trip_id] = energy
        return trip_energies

    def _check_trip_availability(
        self, operating_day: str, plan_no: int, trip_ids: List[str]
    ) -> None:
        for plan in self.plans.values():
            if plan.operating_day != operating_day or plan.cleared:
                continue
            if plan.plan_no == plan_no:
                continue
            taken = set(plan.trip_ids)
            overlap = sorted(taken.intersection(trip_ids))
            if overlap:
                raise ConflictError(
                    "trip(s) already scheduled in active plan "
                    f"{plan.plan_no}: {', '.join(overlap)}"
                )

    def _other_plan_usage(
        self, operating_day: str, plan_no: int
    ) -> Dict[str, Any]:
        vehicles: set = set()
        charger_windows: List[Dict[str, Any]] = []
        for plan in self.plans.values():
            if plan.operating_day != operating_day or plan.cleared:
                continue
            if plan.plan_no == plan_no:
                continue
            vehicles.update(plan.assignment.values())
            for vehicle_id, sessions in plan.charging.items():
                for session in sessions:
                    charger_windows.append(
                        {
                            "charger_id": session.charger_id,
                            "start_minute": session.start_minute,
                            "end_minute": session.end_minute,
                        }
                    )
        return {"vehicles": vehicles, "charger_windows": charger_windows}

    def _active_blocks(self, operating_day: str) -> List[ChargerBlock]:
        return [
            block
            for block in self.blocks.values()
            if block.active and block.operating_day == operating_day
        ]

    def _session_conflicts(
        self,
        operating_day: str,
        charger_id: str,
        start: int,
        end: int,
    ) -> List[str]:
        conflicts: List[str] = []
        for plan in self.plans.values():
            if plan.operating_day != operating_day or plan.cleared:
                continue
            for vehicle_id, sessions in plan.charging.items():
                for session in sessions:
                    if session.charger_id != charger_id:
                        continue
                    if start < session.end_minute and session.start_minute < end:
                        conflicts.append(
                            f"plan {plan.plan_no} vehicle {vehicle_id} "
                            f"[{session.start_minute}, {session.end_minute})"
                        )
        return conflicts

    def _apply_clear(
        self,
        key: Tuple[str, int],
        operating_day: str,
        plan_no: int,
        new_version: int,
    ) -> Dict[str, Any]:
        plan = FleetPlan(
            operating_day=operating_day,
            plan_no=plan_no,
            version=new_version,
            cleared=True,
        )
        self._record(
            {
                "type": "plan_submitted",
                "operating_day": operating_day,
                "plan_no": plan_no,
                "version": new_version,
                "trips": [],
            }
        )
        self.plans[key] = plan
        return self._render_plan(plan)

    def _apply_solution(
        self,
        key: Tuple[str, int],
        operating_day: str,
        plan_no: int,
        new_version: int,
        trip_energies: Dict[str, int],
        solution: "_Solution",
    ) -> Dict[str, Any]:
        charging: Dict[str, List[ChargeSession]] = {}
        for vehicle_id, sessions in solution.charging.items():
            charging[vehicle_id] = [
                ChargeSession(
                    charger_id=session.charger_id,
                    start_minute=session.start,
                    end_minute=session.end,
                )
                for session in sessions
            ]
        plan = FleetPlan(
            operating_day=operating_day,
            plan_no=plan_no,
            version=new_version,
            trip_ids=list(trip_energies),
            energy=dict(trip_energies),
            assignment=dict(solution.assignment),
            charging=charging,
            cleared=False,
        )
        self._record(
            {
                "type": "plan_submitted",
                "operating_day": operating_day,
                "plan_no": plan_no,
                "version": new_version,
                "trips": [
                    {"trip_id": trip_id, "energy": energy}
                    for trip_id, energy in trip_energies.items()
                ],
                "assignment": dict(solution.assignment),
                "charging": {
                    vehicle_id: [
                        {
                            "charger_id": session.charger_id,
                            "start_minute": session.start_minute,
                            "end_minute": session.end_minute,
                        }
                        for session in sessions
                    ]
                    for vehicle_id, sessions in charging.items()
                },
            }
        )
        self.plans[key] = plan
        return self._render_plan(plan)

    # ------------------------------------------------------------------
    # Internal: rendering
    # ------------------------------------------------------------------

    def _render_vehicle(self, vehicle: Vehicle) -> Dict[str, Any]:
        return {
            "vehicle_id": vehicle.id,
            "operating_day": vehicle.operating_day,
            "slots": [
                {"code": code, "equipment": equipment}
                for code, equipment in sorted(vehicle.slots.items())
            ],
            "battery_cap": vehicle.battery_cap,
            "midnight_charge": vehicle.midnight_charge,
        }

    def _render_charger(self, charger: Charger) -> Dict[str, Any]:
        return {
            "charger_id": charger.id,
            "operating_day": charger.operating_day,
        }

    def _render_block(self, block: ChargerBlock) -> Dict[str, Any]:
        return {
            "block_id": block.id,
            "operating_day": block.operating_day,
            "charger_id": block.charger_id,
            "start_minute": block.start_minute,
            "end_minute": block.end_minute,
            "status": "active" if block.active else "revoked",
        }

    def _render_plan(self, plan: FleetPlan) -> Dict[str, Any]:
        vehicles_used: Dict[str, Dict[str, Any]] = {}
        trips_view: List[Dict[str, Any]] = []
        for trip_id in plan.trip_ids:
            vehicle_id = plan.assignment.get(trip_id)
            trips_view.append(
                {
                    "trip_id": trip_id,
                    "energy": plan.energy.get(trip_id, 0),
                    "vehicle_id": vehicle_id,
                }
            )
            if vehicle_id is not None and vehicle_id not in vehicles_used:
                sessions = plan.charging.get(vehicle_id, [])
                vehicles_used[vehicle_id] = {
                    "vehicle_id": vehicle_id,
                    "charging": [
                        {
                            "charger_id": session.charger_id,
                            "start_minute": session.start_minute,
                            "end_minute": session.end_minute,
                            "duration_minutes": session.end_minute
                            - session.start_minute,
                        }
                        for session in sessions
                    ],
                }
        return {
            "operating_day": plan.operating_day,
            "plan_no": plan.plan_no,
            "version": plan.version,
            "cleared": plan.cleared,
            "trips": trips_view,
            "vehicles": [vehicles_used[vid] for vid in sorted(vehicles_used)],
            "vehicle_count": len(vehicles_used),
        }

    # ------------------------------------------------------------------
    # Internal: durability and replay
    # ------------------------------------------------------------------

    def _record(self, event: Dict[str, Any]) -> None:
        if self._journal is not None:
            self._journal.append(event)

    def _replay(self) -> None:
        assert self._journal is not None
        for event in self._journal.read_events():
            kind = event["type"]
            if kind not in FLEET_EVENT_TYPES:
                # Booking and settlement events share this journal; ignore.
                continue
            if kind == "vehicle_registered":
                vehicle = Vehicle(
                    id=event["vehicle_id"],
                    operating_day=event["operating_day"],
                    slots={s["code"]: s["equipment"] for s in event["slots"]},
                    battery_cap=event["battery_cap"],
                    midnight_charge=event["midnight_charge"],
                )
                self.vehicles.setdefault(vehicle.operating_day, {})[
                    vehicle.id
                ] = vehicle
            elif kind == "charger_registered":
                charger = Charger(
                    id=event["charger_id"],
                    operating_day=event["operating_day"],
                )
                self.chargers.setdefault(charger.operating_day, {})[
                    charger.id
                ] = charger
            elif kind == "charger_block_registered":
                block = ChargerBlock(
                    id=event["block_id"],
                    operating_day=event["operating_day"],
                    charger_id=event["charger_id"],
                    start_minute=event["start_minute"],
                    end_minute=event["end_minute"],
                )
                self.blocks[block.id] = block
                self._counters["block"] = max(
                    self._counters["block"], self._block_seq(block.id)
                )
            elif kind == "charger_block_revoked":
                self.blocks[event["block_id"]].active = False
            elif kind == "plan_submitted":
                self._replay_plan(event)
            else:  # pragma: no cover - guarded by journal validation
                raise RuntimeError(f"unknown fleet event {kind!r}")

    @staticmethod
    def _block_seq(block_id: str) -> int:
        try:
            return int(block_id.split("-", 1)[1])
        except (IndexError, ValueError):
            return 0

    def _replay_plan(self, event: Dict[str, Any]) -> None:
        operating_day = event["operating_day"]
        plan_no = event["plan_no"]
        raw_trips = event.get("trips", [])
        if not raw_trips:
            plan = FleetPlan(
                operating_day=operating_day,
                plan_no=plan_no,
                version=event["version"],
                cleared=True,
            )
        else:
            trip_ids = [raw["trip_id"] for raw in raw_trips]
            energy = {raw["trip_id"]: raw["energy"] for raw in raw_trips}
            assignment = dict(event["assignment"])
            charging = {
                vehicle_id: [
                    ChargeSession(
                        charger_id=raw["charger_id"],
                        start_minute=raw["start_minute"],
                        end_minute=raw["end_minute"],
                    )
                    for raw in sessions
                ]
                for vehicle_id, sessions in event.get("charging", {}).items()
            }
            plan = FleetPlan(
                operating_day=operating_day,
                plan_no=plan_no,
                version=event["version"],
                trip_ids=trip_ids,
                energy=energy,
                assignment=assignment,
                charging=charging,
                cleared=False,
            )
        self.plans[(operating_day, plan_no)] = plan
        self._counters["plan"] = max(self._counters["plan"], plan_no)

    # ------------------------------------------------------------------
    # Internal: small validation helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _required_str(payload: Dict[str, Any], key: str, label: str) -> str:
        value = payload.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValidationError(f"{label} must be a non-empty string")
        return value

    @staticmethod
    def _int_field(payload: Dict[str, Any], key: str, label: str) -> int:
        value = payload.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValidationError(f"{label} must be an integer")
        return value

    @staticmethod
    def _first_str(payload: Dict[str, Any], label: str, *keys: str) -> str:
        """First non-empty string among alias keys (tolerant HTTP input)."""

        for key in keys:
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value
        raise ValidationError(f"{label} must be a non-empty string")

    @staticmethod
    def _first_int(payload: Dict[str, Any], label: str, *keys: str) -> int:
        """First integer among alias keys; decimal strings are accepted too."""

        for key in keys:
            value = payload.get(key)
            if isinstance(value, bool):
                continue
            if isinstance(value, int):
                return value
            if isinstance(value, str) and value.strip().lstrip("-").isdigit():
                return int(value.strip())
        raise ValidationError(f"{label} must be an integer")


# ---------------------------------------------------------------------------
# Scheduling engine
# ---------------------------------------------------------------------------


@dataclass
class _Window:
    charger_id: str
    start: int
    end: int


@dataclass
class _Solution:
    assignment: Dict[str, str]
    charging: Dict[str, List[_Window]]


class _PlanSolver:
    """Search for the feasible plan using the fewest vehicles.

    Trip-to-vehicle assignment is enumerated by increasing vehicle count and
    searched in a deterministic order; for every candidate assignment each
    vehicle's charging need is solved independently as an interval placement
    problem (at most one continuous session per gap), with charger sessions
    scheduled greedily by earliest free minute.  The charger search backtracks
    across the whole vehicle group, which is exhaustive for these bounded
    inputs (<= 6 vehicles, <= 12 trips, integer minutes inside one day).
    """

    def __init__(
        self,
        booking: Any,
        vehicles: Dict[str, Vehicle],
        chargers: Dict[str, Charger],
        blocks: List[ChargerBlock],
        charger_busy: List[Dict[str, Any]],
        trip_energies: Dict[str, int],
    ) -> None:
        self._booking = booking
        self.vehicles = vehicles
        self.charger_ids = sorted(chargers)
        self.blocks = blocks
        self.charger_busy = charger_busy
        self.trip_energies = trip_energies
        # Trip id -> (departure minute, return minute, required slot map).
        self.trip_info: Dict[str, Tuple[int, int, Dict[str, str]]] = {}
        for trip_id in trip_energies:
            trip = booking.trips[trip_id]
            required = {slot.code: slot.equipment for slot in trip.slots}
            self.trip_info[trip_id] = (
                trip.stops[0].minute,
                trip.stops[-1].minute,
                required,
            )
        self.trip_ids = sorted(
            trip_energies,
            key=lambda tid: (
                self.trip_info[tid][0],
                self.trip_info[tid][1],
                tid,
            ),
        )
        # Per trip, the vehicles that support every required slot/equipment.
        self.compatible: Dict[str, List[str]] = {
            trip_id: sorted(
                vid
                for vid, vehicle in vehicles.items()
                if self._supports(vehicle, self.trip_info[trip_id][2])
            )
            for trip_id in self.trip_ids
        }

    @staticmethod
    def _supports(vehicle: Vehicle, required: Dict[str, str]) -> bool:
        for code, equipment in required.items():
            if vehicle.slots.get(code) != equipment:
                return False
        return True

    def solve(self) -> Optional[_Solution]:
        # Hard fail early: a trip with no compatible vehicle can never schedule.
        if any(not options for options in self.compatible.values()):
            return None
        vehicle_ids = sorted(self.vehicles)
        for count in range(1, len(vehicle_ids) + 1):
            for subset in itertools.combinations(vehicle_ids, count):
                solution = self._search_with_subset(set(subset))
                if solution is not None:
                    return solution
        return None

    def _search_with_subset(self, subset: set) -> Optional[_Solution]:
        assignment: Dict[str, str] = {}

        def search(index: int) -> Optional[Dict[str, str]]:
            if index == len(self.trip_ids):
                return dict(assignment)
            trip_id = self.trip_ids[index]
            options = [v for v in self.compatible[trip_id] if v in subset]
            departure, _return, _required = self.trip_info[trip_id]
            for vehicle_id in options:
                if self._vehicle_free(assignment, vehicle_id, departure):
                    assignment[trip_id] = vehicle_id
                    result = search(index + 1)
                    if result is not None:
                        return result
                    del assignment[trip_id]
            return None

        found = search(0)
        if found is None:
            return None
        return self._schedule_charging(found)

    def _vehicle_free(
        self, assignment: Dict[str, str], vehicle_id: str, departure: int
    ) -> bool:
        # Half-open driving windows; a return exactly at the next departure is
        # allowed, so a trip blocks the vehicle only while its return is later.
        for other_trip, other_vehicle in assignment.items():
            if other_vehicle != vehicle_id:
                continue
            other_return = self.trip_info[other_trip][1]
            if other_return > departure:
                return False
        return True

    def _schedule_charging(
        self, assignment: Dict[str, str]
    ) -> Optional[_Solution]:
        # Group trips per vehicle and order them by departure minute.
        per_vehicle: Dict[str, List[str]] = {}
        for trip_id, vehicle_id in assignment.items():
            per_vehicle.setdefault(vehicle_id, []).append(trip_id)
        for trips in per_vehicle.values():
            trips.sort(key=lambda tid: self.trip_info[tid][0])

        tasks: List[Tuple[Vehicle, List[str]]] = [
            (self.vehicles[vid], per_vehicle[vid]) for vid in sorted(per_vehicle)
        ]
        planner = _ChargingPlanner(
            tasks=tasks,
            charger_ids=self.charger_ids,
            blocks=self.blocks,
            external_busy=self.charger_busy,
            trip_info=self.trip_info,
            trip_energies=self.trip_energies,
        )
        windows = planner.run()
        if windows is None:
            return None
        return _Solution(assignment=assignment, charging=windows)


class _ChargingPlanner:
    """Chronological energy + charger placement search for one assignment.

    Steps are processed in global chronological order (each vehicle's gaps and
    trips are already ordered).  At a step the DFS knows that vehicle's
    current battery level, so it only enumerates *critical* session lengths:

    * ``0`` — leave the gap empty (legal when the current trip is covered);
    * the exact deficit needed to cover the current trip (compact minimum);
    * the buffer needed so the battery after this session covers the current
      trip *and every later trip of the same vehicle* even with no further
      charging (forces early over-charging around blocked/contended gaps).

    For each critical length it enumerates every integer placement inside the
    charger's currently free runs, backtracking jointly across vehicles and
    chargers while the shared occupancy list enforces one session per charger
    and all downtime/external windows.  An energy-only lookahead prunes states
    that cannot cover the remaining trips even with maximal future charging.
    The first complete solution is returned; shortest lengths are tried first
    so the emitted plan uses near-minimal charging minutes and leaves the most
    charger room for other plans.
    """

    TIME_LIMIT_SECONDS = 10.0

    def __init__(
        self,
        tasks: List[Tuple[Vehicle, List[str]]],
        charger_ids: List[str],
        blocks: List[ChargerBlock],
        external_busy: List[Dict[str, Any]],
        trip_info: Dict[str, Tuple[int, int, Dict[str, str]]],
        trip_energies: Dict[str, int],
    ) -> None:
        self.tasks = tasks
        self.charger_ids = charger_ids
        self.trip_info = trip_info
        self.trip_energies = trip_energies
        self.deadline = time.monotonic() + self.TIME_LIMIT_SECONDS
        self.busy: Dict[str, List[Tuple[int, int]]] = {
            charger_id: [] for charger_id in charger_ids
        }
        for item in external_busy:
            if item["charger_id"] in self.busy:
                self.busy[item["charger_id"]].append(
                    (item["start_minute"], item["end_minute"])
                )
        for block in blocks:
            if block.charger_id in self.busy:
                self.busy[block.charger_id].append(
                    (block.start_minute, block.end_minute)
                )
        for intervals in self.busy.values():
            intervals.sort()

        self.steps: List[Dict[str, Any]] = []
        self.initial_energy: Dict[str, int] = {}
        self.remaining_draw_at: List[int] = []
        for vehicle, trips in tasks:
            self.initial_energy[vehicle.id] = vehicle.midnight_charge
            previous_return = DAY_START
            vehicle_draw_total = sum(trip_energies[tid] for tid in trips)
            consumed = 0
            for index, trip_id in enumerate(trips):
                departure = trip_info[trip_id][0]
                gap_start = previous_return if index > 0 else DAY_START
                self.steps.append(
                    {
                        "vehicle": vehicle,
                        "vehicle_id": vehicle.id,
                        "trip_id": trip_id,
                        "gap_start": gap_start,
                        "gap_end": departure,
                    }
                )
                # Draw of this trip plus all later trips of the vehicle.
                self.remaining_draw_at.append(
                    vehicle_draw_total - consumed
                )
                consumed += trip_energies[trip_id]
                previous_return = trip_info[trip_id][1]

        self.chosen: List[Optional[_Window]] = [None] * len(self.steps)

    # ------------------------------------------------------------------
    def run(self) -> Optional[Dict[str, List[_Window]]]:
        energy = dict(self.initial_energy)
        if not self._dfs(0, energy):
            return None
        result: Dict[str, List[_Window]] = {
            vehicle.id: [] for vehicle, _ in self.tasks
        }
        for index, window in enumerate(self.chosen):
            if window is not None:
                result[self.steps[index]["vehicle_id"]].append(window)
        for sessions in result.values():
            sessions.sort(key=lambda w: (w.start, w.charger_id))
        return result

    # ------------------------------------------------------------------
    def _dfs(self, index: int, energy: Dict[str, int]) -> bool:
        if index == len(self.steps):
            return True
        if time.monotonic() > self.deadline:
            raise ValidationError(
                "fleet scheduling search exceeded its time budget"
            )
        step = self.steps[index]
        vehicle: Vehicle = step["vehicle"]
        vid = vehicle.id
        trip_id = step["trip_id"]
        need = self.trip_energies[trip_id]
        charge = energy[vid]
        gap_start, gap_end = step["gap_start"], step["gap_end"]
        gap_len = max(0, gap_end - gap_start)
        headroom = max(0, vehicle.battery_cap - charge)

        def advance(level_after_charge: int) -> Optional[Dict[str, int]]:
            if level_after_charge < need:
                return None
            nxt = dict(energy)
            nxt[vid] = level_after_charge - need
            return nxt

        # Critical lengths for this gap.
        lengths = {0}
        deficit = max(0, need - charge)
        if deficit > 0:
            lengths.add(min(deficit, gap_len, headroom))
        buffer_need = max(0, self.remaining_draw_at[index] - charge)
        if buffer_need > 0:
            lengths.add(min(buffer_need, gap_len, headroom))
        positive_lengths = sorted(length for length in lengths if length > 0)

        candidates = self._candidate_windows(index, positive_lengths)
        for window, length in candidates:
            self.busy[window.charger_id].append((window.start, window.end))
            self.busy[window.charger_id].sort()
            self.chosen[index] = window
            level_after = min(vehicle.battery_cap, charge + length)
            nxt = advance(level_after)
            if (
                nxt is not None
                and self._energy_lookahead(index + 1, nxt)
                and self._dfs(index + 1, nxt)
            ):
                return True
            self.chosen[index] = None
            self.busy[window.charger_id].remove((window.start, window.end))

        # Empty gap.
        nxt = advance(charge)
        if (
            nxt is not None
            and self._energy_lookahead(index + 1, nxt)
            and self._dfs(index + 1, nxt)
        ):
            return True
        return False

    def _energy_lookahead(
        self, start_index: int, energy: Dict[str, int]
    ) -> bool:
        """Necessary energy-only check over later steps (charger ignored)."""

        levels = dict(energy)
        for index in range(start_index, len(self.steps)):
            step = self.steps[index]
            vehicle = step["vehicle"]
            vid = vehicle.id
            level = levels[vid]
            gap_capacity = max(0, step["gap_end"] - step["gap_start"])
            level = min(vehicle.battery_cap, level + gap_capacity)
            need = self.trip_energies[step["trip_id"]]
            if level < need:
                return False
            levels[vid] = level - need
        return True

    def _candidate_windows(
        self, step_index: int, lengths: List[int]
    ) -> List[Tuple[_Window, int]]:
        if not lengths or not self.charger_ids:
            return []
        step = self.steps[step_index]
        gap_start, gap_end = step["gap_start"], step["gap_end"]
        seen: set = set()
        candidates: List[Tuple[_Window, int]] = []
        for charger_id in self.charger_ids:
            for run_start, run_end in self._free_runs(
                charger_id, gap_start, gap_end
            ):
                run_length = run_end - run_start
                for length in lengths:
                    if length > run_length:
                        continue
                    for start in range(run_start, run_end - length + 1):
                        key = (charger_id, start, start + length)
                        if key in seen:
                            continue
                        seen.add(key)
                        candidates.append(
                            (_Window(charger_id, start, start + length), length)
                        )
        # Shortest sessions first -> minimum charging minutes on the first
        # complete solution; ties by placement then charger id.
        candidates.sort(
            key=lambda pair: (
                pair[1],
                pair[0].start,
                pair[0].charger_id,
                pair[0].end,
            )
        )
        return candidates

    def _free_runs(
        self, charger_id: str, gap_start: int, gap_end: int
    ) -> List[Tuple[int, int]]:
        runs: List[Tuple[int, int]] = []
        cursor = gap_start
        for start, end in self.busy[charger_id]:
            if end <= cursor:
                continue
            if start >= gap_end:
                break
            if start > cursor:
                runs.append((cursor, min(start, gap_end)))
            cursor = max(cursor, end)
            if cursor >= gap_end:
                break
        if cursor < gap_end:
            runs.append((cursor, gap_end))
        return runs
