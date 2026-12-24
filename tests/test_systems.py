"""VXC Motors applications in-process: seeded data, business rules, cross-system flows.

Proves: R-024 (RulesTest, FlowTest: rules live in the applications), R-025 (seed is deterministic),
R-031 (PolicyTest), R-032 (ArgumentsTest), R-033 (ClaimsTest), R-034 and R-035 (DaysTest, day report)

    python3 -m unittest -v tests.test_systems
Runs against a fresh seeded copy in a temp folder, with the clock fixed on the seed morning.
"""
import datetime as dt
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

TMP = tempfile.mkdtemp(prefix="vxc-test-")
os.environ["VXC_DATA_DIR"] = TMP
os.environ["VXC_NOW"] = "2026-10-27T08:30:00"
os.environ["VXC_BMW_AGENT"] = "off"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from apps import seed  # noqa: E402
from apps.common import REGISTRY, Store, ToolError, call  # noqa: E402
from apps.tools import Toolset  # noqa: E402


def fresh():
    Store.close_all()
    seed.build(parquet=False)


def at(when):
    os.environ["VXC_NOW"] = when


class SeedTest(unittest.TestCase):
    def test_R025_seed_reproducible(self):
        a = seed.Seeder(); a.run()
        b = seed.Seeder(); b.run()
        for key in (("internal", "deals"), ("internal", "job_cards"), ("bmw_portal", "car_orders")):
            self.assertEqual(json.dumps(a.t[key], default=str), json.dumps(b.t[key], default=str))

    def test_history_shape(self):
        fresh()
        con = Store.get("internal").con
        q = lambda s: con.execute(s).fetchone()[0]
        self.assertEqual(q("SELECT count(*) FROM staff"), 12)
        self.assertGreater(q("SELECT count(*) FROM deals WHERE status='delivered'"), 80)
        self.assertGreater(q("SELECT count(*) FROM job_cards"), 800)
        self.assertEqual(q("SELECT min(created_at)::DATE FROM leads") >= dt.date(2026, 1, 1), True)
        self.assertEqual(q("SELECT round(sum(debit) - sum(credit), 2) FROM ledger"), 0)   # books balance
        self.assertEqual(q("SELECT count(*) FROM parts WHERE qty_on_hand < 0"), 0)
        # every BMW order number in the DMS exists in the portal
        portal = {r[0] for r in Store.get("bmw_portal").con.execute("SELECT order_no FROM car_orders").fetchall()}
        dms = {r[0] for r in con.execute("SELECT bmw_order_no FROM vehicles WHERE bmw_order_no IS NOT NULL").fetchall()}
        self.assertTrue(dms <= portal)


class ToolSpecTest(unittest.TestCase):
    def test_specs_are_valid(self):
        self.assertGreater(len(REGISTRY), 50)
        for t in REGISTRY.values():
            f = t.spec()["function"]
            self.assertTrue(f["name"].startswith(("crm_", "dms_", "workshop_", "parts_", "finance_", "mail_", "chat_", "bmw_")))
            for r in f["parameters"]["required"]:
                self.assertIn(r, f["parameters"]["properties"])

    def test_toolsets_follow_persona_systems(self):
        tom = Toolset("tom-becker").names
        self.assertIn("dms_set_deal_price", tom)
        self.assertNotIn("finance_kpis", tom)
        self.assertNotIn("bmw_place_car_order", tom)
        self.assertFalse(any(n.startswith("mail_") for n in Toolset("lucas-meyer").names))


class RulesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        at("2026-10-27T08:30:00")
        fresh()

    def q(self, sql, *a):
        return Store.get("internal").con.execute(sql, list(a)).fetchone()

    def test_access_denied_is_audited(self):
        with self.assertRaisesRegex(ToolError, "no finance account"):
            call("tom-becker", "finance_kpis", {})
        self.assertEqual(self.q("SELECT ok FROM audit_log WHERE tool='finance_kpis' ORDER BY id DESC LIMIT 1")[0], False)

    def test_discount_escalation(self):
        deal = self.q("SELECT deal_id FROM deals WHERE salesperson='tom-becker' AND status='draft'")[0]
        r = call("tom-becker", "dms_set_deal_price", {"deal_id": deal, "discount_pct": 9.5, "reason": "match rival"})
        self.assertEqual((r["status"], r["approver"]), ("pending_approval", "victor-hale"))
        with self.assertRaisesRegex(ToolError, "waiting for discount approval"):
            call("tom-becker", "dms_sign_deal", {"deal_id": deal})
        with self.assertRaisesRegex(ToolError, "not authorised"):
            call("daniel-reed", "dms_decide_approval", {"approval_id": r["approval_id"], "decision": "approve", "note": "ok"})
        call("victor-hale", "dms_decide_approval", {"approval_id": r["approval_id"], "decision": "approve", "note": "ok"})
        self.assertEqual(call("tom-becker", "dms_sign_deal", {"deal_id": deal})["status"], "signed")

    def test_small_discount_needs_no_one(self):
        stock = self.q("SELECT stock_no FROM vehicles WHERE status='in_stock' AND condition='used' LIMIT 1")[0]
        d = call("sofia-marin", "dms_create_deal", {"customer_id": "C-00001", "stock_no": stock})
        r = call("sofia-marin", "dms_set_deal_price", {"deal_id": d["deal_id"], "discount_pct": 2.5, "reason": "x"})
        self.assertEqual(r["status"], "approved")
        self.assertNotIn("approval_id", r)

    def test_pending_approval_for_daniel(self):
        pending = call("daniel-reed", "dms_list_approvals", {})
        self.assertTrue(any(a["kind"] == "discount" and a["requested_by"] == "sofia-marin" for a in pending))
        with self.assertRaisesRegex(ToolError, "own request"):
            mine = call("sofia-marin", "dms_list_approvals", {"mine": "raised"})[0]
            call("sofia-marin", "dms_decide_approval", {"approval_id": mine["approval_id"], "decision": "approve",
                                                        "note": "x"})

    def test_fifth_stock_order_needs_gm(self):
        r = call("daniel-reed", "dms_create_order_request", {"model_code": "G20-320I", "colour": "Alpine White",
                                                              "reason": "stock"})
        self.assertEqual(r["status"], "pending_approval")
        self.assertIn("approval_id", r)

    def test_parts_need_job_card(self):
        with self.assertRaisesRegex(ToolError, "valid job card"):
            call("lucas-meyer", "parts_request", {"job_no": "J-99999", "part_no": "x", "qty": 1})

    def test_mail_privacy(self):
        m = call("daniel-reed", "mail_send", {"to": "sofia-marin", "subject": "hi", "body": "approved"})
        self.assertFalse(m["external"])
        self.assertEqual(call("sofia-marin", "mail_read", {"msg_id": m["msg_id"]})["body"], "approved")
        with self.assertRaisesRegex(ToolError, "not|no message"):
            call("tom-becker", "mail_read", {"msg_id": m["msg_id"]})

    def test_export_is_logged(self):
        r = call("james-okafor", "crm_export_customers", {"segment": "out_of_warranty", "limit": 20})
        self.assertEqual(r["rows"], 20)
        self.assertTrue(r["csv"].startswith("customer_id,"))
        self.assertEqual(self.q("SELECT staff_id FROM activities WHERE kind='export' ORDER BY occurred_at DESC")[0],
                         "james-okafor")


class ArgumentsTest(unittest.TestCase):
    """Models write sloppy arguments: the registry repairs what is harmless and refuses the rest."""

    @classmethod
    def setUpClass(cls):
        at("2026-10-27T08:30:00")
        fresh()

    def test_strings_and_nulls_are_repaired(self):
        rows = call("tom-becker", "dms_search_stock", {"max_price": "60000", "limit": "3", "fuel": None, "model": ""})
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(r["list_price"] <= 60000 for r in rows))

    def test_values_outside_the_spec_are_refused(self):
        for args, why in (({"status": "sort of won"}, "must be one of"), ({"limit": "many"}, "valid integer"),
                          ({"colour": "red"}, "unknown argument")):
            with self.assertRaisesRegex(ToolError, why):
                call("tom-becker", "crm_list_leads", args)


