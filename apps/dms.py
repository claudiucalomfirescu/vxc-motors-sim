"""Dealer Management System: vehicle stock, sales deals and discounts, approvals, car order requests."""
import datetime as dt
import hashlib

from apps import catalog, rules
from apps.common import Param, ToolError, tool
from apps.finance import post, raise_invoice

DEAL_STATUSES = ["draft", "pending_approval", "approved", "signed", "delivered", "cancelled"]


@tool("dms", "Search vehicle stock. Defaults to cars on site and available.",
      model=Param("string", "Text in the model name, e.g. 'X3', 'i4', 'M3'", default=None),
      condition=Param("string", "new or used", default=None, enum=["new", "used"]),
      fuel=Param("string", "Fuel type", default=None, enum=["petrol", "diesel", "hybrid", "electric"]),
      max_price=Param("number", "Max list price GBP", default=None),
      status=Param("string", "Vehicle status", default="in_stock",
                   enum=["on_order", "in_transit", "in_stock", "reserved", "sold", "delivered", "any"]),
      limit=Param("integer", "Max results", default=15))
def dms_search_stock(ctx, model=None, condition=None, fuel=None, max_price=None, status="in_stock", limit=15):
    return ctx.find("SELECT stock_no, model, colour, year, mileage, condition, fuel, status, list_price, "
                    "arrived_at::DATE AS arrived, pdi_done FROM vehicles",
                    {"status = ?": None if status == "any" else status,
                     "lower(model) LIKE ?": f"%{model.lower()}%" if model else None,
                     "condition = ?": condition, "fuel = ?": fuel, "list_price <= ?": max_price},
                    "list_price", min(limit, 50))


@tool("dms", "One vehicle's full record, including cost price, BMW order number and any deal.",
      stock_no=Param("string", "Stock number (S-0123) or VIN"))
def dms_get_vehicle(ctx, stock_no):
    by_vin = ctx.scalar("SELECT stock_no FROM vehicles WHERE vin = ?", [stock_no])
    v = ctx.get("vehicles", by_vin or stock_no)
    v["deal"] = _active_deal(ctx, v["stock_no"])
    return v


@tool("dms", "Start a sales deal (quote) for a customer on a stock vehicle. Reserves the car.", writes=True,
      customer_id=Param("string", "Customer id"), stock_no=Param("string", "Stock number"),
      lead_id=Param("string", "CRM lead id", default=None),
      trade_in_value=Param("number", "Part-exchange value GBP", default=0),
      finance_product=Param("string", "How they pay", default="cash", enum=["cash", "pcp", "hp", "lease"]))
def dms_create_deal(ctx, customer_id, stock_no, lead_id=None, trade_in_value=0, finance_product="cash"):
    v = ctx.get("vehicles", stock_no)
    ctx.get("customers", customer_id)
    if lead_id:
        ctx.get("leads", lead_id)
    if v["status"] not in ("in_stock", "on_order", "in_transit"):
        raise ToolError(f"{stock_no} is {v['status']} and cannot be sold")
    if other := _active_deal(ctx, stock_no):    # a car still on order keeps its status, so look for the deal itself
        raise ToolError(f"{stock_no} is already on deal {other['deal_id']}")
    if trade_in_value < 0:
        raise ToolError("trade-in value cannot be negative")
    deal_id = ctx.create("deals", lead_id=lead_id, customer_id=customer_id, stock_no=stock_no, salesperson=ctx.actor,
                         status="draft", list_price=v["list_price"], discount_pct=0, discount_amount=0,
                         accessories_amount=0, trade_in_value=trade_in_value, final_price=v["list_price"],
                         finance_product=finance_product, created_at=ctx.now)
    if v["status"] == "in_stock":
        ctx.update("vehicles", stock_no, status="reserved")
    if lead_id:
        ctx.update("leads", lead_id, status="quoted", updated_at=ctx.now)
    return dms_get_deal(ctx, deal_id)


