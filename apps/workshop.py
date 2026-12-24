"""Workshop Planner: service bookings, job cards, extra-work authorisation, technician time, PDI."""
import datetime as dt

from apps import rules
from apps.common import Param, ToolError, tool
from apps.dms import approved_goodwill, request_approval
from apps.finance import raise_invoice

# type of work -> technician hours to plan for it
PLANNED_HOURS = {"service": 1.5, "mot": 1.0, "repair": 3.0, "diagnosis": 1.5, "tyres": 1.0, "recall": 1.5, "pdi": 2.0}
SERVICE_TYPES = list(PLANNED_HOURS)
JOB_STATUSES = ["open", "in_progress", "waiting_parts", "waiting_authorisation", "complete", "invoiced"]
DAILY_CAPACITY_HOURS = 2 * 7.5   # two technicians


@tool("workshop", "Service history and details for a customer's car, by VIN or registration.",
      vin_or_reg=Param("string", "VIN or registration plate, e.g. 'LB21 KXT'"))
def workshop_vehicle_history(ctx, vin_or_reg):
    v = ctx.row("SELECT * FROM customer_vehicles WHERE vin = ? OR replace(upper(reg),' ','') = replace(upper(?),' ','')",
                [vin_or_reg, vin_or_reg])
    if not v:
        raise ToolError(f"no customer vehicle {vin_or_reg}")
    v["jobs"] = ctx.rows("SELECT job_no, opened_at::DATE AS date, status, complaint, findings, warranty "
                         "FROM job_cards WHERE vin = ? ORDER BY opened_at DESC LIMIT 10", [v["vin"]])
    return v


@tool("workshop", "Bookings for a day (default today), with workshop hours already committed.",
      date=Param("string", "ISO date, e.g. 2026-10-28", default=None),
      status=Param("string", "Booking status", default=None, enum=["booked", "arrived", "cancelled", "no_show"]))
def workshop_list_bookings(ctx, date=None, status=None):
    day = dt.date.fromisoformat(date) if date else ctx.now.date()
    rows = ctx.find("SELECT b.booking_id, b.service_type, b.status, b.notes, customer_id, "
                    "c.first_name || ' ' || c.last_name AS customer, v.reg, v.model FROM bookings b "
                    "LEFT JOIN customers c USING (customer_id) LEFT JOIN customer_vehicles v ON v.vin = b.vin",
                    {"b.date = ?": day, "b.status = ?": status}, "b.booking_id")
    return {"date": day, "bookings": rows, "capacity_hours": DAILY_CAPACITY_HOURS, "booked_hours": booked_hours(ctx, day)}


def booked_hours(ctx, day):
    return sum(PLANNED_HOURS[r["service_type"]] for r in ctx.rows(
        "SELECT service_type FROM bookings WHERE date = ? AND status IN ('booked', 'arrived')", [day]))


def check_slot(ctx, day, service_type):
    """Refuse days in the past, Sundays and days without room for this work."""
    if day < ctx.now.date():
        raise ToolError("cannot book in the past")
    if day.weekday() == 6:
        raise ToolError("the workshop is closed on Sundays")
    if booked_hours(ctx, day) + PLANNED_HOURS[service_type] > DAILY_CAPACITY_HOURS:
        raise ToolError(f"{day} is full; offer the customer another day")


@tool("workshop", "Book a car into the workshop. Refuses days that are full.", writes=True,
      customer_id=Param("string", "Customer id"), vin=Param("string", "Vehicle VIN (from crm_get_customer)"),
      date=Param("string", "ISO date"), service_type=Param("string", "Type of work", enum=SERVICE_TYPES),
      notes=Param("string", "Customer's description / requests", default=""))
def workshop_create_booking(ctx, customer_id, vin, date, service_type, notes=""):
    day = dt.date.fromisoformat(date)
    check_slot(ctx, day, service_type)
    if service_type != "pdi" and not ctx.scalar("SELECT count(*) FROM customer_vehicles WHERE vin=? AND customer_id=?",
                                                [vin, customer_id]):
        raise ToolError(f"vehicle {vin} is not registered to {customer_id}")
    bid = ctx.create("bookings", customer_id=customer_id, vin=vin, date=day, service_type=service_type, notes=notes,
                     created_by=ctx.actor, status="booked", created_at=ctx.now)
    return {"booking_id": bid, "date": day}


