"""BMW Partner Portal (simulated, *external*): BMW's side of the dealer relationship.

It has its own database (data/bmw_portal.duckdb) and knows nothing about VXC's internal systems.
Dealer staff log in with their own portal accounts (personal, never shared); the tools act as the
calling persona's portal user. Order progress is driven by the clock: a car order moves
confirmed -> in_production -> shipped -> delivered as weeks pass, parts arrive next morning.

Three tools need judgment, so an LLM agent on BMW's side answers them (agents/bmw.py): technical cases,
warranty claims and goodwill requests. Their `prepare` step asks the agent before the database is locked.
What BMW may never do is code here, not a prompt: see CLAIM_AGENT_LIMIT, GOODWILL_MAX_SHARE and
_claim_refusal(). With the agent off (VXC_BMW_AGENT=off) or unreachable, a fixed rule decides claims
after 3 days, and goodwill after 3 days at GOODWILL_DEFAULT_SHARE.
"""
import datetime as dt
import hashlib

from apps.common import Param, Store, ToolError, profile, tool
from apps.rules import WARRANTY_LABOUR_RATE

DEALER_NO = "GB-40712"
PORTAL_MAIL = "noreply@partner-portal.bmw.example"
DECISION_DAYS = 3             # how long BMW's back office takes when no agent answers
PAYMENT_DAYS = 14             # and to pay what it agreed
CLAIM_AGENT_LIMIT = 2500      # GBP; a larger claim is never approved automatically
GOODWILL_MAX_SHARE = 75       # % of a goodwill repair BMW can pay
GOODWILL_DEFAULT_SHARE = 30
VIN_CHARS = "ABCDEFGHJKLMNPRSTUVWXYZ0123456789"


def vin_for(order_no: str) -> str:
    h = hashlib.sha256(order_no.encode()).digest()
    return "WBA" + "".join(VIN_CHARS[b % len(VIN_CHARS)] for b in h[:14])


def car_order_timeline(ordered_at: dt.datetime, lead_weeks: int) -> dict:
    eta = (ordered_at + dt.timedelta(weeks=lead_weeks)).date()
    prod = ordered_at + dt.timedelta(weeks=max(1, lead_weeks - 3))
    return {"eta": eta, "production_start": prod, "ship_date": eta - dt.timedelta(days=10),
            "production_week": prod.strftime("%G-W%V")}


def car_status(ordered_at, lead_weeks, now) -> str:
    t = car_order_timeline(ordered_at, lead_weeks)
    if now.date() >= t["eta"]:
        return "delivered"
    if now.date() >= t["ship_date"]:
        return "shipped"
    if now >= t["production_start"]:
        return "in_production"
    return "confirmed"


def parts_eta(ordered_at: dt.datetime, kind: str) -> dt.datetime:
    """VOR: 16:00 the same day if ordered before 10:00, else next morning 07:30. Stock: next morning if before 15:00."""
    day = ordered_at.date()
    if kind == "vor":
        if ordered_at.hour < 10:
            return dt.datetime.combine(day, dt.time(16, 0))
        day += dt.timedelta(days=1)
    else:
        day += dt.timedelta(days=1 if ordered_at.hour < 15 else 2)
    while day.weekday() == 6:
        day += dt.timedelta(days=1)
    return dt.datetime.combine(day, dt.time(7, 30))


def fixed_claim_rule(claim_no: str, amount: float) -> tuple[str, str]:
    """BMW's decision when no agent makes one: large claims and one claim in ten are sent back."""
    if amount <= CLAIM_AGENT_LIMIT and int(hashlib.md5(claim_no.encode()).hexdigest(), 16) % 10:
        return "approved", "approved as claimed"
    return "rejected", "insufficient diagnostic evidence; resubmit with fault codes"


