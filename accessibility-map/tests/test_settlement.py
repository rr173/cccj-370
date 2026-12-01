"""Domain tests for operations handover, driver confirmation and finance close."""

from __future__ import annotations

import os
import tempfile
import threading
import unittest

from app.booking import BookingService, Slot
from app.service import ConflictError, MapService, NotFoundError, ValidationError
from app.settlement import SettlementService
from tests.test_booking import DAY, three_site_map, two_site_map


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


class SettlementTestBase(unittest.TestCase):
    """Two-site map, one direct trip T1 and a transfer pair T1 -> T2."""

    def setUp(self):
        self.map_svc, self.ent, self.pub = two_site_map()
        self.booking = BookingService(self.map_svc)
        self.settlement = SettlementService(self.booking)
        self.register_trip()

    def register_trip(self, trip_id="T1", day=DAY, slots=None, stops=None):
        slots = slots or [{"code": "W1", "equipment": "manual"},
                          {"code": "W2", "equipment": "manual"}]
        stops = stops or [
            {"minute": 60, "entrance_id": self.ent["park"]},
            {"minute": 120, "entrance_id": self.ent["hall"]},
        ]
        return self.booking.register_trip(
            {
                "id": trip_id,
                "operating_day": day,
                "publication": self.pub,
                "stops": stops,
                "slots": slots,
            }
        )

    def order(self, order_id, candidates=None, day=DAY, equipment="manual",
              origin=None, destination=None):
        candidates = candidates or [
            {"segments": [{"trip_id": "T1", "boarding": 0, "alighting": 1}]}
        ]
        return self.booking.place_order(
            {
                "order_id": order_id,
                "operating_day": day,
                "origin_site": origin or "park",
                "destination_site": destination or "hall",
                "equipment": equipment,
                "candidates": candidates,
            }
        )

    def terms(self, **overrides):
        base = {
            "carrier": "carrier-A",
            "base_fare_fen": 1000,
            "completion_bonus_fen": 500,
        }
        base.update(overrides)
        return base

    def hand_over(self, terms_by_trip=None, day=DAY):
        terms_by_trip = terms_by_trip or {"T1": self.terms()}
        return self.settlement.handover(
            {"operating_day": day, "trips": terms_by_trip}
        )

    def seg(self, order_id, trip_id="T1", boarding=0, alighting=1):
        return {"order_id": order_id, "trip_id": trip_id,
                "boarding": boarding, "alighting": alighting}

    def report(self, order_id, delivered=True, trip_id="T1", boarding=0,
               alighting=1, seen_version=None, day=DAY):
        payload = self.seg(order_id, trip_id, boarding, alighting)
        payload["delivered"] = delivered
        if seen_version is None:
            current = self.settlement.get_segment_report(day, payload)
            seen_version = current["report"]["version"]
        payload["seen_version"] = seen_version
        return self.settlement.report_segment(day, payload)

    def close(self, batch_id, day=DAY):
        return self.settlement.close_batch_for(day, batch_id)