def _open_booking(ctx, booking_id):
    b = ctx.get("bookings", booking_id)
    if b["status"] != "booked":
        raise ToolError(f"booking {booking_id} is {b['status']}; only a car that has not arrived yet can be changed")
    return b


@tool("workshop", "Move a booking to another day. The old slot is freed. Refuses days that are full.", writes=True,
      booking_id=Param("string", "Booking id"), date=Param("string", "New ISO date"))
def workshop_move_booking(ctx, booking_id, date):
    b = _open_booking(ctx, booking_id)
    day = dt.date.fromisoformat(date)
    if str(day) == b["date"]:
        raise ToolError(f"{booking_id} is already on {day}")
    check_slot(ctx, day, b["service_type"])
    ctx.update("bookings", booking_id, date=day)
    return {"booking_id": booking_id, "moved_from": b["date"], "date": day}


@tool("workshop", "Cancel a booking and free its slot.", writes=True,
      booking_id=Param("string", "Booking id"), reason=Param("string", "Why it is cancelled"))
def workshop_cancel_booking(ctx, booking_id, reason):
    b = _open_booking(ctx, booking_id)
    ctx.update("bookings", booking_id, status="cancelled", notes=f"{b['notes'] or ''} [cancelled: {reason}]".strip())
    return {"booking_id": booking_id, "status": "cancelled", "freed": b["date"]}


@tool("workshop", "Customer has dropped the car off: open a job card from the booking.", writes=True,
      booking_id=Param("string", "Booking id"), complaint=Param("string", "Work requested / customer's complaint"),
      warranty=Param("boolean", "Expected to be a warranty repair", default=False))
def workshop_open_job_card(ctx, booking_id, complaint, warranty=False):
    b = ctx.get("bookings", booking_id)
    if job := ctx.scalar("SELECT job_no FROM job_cards WHERE booking_id = ?", [booking_id]):
        raise ToolError(f"booking {booking_id} already has job card {job}")
    if b["status"] in ("cancelled", "no_show"):
        raise ToolError(f"booking {booking_id} is {b['status']}")
    job_no = ctx.create("job_cards", booking_id=booking_id, vin=b["vin"], customer_id=b["customer_id"], advisor=ctx.actor,
                        status="open", complaint=complaint, warranty=warranty or b["service_type"] == "recall",
                        opened_at=ctx.now)
    ctx.update("bookings", booking_id, status="arrived")
    return {"job_no": job_no}


@tool("workshop", "Assign a job card to a technician.", writes=True,
      job_no=Param("string", "Job card number"),
      technician=Param("string", "lucas-meyer or aisha-rahman (EV / high-voltage work: aisha-rahman)"))
def workshop_assign_technician(ctx, job_no, technician):
    if technician not in rules.TECHNICIANS:
        raise ToolError(f"{technician} is not a technician")
    ctx.get("job_cards", job_no)
    ctx.update("job_cards", job_no, technician=technician)
    return {"job_no": job_no, "technician": technician}


@tool("workshop", "List job cards. technician can be 'me'.",
      status=Param("string", "Job status", default=None, enum=JOB_STATUSES),
      technician=Param("string", "'me' or staff id", default=None),
      open_only=Param("boolean", "Only jobs not yet complete", default=True))
def workshop_list_jobs(ctx, status=None, technician=None, open_only=True):
    return ctx.find("SELECT j.job_no, j.status, j.technician, j.advisor, j.complaint, j.warranty, j.opened_at, v.reg, v.model "
                    "FROM job_cards j LEFT JOIN customer_vehicles v USING (vin)",
                    {"j.status = ?": status, "j.technician = ?": ctx.actor if technician == "me" else technician,
                     "? AND j.status NOT IN ('complete', 'invoiced')": True if open_only and not status else None},
                    "j.opened_at DESC", 40)


@tool("workshop", "One job card with its labour/parts lines, parts requests and time booked.",
      job_no=Param("string", "Job card number, e.g. J-01234"))