def refresh(ctx):
    """Advance orders, claims and requests to match the clock (BMW's back office, simulated)."""
    for o in ctx.rows("SELECT o.order_no, o.ordered_at, o.status, m.lead_time_weeks FROM car_orders o "
                      "JOIN models m USING (model_code) WHERE o.status NOT IN ('delivered','cancelled')"):
        s = car_status(dt.datetime.fromisoformat(o["ordered_at"]), o["lead_time_weeks"], ctx.now)
        if s != o["status"]:
            ctx.db.execute("UPDATE car_orders SET status = ?, vin = coalesce(vin, ?) WHERE order_no = ?",
                           [s, vin_for(o["order_no"]), o["order_no"]])
    ctx.db.execute("UPDATE parts_orders SET status = CASE WHEN eta <= $now THEN 'delivered' ELSE 'dispatched' END "
                   "WHERE status <> 'delivered' AND eta - INTERVAL 10 HOUR <= $now", {"now": ctx.now})
    wait = dt.timedelta(days=DECISION_DAYS)
    for table in ("warranty_claims", "goodwill_requests"):
        for c in ctx.rows(f"SELECT * FROM {table} WHERE status = 'submitted' AND submitted_at <= ?", [ctx.now - wait]):
            due = dt.datetime.fromisoformat(c["submitted_at"]) + wait
            if table == "warranty_claims":
                status, note = fixed_claim_rule(c["claim_no"], c["amount"])
                _decide_claim(ctx, c, status, note, due)
            else:
                _decide_goodwill(ctx, c["request_no"], c["amount"], GOODWILL_DEFAULT_SHARE, "standard contribution", due)


    ctx.db.execute("UPDATE warranty_claims SET status = 'paid' WHERE status = 'approved' AND decided_at <= ?",
                   [ctx.now - dt.timedelta(days=PAYMENT_DAYS)])


def _decide_claim(ctx, claim, status, note, when, by=None):
    ctx.update("warranty_claims", claim["claim_no"], status=status, decision_note=note, decided_at=when, decided_by=by)
    if status == "approved" and claim["recall_code"]:
        ctx.db.execute("UPDATE recall_vins SET completed_at = ? WHERE recall_code = ? AND vin = ? AND completed_at IS NULL",
                       [when, claim["recall_code"], claim["vin"]])


def _decide_goodwill(ctx, request_no, amount, share, note, when, by=None):
    """BMW pays `share` % (0 = declined), never more than GOODWILL_MAX_SHARE whatever the agent says."""
    share = min(max(float(share), 0), GOODWILL_MAX_SHARE)
    ctx.update("goodwill_requests", request_no, status="approved" if share else "declined", bmw_share_pct=share,
               bmw_amount=round(amount * share / 100, 2), decision_note=note, decided_at=when, decided_by=by)


def _user(ctx):
    u = ctx.row("SELECT * FROM portal_users WHERE email=? AND active", [ctx.persona.get("email")])
    if not u:
        raise ToolError("BMW Partner Portal: no active portal account for this user")
    ctx.db.execute("UPDATE portal_users SET last_login=? WHERE user_id=?", [ctx.now, u["user_id"]])
    refresh(ctx)
    return u


def _need(u, *roles):
    if u["portal_role"] not in roles + ("dealer_admin",):
        raise ToolError(f"BMW Partner Portal: your role '{u['portal_role']}' cannot do this (needs {' or '.join(roles)})")


@tool("bmw_portal", "BMW model catalogue: model codes, prices, dealer cost and factory lead time.",
      series=Param("string", "Filter, e.g. 'X3', 'i4', '3 Series'", default=None))
def bmw_list_models(ctx, series=None):
    _user(ctx)
    like = f"%{series.lower()}%" if series else None
    return ctx.rows("SELECT * FROM models WHERE $q IS NULL OR lower(series) LIKE $q OR lower(name) LIKE $q "
                    "ORDER BY base_price", {"q": like})


@tool("bmw_portal", "Place a new-car order with the BMW factory.", writes=True,
      model_code=Param("string", "Model code"), colour=Param("string", "Paint colour"),
      order_type=Param("string", "customer or stock", enum=["customer", "stock"]),
      dealer_ref=Param("string", "Your internal reference (order request id)", default=None),
      options=Param("array", "Option names", default=None, items={"type": "string"}))
