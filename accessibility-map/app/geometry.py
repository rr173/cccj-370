"""Exact planar geometry for shared directed boundaries.

A boundary is an ordered polyline expressed in the canonical orientation of
its *a-side* site; the *b-side* site sees the same polyline reversed.
Entrances anchor to a segment with an affine fraction ``t in [0/1]`` and a
viewing side.  Every operation below remaps those anchors with exact
:class:`fractions.Fraction` arithmetic.
"""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from typing import Dict, List, Optional, Sequence, Tuple

from .rational import ONE, ZERO, as_rational, fraction_in_unit_interval, lerp

Point = Tuple[Fraction, Fraction]


class GeometryError(ValueError):
    """Raised when an edit is geometrically invalid."""


class GeometryConflict(RuntimeError):
    """Raised when an old reference cannot be traced to the current polyline."""


@dataclass
class Vertex:
    id: str
    x: Fraction
    y: Fraction

    def as_tuple(self) -> Point:
        return (self.x, self.y)


@dataclass
class Boundary:
    id: str
    site_a: str
    site_b: str
    vertices: List[Vertex]
    version: int = 1

    def point_index(self) -> Dict[Point, int]:
        return {(v.x, v.y): i for i, v in enumerate(self.vertices)}

    def segment_count(self) -> int:
        return len(self.vertices) - 1

    def orientation_for(self, site_id: str) -> str:
        if site_id == self.site_a:
            return "a"
        if site_id == self.site_b:
            return "b"
        raise GeometryError(f"site {site_id} is not a side of boundary {self.id}")

    def canonical_segment_index(self, viewed_index: int, view_side: str) -> int:
        """Translate a segment index given from one side to canonical a-side."""

        n = self.segment_count()
        if not 0 <= viewed_index < n:
            raise GeometryError(
                f"segment index {viewed_index} out of range 0..{n - 1}"
            )
        if view_side == "a":
            return viewed_index
        return n - 1 - viewed_index

    def vertex_at(self, index: int, view_side: str = "a") -> Vertex:
        if view_side == "b":
            index = len(self.vertices) - 1 - index
        return self.vertices[index]


@dataclass
class Anchor:
    """Entrance position: fraction ``t`` along canonical segment ``segment``."""

    segment: int
    t: Fraction
    side: str  # the side from which the entrance was annotated

    def point_on(self, boundary: Boundary) -> Point:
        if not 0 <= self.segment < boundary.segment_count():
            raise GeometryConflict(
                f"anchor segment {self.segment} no longer exists on boundary {boundary.id}"
            )
        return lerp(
            boundary.vertices[self.segment].as_tuple(),
            boundary.vertices[self.segment + 1].as_tuple(),
            self.t,
        )


def cross(origin: Point, p: Point, q: Point) -> Fraction:
    return (p[0] - origin[0]) * (q[1] - origin[1]) - (p[1] - origin[1]) * (
        q[0] - origin[0]
    )


def segment_parameter(a: Point, b: Point, p: Point) -> Fraction:
    """Exact affine parameter of ``p`` on line ``a->b``; callers check collinearity."""

    dx, dy = b[0] - a[0], b[1] - a[1]
    if dx != 0:
        return (p[0] - a[0]) / dx
    if dy != 0:
        return (p[1] - a[1]) / dy
    raise GeometryError("degenerate zero-length segment")


def check_on_segment(a: Point, b: Point, p: Point) -> Fraction:
    """Return exact parameter t with p == a + t*(b-a), or raise."""

    if cross(a, b, p) != 0:
        raise GeometryError("new vertex is not collinear with the target segment")
    t = segment_parameter(a, b, p)
    if not ZERO <= t <= ONE:
        raise GeometryError("new vertex lies outside the target segment")
    return t


def check_strictly_between(a: Point, b: Point, p: Point) -> Fraction:
    t = check_on_segment(a, b, p)
    if t == ZERO or t == ONE:
        raise GeometryError("subdivision point must be strictly inside the segment")
    return t


# ---------------------------------------------------------------------------
# Boundary edits.  Each mutates the working boundary in place and remaps every
# anchor passed in.  Anchors not on the edited boundary are left untouched.
# ---------------------------------------------------------------------------


def subdivide(
    boundary: Boundary,
    segment_index: int,
    point: Point,
    new_vertex_id: str,
    anchors: List[Anchor],
) -> None:
    n = boundary.segment_count()
    if not 0 <= segment_index < n:
        raise GeometryError(f"segment {segment_index} out of range 0..{n - 1}")
    v0 = boundary.vertices[segment_index].as_tuple()
    v1 = boundary.vertices[segment_index + 1].as_tuple()
    s = check_strictly_between(v0, v1, point)

    boundary.vertices.insert(
        segment_index + 1, Vertex(new_vertex_id, point[0], point[1])
    )
    for anchor in anchors:
        if anchor.segment == segment_index:
            if anchor.t <= s:
                # Entrance stays on the first sub-segment.
                anchor.t = anchor.t / s
            else:
                anchor.segment = segment_index + 1
                anchor.t = (anchor.t - s) / (ONE - s)
        elif anchor.segment > segment_index:
            anchor.segment += 1


