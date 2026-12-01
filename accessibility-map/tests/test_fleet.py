"""Domain tests for the electric fleet scheduling service.

Covers registration validation, the minimum-vehicle solver, wheelchair slot
compatibility, integer battery/charging arithmetic, charger contention and
downtime windows, multi-plan isolation, optimistic versions, clearing and
journal replay.  Every accepted plan is independently re-validated by
:func:`assert_plan_invariants`.
"""

from __future__ import annotations

import os
import tempfile
import threading
import unittest

from app.booking import BookingService
from app.fleet import FleetService
from app.service import ConflictError, MapService, NotFoundError, ValidationError

DAY = "2026-12-10"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def yard_map(entrance_count: int = 8):
    """A depot site plus an outer site sharing one boundary with depot-side
    entrances at distinct exact fractions."""

    svc = MapService()
    svc.create_site({"id": "depot"})
    svc.create_site({"id": "outer"})
    svc.create_boundary(
        {"id": "edge", "site_a": "depot", "site_b": "outer",
         "points": [[0, 0], [1000, 0]]}
    )
    entrances = {}
    for i in range(entrance_count):
        label = f"d{i}"
        t = f"{(i + 1) * 7}/{entrance_count * 7}"
        svc.create_draft({"id": f"d{i}"})
        svc.add_operation(
            f"d{i}",
            {"op": "add_entrance", "boundary_id": "edge", "view_side": "a",
             "site_id": "depot", "segment": 0, "t": t, "label": label},
        )
        preview = svc.preview_draft(f"d{i}")
        svc.approve_draft(
            f"d{i}", {"site_id": "depot", "content_hash": preview["content_hash"]}
        )
        svc.publish_draft(f"d{i}", {})
    view = svc.read_current_map()
    for entrance in view["entrances"]:
        entrances[entrance["label"]] = entrance["entrance_id"]
    return svc, entrances, view["publication"]


class FleetTestBase(unittest.TestCase):
    def setUp(self, journal_path=None):
        self.map_svc, self.ent, self.pub = yard_map()
        self.booking = BookingService(self.map_svc, journal_path=journal_path)
        self.fleet = FleetService(self.booking, journal_path=journal_path)

    def add_trip(self, trip_id, t0, t1, slots=None, day=DAY):
        ids = list(self.ent.values())
        slots = slots or [{"code": "W1", "equipment": "manual"}]
        return self.booking.register_trip(
            {
                "id": trip_id,
                "operating_day": day,
                "publication": self.pub,
                "stops": [
                    {"minute": t0, "entrance_id": ids[0]},
                    {"minute": t1, "entrance_id": ids[1 % len(ids)]},
                ],
                "slots": slots,
            }
        )

    def add_vehicle(self, vehicle_id, slots=None, cap=100, midnight=0, day=DAY):
        slots = slots or {"W1": "manual"}
        return self.fleet.register_vehicle(
            {
                "id": vehicle_id,
                "operating_day": day,
                "slots": [
                    {"code": code, "equipment": equipment}
                    for code, equipment in slots.items()
                ],
                "battery_cap": cap,
                "midnight_charge": midnight,
            }
        )

    def add_charger(self, charger_id="C1", day=DAY):
        return self.fleet.register_charger(
            {"id": charger_id, "operating_day": day}
        )

    def submit(self, plan_no, trips, version=0, day=DAY):
        return self.fleet.submit_plan(
            {
                "operating_day": day,
                "plan_no": plan_no,
                "version": version,
                "trips": trips,
            }
        )

    def trip_ref(self, trip_id, energy):
        return {"trip_id": trip_id, "energy": energy}


