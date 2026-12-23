"""Shared plumbing for the VXC Motors systems: databases, the tool registry, permissions, audit.

Every system function is a *tool*: a plain Python function plus a JSON-schema spec that an
OpenAI-compatible tool-calling agent can use. Tools are registered with the @tool decorator:

    @tool("crm", "Search customers by name, email, phone or postcode.",
          query=Param("string", "free text"), limit=Param("integer", "max rows", default=10))
    def crm_search_customers(ctx, query, limit=10): ...

`ctx` (a Context) says who is calling (`ctx.actor`, a persona id), what time it is (`ctx.now`) and
gives access to the system's database (`ctx.rows`, `ctx.get`, `ctx.create`, `ctx.update`, ...). A tool
returns any JSON-serialisable value, or raises ToolError for a business-rule refusal the agent should
read and react to. `call()` has already checked access and the arguments (names, types, enums).
"""
from __future__ import annotations

import datetime as dt
import decimal
import inspect
import json
import math
import os
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import duckdb

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("VXC_DATA_DIR", ROOT / "data"))
DB_FILES = {"internal": "vxc.duckdb", "bmw_portal": "bmw_portal.duckdb"}

# Internal systems share one company database; the BMW portal is "external" and keeps its own.
SYSTEM_DB = {"crm": "internal", "dms": "internal", "workshop": "internal", "parts": "internal",
             "finance": "internal", "mail": "internal", "chat": "internal", "bmw_portal": "bmw_portal"}

# table -> (key column, id prefix, digits, what an agent calls it). ctx.create() makes the next id.
KEYS = {
    "customers": ("customer_id", "C-", 5, "customer"), "leads": ("lead_id", "L-", 5, "lead"),
    "test_drives": ("test_drive_id", "TD-", 5, "test drive"), "activities": ("activity_id", "A-", 6, "activity"),
    "vehicles": ("stock_no", "S-", 4, "vehicle"), "deals": ("deal_id", "D-", 5, "deal"),
    "approvals": ("approval_id", "AP-", 5, "approval"), "order_requests": ("request_id", "OR-", 5, "order request"),
    "invoices": ("invoice_no", "INV-", 5, "invoice"), "bookings": ("booking_id", "BK-", 5, "booking"),
    "job_cards": ("job_no", "J-", 5, "job card"), "job_lines": ("line_id", "JL-", 6, "job line"),
    "time_entries": ("entry_id", "T-", 6, "time entry"), "parts": ("part_no", "", 0, "part"),
    "parts_requests": ("request_id", "PR-", 5, "parts request"),
    "parts_movements": ("movement_id", "M-", 6, "movement"), "ledger": ("entry_id", "GL-", 7, "ledger entry"),
    "messages": ("msg_id", "MSG-", 6, "message"), "chat_messages": ("chat_id", "CH-", 5, "chat message"),
    "models": ("model_code", "", 0, "model code"), "car_orders": ("order_no", "BMW-CO-", 6, "car order"),
    "parts_catalog": ("part_no", "", 0, "BMW part"), "parts_orders": ("order_no", "BMW-PO-", 6, "parts order"),
    "warranty_claims": ("claim_no", "BMW-WC-", 6, "warranty claim"),
    "goodwill_requests": ("request_no", "BMW-GW-", 5, "goodwill request"),
    "tech_cases": ("case_no", "BMW-TC-", 5, "technical case"),
}

# People outside the company (customers, BMW staff, a recruiter) are agents too. They have an email
# address and nothing else: actor id "ext:<email>", and only these mail tools.
EXTERNAL_PREFIX = "ext:"
EXTERNAL_TOOLS = {"mail_inbox", "mail_read", "mail_send"}


class ToolError(Exception):
    """A refusal or validation failure. The message is shown to the agent as the tool result."""


