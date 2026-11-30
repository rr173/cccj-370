"""Domain service: sites, shared boundaries, draft edits, review and publish.

All geometry stays in exact :mod:`fractions` form until JSON rendering.
Every state-changing commit receives an immutable publication number; older
publications can be re-read byte-for-byte in terms of their rational data.
"""

from __future__ import annotations

import copy
import hashlib
import json
import threading
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import geometry
from .geometry import Anchor, Boundary
from .rational import ONE, ZERO, as_rational, format_point, format_rational, parse_point

Point = Tuple[Fraction, Fraction]


class NotFoundError(LookupError):
    pass


class ConflictError(RuntimeError):
    """Competing edit cannot be reconciled by unique tracing (HTTP 409)."""


class ValidationError(ValueError):
    pass


@dataclass
class Site:
    id: str
    name: str
    public: bool = True
    created_publication: int = 0


@dataclass
class Entrance:
    id: str
    site_id: str
    boundary_id: str
    anchor: Anchor
    label: str
    features: Dict[str, Any]
    annotated_side: str
    annotated_version: int
    added_publication: int


@dataclass
class Draft:
    id: str
    editor: str
    description: str
    ops: List[Dict[str, Any]] = field(default_factory=list)
    base_versions: Dict[str, int] = field(default_factory=dict)
    affected_boundaries: List[str] = field(default_factory=list)
    preview: Optional[Dict[str, Any]] = None
    preview_hash: Optional[str] = None
    preview_base: Optional[Dict[str, int]] = None
    approvals: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    status: str = "open"
    publication: Optional[int] = None


@dataclass
class _State:
    sites: Dict[str, Site] = field(default_factory=dict)
    boundaries: Dict[str, Boundary] = field(default_factory=dict)
    entrances: Dict[str, Entrance] = field(default_factory=dict)
    changes: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)
    publications: List[Dict[str, Any]] = field(default_factory=list)
    drafts: Dict[str, "Draft"] = field(default_factory=dict)


