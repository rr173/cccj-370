"""Domain-level tests: exact rational geometry, tracing, review and publish."""

from __future__ import annotations

import unittest
from fractions import Fraction

from app import geometry
from app.geometry import (
    Anchor,
    Boundary,
    GeometryConflict,
    GeometryError,
    Vertex,
    check_on_segment,
    delete_collinear_vertex,
    move_polyline,
    normalize_view_anchor,
    subdivide,
)
from app.rational import as_rational
from app.service import ConflictError, MapService, NotFoundError, ValidationError

F = Fraction


def make_boundary(points, bid="b-1", site_a="park", site_b="city-hall"):
    vertices = [Vertex(f"v{i}", x, y) for i, (x, y) in enumerate(points)]
    return Boundary(id=bid, site_a=site_a, site_b=site_b, vertices=vertices)


def entrance_anchor(segment, t, side="a"):
    return Anchor(segment=segment, t=F(t), side=side)


class RationalInputTests(unittest.TestCase):
    def test_accepted_exact_forms(self):
        self.assertEqual(as_rational(3), F(3))
        self.assertEqual(as_rational("1.5"), F(3, 2))
        self.assertEqual(as_rational("2/7"), F(2, 7))
        self.assertEqual(as_rational([2, 7]), F(2, 7))
        self.assertEqual(as_rational({"num": -1, "den": 4}), F(-1, 4))

    def test_float_is_refused(self):
        with self.assertRaises(ValueError):
            as_rational(0.5)

    def test_zero_denominator_refused(self):
        with self.assertRaises(ValueError):
            as_rational("1/0")

    def test_collinearity_check(self):
        t = check_on_segment((F(0), F(0)), (F(4), F(0)), (F(3), F(0)))
        self.assertEqual(t, F(3, 4))
        with self.assertRaises(GeometryError):
            check_on_segment((F(0), F(0)), (F(4), F(0)), (F(1), F(1)))


class SubdivideMappingTests(unittest.TestCase):
    def test_anchor_before_split_stays_on_first_subsegment(self):
        boundary = make_boundary([(F(0), F(0)), (F(4), F(0)), (F(4), F(4))])
        anchor = entrance_anchor(0, F(1, 4))  # point (1, 0)
        subdivide(boundary, 0, (F(2), F(0)), "v-new", [anchor])
        self.assertEqual(anchor.segment, 0)
        self.assertEqual(anchor.t, F(1, 2))
        self.assertEqual(anchor.point_on(boundary), (F(1), F(0)))

    def test_anchor_after_split_moves_to_second_subsegment(self):
        boundary = make_boundary([(F(0), F(0)), (F(4), F(0)), (F(4), F(4))])
        anchor = entrance_anchor(0, F(3, 4))  # point (3, 0)
        subdivide(boundary, 0, (F(2), F(0)), "v-new", [anchor])
        self.assertEqual(anchor.segment, 1)
        self.assertEqual(anchor.t, F(1, 2))
        self.assertEqual(anchor.point_on(boundary), (F(3), F(0)))

    def test_anchor_on_later_segment_shifts_index_only(self):
        boundary = make_boundary(
            [(F(0), F(0)), (F(4), F(0)), (F(4), F(4)), (F(8), F(4))]
        )
        anchor = entrance_anchor(2, F(1, 3))
        subdivide(boundary, 0, (F(2), F(0)), "v-new", [anchor])
        self.assertEqual(anchor.segment, 3)
        self.assertEqual(anchor.t, F(1, 3))

    def test_non_collinear_subdivision_refused(self):
        boundary = make_boundary([(F(0), F(0)), (F(4), F(0))])
        with self.assertRaises(GeometryError):
            subdivide(boundary, 0, (F(2), F(1)), "v-new", [])

    def test_endpoint_subdivision_refused(self):
        boundary = make_boundary([(F(0), F(0)), (F(4), F(0))])
        with self.assertRaises(GeometryError):
            subdivide(boundary, 0, (F(4), F(0)), "v-new", [])