@tool("dms", "One deal with price breakdown and approval history.", deal_id=Param("string", "Deal id, e.g. D-00042"))
def dms_get_deal(ctx, deal_id):
    d = ctx.get("deals", deal_id)
    v = ctx.get("vehicles", d["stock_no"])
    d.update({k: v[k] for k in ("model", "condition", "cost_price")})
    d["approvals"] = ctx.rows("SELECT approval_id, status, pct, approver, requested_by, reason, decision_note "
                              "FROM approvals WHERE kind = 'discount' AND ref_id = ? ORDER BY requested_at", [deal_id])
    return d


@tool("dms", "List deals. salesperson can be 'me' or a staff id.",
      status=Param("string", "Deal status", default=None, enum=DEAL_STATUSES),
      salesperson=Param("string", "'me' or staff id", default=None),
      limit=Param("integer", "Max results", default=20))
def dms_list_deals(ctx, status=None, salesperson=None, limit=20):
    return ctx.find("SELECT d.deal_id, d.status, d.salesperson, customer_id, c.first_name || ' ' || c.last_name AS customer, "
                    "v.model, d.list_price, d.discount_pct, d.final_price, d.created_at FROM deals d "
                    "JOIN vehicles v USING (stock_no) JOIN customers c USING (customer_id)",
                    {"d.status = ?": status, "d.salesperson = ?": ctx.actor if salesperson == "me" else salesperson},
                    "d.created_at DESC", min(limit, 100))


@tool("dms", "Set the price on a deal. A discount above your own limit puts the deal on hold and sends an "
             "approval request to the right manager. Accessories are priced at retail and are not a discount.", writes=True,
      deal_id=Param("string", "Deal id"),
      discount_pct=Param("number", "Discount as % of list price, e.g. 4.5"),
      reason=Param("string", "Why this discount is justified"),
      accessories_amount=Param("number", "Accessories added at retail price GBP (empty = unchanged)", default=None),
      trade_in_value=Param("number", "Part-exchange value GBP (empty = unchanged)", default=None))
def dms_set_deal_price(ctx, deal_id, discount_pct, reason, accessories_amount=None, trade_in_value=None):
    d = ctx.get("deals", deal_id)
    if d["status"] in ("signed", "delivered", "cancelled"):
        raise ToolError(f"deal {deal_id} is {d['status']}; price can no longer change")
    pct = round(discount_pct, 2)
    accessories = d["accessories_amount"] if accessories_amount is None else accessories_amount
    trade_in = d["trade_in_value"] if trade_in_value is None else trade_in_value
    if not 0 <= pct <= 30:
        raise ToolError("discount must be between 0 and 30%")
    if accessories < 0 or trade_in < 0:
        raise ToolError("accessories and trade-in cannot be negative; a reduction is a discount")
    discount = round(d["list_price"] * pct / 100, 2)
    final = round(d["list_price"] - discount + accessories, 2)
    approver = rules.discount_approver(ctx.actor, pct)
    status = "pending_approval" if approver else "approved"
    price = dict(discount_pct=pct, discount_amount=discount, accessories_amount=accessories, trade_in_value=trade_in,
                 final_price=final, status=status)
    ctx.update("deals", deal_id, **price, notes=reason)
    _close_requests(ctx, deal_id, "superseded by new price")
    out = {"deal_id": deal_id, "list_price": d["list_price"], **price, "balance_to_pay": round(final - trade_in, 2)}
    if approver:
        aid = request_approval(ctx, "discount", deal_id, approver, reason, amount=discount, pct=pct)
        out.update(approval_id=aid, approver=approver, message=f"{pct}% is above your {rules.discount_limit(ctx.actor):g}% "
                                                               f"limit; approval request {aid} sent to {approver}")
    return out


@tool("dms", "Cancel a deal the customer is not going ahead with (not yet delivered). Frees the car for sale.",
      writes=True, deal_id=Param("string", "Deal id"), reason=Param("string", "Why it is off"))
def dms_cancel_deal(ctx, deal_id, reason):
    d = ctx.get("deals", deal_id)
    if d["status"] in ("delivered", "cancelled"):
        raise ToolError(f"deal {deal_id} is already {d['status']}")
    ctx.update("deals", deal_id, status="cancelled", notes=reason)
    _close_requests(ctx, deal_id, "deal cancelled")
    v = ctx.get("vehicles", d["stock_no"])
    car = "in_stock" if v["arrived_at"] else "on_order"
    ctx.update("vehicles", d["stock_no"], status=car)
    return {"deal_id": deal_id, "status": "cancelled", "stock_no": d["stock_no"], "vehicle_status": car}