@dataclass
class Param:
    type: str
    description: str
    default: Any = inspect.Parameter.empty
    enum: list | None = None
    items: dict | None = None

    def schema(self) -> dict:
        s = {"type": self.type, "description": self.description}
        if self.enum:
            s["enum"] = self.enum
        if self.items:
            s["items"] = self.items
        return s


@dataclass
class Tool:
    name: str
    system: str
    description: str
    params: dict[str, Param]
    fn: Callable
    writes: bool
    # Optional slow step run BEFORE the database lock is taken, e.g. asking another agent (an LLM call).
    # prepare(actor, args) -> value handed to the tool as ctx.prepared.
    prepare: Callable | None = None

    def spec(self) -> dict:
        required = [k for k, p in self.params.items() if p.default is inspect.Parameter.empty]
        return {"type": "function", "function": {
            "name": self.name, "description": f"[{self.system}] {self.description}",
            "parameters": {"type": "object",
                           "properties": {k: p.schema() for k, p in self.params.items()},
                           "required": required}}}


REGISTRY: dict[str, Tool] = {}


def tool(_system: str, _description: str, writes: bool = False, prepare: Callable | None = None, **params: Param):
    def deco(fn):
        REGISTRY[fn.__name__] = Tool(fn.__name__, _system, _description, params, fn, writes, prepare)
        return fn
    return deco


def now() -> dt.datetime:
    """Simulation clock: VXC_NOW (ISO timestamp) if set, else real UTC time (naive)."""
    fixed = os.environ.get("VXC_NOW")
    if fixed:
        return dt.datetime.fromisoformat(fixed)
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None, microsecond=0)


def jsonable(v):
    if isinstance(v, (dt.datetime, dt.date, dt.time)):
        return v.isoformat()
    if isinstance(v, decimal.Decimal):
        return float(v)
    if isinstance(v, dict):
        return {k: jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [jsonable(x) for x in v]
    return v


@dataclass
class Context:
    actor: str
    db: Any                     # duckdb cursor for the system's database
    now: dt.datetime = field(default_factory=now)
    persona: dict = field(default_factory=dict)
    prepared: Any = None        # what the tool's `prepare` step returned

    # ---- read
    def rows(self, sql: str, params: list | tuple | dict = ()) -> list[dict]:
        cur = self.db.execute(sql, params if isinstance(params, dict) else list(params))
        cols = [d[0] for d in cur.description]
        return [jsonable(dict(zip(cols, r))) for r in cur.fetchall()]

    def row(self, sql: str, params: list | tuple = ()) -> dict | None:
        r = self.rows(sql, params)
        return r[0] if r else None

    def scalar(self, sql: str, params: list | tuple = ()):
        r = self.db.execute(sql, list(params)).fetchone()
        return (float(r[0]) if isinstance(r[0], decimal.Decimal) else r[0]) if r else None

    def find(self, sql: str, filters: dict[str, Any], order: str, limit: int = 50) -> list[dict]:
        """Rows matching every filter that has a value: {"status = ?": status, "fuel = ?": None} -> status only."""
        used = {cond: v for cond, v in filters.items() if v is not None}
        where = " AND ".join(f"({c})" for c in used) or "TRUE"
        params = [v for cond, v in used.items() for _ in range(cond.count("?"))]
        return self.rows(f"{sql} WHERE {where} ORDER BY {order} LIMIT ?", [*params, max(1, limit)])

    def get(self, table: str, key: str) -> dict:
        """One row by its id, or a ToolError the agent can understand."""
        col, *_, label = KEYS[table]
        r = self.row(f"SELECT * FROM {table} WHERE {col} = ?", [key])
        if not r:
            raise ToolError(f"no {label} {key}")
        return r

    # ---- write
    def next_id(self, table: str, prefix: str | None = None) -> str:
        """Next sequential id like 'L-00042'."""
        col, default_prefix, width, _ = KEYS[table]
        prefix = prefix or default_prefix
        n = self.scalar(f"SELECT max(CAST(substr({col}, {len(prefix) + 1}) AS INTEGER)) FROM {table} "
                        f"WHERE {col} LIKE ?", [prefix + "%"]) or 0
        return f"{prefix}{n + 1:0{width}d}"

    def create(self, table: str, **row) -> str:
        """Insert a row by column name and return its id (the next free one, unless the row brings its own)."""
        col = KEYS[table][0]
        row = {col: row.get(col) or self.next_id(table), **{k: v for k, v in row.items() if k != col}}
        self.insert(table, **row)
        return row[col]

    def insert(self, table: str, **row):
        self.db.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                        list(row.values()))

    def update(self, table: str, key: str, **cols):
        self.db.execute(f"UPDATE {table} SET {', '.join(f'{c} = ?' for c in cols)} WHERE {KEYS[table][0]} = ?",
                        [*cols.values(), key])