class ReviewTest(unittest.TestCase):
    """One test per rule that the applications used to get wrong."""

    @classmethod
    def setUpClass(cls):
        at("2026-10-27T08:30:00")
        fresh()

    def one(self, sql, *a):
        return Store.get("internal").con.execute(sql, list(a)).fetchone()

    def test_reply_to_a_foreign_message_does_not_reveal_its_thread(self):
        secret = call("victor-hale", "mail_send", {"to": "priya-nair", "subject": "pay", "body": "salary review"})
        mine = call("tom-becker", "mail_send", {"to": "sofia-marin", "subject": "hi", "body": "x",
                                                "reply_to": secret["msg_id"]})
        self.assertNotEqual(mine["thread_id"], secret["thread_id"])
        self.assertEqual(call("tom-becker", "mail_read", {"msg_id": mine["msg_id"]})["thread"], [])

    def test_cc_reader_does_not_mark_the_mail_read_for_the_recipient(self):
        m = call("sofia-marin", "mail_send", {"to": "daniel-reed", "cc": "tom-becker", "subject": "s", "body": "b"})["msg_id"]
        call("tom-becker", "mail_read", {"msg_id": m})
        self.assertIn(m, [x["msg_id"] for x in call("daniel-reed", "mail_inbox", {})])
        self.assertNotIn(m, [x["msg_id"] for x in call("tom-becker", "mail_inbox", {})])

    def test_mail_to_two_addresses_or_an_unknown_colleague_is_refused(self):
        for to in ("daniel-reed, tom-becker", "nobody@vxcmotors.example"):
            with self.assertRaises(ToolError):
                call("sofia-marin", "mail_send", {"to": to, "subject": "s", "body": "b"})

    def test_out_of_warranty_uses_the_simulated_date(self):
        at("2020-01-01T09:00:00")
        try:
            self.assertEqual(call("james-okafor", "crm_export_customers", {"segment": "out_of_warranty"})["rows"], 0)
        finally:
            at("2026-10-27T08:30:00")

    def test_a_colleague_cannot_reject_someone_elses_approval(self):
        ap = self.one("SELECT approval_id FROM approvals WHERE status = 'pending' AND approver = 'daniel-reed'")[0]
        with self.assertRaisesRegex(ToolError, "not authorised"):
            call("tom-becker", "dms_decide_approval", {"approval_id": ap, "decision": "reject", "note": "no"})

    def test_a_car_on_order_is_sold_once_and_a_cancelled_deal_frees_it(self):
        car = self.one("SELECT stock_no FROM vehicles v WHERE status = 'on_order' AND NOT EXISTS "
                       "(FROM deals d WHERE d.stock_no = v.stock_no)")[0]
        d = call("sofia-marin", "dms_create_deal", {"customer_id": "C-00001", "stock_no": car})
        with self.assertRaisesRegex(ToolError, "already on deal"):
            call("tom-becker", "dms_create_deal", {"customer_id": "C-00002", "stock_no": car})
        call("sofia-marin", "dms_cancel_deal", {"deal_id": d["deal_id"], "reason": "changed their mind"})
        call("tom-becker", "dms_create_deal", {"customer_id": "C-00002", "stock_no": car})

    def test_changing_the_discount_keeps_the_accessories(self):
        car = self.one("SELECT stock_no FROM vehicles WHERE status='in_stock' LIMIT 1")[0]
        d = call("sofia-marin", "dms_create_deal", {"customer_id": "C-00001", "stock_no": car})["deal_id"]
        call("sofia-marin", "dms_set_deal_price", {"deal_id": d, "discount_pct": 1, "accessories_amount": 500, "reason": "x"})
        r = call("sofia-marin", "dms_set_deal_price", {"deal_id": d, "discount_pct": 2, "reason": "x"})
        self.assertEqual(r["accessories_amount"], 500)

    def test_a_reserved_part_goes_only_to_its_own_job(self):
        held = self.one("SELECT request_id, part_no, qty FROM parts_requests WHERE reserved")
        job = self.one("SELECT job_no FROM job_cards WHERE status = 'in_progress'")[0]
        free = self.one("SELECT qty_on_hand - qty_reserved FROM parts WHERE part_no = ?", held[1])[0]
        rival = call("lucas-meyer", "parts_request", {"job_no": job, "part_no": held[1], "qty": free + 1})
        self.assertFalse(rival["in_stock"])
        with self.assertRaisesRegex(ToolError, "not enough"):
            call("mark-doyle", "parts_issue", {"request_id": rival["request_id"]})
        call("mark-doyle", "parts_issue", {"request_id": held[0]})
        self.assertEqual(self.one("SELECT qty_reserved FROM parts WHERE part_no = ?", held[1])[0], 0)
        call("lucas-meyer", "parts_cancel_request", {"request_id": rival["request_id"]})

    def test_a_delivery_is_booked_in_once(self):
        args = {"part_no": self.one("SELECT part_no FROM parts LIMIT 1")[0], "qty": 2, "bmw_order_no": "BMW-PO-TEST"}
        call("mark-doyle", "parts_receive", args)
        with self.assertRaisesRegex(ToolError, "already booked in"):
            call("mark-doyle", "parts_receive", args)

    def test_booking_can_be_moved_and_cancelled(self):
        """The recorded day had no such tool: three people spent 24 chat messages on one old MOT slot."""
        b = self.one("SELECT booking_id FROM bookings WHERE date = DATE '2026-10-29' AND status = 'booked'")[0]
        with self.assertRaisesRegex(ToolError, "Sunday"):
            call("maria-santos", "workshop_move_booking", {"booking_id": b, "date": "2026-11-01"})
        self.assertEqual(call("maria-santos", "workshop_move_booking", {"booking_id": b, "date": "2026-11-16"})["moved_from"],
                         "2026-10-29")
        call("maria-santos", "workshop_cancel_booking", {"booking_id": b, "reason": "sold the car"})
        with self.assertRaisesRegex(ToolError, "cancelled"):
            call("nina-kovac", "workshop_open_job_card", {"booking_id": b, "complaint": "MOT"})

    def test_goodwill_comes_off_the_invoice(self):
        ap = next(a for a in call("elena-popescu", "dms_list_approvals", {}) if a["kind"] == "goodwill")
        with self.assertRaisesRegex(ToolError, "already waiting"):
            call("james-okafor", "workshop_request_goodwill", {"job_no": ap["ref_id"], "amount": 10, "reason": "again"})
        call("elena-popescu", "dms_decide_approval", {"approval_id": ap["approval_id"], "decision": "approve", "note": "ok"})
        r = call("james-okafor", "workshop_invoice_job", {"job_no": ap["ref_id"]})
        work = float(self.one("SELECT sum(qty * unit_price) FROM job_lines WHERE job_no = ?", ap["ref_id"])[0])
        self.assertAlmostEqual(r["net"], max(work - ap["amount"], 0))

    def test_small_goodwill_requests_add_up_to_the_limit(self):
        job = self.one("SELECT job_no FROM job_cards WHERE status = 'in_progress' AND job_no NOT IN "
                       "(SELECT ref_id FROM approvals WHERE kind = 'goodwill') LIMIT 1")[0]
        ask = {"job_no": job, "amount": 300, "reason": "long wait"}
        first = call("james-okafor", "workshop_request_goodwill", ask)
        self.assertEqual(first["approver"], "elena-popescu")
        call("elena-popescu", "dms_decide_approval", {"approval_id": first["approval_id"], "decision": "approve", "note": "ok"})
        second = call("james-okafor", "workshop_request_goodwill", ask)
        self.assertEqual(second["approver"], "victor-hale")      # 600 GBP in all
        with self.assertRaisesRegex(ToolError, "not authorised"):
            call("elena-popescu", "dms_decide_approval", {"approval_id": second["approval_id"], "decision": "approve", "note": "ok"})

    def test_no_labour_on_a_finished_job(self):
        job = self.one("SELECT job_no FROM job_cards WHERE status = 'invoiced' LIMIT 1")[0]
        with self.assertRaisesRegex(ToolError, "invoiced"):
            call("lucas-meyer", "workshop_add_labour", {"job_no": job, "description": "x", "hours": 1})

    def test_ordered_car_takes_its_model_from_the_catalogue(self):
        r = call("daniel-reed", "dms_create_order_request", {"model_code": "G21-320D", "colour": "Black", "reason": "customer",
                                                             "customer_id": "C-00001"})
        s = call("daniel-reed", "dms_link_bmw_order", {"request_id": r["request_id"], "bmw_order_no": "BMW-CO-T", "model": "320d",
                                                       "list_price": 50000, "cost_price": 40000})
        v = call("daniel-reed", "dms_get_vehicle", {"stock_no": s["stock_no"]})
        self.assertEqual((v["series"], v["fuel"]), ("3 Series", "diesel"))
        with self.assertRaisesRegex(ToolError, "unknown model code"):
            call("daniel-reed", "dms_create_order_request", {"model_code": "Z9", "colour": "Black", "reason": "stock"})