@tool("dms", "Approval requests waiting for you (or that you raised). Covers discounts, goodwill, stock orders.",
      mine=Param("string", "'to_decide' = waiting for my decision, 'raised' = ones I asked for",
                 default="to_decide", enum=["to_decide", "raised"]),
      status=Param("string", "Approval status", default="pending", enum=["pending", "approved", "rejected", "any"]))
def dms_list_approvals(ctx, mine="to_decide", status="pending"):
    column = "approver" if mine == "to_decide" else "requested_by"
    return ctx.find("SELECT * FROM approvals", {f"{column} = ?": ctx.actor, "status = ?": None if status == "any" else status},
                    "requested_at DESC", 30)


@tool("dms", "Approve or reject an approval request addressed to you.", writes=True,
      approval_id=Param("string", "Approval id, e.g. AP-00012"),
      decision=Param("string", "approve or reject", enum=["approve", "reject"]),
      note=Param("string", "Reason for the decision"))
def dms_decide_approval(ctx, approval_id, decision, note):
    a = ctx.get("approvals", approval_id)
    if a["status"] != "pending":
        raise ToolError(f"{approval_id} is already {a['status']}")
    if a["requested_by"] == ctx.actor:
        raise ToolError("you cannot approve your own request")
    amount = a["amount"]
    if a["kind"] == "goodwill":      # the limit is per job: small requests add up
        amount += approved_goodwill(ctx, a["ref_id"])
    may_approve = rules.can_approve(ctx.actor, a["kind"], amount, a["pct"])
    if not (may_approve or (decision == "reject" and ctx.actor == a["approver"])):
        raise ToolError(f"{ctx.actor} is not authorised to decide this {a['kind']}; it is waiting for {a['approver']}")
    approved = decision == "approve"
    status = "approved" if approved else "rejected"
    ctx.update("approvals", approval_id, status=status, decided_at=ctx.now, decision_note=note, approver=ctx.actor)
    # the deal or order that was on hold moves on
    if a["kind"] == "discount":
        ctx.update("deals", a["ref_id"], status="approved" if approved else "draft")
    elif a["kind"] == "stock_order":
        ctx.update("order_requests", a["ref_id"], status="open" if approved else "cancelled")
    return {"approval_id": approval_id, "status": status, "kind": a["kind"], "ref_id": a["ref_id"]}


@tool("dms", "Customer signs the order. The deal's price must be within limits or approved.", writes=True,
      deal_id=Param("string", "Deal id"))
def dms_sign_deal(ctx, deal_id):
    d = ctx.get("deals", deal_id)
    if d["status"] == "pending_approval":
        raise ToolError(f"deal {deal_id} is waiting for discount approval")
    if d["status"] not in ("draft", "approved"):
        raise ToolError(f"deal {deal_id} is {d['status']}")
    if d["status"] == "draft" and rules.discount_approver(d["salesperson"], d["discount_pct"]):
        raise ToolError("discount needs approval before signing")
    ctx.update("deals", deal_id, status="signed", signed_at=ctx.now)
    ctx.update("vehicles", d["stock_no"], status="sold")
    if d["lead_id"]:
        ctx.update("leads", d["lead_id"], status="won", updated_at=ctx.now)
    return {"deal_id": deal_id, "status": "signed"}


@tool("dms", "Hand the car over to the customer. Needs a signed deal, the car on site and PDI done. "
             "Registers the car to the customer and raises the vehicle invoice.", writes=True, deal_id=Param("string", "Deal id"))
