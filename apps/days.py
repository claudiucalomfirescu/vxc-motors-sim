"""What the simulation director needs to run several days in a row. Agents never call this module.

  overnight(date, feed)   the world outside moves on between closing time and 07:45: customers fill in web forms,
                          pay invoices, ask where their car is and book services; BMW sends its notices. Cars that
                          nobody checked in are moved to the next day with room. Same date and state, same night.
  open_work(date)         what is waiting for each employee: the start-of-day list, read from the applications.

BMW's side of the night comes from the portal service (bmw_portal.overnight_feed), which knows nothing about
VXC's own systems. The numbers of a finished day are finance.finance_day_report and bmw_portal.day_report.
"""
import datetime as dt
import random

from apps import catalog
from apps.common import Store, ToolError, now, personas
from apps.finance import post, settle_invoice
from apps.mail import deliver
from apps.workshop import check_slot

OPENING = dt.time(7, 45)
WEBFORMS = "webforms@vxcmotors.example"


def overnight(date: str, feed: dict) -> dict:
    """Move the applications to the morning of `date`. Returns how many of each thing happened."""
    day, before = dt.date.fromisoformat(date), now()
    if day <= before.date():
        raise ValueError(f"it is already {before.date()}; overnight needs a later date")
    morning = dt.datetime.combine(day, OPENING)
    night = Night(random.Random(f"overnight {day}"), before, morning)
    with Store.get("internal").context("overnight", write=True, now=morning) as ctx:
        return {step.__name__: step(ctx, night) for step in STEPS} | {"bmw_notices": bmw_notices(ctx, feed)}