class Store:
    """One DuckDB connection per database per process, serialised with a lock.

    DuckDB allows one writing process per file, so in a multi-agent run either all agents share
    this process (threads), or they call apps/server.py over HTTP.
    """
    _instances: dict[str, "Store"] = {}
    _lock = threading.Lock()

    def __init__(self, name: str):
        self.name = name
        self.path = DATA / DB_FILES[name]
        if not self.path.exists():
            from apps import seed  # build the seeded history on first use
            seed.build()
        self.con = duckdb.connect(str(self.path))
        self.lock = threading.RLock()

    @classmethod
    def get(cls, name: str) -> "Store":
        with cls._lock:
            s = cls._instances.get(name)
            if s is None or s.path != DATA / DB_FILES[name]:
                s = cls._instances[name] = Store(name)
            return s

    @contextmanager
    def context(self, actor: str, write: bool = False, **kw):
        """The database, locked, as a Context. With write=True everything inside is one transaction."""
        with self.lock:
            cur = self.con.cursor()
            try:
                if write:
                    cur.execute("BEGIN")
                yield Context(actor=actor, db=cur, **kw)
                if write:
                    cur.execute("COMMIT")
            except BaseException:
                if write:
                    cur.execute("ROLLBACK")
                raise
            finally:
                cur.close()

    @classmethod
    def close_all(cls):
        with cls._lock:
            for s in cls._instances.values():
                s.con.close()
            cls._instances.clear()


# ---------------------------------------------------------------- personas & permissions

_PERSONAS: dict[str, dict] | None = None


def personas() -> dict[str, dict]:
    """Persona frontmatter keyed by id, read from company/personas/*.md (the source of truth)."""
    global _PERSONAS
    if _PERSONAS is None:
        import yaml
        out = {}
        for p in sorted((ROOT / "company" / "personas").glob("*.md")):
            _, front, _ = p.read_text(encoding="utf-8").split("---", 2)
            meta = yaml.safe_load(front)
            out[meta["id"]] = meta
            if unknown := set(meta.get("systems", [])) - set(SYSTEM_DB):
                raise ValueError(f"{p.name}: unknown systems {sorted(unknown)}")
        _PERSONAS = out
    return _PERSONAS


def persona_by_email(email: str) -> dict | None:
    return next((p for p in personas().values() if p.get("email") == email), None)


def staff_id_for(who: str) -> str | None:
    """A colleague's id from their id, email or full name (agents use all three)."""
    who = (who or "").strip().lower()
    for pid, p in personas().items():
        if who in (pid, p["email"].lower(), p["name"].lower(), p["name"].lower().replace(" ", "-")):
            return pid
    return None


def external_actor(email: str) -> str:
    return EXTERNAL_PREFIX + email.strip().lower()


def profile(actor: str) -> dict | None:
    """Who is calling: a staff persona, or a minimal profile for an outside actor ("ext:<email>")."""
    if actor.startswith(EXTERNAL_PREFIX):
        email = actor[len(EXTERNAL_PREFIX):]
        if "@" not in email:
            return None
        return {"id": actor, "name": email, "email": email, "systems": ["mail"], "external": True}
    return personas().get(actor)


