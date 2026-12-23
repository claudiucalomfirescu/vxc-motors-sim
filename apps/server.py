"""The enterprise applications as small HTTP services. Agents reach them ONLY through these endpoints.

    python -m apps.server                 # both services in one process (what the simulation starts)
    python -m apps.server internal        # VXC internal apps: CRM, DMS, Workshop, Parts, Finance, Mail, Chat  :8100
    python -m apps.server bmw_portal      # the external BMW Partner Portal                                    :8200

Endpoints (JSON):
    GET  /health
    GET  /apps                            the applications this service hosts and their tools
    GET  /tools?actor=<id>                tool specs (OpenAI format) that actor may use here
    POST /call  {"actor", "tool", "args"} run one tool as that actor -> result, or {"error": ...}
    GET  /events?mail_after=N&chat_after=M
                                          (internal only) new emails and chat messages since those
                                          sequence numbers: who sent what to whom, never the text.
                                          The simulation uses it as the "new message" notification.
    POST /clock {"now": "2026-10-27T09:10:00"}
                                          set the simulated time (the simulation owns the clock)

  for the simulation director only (apps/days.py):
    GET  /sim/customer?fuel=diesel&pick=7 (internal) a real CRM customer with a car, so a simulated caller is
                                          someone the staff can find
    POST /sim/overnight {"date"}          (internal) let the night pass: web leads, payments, customer and BMW
                                          emails, bookings carried over; the clock becomes that day, 07:45
    GET  /sim/open-work?date=             (internal) {staff_id: [{"kind", "id", "what"}]} waiting for each person
    GET  /sim/day-report?date=            (both) the day's results as flat numbers and short lists
    GET  /sim/overnight-feed?since=&until= (portal) BMW's side of a night, fetched by /sim/overnight

An actor is a staff persona id (tom-becker) or an outside party "ext:<email>" (customers, BMW staff),
who may only use the mail tools. There is no real authentication: local, simulated systems.
Each service owns one DuckDB file (one writer process per file), and every call is written to its
audit table (audit_log / portal_access_log).
"""
import argparse
import json
import os
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

from apps import bmw_portal, days, finance, tools  # noqa: F401  (tools registers the tools)
from apps.common import DATA, DB_FILES, REGISTRY, SYSTEM_DB, Store, call_json, now, specs_for


def _port(env, default):
    return urlparse(os.environ[env]).port if os.environ.get(env) else default


# The same variables tell agents where to call (agents/toolclient.py) and services where to listen.
PORTS = {"internal": _port("VXC_INTERNAL_URL", 8100), "bmw_portal": _port("VXC_PORTAL_URL", 8200)}

APP_NAMES = {"crm": "VXC CRM", "dms": "Dealer Management System", "workshop": "Workshop Planner",
             "parts": "Parts Inventory", "finance": "Finance & Payroll", "mail": "Email", "chat": "Team chat",
             "bmw_portal": "BMW Partner Portal"}


def apps_of(service):
    apps = {}
    for t in REGISTRY.values():
        if SYSTEM_DB[t.system] == service:
            apps.setdefault(t.system, {"name": APP_NAMES[t.system], "tools": []})["tools"].append(t.name)
    return apps


def events(mail_after=0, chat_after=0):
    """New mail and chat deliveries after the given sequence numbers (the numeric part of the ids)."""
    with Store.get("internal").context("director") as ctx:
        return {
            "mail": ctx.rows(
                "SELECT CAST(substr(msg_id, 5) AS INTEGER) AS seq, msg_id, from_addr AS \"from\", to_addr AS \"to\", cc, "
                "subject, sent_at, (SELECT min(first_name || ' ' || last_name) FROM customers c WHERE c.email = m.to_addr) "
                "AS to_customer FROM messages m WHERE seq > ? ORDER BY seq", [int(mail_after)]),
            "chat": ctx.rows(
                "SELECT CAST(substr(chat_id, 4) AS INTEGER) AS seq, chat_id, from_staff AS \"from\", to_staff AS \"to\", "
                "sent_at FROM chat_messages WHERE seq > ? ORDER BY seq", [int(chat_after)])}


def sim_customer(fuel=None, pick=7):
    """A real customer with a car from the CRM (deterministic pick), for the simulation director."""
    with Store.get("internal").context("director") as ctx:
        rows = ctx.find("SELECT customer_id, c.first_name || ' ' || c.last_name AS name, c.email, v.vin, "
                        "v.model || ' (' || v.reg || ')' AS car FROM customers c JOIN customer_vehicles v USING (customer_id)",
                        {"v.fuel = ?": fuel}, "customer_id, v.vin", 10_000)
    return (rows[int(pick)::13] or rows or [None])[0]