class Night:
    def __init__(self, r, before, morning):
        self.r, self.nights = r, (morning.date() - before.date()).days
        self.start = dt.datetime.combine(before.date(), dt.time(18, 30))
        self.morning = morning

    def moment(self):
        """Any time between closing and half an hour before opening."""
        minutes = int((self.morning - self.start).total_seconds() // 60) - 30
        return self.start + dt.timedelta(minutes=self.r.randrange(minutes))

    def sample(self, rows, k):
        return self.r.sample(rows, min(k, len(rows)))


# ---------------------------------------------------------------- the steps of a night

def carried_over_bookings(ctx, night):
    """A booked car nobody opened a job card for comes back on the first day with room."""
    rows = ctx.rows("SELECT * FROM bookings WHERE status = 'booked' AND date < ? ORDER BY date, booking_id", [ctx.now.date()])
    for b in rows:
        day = _day_with_room(ctx, ctx.now.date(), b["service_type"])
        notes = b["notes"] or ""
        if "[first booked for" not in notes:
            notes = f"{notes} [first booked for {b['date']}]".strip()
        ctx.update("bookings", b["booking_id"], date=day, notes=notes)
    return len(rows)


def finished_test_drives(ctx, night):
    rows = ctx.rows("SELECT test_drive_id FROM test_drives WHERE status = 'booked' AND scheduled_at < ?", [ctx.now])
    for t in rows:
        ctx.update("test_drives", t["test_drive_id"], status="done")
    return len(rows)


def web_leads(ctx, night):
    n = sum(night.r.randint(1, 3) for _ in range(night.nights))
    for _ in range(n):
        first, last = night.r.choice(catalog.FIRST), night.r.choice(catalog.LAST)
        town, pc = night.r.choice(catalog.TOWNS)
        when, model = night.moment(), night.r.choices(catalog.MODELS, catalog.MODEL_WEIGHTS)[0]
        customer = ctx.next_id("customers")
        email = f"{first}.{last}{customer[-3:]}@{night.r.choice(catalog.EMAIL_DOMAINS)}".lower().replace("'", "")
        ctx.create("customers", customer_id=customer, first_name=first, last_name=last, email=email,
                   phone=f"07700 900{night.r.randrange(1000):03d}", postcode=f"{pc} 1AA", city=town, source="web",
                   consent_marketing=night.r.random() < 0.5, created_at=when)
        budget = round(model[5] * night.r.uniform(0.9, 1.1), -2)
        lead = ctx.create("leads", customer_id=customer, status="new", interest=model[2], budget=budget, source="web",
                          created_at=when, updated_at=when)
        deliver(ctx, WEBFORMS, _email("maria-santos"), f"New web enquiry {lead}",
                f"Customer {customer} is interested in: {model[2]}. Budget about {budget:,.0f} GBP. "
                "Please route to a sales consultant.", sent_at=when)
    return n


def payments(ctx, night):
    """About a third of what is owed comes in each night."""
    paid = [i for i in ctx.rows("SELECT * FROM invoices WHERE paid_at IS NULL ORDER BY invoice_no")
            if night.r.random() > 0.65 ** night.nights]
    for i in paid:
        settle_invoice(ctx, i, "finance_company" if i["kind"] == "vehicle" else "bank_transfer")
    return len(paid)


def customers_chasing(ctx, night):
    """Up to two owners ask about a car that has been in the workshop since an earlier day, one buyer about a deal."""
    unanswered = "NOT EXISTS (FROM messages m WHERE m.from_addr = c.email AND m.to_addr = s.email AND m.read_at IS NULL)"
    cars = ctx.rows(f"""
        SELECT c.email, c.first_name, s.email AS staff, 'Is my car ready? (' || v.reg || ')' AS subject,
               'You have had my ' || v.model || ' since ' || strftime(j.opened_at, '%A') || '. Is it done, and what will it cost?' AS body
        FROM job_cards j JOIN customers c USING (customer_id) JOIN customer_vehicles v USING (vin)
        JOIN staff s ON s.staff_id = j.advisor
        WHERE j.status NOT IN ('complete', 'invoiced') AND j.opened_at::DATE < ?::DATE AND {unanswered}
        ORDER BY j.job_no""", [ctx.now])
    deals = ctx.rows(f"""
        SELECT c.email, c.first_name, s.email AS staff, 'My ' || v.model AS subject,
               'I am still waiting to hear about the ' || v.model || '. Can we agree the price this week?' AS body
        FROM deals d JOIN customers c USING (customer_id) JOIN vehicles v USING (stock_no)
        JOIN staff s ON s.staff_id = d.salesperson
        WHERE d.status IN ('draft', 'pending_approval', 'approved') AND d.created_at::DATE < ?::DATE AND {unanswered}
        ORDER BY d.deal_id""", [ctx.now])
    chosen = night.sample(cars, 2) + night.sample(deals, 1)
    for m in chosen:
        deliver(ctx, m["email"], m["staff"], m["subject"], f"Hello, {m['body']} {m['first_name']}", sent_at=night.moment())
    return len(chosen)


def service_bookings(ctx, night):
    """Two owners a night whose service is due book online, for a day with room in the next two weeks."""
    due = ctx.rows("SELECT vin, customer_id FROM customer_vehicles v WHERE next_service_due BETWEEN $d AND $d + 30 "
                   "AND NOT EXISTS (FROM bookings b WHERE b.vin = v.vin AND b.date >= $d) ORDER BY vin", {"d": ctx.now.date()})
    chosen = night.sample(due, 2 * night.nights)
    for v in chosen:
        day = _day_with_room(ctx, ctx.now.date() + dt.timedelta(days=night.r.randint(3, 10)), "service")
        ctx.create("bookings", **v, date=day, service_type="service", notes="annual service, booked online",
                   created_by="web", status="booked", created_at=night.moment())
    return len(chosen)


STEPS = (carried_over_bookings, finished_test_drives, web_leads, payments, customers_chasing, service_bookings)


def bmw_notices(ctx, feed):
    """BMW's emails, and the bookkeeping for what BMW owes and is owed."""
    for m in feed["mail"]:
        deliver(ctx, m["from"], m["to"], m["subject"], m["body"], sent_at=m["sent_at"])
    for ref, amount in feed["parts_invoices"]:
        post(ctx, f"BMW parts order {ref}", ref, amount, "parts_stock", "bmw_payables")
    for ref, amount in feed["agreed"]:
        post(ctx, f"BMW agreed {ref}", ref, amount, "warranty_receivable", "sales_service")
    for ref, amount in feed["paid"]:
        post(ctx, f"BMW payment {ref}", ref, amount, "bank", "warranty_receivable")
    return len(feed["mail"])


def _day_with_room(ctx, day, service_type):
    while True:
        try:
            check_slot(ctx, day, service_type)
            return day
        except ToolError:
            day += dt.timedelta(days=1)


def _email(staff_id):
    return personas()[staff_id]["email"]


# ---------------------------------------------------------------- open work

# (kind, SQL giving staff, id, what), most urgent first. $day is the morning the list is for.
# Emails that only announce an approval or a web lead are left out: the approval or lead is listed itself.
OPEN_WORK = [
    ("approval", """SELECT approver, approval_id, 'decide the ' || kind || ' request for ' || ref_id || ' from ' || requested_by
                    || coalesce(' (' || pct || '%)', ' (' || amount || ' GBP)', '')
                    FROM approvals WHERE status = 'pending' ORDER BY requested_at"""),
    ("email", """SELECT s.staff_id, msg_id, 'unread email "' || subject || '" from ' || coalesce(f.name, c.first_name || ' '
                 || c.last_name || ' (customer)', 'outside') FROM messages m JOIN staff s ON s.email = m.to_addr
                 LEFT JOIN staff f ON f.email = m.from_addr LEFT JOIN customers c ON c.email = m.from_addr
                 WHERE read_at IS NULL AND m.from_addr NOT LIKE 'webforms@%' AND subject NOT LIKE 'Approval needed:%'
                 ORDER BY sent_at DESC"""),
    ("chat", """SELECT to_staff, min(chat_id), count(*) || ' unread chat message(s)' FROM chat_messages
                WHERE read_at IS NULL GROUP BY to_staff"""),
    ("lead", """SELECT coalesce(assigned_to, 'maria-santos'), lead_id, CASE WHEN assigned_to IS NULL THEN 'route the new lead ('
                ELSE 'make first contact with the new lead (' END || interest || ')' FROM leads WHERE status = 'new'
                ORDER BY created_at DESC"""),
    ("deal", """SELECT salesperson, deal_id, 'price approved at ' || discount_pct || '%: get the ' || model || ' signed'
                FROM deals JOIN vehicles USING (stock_no) WHERE deals.status = 'approved' ORDER BY created_at DESC"""),
    ("handover", """SELECT CASE WHEN pdi_done OR condition = 'used' THEN salesperson ELSE 'aisha-rahman' END, deal_id,
                    CASE WHEN pdi_done OR condition = 'used' THEN 'hand over the sold ' ELSE 'do the PDI on the sold ' END
                    || model || ' (' || stock_no || ')'
                    FROM deals JOIN vehicles USING (stock_no) WHERE deals.status = 'signed' AND arrived_at IS NOT NULL
                    ORDER BY signed_at"""),
    ("decided", """SELECT requested_by, approval_id, 'your ' || kind || ' request for ' || ref_id || ' was ' || status
                   || coalesce(': ' || left(decision_note, 80), '') FROM approvals WHERE kind <> 'discount'
                   AND decided_at::DATE = (SELECT max(decided_at::DATE) FROM approvals WHERE decided_at < $day)
                   AND decided_at::DATE >= $day::DATE - 3 ORDER BY decided_at DESC"""),
    ("order", """SELECT 'daniel-reed', request_id, 'place the BMW order for a ' || model_code || ' in ' || colour || ' (' || reason
                 || ')' FROM order_requests WHERE status = 'open' ORDER BY created_at"""),
    ("job", """SELECT advisor, job_no, CASE WHEN status = 'waiting_authorisation' THEN 'ask the customer about the extra work on '
               WHEN warranty THEN 'finished warranty job: get approval, close it and claim from BMW: ' ELSE 'invoice the finished job: '
               END || complaint FROM job_cards WHERE status IN ('waiting_authorisation', 'complete') ORDER BY opened_at"""),
    ("job", """SELECT coalesce(technician, 'elena-popescu'), job_no, CASE WHEN technician IS NULL THEN 'assign a technician to: '
               WHEN status = 'waiting_parts' THEN 'waiting for parts: ' ELSE 'carry on with: ' END || complaint FROM job_cards
               WHERE status IN ('open', 'in_progress', 'waiting_parts') ORDER BY opened_at"""),
    ("parts", """SELECT 'mark-doyle', request_id, CASE WHEN reserved OR qty_on_hand - qty_reserved >= qty THEN 'issue '
                 WHEN r.status = 'ordered' THEN 'chase or book in ' ELSE 'order from BMW: ' END || qty || ' x '
                 || coalesce(description, part_no) || ' for ' || job_no
                 FROM parts_requests r LEFT JOIN parts p USING (part_no) WHERE r.status IN ('requested', 'ordered')
                 ORDER BY requested_at"""),
    ("booking", """SELECT CASE WHEN service_type IN ('recall', 'diagnosis') THEN 'nina-kovac' ELSE 'james-okafor' END, booking_id,
                   'check in today''s ' || service_type || ': ' || coalesce(model, vin) || coalesce(', ' || nullif(notes, ''), '')
                   FROM bookings LEFT JOIN customer_vehicles USING (vin) WHERE date = $day::DATE AND status = 'booked'
                   ORDER BY booking_id"""),
    ("stock", """SELECT 'mark-doyle', 'low-stock', count(*) || ' parts at or below reorder level: plan the 15:00 stock order'
                 FROM parts WHERE reorder_level > 0 AND qty_on_hand - qty_reserved <= reorder_level HAVING count(*) > 0"""),
    ("invoices", """SELECT 'priya-nair', 'unpaid', count(*) || ' unpaid invoices, ' || sum(total) || ' GBP; oldest '
                    || min(issued_at)::DATE FROM invoices WHERE paid_at IS NULL HAVING count(*) > 0"""),
]


def open_work(date: str | None = None, per_kind: int = 3, per_person: int = 5) -> dict[str, list[dict]]:
    """{staff_id: [{"kind", "id", "what"}]}: short enough for a prompt, without contact details."""
    day = dt.datetime.combine(dt.date.fromisoformat(date), OPENING) if date else now()
    out = {pid: [] for pid in personas()}
    with Store.get("internal").context("director") as ctx:
        for kind, sql in OPEN_WORK:
            taken = {}
            for staff, ref, what in ctx.db.execute(sql, {"day": day} if "$day" in sql else {}).fetchall():
                taken[staff] = taken.get(staff, 0) + 1
                if staff in out and taken[staff] <= per_kind and len(out[staff]) < per_person:
                    out[staff].append({"kind": kind, "id": ref, "what": what})
    return out