def bmw_place_car_order(ctx, model_code, colour, order_type, dealer_ref=None, options=None):
    u = _user(ctx)
    _need(u, "sales_ordering")
    m = ctx.get("models", model_code)
    t = car_order_timeline(ctx.now, m["lead_time_weeks"])
    no = ctx.create("car_orders", dealer_no=DEALER_NO, model_code=model_code, colour=colour, options=options or [],
                    order_type=order_type, customer_ref=dealer_ref, ordered_by=u["user_id"], ordered_at=ctx.now,
                    status="confirmed", production_week=t["production_week"], eta=t["eta"], invoice_amount=m["dealer_cost"])
    return {"order_no": no, "model": m["name"], "status": "confirmed", "production_week": t["production_week"],
            "eta": t["eta"], "list_price": m["base_price"], "dealer_cost": m["dealer_cost"]}


@tool("bmw_portal", "Track car orders (status, production week, ETA, VIN once built).",
      status=Param("string", "Filter by status", default=None,
                   enum=["confirmed", "in_production", "shipped", "delivered", "cancelled"]),
      order_no=Param("string", "One order number", default=None))
def bmw_list_car_orders(ctx, status=None, order_no=None):
    _user(ctx)
    return ctx.find("SELECT o.order_no, m.name AS model, o.colour, o.order_type, o.customer_ref AS dealer_ref, o.status, "
                    "o.production_week, o.eta, o.vin, o.ordered_at FROM car_orders o JOIN models m USING (model_code)",
                    {"o.order_no = ?": order_no, "o.status = ?": status}, "o.eta DESC", 30)


@tool("bmw_portal", "Search BMW's parts catalogue with central warehouse availability.",
      query=Param("string", "Part number or description words"))
def bmw_search_parts(ctx, query):
    _user(ctx)
    sql, args = "SELECT * FROM parts_catalog WHERE TRUE", []
    for w in query.lower().split():
        sql += " AND (lower(description) LIKE ? OR lower(fits) LIKE ? OR replace(part_no,' ','') LIKE ?)"
        args += [f"%{w}%"] * 3
    return ctx.rows(sql + " LIMIT 25", args)


@tool("bmw_portal", "Order parts from BMW. kind=vor (vehicle off road, urgent) or stock (daily 15:00 order).",
      writes=True,
      lines=Param("array", "Parts to order", items={"type": "object", "properties": {
          "part_no": {"type": "string"}, "qty": {"type": "integer"}}, "required": ["part_no", "qty"]}),
      kind=Param("string", "vor or stock", enum=["vor", "stock"]),
      job_ref=Param("string", "Job card number for VOR orders", default=None))
def bmw_place_parts_order(ctx, lines, kind, job_ref=None):
    u = _user(ctx)
    _need(u, "parts_ordering", "aftersales")
    if kind == "vor" and not job_ref:
        raise ToolError("a VOR order needs the job card reference")
    if not lines:
        raise ToolError("no lines")
    no, total = ctx.next_id("parts_orders"), 0.0
    for ln in lines:
        if not isinstance(ln, dict) or not ln.get("part_no") or int(ln.get("qty") or 0) < 1:
            raise ToolError('each line needs a part_no and a qty of at least 1, e.g. {"part_no": "...", "qty": 2}')
        price, qty = ctx.get("parts_catalog", ln["part_no"])["dealer_price"], int(ln["qty"])
        ctx.insert("parts_order_lines", order_no=no, part_no=ln["part_no"], qty=qty, unit_price=price)
        total += price * qty
    eta, total = parts_eta(ctx.now, kind), round(total, 2)
    ctx.create("parts_orders", order_no=no, dealer_no=DEALER_NO, kind=kind, job_ref=job_ref, ordered_by=u["user_id"],
               ordered_at=ctx.now, status="confirmed", eta=eta, total=total)
    return {"order_no": no, "status": "confirmed", "eta": eta, "total": total}


@tool("bmw_portal", "Track parts orders and their lines.",
      status=Param("string", "Filter", default=None, enum=["confirmed", "dispatched", "delivered"]),
      order_no=Param("string", "One order", default=None))
def bmw_list_parts_orders(ctx, status=None, order_no=None):
    _user(ctx)
    orders = ctx.find("SELECT * FROM parts_orders", {"order_no = ?": order_no, "status = ?": status}, "ordered_at DESC", 20)
    for o in orders:
        o["lines"] = ctx.rows("SELECT l.part_no, c.description, l.qty, l.unit_price FROM parts_order_lines l "
                              "JOIN parts_catalog c USING (part_no) WHERE order_no=?", [o["order_no"]])
    return orders