class DeleteVertexMappingTests(unittest.TestCase):
    def test_merge_remaps_anchor_exactly(self):
        boundary = make_boundary(
            [(F(0), F(0)), (F(2), F(0)), (F(4), F(0))]
        )
        anchor = entrance_anchor(1, F(1, 2))  # (3, 0)
        delete_collinear_vertex(boundary, 1, [anchor])
        self.assertEqual(anchor.segment, 0)
        self.assertEqual(anchor.t, F(3, 4))
        self.assertEqual(anchor.point_on(boundary), (F(3), F(0)))

    def test_anchor_on_first_half_keeps_segment(self):
        boundary = make_boundary(
            [(F(0), F(0)), (F(2), F(0)), (F(4), F(0))]
        )
        anchor = entrance_anchor(0, F(1, 2))  # (1, 0)
        delete_collinear_vertex(boundary, 1, [anchor])
        self.assertEqual(anchor.t, F(1, 4))
        self.assertEqual(anchor.point_on(boundary), (F(1), F(0)))

    def test_non_collinear_vertex_cannot_be_deleted(self):
        boundary = make_boundary(
            [(F(0), F(0)), (F(2), F(1)), (F(4), F(0))]
        )
        with self.assertRaises(GeometryError):
            delete_collinear_vertex(boundary, 1, [])

    def test_endpoints_are_protected(self):
        boundary = make_boundary(
            [(F(0), F(0)), (F(2), F(0)), (F(4), F(0))]
        )
        with self.assertRaises(GeometryError):
            delete_collinear_vertex(boundary, 0, [])

    def test_entrance_pinned_on_vertex_blocks_deletion(self):
        boundary = make_boundary(
            [(F(0), F(0)), (F(2), F(0)), (F(4), F(0))]
        )
        pinned = entrance_anchor(0, F(1))
        with self.assertRaises(GeometryError):
            delete_collinear_vertex(boundary, 1, [pinned])

    def test_junction_coordinate_blocks_deletion(self):
        boundary = make_boundary(
            [(F(0), F(0)), (F(2), F(0)), (F(4), F(0))]
        )
        protected = {(F(2), F(0))}
        with self.assertRaises(GeometryError):
            delete_collinear_vertex(boundary, 1, [], protected_coordinates=protected)


class MovePolylineTests(unittest.TestCase):
    def test_anchors_keep_original_segments_and_fractions(self):
        boundary = make_boundary([(F(0), F(0)), (F(4), F(0)), (F(4), F(4))])
        anchor = entrance_anchor(0, F(1, 4))
        correspondence = [
            ((F(0), F(0)), (F(1), F(1))),
            ((F(4), F(0)), (F(5), F(1))),
            ((F(4), F(4)), (F(5), F(5))),
        ]
        move_polyline(boundary, correspondence, [anchor])
        self.assertEqual(anchor.segment, 0)
        self.assertEqual(anchor.t, F(1, 4))
        self.assertEqual(anchor.point_on(boundary), (F(2), F(1)))

    def test_missing_old_point_is_a_conflict_not_a_guess(self):
        boundary = make_boundary([(F(0), F(0)), (F(4), F(0))])
        correspondence = [
            ((F(0), F(9)), (F(1), F(1))),
            ((F(4), F(0)), (F(5), F(1))),
        ]
        with self.assertRaises(GeometryConflict):
            move_polyline(boundary, correspondence, [])

    def test_wrong_length_correspondence_refused(self):
        boundary = make_boundary([(F(0), F(0)), (F(4), F(0))])
        with self.assertRaises(GeometryConflict):
            move_polyline(boundary, [((F(0), F(0)), (F(1), F(1)))], [])


class SideNormalizationTests(unittest.TestCase):
    def test_b_side_reverses_fraction_and_index(self):
        boundary = make_boundary(
            [(F(0), F(0)), (F(4), F(0)), (F(4), F(4))]
        )
        seg, t = normalize_view_anchor(boundary, 0, F(1, 3), "b")
        self.assertEqual(seg, 1)
        self.assertEqual(t, F(2, 3))
        point = Anchor(seg, t, "b").point_on(boundary)
        # b-side segment 0 at t=1/3 starts at (4,4) heading to (4,0).
        self.assertEqual(point, (F(4), F(8, 3)))