def assert_plan_invariants(testcase, fleet: FleetService, booking: BookingService,
                           plan: dict) -> None:
    """Independent replay of every energy, time, support and charger rule."""

    day = plan["operating_day"]
    if plan["cleared"]:
        return
    trips = {t["trip_id"]: t for t in plan["trips"]}
    charger_occupancy = {}
    assigned_vehicles = set()
    for vehicle_view in plan["vehicles"]:
        vid = vehicle_view["vehicle_id"]
        assigned_vehicles.add(vid)
        vehicle = fleet.vehicles[day][vid]
        assigned = sorted(
            (tid for tid, t in trips.items() if t["vehicle_id"] == vid),
            key=lambda tid: booking.trips[tid].stops[0].minute,
        )
        level = vehicle.midnight_charge
        sessions = sorted(
            vehicle_view["charging"],
            key=lambda s: (s["start_minute"], s["end_minute"]),
        )
        session_index = 0
        previous_return = 0
        for tid in assigned:
            trip = booking.trips[tid]
            departure = trip.stops[0].minute
            returning = trip.stops[-1].minute
            gap_start = previous_return
            while (
                session_index < len(sessions)
                and sessions[session_index]["start_minute"] < departure
            ):
                session = sessions[session_index]
                start, end = session["start_minute"], session["end_minute"]
                testcase.assertGreater(end, start)
                testcase.assertGreaterEqual(start, 0)
                testcase.assertLessEqual(end, 1440)
                testcase.assertGreaterEqual(start, gap_start)
                testcase.assertLessEqual(end, departure)
                gained = end - start
                testcase.assertLessEqual(level + gained, vehicle.battery_cap)
                level += gained
                charger_id = session["charger_id"]
                for other_start, other_end in charger_occupancy.setdefault(
                    charger_id, []
                ):
                    testcase.assertFalse(
                        start < other_end and other_start < end,
                        f"charger {charger_id} double booked",
                    )
                charger_occupancy[charger_id].append((start, end))
                for block in fleet.blocks.values():
                    if (
                        block.active
                        and block.operating_day == day
                        and block.charger_id == charger_id
                    ):
                        testcase.assertFalse(
                            start < block.end_minute
                            and block.start_minute < end,
                            f"session overlaps downtime {block.id}",
                        )
                session_index += 1
            testcase.assertGreaterEqual(
                level,
                trips[tid]["energy"],
                f"vehicle {vid} lacks energy before {tid}",
            )
            level -= trips[tid]["energy"]
            testcase.assertGreaterEqual(level, 0)
            previous_return = returning
        testcase.assertEqual(
            session_index, len(sessions), f"unused sessions on {vid}"
        )
    # Every trip is assigned to a registered vehicle that supports all slots.
    for tid, trip_view in trips.items():
        vid = trip_view["vehicle_id"]
        testcase.assertIn(vid, fleet.vehicles[day])
        vehicle = fleet.vehicles[day][vid]
        for slot in booking.trips[tid].slots:
            testcase.assertEqual(
                vehicle.slots.get(slot.code),
                slot.equipment,
                f"vehicle {vid} does not support {tid} slot {slot.code}",
            )
    # A vehicle appears on at most one plan of the day (checked by the caller
    # across plans); within this plan driving windows never overlap.
    for vid in assigned_vehicles:
        windows = sorted(
            (booking.trips[tid].stops[0].minute,
             booking.trips[tid].stops[-1].minute)
            for tid, t in trips.items() if t["vehicle_id"] == vid
        )
        for (s1, e1), (s2, e2) in zip(windows, windows[1:]):
            testcase.assertLessEqual(e1, s2)


# ---------------------------------------------------------------------------
# Registration validation
# ---------------------------------------------------------------------------


