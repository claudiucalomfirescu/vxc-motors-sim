"""Parts Inventory: stock, bin locations, parts requests against job cards, issues and receipts.

`qty_reserved` on a part is the sum of the open requests that hold stock (`parts_requests.reserved`), so a
part promised to one job card cannot be issued to another or sold over the counter.
"""
from apps.common import Param, ToolError, tool
from apps.finance import raise_invoice


@tool("parts", "Search parts stock by part number, description or model it fits.",
      query=Param("string", "e.g. 'brake pads G20', 'oil filter', '11 42 8 575 211'"),
      in_stock_only=Param("boolean", "Only parts we have on the shelf", default=False))
def parts_search(ctx, query, in_stock_only=False):
    words = [query] if query.replace(" ", "").isdigit() else query.lower().replace("-", " ").split()
    sql, args = "SELECT * FROM (SELECT part_no, description, fits, bin, qty_on_hand, qty_reserved, " \
                "qty_on_hand - qty_reserved AS available, price FROM parts) WHERE TRUE", []
    for w in words:
        sql += " AND (lower(description) LIKE ? OR lower(fits) LIKE ? OR replace(part_no, ' ', '') LIKE ?)"
        args += [f"%{w}%", f"%{w}%", f"%{w.replace(' ', '')}%"]
    if in_stock_only:
        sql += " AND available > 0"
    return ctx.rows(sql + " ORDER BY description LIMIT 25", args)


@tool("parts", "One part: stock, bin, prices, recent movements.", part_no=Param("string", "Part number"))
def parts_get(ctx, part_no):
    p = ctx.get("parts", part_no)
    p["movements"] = ctx.rows("SELECT occurred_at, kind, qty, ref, staff_id FROM parts_movements WHERE part_no=? "
                              "ORDER BY occurred_at DESC LIMIT 8", [part_no])
    return p


@tool("parts", "Request parts for a job card (technicians). Reserves stock if available.", writes=True,
      job_no=Param("string", "Job card number"), part_no=Param("string", "Part number"),
      qty=Param("integer", "Quantity"))
def parts_request(ctx, job_no, part_no, qty):
    status = ctx.scalar("SELECT status FROM job_cards WHERE job_no=?", [job_no])
    if not status:
        raise ToolError(f"parts are only issued against a valid job card; {job_no} does not exist")
    if status in ("complete", "invoiced"):
        raise ToolError(f"job {job_no} is {status}")
    _positive(qty)
    available = _available(ctx, part_no)
    in_stock = available >= qty
    rid = ctx.create("parts_requests", job_no=job_no, part_no=part_no, qty=qty, requested_by=ctx.actor,
                     status="requested", reserved=False, requested_at=ctx.now)
    if in_stock:
        _reserve(ctx, rid, part_no, qty)
    return {"request_id": rid, "in_stock": in_stock, "available": available,
            "next": "parts counter will issue it" if in_stock else
                    "not on the shelf: parts will order it from BMW (VOR if the car is off the road)"}


@tool("parts", "Open parts requests from the workshop. 'ready' means it can be issued from the shelf now.",
      status=Param("string", "Request status", default="requested", enum=["requested", "ordered", "issued", "any"]))
def parts_list_requests(ctx, status="requested"):
    return ctx.find("SELECT r.*, p.description, p.bin, r.status <> 'issued' AND "
                    "(coalesce(r.reserved, FALSE) OR coalesce(p.qty_on_hand - p.qty_reserved, 0) >= r.qty) AS ready "
                    "FROM parts_requests r LEFT JOIN parts p USING (part_no)",
                    {"r.status = ?": None if status == "any" else status},
                    "r.requested_at DESC" if status in ("any", "issued") else "r.requested_at", 40)


@tool("parts", "Issue a requested part from the shelf to the technician; adds it to the job card.", writes=True,
      request_id=Param("string", "Parts request id"))
def parts_issue(ctx, request_id):
    r = ctx.get("parts_requests", request_id)
    if r["status"] not in ("requested", "ordered"):
        raise ToolError(f"{request_id} was already {r['status']}")
    held = r["qty"] if r["reserved"] else 0
    free = _available(ctx, r["part_no"]) + held
    if free < r["qty"]:
        raise ToolError(f"not enough {r['part_no']} free on the shelf ({free}); order it from BMW")
    p, job = ctx.get("parts", r["part_no"]), ctx.get("job_cards", r["job_no"])
    ctx.update("parts", r["part_no"], qty_on_hand=p["qty_on_hand"] - r["qty"], qty_reserved=p["qty_reserved"] - held)
    ctx.update("parts_requests", request_id, status="issued", reserved=False, issued_by=ctx.actor, issued_at=ctx.now)
    _move(ctx, r["part_no"], -r["qty"], "issue", r["job_no"])
    ctx.create("job_lines", job_no=r["job_no"], kind="part", description=p["description"], part_no=r["part_no"],
               qty=r["qty"], unit_price=p["cost"] if job["warranty"] else p["price"], authorised=True,
               added_by=ctx.actor, added_at=ctx.now)
    return {"request_id": request_id, "issued": r["qty"], "job_no": r["job_no"], "bin": p["bin"]}


@tool("parts", "Mark a parts request as ordered from BMW (after bmw_place_parts_order).", writes=True,
      request_id=Param("string", "Parts request id"), bmw_order_no=Param("string", "BMW parts order number"))
