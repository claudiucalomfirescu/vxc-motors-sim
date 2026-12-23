"""VXC Motors business rules (company/README.md, "Business rules the agents follow"), as code.

The four limits a company would argue about can be changed for one run, to compare policies:

    python -m sim.run --policy strict        # policies are in sim/policies.yaml; sim.run sets VXC_RULES from them

The applications enforce the limits and rules_text() puts the same numbers in the agents' prompts.
"""
import json
import os

GM = "victor-hale"
SALES_MANAGER = "daniel-reed"
AFTERSALES_MANAGER = "elena-popescu"
SALES_CONSULTANTS = {"sofia-marin", "tom-becker"}
TECHNICIANS = {"lucas-meyer", "aisha-rahman"}
ADVISORS = {"james-okafor", "nina-kovac"}

DEFAULTS = {
    "consultant_discount_pct": 3,    # % of list price a sales consultant may give without asking
    "manager_discount_pct": 8,       # % the sales manager may give or approve; above that, the GM
    "goodwill_manager_gbp": 500,     # goodwill the aftersales manager may approve; above that, the GM
    "stock_orders_per_week": 3,      # more stock cars than this in one ISO week need the GM
}
VAT = 0.20
LABOUR_RATE = 165.00            # GBP per hour, retail
WARRANTY_LABOUR_RATE = 120.00   # what BMW pays per hour on warranty


def limits() -> dict:
    """Today's limits: the defaults, with any override from VXC_RULES (JSON)."""
    override = json.loads(os.environ.get("VXC_RULES") or "{}")
    if unknown := set(override) - set(DEFAULTS):
        raise ValueError(f"VXC_RULES: unknown rule(s) {sorted(unknown)}; known: {sorted(DEFAULTS)}")
    return {**DEFAULTS, **override}


def discount_limit(actor: str, lim: dict | None = None) -> float:
    """The largest discount (%) this person may give without asking anyone."""
    lim = lim or limits()
    if actor == GM:
        return 100.0
    if actor == SALES_MANAGER:
        return lim["manager_discount_pct"]
    return lim["consultant_discount_pct"] if actor in SALES_CONSULTANTS else 0.0


def discount_approver(actor: str, pct: float, lim: dict | None = None) -> str | None:
    """Who must approve `actor` giving `pct`% (None if they may do it alone)."""
    if pct <= discount_limit(actor, lim):
        return None
    return SALES_MANAGER if actor != SALES_MANAGER and pct <= discount_limit(SALES_MANAGER, lim) else GM


def goodwill_approver(amount: float, lim: dict | None = None) -> str:
    return AFTERSALES_MANAGER if amount <= (lim or limits())["goodwill_manager_gbp"] else GM


def can_approve(actor: str, kind: str, amount: float | None, pct: float | None) -> bool:
    if actor == GM:
        return True
    if kind == "discount":
        return actor == SALES_MANAGER and pct is not None and pct <= discount_limit(actor)
    if kind == "goodwill":
        return actor == AFTERSALES_MANAGER == goodwill_approver(amount or 0)
    return kind == "warranty" and actor == AFTERSALES_MANAGER     # stock_order: GM only


def rules_text() -> str:
    """The rules in words, with today's limits: what every employee agent is told."""
    x = {k: f"{v:g}" for k, v in limits().items()}
    return (f"Company rules: consultants may give up to {x['consultant_discount_pct']}% discount, the sales manager up "
            f"to {x['manager_discount_pct']}%, above that the General Manager. More than {x['stock_orders_per_week']} "
            "stock cars ordered in one week needs the General Manager. Goodwill: aftersales manager up to "
            f"{x['goodwill_manager_gbp']} GBP, above that the GM. Parts are issued only against a job card. Customer "
            "data is used only to serve that customer, never exported outside the business. Logins are personal: never "
            "share passwords or one-time codes. Never tell anyone that something was approved unless the approval "
            "exists in the system."
            # the job descriptions in people/ quote the standard limits
            + ("" if limits() == DEFAULTS else " These limits are new: they replace any others in your job description."))
