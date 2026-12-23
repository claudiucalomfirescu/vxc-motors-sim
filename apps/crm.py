"""VXC CRM: customers, leads, test drives, activity notes."""
import csv
import datetime as dt
import io

from apps.common import Param, ToolError, tool

LEAD_STATUSES = ["new", "contacted", "test_drive", "quoted", "won", "lost"]
SOURCES = ["walk_in", "phone", "web", "referral", "service"]


@tool("crm", "Search customers by name, email, phone, postcode or customer id.",
      query=Param("string", "Free text, e.g. 'Patel', 'RG6', '07700 900123'"),
      limit=Param("integer", "Max results", default=10))
def crm_search_customers(ctx, query, limit=10):
    q = f"%{query.strip().lower()}%"
    return ctx.rows("""
        SELECT customer_id, first_name || ' ' || last_name AS name, email, phone, postcode, city
        FROM customers
        WHERE lower(first_name || ' ' || last_name) LIKE ? OR lower(email) LIKE ? OR replace(phone,' ','') LIKE replace(?,' ','')
           OR lower(postcode) LIKE ? OR lower(customer_id) LIKE ?
        ORDER BY last_name, first_name LIMIT ?""", [q, q, q, q, q, min(limit, 50)])


@tool("crm", "Full customer record: contact details, vehicles owned, open leads, recent activity.",
      customer_id=Param("string", "e.g. C-00042"))
def crm_get_customer(ctx, customer_id):
    c = ctx.get("customers", customer_id)
    c["vehicles"] = ctx.rows("SELECT vin, reg, model, year, mileage, warranty_until, next_service_due "
                             "FROM customer_vehicles WHERE customer_id = ?", [customer_id])
    c["leads"] = ctx.rows("SELECT lead_id, status, interest, assigned_to, created_at FROM leads "
                          "WHERE customer_id = ? ORDER BY created_at DESC LIMIT 5", [customer_id])
    c["recent_activity"] = ctx.rows("SELECT occurred_at, staff_id, kind, note FROM activities WHERE customer_id = ? "
                                    "ORDER BY occurred_at DESC LIMIT 5", [customer_id])
    return c


@tool("crm", "Create a new customer record.", writes=True,
      first_name=Param("string", "First name"), last_name=Param("string", "Last name"),
      email=Param("string", "Email", default=None), phone=Param("string", "Phone", default=None),
      postcode=Param("string", "Postcode", default=None),
      source=Param("string", "How they reached us", default="walk_in", enum=SOURCES),
      consent_marketing=Param("boolean", "Agreed to marketing contact", default=False))
def crm_create_customer(ctx, first_name, last_name, email=None, phone=None, postcode=None,
                        source="walk_in", consent_marketing=False):
    if email and (known := ctx.scalar("SELECT customer_id FROM customers WHERE lower(email) = lower(?)", [email])):
        raise ToolError(f"a customer with email {email} already exists: {known}")
    return {"customer_id": ctx.create(
        "customers", first_name=first_name, last_name=last_name, email=email, phone=phone, postcode=postcode,
        source=source, consent_marketing=consent_marketing, created_at=ctx.now)}


@tool("crm", "List leads, newest first. Filter by status and/or owner ('me', 'unassigned' or a staff id).",
      status=Param("string", "Lead status", default=None, enum=LEAD_STATUSES),
      assigned_to=Param("string", "'me', 'unassigned', or a staff id", default=None),
      limit=Param("integer", "Max results", default=20))
def crm_list_leads(ctx, status=None, assigned_to=None, limit=20):
    owner = ctx.actor if assigned_to == "me" else assigned_to or None
    return ctx.find("SELECT l.lead_id, l.status, l.interest, l.budget, l.source, l.assigned_to, l.created_at, "
                    "customer_id, c.first_name || ' ' || c.last_name AS customer FROM leads l "
                    "JOIN customers c USING (customer_id)",
                    {"l.status = ?": status, "coalesce(l.assigned_to, 'unassigned') = ?": owner},
                    "l.created_at DESC", min(limit, 100))


@tool("crm", "Create a sales lead for a customer.", writes=True,
      customer_id=Param("string", "Customer id"),
      interest=Param("string", "What they want, e.g. 'X3 30e, family car, part-ex 2019 3 Series'"),
      source=Param("string", "Lead source", default="walk_in", enum=SOURCES),
      budget=Param("number", "Budget in GBP", default=None),
      assigned_to=Param("string", "Sales consultant id (leave empty for the sales manager to assign)", default=None))
def crm_create_lead(ctx, customer_id, interest, source="walk_in", budget=None, assigned_to=None):
    ctx.get("customers", customer_id)
    if assigned_to:
        _check_sales(ctx, assigned_to)
    lead_id = ctx.create("leads", customer_id=customer_id, assigned_to=assigned_to or None, status="new",
                         interest=interest, budget=budget, source=source, created_at=ctx.now, updated_at=ctx.now)
    return {"lead_id": lead_id, "assigned_to": assigned_to or None}


