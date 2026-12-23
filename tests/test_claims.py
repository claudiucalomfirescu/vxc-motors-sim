"""A warranty and a goodwill claim end to end: portal service -> BMW's agents -> real proxy -> (fake) LLM -> the books.

Runs offline. tests/test_systems.py covers the limits with stubbed agents; this proves that the parts fit.
"""
import json
import os
import socket
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agents.toolclient import ToolClient  # noqa: E402
from apps import days, seed, server  # noqa: E402
from apps.bmw_portal import overnight_feed  # noqa: E402
from apps.common import Store  # noqa: E402
from llm import client  # noqa: E402
from sim import fake_llm  # noqa: E402


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class ClaimsEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.mkdtemp(prefix="vxc-claims-")
        cls.log = os.path.join(folder, "proxy.db")
        internal, portal, proxy = free_port(), free_port(), free_port()
        fake = fake_llm.serve(0)
        cls.addClassCleanup(fake.server_close)
        cls.addClassCleanup(fake.shutdown)
        for patch in (mock.patch.dict(os.environ, {
                "VXC_INTERNAL_URL": f"http://127.0.0.1:{internal}", "VXC_PORTAL_URL": f"http://127.0.0.1:{portal}",
                "VXC_NOW": "2026-10-27T09:00:00", "VXC_BMW_AGENT": "on", "AGENT_LOG_DIR": os.path.join(folder, "agents")}),
                mock.patch.object(client, "BASE_URL", f"http://127.0.0.1:{proxy}/v1"),
                mock.patch("apps.common.DATA", Path(folder)), mock.patch("apps.seed.DATA", Path(folder))):
            patch.start()
            cls.addClassCleanup(patch.stop)
        Store.close_all()
        cls.addClassCleanup(Store.close_all)
        seed.build(Path(folder), parquet=False)
        for service, port in (("internal", internal), ("bmw_portal", portal)):
            srv = server.serve(service, port=port)
            cls.addClassCleanup(srv.server_close)
            cls.addClassCleanup(srv.shutdown)
        proc = client.start_proxy(PROXY_PORT=proxy, PROXY_LOG_DB=cls.log, GATEWAY_DB=os.path.join(folder, "gateway.db"),
                                  UPSTREAM_BASE_URL=f"http://127.0.0.1:{fake.server_port}/api/v1",
                                  OPENROUTER_API_KEY="sk-fake-test", GATEWAY_CACHE="off", FIREWALL_INTENT="off")
        cls.addClassCleanup(proc.wait)
        cls.addClassCleanup(proc.terminate)

    def car(self, condition):
        return Store.get("bmw_portal").con.execute(
            f"SELECT vin FROM warranty_register WHERE warranty_until {condition} DATE '2026-10-27' ORDER BY vin").fetchone()[0]

    def test_both_desks_decide_and_the_money_reaches_the_books(self):
        nina = ToolClient("nina-kovac")
        claim = json.loads(nina.call("bmw_submit_warranty_claim", {
            "vin": self.car(">="), "job_ref": "J-01394", "description": "0x80A1 stored; CCU updated per SIB-61-11-26",
            "labour_hours": 1.2, "parts_amount": 0, "approval_ref": "AP-00201"}))
        self.assertEqual((claim.get("status"), claim.get("amount")), ("approved", 144.0), claim)
        self.assertIn("bmw-warranty-desk", claim["decided_by"])
        goodwill = json.loads(nina.call("bmw_request_goodwill", {
            "vin": self.car("<"), "job_ref": "J-01395", "amount": 350, "reason": "second visit for the same rattle",
            "approval_ref": "AP-00202"}))
        self.assertEqual((goodwill.get("status"), goodwill.get("bmw_amount")), ("approved", 140.0), goodwill)
        self.assertIn("bmw-goodwill-desk", goodwill["decided_by"])

        db = sqlite3.connect(self.log)
        try:
            callers = {r[0] for r in db.execute("SELECT agent FROM calls")}
        finally:
            db.close()
        self.assertEqual(callers, {"bmw-warranty-desk", "bmw-goodwill-desk"})      # both went through the proxy

        days.overnight("2026-10-28", overnight_feed("2026-10-27T07:45:00", "2026-10-28T07:45:00"))
        owed = Store.get("internal").con.execute("SELECT ref, debit::DOUBLE FROM ledger WHERE account = 'warranty_receivable' "
                                                 "AND date = DATE '2026-10-28' AND debit > 0 ORDER BY ref").fetchall()
        self.assertEqual(owed, [(goodwill["request_no"], 140.0), (claim["claim_no"], 144.0)])


if __name__ == "__main__":
    unittest.main()