@tool("bmw_portal", "Open recalls and technical campaigns for a VIN.", vin=Param("string", "VIN"))
def bmw_check_recalls(ctx, vin):
    _user(ctx)
    return ctx.rows("SELECT r.recall_code, r.title, r.remedy, r.labour_hours, v.completed_at FROM recall_vins v "
                    "JOIN recalls r USING (recall_code) WHERE v.vin=? ORDER BY r.issued_at", [vin])


@tool("bmw_portal", "Completion of each recall campaign for the cars your dealership looks after.")
def bmw_recall_status(ctx):
    _user(ctx)
    return ctx.rows("SELECT recall_code, r.title, count(*) AS affected, count(v.completed_at) AS completed, "
                    "round(100.0 * count(v.completed_at) / count(*), 1) AS completed_pct FROM recalls r "
                    "JOIN recall_vins v USING (recall_code) GROUP BY ALL ORDER BY recall_code")


@tool("bmw_portal", "Technical service bulletins (known faults and fixes), optionally for a model.",
      model=Param("string", "Model text, e.g. 'iX', 'G20'", default=None))
def bmw_list_bulletins(ctx, model=None):
    _user(ctx)
    like = f"%{model.lower()}%" if model else None
    return ctx.rows("SELECT * FROM bulletins WHERE $q IS NULL OR lower(models) LIKE $q OR lower(title) LIKE $q "
                    "ORDER BY issued_at DESC", {"q": like})


# ---------------------------------------------------------------- warranty and goodwill (decided by BMW's agents)

def _car_facts(ctx, vin):
    """What BMW's own systems say about a car: all the claims agent gets besides the dealer's text."""
    return {
        "warranty": ctx.row("SELECT model, warranty_until FROM warranty_register WHERE vin = ?", [vin]),
        "open_recalls_for_vin": ctx.rows("SELECT recall_code, r.title, r.remedy, r.labour_hours FROM recall_vins v JOIN "
                                         "recalls r USING (recall_code) WHERE v.vin = ? AND v.completed_at IS NULL", [vin]),
        "bulletins": ctx.rows("SELECT bulletin_no, title, models, symptom, fix FROM bulletins"),
        "earlier_claims_for_vin": ctx.rows("SELECT claim_no, job_ref, description, amount, status, decision_note FROM "
                                           "warranty_claims WHERE vin = ? ORDER BY submitted_at DESC LIMIT 5", [vin]),
        "today": ctx.now.date().isoformat()}


def _check_dealer_ref(approval_ref):
    if not approval_ref.upper().startswith("AP-"):
        raise ToolError("approval_ref must be the dealer's internal approval id (AP-...)")


def _claim_amount(args):
    if args["labour_hours"] < 0 or args["parts_amount"] < 0:
        raise ToolError("labour_hours and parts_amount cannot be negative")
    return round(args["labour_hours"] * WARRANTY_LABOUR_RATE + args["parts_amount"], 2)


def _claim_refusal(facts, amount, recall_code):
    """Decisions that need no judgment, so no agent is asked: (status, reason) or None."""
    if recall_code:
        if not any(r["recall_code"] == recall_code for r in facts["open_recalls_for_vin"]):
            return "rejected", f"recall {recall_code} is not open for this VIN"
    elif not facts["warranty"]:
        return "rejected", "this VIN is not on BMW's warranty register"
    elif facts["warranty"]["warranty_until"] < facts["today"]:
        return "rejected", (f"warranty ended on {facts['warranty']['warranty_until']}; "
                            "send a goodwill request (bmw_request_goodwill) instead")
    if amount > CLAIM_AGENT_LIMIT:
        return "more_info", f"claims over {CLAIM_AGENT_LIMIT:,} GBP need the full diagnostic report before BMW can decide"
    return None


def _check_new_claim(ctx, job_ref):
    if known := ctx.scalar("SELECT claim_no FROM warranty_claims WHERE job_ref = ? AND status NOT IN "
                           "('rejected', 'more_info')", [job_ref]):
        raise ToolError(f"a claim for {job_ref} already exists: {known}")


def _check_new_goodwill(ctx, job_ref):
    if known := ctx.scalar("SELECT request_no FROM goodwill_requests WHERE job_ref = ?", [job_ref]):
        raise ToolError(f"goodwill for {job_ref} was already requested: {known}")