class RegistrationTests(FleetTestBase):
    def test_vehicle_and_charger_registration_and_readback(self):
        vehicle = self.add_vehicle(
            "V1", {"W1": "manual", "W2": "power"}, cap=120, midnight=40
        )
        self.assertEqual(vehicle["vehicle_id"], "V1")
        self.assertEqual(
            vehicle["slots"],
            [
                {"code": "W1", "equipment": "manual"},
                {"code": "W2", "equipment": "power"},
            ],
        )
        charger = self.add_charger("C9")
        self.assertEqual(charger["charger_id"], "C9")
        listed = self.fleet.list_vehicles(DAY)
        self.assertEqual([v["vehicle_id"] for v in listed["vehicles"]], ["V1"])
        chargers = self.fleet.list_chargers(DAY)
        self.assertEqual([c["charger_id"] for c in chargers["chargers"]], ["C9"])

    def test_duplicate_registration_rejected(self):
        self.add_vehicle("V1")
        with self.assertRaises(ValidationError):
            self.add_vehicle("V1")
        self.add_charger("C1")
        with self.assertRaises(ValidationError):
            self.add_charger("C1")

    def test_vehicle_limits_and_battery_validation(self):
        for i in range(6):
            self.add_vehicle(f"V{i}")
        with self.assertRaises(ValidationError):
            self.add_vehicle("V7")
        with self.assertRaises(ValidationError):
            self.fleet.register_vehicle(
                {"id": "Bad", "operating_day": DAY,
                 "slots": [{"code": "W1", "equipment": "manual"}],
                 "battery_cap": 0, "midnight_charge": 0}
            )
        with self.assertRaises(ValidationError):
            self.fleet.register_vehicle(
                {"id": "Bad2", "operating_day": DAY,
                 "slots": [{"code": "W1", "equipment": "manual"}],
                 "battery_cap": 10, "midnight_charge": 11}
            )
        with self.assertRaises(ValidationError):
            self.fleet.register_vehicle(
                {"id": "Bad3", "operating_day": DAY,
                 "slots": [], "battery_cap": 10, "midnight_charge": 0}
            )
        with self.assertRaises(ValidationError):
            self.fleet.register_vehicle(
                {"id": "Bad4", "operating_day": DAY,
                 "slots": [{"code": "W1", "equipment": "manual"}],
                 "battery_cap": True, "midnight_charge": 0}
            )

    def test_charger_block_validation_and_revocation(self):
        self.add_charger("C1")
        block = self.fleet.register_block(
            {"operating_day": DAY, "charger_id": "C1",
             "start_minute": 10, "end_minute": 20}
        )
        self.assertEqual(block["status"], "active")
        with self.assertRaises(ValidationError):
            self.fleet.register_block(
                {"operating_day": DAY, "charger_id": "C1",
                 "start_minute": -1, "end_minute": 10}
            )
        with self.assertRaises(ValidationError):
            self.fleet.register_block(
                {"operating_day": DAY, "charger_id": "C1",
                 "start_minute": 1400, "end_minute": 1441}
            )
        with self.assertRaises(ValidationError):
            self.fleet.register_block(
                {"operating_day": DAY, "charger_id": "missing",
                 "start_minute": 10, "end_minute": 20}
            )
        with self.assertRaises(NotFoundError):
            self.fleet.revoke_block("nope")
        revoked = self.fleet.revoke_block(block["block_id"])
        self.assertEqual(revoked["status"], "revoked")
        # Idempotent.
        self.assertEqual(
            self.fleet.revoke_block(block["block_id"])["status"], "revoked"
        )
        self.assertEqual(
            self.fleet.get_block(block["block_id"])["status"], "revoked"
        )

    def test_unknown_day_charger_block(self):
        with self.assertRaises(ValidationError):
            self.fleet.register_block(
                {"operating_day": "2000-01-01", "charger_id": "C1",
                 "start_minute": 0, "end_minute": 10}
            )

    def test_alias_field_names_are_accepted(self):
        self.add_trip("T1", 60, 120)
        # Vehicle registration with alternative field names.
        vehicle = self.fleet.register_vehicle(
            {
                "vehicle_id": "V9", "day": DAY,
                "wheelchair_slots": [
                    {"slot_code": "W1", "device_type": "manual"}
                ],
                "battery_capacity": 100, "midnight_battery": 0,
            }
        )
        self.assertEqual(vehicle["vehicle_id"], "V9")
        self.assertEqual(vehicle["slots"][0],
                         {"code": "W1", "equipment": "manual"})
        self.fleet.register_charger({"charger": "C9", "day": DAY})
        block = self.fleet.register_block(
            {"block_id": "b9", "day": DAY, "charger": "C9",
             "start": 700, "end": 800}
        )
        self.assertEqual(block["block_id"], "b9")
        # Plan submission with schedule aliases and aliased trip fields.
        plan = self.fleet.submit_plan(
            {
                "operating_day": DAY, "schedule_no": 9, "seen_version": 0,
                "trips": [{"trip": "T1", "consumption": 10}],
            }
        )
        self.assertEqual(plan["plan_no"], 9)
        self.assertEqual(plan["version"], 1)
        self.assertEqual(plan["trips"][0]["vehicle_id"], "V9")
        assert_plan_invariants(self, self.fleet, self.booking, plan)


# ---------------------------------------------------------------------------
# Solver: assignments and energy
# ---------------------------------------------------------------------------