def tools_of(service, actor=""):
    return specs_for(actor, service)      # KeyError (unknown actor) -> 404


def day_report(service, date):
    if service == "bmw_portal":
        return bmw_portal.day_report(date)
    with Store.get("internal").context("director") as ctx:
        return finance.finance_day_report(ctx, date)


def overnight(date):
    """The night between today and `date`. BMW's part is asked from the portal service, like a real partner."""
    since = now().replace(hour=days.OPENING.hour, minute=days.OPENING.minute)
    query = urlencode({"since": since.isoformat(), "until": f"{date}T{days.OPENING}"})
    portal = os.environ.get("VXC_PORTAL_URL") or f"http://127.0.0.1:{PORTS['bmw_portal']}"
    with urllib.request.urlopen(f"{portal.rstrip('/')}/sim/overnight-feed?{query}", timeout=60) as r:
        out = days.overnight(date, json.loads(r.read()))
    os.environ["VXC_NOW"] = f"{date}T{days.OPENING}"
    return out


# GET path -> (services that answer it, function of the service and the query parameters)
ROUTES = {
    "/health": (("internal", "bmw_portal"), lambda service: {"ok": True, "service": service}),
    "/apps": (("internal", "bmw_portal"), apps_of),
    "/tools": (("internal", "bmw_portal"), tools_of),
    "/events": (("internal",), lambda service, **q: events(**q)),
    "/sim/customer": (("internal",), lambda service, **q: sim_customer(**q)),
    "/sim/open-work": (("internal",), lambda service, **q: days.open_work(**q)),
    "/sim/day-report": (("internal", "bmw_portal"), day_report),
    "/sim/overnight-feed": (("bmw_portal",), lambda service, **q: bmw_portal.overnight_feed(**q)),
}


def make_handler(service):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, payload):
            body = (payload if isinstance(payload, str) else json.dumps(payload, default=str)).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urlparse(self.path)
            services, fn = ROUTES.get(u.path, ((), None))
            if service not in services:
                return self._send(404, {"error": "not found"})
            try:
                self._send(200, fn(service, **{k: v[0] for k, v in parse_qs(u.query).items()}))
            except KeyError as e:
                self._send(404, {"error": str(e.args[0])})
            except (TypeError, ValueError) as e:     # a parameter this route does not have, or a bad value
                self._send(400, {"error": str(e)})

        def do_POST(self):
            path = urlparse(self.path).path
            try:
                req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            except json.JSONDecodeError:
                return self._send(400, {"error": "body must be JSON"})
            if path == "/clock":
                os.environ["VXC_NOW"] = str(req["now"])
                return self._send(200, {"now": os.environ["VXC_NOW"]})
            if path == "/sim/overnight" and service == "internal":
                try:
                    return self._send(200, overnight(str(req.get("date"))))
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
            if path != "/call":
                return self._send(404, {"error": "not found"})
            name = req.get("tool", "")
            if name not in REGISTRY or SYSTEM_DB[REGISTRY[name].system] != service:
                return self._send(404, {"error": f"tool {name} is not served by {service}"})
            self._send(200, call_json(req.get("actor", ""), name, req.get("args") or {}))

        def log_message(self, fmt, *args):
            pass

    return Handler


def serve(service, host="127.0.0.1", port=None):
    """Start one service in a background thread; returns the server (call .shutdown() to stop)."""
    Store.get(service)   # open (and seed if needed) before taking requests
    srv = ThreadingHTTPServer((host, port or PORTS[service]), make_handler(service))
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True, name=f"apps-{service}").start()
    return srv


def main():
    ap = argparse.ArgumentParser(description="Serve the VXC Motors applications over HTTP")
    ap.add_argument("service", nargs="?", choices=list(PORTS) + ["all"], default="all")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, help="only with a single service")
    a = ap.parse_args()
    services = list(PORTS) if a.service == "all" else [a.service]
    # Seeding writes both databases, so a fresh start must seed before the services open their files.
    if not all((DATA / f).exists() for f in DB_FILES.values()):
        from apps import seed
        seed.build(parquet=False)
    servers = [serve(s, a.host, a.port if len(services) == 1 else None) for s in services]
    for s, srv in zip(services, servers):
        print(f"{s:<10} http://{a.host}:{srv.server_address[1]}", flush=True)
    threading.Event().wait()


if __name__ == "__main__":
    main()