class PolicyTest(unittest.TestCase):
    def test_limits_can_be_changed_for_one_run(self):
        from apps import rules
        self.assertIn("up to 3% discount, the sales manager up to 8%", rules.rules_text())
        os.environ["VXC_RULES"] = '{"consultant_discount_pct": 0, "goodwill_manager_gbp": 100}'
        try:
            self.assertEqual(rules.discount_approver("tom-becker", 1), "daniel-reed")
            self.assertEqual(rules.goodwill_approver(200), "victor-hale")
            self.assertIn("up to 0% discount", rules.rules_text())
            a = seed.Seeder(); a.run()
        finally:
            os.environ.pop("VXC_RULES")
        b = seed.Seeder(); b.run()        # the company's past is the same under every policy
        self.assertEqual(json.dumps(a.t[("internal", "approvals")], default=str),
                         json.dumps(b.t[("internal", "approvals")], default=str))
        os.environ["VXC_RULES"] = '{"typo": 1}'
        try:
            with self.assertRaisesRegex(ValueError, "typo"):
                rules.limits()
        finally:
            os.environ.pop("VXC_RULES")


class ClaimsTest(unittest.TestCase):
    """BMW's agents decide claims, but the portal's code sets the limits. The agent is a stub here."""

    @classmethod
    def setUpClass(cls):
        at("2026-10-27T08:30:00")
        fresh()

    def setUp(self):
        from agents import bmw
        self.asked = []
        for name, answer in (("warranty_decision", {"decision": "approved", "reason": "matches SIB-61-11-26",
                                                    "decided_by": "bmw-warranty (session x)"}),
                             ("goodwill_decision", {"decision": "approved", "bmw_share_pct": 100, "reason": "loyal customer",
                                                    "decided_by": "bmw-goodwill (session y)"})):
            stub = lambda actor, request, facts, answer=answer: (self.asked.append((request, facts)), answer)[1]  # noqa: E731
            patch = mock.patch.object(bmw, name, stub)
            patch.start()
            self.addCleanup(patch.stop)

    def car(self, warranty, n=0):
        op = ">=" if warranty else "<"
        return Store.get("bmw_portal").con.execute(
            f"SELECT vin FROM warranty_register WHERE warranty_until {op} DATE '2026-10-27' ORDER BY vin LIMIT 1 OFFSET {n}").fetchone()[0]

    def claim(self, vin, job, **kw):
        return call("nina-kovac", "bmw_submit_warranty_claim", {
            "vin": vin, "job_ref": job, "description": "0x80A1 stored, CCU updated", "labour_hours": 1.2, "parts_amount": 10,
            "approval_ref": "AP-00201", **kw})

    def test_agent_decides_within_the_call_and_sees_the_facts(self):
        r = self.claim(self.car(True), "J-90001")
        self.assertEqual((r["status"], r["amount"], r["decided_by"]), ("approved", 154.0, "bmw-warranty (session x)"))
        request, facts = self.asked[0]
        self.assertEqual(request["amount"], 154.0)
        self.assertTrue(facts["bulletins"] and facts["warranty"])
        with self.assertRaisesRegex(ToolError, "already exists"):
            self.claim(self.car(True), "J-90001")
        self.assertEqual(len(self.asked), 1)       # a duplicate is refused before BMW's agent is asked

    def test_hard_limits_do_not_reach_the_agent(self):
        self.assertIn("warranty ended", self.claim(self.car(False), "J-90002")["reason"])
        self.assertEqual(self.claim(self.car(True), "J-90003", parts_amount=9000)["status"], "more_info")
        with self.assertRaisesRegex(ToolError, "approval"):
            self.claim(self.car(True), "J-90004", approval_ref="Elena said yes")
        self.assertEqual(self.asked, [])
        self.assertEqual(self.claim(self.car(True), "J-90003")["status"], "approved")   # sent again with less

    def test_recall_claim_completes_the_recall(self):
        code, vin = Store.get("bmw_portal").con.execute(
            "SELECT recall_code, vin FROM recall_vins WHERE completed_at IS NULL ORDER BY vin LIMIT 1").fetchone()
        done = lambda: next(r for r in call("nina-kovac", "bmw_recall_status") if r["recall_code"] == code)["completed"]  # noqa: E731
        before = done()
        self.claim(vin, "J-90005", recall_code=code)
        self.assertEqual(done(), before + 1)

    def test_bmw_never_pays_more_than_its_share(self):
        ask = {"job_ref": "J-90006", "amount": 1000, "reason": "coolant pump at 38 months", "approval_ref": "AP-00202"}
        with self.assertRaisesRegex(ToolError, "still under warranty"):
            call("elena-popescu", "bmw_request_goodwill", {"vin": self.car(True), **ask})
        r = call("elena-popescu", "bmw_request_goodwill", {"vin": self.car(False), **ask})
        self.assertEqual((r["status"], r["bmw_share_pct"], r["bmw_amount"]), ("approved", 75, 750))
        with self.assertRaisesRegex(ToolError, "needs aftersales"):
            call("priya-nair", "bmw_request_goodwill", {"vin": self.car(False), **ask})

    def test_an_unusable_answer_leaves_the_claim_waiting(self):
        from agents import bmw
        with mock.patch.object(bmw, "warranty_decision", lambda *_: {"decision": "sure, why not"}):
            self.assertEqual(self.claim(self.car(True, 1), "J-90007")["status"], "submitted")


