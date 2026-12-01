"""HTTP transport for the accessibility-map editing/publishing service and
the wheelchair shuttle booking service.

Endpoints (JSON in/out; rational values accepted as integers, ``"p/q"``
strings, decimal strings or ``[p, q]`` pairs):

Map service:
    POST /sites
    POST /boundaries
    POST /drafts
    POST /drafts/{id}/ops
    POST /drafts/{id}/preview
    POST /drafts/{id}/approvals
    POST /drafts/{id}/publish
    GET  /drafts/{id}
    GET  /map
    GET  /map/publications/{n}
    GET  /sites
    GET  /entrances
    GET  /publications
    GET  /health

Booking service:
    POST   /trips
    GET    /trips
    GET    /trips/{id}
    GET    /trips/{id}/manifest
    POST   /orders
    GET    /orders
    GET    /orders/{id}
    POST   /orders/{id}/cancel
    POST   /closures
    GET    /closures
    GET    /closures/{id}
    DELETE /closures/{id}

Operations handover / driver reports / finance batches:
    POST /handovers                        freeze the day's confirmed roster + fares
    GET  /handovers                        list handovers
    GET  /handovers/{day}                  handover terms and full roster
    GET  /handovers/{day}/roster           driver-facing roster with report state
    GET  /handovers/{day}/segment          read one segment report (query params)
    POST /handovers/{day}/reports          report a segment delivered / not
    POST /handovers/{day}/batches          close a batch ("batch_id" in body)
    GET  /handovers/{day}/batches          list the day's stored bills
    GET  /handovers/{day}/batches/{id}     re-read one stored bill
    GET  /batches                          list stored bills (optional filter)

Electric fleet scheduling (EV assignment + yard charging):
    POST   /fleet/vehicles                 register a day's vehicle (slot support,
                                           battery cap, midnight charge)
    GET    /fleet/vehicles?operating_day=  list the day's vehicles
    POST   /fleet/chargers                 register a day's yard charger
    GET    /fleet/chargers?operating_day= list chargers (with active blocks)
    POST   /fleet/blocks                   register a charger downtime window
    GET    /fleet/blocks                   list active blocks (day/charger filters)
    GET    /fleet/blocks/{id}              read one block
    DELETE /fleet/blocks/{id}              revoke a block (idempotent)
    POST   /fleet/plans                    submit/replace/clear a numbered plan
                                           (operating_day, plan_no, version, trips)
    GET    /fleet/plans?operating_day=      list plans (optionally for one day)
    GET    /fleet/plans/{day}/{plan_no}    read one plan with assignments + charges
"""

from __future__ import annotations

import json
from fractions import Fraction
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Optional
from urllib.parse import parse_qs, urlparse

from .booking import BookingService
from .fleet import FleetService
from .service import ConflictError, MapService, NotFoundError, ValidationError
from .settlement import SettlementService
from .geometry import GeometryConflict, GeometryError


class _ExactEncoder(json.JSONEncoder):
    def default(self, o: Any) -> Any:
        if isinstance(o, Fraction):
            if o.denominator == 1:
                return str(o.numerator)
            return f"{o.numerator}/{o.denominator}"
        if isinstance(o, (set, tuple)):
            return list(o)
        return super().default(o)


def _dumps(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False, cls=_ExactEncoder, indent=2).encode("utf-8")


def first_query(query: Dict[str, list], name: str) -> Optional[str]:
    values = query.get(name)
    return values[0] if values else None