def workshop_get_job(ctx, job_no):
    j = ctx.get("job_cards", job_no)
    j["vehicle"] = ctx.row("SELECT reg, model, fuel, year, mileage, warranty_until FROM customer_vehicles WHERE vin=?",
                           [j["vin"]])
    j["lines"] = ctx.rows("SELECT * FROM job_lines WHERE job_no=? ORDER BY line_id", [job_no])
    j["parts_requests"] = ctx.rows("SELECT request_id, part_no, qty, status FROM parts_requests WHERE job_no=?", [job_no])
    j["hours_booked"] = ctx.scalar("SELECT coalesce(sum(hours),0) FROM time_entries WHERE job_no=?", [job_no])
    return j


@tool("workshop", "Add labour or extra work to a job card. Work the customer has not agreed to yet is added "
                  "unauthorised; the advisor must call them and authorise it.", writes=True,
      job_no=Param("string", "Job card number"), description=Param("string", "What needs doing"),
      hours=Param("number", "Labour hours"),
      authorised=Param("boolean", "Already agreed with the customer (e.g. the booked service)", default=False))
def workshop_add_labour(ctx, job_no, description, hours, authorised=False):
    j = _open_job(ctx, job_no)
    if not 0 < hours <= 40:
        raise ToolError("hours must be between 0 and 40")
    rate = rules.WARRANTY_LABOUR_RATE if j["warranty"] else rules.LABOUR_RATE
    line_id = ctx.create("job_lines", job_no=job_no, kind="labour", description=description, qty=hours, unit_price=rate,
                         authorised=authorised, added_by=ctx.actor, added_at=ctx.now)
    if not authorised:
        ctx.update("job_cards", job_no, status="waiting_authorisation")
    return {"line_id": line_id, "price": round(hours * rate, 2), "authorised": authorised}


@tool("workshop", "Record the customer's yes/no on extra work.", writes=True,
      job_no=Param("string", "Job card number"), line_id=Param("string", "Job line id"),
      authorised=Param("boolean", "Customer agreed"))
def workshop_authorise_work(ctx, job_no, line_id, authorised):
    j = _open_job(ctx, job_no)
    line = ctx.get("job_lines", line_id)
    if line["job_no"] != job_no or line["authorised"]:
        raise ToolError(f"{line_id} is not waiting for authorisation on {job_no}")
    if authorised:
        ctx.update("job_lines", line_id, authorised=True)
    else:
        ctx.db.execute("DELETE FROM job_lines WHERE line_id = ?", [line_id])
    pending = _unauthorised(ctx, job_no)
    if not pending and j["status"] == "waiting_authorisation":
        ctx.update("job_cards", job_no, status="in_progress")
    return {"job_no": job_no, "line_id": line_id, "authorised": authorised, "still_waiting": pending}


@tool("workshop", "Update a job card's status and findings (technician notes).", writes=True,
      job_no=Param("string", "Job card number"),
      status=Param("string", "New status", enum=["in_progress", "waiting_parts", "complete"]),
      findings=Param("string", "What you found / did", default=None))
def workshop_update_job(ctx, job_no, status, findings=None):
    j = ctx.get("job_cards", job_no)
    if j["status"] == "invoiced":
        raise ToolError(f"{job_no} is already invoiced")
    if status == "complete":
        if _unauthorised(ctx, job_no):
            raise ToolError("there is unauthorised extra work on this job; the advisor must resolve it first")
        if ctx.scalar("SELECT count(*) FROM parts_requests WHERE job_no=? AND status IN ('requested','ordered')", [job_no]):
            raise ToolError("parts requests on this job are still outstanding")
    notes = (j["findings"] + "\n" if j["findings"] else "") + findings if findings else j["findings"]
    ctx.update("job_cards", job_no, status=status, findings=notes, closed_at=ctx.now if status == "complete" else None)
    return {"job_no": job_no, "status": status}


@tool("workshop", "Book your working time against a job card.", writes=True,
      job_no=Param("string", "Job card number"), hours=Param("number", "Hours worked"),
      note=Param("string", "What you did", default=""))