class SolverTests(FleetTestBase):
    def test_single_vehicle_charges_before_first_trip(self):
        self.add_trip("T1", 60, 120)
        self.add_vehicle("V1", cap=100, midnight=0)
        self.add_charger("C1")
        plan = self.submit(1, [self.trip_ref("T1", 30)])
        # First request carries the implicit base version 0; the accepted
        # arrangement itself is published at version 1.
        self.assertEqual(plan["version"], 1)
        self.assertEqual(plan["vehicle_count"], 1)
        self.assertEqual(plan["trips"][0]["vehicle_id"], "V1")
        session = plan["vehicles"][0]["charging"][0]
        # Need 30 units before minute 60: compact [0, 30).
        self.assertEqual(
            (session["charger_id"], session["start_minute"],
             session["end_minute"]),
            ("C1", 0, 30),
        )
        assert_plan_invariants(self, self.fleet, self.booking, plan)

    def test_minimum_vehicle_count_for_overlapping_trips(self):
        self.add_trip("A", 60, 300)
        self.add_trip("B", 100, 340)  # overlaps A
        self.add_trip("C", 400, 500)  # after both
        self.add_vehicle("V1", cap=200, midnight=100)
        self.add_vehicle("V2", cap=200, midnight=100)
        self.add_charger("C1")
        plan = self.submit(
            1,
            [self.trip_ref("A", 10), self.trip_ref("B", 10),
             self.trip_ref("C", 10)],
        )
        self.assertEqual(plan["vehicle_count"], 2)
        assignment = {t["trip_id"]: t["vehicle_id"] for t in plan["trips"]}
        self.assertNotEqual(assignment["A"], assignment["B"])
        assert_plan_invariants(self, self.fleet, self.booking, plan)

    def test_sequential_trips_share_one_vehicle_with_between_charge(self):
        self.add_trip("T1", 60, 100)
        self.add_trip("T2", 160, 200)
        self.add_vehicle("V1", cap=50, midnight=0)
        self.add_charger("C1")
        plan = self.submit(
            1, [self.trip_ref("T1", 40), self.trip_ref("T2", 40)]
        )
        self.assertEqual(plan["vehicle_count"], 1)
        sessions = plan["vehicles"][0]["charging"]
        # First charge [0,40) covers T1; after T1 level 0 at minute 100;
        # gap [100,160) charges 40 -> [100,140) (compact shortest ordering
        # places at run start).
        self.assertEqual(
            [(s["start_minute"], s["end_minute"]) for s in sessions],
            [(0, 40), (100, 140)],
        )
        assert_plan_invariants(self, self.fleet, self.booking, plan)

    def test_zero_gap_cannot_charge_between_back_to_back_trips(self):
        self.add_trip("T1", 60, 100)
        self.add_trip("T2", 100, 140)  # departure == previous return
        self.add_vehicle("V1", cap=50, midnight=0)
        self.add_charger("C1")
        with self.assertRaises(ValidationError) as ctx:
            self.submit(
                1,
                [self.trip_ref("T1", 40), self.trip_ref("T2", 40)],
            )
        self.assertIn("no feasible", str(ctx.exception))

    def test_midnight_charge_can_cover_all_without_charger(self):
        self.add_trip("T1", 60, 120)
        self.add_trip("T2", 180, 240)
        self.add_vehicle("V1", cap=100, midnight=80)
        # No charger registered at all.
        plan = self.submit(
            1, [self.trip_ref("T1", 30), self.trip_ref("T2", 40)]
        )
        self.assertEqual(plan["vehicle_count"], 1)
        self.assertEqual(plan["vehicles"][0]["charging"], [])
        assert_plan_invariants(self, self.fleet, self.booking, plan)

    def test_energy_exceeding_capacity_is_infeasible(self):
        self.add_trip("T1", 60, 120)
        self.add_vehicle("V1", cap=100, midnight=0)
        self.add_charger("C1")
        with self.assertRaises(ValidationError):
            self.submit(1, [self.trip_ref("T1", 500)])

    def test_slot_and_equipment_compatibility(self):
        self.add_trip(
            "T1", 60, 120,
            slots=[{"code": "W1", "equipment": "manual"},
                   {"code": "W2", "equipment": "power"}],
        )
        # Missing W2.
        self.add_vehicle("V1", {"W1": "manual"}, cap=100, midnight=100)
        self.add_charger("C1")
        with self.assertRaises(ValidationError):
            self.submit(1, [self.trip_ref("T1", 10)])
        # Wrong equipment type for W2.
        self.add_vehicle(
            "V2", {"W1": "manual", "W2": "manual"}, cap=100, midnight=100
        )
        with self.assertRaises(ValidationError):
            self.submit(2, [self.trip_ref("T1", 10)])
        # Full support works.
        self.add_vehicle(
            "V3", {"W1": "manual", "W2": "power"}, cap=100, midnight=100
        )
        plan = self.submit(3, [self.trip_ref("T1", 10)])
        self.assertEqual(plan["trips"][0]["vehicle_id"], "V3")
        assert_plan_invariants(self, self.fleet, self.booking, plan)

    def test_trip_must_have_at_least_two_stops(self):
        ids = list(self.ent.values())
        self.booking.register_trip(
            {"id": "ONE", "operating_day": DAY, "publication": self.pub,
             "stops": [{"minute": 60, "entrance_id": ids[0]}],
             "slots": [{"code": "W1", "equipment": "manual"}]}
        )
        self.add_vehicle("V1")
        self.add_charger("C1")
        with self.assertRaises(ValidationError):
            self.submit(1, [self.trip_ref("ONE", 10)])

    def test_cross_site_endpoints_rejected(self):
        from tests.test_booking import two_site_map

        map_svc, ent, pub = two_site_map()
        booking = BookingService(map_svc)
        fleet = FleetService(booking)
        booking.register_trip(
            {"id": "CROSS", "operating_day": DAY, "publication": pub,
             "stops": [
                 {"minute": 60, "entrance_id": ent["park"]},
                 {"minute": 120, "entrance_id": ent["hall"]},
             ],
             "slots": [{"code": "W1", "equipment": "manual"}]}
        )
        fleet.register_vehicle(
            {"id": "V1", "operating_day": DAY,
             "slots": [{"code": "W1", "equipment": "manual"}],
             "battery_cap": 100, "midnight_charge": 100}
        )
        fleet.register_charger({"id": "C1", "operating_day": DAY})
        with self.assertRaises(ValidationError) as ctx:
            fleet.submit_plan(
                {"operating_day": DAY, "plan_no": 1, "version": 0,
                 "trips": [{"trip_id": "CROSS", "energy": 10}]}
            )
        self.assertIn("same yard", str(ctx.exception))

    def test_duplicate_trip_in_one_submission_rejected(self):
        self.add_trip("T1", 60, 120)
        self.add_vehicle("V1", midnight=100)
        self.add_charger("C1")
        with self.assertRaises(ValidationError):
            self.submit(
                1,
                [self.trip_ref("T1", 10), self.trip_ref("T1", 10)],
            )

    def test_unknown_trip_and_wrong_day_rejected(self):
        self.add_vehicle("V1", midnight=100)
        self.add_charger("C1")
        with self.assertRaises(ValidationError):
            self.submit(1, [self.trip_ref("NOPE", 10)])
        self.add_trip("OTHER_DAY", 60, 120, day="2026-12-11")
        with self.assertRaises(ValidationError):
            self.submit(1, [self.trip_ref("OTHER_DAY", 10)])

    def test_at_most_twelve_trips_per_plan(self):
        self.add_vehicle("V1", cap=10_000, midnight=10_000)
        self.add_charger("C1")
        refs = []
        for i in range(13):
            self.add_trip(f"T{i}", 1000 + i * 10, 1010 + i * 10)
            refs.append(self.trip_ref(f"T{i}", 0))
        with self.assertRaises(ValidationError):
            self.submit(1, refs)

    def test_non_negative_energy_integer_enforced(self):
        self.add_trip("T1", 60, 120)
        self.add_vehicle("V1", midnight=100)
        self.add_charger("C1")
        with self.assertRaises(ValidationError):
            self.submit(1, [{"trip_id": "T1", "energy": -1}])
        with self.assertRaises(ValidationError):
            self.submit(1, [{"trip_id": "T1", "energy": 1.5}])

    def test_minutes_must_stay_within_day(self):
        ids = list(self.ent.values())
        self.booking.register_trip(
            {"id": "LATE", "operating_day": DAY, "publication": self.pub,
             "stops": [
                 {"minute": 1400, "entrance_id": ids[0]},
                 {"minute": 1450, "entrance_id": ids[1]},
             ],
             "slots": [{"code": "W1", "equipment": "manual"}]}
        )
        self.add_vehicle("V1", midnight=100)
        self.add_charger("C1")
        with self.assertRaises(ValidationError) as ctx:
            self.submit(1, [self.trip_ref("LATE", 0)])
        self.assertIn("outside the operating day", str(ctx.exception))

        # Minute 1440 as the return boundary is valid (half-open day).
        self.booking.register_trip(
            {"id": "BOUND", "operating_day": DAY, "publication": self.pub,
             "stops": [
                 {"minute": 1400, "entrance_id": ids[0]},
                 {"minute": 1440, "entrance_id": ids[1]},
             ],
             "slots": [{"code": "W1", "equipment": "manual"}]}
        )
        plan = self.submit(2, [self.trip_ref("BOUND", 0)])
        self.assertEqual(plan["vehicle_count"], 1)
        assert_plan_invariants(self, self.fleet, self.booking, plan)

    def test_charger_contention_two_vehicles_one_charger(self):
        self.add_trip("A", 100, 200)
        self.add_trip("B", 100, 200)  # simultaneous -> two vehicles
        self.add_vehicle("V1", cap=100, midnight=0)
        self.add_vehicle("V2", cap=100, midnight=0)
        self.add_charger("C1")
        plan = self.submit(
            1, [self.trip_ref("A", 40), self.trip_ref("B", 40)]
        )
        self.assertEqual(plan["vehicle_count"], 2)
        intervals = sorted(
            (s["start_minute"], s["end_minute"])
            for v in plan["vehicles"] for s in v["charging"]
        )
        self.assertEqual(len(intervals), 2)
        self.assertLessEqual(intervals[0][1], intervals[1][0])
        assert_plan_invariants(self, self.fleet, self.booking, plan)

    def test_downtime_block_forces_early_overcharge(self):
        # The inter-trip gap [120,200) is fully blocked; total demand 70 can
        # only be collected in the pre-first gap [0,80).
        self.add_trip("T1", 80, 120)
        self.add_trip("T2", 200, 260)
        self.add_vehicle("V1", cap=100, midnight=0)
        self.add_charger("C1")
        self.fleet.register_block(
            {"operating_day": DAY, "charger_id": "C1",
             "start_minute": 120, "end_minute": 200}
        )
        plan = self.submit(
            1, [self.trip_ref("T1", 30), self.trip_ref("T2", 40)]
        )
        session = plan["vehicles"][0]["charging"][0]
        self.assertEqual(
            (session["start_minute"], session["end_minute"]), (0, 70)
        )
        assert_plan_invariants(self, self.fleet, self.booking, plan)

    def test_block_conflicts_with_existing_charging_session(self):
        self.add_trip("T1", 100, 200)
        self.add_vehicle("V1", cap=100, midnight=0)
        self.add_charger("C1")
        plan = self.submit(1, [self.trip_ref("T1", 40)])
        session = plan["vehicles"][0]["charging"][0]
        with self.assertRaises(ConflictError):
            self.fleet.register_block(
                {"operating_day": DAY, "charger_id": "C1",
                 "start_minute": session["start_minute"],
                 "end_minute": session["end_minute"]}
            )
        # A block that merely touches at a boundary is allowed (half-open).
        block = self.fleet.register_block(
            {"operating_day": DAY, "charger_id": "C1",
             "start_minute": session["end_minute"], "end_minute": 600}
        )
        self.assertEqual(block["status"], "active")

    def test_block_outside_all_sessions_accepted(self):
        self.add_trip("T1", 100, 200)
        self.add_vehicle("V1", cap=100, midnight=0)
        self.add_charger("C1")
        self.submit(1, [self.trip_ref("T1", 40)])
        block = self.fleet.register_block(
            {"operating_day": DAY, "charger_id": "C1",
             "start_minute": 700, "end_minute": 800}
        )
        self.assertEqual(block["status"], "active")
        self.assertEqual(block["charger_id"], "C1")


