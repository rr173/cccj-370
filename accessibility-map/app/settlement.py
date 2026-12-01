"""Operations handover, driver confirmation and finance settlement.

This module sits next to :class:`~app.booking.BookingService`.  Dispatching
freezes a *handover* (交接) for one operating day, the driver confirms
(核报) each handed-over car segment, and finance closes (关账) numbered
billing batches against one consistent confirmation state.

Rules implemented here:

* **Handover** — a dispatcher hands over the confirmed orders of one operating
  day exactly once.  For every trip of that day it names one carrier
  (承运方), the base fare in fen paid per car segment (基础费), and the
  completion bonus in fen that a segment earns when it is the final leg of a
  two-leg transfer journey (换乘末段完成奖励).  Amounts are non-negative
  integers.  The handed-over roster (order, trip, boarding/alighting stop,
  slot) is copied into the handover record, so later cancellations, waitlist
  fills or re-bookings never alter it.  A second handover for the same day is
  a conflict.
* **Driver reports** — a driver reads exactly the handed-over roster.  Every
  roster segment can be reported delivered (已送达) or not (未送达); reports
  may be corrected.  A report carries the segment report version the driver
  last saw (0 before the first report).  Two concurrent submissions that both
  saw the same version: only one wins, the stale one receives ``409`` and can
  re-read the current state.  Segments outside the roster are refused.
* **Finance batches** — closing names an operating day and a batch number.
  Every delivered segment owes its trip's base fare.  A two-leg journey owes
  the completion bonus exactly once, when *both* legs are reported delivered,
  to the carrier of the final leg's trip; unreported and not-delivered legs
  owe nothing.  Each batch itemises per order the current payable amount
  minus what earlier batches already billed for that item; base fare is
  listed per car segment, the completion bonus as its own item, and zero
  differences are omitted.  Each item names the carrier, the amount and the
  report versions the calculation rests on (unreported counts as 0), and
  per-carrier subtotals are given.  A re-report after closing may create
  negative differences — even when it comes from another carrier — and those
  flow into the completion bonus exactly as before.
* An empty batch is legal.  Closing the same batch number twice for the same
  operating day returns the original stored bill verbatim rather than billing
  a difference twice.  One close computes everything from a single
  confirmation snapshot taken under the service lock, so concurrent closes
  cannot double-pay a difference.
* Every accepted command is journaled (``day_handed_over``, ``segment_reported``,
  ``batch_closed``) through the same append-only journal as booking; restart
  replays the identical handover, report versions and stored bills.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .persistence import Journal
from .service import ConflictError, NotFoundError, ValidationError


# ---------------------------------------------------------------------------
# Domain records
# ---------------------------------------------------------------------------


def segment_key(order_id: str, trip_id: str, boarding: int, alighting: int) -> str:
    return f"{order_id}|{trip_id}|{boarding}|{alighting}"


@dataclass
class HandoverSegment:
    """One handed-over car segment: a booking of an order on a trip.

    Settlement terms are copied in at handover time so the roster can be
    rendered and re-read without consulting mutable booking state.
    """

    order_id: str
    trip_id: str
    slot_code: str
    boarding: int
    alighting: int
    leg_index: int  # 0-based position inside the order's journey
    leg_count: int  # 1 (direct) or 2 (transfer)
    booking_sequence: int
    carrier: str
    base_fare_fen: int
    completion_bonus_fen: int
    # Frozen stops, so the roster stays readable: sequence, minute,
    # entrance_id, site_id.
    boarding_stop: Dict[str, Any]
    alighting_stop: Dict[str, Any]

    @property
    def key(self) -> str:
        return segment_key(self.order_id, self.trip_id, self.boarding, self.alighting)


@dataclass
class Handover:
    operating_day: str
    publication: Optional[int]
    # Per trip settlement terms: carrier, base fare, completion bonus.
    terms: Dict[str, Dict[str, Any]]
    segments: List[HandoverSegment]
    created_sequence: int = 0


@dataclass
class SegmentReport:
    version: int = 0
    delivered: Optional[bool] = None
    # Audit trail of every accepted report: {"version": n, "delivered": bool}.
    history: List[Dict[str, Any]] = field(default_factory=list)


@dataclass
class StoredBatch:
    """Immutable bill produced by one successful close."""

    operating_day: str
    batch_id: str
    sequence: int
    body: Dict[str, Any]


def _non_negative_int(payload: Dict[str, Any], key: str, label: str,
                      *aliases: str) -> int:
    for name in (key,) + aliases:
        value = payload.get(name)
        if value is not None:
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValidationError(f"{label} must be a non-negative integer (fen)")
            return value
    raise ValidationError(f"{label} must be a non-negative integer (fen)")


def _first_str(payload: Dict[str, Any], label: str, *keys: str) -> str:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value
    raise ValidationError(f"{label} must be a non-empty string")


def _first_int(payload: Dict[str, Any], label: str, *keys: str) -> int:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        if isinstance(value, dict):
            sequence = value.get("sequence")
            if isinstance(sequence, int) and not isinstance(sequence, bool):
                return sequence
    raise ValidationError(f"{label} must be an integer")


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class SettlementService:
    def __init__(
        self,
        booking: Any,
        journal_path: Optional[str] = None,
    ) -> None:
        self._booking = booking
        # Share the booking domain's re-entrant lock so a handover observes one
        # consistent allocation state and report/batch commands serialise with
        # the allocation engine.
        self._lock = getattr(booking, "_lock", None) or threading.RLock()
        self._journal = Journal(journal_path) if journal_path else None
        self.handovers: Dict[str, Handover] = {}
        self.reports: Dict[str, SegmentReport] = {}
        self.batches: Dict[Tuple[str, str], StoredBatch] = {}
        self._sequence = 0
        if self._journal is not None:
            self._replay()

    # ------------------------------------------------------------------
    # Handover
    # ------------------------------------------------------------------

    def handover(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            operating_day = _first_str(payload, "operating_day", "operating_day", "day")
            if operating_day in self.handovers:
                raise ConflictError(
                    f"operating day {operating_day} has already been handed over"
                )
            day_trips = sorted(
                (t for t in self._booking.trips.values()
                 if t.operating_day == operating_day),
                key=lambda t: t.id,
            )
            raw_terms = payload.get("trips")
            if raw_terms is None:
                raw_terms = payload.get("terms")
            raw_terms = self._normalize_terms(raw_terms)
            if not isinstance(raw_terms, dict):
                raise ValidationError("trips must be an object keyed by trip id")
            expected_ids = {t.id for t in day_trips}
            provided_ids = set(raw_terms)
            unknown = sorted(provided_ids - expected_ids)
            missing = sorted(expected_ids - provided_ids)
            if unknown:
                raise ValidationError(
                    "handover terms name trips not operating on "
                    f"{operating_day}: {', '.join(unknown)}"
                )
            if missing:
                raise ValidationError(
                    f"handover terms must cover every trip of {operating_day}; "
                    f"missing: {', '.join(missing)}"
                )

            terms: Dict[str, Dict[str, Any]] = {}
            for trip in day_trips:
                raw = raw_terms[trip.id]
                if not isinstance(raw, dict):
                    raise ValidationError(f"trips[{trip.id}] must be an object")
                terms[trip.id] = {
                    "carrier": _first_str(
                        raw, f"trips[{trip.id}].carrier", "carrier", "carrier_id",
                        "operator", "operator_id",
                    ),
                    "base_fare_fen": _non_negative_int(
                        raw, "base_fare_fen", f"trips[{trip.id}].base_fare_fen",
                        "base_fare", "base_fee_fen", "base_price_fen",
                    ),
                    "completion_bonus_fen": _non_negative_int(
                        raw, "completion_bonus_fen",
                        f"trips[{trip.id}].completion_bonus_fen",
                        "completion_bonus", "bonus_fen", "completion_reward_fen",
                        "transfer_bonus_fen",
                    ),
                }

            segments = self._build_roster(operating_day, terms)
            publication = self._publication_of(day_trips)
            self._sequence += 1
            handover = Handover(
                operating_day=operating_day,
                publication=publication,
                terms=terms,
                segments=segments,
                created_sequence=self._sequence,
            )
            # Journal first: a success returned to the dispatcher must be
            # durable, so a failed append leaves memory untouched.
            self._record(
                {
                    "type": "day_handed_over",
                    "operating_day": operating_day,
                    "publication": publication,
                    "terms": terms,
                    "segments": [self._segment_record(s) for s in segments],
                    "sequence": self._sequence,
                }
            )
            self.handovers[operating_day] = handover
            return self.render_handover(operating_day)

    @staticmethod
    def _normalize_terms(raw_terms: Any) -> Any:
        """Accept a trip-keyed object or a list of entries carrying a trip id."""

        if not isinstance(raw_terms, list):
            return raw_terms
        normalized: Dict[str, Any] = {}
        for entry in raw_terms:
            if not isinstance(entry, dict):
                raise ValidationError("trips list entries must be objects")
            trip_id = _first_str(entry, "trip id", "trip_id", "trip", "id")
            normalized[trip_id] = entry
        return normalized

    @staticmethod
    def _publication_of(trips: List[Any]) -> Optional[int]:
        publications = sorted({t.publication for t in trips})
        return publications[0] if len(publications) == 1 else None

    def _build_roster(
        self, operating_day: str, terms: Dict[str, Dict[str, Any]]
    ) -> List[HandoverSegment]:
        """Freeze the confirmed orders of the day exactly as they stand now."""

        segments: List[HandoverSegment] = []
        for order in sorted(self._booking.orders.values(), key=lambda o: o.sequence):
            if order.operating_day != operating_day or order.status != "confirmed":
                continue
            allocation = list(order.allocation)
            leg_count = len(allocation)
            for index, (trip_id, slot_code, boarding, alighting) in enumerate(allocation):
                trip = self._booking.trips.get(trip_id)
                if trip is None or trip.operating_day != operating_day:
                    continue
                board_stop = trip.stop(boarding)
                alight_stop = trip.stop(alighting)
                if board_stop is None or alight_stop is None:  # pragma: no cover
                    continue
                trip_terms = terms[trip_id]
                segments.append(
                    HandoverSegment(
                        order_id=order.id,
                        trip_id=trip_id,
                        slot_code=slot_code,
                        boarding=boarding,
                        alighting=alighting,
                        leg_index=index,
                        leg_count=leg_count,
                        booking_sequence=order.sequence,
                        carrier=trip_terms["carrier"],
                        base_fare_fen=trip_terms["base_fare_fen"],
                        completion_bonus_fen=trip_terms["completion_bonus_fen"],
                        boarding_stop={
                            "sequence": board_stop.sequence,
                            "minute": board_stop.minute,
                            "entrance_id": board_stop.entrance_id,
                            "site_id": board_stop.site_id,
                        },
                        alighting_stop={
                            "sequence": alight_stop.sequence,
                            "minute": alight_stop.minute,
                            "entrance_id": alight_stop.entrance_id,
                            "site_id": alight_stop.site_id,
                        },
                    )
                )
        return segments

    # ------------------------------------------------------------------
    # Driver roster and reports
    # ------------------------------------------------------------------

    def get_handover(self, operating_day: str) -> Dict[str, Any]:
        with self._lock:
            return self.render_handover(operating_day)

    def list_handovers(self, operating_day: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            days = sorted(self.handovers)
            if operating_day is not None:
                days = [d for d in days if d == operating_day]
            return {
                "handovers": [
                    {
                        "operating_day": day,
                        "publication": self.handovers[day].publication,
                        "carrier_count": len(
                            {t["carrier"] for t in self.handovers[day].terms.values()}
                        ),
                        "segment_count": len(self.handovers[day].segments),
                        "terms": self.handovers[day].terms,
                    }
                    for day in days
                ]
            }

    def get_roster(self, operating_day: str) -> Dict[str, Any]:
        with self._lock:
            handover = self._handover(operating_day)
            return self._render_roster(handover)

    def get_segment_report(self, operating_day: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Re-read one roster segment (with its current report version).

        Query-string values arrive as text; boarding/alighting are coerced to
        ints when they look like decimal integers.
        """

        with self._lock:
            handover = self._handover(operating_day)
            normalized = self._normalized_segment_payload(payload)
            key = self._segment_key_from_payload(normalized)
            segment = next((s for s in handover.segments if s.key == key), None)
            if segment is None:
                raise NotFoundError(
                    f"segment {key} is not part of the {operating_day} handover roster"
                )
            return self._render_segment(segment, self._report_for(key))

    def report_segment(self, operating_day: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            handover = self._handover(operating_day)
            payload = self._normalized_segment_payload(payload)
            key = self._segment_key_from_payload(payload)
            segment = next((s for s in handover.segments if s.key == key), None)
            if segment is None:
                raise ValidationError(
                    f"segment {key} is not part of the {operating_day} handover roster"
                )
            seen_version = _first_int(payload, "seen_version", "seen_version",
                                      "report_version", "observed_version", "version")
            if seen_version < 0:
                raise ValidationError("seen_version must be a non-negative integer")
            delivered = payload.get("delivered")
            if isinstance(delivered, str) and delivered in ("delivered", "not_delivered"):
                delivered = delivered == "delivered"
            if delivered is None and "status" in payload:
                status = payload.get("status")
                if status in ("delivered", "not_delivered"):
                    delivered = status == "delivered"
            if not isinstance(delivered, bool):
                raise ValidationError("delivered must be true or false")

            report = self._report_for(key)
            if seen_version != report.version:
                raise ConflictError(
                    f"segment {key} is at report version {report.version}, "
                    f"not the seen version {seen_version}; re-read the roster"
                )
            current = self._report_for(key)
            next_version = current.version + 1
            next_report = SegmentReport(
                version=next_version,
                delivered=delivered,
                history=list(current.history)
                + [{"version": next_version, "delivered": delivered}],
            )
            self._record(
                {
                    "type": "segment_reported",
                    "operating_day": operating_day,
                    "segment_key": key,
                    "order_id": segment.order_id,
                    "trip_id": segment.trip_id,
                    "boarding": segment.boarding,
                    "alighting": segment.alighting,
                    "version": next_version,
                    "delivered": delivered,
                }
            )
            self.reports[key] = next_report
            return self._render_segment(segment, next_report)

    @staticmethod
    def _normalized_segment_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
        """Accept the roster's own stop objects and query-string numbers."""

        normalized = dict(payload)
        # A caller may copy the roster's canonical segment_key verbatim and
        # pass it alone, or alongside the expanded fields.
        for key in ("segment_key", "segment"):
            raw = normalized.get(key)
            if isinstance(raw, str) and raw.count("|") == 3:
                parts = raw.split("|")
                try:
                    order_id, trip_id = parts[0], parts[1]
                    boarding, alighting = int(parts[2]), int(parts[3])
                except ValueError as exc:
                    raise ValidationError("segment_key is malformed") from exc
                for name, value in (("order_id", order_id), ("trip_id", trip_id),
                                    ("boarding", boarding),
                                    ("alighting", alighting)):
                    given = normalized.get(name)
                    if given is not None and given != value:
                        raise ValidationError(
                            f"{name} disagrees with segment_key {raw}"
                        )
                    normalized[name] = value
        for key in ("boarding", "alighting"):
            value = normalized.get(key)
            if isinstance(value, str):
                try:
                    normalized[key] = int(value)
                except ValueError as exc:
                    raise ValidationError(f"{key} must be an integer") from exc
        for key, stop_key in (("boarding", "boarding_stop"),
                              ("alighting", "alighting_stop")):
            stop = normalized.get(stop_key)
            if isinstance(stop, dict) and isinstance(stop.get("sequence"), int):
                normalized[key] = stop["sequence"]
        return normalized

    def _segment_key_from_payload(self, payload: Dict[str, Any]) -> str:
        order_id = _first_str(payload, "order_id", "order_id", "order")
        trip_id = _first_str(payload, "trip_id", "trip_id", "trip")
        boarding = _first_int(payload, "boarding", "boarding", "boarding_stop")
        alighting = _first_int(payload, "alighting", "alighting", "alighting_stop")
        return segment_key(order_id, trip_id, boarding, alighting)

    def _report_for(self, key: str) -> SegmentReport:
        return self.reports.get(key) or SegmentReport()

    # ------------------------------------------------------------------
    # Finance close
    # ------------------------------------------------------------------

    def close_batch(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        operating_day = _first_str(payload, "operating_day", "operating_day", "day")
        batch_id = _first_str(payload, "batch_id", "batch_id", "batch_no", "id")
        return self.close_batch_for(operating_day, batch_id)

    def close_batch_for(self, operating_day: str, batch_id: str) -> Dict[str, Any]:
        with self._lock:
            existing = self.batches.get((operating_day, batch_id))
            if existing is not None:
                # Idempotent re-read: the original bill verbatim, no new diff.
                return existing.body
            handover = self.handovers.get(operating_day)
            if handover is None:
                raise ConflictError(
                    f"operating day {operating_day} has not been handed over"
                )
            # One complete confirmation snapshot, taken under the lock, is the
            # sole basis for this batch.  Concurrent closes serialise and can
            # never compute the same difference twice.
            snapshot = {
                segment.key: self._report_for(segment.key)
                for segment in handover.segments
            }
            self._sequence += 1
            body = self._compute_batch(
                handover=handover,
                batch_id=batch_id,
                snapshot=snapshot,
                batch_sequence=self._sequence,
            )
            stored = StoredBatch(
                operating_day=operating_day,
                batch_id=batch_id,
                sequence=self._sequence,
                body=body,
            )
            self._record(
                {
                    "type": "batch_closed",
                    "operating_day": operating_day,
                    "batch_id": batch_id,
                    "sequence": stored.sequence,
                    "body": body,
                }
            )
            self.batches[(operating_day, batch_id)] = stored
            return body

    def _prior_billed(self, handover: Handover, before_sequence: int) -> Dict[str, int]:
        """Amount already billed per item key by earlier batches of the day.

        Earlier bills are immutable, so a later report correction never
        retroactively rewrites them — it only surfaces as a difference here.
        """

        prior: Dict[str, int] = {}
        for batch in self.batches.values():
            if batch.operating_day != handover.operating_day:
                continue
            if batch.sequence >= before_sequence:
                continue
            for item in batch.body["items"]:
                prior[item["item_key"]] = prior.get(item["item_key"], 0) + item["amount_fen"]
        return prior

    def _compute_batch(
        self,
        handover: Handover,
        batch_id: str,
        snapshot: Dict[str, SegmentReport],
        batch_sequence: int,
    ) -> Dict[str, Any]:
        prior = self._prior_billed(handover, batch_sequence)
        orders: Dict[str, List[HandoverSegment]] = {}
        for segment in handover.segments:
            orders.setdefault(segment.order_id, []).append(segment)
        items: List[Dict[str, Any]] = []

        def add_item(
            order_id: str,
            kind: str,
            item_key: str,
            carrier: str,
            amount: int,
            input_versions: List[Dict[str, Any]],
            basis: Dict[str, Any],
            segment: Optional[HandoverSegment] = None,
        ) -> None:
            previous = prior.get(item_key, 0)
            difference = amount - previous
            if difference == 0:
                return
            item: Dict[str, Any] = {
                "order_id": order_id,
                "kind": kind,
                "carrier": carrier,
                "amount_fen": difference,
                "current_payable_fen": amount,
                "previously_billed_fen": previous,
                "item_key": item_key,
                "report_versions": input_versions,
                "calculation": basis,
            }
            if segment is not None:
                item["trip_id"] = segment.trip_id
                item["slot_code"] = segment.slot_code
                item["boarding"] = segment.boarding
                item["alighting"] = segment.alighting
                item["leg_index"] = segment.leg_index
            items.append(item)

        ordered_orders = sorted(
            orders.items(), key=lambda pair: (pair[1][0].booking_sequence, pair[0])
        )
        for order_id, order_segments in ordered_orders:
            order_segments.sort(key=lambda s: (s.leg_index, s.trip_id, s.boarding))
            for segment in order_segments:
                report = snapshot.get(segment.key, SegmentReport())
                amount = segment.base_fare_fen if report.delivered is True else 0
                add_item(
                    order_id=order_id,
                    kind="base_fare",
                    item_key=f"{order_id}#base#{segment.key}",
                    carrier=segment.carrier,
                    amount=amount,
                    input_versions=[
                        {"segment_key": segment.key, "version": report.version}
                    ],
                    basis={
                        "rule": "delivered segment owes its trip's base fare",
                        "delivered": report.delivered,
                        "base_fare_fen": segment.base_fare_fen,
                    },
                    segment=segment,
                )

            # A journey earns the completion bonus once, only when it has two
            # legs and both are reported delivered.  It belongs to the carrier
            # of the final leg's trip regardless of who corrected the reports.
            if len(order_segments) == 2:
                first, last = order_segments[0], order_segments[1]
                first_report = snapshot.get(first.key, SegmentReport())
                last_report = snapshot.get(last.key, SegmentReport())
                both = (
                    first_report.delivered is True and last_report.delivered is True
                )
                amount = last.completion_bonus_fen if both else 0
                add_item(
                    order_id=order_id,
                    kind="completion_bonus",
                    item_key=f"{order_id}#completion",
                    carrier=last.carrier,
                    amount=amount,
                    input_versions=[
                        {"segment_key": first.key, "version": first_report.version},
                        {"segment_key": last.key, "version": last_report.version},
                    ],
                    basis={
                        "rule": (
                            "two-leg journey earns the completion bonus once "
                            "when both legs are delivered"
                        ),
                        "first_leg_delivered": first_report.delivered,
                        "last_leg_delivered": last_report.delivered,
                        "completion_bonus_fen": last.completion_bonus_fen,
                        "final_leg_trip_id": last.trip_id,
                    },
                )

        carriers = sorted({item["carrier"] for item in items})
        subtotals = [
            {
                "carrier": carrier,
                "amount_fen": sum(
                    item["amount_fen"]
                    for item in items
                    if item["carrier"] == carrier
                ),
            }
            for carrier in carriers
        ]
        total = sum(item["amount_fen"] for item in items)
        return {
            "operating_day": handover.operating_day,
            "batch_id": batch_id,
            "batch_sequence": batch_sequence,
            "publication": handover.publication,
            "items": items,
            "subtotals": subtotals,
            "total_fen": total,
            "empty": not items,
        }

    # ------------------------------------------------------------------
    # Batch read model
    # ------------------------------------------------------------------

    def get_batch(self, operating_day: str, batch_id: str) -> Dict[str, Any]:
        with self._lock:
            batch = self.batches.get((operating_day, batch_id))
            if batch is None:
                raise NotFoundError(
                    f"batch {batch_id} for {operating_day} has not been closed"
                )
            return batch.body

    def list_batches(self, operating_day: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            batches = sorted(self.batches.values(), key=lambda b: b.sequence)
            if operating_day is not None:
                batches = [b for b in batches if b.operating_day == operating_day]
            return {"batches": [b.body for b in batches]}

    # ------------------------------------------------------------------
    # Internal: rendering
    # ------------------------------------------------------------------

    def _handover(self, operating_day: str) -> Handover:
        handover = self.handovers.get(operating_day)
        if handover is None:
            raise NotFoundError(
                f"operating day {operating_day} has not been handed over"
            )
        return handover

    def render_handover(self, operating_day: str) -> Dict[str, Any]:
        handover = self._handover(operating_day)
        return {
            "operating_day": handover.operating_day,
            "publication": handover.publication,
            "handover_sequence": handover.created_sequence,
            "trips": [
                {
                    "trip_id": trip_id,
                    "carrier": terms["carrier"],
                    "base_fare_fen": terms["base_fare_fen"],
                    "completion_bonus_fen": terms["completion_bonus_fen"],
                }
                for trip_id, terms in sorted(handover.terms.items())
            ],
            "segments": [
                self._render_segment(segment, self._report_for(segment.key))
                for segment in handover.segments
            ],
        }

    def _render_roster(self, handover: Handover) -> Dict[str, Any]:
        return {
            "operating_day": handover.operating_day,
            "publication": handover.publication,
            "segments": [
                self._render_segment(segment, self._report_for(segment.key))
                for segment in handover.segments
            ],
        }

    def _render_segment(
        self, segment: HandoverSegment, report: SegmentReport
    ) -> Dict[str, Any]:
        return {
            "segment_key": segment.key,
            "order_id": segment.order_id,
            "trip_id": segment.trip_id,
            "slot_code": segment.slot_code,
            "boarding_stop": dict(segment.boarding_stop),
            "alighting_stop": dict(segment.alighting_stop),
            "leg_index": segment.leg_index,
            "leg_count": segment.leg_count,
            "carrier": segment.carrier,
            "base_fare_fen": segment.base_fare_fen,
            "completion_bonus_fen": segment.completion_bonus_fen,
            "report": {
                "version": report.version,
                "delivered": report.delivered,
                "history": list(report.history),
            },
        }

    @staticmethod
    def _segment_record(segment: HandoverSegment) -> Dict[str, Any]:
        return {
            "order_id": segment.order_id,
            "trip_id": segment.trip_id,
            "slot_code": segment.slot_code,
            "boarding": segment.boarding,
            "alighting": segment.alighting,
            "leg_index": segment.leg_index,
            "leg_count": segment.leg_count,
            "booking_sequence": segment.booking_sequence,
            "carrier": segment.carrier,
            "base_fare_fen": segment.base_fare_fen,
            "completion_bonus_fen": segment.completion_bonus_fen,
            "boarding_stop": segment.boarding_stop,
            "alighting_stop": segment.alighting_stop,
        }

    # ------------------------------------------------------------------
    # Internal: durability and replay
    # ------------------------------------------------------------------

    def _record(self, event: Dict[str, Any]) -> None:
        if self._journal is not None:
            self._journal.append(event)

    def _replay_handover(self, event: Dict[str, Any]) -> None:
        segments = [
            HandoverSegment(
                order_id=raw["order_id"],
                trip_id=raw["trip_id"],
                slot_code=raw["slot_code"],
                boarding=raw["boarding"],
                alighting=raw["alighting"],
                leg_index=raw["leg_index"],
                leg_count=raw["leg_count"],
                booking_sequence=raw["booking_sequence"],
                carrier=raw["carrier"],
                base_fare_fen=raw["base_fare_fen"],
                completion_bonus_fen=raw["completion_bonus_fen"],
                boarding_stop=dict(raw["boarding_stop"]),
                alighting_stop=dict(raw["alighting_stop"]),
            )
            for raw in event["segments"]
        ]
        self.handovers[event["operating_day"]] = Handover(
            operating_day=event["operating_day"],
            publication=event.get("publication"),
            terms={
                trip_id: {
                    "carrier": terms["carrier"],
                    "base_fare_fen": terms["base_fare_fen"],
                    "completion_bonus_fen": terms["completion_bonus_fen"],
                }
                for trip_id, terms in event["terms"].items()
            },
            segments=segments,
            created_sequence=event["sequence"],
        )

    def _replay(self) -> None:
        assert self._journal is not None
        for event in self._journal.read_events():
            kind = event["type"]
            if kind == "day_handed_over":
                self._sequence = max(self._sequence, event["sequence"])
                self._replay_handover(event)
            elif kind == "segment_reported":
                report = self._report_for(event["segment_key"])
                report.version = event["version"]
                report.delivered = event["delivered"]
                report.history.append(
                    {"version": event["version"], "delivered": event["delivered"]}
                )
                self.reports[event["segment_key"]] = report
            elif kind == "batch_closed":
                stored = StoredBatch(
                    operating_day=event["operating_day"],
                    batch_id=event["batch_id"],
                    sequence=event["sequence"],
                    body=event["body"],
                )
                self.batches[(stored.operating_day, stored.batch_id)] = stored
                self._sequence = max(self._sequence, event["sequence"])
            else:
                # Booking-domain events share this journal; ignore them here.
                continue