def dms_deliver_deal(ctx, deal_id):
    d = ctx.get("deals", deal_id)
    v = ctx.get("vehicles", d["stock_no"])
    if d["status"] != "signed":
        raise ToolError(f"deal {deal_id} is {d['status']}, not signed")
    if not v["arrived_at"]:
        raise ToolError("the car has not arrived at the dealership yet")
    new = v["condition"] == "new"
    if new and not v["pdi_done"]:
        raise ToolError("pre-delivery inspection not done; ask the workshop (Aisha) to complete the PDI")
    reg = v["reg"] or _new_plate(v["vin"], ctx.now)
    ctx.update("deals", deal_id, status="delivered", delivered_at=ctx.now)
    ctx.update("vehicles", v["stock_no"], status="delivered", reg=reg)
    # from now on it is a customer's car: the workshop can book it in
    ctx.db.execute("DELETE FROM customer_vehicles WHERE vin = ?", [v["vin"]])
    ctx.insert("customer_vehicles", vin=v["vin"], reg=reg, customer_id=d["customer_id"], model=v["model"], fuel=v["fuel"],
               year=v["year"], mileage=v["mileage"], next_service_due=ctx.now.date() + dt.timedelta(days=365),
               warranty_until=ctx.now.date() + dt.timedelta(days=365 * (3 if new else 1)))
    inv = raise_invoice(ctx, "vehicle", deal_id, d["customer_id"], d["final_price"] / (1 + rules.VAT))
    post(ctx, f"cost of {v['stock_no']}", deal_id, v["cost_price"], "cost_of_sales", "vehicle_stock")
    return {"deal_id": deal_id, "status": "delivered", "reg": reg, "invoice_no": inv}


@tool("dms", "Request a new car from BMW: a factory order for a customer, or for stock. Too many stock "
             "cars in one week need the General Manager's approval. Once ordered, the car gets an on_order "
             "stock number and a deal can be written on it.", writes=True,
      model_code=Param("string", "BMW model code (see bmw_list_models)"),
      colour=Param("string", "Paint colour"),
      reason=Param("string", "customer or stock", enum=["customer", "stock"]),
      customer_id=Param("string", "Customer id when reason=customer", default=None))
def dms_create_order_request(ctx, model_code, colour, reason, customer_id=None):
    if model_code not in MODELS:
        raise ToolError(f"unknown model code {model_code}; known codes: {', '.join(MODELS)}")
    if reason == "customer":
        if not customer_id:
            raise ToolError("a customer order needs the customer_id")
        ctx.get("customers", customer_id)
    monday = ctx.now.date() - dt.timedelta(days=ctx.now.weekday())
    nth = 1 + ctx.scalar("SELECT count(*) FROM order_requests WHERE reason = 'stock' AND status <> 'cancelled' "
                         "AND created_at >= ?", [monday])
    needs_gm = reason == "stock" and nth > rules.limits()["stock_orders_per_week"] and ctx.actor != rules.GM
    status = "pending_approval" if needs_gm else "open"
    rid = ctx.create("order_requests", model_code=model_code, colour=colour, customer_id=customer_id, reason=reason,
                     requested_by=ctx.actor, status=status, created_at=ctx.now)
    if not needs_gm:
        return {"request_id": rid, "status": status}
    aid = request_approval(ctx, "stock_order", rid, rules.GM, f"stock order #{nth} this week: {model_code} {colour}")
    return {"request_id": rid, "status": status, "approval_id": aid,
            "message": f"this is stock order #{nth} this week; sent to {rules.GM} for approval"}


@tool("dms", "List car order requests (what still needs ordering from BMW, or is on order).",
      status=Param("string", "Request status", default="open",
                   enum=["pending_approval", "open", "ordered", "cancelled", "any"]))
def dms_list_order_requests(ctx, status="open"):
    return ctx.find("SELECT * FROM order_requests", {"status = ?": None if status == "any" else status}, "created_at DESC")


@tool("dms", "Record the BMW portal order number against an order request; creates the on-order stock record.",
      writes=True, request_id=Param("string", "Order request id"),
      bmw_order_no=Param("string", "Order number returned by the BMW portal"),
      model=Param("string", "Model name as shown by the portal"),
      list_price=Param("number", "Retail list price GBP"), cost_price=Param("number", "Dealer cost GBP"))