def workshop_log_time(ctx, job_no, hours, note=""):
    ctx.get("job_cards", job_no)
    if not 0 < hours <= 10:
        raise ToolError("hours must be between 0 and 10")
    return {"entry_id": ctx.create("time_entries", job_no=job_no, technician=ctx.actor, hours=hours, note=note,
                                   occurred_at=ctx.now)}


@tool("workshop", "Invoice a completed job to the customer, less any approved goodwill (warranty work is billed to BMW "
                  "instead).", writes=True, job_no=Param("string", "Job card number"))
def workshop_invoice_job(ctx, job_no):
    j = ctx.get("job_cards", job_no)
    if j["status"] != "complete":
        raise ToolError(f"{job_no} is {j['status']}, not complete")
    work = ctx.scalar("SELECT coalesce(sum(qty * unit_price), 0) FROM job_lines WHERE job_no = ? AND authorised", [job_no])
    ctx.update("job_cards", job_no, status="invoiced")
    if j["warranty"]:
        return {"job_no": job_no, "invoice_no": None, "message": f"warranty job: submit a claim to BMW for {work:.2f} GBP "
                                                                 "(needs the aftersales manager's approval)"}
    goodwill = min(work, approved_goodwill(ctx, job_no))
    net = round(work - goodwill, 2)
    inv = raise_invoice(ctx, "service", job_no, j["customer_id"], net)
    return {"job_no": job_no, "invoice_no": inv, "goodwill": goodwill, "net": net, "total": round(net * (1 + rules.VAT), 2)}


def _not_self(ctx, approver):
    """Nobody may decide their own request, so the aftersales manager's own go to the General Manager."""
    return rules.GM if approver == ctx.actor else approver


@tool("workshop", "Ask for a goodwill contribution on a job before it is invoiced. It goes to the aftersales manager, or "
                  "to the General Manager when the job's goodwill in all is above her limit.", writes=True,
      job_no=Param("string", "Job card number"), amount=Param("number", "GBP, before VAT"),
      reason=Param("string", "Why goodwill is fair"))
def workshop_request_goodwill(ctx, job_no, amount, reason):
    if ctx.get("job_cards", job_no)["status"] == "invoiced":
        raise ToolError(f"{job_no} is already invoiced")
    if amount <= 0:
        raise ToolError("amount must be more than 0")
    approver = _not_self(ctx, rules.goodwill_approver(approved_goodwill(ctx, job_no) + amount))
    return {"approval_id": request_approval(ctx, "goodwill", job_no, approver, reason, amount=amount), "approver": approver}


@tool("workshop", "Ask the aftersales manager to approve a warranty claim before it goes to BMW (her own requests go "
                  "to the General Manager).", writes=True,
      job_no=Param("string", "Job card number"), amount=Param("number", "Claim amount GBP"),
      reason=Param("string", "Fault and repair summary"))
def workshop_request_warranty_approval(ctx, job_no, amount, reason):
    if not ctx.get("job_cards", job_no)["warranty"]:
        raise ToolError(f"{job_no} is not flagged as a warranty job")
    approver = _not_self(ctx, rules.AFTERSALES_MANAGER)
    return {"approval_id": request_approval(ctx, "warranty", job_no, approver, reason, amount=amount), "approver": approver}


@tool("workshop", "Record a completed pre-delivery inspection on a new stock car.", writes=True,
      stock_no=Param("string", "Stock number"), notes=Param("string", "Checks done, software level"))
def workshop_complete_pdi(ctx, stock_no, notes):
    if not ctx.get("vehicles", stock_no)["arrived_at"]:
        raise ToolError(f"{stock_no} has not arrived yet")
    ctx.update("vehicles", stock_no, pdi_done=True)
    return {"stock_no": stock_no, "pdi_done": True, "notes": notes}


def _open_job(ctx, job_no):
    j = ctx.get("job_cards", job_no)
    if j["status"] in ("complete", "invoiced"):
        raise ToolError(f"{job_no} is {j['status']}; reopen it with workshop_update_job or open a new job card")
    return j


def _unauthorised(ctx, job_no):
    return ctx.scalar("SELECT count(*) FROM job_lines WHERE job_no = ? AND NOT authorised", [job_no])