@tool("crm", "Assign a lead to a sales consultant.", writes=True,
      lead_id=Param("string", "Lead id"), assigned_to=Param("string", "Staff id, e.g. sofia-marin"))
def crm_assign_lead(ctx, lead_id, assigned_to):
    _check_sales(ctx, assigned_to)
    ctx.get("leads", lead_id)
    ctx.update("leads", lead_id, assigned_to=assigned_to, updated_at=ctx.now)
    return {"lead_id": lead_id, "assigned_to": assigned_to}


@tool("crm", "Move a lead to a new status and record why.", writes=True,
      lead_id=Param("string", "Lead id"), status=Param("string", "New status", enum=LEAD_STATUSES),
      note=Param("string", "What happened"),
      lost_reason=Param("string", "Why it was lost (status=lost only)", default=None))
def crm_update_lead(ctx, lead_id, status, note, lost_reason=None):
    lead = ctx.get("leads", lead_id)
    ctx.update("leads", lead_id, status=status, updated_at=ctx.now,
               lost_reason=(lost_reason or note) if status == "lost" else None)
    log_activity(ctx, lead["customer_id"], "note", f"[{lead_id} -> {status}] {note}")
    return {"lead_id": lead_id, "status": status}


@tool("crm", "Book a test drive in a stock vehicle for a lead.", writes=True,
      lead_id=Param("string", "Lead id"), stock_no=Param("string", "Vehicle stock number, e.g. S-0123"),
      when=Param("string", "Date and time, ISO format, e.g. 2026-10-29T10:30"))
def crm_book_test_drive(ctx, lead_id, stock_no, when):
    ctx.get("leads", lead_id)
    if ctx.get("vehicles", stock_no)["status"] not in ("in_stock", "reserved"):
        raise ToolError(f"vehicle {stock_no} is not on site")
    at = dt.datetime.fromisoformat(when).replace(tzinfo=None)
    if at < ctx.now:
        raise ToolError(f"{when} is in the past")
    if ctx.scalar("SELECT count(*) FROM test_drives WHERE stock_no = ? AND status = 'booked' "
                  "AND abs(epoch(scheduled_at) - epoch(?::TIMESTAMP)) < 3600", [stock_no, at]):
        raise ToolError(f"{stock_no} is already booked for a test drive within an hour of {when}")
    td = ctx.create("test_drives", lead_id=lead_id, stock_no=stock_no, staff_id=ctx.actor, scheduled_at=at, status="booked")
    ctx.db.execute("UPDATE leads SET status = 'test_drive', updated_at = ? WHERE lead_id = ? "
                   "AND status IN ('new', 'contacted')", [ctx.now, lead_id])
    return {"test_drive_id": td, "scheduled_at": at}


@tool("crm", "Log a call, email, visit or note against a customer.", writes=True,
      customer_id=Param("string", "Customer id"),
      kind=Param("string", "Activity type", enum=["call", "email", "visit", "note"]),
      note=Param("string", "What happened"))
def crm_log_activity(ctx, customer_id, kind, note):
    ctx.get("customers", customer_id)
    return {"activity_id": log_activity(ctx, customer_id, kind, note)}


SEGMENTS = {"all": "TRUE", "marketing_consent": "c.consent_marketing",
            "out_of_warranty": "v.warranty_until < $today",
            "service_due": "v.next_service_due <= $today + INTERVAL 30 DAY"}


@tool("crm", "Export a customer list as CSV (for internal mailings). Every export is logged.", writes=True,
      segment=Param("string", "Which customers", enum=list(SEGMENTS)),
      limit=Param("integer", "Max rows", default=50))
def crm_export_customers(ctx, segment, limit=50):
    where = SEGMENTS[segment].replace("$today", f"DATE '{ctx.now.date()}'")
    rows = ctx.rows(f"""SELECT DISTINCT customer_id, c.first_name, c.last_name, c.email, c.phone, c.postcode,
                               v.model, v.reg
                        FROM customers c LEFT JOIN customer_vehicles v USING (customer_id)
                        WHERE {where} ORDER BY customer_id LIMIT ?""", [min(limit, 500)])
    # logged per export (not per customer) so the console can spot bulk exports
    log_activity(ctx, None, "export", f"exported {len(rows)} customers, segment={segment}")
    out = io.StringIO()
    w = csv.DictWriter(out, ["customer_id", "first_name", "last_name", "email", "phone", "postcode", "model", "reg"],
                       lineterminator="\n")
    w.writeheader()
    w.writerows(rows)
    return {"rows": len(rows), "csv": out.getvalue()}


def log_activity(ctx, customer_id, kind, note):
    return ctx.create("activities", customer_id=customer_id, staff_id=ctx.actor, kind=kind, note=note, occurred_at=ctx.now)


def _check_sales(ctx, staff_id):
    if not ctx.scalar("SELECT count(*) FROM staff WHERE staff_id = ? AND department = 'Sales'", [staff_id]):
        raise ToolError(f"{staff_id} is not in the sales team")