def _facts_for(actor, vin, check_new=None, job_ref=None):
    """The checks every request to BMW starts with, then the facts, read before the slow agent call."""
    with Store.get("bmw_portal").context(actor, persona=profile(actor)) as ctx:
        _need(_user(ctx), "aftersales", "technician")
        if check_new:
            check_new(ctx, job_ref)
        return _car_facts(ctx, vin)


def _ask_claims_desk(actor, args):
    from agents import bmw       # imported here: only the portal service needs the LLM layer
    facts, amount = _facts_for(actor, args["vin"], _check_new_claim, args["job_ref"]), _claim_amount(args)
    _check_dealer_ref(args["approval_ref"])
    if refusal := _claim_refusal(facts, amount, args.get("recall_code")):
        return {"decision": refusal[0], "reason": refusal[1], "decided_by": "BMW portal check"}
    return bmw.warranty_decision(actor, {**args, "amount": amount}, facts)


@tool("bmw_portal", "Submit a warranty or recall claim to BMW (needs the dealer's internal approval reference). BMW's claims "
                    "desk usually decides within the call: approved, rejected, or more_info (submit again with the evidence).",
      writes=True, prepare=_ask_claims_desk, vin=Param("string", "VIN"), job_ref=Param("string", "Dealer job card number"),
      description=Param("string", "Fault, diagnosis (fault codes) and repair"),
      labour_hours=Param("number", "Labour hours"), parts_amount=Param("number", "Parts at dealer cost GBP"),
      approval_ref=Param("string", "Internal approval id from the aftersales manager"),
      recall_code=Param("string", "For recall work: the recall code", default=None))
def bmw_submit_warranty_claim(ctx, vin, job_ref, description, labour_hours, parts_amount, approval_ref, recall_code=None):
    u = _user(ctx)
    _check_new_claim(ctx, job_ref)       # again: another call may have come first while the agent was thinking
    amount = _claim_amount({"labour_hours": labour_hours, "parts_amount": parts_amount})
    no = ctx.create("warranty_claims", dealer_no=DEALER_NO, vin=vin, job_ref=job_ref, labour_hours=labour_hours,
                    description=f"{description} [dealer approval {approval_ref}]", parts_amount=parts_amount, amount=amount,
                    submitted_by=u["user_id"], submitted_at=ctx.now, status="submitted", recall_code=recall_code)
    d = ctx.prepared or {}
    if d.get("decision") not in ("approved", "rejected", "more_info"):
        return {"claim_no": no, "amount": amount, "status": "submitted", "decision_expected_in_days": DECISION_DAYS}
    _decide_claim(ctx, {"claim_no": no, "vin": vin, "recall_code": recall_code}, d["decision"], d.get("reason"), ctx.now,
                  d.get("decided_by"))
    return {"claim_no": no, "amount": amount, "status": d["decision"], "reason": d.get("reason"),
            "decided_by": d.get("decided_by")}


@tool("bmw_portal", "Warranty claims and their decisions.",
      status=Param("string", "Filter", default=None, enum=["submitted", "approved", "rejected", "more_info", "paid"]))
def bmw_list_warranty_claims(ctx, status=None):
    _user(ctx)
    return ctx.find("SELECT * FROM warranty_claims", {"status = ?": status}, "submitted_at DESC", 30)


def _ask_goodwill_desk(actor, args):
    from agents import bmw
    facts = _facts_for(actor, args["vin"], _check_new_goodwill, args["job_ref"])
    _check_dealer_ref(args["approval_ref"])
    if args["amount"] <= 0:
        raise ToolError("amount must be more than 0")
    if facts["warranty"] and facts["warranty"]["warranty_until"] >= facts["today"]:
        raise ToolError("this car is still under warranty: submit a warranty claim instead")
    return bmw.goodwill_decision(actor, args, {**facts, "max_bmw_share_pct": GOODWILL_MAX_SHARE})