def delete_collinear_vertex(
    boundary: Boundary,
    vertex_index: int,
    anchors: List[Anchor],
    protected_coordinates: Optional[set] = None,
) -> None:
    """Remove a middle vertex, merging its two collinear segments.

    Deletion is refused when it would make an existing entrance, an
    opposite-side usage (a junction with another boundary) or a public
    boundary endpoint lose its unique interpretation.
    """

    last = len(boundary.vertices) - 1
    if vertex_index <= 0 or vertex_index >= last:
        raise GeometryError("only interior vertices can be deleted")
    prev_v = boundary.vertices[vertex_index - 1].as_tuple()
    victim = boundary.vertices[vertex_index].as_tuple()
    next_v = boundary.vertices[vertex_index + 1].as_tuple()

    if cross(prev_v, next_v, victim) != 0:
        raise GeometryError("vertex is not collinear with its two neighbours")
    s = segment_parameter(prev_v, next_v, victim)
    if not ZERO < s < ONE:
        raise GeometryError("vertex is not strictly between its neighbours")

    # An entrance pinned exactly on the victim keeps no unique explanation
    # once the vertex disappears.
    for anchor in anchors:
        if (anchor.segment == vertex_index - 1 and anchor.t == ONE) or (
            anchor.segment == vertex_index and anchor.t == ZERO
        ):
            raise GeometryError(
                "refusing deletion: an existing entrance is anchored on this vertex"
            )
    if protected_coordinates and victim in protected_coordinates:
        raise GeometryError(
            "refusing deletion: coordinate is a boundary endpoint or shared junction"
        )

    boundary.vertices.pop(vertex_index)
    for anchor in anchors:
        if anchor.segment == vertex_index - 1:
            anchor.t = anchor.t * s
        elif anchor.segment == vertex_index:
            anchor.t = s + (ONE - s) * anchor.t
            anchor.segment = vertex_index - 1
        elif anchor.segment > vertex_index:
            anchor.segment -= 1


def move_polyline(
    boundary: Boundary,
    correspondence: Sequence[Tuple[Point, Point]],
    anchors: List[Anchor],
) -> None:
    """Move a whole polyline by an explicit old-point -> new-point mapping.

    The mapping must cover every existing vertex in polyline order; segment
    count and ordering are preserved, so every anchor keeps its segment and
    its original in-segment fraction.
    """

    if len(correspondence) != len(boundary.vertices):
        raise GeometryConflict(
            "move correspondence must list every existing vertex exactly once"
        )
    current = boundary.point_index()
    for k, (old_point, new_point) in enumerate(correspondence):
        idx = current.get(old_point)
        if idx is None:
            raise GeometryConflict(
                f"old point {old_point} cannot be traced to a vertex of the current polyline"
            )
        if idx != k:
            raise GeometryConflict(
                "move correspondence must preserve the old polyline order"
            )
        if new_point == old_point:
            continue
        boundary.vertices[k].x = new_point[0]
        boundary.vertices[k].y = new_point[1]
    # Anchors intentionally unchanged: same segments, same original fractions.
    for anchor in anchors:
        if not 0 <= anchor.segment < boundary.segment_count():
            raise GeometryConflict("anchor lost its segment during polyline move")


def normalize_view_anchor(
    boundary: Boundary, viewed_segment: int, viewed_t: Fraction, view_side: str
) -> Tuple[int, Fraction]:
    """Translate an entrance given from either side into canonical a-side terms."""

    seg = boundary.canonical_segment_index(viewed_segment, view_side)
    t = fraction_in_unit_interval(viewed_t, "t")
    if view_side == "b":
        t = ONE - t
    return seg, t


def junction_coordinates(boundaries: Sequence[Boundary]) -> Dict[Point, set]:
    """Coordinates used by more than one boundary, or by a boundary endpoint."""

    usage: Dict[Point, set] = {}
    for boundary in boundaries:
        for i, vertex in enumerate(boundary.vertices):
            usage.setdefault(vertex.as_tuple(), set()).add(boundary.id)
    return usage


def protected_points(
    boundaries: Sequence[Boundary], entrances: Sequence["EntranceRecord"]
) -> set:
    protected = set()
    for boundary in boundaries:
        # Endpoints of every (public) boundary keep a unique explanation.
        protected.add(boundary.vertices[0].as_tuple())
        protected.add(boundary.vertices[-1].as_tuple())
    for point, owners in junction_coordinates(boundaries).items():
        if len(owners) > 1:
            protected.add(point)
    by_boundary: Dict[str, List[Anchor]] = {}
    for entrance in entrances:
        by_boundary.setdefault(entrance.boundary_id, []).append(entrance.anchor)
    for boundary in boundaries:
        for anchor in by_boundary.get(boundary.id, []):
            protected.add(anchor.point_on(boundary))
    return protected