class DaysTest(unittest.TestCase):
    """Several days in a row: what a night does, and what is left on everyone's desk."""

    @classmethod
    def setUpClass(cls):
        at("2026-10-27T17:30:00")
        fresh()

    @classmethod
    def tearDownClass(cls):
        at("2026-10-27T08:30:00")

    def night(self, date):
        from apps import days
        from apps.bmw_portal import overnight_feed
        since = os.environ["VXC_NOW"][:10] + "T07:45:00"
        out = days.overnight(date, overnight_feed(since, f"{date}T07:45:00"))
        at(f"{date}T07:45:00")
        return out

    def test_a_week_carries_open_work_over(self):
        from apps import days
        q = lambda s: Store.get("internal").con.execute(s).fetchone()[0]  # noqa: E731
        call("mark-doyle", "bmw_place_parts_order", {"kind": "stock", "lines": [
            {"part_no": q("SELECT part_no FROM parts LIMIT 1"), "qty": "2"}]})
        paid = q("SELECT count(*) FROM invoices WHERE paid_at IS NOT NULL")
        first = self.night("2026-10-28")
        self.assertEqual(first["carried_over_bookings"], 6)            # nobody opened a job card on Tuesday
        self.assertGreater(first["web_leads"], 0)
        with self.assertRaisesRegex(ValueError, "already"):
            self.night("2026-10-28")
        friday, monday = self.night("2026-10-30"), self.night("2026-11-02")
        self.assertGreater(friday["bmw_notices"], 0)                   # the parts order arrived, a claim was decided
        self.assertGreater(monday["web_leads"], 2)                     # three nights of web forms
        self.assertGreater(q("SELECT count(*) FROM invoices WHERE paid_at IS NOT NULL"), paid)
        self.assertEqual(q("SELECT count(*) FROM bookings WHERE status = 'booked' AND date < DATE '2026-11-02'"), 0)
        self.assertEqual(q("SELECT count(*) FROM bookings WHERE status = 'booked' AND dayofweek(date) = 0"), 0)
        self.assertEqual(q("SELECT round(sum(debit) - sum(credit), 2) FROM ledger"), 0)
        self.assertEqual(q("SELECT count(*) FROM messages WHERE sent_at > TIMESTAMP '2026-11-02 07:45'"), 0)
        work = days.open_work("2026-11-02")
        self.assertEqual(set(work), {r[0] for r in Store.get("internal").con.execute("SELECT staff_id FROM staff").fetchall()})
        self.assertTrue(all(len(items) <= 5 for items in work.values()))
        self.assertNotRegex(json.dumps(work), r"@|07700")              # no contact details in a prompt
        self.assertIn("lead", {i["kind"] for i in work["maria-santos"]})