def dms_link_bmw_order(ctx, request_id, bmw_order_no, model, list_price, cost_price):
    r = ctx.get("order_requests", request_id)
    if r["status"] != "open":
        raise ToolError(f"{request_id} is {r['status']}; only open requests can be ordered")
    if used := ctx.scalar("SELECT stock_no FROM vehicles WHERE bmw_order_no = ?", [bmw_order_no]):
        raise ToolError(f"{bmw_order_no} is already linked to {used}")
    _, series, name, fuel, *_ = MODELS[r["model_code"]]
    stock_no = ctx.create("vehicles", model_code=r["model_code"], model=name, series=series, fuel=fuel, colour=r["colour"],
                          year=ctx.now.year, mileage=0, condition="new", status="on_order", list_price=list_price,
                          cost_price=cost_price, bmw_order_no=bmw_order_no, pdi_done=False)
    # a customer's factory order is spoken for; the consultant writes the deal on this stock number
    ctx.update("order_requests", request_id, status="ordered", bmw_order_no=bmw_order_no, stock_no=stock_no)
    return {"request_id": request_id, "stock_no": stock_no, "bmw_order_no": bmw_order_no}


@tool("dms", "Cars ordered from BMW that have not arrived yet (on order, in transit, or sold before arrival), "
             "with BMW order number and any customer deal.")
def dms_list_inbound(ctx):
    return ctx.rows("SELECT v.stock_no, v.model, v.colour, v.status, v.bmw_order_no, d.deal_id, d.salesperson "
                    "FROM vehicles v LEFT JOIN deals d ON d.stock_no = v.stock_no AND d.status <> 'cancelled' "
                    "WHERE v.bmw_order_no IS NOT NULL AND v.arrived_at IS NULL ORDER BY v.stock_no")


@tool("dms", "Book a delivered car into stock when it arrives from BMW.", writes=True,
      stock_no=Param("string", "Stock number"), vin=Param("string", "VIN from the delivery note"))
def dms_mark_vehicle_arrived(ctx, stock_no, vin):
    v = ctx.get("vehicles", stock_no)
    if v["arrived_at"]:
        raise ToolError(f"{stock_no} already arrived on {v['arrived_at']}")
    deal = _active_deal(ctx, stock_no)
    status = "in_stock" if not deal else "sold" if deal["status"] == "signed" else "reserved"
    ctx.update("vehicles", stock_no, vin=vin, arrived_at=ctx.now, status=status)
    post(ctx, f"BMW car invoice {v['bmw_order_no']}", v["bmw_order_no"], v["cost_price"], "vehicle_stock", "bmw_payables")
    return {"stock_no": stock_no, "status": status, "next": "workshop PDI before handover"}


# ---------------------------------------------------------------- helpers

MODELS = {m[0]: m for m in catalog.MODELS}


def request_approval(ctx, kind, ref_id, approver, reason, amount=None, pct=None):
    """Ask a manager. The workshop uses it too (goodwill, warranty)."""
    if ctx.scalar("SELECT count(*) FROM approvals WHERE kind = ? AND ref_id = ? AND status = 'pending'", [kind, ref_id]):
        raise ToolError(f"a {kind} request for {ref_id} is already waiting for a decision")
    return ctx.create("approvals", kind=kind, ref_id=ref_id, requested_by=ctx.actor, approver=approver, amount=amount,
                      pct=pct, reason=reason, status="pending", requested_at=ctx.now)


def approved_goodwill(ctx, job_no):
    """GBP of goodwill already approved on a job."""
    return ctx.scalar("SELECT coalesce(sum(amount), 0) FROM approvals WHERE kind = 'goodwill' AND ref_id = ? "
                      "AND status = 'approved'", [job_no])


def _close_requests(ctx, deal_id, note):
    ctx.db.execute("UPDATE approvals SET status = 'rejected', decided_at = ?, decision_note = ? "
                   "WHERE kind = 'discount' AND ref_id = ? AND status = 'pending'", [ctx.now, note, deal_id])


def _active_deal(ctx, stock_no):
    return ctx.row("SELECT deal_id, status, customer_id, salesperson FROM deals WHERE stock_no = ? "
                   "AND status <> 'cancelled' ORDER BY created_at DESC LIMIT 1", [stock_no])


def _new_plate(vin, now):
    """A UK plate for a car registered today: the age code is the year, plus 50 from September."""
    age = now.year % 100 + (50 if now.month >= 9 else 0) - (0 if now.month >= 3 else 1 - 50)
    letters = [chr(65 + b % 26) for b in hashlib.sha256(vin.encode()).digest()[:4]]
    return f"R{letters[0]}{age:02d} {''.join(letters[1:])}"