class MapService:
    """Thread-safe in-memory implementation of the editing/publishing service."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._state = _State()
        self._counters = {"site": 0, "boundary": 0, "draft": 0, "entrance": 0, "vertex": 0}

    # ------------------------------------------------------------------
    # Registration (each accepted change is immediately published)
    # ------------------------------------------------------------------

    def create_site(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            site_id = self._check_id(payload, "site")
            if site_id in self._state.sites:
                raise ValidationError(f"site {site_id} already exists")
            site = Site(
                id=site_id,
                name=str(payload.get("name", site_id)),
                public=bool(payload.get("public", True)),
            )
            self._state.sites[site_id] = site
            return self._commit(
                editor=payload.get("editor", "registrar"),
                summary=f"register site {site_id}",
                kind="registration",
                mutate=lambda: setattr(site, "created_publication", len(self._state.publications) + 1),
            )

    def create_boundary(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            boundary_id = self._check_id(payload, "boundary")
            if boundary_id in self._state.boundaries:
                raise ValidationError(f"boundary {boundary_id} already exists")
            site_a = payload.get("site_a")
            site_b = payload.get("site_b")
            if not site_a or not site_b or site_a == site_b:
                raise ValidationError("site_a and site_b must be two distinct existing sites")
            for side_id in (site_a, site_b):
                if side_id not in self._state.sites:
                    raise NotFoundError(f"site {side_id} does not exist")
            raw_points = payload.get("points")
            if not isinstance(raw_points, list) or len(raw_points) < 2:
                raise ValidationError("a boundary needs at least two points")
            points = [parse_point(p, f"points[{i}]") for i, p in enumerate(raw_points)]
            for i in range(1, len(points)):
                if points[i] == points[i - 1]:
                    raise ValidationError(f"zero-length segment at index {i - 1}")
            vertices = [
                geometry.Vertex(self._new_vertex_id(), x, y) for x, y in points
            ]
            boundary = Boundary(
                id=boundary_id, site_a=site_a, site_b=site_b, vertices=vertices
            )
            self._state.boundaries[boundary_id] = boundary
            self._state.changes[boundary_id] = []
            result = self._commit(
                editor=payload.get("editor", "registrar"),
                summary=f"register shared boundary {boundary_id}",
                kind="registration",
            )
            result["boundary_id"] = boundary_id
            return result

    # ------------------------------------------------------------------
    # Draft lifecycle
    # ------------------------------------------------------------------

    def create_draft(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            draft_id = self._check_id(payload, "draft")
            draft = Draft(
                id=draft_id,
                editor=str(payload.get("editor", "editor")),
                description=str(payload.get("description", "")),
            )
            self._state.drafts[draft_id] = draft
            return self._render_draft(draft)

    def add_operation(self, draft_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            draft = self._get_draft(draft_id)
            self._ensure_open(draft)
            op = self._parse_op(payload)
            boundary = self._state.boundaries[op["boundary_id"]]
            if op["boundary_id"] not in draft.base_versions:
                draft.base_versions[op["boundary_id"]] = boundary.version
                draft.affected_boundaries.append(op["boundary_id"])
            draft.ops.append(op)
            # Any edit invalidates an earlier preview/approval round.
            draft.preview = draft.preview_hash = draft.preview_base = None
            draft.approvals.clear()
            return self._render_draft(draft)

    def preview_draft(self, draft_id: str) -> Dict[str, Any]:
        with self._lock:
            draft = self._get_draft(draft_id)
            self._ensure_open(draft)
            if not draft.ops:
                raise ValidationError("draft has no operations to preview")
            rebased, drift_notes = self._rebase_to_current(draft)
            try:
                preview = self._build_preview(draft)
            except geometry.GeometryConflict as exc:
                raise ConflictError(str(exc)) from exc
            preview["rebased"] = rebased
            preview["drift_notes"] = drift_notes
            content_hash = self._content_hash(draft)
            draft.preview = preview
            draft.preview_hash = content_hash
            draft.preview_base = dict(draft.base_versions)
            # A new preview always starts a fresh approval round.
            draft.approvals.clear()
            preview["content_hash"] = content_hash
            preview["required_approving_sites"] = self._required_approvers(draft)
            preview["approvals"] = []
            return preview

    def approve_draft(self, draft_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            draft = self._get_draft(draft_id)
            self._ensure_open(draft)
            if not draft.preview_hash:
                raise ValidationError("preview the draft before approving it")
            site_id = payload.get("site_id")
            required = self._required_approvers(draft)
            if site_id not in required:
                raise ValidationError(
                    f"site {site_id} is not an approving party; required: {sorted(required)}"
                )
            digest = payload.get("content_hash", draft.preview_hash)
            if digest != draft.preview_hash:
                raise ConflictError(
                    "approval targets an outdated preview; re-preview and re-approve"
                )
            draft.approvals[site_id] = {
                "site_id": site_id,
                "editor": str(payload.get("editor", draft.editor)),
                "content_hash": digest,
            }
            return self._render_draft(draft)

    def publish_draft(self, draft_id: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        payload = payload or {}
        with self._lock:
            draft = self._get_draft(draft_id)
            self._ensure_open(draft)
            if not draft.preview_hash:
                raise ValidationError("preview the draft before publishing")
            for boundary_id, base_version in draft.preview_base.items():
                current = self._state.boundaries[boundary_id].version
                if current != base_version:
                    raise ConflictError(
                        f"boundary {boundary_id} changed (v{base_version} -> v{current}) "
                        "after the last preview; call preview again instead of guessing"
                    )
            required = set(self._required_approvers(draft))
            given = set(draft.approvals)
            missing = sorted(required - given)
            if missing:
                raise ValidationError(
                    f"missing approval from sites {missing} for content {draft.preview_hash}"
                )
            if any(a["content_hash"] != draft.preview_hash for a in draft.approvals.values()):
                raise ConflictError("an approval references stale content; re-approve")

            new_entrances: List[Entrance] = []

            def mutate() -> None:
                try:
                    applied = self._apply_ops(draft.ops)
                except geometry.GeometryConflict as exc:
                    raise ConflictError(str(exc)) from exc
                working_boundaries = applied["boundaries"]
                geometry_bids = {bid for bid, _ in applied["geometry_boundaries"]}

                # Promote working boundaries and carry every existing entrance
                # anchor along with its exact remapped position.
                for bid, working in working_boundaries.items():
                    existing = applied["existing_by_boundary"].get(bid, [])
                    remapped = applied["anchors"][bid]
                    for entrance, new_anchor in zip(existing, remapped[: len(existing)]):
                        live = self._state.entrances[entrance.id]
                        live.anchor = new_anchor
                    self._state.boundaries[bid] = working

                for boundary_id in geometry_bids:
                    from_version = self._state.boundaries[boundary_id].version
                    self._state.boundaries[boundary_id].version = from_version + 1
                    self._state.changes[boundary_id].append(
                        {
                            "kind": "geometry",
                            "editor": draft.editor,
                            "draft_id": draft.id,
                            "from_version": from_version,
                            "to_version": from_version + 1,
                        }
                    )
                for record in applied["new_entrances"]:
                    entrance = Entrance(
                        id=self._new_entrance_id(),
                        site_id=record["site_id"],
                        boundary_id=record["boundary_id"],
                        anchor=record["anchor"],
                        label=record["label"],
                        features=record["features"],
                        annotated_side=record["annotated_side"],
                        annotated_version=record["annotated_version"],
                        added_publication=0,
                    )
                    new_entrances.append(entrance)
                    self._state.entrances[entrance.id] = entrance
                    boundary_id = entrance.boundary_id
                    if boundary_id in geometry_bids:
                        # Geometry change in the same publish already advanced
                        # the version; the entrance rides along that revision.
                        from_version = self._state.changes[boundary_id][-1]["from_version"]
                        to_version = self._state.boundaries[boundary_id].version
                    else:
                        from_version = self._state.boundaries[boundary_id].version
                        to_version = from_version + 1
                        self._state.boundaries[boundary_id].version = to_version
                    self._state.changes[boundary_id].append(
                        {
                            "kind": "entrance",
                            "editor": draft.editor,
                            "draft_id": draft.id,
                            "entrance_id": entrance.id,
                            "from_version": from_version,
                            "to_version": to_version,
                        }
                    )

            result = self._commit(
                editor=payload.get("editor", draft.editor),
                summary=f"publish draft {draft.id}: {draft.description}",
                kind="draft",
                mutate=mutate,
            )
            pub_no = result["publication"]
            for entrance in new_entrances:
                entrance.added_publication = pub_no
            draft.status = "published"
            draft.publication = pub_no
            result["draft_id"] = draft.id
            result["new_entrance_ids"] = [e.id for e in new_entrances]
            return result

    # ------------------------------------------------------------------
    # Read model
    # ------------------------------------------------------------------

    def read_current_map(self) -> Dict[str, Any]:
        with self._lock:
            return self._render_map(self._snapshot(), latest=len(self._state.publications))
    def read_publication(self, number: int) -> Dict[str, Any]:
        with self._lock:
            snapshot = self._snapshot_at(number)
            return self._render_map(snapshot, latest=number)

    def read_sites(self) -> Dict[str, Any]:
        with self._lock:
            return {"sites": [self._render_site(s) for s in self._state.sites.values()]}

    def read_entrances(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "entrances": [
                    self._render_entrance(e, self._state.boundaries[e.boundary_id])
                    for e in self._state.entrances.values()
                ]
            }

    def list_publications(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "publications": [
                    {"number": p["number"], "summary": p["summary"], "kind": p["kind"], "editor": p["editor"]}
                    for p in self._state.publications
                ]
            }

    def get_draft(self, draft_id: str) -> Dict[str, Any]:
        with self._lock:
            return self._render_draft(self._get_draft(draft_id))

    # ------------------------------------------------------------------
    # Internal: op parsing
    # ------------------------------------------------------------------

    def _parse_op(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        kind = payload.get("op")
        boundary_id = payload.get("boundary_id")
        if boundary_id not in self._state.boundaries:
            raise NotFoundError(f"boundary {boundary_id} does not exist")
        boundary = self._state.boundaries[boundary_id]
        view_side = payload.get("view_side", "a")
        if view_side not in ("a", "b"):
            raise ValidationError("view_side must be 'a' or 'b'")
        op: Dict[str, Any] = {"op": kind, "boundary_id": boundary_id, "view_side": view_side}

        if kind == "subdivide":
            segment = self._int(payload, "segment")
            canonical = boundary.canonical_segment_index(segment, view_side)
            point = parse_point(payload.get("point"), "point")
            endpoints = (
                boundary.vertices[canonical].as_tuple(),
                boundary.vertices[canonical + 1].as_tuple(),
            )
            geometry.check_strictly_between(endpoints[0], endpoints[1], point)
            op.update(
                {
                    "segment": canonical,
                    "endpoints": endpoints,
                    "point": point,
                    "new_vertex_id": self._new_vertex_id(),
                }
            )
        elif kind == "delete_vertex":
            index = self._int(payload, "vertex_index")
            canonical_index = index if view_side == "a" else len(boundary.vertices) - 1 - index
            if canonical_index <= 0 or canonical_index >= len(boundary.vertices) - 1:
                raise geometry.GeometryError("only interior vertices can be deleted")
            victim = boundary.vertices[canonical_index].as_tuple()
            op.update(
                {
                    "vertex_index": canonical_index,
                    "coord": victim,
                    "neighbours": (
                        boundary.vertices[canonical_index - 1].as_tuple(),
                        boundary.vertices[canonical_index + 1].as_tuple(),
                    ),
                }
            )
        elif kind == "move_polyline":
            correspondence_raw = payload.get("correspondence")
            if not isinstance(correspondence_raw, list) or not correspondence_raw:
                raise ValidationError("correspondence must be a non-empty old->new point list")
            correspondence = []
            for pair in correspondence_raw:
                if not isinstance(pair, list) or len(pair) != 2:
                    raise ValidationError("each correspondence entry must be [old, new]")
                correspondence.append(
                    (parse_point(pair[0], "old"), parse_point(pair[1], "new"))
                )
            # Freeze the explicit old->new mapping.  Length, membership and
            # order against the then-current polyline are enforced at apply
            # time (preview/publish), when competing changes can be reported
            # as an explicit conflict instead of rejected up front.
            op["correspondence"] = correspondence
            op["expected_vertex_count"] = len(boundary.vertices)
        elif kind == "add_entrance":
            segment = self._int(payload, "segment")
            canonical = boundary.canonical_segment_index(segment, view_side)
            t = as_rational(payload.get("t"), "t")
            if not ZERO <= t <= ONE:
                raise ValidationError("t must lie in [0, 1]")
            if view_side == "b":
                t = ONE - t
            endpoints = (
                boundary.vertices[canonical].as_tuple(),
                boundary.vertices[canonical + 1].as_tuple(),
            )
            site_id = payload.get("site_id")
            if site_id not in (boundary.site_a, boundary.site_b):
                raise ValidationError("entrance owner must be one of the boundary's sites")
            label = str(payload.get("label", "entrance"))
            features = payload.get("features", {})
            if not isinstance(features, dict):
                raise ValidationError("features must be an object")
            op.update(
                {
                    "site_id": site_id,
                    "segment": canonical,
                    "endpoints": endpoints,
                    "t": t,
                    "label": label,
                    "features": features,
                    "annotated_version": boundary.version,
                }
            )
        else:
            raise ValidationError(f"unknown op {kind!r}")
        return op

    @staticmethod
    def _int(payload: Dict[str, Any], key: str) -> int:
        value = payload.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValidationError(f"{key} must be an integer index")
        return value

    # ------------------------------------------------------------------
    # Internal: tracing / rebase against competing publications
    # ------------------------------------------------------------------

    def _rebase_to_current(self, draft: Draft) -> Tuple[bool, List[str]]:
        notes: List[str] = []
        rebased = False
        for boundary_id, base_version in list(draft.base_versions.items()):
            boundary = self._state.boundaries[boundary_id]
            if boundary.version == base_version:
                continue
            history = self._state.changes.get(boundary_id, [])
            # Every change recorded after the version this draft was based on.
            competing = [c for c in history if c["from_version"] >= base_version]
            geometry_competing = [c for c in competing if c["kind"] == "geometry"]
            if not geometry_competing:
                notes.append(
                    f"boundary {boundary_id}: another editor only added entrances "
                    f"(v{base_version} -> v{boundary.version}); references stay valid"
                )
            else:
                missing = self._untraceable_references(draft, boundary)
                if missing:
                    rendered = ", ".join(
                        f"({format_rational(p[0])}, {format_rational(p[1])})" for p in missing
                    )
                    raise ConflictError(
                        "competing draft replaced boundary "
                        f"{boundary_id} (v{base_version} -> v{boundary.version}); "
                        f"old references {rendered} cannot be traced to a unique current "
                        "vertex/segment — resolve the conflict manually instead of guessing"
                    )
                notes.append(
                    f"boundary {boundary_id}: competing geometry change v{base_version} -> "
                    f"v{boundary.version} keeps every referenced vertex; indices remapped"
                )
            draft.base_versions[boundary_id] = boundary.version
            rebased = True
        return rebased, notes

    def _untraceable_references(self, draft: Draft, boundary: Boundary) -> List[Point]:
        current = boundary.point_index()
        referenced: List[Point] = []
        for op in draft.ops:
            if op["boundary_id"] != boundary.id:
                continue
            if op["op"] in ("subdivide", "add_entrance", "delete_vertex"):
                referenced.extend(op["endpoints"])
                if op["op"] == "delete_vertex":
                    referenced.append(op["coord"])
                    referenced.extend(op["neighbours"])
            elif op["op"] == "move_polyline":
                referenced.extend(old for old, _ in op["correspondence"])
        missing = []
        for point in referenced:
            if point not in current:
                missing.append(point)
        # Segment references must remain consecutive to keep one explanation.
        for op in draft.ops:
            if op["boundary_id"] != boundary.id or op["op"] not in (
                "subdivide",
                "add_entrance",
            ):
                continue
            p, q = op["endpoints"]
            i, j = current.get(p), current.get(q)
            if i is not None and j is not None and j != i + 1:
                missing.append(q)
        # De-duplicate while preserving order.
        seen = set()
        unique = []
        for point in missing:
            if point not in seen:
                seen.add(point)
                unique.append(point)
        return unique

    # ------------------------------------------------------------------
    # Internal: applying ops (preview and publish share one engine)
    # ------------------------------------------------------------------

    def _apply_ops(self, ops: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
        affected = {op["boundary_id"] for op in ops}
        boundaries = {bid: copy.deepcopy(self._state.boundaries[bid]) for bid in affected}
        anchors: Dict[str, List[Anchor]] = {bid: [] for bid in boundaries}
        existing_by_boundary: Dict[str, List[Entrance]] = {}
        for entrance in self._state.entrances.values():
            if entrance.boundary_id in boundaries:
                anchors[entrance.boundary_id].append(copy.deepcopy(entrance.anchor))
                existing_by_boundary.setdefault(entrance.boundary_id, []).append(entrance)
        new_records: List[Dict[str, Any]] = []
        geometry_boundaries = set()

        for op in ops:
            boundary = boundaries[op["boundary_id"]]
            boundary_anchors = anchors[boundary.id]
            if op["op"] == "subdivide":
                segment = self._resolve_segment(boundary, op["endpoints"])
                geometry.subdivide(
                    boundary, segment, op["point"], op["new_vertex_id"], boundary_anchors
                )
                geometry_boundaries.add(boundary.id)
            elif op["op"] == "delete_vertex":
                index = boundary.point_index().get(op["coord"])
                if index is None:
                    coord = op["coord"]
                    raise ConflictError(
                        f"vertex ({format_rational(coord[0])}, {format_rational(coord[1])}) on "
                        f"boundary {boundary.id} no longer exists; "
                        "conflict must be explained, not guessed"
                    )
                working_entrances = self._working_entrance_records(
                    existing_by_boundary, new_records
                )
                # Cross-boundary usage (junctions and every public endpoint)
                # comes from the full live set; geometry being edited in this
                # same draft is read from the working copy.
                reference_boundaries = list(self._state.boundaries.values())
                for bid, working in boundaries.items():
                    reference_boundaries = [
                        working if b.id == bid else b for b in reference_boundaries
                    ]
                protected = geometry.protected_points(
                    reference_boundaries, working_entrances
                )
                geometry.delete_collinear_vertex(
                    boundary, index, boundary_anchors, protected_coordinates=protected
                )
                geometry_boundaries.add(boundary.id)
            elif op["op"] == "move_polyline":
                geometry.move_polyline(boundary, op["correspondence"], boundary_anchors)
                geometry_boundaries.add(boundary.id)
            elif op["op"] == "add_entrance":
                segment = self._resolve_segment(boundary, op["endpoints"])
                anchor = Anchor(segment=segment, t=op["t"], side=op["view_side"])
                boundary_anchors.append(anchor)
                new_records.append(
                    {
                        "boundary_id": boundary.id,
                        "site_id": op["site_id"],
                        "anchor": anchor,
                        "label": op["label"],
                        "features": op["features"],
                        "annotated_side": op["view_side"],
                        "annotated_version": op["annotated_version"],
                    }
                )
            else:  # pragma: no cover - guarded at parse time
                raise ValidationError(f"unknown op {op['op']!r}")

        return {
            "boundaries": boundaries,
            "anchors": anchors,
            "existing_by_boundary": existing_by_boundary,
            "new_entrances": new_records,
            "geometry_boundaries": sorted((bid, True) for bid in geometry_boundaries),
        }

    @staticmethod
    def _resolve_segment(boundary: Boundary, endpoints: Tuple[Point, Point]) -> int:
        index = boundary.point_index()
        i, j = index.get(endpoints[0]), index.get(endpoints[1])
        if i is None or j is None or j != i + 1:
            raise ConflictError(
                "referenced segment cannot be uniquely traced on the current polyline"
            )
        return i

    def _working_entrance_records(
        self,
        existing: Dict[str, List[Entrance]],
        new_records: List[Dict[str, Any]],
    ) -> List["EntranceLike"]:
        """Entrances as they exist inside the working copy, anchors included."""

        records: List["EntranceLike"] = []
        for entrances in existing.values():
            for entrance in entrances:
                records.append(EntranceLike(entrance.boundary_id, entrance.anchor))
        for record in new_records:
            records.append(EntranceLike(record["boundary_id"], record["anchor"]))
        return records

    def _build_preview(self, draft: Draft) -> Dict[str, Any]:
        applied = self._apply_ops(draft.ops)
        working = applied["boundaries"]
        geometry_bids = {bid for bid, _ in applied["geometry_boundaries"]}
        boundary_views = []
        for bid in draft.affected_boundaries:
            boundary = working[bid]
            anchor_list = applied["anchors"][bid]
            existing = applied["existing_by_boundary"].get(bid, [])
            touched = bid in geometry_bids or any(
                r["boundary_id"] == bid for r in applied["new_entrances"]
            )
            resulting_version = draft.base_versions[bid] + (1 if touched else 0)
            entrance_views = []
            for entrance, anchor in zip(existing, anchor_list[: len(existing)]):
                entrance_views.append(
                    self._entrance_view(entrance.id, entrance.site_id, entrance.label,
                                        entrance.features, entrance.annotated_side,
                                        entrance.annotated_version, boundary, anchor,
                                        status="existing")
                )
            for record in applied["new_entrances"]:
                if record["boundary_id"] != bid:
                    continue
                entrance_views.append(
                    self._entrance_view(
                        "(new)", record["site_id"], record["label"], record["features"],
                        record["annotated_side"], record["annotated_version"],
                        boundary, record["anchor"], status="new",
                    )
                )
            boundary_views.append(
                {
                    "boundary_id": bid,
                    "base_version": draft.base_versions[bid],
                    "resulting_version": resulting_version,
                    "a_side": {"site_id": boundary.site_a, "polyline": self._polyline_view(boundary, "a")},
                    "b_side": {"site_id": boundary.site_b, "polyline": self._polyline_view(boundary, "b")},
                    "entrances": entrance_views,
                }
            )
        return {
            "draft_id": draft.id,
            "boundaries": boundary_views,
            "is_geometry_draft": bool(geometry_bids),
        }

    # ------------------------------------------------------------------
    # Internal: rendering
    # ------------------------------------------------------------------

    def _polyline_view(self, boundary: Boundary, view_side: str) -> List[Dict[str, str]]:
        vertices = boundary.vertices if view_side == "a" else list(reversed(boundary.vertices))
        return [
            {"vertex": v.id, **format_point(v.as_tuple())} for v in vertices
        ]

    def _entrance_view(
        self, entrance_id, site_id, label, features, annotated_side,
        annotated_version, boundary: Boundary, anchor: Anchor, status: str,
    ) -> Dict[str, Any]:
        point = anchor.point_on(boundary)
        n = boundary.segment_count()
        viewed_segment = anchor.segment if anchor.side == "a" else n - 1 - anchor.segment
        viewed_t = anchor.t if anchor.side == "a" else ONE - anchor.t
        canonical_view = {
            "segment": anchor.segment,
            "t": format_rational(anchor.t),
        }
        return {
            "entrance_id": entrance_id,
            "status": status,
            "site_id": site_id,
            "boundary_id": boundary.id,
            "label": label,
            "features": features,
            "position": format_point(point),
            "annotated_from_side": annotated_side,
            "annotated_at_boundary_version": annotated_version,
            "anchor": {
                "canonical_a_side": canonical_view,
                "as_annotated": {
                    "side": anchor.side,
                    "segment": viewed_segment,
                    "t": format_rational(viewed_t),
                },
            },
        }

    def _render_entrance(self, entrance: Entrance, boundary: Boundary) -> Dict[str, Any]:
        return self._entrance_view(
            entrance.id, entrance.site_id, entrance.label, entrance.features,
            entrance.annotated_side, entrance.annotated_version, boundary,
            entrance.anchor, status="published",
        )

    def _render_site(self, site: Site, state: Optional["_State"] = None) -> Dict[str, Any]:
        state = state or self._state
        boundaries = []
        for boundary in state.boundaries.values():
            if site.id not in (boundary.site_a, boundary.site_b):
                continue
            side = boundary.orientation_for(site.id)
            boundaries.append(
                {
                    "boundary_id": boundary.id,
                    "side": side,
                    "opposite_site": boundary.site_b if side == "a" else boundary.site_a,
                    "version": boundary.version,
                    "polyline": self._polyline_view(boundary, side),
                }
            )
        return {
            "site_id": site.id,
            "name": site.name,
            "public": site.public,
            "created_publication": site.created_publication,
            "boundaries": boundaries,
        }

    def _render_map(self, snapshot: "_State", latest: int) -> Dict[str, Any]:
        return {
            "publication": latest,
            "sites": [self._render_site(s, snapshot) for s in snapshot.sites.values()],
            "boundaries": [
                {
                    "boundary_id": b.id,
                    "site_a": b.site_a,
                    "site_b": b.site_b,
                    "version": b.version,
                    "polyline_a_side": self._polyline_view(b, "a"),
                    "polyline_b_side": self._polyline_view(b, "b"),
                }
                for b in snapshot.boundaries.values()
            ],
            "entrances": [
                self._entrance_view(
                    e.id, e.site_id, e.label, e.features, e.annotated_side,
                    e.annotated_version, snapshot.boundaries[e.boundary_id],
                    e.anchor, status="published",
                )
                for e in snapshot.entrances.values()
            ],
        }

    def _render_draft(self, draft: Draft) -> Dict[str, Any]:
        return {
            "draft_id": draft.id,
            "editor": draft.editor,
            "description": draft.description,
            "status": draft.status,
            "base_versions": dict(draft.base_versions),
            "affected_boundaries": list(draft.affected_boundaries),
            "operations": [self._render_op(op) for op in draft.ops],
            "preview": draft.preview,
            "content_hash": draft.preview_hash,
            "required_approving_sites": self._required_approvers(draft) if draft.ops else [],
            "approvals": list(draft.approvals.values()),
            "publication": draft.publication,
        }

    def _render_op(self, op: Dict[str, Any]) -> Dict[str, Any]:
        rendered = {k: v for k, v in op.items() if k not in ("endpoints", "neighbours", "new_vertex_id")}
        if "point" in op:
            rendered["point"] = format_point(op["point"])
        if "t" in op:
            rendered["t"] = format_rational(op["t"])
        if "correspondence" in op:
            rendered["correspondence"] = [
                [format_point(old), format_point(new)] for old, new in op["correspondence"]
            ]
        return rendered

    def _required_approvers(self, draft: Draft) -> List[str]:
        if any(op["op"] != "add_entrance" for op in draft.ops):
            sites = set()
            for bid in draft.affected_boundaries:
                boundary = self._state.boundaries[bid]
                sites.update((boundary.site_a, boundary.site_b))
            return sorted(sites)
        return sorted({op["site_id"] for op in draft.ops if op["op"] == "add_entrance"})

    def _content_hash(self, draft: Draft) -> str:
        canonical = json.dumps(
            {
                "ops": [self._render_op(op) for op in draft.ops],
                "base_versions": draft.base_versions,
            },
            sort_keys=True,
            ensure_ascii=False,
            default=str,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]

    # ------------------------------------------------------------------
    # Internal: commits, snapshots, ids
    # ------------------------------------------------------------------

    def _commit(self, editor: str, summary: str, kind: str, mutate=None) -> Dict[str, Any]:
        if mutate is not None:
            mutate()
        number = len(self._state.publications) + 1
        snapshot = self._snapshot()
        record = {
            "number": number,
            "summary": summary,
            "kind": kind,
            "editor": editor,
            "state": snapshot,
        }
        self._state.publications.append(record)
        return {
            "publication": number,
            "summary": summary,
            "kind": kind,
            "editor": editor,
        }

    def _snapshot(self) -> "_State":
        return _State(
            sites=copy.deepcopy(self._state.sites),
            boundaries=copy.deepcopy(self._state.boundaries),
            entrances=copy.deepcopy(self._state.entrances),
            changes=copy.deepcopy(self._state.changes),
        )

    def _snapshot_at(self, number: int) -> "_State":
        if number <= 0 or number > len(self._state.publications):
            raise NotFoundError(f"publication {number} does not exist")
        return copy.deepcopy(self._state.publications[number - 1]["state"])

    def _get_draft(self, draft_id: str) -> Draft:
        draft = self._state.drafts.get(draft_id)
        if draft is None:
            raise NotFoundError(f"draft {draft_id} does not exist")
        return draft

    @staticmethod
    def _ensure_open(draft: Draft) -> None:
        if draft.status != "open":
            raise ConflictError(f"draft {draft.id} is {draft.status} and cannot be modified")

    def _check_id(self, payload: Dict[str, Any], kind: str) -> str:
        given = payload.get("id")
        if given is not None:
            if not isinstance(given, str) or not given.strip():
                raise ValidationError("id must be a non-empty string")
            return given
        self._counters[kind] += 1
        return f"{kind[0]}-{self._counters[kind]}"

    def _new_vertex_id(self) -> str:
        self._counters["vertex"] += 1
        return f"v-{self._counters['vertex']}"

    def _new_entrance_id(self) -> str:
        self._counters["entrance"] += 1
        return f"e-{self._counters['entrance']}"


@dataclass
class EntranceLike:
    boundary_id: str
    anchor: Anchor