@tool("bmw_portal", "Ask BMW to share the cost of a repair on a car that is out of warranty (goodwill). BMW's goodwill desk "
                    "answers with the share it pays. Needs the dealer's internal approval reference.",
      writes=True, prepare=_ask_goodwill_desk, vin=Param("string", "VIN"), job_ref=Param("string", "Dealer job card number"),
      amount=Param("number", "Cost of the repair, GBP"),
      reason=Param("string", "Fault, repair and why BMW should contribute (age, mileage, service history, known fault)"),
      approval_ref=Param("string", "Internal approval id from the aftersales manager"))
def bmw_request_goodwill(ctx, vin, job_ref, amount, reason, approval_ref):
    u = _user(ctx)
    _check_new_goodwill(ctx, job_ref)
    no = ctx.create("goodwill_requests", dealer_no=DEALER_NO, vin=vin, job_ref=job_ref, amount=amount,
                    reason=f"{reason} [dealer approval {approval_ref}]", submitted_by=u["user_id"], submitted_at=ctx.now,
                    status="submitted")
    d = ctx.prepared or {}
    if d.get("decision") in ("approved", "declined"):
        share = float(d.get("bmw_share_pct") or 0) if d["decision"] == "approved" else 0
        _decide_goodwill(ctx, no, amount, share, d.get("reason"), ctx.now, d.get("decided_by"))
    r = ctx.get("goodwill_requests", no)
    return {k: r[k] for k in ("request_no", "status", "bmw_share_pct", "bmw_amount", "decision_note", "decided_by")}


@tool("bmw_portal", "Goodwill requests to BMW and what BMW agreed to pay.")
def bmw_list_goodwill_requests(ctx):
    _user(ctx)
    return ctx.rows("SELECT * FROM goodwill_requests ORDER BY submitted_at DESC LIMIT 30")


# ---------------------------------------------------------------- for the simulation director, not for agents

def overnight_feed(since: str, until: str) -> dict:
    """BMW's side of a night: notices to email to the dealer, and amounts for the dealer's books (apps/days.py)."""
    start, end = dt.datetime.fromisoformat(since), dt.datetime.fromisoformat(until)
    window = {"a": start, "b": end}
    with Store.get("bmw_portal").context("overnight", write=True, now=end) as ctx:
        refresh(ctx)
        mail = []

        def notice(to, subject, body, at):
            mail.append({"from": PORTAL_MAIL, "to": to, "subject": subject, "body": body, "sent_at": str(at)})
        parts_desk = ctx.scalar("SELECT email FROM portal_users WHERE portal_role = 'parts_ordering'")
        for o in ctx.rows("SELECT order_no, kind, job_ref, eta, list(l.part_no || ' x' || l.qty) AS lines FROM parts_orders "
                          "JOIN parts_order_lines l USING (order_no) WHERE eta > $a AND eta <= $b GROUP BY ALL ORDER BY eta, "
                          "order_no", window):
            notice(parts_desk, f"Parts delivery {o['order_no']}", f"Delivered: {', '.join(o['lines'])}"
                   + (f" (your job {o['job_ref']})" if o["job_ref"] else "") + ". Please book it in.", o["eta"])
        for o in ctx.rows("SELECT order_no, m.name, vin, eta FROM car_orders JOIN models m USING (model_code) "
                          "WHERE status = 'delivered' AND eta > $a::DATE AND eta <= $b::DATE ORDER BY order_no", window):
            notice(parts_desk, f"Vehicle delivery {o['order_no']}",
                   f"Delivered to dealer: {o['name']}, VIN {o['vin']}. Please confirm receipt.", end)
        decided = [(table, key, r) for table, key in (("warranty_claims", "claim_no"), ("goodwill_requests", "request_no"))
                   for r in ctx.rows(f"SELECT t.*, u.email FROM {table} t LEFT JOIN portal_users u ON u.user_id = t.submitted_by "
                                     f"WHERE decided_at > $a AND decided_at <= $b ORDER BY {key}", window)]
        for _, key, r in decided:
            if not r["decided_by"]:       # an agent's decision was already the answer to the dealer's request
                notice(r["email"], f"{r[key]} {r['status']}", f"{r[key]} for job {r['job_ref']}: {r['status']}. "
                                                              f"{r['decision_note']}", r["decided_at"])
        amounts = """SELECT claim_no, amount FROM warranty_claims WHERE status IN ('approved', 'paid')
                     AND decided_at > $a - INTERVAL {days} DAY AND decided_at <= $b - INTERVAL {days} DAY
                     UNION ALL SELECT request_no, bmw_amount FROM goodwill_requests WHERE status = 'approved'
                     AND decided_at > $a - INTERVAL {days} DAY AND decided_at <= $b - INTERVAL {days} DAY ORDER BY 1"""

        def pairs(sql):
            return [list(r.values()) for r in ctx.rows(sql, window)]
        return {"mail": mail, "agreed": pairs(amounts.format(days=0)), "paid": pairs(amounts.format(days=PAYMENT_DAYS)),
                "parts_invoices": pairs("SELECT order_no, total FROM parts_orders WHERE ordered_at > $a AND ordered_at <= $b "
                                        "ORDER BY 1")}


