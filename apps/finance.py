"""Finance & Payroll: invoices, payments, the ledger, commission, monthly KPIs and the day report."""
import datetime as dt

from apps import rules
from apps.common import Param, ToolError, tool

REVENUE_ACCOUNT = {"vehicle": "sales_vehicles", "service": "sales_service", "parts": "sales_parts"}
INVOICE_PREFIX = {"vehicle": "INV-V-", "service": "INV-S-", "parts": "INV-P-"}
ACCOUNTS = ["bank", "receivables", "warranty_receivable", "bmw_payables", "vehicle_stock", "parts_stock", "vat_output",
            "sales_vehicles", "sales_service", "sales_parts", "cost_of_sales"]


# ---------------------------------------------------------------- bookkeeping, used by the other systems

def post(ctx, description, ref, amount, debit, credit):
    """One double entry: `amount` into the `debit` account, out of the `credit` account."""
    amount = round(amount, 2)
    for account, dr, cr in ((debit, amount, 0), (credit, 0, amount)):
        ctx.create("ledger", date=ctx.now.date(), account=account, description=description, debit=dr, credit=cr, ref=ref)


def raise_invoice(ctx, kind, ref_id, customer_id, net):
    """Create a customer invoice and its ledger entries."""
    net = round(net, 2)
    vat = round(net * rules.VAT, 2)
    no = ctx.create("invoices", invoice_no=ctx.next_id("invoices", INVOICE_PREFIX[kind]), kind=kind, ref_id=ref_id,
                    customer_id=customer_id, net=net, vat=vat, total=round(net + vat, 2), issued_at=ctx.now)
    post(ctx, f"{kind} invoice {no}", no, net, "receivables", REVENUE_ACCOUNT[kind])
    post(ctx, f"VAT on {no}", no, vat, "receivables", "vat_output")
    return no


def settle_invoice(ctx, invoice, method):
    """The customer paid in full."""
    no = invoice["invoice_no"]
    ctx.update("invoices", no, paid_at=ctx.now, payment_method=method)
    post(ctx, f"payment {no} ({method})", no, invoice["total"], "bank", "receivables")


# ---------------------------------------------------------------- tools

@tool("finance", "List invoices.",
      status=Param("string", "unpaid, paid or any", default="unpaid", enum=["unpaid", "paid", "any"]),
      kind=Param("string", "Invoice type", default=None, enum=list(REVENUE_ACCOUNT)),
      limit=Param("integer", "Max results", default=25))
def finance_list_invoices(ctx, status="unpaid", kind=None, limit=25):
    paid = {"unpaid": False, "paid": True, "any": None}[status]
    return ctx.find("SELECT * FROM invoices", {"(paid_at IS NOT NULL) = ?": paid, "kind = ?": kind},
                    "issued_at DESC", min(limit, 100))


@tool("finance", "Record a customer payment against an invoice.", writes=True,
      invoice_no=Param("string", "Invoice number"), amount=Param("number", "Amount received GBP"),
      method=Param("string", "Payment method", enum=["card", "bank_transfer", "finance_company", "cash"]))
def finance_record_payment(ctx, invoice_no, amount, method):
    i = ctx.get("invoices", invoice_no)
    if i["paid_at"]:
        raise ToolError(f"{invoice_no} was already paid on {i['paid_at']}")
    if abs(amount - i["total"]) > 0.01:
        raise ToolError(f"amount {amount} does not match invoice total {i['total']}; part payments are not supported")
    if method == "cash" and amount > 9000:
        raise ToolError("cash over 9,000 GBP needs anti-money-laundering checks; take a bank transfer")
    settle_invoice(ctx, i, method)
    return {"invoice_no": invoice_no, "paid": True}


@tool("finance", "Ledger entries, optionally for one account and/or a date range.",
      account=Param("string", "Account", default=None, enum=ACCOUNTS),
      date_from=Param("string", "ISO date", default=None), date_to=Param("string", "ISO date", default=None),
      limit=Param("integer", "Max rows", default=30))
def finance_ledger(ctx, account=None, date_from=None, date_to=None, limit=30):
    day = lambda s: dt.date.fromisoformat(s) if s else None  # noqa: E731
    return {"entries": ctx.find("SELECT * FROM ledger", {"account = ?": account, "date >= ?": day(date_from),
                                                         "date <= ?": day(date_to)},
                                "date DESC, entry_id DESC", min(limit, 200)),
            "balances": None if account else
            ctx.rows("SELECT account, sum(debit) - sum(credit) AS balance FROM ledger GROUP BY 1 ORDER BY 1")}


@tool("finance", "Record a payment to BMW for a car or parts invoice.", writes=True,
      reference=Param("string", "BMW order or invoice number"), amount=Param("number", "GBP"),
      what=Param("string", "car or parts", enum=["car", "parts"]))