class Handler(BaseHTTPRequestHandler):
    service: MapService = None  # type: ignore[assignment]
    booking: BookingService = None  # type: ignore[assignment]
    settlement: SettlementService = None  # type: ignore[assignment]
    fleet: FleetService = None  # type: ignore[assignment]

    server_version = "AccessibilityMap/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:  # quiet by default
        if getattr(self.server, "verbose", False):
            super().log_message(fmt, *args)

    # ------------------------------------------------------------------
    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)
        if path.startswith("/map/publications/"):
            number_text = path.rsplit("/", 1)[1]
            try:
                number = int(number_text)
            except ValueError:
                self._error(404, "not_found", f"unknown publication {number_text!r}")
                return
            self._invoke(lambda: self.service.read_publication(number))
            return
        if path.startswith("/drafts/") and len(path.split("/")) == 3:
            draft_id = path.split("/")[2]
            self._invoke(lambda: self.service.get_draft(draft_id))
            return
        if path.startswith("/trips/"):
            parts = path.split("/")
            # ['', 'trips', id] or ['', 'trips', id, 'manifest']
            if len(parts) == 4 and parts[3] == "manifest":
                trip_id = parts[2]
                self._invoke(lambda: self.booking.get_manifest(trip_id))
                return
            if len(parts) == 3:
                trip_id = parts[2]
                self._invoke(lambda: self.booking.render_trip(trip_id))
                return
        if path.startswith("/orders/") and len(path.split("/")) == 3:
            order_id = path.split("/")[2]
            self._invoke(lambda: self.booking.get_order(order_id))
            return
        if path.startswith("/closures/") and len(path.split("/")) == 3:
            closure_id = path.split("/")[2]
            self._invoke(lambda: self.booking.get_closure(closure_id))
            return
        if path.startswith("/handovers/"):
            self._get_handover_route(path, query)
            return
        if path.startswith("/fleet/"):
            self._get_fleet_route(path, query)
            return
        if path.startswith("/batches/") and len(path.split("/")) == 3:
            operating_day = path.split("/")[2]
            self._invoke(lambda: self.settlement.list_batches(operating_day))
            return
        route = self._get_routes(query).get(path)
        if route is None:
            if path == "/roster" or path == "/reports":
                day = first_query(query, "operating_day") or first_query(query, "day")
                if path == "/roster" and day:
                    self._invoke(lambda: self.settlement.get_roster(day))
                    return
                if day and path == "/reports":
                    payload = {k: v[0] for k, v in query.items() if v}
                    self._invoke(
                        lambda: self.settlement.get_segment_report(day, payload)
                    )
                    return
            if path.startswith("/operating-days/"):
                parts = path.split("/")
                if len(parts) == 4 and parts[3] in (
                    "handover", "roster", "segments", "manifest"
                ):
                    day = parts[2]
                    if parts[3] == "handover":
                        self._invoke(lambda: self.settlement.get_handover(day))
                    else:
                        self._invoke(lambda: self.settlement.get_roster(day))
                    return
            self._error(404, "not_found", f"no route for GET {path}")
            return
        self._invoke(lambda: route())

    def _get_handover_route(self, path: str, query: Dict[str, list]) -> None:
        """GET /handovers, /handovers/{day}, /roster, /segment, /batches/{id}."""

        parts = path.split("/")
        # ['', 'handovers'] / ['', 'handovers', day] /
        # ['', 'handovers', day, 'roster'|'batches'|'segment'] /
        # ['', 'handovers', day, 'batches', batch_id]
        if len(parts) == 3:
            day = parts[2]
            self._invoke(lambda: self.settlement.get_handover(day))
            return
        if len(parts) == 4 and parts[3] in ("roster", "manifest", "segments"):
            day = parts[2]
            self._invoke(lambda: self.settlement.get_roster(day))
            return
        if len(parts) == 4 and parts[3] in ("batches", "bills"):
            day = parts[2]
            self._invoke(lambda: self.settlement.list_batches(day))
            return
        if len(parts) == 4 and parts[3] in ("segment", "reports"):
            day = parts[2]
            payload = {
                key: values[0] for key, values in query.items() if values
            }
            self._invoke(lambda: self.settlement.get_segment_report(day, payload))
            return
        if len(parts) == 5 and parts[3] in ("batches", "bills"):
            day, batch_id = parts[2], parts[4]
            self._invoke(lambda: self.settlement.get_batch(day, batch_id))
            return
        self._error(404, "not_found", f"no route for GET {path}")

    def do_POST(self) -> None:
        path = urlparse(self.path).path.rstrip("/") or "/"
        route = self._post_routes().get(path)
        if route is None:
            # Parameterized POST routes.
            if path.startswith("/drafts/"):
                parts = path.split("/")
                # ['', 'drafts', id, action]
                if len(parts) == 4 and parts[3] in ("preview", "publish"):
                    draft_id = parts[2]
                    action = parts[3]
                    self._invoke(
                        lambda: (
                            self.service.preview_draft(draft_id)
                            if action == "preview"
                            else self.service.publish_draft(draft_id, self._body())
                        )
                    )
                    return
                if len(parts) == 4 and parts[3] in ("ops", "approvals"):
                    draft_id, sub = parts[2], parts[3]
                    body = self._body()
                    self._invoke(
                        lambda: (
                            self.service.add_operation(draft_id, body)
                            if sub == "ops"
                            else self.service.approve_draft(draft_id, body)
                        )
                    )
                    return
            if path.startswith("/orders/"):
                parts = path.split("/")
                if len(parts) == 4 and parts[3] == "cancel":
                    order_id = parts[2]
                    self._invoke(lambda: self.booking.cancel_order(order_id))
                    return
            if path.startswith("/handovers/"):
                parts = path.split("/")
                # ['', 'handovers', day, 'reports' | 'batches' | 'close']
                if len(parts) == 4:
                    day, action = parts[2], parts[3]
                    body = self._body()
                    if action == "reports":
                        self._invoke(
                            lambda: self.settlement.report_segment(day, body)
                        )
                        return
                    if action in ("batches", "close", "bills"):
                        def close_batch(body=body, day=day):
                            batch_id = self._batch_id(body)
                            return self.settlement.close_batch_for(day, batch_id)

                        self._invoke(close_batch)
                        return
            self._error(404, "not_found", f"no route for POST {path}")
            return
        self._invoke(lambda: route(self._body()))

    @staticmethod
    def _batch_id(body: Dict[str, Any]) -> str:
        for key in ("batch_id", "batch_no", "batch", "id"):
            value = body.get(key)
            if isinstance(value, str) and value.strip():
                return value
        raise ValidationError("batch_id must be a non-empty string")

    def do_DELETE(self) -> None:
        path = urlparse(self.path).path.rstrip("/") or "/"
        parts = path.split("/")
        if len(parts) == 3 and parts[1] == "closures":
            closure_id = parts[2]
            self._invoke(lambda: self.booking.revoke_closure(closure_id))
            return
        # /fleet/blocks/{id}
        if len(parts) == 4 and parts[1] == "fleet" and parts[2] == "blocks":
            block_id = parts[3]
            self._invoke(lambda: self.fleet.revoke_block(block_id))
            return
        self._error(404, "not_found", f"no route for DELETE {path}")

    def _get_fleet_route(self, path: str, query: Dict[str, list]) -> None:
        """GET routes under /fleet: registries, blocks and plans."""

        parts = path.split("/")
        # ['', 'fleet', 'vehicles' | 'chargers' | 'blocks' | 'plans', ...]
        if len(parts) == 3:
            kind = parts[2]
            if kind == "vehicles":
                day = first_query(query, "operating_day")
                if day is None:
                    self._error(
                        422, "invalid_request",
                        "operating_day query parameter is required",
                    )
                    return
                self._invoke(lambda: self.fleet.list_vehicles(day))
                return
            if kind == "chargers":
                day = first_query(query, "operating_day")
                if day is None:
                    self._error(
                        422, "invalid_request",
                        "operating_day query parameter is required",
                    )
                    return
                self._invoke(lambda: self.fleet.list_chargers(day))
                return
            if kind == "blocks":
                self._invoke(
                    lambda: self.fleet.list_blocks(
                        first_query(query, "operating_day"),
                        first_query(query, "charger_id"),
                    )
                )
                return
            if kind in ("plans", "schedules"):
                self._invoke(
                    lambda: self.fleet.list_plans(
                        first_query(query, "operating_day")
                    )
                )
                return
        # /fleet/blocks/{id}
        if len(parts) == 4 and parts[2] == "blocks":
            block_id = parts[3]
            self._invoke(lambda: self.fleet.get_block(block_id))
            return
        # /fleet/plans/{operating_day}/{plan_no} (and /fleet/schedules/...)
        if len(parts) == 5 and parts[2] in ("plans", "schedules"):
            operating_day, plan_text = parts[3], parts[4]
            try:
                plan_no = int(plan_text)
            except ValueError:
                self._error(404, "not_found", f"unknown plan number {plan_text!r}")
                return
            self._invoke(lambda: self.fleet.get_plan(operating_day, plan_no))
            return
        self._error(404, "not_found", f"no route for GET {path}")

    # ------------------------------------------------------------------
    def _get_routes(self, query: Optional[Dict[str, list]] = None) -> Dict[str, Callable[[], Any]]:
        service = self.service
        booking = self.booking
        query = query or {}

        def first(name: str) -> Optional[str]:
            values = query.get(name)
            return values[0] if values else None

        return {
            "/health": lambda: {"status": "ok"},
            "/map": service.read_current_map,
            "/sites": service.read_sites,
            "/entrances": service.read_entrances,
            "/publications": service.list_publications,
            "/trips": lambda: booking.list_trips(first("operating_day")),
            "/orders": lambda: booking.list_orders(
                first("operating_day"), first("status")
            ),
            "/closures": lambda: booking.list_closures(
                first("operating_day"), first("entrance_id")
            ),
            "/handovers": lambda: self.settlement.list_handovers(
                first("operating_day")
            ),
            "/batches": lambda: self.settlement.list_batches(
                first("operating_day")
            ),
        }

    def _post_routes(self) -> Dict[str, Callable[[Dict[str, Any]], Any]]:
        return {
            "/sites": self.service.create_site,
            "/boundaries": self.service.create_boundary,
            "/drafts": self.service.create_draft,
            "/trips": self.booking.register_trip,
            "/orders": self.booking.place_order,
            "/closures": self.booking.register_closure,
            "/handovers": self.settlement.handover,
            "/fleet/vehicles": self.fleet.register_vehicle,
            "/fleet/chargers": self.fleet.register_charger,
            "/fleet/blocks": self.fleet.register_block,
            "/fleet/plans": self.fleet.submit_plan,
            "/fleet/schedules": self.fleet.submit_plan,
        }

    # ------------------------------------------------------------------
    def _body(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except json.JSONDecodeError as exc:
            raise ValidationError(f"invalid JSON body: {exc}") from exc
        if not isinstance(payload, dict):
            raise ValidationError("request body must be a JSON object")
        return payload

    def _invoke(self, action: Callable[[], Any]) -> None:
        try:
            result = action()
        except NotFoundError as exc:
            self._error(404, "not_found", str(exc))
        except ConflictError as exc:
            self._error(409, "conflict", str(exc))
        except GeometryConflict as exc:
            self._error(409, "conflict", str(exc))
        except (ValidationError, GeometryError, ValueError, KeyError) as exc:
            self._error(422, "invalid_request", str(exc))
        else:
            self._send(200, result)

    def _error(self, status: int, code: str, message: str) -> None:
        self._send(status, {"error": {"code": code, "message": message}})

    def _send(self, status: int, payload: Any) -> None:
        data = _dumps(payload)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def build_server(
    host: str = "127.0.0.1",
    port: int = 8080,
    verbose: bool = False,
    journal_path: Optional[str] = None,
) -> ThreadingHTTPServer:
    service = MapService()
    booking = BookingService(service, journal_path=journal_path)
    settlement = SettlementService(booking, journal_path=journal_path)
    fleet = FleetService(booking, journal_path=journal_path)
    server = ThreadingHTTPServer((host, port), Handler)
    Handler.service = service
    Handler.booking = booking
    Handler.settlement = settlement
    Handler.fleet = fleet
    server.verbose = verbose  # type: ignore[attr-defined]
    return server


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Accessibility map editing/publishing service")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument(
        "--journal",
        default="data/booking-events.jsonl",
        help=(
            "append-only booking event journal; booking state is rebuilt from "
            "it on restart (pass an empty string to run without persistence)"
        ),
    )
    args = parser.parse_args()
    journal_path = args.journal or None
    server = build_server(args.host, args.port, args.verbose, journal_path)
    print(f"accessibility-map service listening on http://{args.host}:{args.port}")
    if journal_path:
        print(f"booking event journal: {journal_path}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
