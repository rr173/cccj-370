"""Wheelchair shuttle booking domain.

Sits on top of :class:`~app.service.MapService`: dispatchers register trips
against an immutable map publication number, so every stop's entrance position
is snapshotted at trip registration time and later map republishing never
moves it.

Allocation rules implemented here:

* each order submits preference-ranked candidates (one direct segment or two
  transfer segments); the first candidate that can be fully arranged wins;
* a segment occupies one wheelchair slot matching the order's equipment type
  for its whole ride (boarding stop inclusive, alighting stop exclusive);
  the same slot can be reused by the next passenger boarding at the stop where
  the previous one alighted;
* within one candidate, slot combinations are compared in riding order and
  the lexicographically smallest slot-code tuple is chosen;
* an order either holds every segment or none; failures join the waitlist;
* entrance closures forbid boarding/alighting at the entrance while vehicles
  may still pass through; they re-open allocation for the displaced orders
  together with the original waitlist, always in original booking sequence;
* every accepted command is durably journaled (see :mod:`app.persistence`),
  so restarts reproduce identical trips, orders, allocations and manifests.

All methods are guarded by one re-entrant lock, which makes concurrent
requests serialise into a single consistent allocation history.
"""

from __future__ import annotations

import copy
import hashlib
import json
import threading
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .persistence import FLEET_EVENT_TYPES, Journal, SETTLEMENT_EVENT_TYPES
from .service import ConflictError, MapService, NotFoundError, ValidationError

MIN_TRANSFER_GAP = 5


# ---------------------------------------------------------------------------
# Domain records
# ---------------------------------------------------------------------------


@dataclass
class Slot:
    code: str
    equipment: str


@dataclass
class Stop:
    sequence: int
    minute: int
    entrance_id: str
    site_id: str
    position: Dict[str, Any]


@dataclass
class Trip:
    id: str
    operating_day: str
    publication: int
    stops: List[Stop]
    slots: List[Slot]
    # Per slot code, bookings are (order_id, boarding_stop_seq, alighting_stop_seq).
    occupancy: Dict[str, List[Tuple[str, int, int]]] = field(default_factory=dict)

    def stop(self, sequence: int) -> Optional[Stop]:
        for stop in self.stops:
            if stop.sequence == sequence:
                return stop
        return None


@dataclass
class Segment:
    trip_id: str
    boarding: int
    alighting: int


@dataclass
class Candidate:
    segments: List[Segment]


@dataclass
class Order:
    id: str
    operating_day: str
    origin_site: str
    destination_site: str
    equipment: str
    candidates: List[Candidate]
    request_hash: str
    sequence: int
    status: str = "waitlisted"  # confirmed | waitlisted | cancelled
    allocation: List[Tuple[str, str, int, int]] = field(default_factory=list)
    # Rendered booking history for stable audit output.
    history: List[Dict[str, Any]] = field(default_factory=list)