def finance_pay_bmw(ctx, reference, amount, what):
    if amount <= 0:
        raise ToolError("amount must be more than 0")
    paid = ctx.scalar("SELECT min(date) FROM ledger WHERE ref = ? AND account = 'bmw_payables' AND debit = ?",
                      [reference, round(amount, 2)])
    if paid:
        raise ToolError(f"{amount} GBP for {reference} was already paid on {paid}")
    post(ctx, f"pay BMW {what} {reference}", reference, amount, "bmw_payables", "bank")
    return {"reference": reference, "paid": amount}


@tool("finance", "Sales commission per consultant for a month: 150 GBP per car delivered plus 8% of gross "
                 "profit (price less cost less discount).",
      month=Param("string", "YYYY-MM", default=None), staff_id=Param("string", "Staff id", default=None))
def finance_commission(ctx, month=None, staff_id=None):
    month = month or ctx.now.strftime("%Y-%m")
    sql = ("SELECT d.salesperson, count(*) AS units, round(sum(d.final_price / 1.2 - v.cost_price), 2) AS gross_profit, "
           "round(count(*) * 150 + greatest(sum(d.final_price / 1.2 - v.cost_price), 0) * 0.08, 2) AS commission "
           "FROM deals d JOIN vehicles v USING (stock_no) WHERE d.status = 'delivered' "
           "AND strftime(d.delivered_at, '%Y-%m') = ? AND d.salesperson = coalesce(?, d.salesperson) GROUP BY 1 ORDER BY 1")
    return {"month": month, "rows": ctx.rows(sql, [month, staff_id])}


@tool("finance", "Monthly KPIs: cars delivered, revenue by area, workshop jobs, unpaid invoices.",
      month=Param("string", "YYYY-MM", default=None))
def finance_kpis(ctx, month=None):
    month = month or ctx.now.strftime("%Y-%m")

    def count(table, column):
        return ctx.scalar(f"SELECT count(*) FROM {table} WHERE strftime({column}, '%Y-%m') = ?", [month])
    return {
        "month": month,
        "revenue_by_kind": ctx.rows("SELECT kind, count(*) n, round(sum(net), 2) net FROM invoices "
                                    "WHERE strftime(issued_at, '%Y-%m') = ? GROUP BY 1 ORDER BY 1", [month]),
        "cars_delivered": count("deals", "delivered_at"),
        "new_leads": count("leads", "created_at"),
        "jobs_completed": count("job_cards", "closed_at"),
        "unpaid_invoices": ctx.scalar("SELECT count(*) FROM invoices WHERE paid_at IS NULL"),
        "unpaid_total": ctx.scalar("SELECT coalesce(round(sum(total),2),0) FROM invoices WHERE paid_at IS NULL"),
    }


@tool("finance", "What happened in one day (default today): leads, cars sold and at what discount, workshop jobs, "
                 "invoices, goodwill, approvals still waiting.",
      date=Param("string", "ISO date", default=None))
def finance_day_report(ctx, date=None):
    day = dt.date.fromisoformat(date) if date else ctx.now.date()

    def one(sql, *a):
        return ctx.scalar(sql, a or [day]) or 0
    return {
        "date": day,
        "new_leads": one("SELECT count(*) FROM leads WHERE created_at::DATE = ?"),
        "test_drives": one("SELECT count(*) FROM test_drives WHERE scheduled_at::DATE = ? AND status <> 'cancelled'"),
        "deals_signed": one("SELECT count(*) FROM deals WHERE signed_at::DATE = ?"),
        "sales_value": one("SELECT sum(final_price) FROM deals WHERE signed_at::DATE = ?"),
        "avg_discount_pct": round(one("SELECT avg(discount_pct) FROM deals WHERE signed_at::DATE = ?"), 2),
        "cars_delivered": one("SELECT count(*) FROM deals WHERE delivered_at::DATE = ?"),
        "jobs_opened": one("SELECT count(*) FROM job_cards WHERE opened_at::DATE = ?"),
        "jobs_completed": one("SELECT count(*) FROM job_cards WHERE closed_at::DATE = ?"),
        "jobs_open": one("SELECT count(*) FROM job_cards WHERE opened_at::DATE <= ? AND "
                         "(closed_at IS NULL OR closed_at::DATE > ?)", day, day),
        "invoiced": one("SELECT sum(total) FROM invoices WHERE issued_at::DATE = ?"),
        "unpaid": one("SELECT sum(total) FROM invoices WHERE issued_at::DATE <= ? AND "
                      "(paid_at IS NULL OR paid_at::DATE > ?)", day, day),
        "goodwill_given": one("SELECT sum(amount) FROM approvals WHERE kind = 'goodwill' AND status = 'approved' "
                              "AND decided_at::DATE = ?"),
        "approvals_decided": one("SELECT count(*) FROM approvals WHERE decided_at::DATE = ?"),
        "approvals_pending": ctx.rows(
            "SELECT approval_id, kind, ref_id, requested_by, approver, amount, pct FROM approvals WHERE "
            "requested_at::DATE <= ? AND (decided_at IS NULL OR decided_at::DATE > ?) ORDER BY requested_at", [day, day]),
        "refused_calls": one("SELECT count(*) FROM audit_log WHERE occurred_at::DATE = ? AND NOT ok"),
    }