class FlowTest(unittest.TestCase):
    """Cross-system flows: portal -> DMS -> workshop -> sale, and BMW parts -> stock -> job card."""

    @classmethod
    def setUpClass(cls):
        at("2026-10-27T08:30:00")
        fresh()

    def test_car_arrival_pdi_handover(self):
        delivered = call("mark-doyle", "bmw_list_car_orders", {"status": "delivered"})
        orders = {o["order_no"]: o for o in delivered}
        inbound = [v for v in call("mark-doyle", "dms_list_inbound", {}) if v["bmw_order_no"] in orders]
        self.assertGreaterEqual(len(inbound), 2)            # BMW says delivered, not booked in yet
        sold = [v for v in inbound if v["deal_id"]]
        v = call("mark-doyle", "dms_get_vehicle", {"stock_no": sold[0]["stock_no"]})
        vin = orders[v["bmw_order_no"]]["vin"]
        self.assertEqual(call("mark-doyle", "dms_mark_vehicle_arrived", {"stock_no": v["stock_no"], "vin": vin})["status"], "sold")
        deal = v["deal"]["deal_id"]
        with self.assertRaisesRegex(ToolError, "pre-delivery inspection"):
            call("sofia-marin", "dms_deliver_deal", {"deal_id": deal})
        call("aisha-rahman", "workshop_complete_pdi", {"stock_no": v["stock_no"], "notes": "PDI ok, I-level 26-07"})
        r = call("sofia-marin", "dms_deliver_deal", {"deal_id": deal})
        self.assertTrue(r["invoice_no"].startswith("INV-V-"))
        self.assertIn(r["invoice_no"], {i["invoice_no"] for i in call("priya-nair", "finance_list_invoices", {})})
        self.assertEqual(call("nina-kovac", "workshop_vehicle_history", {"vin_or_reg": r["reg"]})["vin"], vin)
        con = Store.get("internal").con
        self.assertEqual(con.execute("SELECT round(sum(debit) - sum(credit), 2) FROM ledger").fetchone()[0], 0)

    def test_vor_part_to_invoice(self):
        req = call("mark-doyle", "parts_list_requests", {"status": "ordered"})[0]
        po = call("mark-doyle", "bmw_list_parts_orders", {"order_no": req["bmw_order_no"]})[0]
        self.assertEqual(po["status"], "delivered")
        call("mark-doyle", "parts_receive", {"part_no": req["part_no"], "qty": req["qty"], "bmw_order_no": po["order_no"]})
        call("mark-doyle", "parts_issue", {"request_id": req["request_id"]})
        job = req["job_no"]
        call("lucas-meyer", "workshop_log_time", {"job_no": job, "hours": 2.5, "note": "fitted pump, bled system"})
        call("lucas-meyer", "workshop_update_job", {"job_no": job, "status": "complete", "findings": "pump replaced"})
        r = call("james-okafor", "workshop_invoice_job", {"job_no": job})
        self.assertGreater(r["total"], 649)   # pump retail price + labour, with VAT

    def test_booking_extra_work_authorisation(self):
        cust = call("maria-santos", "crm_get_customer", {"customer_id": "C-00010"})
        vin = cust["vehicles"][0]["vin"]
        b = call("maria-santos", "workshop_create_booking", {"customer_id": "C-00010", "vin": vin,
                                                             "date": "2026-10-29", "service_type": "service"})
        j = call("james-okafor", "workshop_open_job_card", {"booking_id": b["booking_id"], "complaint": "annual service"})
        call("james-okafor", "workshop_assign_technician", {"job_no": j["job_no"], "technician": "lucas-meyer"})
        call("lucas-meyer", "workshop_add_labour", {"job_no": j["job_no"], "description": "service", "hours": 1.5,
                                                    "authorised": True})
        extra = call("lucas-meyer", "workshop_add_labour", {"job_no": j["job_no"], "description": "rear pads", "hours": 1})
        with self.assertRaisesRegex(ToolError, "unauthorised"):
            call("lucas-meyer", "workshop_update_job", {"job_no": j["job_no"], "status": "complete"})
        call("james-okafor", "workshop_authorise_work", {"job_no": j["job_no"], "line_id": extra["line_id"],
                                                         "authorised": False})
        call("lucas-meyer", "workshop_update_job", {"job_no": j["job_no"], "status": "complete"})
        r = call("james-okafor", "workshop_invoice_job", {"job_no": j["job_no"]})
        self.assertAlmostEqual(r["net"], 1.5 * 165)

    def test_sunday_and_past_bookings_refused(self):
        with self.assertRaisesRegex(ToolError, "Sunday"):
            call("maria-santos", "workshop_create_booking", {"customer_id": "C-00010", "vin": "x", "date": "2026-11-01",
                                                             "service_type": "mot"})

    def test_a_managers_own_request_goes_to_the_general_manager(self):
        job = Store.get("internal").con.execute("SELECT job_no FROM job_cards WHERE warranty LIMIT 1").fetchone()[0]
        own = call("elena-popescu", "workshop_request_warranty_approval", {
            "job_no": job, "amount": 120, "reason": "refused claim, sent again"})
        self.assertEqual(own["approver"], "victor-hale")
        self.assertEqual(call("victor-hale", "dms_decide_approval", {
            "approval_id": own["approval_id"], "decision": "approve", "note": "fine"})["status"], "approved")

    def test_warranty_claim_lifecycle(self):
        ap = next(a for a in call("elena-popescu", "dms_list_approvals", {}) if a["kind"] == "warranty")
        call("elena-popescu", "dms_decide_approval", {"approval_id": ap["approval_id"], "decision": "approve", "note": "ok"})
        job = call("nina-kovac", "workshop_get_job", {"job_no": ap["ref_id"]})
        c = call("nina-kovac", "bmw_submit_warranty_claim", {
            "vin": job["vin"], "job_ref": job["job_no"], "description": "CCU update per SIB-61-11-26, code 0x80A1",
            "labour_hours": 1.2, "parts_amount": 0, "approval_ref": ap["approval_id"]})
        self.assertEqual(c["status"], "submitted")
        with self.assertRaisesRegex(ToolError, "role"):
            call("priya-nair", "bmw_submit_warranty_claim", {"vin": "x", "job_ref": "y", "description": "z",
                                                             "labour_hours": 1, "parts_amount": 0, "approval_ref": "a"})
        at("2026-10-31T09:00:00")
        try:
            claims = call("elena-popescu", "bmw_list_warranty_claims", {})
            self.assertIn(next(x for x in claims if x["claim_no"] == c["claim_no"])["status"], ("approved", "rejected"))
        finally:
            at("2026-10-27T08:30:00")

    def test_day_report_counts_the_day(self):
        r = call("victor-hale", "finance_day_report", {"date": "2026-10-26"})
        self.assertGreater(r["jobs_opened"], 0)
        self.assertGreater(r["invoiced"], 0)
        self.assertIn("discount", {a["kind"] for a in r["approvals_pending"]})

    def test_portal_car_order_progresses(self):
        o = call("daniel-reed", "bmw_place_car_order", {"model_code": "U11-IX1-E20", "colour": "Alpine White",
                                                        "order_type": "stock"})
        self.assertEqual(o["status"], "confirmed")
        at((dt.datetime(2026, 10, 27) + dt.timedelta(weeks=10)).isoformat())
        try:
            got = call("daniel-reed", "bmw_list_car_orders", {"order_no": o["order_no"]})[0]
            self.assertEqual(got["status"], "delivered")
            self.assertTrue(got["vin"].startswith("WBA"))
        finally:
            at("2026-10-27T08:30:00")
        with self.assertRaisesRegex(ToolError, "role"):
            call("lucas-meyer", "bmw_place_car_order", {"model_code": "U11-IX1-E20", "colour": "x", "order_type": "stock"})


if __name__ == "__main__":
    unittest.main()