@dataclass
class Closure:
    id: str
    operating_day: str
    entrance_id: str
    start_minute: int
    end_minute: int
    active: bool = True


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class BookingService:
    def __init__(self, map_service: MapService, journal_path: Optional[str] = None) -> None:
        self._map = map_service
        self._lock = threading.RLock()
        self._journal = Journal(journal_path) if journal_path else None
        self.trips: Dict[str, Trip] = {}
        self.orders: Dict[str, Order] = {}
        self.closures: Dict[str, Closure] = {}
        self._sequence = 0
        self._counters = {"closure": 0}
        if self._journal is not None:
            self._replay()

    # ------------------------------------------------------------------
    # Trip registration
    # ------------------------------------------------------------------

    def register_trip(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            trip_id = self._required_str(payload, "id", "trip id")
            if trip_id in self.trips:
                raise ValidationError(f"trip {trip_id} already exists")
            operating_day = self._required_str(payload, "operating_day", "operating_day")
            publication = self._int_field(payload, "publication", "publication")
            # Raises NotFoundError (HTTP 404) when the publication never existed.
            snapshot = self._map.read_publication(publication)
            entrance_index = {e["entrance_id"]: e for e in snapshot["entrances"]}
            site_public = {s["site_id"]: s.get("public", True) for s in snapshot["sites"]}

            raw_stops = payload.get("stops")
            if not isinstance(raw_stops, list) or not raw_stops:
                raise ValidationError("stops must be a non-empty list")
            stops: List[Stop] = []
            last_minute: Optional[int] = None
            for index, raw in enumerate(raw_stops):
                if not isinstance(raw, dict):
                    raise ValidationError(f"stops[{index}] must be an object")
                minute = self._int_field(raw, "minute", f"stops[{index}].minute")
                if minute < 0:
                    raise ValidationError("stop minute must be a non-negative day minute")
                if last_minute is not None and minute <= last_minute:
                    raise ValidationError("stop minutes must be strictly increasing")
                last_minute = minute
                entrance_id = self._required_str(
                    raw, "entrance_id", f"stops[{index}].entrance_id"
                )
                entrance = entrance_index.get(entrance_id)
                if entrance is None:
                    raise ValidationError(
                        f"entrance {entrance_id} is not part of publication {publication}"
                    )
                if not site_public.get(entrance["site_id"], True):
                    raise ValidationError(
                        f"entrance {entrance_id} belongs to a non-public site and cannot be a stop"
                    )
                stops.append(
                    Stop(
                        sequence=index,
                        minute=minute,
                        entrance_id=entrance_id,
                        site_id=entrance["site_id"],
                        position=dict(entrance["position"]),
                    )
                )

            raw_slots = payload.get("slots")
            if not isinstance(raw_slots, list) or not raw_slots:
                raise ValidationError("slots must be a non-empty list")
            slots: List[Slot] = []
            seen_codes = set()
            for index, raw in enumerate(raw_slots):
                if not isinstance(raw, dict):
                    raise ValidationError(f"slots[{index}] must be an object")
                code = self._required_str(raw, "code", f"slots[{index}].code")
                if code in seen_codes:
                    raise ValidationError(f"duplicate wheelchair slot code {code}")
                seen_codes.add(code)
                equipment = self._required_str(
                    raw, "equipment", f"slots[{index}].equipment"
                )
                slots.append(Slot(code=code, equipment=equipment))

            event = {
                "type": "trip_registered",
                "trip_id": trip_id,
                "operating_day": operating_day,
                "publication": publication,
                "stops": [
                    {
                        "sequence": s.sequence,
                        "minute": s.minute,
                        "entrance_id": s.entrance_id,
                        "site_id": s.site_id,
                        "position": s.position,
                    }
                    for s in stops
                ],
                "slots": [{"code": s.code, "equipment": s.equipment} for s in slots],
            }
            self._record(event)
            trip = Trip(
                id=trip_id,
                operating_day=operating_day,
                publication=publication,
                stops=stops,
                slots=slots,
                occupancy={s.code: [] for s in slots},
            )
            self.trips[trip_id] = trip
            return self.render_trip(trip_id)

    # ------------------------------------------------------------------
    # Orders
    # ------------------------------------------------------------------

    def place_order(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            order_id = self._required_str(payload, "order_id", "order_id")
            request_hash = self._hash_payload(payload)
            existing = self.orders.get(order_id)
            if existing is not None:
                if existing.request_hash != request_hash:
                    raise ConflictError(
                        f"order {order_id} already exists with a different request"
                    )
                return self._render_order(existing, reused=True)

            operating_day = self._required_str(payload, "operating_day", "operating_day")
            origin = self._required_str(payload, "origin_site", "origin_site")
            destination = self._required_str(
                payload, "destination_site", "destination_site"
            )
            if origin == destination:
                raise ValidationError("origin_site and destination_site must differ")
            equipment = self._required_str(payload, "equipment", "equipment")
            raw_candidates = payload.get("candidates")
            if not isinstance(raw_candidates, list) or not raw_candidates:
                raise ValidationError("candidates must be a non-empty list")
            candidates = [
                self._parse_candidate(raw, index, operating_day, origin, destination)
                for index, raw in enumerate(raw_candidates)
            ]

            self._sequence += 1
            sequence = self._sequence
            order = Order(
                id=order_id,
                operating_day=operating_day,
                origin_site=origin,
                destination_site=destination,
                equipment=equipment,
                candidates=candidates,
                request_hash=request_hash,
                sequence=sequence,
            )
            self.orders[order_id] = order
            outcome = self._try_allocate(order, reason="booking")
            event = {
                "type": "order_placed",
                "order_id": order_id,
                "operating_day": operating_day,
                "origin_site": origin,
                "destination_site": destination,
                "equipment": equipment,
                "candidates": [
                    {
                        "segments": [
                            {
                                "trip_id": seg.trip_id,
                                "boarding": seg.boarding,
                                "alighting": seg.alighting,
                            }
                            for seg in candidate.segments
                        ]
                    }
                    for candidate in candidates
                ],
                "request_hash": request_hash,
                "sequence": sequence,
                "outcome": outcome,
            }
            self._record(event)
            return self._render_order(order)

    def cancel_order(self, order_id: str) -> Dict[str, Any]:
        with self._lock:
            order = self.orders.get(order_id)
            if order is None:
                raise NotFoundError(f"order {order_id} does not exist")
            if order.status == "cancelled":
                # Idempotent: retrying a cancellation reports the same state.
                return {"order_id": order_id, "status": "cancelled", "filled": []}
            fill_results = self._apply_cancel(order)
            self._record(
                {
                    "type": "order_cancelled",
                    "order_id": order_id,
                    "previous_status": order.status,
                }
            )
            return {"order_id": order_id, "status": "cancelled", "filled": fill_results}

    def _apply_cancel(self, order: Order) -> List[Dict[str, Any]]:
        """Release the order and let the waitlist compete for the freed slots."""

        released = self._release(order)
        order.status = "cancelled"
        order.allocation = []
        if not released:
            return []
        return self._fill_waitlist(reason="order_cancelled")

    # ------------------------------------------------------------------
    # Entrance closures
    # ------------------------------------------------------------------

    def register_closure(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            closure_id = payload.get("id")
            if closure_id is not None:
                if not isinstance(closure_id, str) or not closure_id.strip():
                    raise ValidationError("closure id must be a non-empty string")
                if closure_id in self.closures:
                    raise ValidationError(f"closure {closure_id} already exists")
            else:
                self._counters["closure"] += 1
                closure_id = f"c-{self._counters['closure']}"

            operating_day = self._required_str(payload, "operating_day", "operating_day")
            entrance_id = self._required_str(payload, "entrance_id", "entrance_id")
            start = self._int_field(payload, "start_minute", "start_minute")
            end = self._int_field(payload, "end_minute", "end_minute")
            if start < 0 or end <= start:
                raise ValidationError(
                    "closure window must satisfy 0 <= start_minute < end_minute"
                )
            closure = Closure(
                id=closure_id,
                operating_day=operating_day,
                entrance_id=entrance_id,
                start_minute=start,
                end_minute=end,
            )
            self.closures[closure_id] = closure
            self._record(
                {
                    "type": "closure_registered",
                    "closure_id": closure_id,
                    "operating_day": operating_day,
                    "entrance_id": entrance_id,
                    "start_minute": start,
                    "end_minute": end,
                }
            )
            return self._closure_effects(closure)

    def _closure_effects(self, closure: Closure) -> Dict[str, Any]:
        """Rebooking reaction shared by live requests and journal replay."""

        affected_order_ids = {
            order.id
            for order in self.orders.values()
            if order.status == "confirmed" and self._itinerary_blocked(order)
        }
        affected = [
            self.orders[oid]
            for oid in sorted(affected_order_ids, key=lambda x: self.orders[x].sequence)
        ]
        for order in affected:
            self._release(order)
            order.status = "waitlisted"
            order.allocation = []

        # The original waitlist keeps its booking order; displaced orders
        # join the same queue at their original booking positions.
        rebooked = self._fill_waitlist(reason="closure_registered")
        rebooked_ids = {r["order_id"] for r in rebooked}
        results: List[Dict[str, Any]] = [
            {
                "order_id": order.id,
                "result": "waitlisted",
                "detail": "closure invalidated the itinerary and no candidate fits",
            }
            for order in affected
            if order.id not in rebooked_ids
        ]
        results.extend(rebooked)
        return {
            "closure_id": closure.id,
            "entrance_id": closure.entrance_id,
            "operating_day": closure.operating_day,
            "window": {
                "start_minute": closure.start_minute,
                "end_minute": closure.end_minute,
            },
            "results": results,
        }

    def revoke_closure(self, closure_id: str) -> Dict[str, Any]:
        with self._lock:
            closure = self.closures.get(closure_id)
            if closure is None:
                raise NotFoundError(f"closure {closure_id} does not exist")
            if not closure.active:
                return {"closure_id": closure_id, "status": "revoked", "filled": []}
            closure.active = False
            self._record({"type": "closure_revoked", "closure_id": closure_id})
            fill_results = self._fill_waitlist(reason="closure_revoked")
            return {"closure_id": closure_id, "status": "revoked", "filled": fill_results}

    # ------------------------------------------------------------------
    # Read model
    # ------------------------------------------------------------------

    def get_order(self, order_id: str) -> Dict[str, Any]:
        with self._lock:
            order = self.orders.get(order_id)
            if order is None:
                raise NotFoundError(f"order {order_id} does not exist")
            return self._render_order(order)

    def list_orders(self, operating_day: Optional[str] = None,
                    status: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            orders = sorted(self.orders.values(), key=lambda o: o.sequence)
            rendered = [self._render_order(o) for o in orders]
            if operating_day is not None:
                rendered = [o for o in rendered if o["operating_day"] == operating_day]
            if status is not None:
                rendered = [o for o in rendered if o["status"] == status]
            return {"orders": rendered}

    def get_manifest(self, trip_id: str) -> Dict[str, Any]:
        with self._lock:
            trip = self.trips.get(trip_id)
            if trip is None:
                raise NotFoundError(f"trip {trip_id} does not exist")
            bookings: List[Dict[str, Any]] = []
            for order in sorted(self.orders.values(), key=lambda o: o.sequence):
                if order.status != "confirmed":
                    continue
                for allocated_trip, slot_code, boarding, alighting in order.allocation:
                    if allocated_trip != trip_id:
                        continue
                    bookings.append(
                        {
                            "order_id": order.id,
                            "equipment": order.equipment,
                            "boarding_stop": self._stop_view(trip, boarding),
                            "alighting_stop": self._stop_view(trip, alighting),
                            "slot_code": slot_code,
                        }
                    )
            pickups = sorted(
                (b for b in bookings),
                key=lambda b: (b["boarding_stop"]["sequence"], b["slot_code"], b["order_id"]),
            )
            blocked = [
                {
                    "sequence": stop.sequence,
                    "entrance_id": stop.entrance_id,
                    "closure_ids": [
                        c.id
                        for c in self._active_closures(trip.operating_day)
                        if c.entrance_id == stop.entrance_id
                        and c.start_minute <= stop.minute < c.end_minute
                    ],
                }
                for stop in trip.stops
            ]
            blocked = [b for b in blocked if b["closure_ids"]]
            waitlisted = [
                {
                    "order_id": order.id,
                    "equipment": order.equipment,
                    "origin_site": order.origin_site,
                    "destination_site": order.destination_site,
                }
                for order in sorted(self.orders.values(), key=lambda o: o.sequence)
                if order.status == "waitlisted" and order.operating_day == trip.operating_day
            ]
            return {
                "trip_id": trip_id,
                "operating_day": trip.operating_day,
                "publication": trip.publication,
                "stops": [self._stop_view(trip, s.sequence) for s in trip.stops],
                "slots": [{"code": s.code, "equipment": s.equipment} for s in trip.slots],
                "bookings": bookings,
                "pickup_sequence": pickups,
                "blocked_stops": blocked,
                "waitlisted_orders": waitlisted,
            }

    def render_trip(self, trip_id: str) -> Dict[str, Any]:
        with self._lock:
            trip = self.trips.get(trip_id)
            if trip is None:
                raise NotFoundError(f"trip {trip_id} does not exist")
            return {
                "trip_id": trip.id,
                "operating_day": trip.operating_day,
                "publication": trip.publication,
                "stops": [self._stop_view(trip, s.sequence) for s in trip.stops],
                "slots": [{"code": s.code, "equipment": s.equipment} for s in trip.slots],
            }

    def list_trips(self, operating_day: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            trips = sorted(self.trips.values(), key=lambda t: t.id)
            rendered = [self.render_trip(t.id) for t in trips]
            if operating_day is not None:
                rendered = [t for t in rendered if t["operating_day"] == operating_day]
            return {"trips": rendered}

    def list_closures(self, operating_day: Optional[str] = None,
                      entrance_id: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            closures = sorted(self.closures.values(), key=lambda c: c.id)
            rendered = [self._render_closure(c) for c in closures]
            if operating_day is not None:
                rendered = [c for c in rendered if c["operating_day"] == operating_day]
            if entrance_id is not None:
                rendered = [c for c in rendered if c["entrance_id"] == entrance_id]
            return {"closures": rendered}

    def get_closure(self, closure_id: str) -> Dict[str, Any]:
        with self._lock:
            closure = self.closures.get(closure_id)
            if closure is None:
                raise NotFoundError(f"closure {closure_id} does not exist")
            return self._render_closure(closure)

    # ------------------------------------------------------------------
    # Internal: candidate validation
    # ------------------------------------------------------------------

    def _parse_candidate(
        self,
        raw: Any,
        index: int,
        operating_day: str,
        origin: str,
        destination: str,
    ) -> Candidate:
        prefix = f"candidates[{index}]"
        if not isinstance(raw, dict):
            raise ValidationError(f"{prefix} must be an object")
        raw_segments = raw.get("segments")
        if not isinstance(raw_segments, list) or not raw_segments:
            raise ValidationError(f"{prefix}.segments must be a non-empty list")
        if len(raw_segments) > 2:
            raise ValidationError("a candidate is one direct segment or two transfer segments")
        segments: List[Segment] = []
        for seg_index, raw_seg in enumerate(raw_segments):
            if not isinstance(raw_seg, dict):
                raise ValidationError(f"{prefix}.segments[{seg_index}] must be an object")
            trip_id = self._required_str(
                raw_seg, "trip_id", f"{prefix}.segments[{seg_index}].trip_id"
            )
            boarding = self._int_field(
                raw_seg, "boarding", f"{prefix}.segments[{seg_index}].boarding"
            )
            alighting = self._int_field(
                raw_seg, "alighting", f"{prefix}.segments[{seg_index}].alighting"
            )
            trip = self.trips.get(trip_id)
            if trip is None:
                raise ValidationError(f"{prefix}.segments[{seg_index}]: trip {trip_id} is not registered")
            if trip.operating_day != operating_day:
                raise ValidationError(
                    f"{prefix}.segments[{seg_index}]: trip {trip_id} runs on "
                    f"{trip.operating_day}, not the order day {operating_day}"
                )
            board_stop = trip.stop(boarding)
            alight_stop = trip.stop(alighting)
            if board_stop is None or alight_stop is None:
                raise ValidationError(
                    f"{prefix}.segments[{seg_index}]: stop sequence out of range"
                )
            if not boarding < alighting:
                raise ValidationError(
                    f"{prefix}.segments[{seg_index}]: boarding must precede alighting"
                )
            segments.append(Segment(trip_id=trip_id, boarding=boarding, alighting=alighting))

        first_board = self.trips[segments[0].trip_id].stop(segments[0].boarding)
        last_alight = self.trips[segments[-1].trip_id].stop(segments[-1].alighting)
        if first_board.site_id != origin:
            raise ValidationError(
                f"{prefix}: first boarding stop is at {first_board.site_id}, "
                f"not the origin site {origin}"
            )
        if last_alight.site_id != destination:
            raise ValidationError(
                f"{prefix}: last alighting stop is at {last_alight.site_id}, "
                f"not the destination site {destination}"
            )

        if len(segments) == 2:
            first, second = segments
            if first.trip_id == second.trip_id:
                raise ValidationError("a transfer must use two different trips")
            transfer_off = self.trips[first.trip_id].stop(first.alighting)
            transfer_on = self.trips[second.trip_id].stop(second.boarding)
            if transfer_off.entrance_id != transfer_on.entrance_id:
                raise ValidationError(
                    "transfer must happen at the same entrance: "
                    f"alight at {transfer_off.entrance_id}, board at {transfer_on.entrance_id}"
                )
            if transfer_off.position != transfer_on.position:
                raise ValidationError(
                    "transfer stops reference the same entrance but different frozen positions"
                )
            if transfer_on.minute - transfer_off.minute < MIN_TRANSFER_GAP:
                raise ValidationError(
                    f"transfer gap must be at least {MIN_TRANSFER_GAP} minutes"
                )
        return Candidate(segments=segments)

    # ------------------------------------------------------------------
    # Internal: allocation engine
    # ------------------------------------------------------------------

    def _slot_free(
        self,
        trip: Trip,
        slot_code: str,
        boarding: int,
        alighting: int,
    ) -> bool:
        # Intervals are [boarding, alighting): reuse is allowed when the next
        # passenger boards exactly where the previous one alighted.
        for _order_id, existing_board, existing_alight in trip.occupancy[slot_code]:
            if boarding < existing_alight and existing_board < alighting:
                return False
        return True

    def _candidate_fit(
        self, order: Order, candidate: Candidate
    ) -> Optional[List[Tuple[str, str]]]:
        """Return (trip_id, slot_code) per segment, lexicographically smallest.

        A candidate only fits when every boarding/alighting stop is currently
        usable, i.e. no active closure of the order's operating day covers its
        minute.  Closures never forbid merely passing through a stop.
        """

        closures = self._active_closures(order.operating_day)
        for segment in candidate.segments:
            trip = self.trips[segment.trip_id]
            for sequence in (segment.boarding, segment.alighting):
                stop = trip.stop(sequence)
                for closure in closures:
                    if closure.entrance_id != stop.entrance_id:
                        continue
                    if closure.start_minute <= stop.minute < closure.end_minute:
                        return None

        chosen: List[Tuple[str, str]] = []

        def search(segment_index: int) -> bool:
            if segment_index == len(candidate.segments):
                return True
            segment = candidate.segments[segment_index]
            trip = self.trips[segment.trip_id]
            options = sorted(
                slot.code
                for slot in trip.slots
                if slot.equipment == order.equipment
                and self._slot_free(trip, slot.code, segment.boarding, segment.alighting)
            )
            for slot_code in options:
                trip.occupancy[slot_code].append(
                    (order.id, segment.boarding, segment.alighting)
                )
                chosen.append((segment.trip_id, slot_code))
                if search(segment_index + 1):
                    return True
                chosen.pop()
                trip.occupancy[slot_code].pop()
            return False

        return chosen if search(0) else None

    def _try_allocate(self, order: Order, reason: str) -> str:
        for candidate_index, candidate in enumerate(order.candidates):
            fit = self._candidate_fit(order, candidate)
            if fit is None:
                continue
            allocation: List[Tuple[str, str, int, int]] = []
            for segment, (trip_id, slot_code) in zip(candidate.segments, fit):
                allocation.append(
                    (trip_id, slot_code, segment.boarding, segment.alighting)
                )
            order.status = "confirmed"
            order.allocation = allocation
            order.history.append(
                {
                    "reason": reason,
                    "candidate_index": candidate_index,
                    "segments": [
                        {
                            "trip_id": trip_id,
                            "slot_code": slot_code,
                            "boarding": boarding,
                            "alighting": alighting,
                        }
                        for trip_id, slot_code, boarding, alighting in allocation
                    ],
                }
            )
            return "confirmed"
        order.status = "waitlisted"
        order.allocation = []
        return "waitlisted"

    def _release(self, order: Order) -> bool:
        if order.status != "confirmed":
            return False
        for trip_id, slot_code, boarding, alighting in order.allocation:
            occupancy = self.trips[trip_id].occupancy[slot_code]
            occupancy.remove((order.id, boarding, alighting))
        return True

    def _fill_waitlist(self, reason: str) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        for order in sorted(
            (o for o in self.orders.values() if o.status == "waitlisted"),
            key=lambda o: o.sequence,
        ):
            outcome = self._try_allocate(order, reason=reason)
            if outcome == "confirmed":
                results.append(
                    {
                        "order_id": order.id,
                        "result": "rebooked" if reason == "closure_registered" else "filled",
                        "allocation": self._allocation_view(order),
                    }
                )
        return results

    def _itinerary_blocked(self, order: Order) -> bool:
        """True when any used boarding/alighting stop falls in an active closure."""

        closures = self._active_closures(order.operating_day)
        if not closures:
            return False
        for trip_id, _slot_code, boarding, alighting in order.allocation:
            trip = self.trips[trip_id]
            for sequence in (boarding, alighting):
                stop = trip.stop(sequence)
                for closure in closures:
                    if closure.entrance_id != stop.entrance_id:
                        continue
                    if closure.start_minute <= stop.minute < closure.end_minute:
                        return True
        return False

    def _active_closures(self, operating_day: str) -> List[Closure]:
        return [
            closure
            for closure in self.closures.values()
            if closure.active and closure.operating_day == operating_day
        ]

    # ------------------------------------------------------------------
    # Internal: rendering
    # ------------------------------------------------------------------

    def _stop_view(self, trip: Trip, sequence: int) -> Dict[str, Any]:
        stop = trip.stop(sequence)
        if stop is None:  # pragma: no cover - callers always pass valid sequences
            raise ValidationError(f"trip {trip.id} has no stop {sequence}")
        return {
            "sequence": stop.sequence,
            "minute": stop.minute,
            "entrance_id": stop.entrance_id,
            "site_id": stop.site_id,
            "position": stop.position,
        }

    def _allocation_view(self, order: Order) -> List[Dict[str, Any]]:
        return [
            {
                "trip_id": trip_id,
                "slot_code": slot_code,
                "boarding": boarding,
                "alighting": alighting,
            }
            for trip_id, slot_code, boarding, alighting in order.allocation
        ]

    def _render_order(self, order: Order, reused: bool = False) -> Dict[str, Any]:
        return {
            "order_id": order.id,
            "operating_day": order.operating_day,
            "origin_site": order.origin_site,
            "destination_site": order.destination_site,
            "equipment": order.equipment,
            "status": order.status,
            "booking_sequence": order.sequence,
            "allocation": self._allocation_view(order),
            "candidate_count": len(order.candidates),
            "history": list(order.history),
            "reused": reused,
        }

    def _render_closure(self, closure: Closure) -> Dict[str, Any]:
        return {
            "closure_id": closure.id,
            "operating_day": closure.operating_day,
            "entrance_id": closure.entrance_id,
            "start_minute": closure.start_minute,
            "end_minute": closure.end_minute,
            "status": "active" if closure.active else "revoked",
        }

    # ------------------------------------------------------------------
    # Internal: durability and replay
    # ------------------------------------------------------------------

    def _record(self, event: Dict[str, Any]) -> None:
        if self._journal is not None:
            self._journal.append(event)

    def _replay(self) -> None:
        assert self._journal is not None
        # Replay re-executes the deterministic scheduling reaction of every
        # command event, so only intent (not derived allocations) is journaled.
        for event in self._journal.read_events():
            kind = event["type"]
            if kind in SETTLEMENT_EVENT_TYPES or kind in FLEET_EVENT_TYPES:
                # Optional settlement/fleet history stored in the same
                # journal file; this service ignores it and each owning
                # service replays its own events.
                continue
            if kind == "trip_registered":
                self._replay_trip(event)
            elif kind == "order_placed":
                self._replay_order(event)
            elif kind == "order_cancelled":
                self._apply_cancel(self.orders[event["order_id"]])
            elif kind == "closure_registered":
                self._counters["closure"] += 1
                closure = Closure(
                    id=event["closure_id"],
                    operating_day=event["operating_day"],
                    entrance_id=event["entrance_id"],
                    start_minute=event["start_minute"],
                    end_minute=event["end_minute"],
                )
                self.closures[closure.id] = closure
                self._closure_effects(closure)
            elif kind == "closure_revoked":
                closure = self.closures[event["closure_id"]]
                closure.active = False
                self._fill_waitlist(reason="closure_revoked")
            else:  # pragma: no cover - guarded by journal validation
                raise RuntimeError(f"unknown booking event {kind!r}")
        # Deterministic replay guard: occupancy reconstructed from confirmed
        # orders must match the per-slot booking lists exactly.
        for trip in self.trips.values():
            expected: Dict[str, List[Tuple[str, int, int]]] = {
                slot.code: [] for slot in trip.slots
            }
            for order in self.orders.values():
                if order.status != "confirmed":
                    continue
                for trip_id, slot_code, boarding, alighting in order.allocation:
                    if trip_id == trip.id:
                        expected[slot_code].append((order.id, boarding, alighting))
            for code, entries in expected.items():
                assert trip.occupancy[code] == entries, (
                    f"replay mismatch on trip {trip.id} slot {code}"
                )

    def _replay_trip(self, event: Dict[str, Any]) -> None:
        stops = [
            Stop(
                sequence=raw["sequence"],
                minute=raw["minute"],
                entrance_id=raw["entrance_id"],
                site_id=raw["site_id"],
                position=dict(raw["position"]),
            )
            for raw in event["stops"]
        ]
        slots = [Slot(code=raw["code"], equipment=raw["equipment"]) for raw in event["slots"]]
        trip = Trip(
            id=event["trip_id"],
            operating_day=event["operating_day"],
            publication=event["publication"],
            stops=stops,
            slots=slots,
            occupancy={slot.code: [] for slot in slots},
        )
        self.trips[trip.id] = trip

    def _replay_order(self, event: Dict[str, Any]) -> None:
        candidates = [
            Candidate(
                segments=[
                    Segment(
                        trip_id=raw["trip_id"],
                        boarding=raw["boarding"],
                        alighting=raw["alighting"],
                    )
                    for raw in candidate["segments"]
                ]
            )
            for candidate in event["candidates"]
        ]
        self._sequence = max(self._sequence, event["sequence"])
        order = Order(
            id=event["order_id"],
            operating_day=event["operating_day"],
            origin_site=event["origin_site"],
            destination_site=event["destination_site"],
            equipment=event["equipment"],
            candidates=candidates,
            request_hash=event["request_hash"],
            sequence=event["sequence"],
        )
        self.orders[order.id] = order
        self._try_allocate(order, reason="booking")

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
    def _hash_payload(payload: Dict[str, Any]) -> str:
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