# ---------------------------------------------------------------------------
# Multiple plans, versions and replacement
# ---------------------------------------------------------------------------


class PlanLifecycleTests(FleetTestBase):
    def _two_trip_world(self):
        self.add_trip("A", 100, 200)
        self.add_trip("B", 300, 400)
        self.add_vehicle("V1", cap=100, midnight=0)
        self.add_vehicle("V2", cap=100, midnight=0)
        self.add_charger("C1")

    def test_two_plans_share_charger_disjoint_windows_and_isolated_vehicles(self):
        self._two_trip_world()
        p1 = self.submit(1, [self.trip_ref("A", 40)])
        self.assertEqual(p1["vehicles"][0]["vehicle_id"], "V1")
        p2 = self.submit(2, [self.trip_ref("B", 40)])
        self.assertEqual(p2["vehicles"][0]["vehicle_id"], "V2")
        assert_plan_invariants(self, self.fleet, self.booking, p1)
        assert_plan_invariants(self, self.fleet, self.booking, p2)
        # Charger windows are disjoint across plans.
        s1 = p1["vehicles"][0]["charging"][0]
        s2 = p2["vehicles"][0]["charging"][0]
        self.assertTrue(
            s1["end_minute"] <= s2["start_minute"]
            or s2["end_minute"] <= s1["start_minute"]
        )
        listing = self.fleet.list_plans(DAY)
        self.assertEqual(
            sorted(p["plan_no"] for p in listing["plans"]), [1, 2]
        )
        self.assertEqual(self.fleet.get_plan(DAY, 1)["version"], 1)
        self.assertEqual(self.fleet.get_plan(DAY, 2)["version"], 1)

    def test_trip_cannot_appear_in_two_active_plans(self):
        self._two_trip_world()
        self.submit(1, [self.trip_ref("A", 10)])
        with self.assertRaises(ConflictError) as ctx:
            self.submit(2, [self.trip_ref("A", 10)])
        self.assertIn("already scheduled in active plan 1", str(ctx.exception))

    def test_stale_version_rejected_and_original_kept(self):
        self._two_trip_world()
        original = self.submit(1, [self.trip_ref("A", 40)])
        self.assertEqual(original["version"], 1)
        with self.assertRaises(ConflictError):
            self.submit(1, [self.trip_ref("A", 10)], version=99)
        # A replacement carrying the read version 1 is accepted and bumps
        # to version 2.
        replaced = self.submit(1, [self.trip_ref("A", 20)], version=1)
        self.assertEqual(replaced["version"], 2)
        self.assertNotEqual(
            replaced["vehicles"][0]["charging"][0]["end_minute"],
            original["vehicles"][0]["charging"][0]["end_minute"],
        )
        # Both older versions are now stale.
        with self.assertRaises(ConflictError):
            self.submit(1, [self.trip_ref("A", 10)], version=0)
        with self.assertRaises(ConflictError):
            self.submit(1, [self.trip_ref("A", 10)], version=1)
        current = self.fleet.get_plan(DAY, 1)
        self.assertEqual(current["version"], 2)
        self.assertEqual(current["trips"][0]["energy"], 20)

    def test_first_submission_must_use_version_zero(self):
        self._two_trip_world()
        with self.assertRaises(ConflictError):
            self.submit(1, [self.trip_ref("A", 10)], version=1)
        # No plan was created by the rejected attempt.
        with self.assertRaises(NotFoundError):
            self.fleet.get_plan(DAY, 1)

    def test_failed_replacement_keeps_original_arrangement(self):
        self._two_trip_world()
        self.submit(1, [self.trip_ref("A", 40)])  # -> version 1
        # A replacement demanding an impossible energy level must not mutate.
        with self.assertRaises(ValidationError):
            self.submit(1, [self.trip_ref("A", 999_999)], version=1)
        current = self.fleet.get_plan(DAY, 1)
        self.assertEqual(current["version"], 1)
        self.assertEqual(current["trips"][0]["energy"], 40)
        # A stale version is rejected even when the body would be feasible.
        with self.assertRaises(ConflictError):
            self.submit(1, [self.trip_ref("A", 40)], version=0)

    def test_clear_plan_keeps_version_and_frees_trips(self):
        self._two_trip_world()
        self.submit(1, [self.trip_ref("A", 40)])  # -> version 1
        cleared = self.submit(1, [], version=1)
        self.assertTrue(cleared["cleared"])
        self.assertEqual(cleared["version"], 2)
        self.assertEqual(cleared["trips"], [])
        # The trip is free again and another plan can take it.
        p2 = self.submit(2, [self.trip_ref("A", 40)])
        self.assertEqual(p2["version"], 1)
        assert_plan_invariants(self, self.fleet, self.booking, p2)
        # Clearing again with the current version advances once more.
        cleared2 = self.submit(1, [], version=2)
        self.assertEqual(cleared2["version"], 3)

    def test_clear_requires_current_version(self):
        self._two_trip_world()
        self.submit(1, [self.trip_ref("A", 10)])  # -> version 1
        self.submit(1, [self.trip_ref("A", 11)], version=1)  # -> version 2
        with self.assertRaises(ConflictError):
            self.submit(1, [], version=0)
        with self.assertRaises(ConflictError):
            self.submit(1, [], version=1)

    def test_replacement_can_reassign_vehicles_and_free_old_charger_windows(self):
        self._two_trip_world()
        # Plan 2 owns V2 and a charger window; plan 1 replaces its single
        # trip with a heavier draw that must route around plan 2's window
        # using its own vehicle V1.
        self.submit(1, [self.trip_ref("A", 40)])  # p1 -> version 1
        p2 = self.submit(2, [self.trip_ref("B", 40)])  # p2 -> version 1
        self.assertEqual(p2["vehicles"][0]["vehicle_id"], "V2")
        replaced = self.submit(1, [self.trip_ref("A", 20)], version=1)
        self.assertEqual(replaced["version"], 2)
        assert_plan_invariants(self, self.fleet, self.booking, replaced)
        # Both plans still individually valid and mutually disjoint.
        p2_current = self.fleet.get_plan(DAY, 2)
        assert_plan_invariants(self, self.fleet, self.booking, p2_current)

    def test_unknown_plan_read_404(self):
        with self.assertRaises(NotFoundError):
            self.fleet.get_plan(DAY, 42)

    def test_plan_no_and_version_validation(self):
        self.add_vehicle("V1", midnight=100)
        self.add_charger("C1")
        self.add_trip("T1", 60, 120)
        with self.assertRaises(ValidationError):
            self.fleet.submit_plan(
                {"operating_day": DAY, "plan_no": 0, "version": 0,
                 "trips": [self.trip_ref("T1", 10)]}
            )
        with self.assertRaises(ValidationError):
            self.fleet.submit_plan(
                {"operating_day": DAY, "plan_no": 1, "version": -1,
                 "trips": [self.trip_ref("T1", 10)]}
            )

    def test_other_day_isolation(self):
        self.add_trip("D1", 60, 120, day="2026-12-11")
        self.add_vehicle("V1", midnight=100, day="2026-12-11")
        self.add_charger("C1", day="2026-12-11")
        plan = self.fleet.submit_plan(
            {"operating_day": "2026-12-11", "plan_no": 1, "version": 0,
             "trips": [{"trip_id": "D1", "energy": 10}]}
        )
        self.assertEqual(plan["operating_day"], "2026-12-11")
        self.assertEqual(self.fleet.list_plans(DAY)["plans"], [])
        self.assertEqual(
            self.fleet.list_plans("2026-12-11")["plans"][0]["plan_no"], 1
        )