class HandoverTests(SettlementTestBase):
    def test_handover_freezes_roster_and_terms(self):
        self.order("o1")
        handover = self.hand_over()
        self.assertEqual(handover["operating_day"], DAY)
        self.assertEqual(len(handover["segments"]), 1)
        segment = handover["segments"][0]
        self.assertEqual(segment["order_id"], "o1")
        self.assertEqual(segment["trip_id"], "T1")
        self.assertEqual(segment["slot_code"], "W1")
        self.assertEqual(segment["boarding_stop"]["sequence"], 0)
        self.assertEqual(segment["alighting_stop"]["sequence"], 1)
        self.assertEqual(segment["carrier"], "carrier-A")
        self.assertEqual(segment["report"]["version"], 0)
        self.assertIsNone(segment["report"]["delivered"])
        self.assertEqual(handover["trips"][0]["base_fare_fen"], 1000)

    def test_second_handover_for_the_day_conflicts(self):
        self.order("o1")
        self.hand_over()
        with self.assertRaises(ConflictError):
            self.hand_over()

    def test_unknown_day_is_not_found(self):
        with self.assertRaises(NotFoundError):
            self.settlement.get_roster("2026-01-01")

    def test_terms_must_cover_every_trip_and_only_real_trips(self):
        with self.assertRaises(ValidationError):
            self.hand_over({"T1": self.terms(), "ghost": self.terms()})
        self.register_trip("T2", stops=[
            {"minute": 70, "entrance_id": self.ent["park"]},
            {"minute": 130, "entrance_id": self.ent["hall"]},
        ])
        with self.assertRaises(ValidationError):
            self.hand_over({"T1": self.terms()})

    def test_amounts_must_be_non_negative_integers(self):
        with self.assertRaises(ValidationError):
            self.hand_over({"T1": self.terms(base_fare_fen=-1)})
        with self.assertRaises(ValidationError):
            self.hand_over({"T1": self.terms(base_fare_fen="10")})
        with self.assertRaises(ValidationError):
            self.hand_over({"T1": self.terms(completion_bonus_fen=True)})

    def test_handover_roster_is_frozen_against_later_booking_changes(self):
        self.order("keep")
        self.order("move")
        handover = self.hand_over()
        keys_before = [s["segment_key"] for s in handover["segments"]]
        # After handover: cancel one order and let another book in.
        self.booking.cancel_order("move")
        self.order("late", origin="park", destination="hall")
        roster = self.settlement.get_roster(DAY)
        self.assertEqual([s["segment_key"] for s in roster["segments"]], keys_before)
        self.assertEqual(
            {s["order_id"] for s in roster["segments"]}, {"keep", "move"}
        )

    def test_waitlisted_orders_are_not_part_of_the_roster(self):
        # Only one manual slot on the trip; the second order is waitlisted.
        self.register_trip(
            trip_id="T1b",
            slots=[{"code": "W1", "equipment": "manual"}],
        )
        self.order("first", candidates=[
            {"segments": [{"trip_id": "T1b", "boarding": 0, "alighting": 1}]}
        ])
        self.order("blocked", candidates=[
            {"segments": [{"trip_id": "T1b", "boarding": 0, "alighting": 1}]}
        ])
        handover = self.hand_over({"T1": self.terms(), "T1b": self.terms()})
        self.assertEqual([s["order_id"] for s in handover["segments"]], ["first"])

    def test_other_days_orders_and_trips_stay_out_of_the_roster(self):
        self.register_trip("T9", day="2026-12-11")
        self.order("o1")
        self.order("o9", day="2026-12-11", candidates=[
            {"segments": [{"trip_id": "T9", "boarding": 0, "alighting": 1}]}
        ])
        handover = self.hand_over({"T1": self.terms()})
        self.assertEqual([s["order_id"] for s in handover["segments"]], ["o1"])


class ReportTests(SettlementTestBase):
    def setUp(self):
        super().setUp()
        self.order("o1")
        self.hand_over()

    def test_roster_reads_report_version_zero(self):
        roster = self.settlement.get_roster(DAY)
        self.assertEqual(roster["segments"][0]["report"]["version"], 0)
        self.assertIsNone(roster["segments"][0]["report"]["delivered"])

    def test_report_and_correct_advances_version(self):
        first = self.report("o1", delivered=True, seen_version=0)
        self.assertEqual(first["report"]["version"], 1)
        self.assertTrue(first["report"]["delivered"])
        corrected = self.report("o1", delivered=False, seen_version=1)
        self.assertEqual(corrected["report"]["version"], 2)
        self.assertFalse(corrected["report"]["delivered"])
        self.assertEqual(len(corrected["report"]["history"]), 2)

    def test_stale_version_is_a_conflict_and_reread_works(self):
        self.report("o1", delivered=True, seen_version=0)
        with self.assertRaises(ConflictError):
            self.report("o1", delivered=False, seen_version=0)
        current = self.settlement.get_segment_report(DAY, self.seg("o1"))
        self.assertEqual(current["report"]["version"], 1)
        # Retrying with the freshly read version succeeds.
        self.report("o1", delivered=False, seen_version=1)

    def test_concurrent_reports_on_the_same_version_accept_only_one(self):
        results = []
        errors = []

        def submit(index):
            try:
                results.append(
                    self.settlement.report_segment(
                        DAY,
                        {**self.seg("o1"), "delivered": bool(index % 2),
                         "seen_version": 0},
                    )
                )
            except ConflictError as exc:
                errors.append(exc)

        threads = [threading.Thread(target=submit, args=(i,)) for i in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(results), 1)
        self.assertEqual(len(errors), 11)
        self.assertEqual(
            self.settlement.get_segment_report(DAY, self.seg("o1"))["report"]["version"],
            1,
        )

    def test_segment_outside_the_roster_cannot_be_reported(self):
        with self.assertRaises(ValidationError):
            self.report("ghost", seen_version=0)
        # A real order but a wrong trip/stop pair is also outside the roster.
        with self.assertRaises(ValidationError):
            self.report("o1", trip_id="T-other", seen_version=0)

    def test_unknown_day_report_is_not_found(self):
        with self.assertRaises(NotFoundError):
            self.report("o1", day="2026-01-01", seen_version=0)