def allowed(p: dict, t: Tool) -> bool:
    return t.system in p.get("systems", []) and (not p.get("external") or t.name in EXTERNAL_TOOLS)


def specs_for(actor: str, service: str | None = None) -> list[dict]:
    """The tools `actor` may use (OpenAI format), optionally only those hosted by one service."""
    p = profile(actor)
    if p is None:
        raise KeyError(f"unknown user {actor}")
    return [t.spec() for t in REGISTRY.values() if allowed(p, t) and service in (None, SYSTEM_DB[t.system])]


_CASTS = {"integer": lambda v: int(float(v)), "number": float, "string": str,
          "boolean": lambda v: v if isinstance(v, bool) else {"true": True, "false": False}[str(v).lower()],
          "array": lambda v: json.loads(v) if isinstance(v, str) else list(v)}


def clean_args(t: Tool, args: dict) -> dict:
    """Check the arguments a model wrote against the tool's spec. Models send "5" for 5 and null for "not given"."""
    if unknown := set(args) - set(t.params):
        raise ToolError(f"unknown argument(s) {sorted(unknown)} for {t.name}")
    out, missing = {}, []
    for k, prm in t.params.items():
        v = args.get(k)
        if v is None or (v == "" and prm.type != "string") or (v == "" and prm.enum):
            if prm.default is inspect.Parameter.empty:
                missing.append(k)
            continue
        try:
            out[k] = _CASTS[prm.type](v)
        except (ValueError, TypeError, KeyError):
            raise ToolError(f"{k} must be a valid {prm.type}, got {v!r}") from None
        if prm.enum and out[k] not in prm.enum:
            raise ToolError(f"{k} must be one of {', '.join(prm.enum)}; got {v!r}")
        if prm.type in ("number", "integer") and not math.isfinite(out[k]):
            raise ToolError(f"{k} must be a finite number")
    if missing:
        raise ToolError(f"missing argument(s) {missing} for {t.name}")
    return out


def call(actor: str, name: str, args: dict | None = None) -> Any:
    """Run one tool as `actor`: check access and arguments, run it in a transaction, write the audit row.

    Returns JSON-ready data. Raises ToolError on refusals (also audited)."""
    args = dict(args or {})
    t, p = REGISTRY.get(name), profile(actor)
    if t is None:
        raise ToolError(f"unknown tool {name}")
    if p is None:
        raise ToolError(f"unknown user {actor}")
    store = Store.get(SYSTEM_DB[t.system])
    result, err = None, None
    try:
        if not allowed(p, t):
            raise ToolError(f"access denied: {name} is an internal VXC Motors tool" if p.get("external")
                            else f"access denied: {p['name']} has no {t.system} account")
        clean = clean_args(t, args)
        prepared = t.prepare(actor, clean) if t.prepare else None      # may be slow: not under the lock
        with store.context(actor, write=t.writes, persona=p, prepared=prepared) as ctx:
            result = jsonable(t.fn(ctx, **clean))
    except ToolError as e:
        err = str(e)
    except Exception as e:  # noqa: BLE001  (a bad date or id must reach the agent as text, not crash the service)
        err = f"{type(e).__name__}: {e}"
    with store.context(actor) as ctx:
        ctx.insert("portal_access_log" if t.system == "bmw_portal" else "audit_log",
                   occurred_at=ctx.now, actor=actor, system=t.system, tool=name, args=json.dumps(args, default=str),
                   ok=err is None, result_summary=err or json.dumps(result, default=str)[:300])
    if err is not None:
        raise ToolError(err)
    return result


def call_json(actor: str, name: str, args: dict | None = None) -> str:
    """Like call(), but always returns a JSON string (errors as {"error": ...}): what an agent sees."""
    try:
        return json.dumps(call(actor, name, args), default=str)
    except ToolError as e:
        return json.dumps({"error": str(e)})