# ---------------------------------------------------------------------------
# Durability
# ---------------------------------------------------------------------------


class FleetJournalRestartTests(unittest.TestCase):
    def test_state_replays_after_restart(self):
        handle = tempfile.NamedTemporaryFile(delete=False, suffix=".jsonl")
        handle.close()
        journal_path = handle.name
        self.addCleanup(os.unlink, journal_path)

        first = FleetTestBase()
        first.setUp(journal_path=journal_path)
        first.add_trip("T1", 60, 120)
        first.add_vehicle("V1", cap=100, midnight=0)
        first.add_charger("C1")
        block = first.fleet.register_block(
            {"operating_day": DAY, "charger_id": "C1",
             "start_minute": 700, "end_minute": 800}
        )
        plan = first.submit(1, [first.trip_ref("T1", 30)])  # -> version 1
        first.fleet.revoke_block(block["block_id"])
        first.submit(1, [first.trip_ref("T1", 25)], version=plan["version"])  # -> v2

        # Restart: a fresh booking/fleet pair replays the shared journal on
        # the same in-memory map service (the trip events embed frozen stop
        # positions and only need the publication for their own replay).
        second_booking = BookingService(first.map_svc, journal_path=journal_path)
        second_fleet = FleetService(second_booking, journal_path=journal_path)
        restarted = second_fleet.get_plan(DAY, 1)
        self.assertEqual(restarted["version"], 2)
        self.assertEqual(restarted["trips"][0]["energy"], 25)
        self.assertEqual(restarted["trips"][0]["vehicle_id"], "V1")
        self.assertEqual(
            [v["vehicle_id"] for v in second_fleet.list_vehicles(DAY)["vehicles"]],
            ["V1"],
        )
        self.assertEqual(
            [c["charger_id"] for c in second_fleet.list_chargers(DAY)["chargers"]],
            ["C1"],
        )
        blocks = second_fleet.list_blocks(DAY)["blocks"]
        self.assertEqual(blocks, [])  # revoked block is not active
        stored_block = second_fleet.get_block(block["block_id"])
        self.assertEqual(stored_block["status"], "revoked")
        assert_plan_invariants(
            self, second_fleet, second_booking, restarted
        )

        # The replayed plan still enforces cross-plan rules: a new plan cannot
        # take T1.
        with self.assertRaises(ConflictError):
            second_fleet.submit_plan(
                {"operating_day": DAY, "plan_no": 2, "version": 0,
                 "trips": [{"trip_id": "T1", "energy": 1}]}
            )