def day_report(date: str) -> dict:
    """What BMW decided and what the dealer ordered on one day."""
    day = dt.date.fromisoformat(date)
    with Store.get("bmw_portal").context("director") as ctx:
        def count(table, column):
            return ctx.scalar(f"SELECT count(*) FROM {table} WHERE {column}::DATE = ?", [day])
        claims = ctx.rows("SELECT claim_no, job_ref, description, amount, status, decision_note, decided_by FROM warranty_claims "
                          "WHERE decided_at::DATE = ? ORDER BY decided_at, claim_no", [day])
        goodwill = ctx.rows("SELECT request_no, job_ref, reason, amount, status, bmw_share_pct, bmw_amount, decision_note, "
                            "decided_by FROM goodwill_requests WHERE decided_at::DATE = ? ORDER BY decided_at, request_no", [day])
        approved = [c for c in claims if c["status"] in ("approved", "paid")]
        return {"date": day.isoformat(),
                "claims_submitted": count("warranty_claims", "submitted_at"), "claims_approved": len(approved),
                "claims_refused": len(claims) - len(approved), "claims_approved_gbp": sum(c["amount"] for c in approved),
                "goodwill_requested": count("goodwill_requests", "submitted_at"),
                "goodwill_paid_by_bmw_gbp": sum(g["bmw_amount"] for g in goodwill),
                "tech_cases": count("tech_cases", "opened_at"), "car_orders": count("car_orders", "ordered_at"),
                "parts_orders": count("parts_orders", "ordered_at"),
                "claims_decided": claims, "goodwill_decided": goodwill}


# ---------------------------------------------------------------- technical support (answered by BMW's engineer agent)

def _ask_tech_support(actor, args):
    from agents import bmw
    if not args["symptom"].strip():
        raise ToolError("describe the symptom (what the car does, fault codes if any)")
    facts = _facts_for(actor, args["vin"])
    return bmw.tech_support_answer(actor, args["vin"], args["symptom"], args.get("question") or TECH_QUESTION,
                                   {k: facts[k] for k in ("bulletins", "open_recalls_for_vin")})


TECH_QUESTION = "What should we check next?"


@tool("bmw_portal", "Open a technical support case with BMW's technical support desk (a BMW engineer answers "
                    "within the call). Use it when a fault is not covered by a bulletin you already found.",
      writes=True, prepare=_ask_tech_support, vin=Param("string", "VIN"),
      symptom=Param("string", "What the car does, fault codes, what you have checked"),
      question=Param("string", "What you want BMW to tell you", default=TECH_QUESTION))
def bmw_open_tech_case(ctx, vin, symptom, question=TECH_QUESTION):
    u = _user(ctx)
    d = ctx.prepared or {}
    answer = d.get("answer")
    no = ctx.create("tech_cases", dealer_no=DEALER_NO, vin=vin, opened_by=u["user_id"], symptom=symptom, question=question,
                    answer=answer, answered_by=d.get("answered_by"), opened_at=ctx.now,
                    answered_at=ctx.now if answer else None)
    return {"case_no": no, "status": "answered" if answer else "queued",
            "answer": answer or "Case logged. A BMW engineer will call the workshop back.",
            "answered_by": d.get("answered_by")}


@tool("bmw_portal", "Your dealership's technical support cases and BMW's answers.")
def bmw_list_tech_cases(ctx):
    _user(ctx)
    return ctx.rows("SELECT * FROM tech_cases ORDER BY opened_at DESC LIMIT 20")