class TransferSettlementTests(unittest.TestCase):
    """Two-leg journey across two carriers, sharing one plaza entrance."""

    def setUp(self):
        self.map_svc, self.ent, self.pub = three_site_map()
        self.booking = BookingService(self.map_svc)
        self.settlement = SettlementService(self.booking)
        self.booking.register_trip(
            {
                "id": "T1", "operating_day": DAY, "publication": self.pub,
                "stops": [
                    {"minute": 60, "entrance_id": self.ent["park"]},
                    {"minute": 90, "entrance_id": self.ent["plaza"]},
                ],
                "slots": [{"code": "A", "equipment": "manual"}],
            }
        )
        self.booking.register_trip(
            {
                "id": "T2", "operating_day": DAY, "publication": self.pub,
                "stops": [
                    {"minute": 100, "entrance_id": self.ent["plaza"]},
                    {"minute": 140, "entrance_id": self.ent["hall"]},
                ],
                "slots": [{"code": "B", "equipment": "manual"}],
            }
        )
        self.booking.place_order(
            {
                "order_id": "hop",
                "operating_day": DAY,
                "origin_site": "park",
                "destination_site": "hall",
                "equipment": "manual",
                "candidates": [{"segments": [
                    {"trip_id": "T1", "boarding": 0, "alighting": 1},
                    {"trip_id": "T2", "boarding": 0, "alighting": 1},
                ]}],
            }
        )
        self.settlement.handover(
            {
                "operating_day": DAY,
                "trips": {
                    "T1": {"carrier": "alpha", "base_fare_fen": 700,
                           "completion_bonus_fen": 300},
                    "T2": {"carrier": "beta", "base_fare_fen": 900,
                           "completion_bonus_fen": 400},
                },
            }
        )

    def _report(self, trip_id, delivered, boarding=0, alighting=1):
        payload = {"order_id": "hop", "trip_id": trip_id,
                   "boarding": boarding, "alighting": alighting,
                   "delivered": delivered}
        current = self.settlement.get_segment_report(DAY, payload)
        payload["seen_version"] = current["report"]["version"]
        return self.settlement.report_segment(DAY, payload)

    def _close(self, batch_id):
        return self.settlement.close_batch_for(DAY, batch_id)

    def test_both_legs_delivered_pay_two_bases_and_one_bonus_to_final_carrier(self):
        self._report("T1", True)
        self._report("T2", True)
        bill = self._close("B1")
        self.assertEqual(len(bill["items"]), 3)
        base_items = [i for i in bill["items"] if i["kind"] == "base_fare"]
        bonus = [i for i in bill["items"] if i["kind"] == "completion_bonus"]
        self.assertEqual({i["trip_id"] for i in base_items}, {"T1", "T2"})
        self.assertEqual(
            sorted(i["amount_fen"] for i in base_items), [700, 900]
        )
        self.assertEqual(len(bonus), 1)
        self.assertEqual(bonus[0]["carrier"], "beta")
        self.assertEqual(bonus[0]["amount_fen"], 400)
        self.assertEqual(bill["total_fen"], 2000)
        self.assertEqual(
            {s["carrier"]: s["amount_fen"] for s in bill["subtotals"]},
            {"alpha": 700, "beta": 1300},
        )

    def test_partial_delivery_pays_no_bonus(self):
        self._report("T1", True)
        self._report("T2", False)
        bill = self._close("B1")
        self.assertEqual([i["kind"] for i in bill["items"]], ["base_fare"])
        self.assertEqual(bill["items"][0]["carrier"], "alpha")
        self.assertEqual(bill["total_fen"], 700)

    def test_unreported_segments_pay_nothing(self):
        bill = self._close("B1")
        self.assertEqual(bill["items"], [])
        self.assertEqual(bill["total_fen"], 0)
        self.assertTrue(bill["empty"])

    def test_bonus_waits_until_both_legs_are_delivered(self):
        self._report("T2", True)
        first_bill = self._close("B1")
        self.assertEqual([i["kind"] for i in first_bill["items"]], ["base_fare"])
        self.assertEqual(first_bill["items"][0]["carrier"], "beta")
        self._report("T1", True)
        second_bill = self._close("B2")
        kinds = [i["kind"] for i in second_bill["items"]]
        self.assertEqual(kinds, ["base_fare", "completion_bonus"])
        self.assertEqual(
            {i["order_id"] for i in second_bill["items"]}, {"hop"}
        )
        self.assertEqual(second_bill["total_fen"], 1100)  # T1 base 700 + T2 final-leg bonus 400

    def test_report_versions_are_recorded_in_the_bill(self):
        self._report("T1", True)
        self._report("T2", True)
        bill = self._close("B1")
        bonus = [i for i in bill["items"] if i["kind"] == "completion_bonus"][0]
        self.assertEqual(
            [v["version"] for v in bonus["report_versions"]], [1, 1]
        )
        self.assertEqual(
            {v["segment_key"] for v in bonus["report_versions"]},
            {"hop|T1|0|1", "hop|T2|0|1"},
        )

    def test_correction_after_close_creates_a_negative_difference(self):
        self._report("T1", True)
        self._report("T2", True)
        self._close("B1")  # pays 700 + 900 + 400
        # The other carrier's driver corrects leg T2 to not delivered.
        self._report("T2", False)
        bill = self._close("B2")
        # T2 base (-900) and the completion bonus paid to beta (-400).
        kinds = sorted(i["kind"] for i in bill["items"])
        self.assertEqual(kinds, ["base_fare", "completion_bonus"])
        self.assertTrue(all(i["amount_fen"] < 0 for i in bill["items"]))
        self.assertEqual(bill["total_fen"], -1300)
        self.assertEqual(
            {s["carrier"]: s["amount_fen"] for s in bill["subtotals"]},
            {"beta": -1300},
        )

    def test_correction_that_changes_the_bonus_carrier(self):
        # Only the last leg delivered at first => no bonus.
        self._report("T2", True)
        self._close("B1")
        self._report("T1", True)
        bill = self._close("B2")
        # Base for T1 lands on alpha, and the bonus on beta (final leg).
        self.assertEqual(
            {i["kind"]: i["carrier"] for i in bill["items"]},
            {"base_fare": "alpha", "completion_bonus": "beta"},
        )
        self.assertEqual(bill["total_fen"], 1100)  # T1 base 700 + final-leg bonus 400

    def test_repeated_close_returns_the_original_bill(self):
        self._report("T1", True)
        self._report("T2", True)
        first = self._close("B1")
        again = self._close("B1")
        self.assertEqual(first, again)
        self.assertEqual(self._close("B1")["batch_sequence"], first["batch_sequence"])
        # No second charge: a later batch sees earlier items as already billed.
        self._report("T2", False)
        later = self._close("B2")
        self.assertEqual(later["total_fen"], -1300)

    def test_unknown_batch_is_not_found(self):
        with self.assertRaises(NotFoundError):
            self.settlement.get_batch(DAY, "nope")
        with self.assertRaises(NotFoundError):
            self.settlement.get_batch("2026-01-01", "B1")