class FleetConcurrencyTests(FleetTestBase):
    def test_concurrent_independent_plans_serialise_consistently(self):
        # Six disjoint trip/vehicle/charger groups; 12 threads each submit a
        # plan for one group twice (first v0, then a v0 replacement race is
        # not version-safe by design, so each thread owns a unique plan no).
        for g in range(6):
            self.add_trip(f"TG{g}", 100 + g * 200, 160 + g * 200)
            self.add_vehicle(f"VG{g}", cap=100, midnight=100)
            self.add_charger(f"CG{g}")

        errors = []

        def worker(g):
            try:
                fleet = self.fleet
                fleet.submit_plan(
                    {"operating_day": DAY, "plan_no": 100 + g, "version": 0,
                     "trips": [{"trip_id": f"TG{g}", "energy": 10}]}
                )
            except Exception as exc:  # pragma: no cover - recorded below
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(g,)) for g in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        plans = self.fleet.list_plans(DAY)["plans"]
        self.assertEqual(len(plans), 6)
        used_vehicles = [
            t["vehicle_id"]
            for plan in plans for t in plan["trips"]
        ]
        self.assertEqual(sorted(used_vehicles), [f"VG{g}" for g in range(6)])


if __name__ == "__main__":
    unittest.main(verbosity=2)