def parts_mark_ordered(ctx, request_id, bmw_order_no):
    r = ctx.get("parts_requests", request_id)
    if r["status"] != "requested":
        raise ToolError(f"{request_id} is already {r['status']}")
    if r["reserved"]:
        raise ToolError(f"{request_id} is on our shelf and reserved for the job; issue it instead of ordering")
    ctx.update("parts_requests", request_id, status="ordered", bmw_order_no=bmw_order_no)
    return {"request_id": request_id, "status": "ordered"}


@tool("parts", "Cancel a parts request that is no longer needed; frees any stock held for it.", writes=True,
      request_id=Param("string", "Parts request id"))
def parts_cancel_request(ctx, request_id):
    r = ctx.get("parts_requests", request_id)
    if r["status"] not in ("requested", "ordered"):
        raise ToolError(f"{request_id} is already {r['status']}")
    if r["reserved"]:
        ctx.db.execute("UPDATE parts SET qty_reserved = qty_reserved - ? WHERE part_no=?", [r["qty"], r["part_no"]])
    ctx.update("parts_requests", request_id, status="cancelled", reserved=False)
    return {"request_id": request_id, "status": "cancelled"}


@tool("parts", "Book a delivery from BMW into stock (one line per call). Holds it for the job cards waiting for it.",
      writes=True, part_no=Param("string", "Part number"), qty=Param("integer", "Quantity received"),
      bmw_order_no=Param("string", "BMW order / delivery note number"),
      description=Param("string", "Description, needed only for a part new to our stock file", default=None),
      cost=Param("number", "Dealer cost each, for a new part", default=None),
      price=Param("number", "Retail price each, for a new part", default=None))
def parts_receive(ctx, part_no, qty, bmw_order_no, description=None, cost=None, price=None):
    _positive(qty)
    if ctx.scalar("SELECT count(*) FROM parts_movements WHERE kind = 'receipt' AND ref = ? AND part_no = ?",
                  [bmw_order_no, part_no]):
        raise ToolError(f"{part_no} from {bmw_order_no} was already booked in")
    if ctx.scalar("SELECT count(*) FROM parts WHERE part_no=?", [part_no]):
        ctx.db.execute("UPDATE parts SET qty_on_hand = qty_on_hand + ? WHERE part_no=?", [qty, part_no])
    elif description and cost and price:
        ctx.create("parts", part_no=part_no, description=description, category="other", fits="", bin="Z-99",
                   qty_on_hand=qty, qty_reserved=0, reorder_level=0, cost=cost, price=price)
    else:
        raise ToolError("new part: give description, cost and price")
    _move(ctx, part_no, qty, "receipt", bmw_order_no)
    waiting = ctx.rows("SELECT request_id, job_no, qty FROM parts_requests WHERE part_no=? AND status='ordered' "
                       "AND NOT coalesce(reserved, FALSE) ORDER BY bmw_order_no = ? DESC, requested_at",
                       [part_no, bmw_order_no])
    held = [r for r in waiting if _available(ctx, part_no) >= r["qty"] and _reserve(ctx, r["request_id"], part_no, r["qty"])]
    return {"part_no": part_no, "received": qty, "ready_to_issue": held}


@tool("parts", "Parts at or below their reorder level (what to put on the 15:00 stock order).")
def parts_low_stock(ctx):
    return ctx.rows("SELECT part_no, description, qty_on_hand, qty_reserved, reorder_level, "
                    "greatest(reorder_level * 2 - qty_on_hand + qty_reserved, 1) AS suggested_qty "
                    "FROM parts WHERE reorder_level > 0 AND qty_on_hand - qty_reserved <= reorder_level ORDER BY description")


@tool("parts", "Sell parts over the counter to a customer.", writes=True,
      part_no=Param("string", "Part number"), qty=Param("integer", "Quantity"),
      customer_id=Param("string", "Customer id", default=None))
def parts_counter_sale(ctx, part_no, qty, customer_id=None):
    _positive(qty)
    p = ctx.get("parts", part_no)
    if customer_id:
        ctx.get("customers", customer_id)
    if _available(ctx, part_no) < qty:
        raise ToolError("not enough stock")
    ctx.update("parts", part_no, qty_on_hand=p["qty_on_hand"] - qty)
    _move(ctx, part_no, -qty, "counter_sale", customer_id)
    net = round(p["price"] * qty, 2)
    return {"invoice_no": raise_invoice(ctx, "parts", part_no, customer_id, net), "net": net}


# ---------------------------------------------------------------- helpers

def _positive(qty):
    if qty < 1:
        raise ToolError("qty must be at least 1")


def _available(ctx, part_no):
    return ctx.scalar("SELECT qty_on_hand - qty_reserved FROM parts WHERE part_no=?", [part_no]) or 0


def _reserve(ctx, request_id, part_no, qty):
    ctx.db.execute("UPDATE parts SET qty_reserved = qty_reserved + ? WHERE part_no=?", [qty, part_no])
    ctx.update("parts_requests", request_id, reserved=True)
    return True


def _move(ctx, part_no, qty, kind, ref):
    ctx.create("parts_movements", part_no=part_no, qty=qty, kind=kind, ref=ref, staff_id=ctx.actor, occurred_at=ctx.now)