class BillingTests(SettlementTestBase):
    def test_batch_omits_zero_difference_items(self):
        self.order("o1")
        self.hand_over()
        self.report("o1", delivered=True)
        first = self.close("B1")
        self.assertEqual(len(first["items"]), 1)
        self.assertEqual(first["items"][0]["amount_fen"], 1000)
        # Nothing changed, so the next batch is empty.
        second = self.close("B2")
        self.assertEqual(second["items"], [])
        self.assertTrue(second["empty"])

    def test_not_delivered_pays_nothing(self):
        self.order("o1")
        self.hand_over()
        self.report("o1", delivered=False)
        bill = self.close("B1")
        self.assertEqual(bill["items"], [])

    def test_unreported_segment_counts_as_version_zero(self):
        self.order("o1")
        self.hand_over()
        bill = self.close("B1")
        self.assertEqual(bill["items"], [])

    def test_concurrent_close_pays_a_difference_once(self):
        self.order("o1")
        self.hand_over()
        self.report("o1", delivered=True)
        bodies = []
        errors = []

        def submit(batch_id):
            try:
                bodies.append(self.close(batch_id))
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=submit, args=(f"B{i}",))
                   for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        paid = sum(body["total_fen"] for body in bodies)
        self.assertEqual(paid, 1000)  # exactly once, not eight times

    def test_concurrent_close_same_batch_id_returns_one_bill(self):
        self.order("o1")
        self.hand_over()
        self.report("o1", delivered=True)
        bodies = []

        def submit():
            bodies.append(self.close("B1"))

        threads = [threading.Thread(target=submit) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        # All callers see the same stored bill, with exactly one charge.
        self.assertEqual(len(bodies), 8)
        self.assertTrue(all(body == bodies[0] for body in bodies))
        self.assertEqual(bodies[0]["total_fen"], 1000)
        self.assertEqual(sum(b["total_fen"] for b in bodies), 8000)
        # A later distinct batch sees no difference left.
        self.assertEqual(self.close("B2")["items"], [])

    def test_close_before_handover_is_a_conflict(self):
        with self.assertRaises(ConflictError):
            self.close("B1", day="2026-01-01")

    def test_batches_are_per_day_and_per_batch_id(self):
        self.order("o1")
        self.hand_over()
        self.report("o1", delivered=True)
        self.close("B1")
        with self.assertRaises(NotFoundError):
            self.settlement.get_batch("2026-12-11", "B1")
        self.assertEqual(
            len(self.settlement.list_batches(DAY)["batches"]), 1
        )


class SettlementPersistenceTests(SettlementTestBase):
    def setUp(self):
        super().setUp()
        handle = tempfile.NamedTemporaryFile(delete=False, suffix=".jsonl")
        handle.close()
        self.path = handle.name
        self.addCleanup(os.unlink, self.path)
        self.booking = BookingService(self.map_svc, journal_path=self.path)
        self.settlement = SettlementService(self.booking, journal_path=self.path)
        # Re-register the trip in the fresh, journaled booking service.
        self.booking.register_trip(
            {
                "id": "T1", "operating_day": DAY, "publication": self.pub,
                "stops": [
                    {"minute": 60, "entrance_id": self.ent["park"]},
                    {"minute": 120, "entrance_id": self.ent["hall"]},
                ],
                "slots": [{"code": "W1", "equipment": "manual"}],
            }
        )

    def test_restart_replays_handover_reports_and_bills(self):
        self.order("o1")
        self.hand_over()
        self.report("o1", delivered=True, seen_version=0)
        first = self.close("B1")
        self.report("o1", delivered=False, seen_version=1)
        second = self.close("B2")
        self.assertEqual(first["total_fen"], 1000)
        self.assertEqual(second["total_fen"], -1000)

        restarted_booking = BookingService(self.map_svc, journal_path=self.path)
        restarted = SettlementService(restarted_booking, journal_path=self.path)
        self.assertEqual(
            restarted.get_roster(DAY)["segments"][0]["report"]["version"], 2
        )
        self.assertEqual(
            restarted.get_roster(DAY)["segments"][0]["report"]["delivered"], False
        )
        self.assertEqual(
            restarted.get_batch(DAY, "B1"), first
        )
        self.assertEqual(
            restarted.get_batch(DAY, "B2"), second
        )
        # The booking domain replayed too, and can still report / close.
        self.assertEqual(restarted_booking.get_order("o1")["status"], "confirmed")
        with self.assertRaises(ConflictError):
            restarted.handover({"operating_day": DAY, "trips": {"T1": self.terms()}})
        restarted.report_segment(
            DAY,
            {**self.seg("o1"), "delivered": True, "seen_version": 2},
        )
        third = restarted.close_batch_for(DAY, "B3")
        self.assertEqual(third["total_fen"], 1000)

    def test_shared_journal_does_not_confuse_booking_replay(self):
        self.order("o1")
        restarted_booking = BookingService(self.map_svc, journal_path=self.path)
        self.assertEqual(restarted_booking.get_order("o1")["status"], "confirmed")


if __name__ == "__main__":
    unittest.main(verbosity=2)