class ServiceFixture:
    """Shared two-site / one-boundary setup used by the service tests."""

    def build(self) -> MapService:
        service = MapService()
        service.create_site({"id": "park", "name": "Riverside Park"})
        service.create_site({"id": "hall", "name": "City Hall"})
        service.create_boundary(
            {
                "id": "edge-1",
                "site_a": "park",
                "site_b": "hall",
                "points": [[0, 0], [4, 0], [4, 4]],
            }
        )
        return service

    @staticmethod
    def publish_geometry(service, draft_id):
        service.preview_draft(draft_id)
        digest = service.get_draft(draft_id)["content_hash"]
        service.approve_draft(draft_id, {"site_id": "park", "content_hash": digest})
        service.approve_draft(draft_id, {"site_id": "hall", "content_hash": digest})
        return service.publish_draft(draft_id)


class ServiceFlowTests(unittest.TestCase):
    def setUp(self):
        self.fixture = ServiceFixture()
        self.service = self.fixture.build()

    def test_registration_creates_publications_and_snapshot_reads(self):
        first = self.service.read_publication(1)
        self.assertEqual(first["publication"], 1)
        self.assertEqual(first["sites"][0]["site_id"], "park")
        current = self.service.read_current_map()
        self.assertEqual(current["publication"], 3)
        self.assertEqual(current["boundaries"][0]["polyline_b_side"][0]["x"], "4")
        with self.assertRaises(NotFoundError):
            self.service.read_publication(99)

    def test_b_side_entrance_lands_on_exact_canonical_point(self):
        draft = self.service.create_draft({"id": "d-e1"})
        self.service.add_operation(
            "d-e1",
            {
                "op": "add_entrance",
                "boundary_id": "edge-1",
                "view_side": "b",
                "site_id": "hall",
                "segment": 0,
                "t": "1/3",
                "label": "step-free gate",
                "features": {"ramp": True, "width": "3/2"},
            },
        )
        preview = self.service.preview_draft("d-e1")
        view = preview["boundaries"][0]["entrances"][0]
        # b-side segment 0 at t=1/3 -> canonical segment 1, t=2/3, point (4, 8/3).
        self.assertEqual(view["position"], {"x": "4", "y": "8/3"})
        self.assertEqual(view["anchor"]["canonical_a_side"], {"segment": 1, "t": "2/3"})
        # Entrance-only drafts need only the owning site's approval.
        digest = preview["content_hash"]
        with self.assertRaises(ValidationError):
            self.service.publish_draft("d-e1")
        self.service.approve_draft("d-e1", {"site_id": "hall", "content_hash": digest})
        result = self.service.publish_draft("d-e1")
        self.assertEqual(result["publication"], 4)
        published = self.service.read_entrances()["entrances"][0]
        self.assertEqual(published["position"], {"x": "4", "y": "8/3"})
        self.assertEqual(published["features"]["width"], "3/2")

    def test_geometry_draft_requires_both_sides_on_same_content(self):
        draft = self.service.create_draft({"id": "d-sub"})
        self.service.add_operation(
            "d-sub",
            {
                "op": "subdivide",
                "boundary_id": "edge-1",
                "view_side": "a",
                "segment": 0,
                "point": [2, 0],
            },
        )
        preview = self.service.preview_draft("d-sub")
        digest = preview["content_hash"]
        self.assertEqual(preview["required_approving_sites"], ["hall", "park"])
        self.service.approve_draft("d-sub", {"site_id": "park", "content_hash": digest})
        with self.assertRaises(ValidationError):
            self.service.publish_draft("d-sub")
        with self.assertRaises(ConflictError):
            self.service.approve_draft(
                "d-sub", {"site_id": "hall", "content_hash": "deadbeef"}
            )
        self.service.approve_draft("d-sub", {"site_id": "hall", "content_hash": digest})
        result = self.service.publish_draft("d-sub")
        self.assertEqual(result["kind"], "draft")
        boundary = self.service.read_current_map()["boundaries"][0]
        self.assertEqual(len(boundary["polyline_a_side"]), 4)
        self.assertEqual(boundary["version"], 2)

    def test_existing_entrance_follows_boundary_move_exactly(self):
        # Publish an entrance at (3, 0): segment 0, t=3/4.
        draft = self.service.create_draft({"id": "d-e"})
        self.service.add_operation(
            "d-e",
            {
                "op": "add_entrance",
                "boundary_id": "edge-1",
                "site_id": "park",
                "segment": 0,
                "t": "3/4",
                "label": "gate",
            },
        )
        preview = self.service.preview_draft("d-e")
        self.service.approve_draft(
            "d-e", {"site_id": "park", "content_hash": preview["content_hash"]}
        )
        self.service.publish_draft("d-e")

        move = self.service.create_draft({"id": "d-move"})
        self.service.add_operation(
            "d-move",
            {
                "op": "move_polyline",
                "boundary_id": "edge-1",
                "view_side": "a",
                "correspondence": [
                    [[0, 0], [0, 10]],
                    [[4, 0], [4, 10]],
                    [[4, 4], [4, 14]],
                ],
            },
        )
        self.fixture.publish_geometry(self.service, "d-move")
        entrance = self.service.read_entrances()["entrances"][0]
        # (0,10) + 3/4 * (4,0) = (3, 10), exactly.
        self.assertEqual(entrance["position"], {"x": "3", "y": "10"})
        self.assertEqual(entrance["anchor"]["canonical_a_side"], {"segment": 0, "t": "3/4"})

    def test_competing_entrance_only_change_allows_repreview(self):
        # Both drafts are opened against boundary version 1.
        geometry_draft = self.service.create_draft({"id": "d-geo"})
        self.service.add_operation(
            "d-geo",
            {
                "op": "subdivide",
                "boundary_id": "edge-1",
                "segment": 0,
                "point": [2, 0],
            },
        )
        other = self.service.create_draft({"id": "d-other"})
        self.service.add_operation(
            "d-other",
            {
                "op": "add_entrance",
                "boundary_id": "edge-1",
                "site_id": "hall",
                "segment": 1,
                "t": "1/2",
                "label": "other gate",
            },
        )
        # Competing entrance-only draft publishes first (v1 -> v2).
        other_preview = self.service.preview_draft("d-other")
        self.service.approve_draft(
            "d-other", {"site_id": "hall", "content_hash": other_preview["content_hash"]}
        )
        self.service.publish_draft("d-other")
        self.assertEqual(self.service.read_current_map()["boundaries"][0]["version"], 2)

        second_preview = self.service.preview_draft("d-geo")
        self.assertTrue(second_preview["rebased"])
        self.assertTrue(any("only added entrances" in n for n in second_preview["drift_notes"]))
        # Old approvals were cleared; both sides must re-approve the new preview.
        self.assertEqual(self.service.get_draft("d-geo")["approvals"], [])
        self.fixture.publish_geometry(self.service, "d-geo")
        # The other editor's entrance survived the subdivision.
        positions = {e["label"]: e["position"] for e in self.service.read_entrances()["entrances"]}
        self.assertEqual(positions["other gate"], {"x": "4", "y": "2"})

    def test_competing_geometry_deleting_referenced_point_is_conflict(self):
        self.service.create_boundary(
            {
                "id": "edge-straight",
                "site_a": "park",
                "site_b": "hall",
                "points": [[0, 0], [2, 0], [4, 0]],
            }
        )
        # Both drafts are authored against the three-vertex version.
        deleter = self.service.create_draft({"id": "d-del"})
        self.service.add_operation(
            "d-del",
            {
                "op": "delete_vertex",
                "boundary_id": "edge-straight",
                "vertex_index": 1,
            },
        )
        mover = self.service.create_draft({"id": "d-mover"})
        self.service.add_operation(
            "d-mover",
            {
                "op": "move_polyline",
                "boundary_id": "edge-straight",
                "correspondence": [
                    [[0, 0], [1, 1]],
                    [[2, 0], [3, 1]],
                    [[4, 0], [5, 1]],
                ],
            },
        )

        # Deleter publishes first, replacing the polyline and dropping (2,0).
        self.fixture.publish_geometry(self.service, "d-del")
        self.assertEqual(
            len(self.service.read_current_map()["boundaries"][1]["polyline_a_side"]), 2
        )

        # The mover's old reference (2,0) can no longer be uniquely traced.
        with self.assertRaises(ConflictError) as ctx:
            self.service.preview_draft("d-mover")
        self.assertIn("cannot be traced", str(ctx.exception))

    def test_publishing_requires_fresh_preview_after_drift(self):
        draft = self.service.create_draft({"id": "d-a"})
        self.service.add_operation(
            "d-a",
            {
                "op": "subdivide",
                "boundary_id": "edge-1",
                "segment": 0,
                "point": [2, 0],
            },
        )
        preview = self.service.preview_draft("d-a")
        digest = preview["content_hash"]
        self.service.approve_draft("d-a", {"site_id": "park", "content_hash": digest})
        self.service.approve_draft("d-a", {"site_id": "hall", "content_hash": digest})

        other = self.service.create_draft({"id": "d-b"})
        self.service.add_operation(
            "d-b",
            {
                "op": "add_entrance",
                "boundary_id": "edge-1",
                "site_id": "hall",
                "segment": 1,
                "t": "1/2",
                "label": "x",
            },
        )
        p2 = self.service.preview_draft("d-b")
        self.service.approve_draft(
            "d-b", {"site_id": "hall", "content_hash": p2["content_hash"]}
        )
        self.service.publish_draft("d-b")

        with self.assertRaises(ConflictError):
            self.service.publish_draft("d-a")

    def test_old_publication_is_immutable_and_rereadable(self):
        before = self.service.read_publication(3)
        draft = self.service.create_draft({"id": "d-growth"})
        self.service.add_operation(
            "d-growth",
            {
                "op": "subdivide",
                "boundary_id": "edge-1",
                "segment": 0,
                "point": [2, 0],
            },
        )
        self.fixture.publish_geometry(self.service, "d-growth")
        reread = self.service.read_publication(3)
        self.assertEqual(before, reread)
        self.assertEqual(len(reread["boundaries"][0]["polyline_a_side"]), 3)
        self.assertEqual(
            len(self.service.read_current_map()["boundaries"][0]["polyline_a_side"]), 4
        )

    def test_subdivide_then_merge_roundtrip_restores_entrance(self):
        draft = self.service.create_draft({"id": "d-round"})
        self.service.add_operation(
            "d-round",
            {
                "op": "add_entrance",
                "boundary_id": "edge-1",
                "site_id": "park",
                "segment": 0,
                "t": "3/4",
                "label": "g",
            },
        )
        p = self.service.preview_draft("d-round")
        self.service.approve_draft(
            "d-round", {"site_id": "park", "content_hash": p["content_hash"]}
        )
        self.service.publish_draft("d-round")

        sub = self.service.create_draft({"id": "d-sub2"})
        self.service.add_operation(
            "d-sub2",
            {
                "op": "subdivide",
                "boundary_id": "edge-1",
                "segment": 0,
                "point": [2, 0],
            },
        )
        self.fixture.publish_geometry(self.service, "d-sub2")
        # Entrance now sits on segment 1 at t=1/2.
        mid = self.service.read_entrances()["entrances"][0]
        self.assertEqual(mid["anchor"]["canonical_a_side"], {"segment": 1, "t": "1/2"})

        merge = self.service.create_draft({"id": "d-merge"})
        self.service.add_operation(
            "d-merge",
            {
                "op": "delete_vertex",
                "boundary_id": "edge-1",
                "vertex_index": 1,
            },
        )
        self.fixture.publish_geometry(self.service, "d-merge")
        after = self.service.read_entrances()["entrances"][0]
        self.assertEqual(after["anchor"]["canonical_a_side"], {"segment": 0, "t": "3/4"})
        self.assertEqual(after["position"], {"x": "3", "y": "0"})

    def test_adding_an_op_invalidates_preview_and_approvals(self):
        draft = self.service.create_draft({"id": "d-edit"})
        self.service.add_operation(
            "d-edit",
            {
                "op": "subdivide",
                "boundary_id": "edge-1",
                "segment": 0,
                "point": [2, 0],
            },
        )
        preview = self.service.preview_draft("d-edit")
        self.service.approve_draft(
            "d-edit", {"site_id": "park", "content_hash": preview["content_hash"]}
        )
        self.service.add_operation(
            "d-edit",
            {
                "op": "subdivide",
                "boundary_id": "edge-1",
                "segment": 1,
                "point": [4, 2],
            },
        )
        state = self.service.get_draft("d-edit")
        self.assertIsNone(state["content_hash"])
        self.assertEqual(state["approvals"], [])

    def test_approving_before_preview_is_rejected(self):
        draft = self.service.create_draft({"id": "d-noprev"})
        self.service.add_operation(
            "d-noprev",
            {
                "op": "subdivide",
                "boundary_id": "edge-1",
                "segment": 0,
                "point": [2, 0],
            },
        )
        with self.assertRaises(ValidationError):
            self.service.approve_draft("d-noprev", {"site_id": "park"})

    def test_deleting_shared_junction_vertex_is_refused(self):
        self.service.create_boundary(
            {
                "id": "edge-straight",
                "site_a": "park",
                "site_b": "hall",
                "points": [[0, 0], [2, 0], [4, 0]],
            }
        )
        # A second boundary uses (2,0) as an endpoint: an opposite-side usage.
        self.service.create_boundary(
            {
                "id": "edge-branch",
                "site_a": "park",
                "site_b": "hall",
                "points": [[2, 0], [2, 4]],
            }
        )
        draft = self.service.create_draft({"id": "d-junction"})
        self.service.add_operation(
            "d-junction",
            {"op": "delete_vertex", "boundary_id": "edge-straight", "vertex_index": 1},
        )
        with self.assertRaises(geometry.GeometryError) as ctx:
            self.service.preview_draft("d-junction")
        self.assertIn("junction", str(ctx.exception))

    def test_b_side_polyline_is_exact_reverse_of_a_side(self):
        current = self.service.read_current_map()
        boundary = current["boundaries"][0]
        a_side = [(p["x"], p["y"]) for p in boundary["polyline_a_side"]]
        b_side = [(p["x"], p["y"]) for p in boundary["polyline_b_side"]]
        self.assertEqual(b_side, list(reversed(a_side)))

    def test_non_collinear_delete_is_rejected_at_preview(self):
        draft = self.service.create_draft({"id": "d-bend"})
        # edge-1 bends at (4,0): deleting that middle vertex is not collinear.
        self.service.add_operation(
            "d-bend",
            {"op": "delete_vertex", "boundary_id": "edge-1", "vertex_index": 1},
        )
        with self.assertRaises(geometry.GeometryError):
            self.service.preview_draft("d-bend")

    def test_reordered_move_correspondence_is_a_conflict(self):
        draft = self.service.create_draft({"id": "d-reorder"})
        self.service.add_operation(
            "d-reorder",
            {
                "op": "move_polyline",
                "boundary_id": "edge-1",
                "correspondence": [
                    [[4, 0], [5, 1]],
                    [[0, 0], [1, 1]],
                    [[4, 4], [5, 5]],
                ],
            },
        )
        with self.assertRaises(ConflictError):
            self.service.preview_draft("d-reorder")

    def test_entrance_only_draft_does_not_require_opposite_site(self):
        draft = self.service.create_draft({"id": "d-one-side"})
        self.service.add_operation(
            "d-one-side",
            {
                "op": "add_entrance",
                "boundary_id": "edge-1",
                "site_id": "park",
                "segment": 0,
                "t": "1/2",
                "label": "park gate",
            },
        )
        preview = self.service.preview_draft("d-one-side")
        self.assertEqual(preview["required_approving_sites"], ["park"])
        self.service.approve_draft(
            "d-one-side", {"site_id": "park", "content_hash": preview["content_hash"]}
        )
        result = self.service.publish_draft("d-one-side")
        self.assertEqual(result["publication"], 4)


if __name__ == "__main__":
    unittest.main(verbosity=2)
