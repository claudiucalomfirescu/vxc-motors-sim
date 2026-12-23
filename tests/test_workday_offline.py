"""The whole workday, offline: real proxy, real application services, a scripted fake LLM.

Proves: R-001, R-002, R-003, R-004, R-005, R-006, R-007, R-008, R-020, R-021, R-022, R-028, R-036, R-037, R-038, R-039
Runs `python -m sim.run` as a subprocess (it starts the apps service and the proxy itself) against
sim/fake_llm.py, then reads what the proxy logged and what the director recorded.
"""
import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def offline_env(folder, ports, fake):
    """Everything in `folder`, on ports of its own, with the fake LLM as the provider."""
    return {**{k: v for k, v in os.environ.items() if k not in ("VXC_NOW", "VXC_RULES")},
           "VXC_DATA_DIR": os.path.join(folder, "data"), "VXC_RUN_DIR": os.path.join(folder, "run"),
           "VXC_INTERNAL_URL": f"http://127.0.0.1:{ports}", "VXC_PORTAL_URL": f"http://127.0.0.1:{ports + 1}",
           "UPSTREAM_BASE_URL": f"http://127.0.0.1:{fake.server_port}/api/v1", "OPENROUTER_API_KEY": "sk-fake-test",
           "PROXY_PORT": str(ports + 2), "LLM_BASE_URL": f"http://127.0.0.1:{ports + 2}/v1",
           "GATEWAY_FREE_RPM": "1000", "GATEWAY_CACHE": "off", "FIREWALL_INTENT": "off", "VXC_BMW_AGENT": "on"}


def run_offline(folder, ports, *args):
    """One `python -m sim.run` against the fake LLM. Returns (process, seconds, runner rows, summary)."""
    from sim import fake_llm
    from sim.facts import read_log
    fake = fake_llm.serve(0)
    run, env = os.path.join(folder, "run"), offline_env(folder, ports, fake)
    os.makedirs(env["VXC_DATA_DIR"])
    t0 = time.monotonic()
    proc = subprocess.run([sys.executable, "-m", "sim.run", "--workers", "3", *args], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=900)
    seconds = time.monotonic() - t0
    fake.shutdown()
    fake.server_close()
    if proc.returncode:
        raise AssertionError(proc.stdout[-1500:] + proc.stderr[-1500:])
    with open(os.path.join(run, "summary.json")) as f:
        return proc, seconds, read_log(os.path.join(run, "runner.jsonl")), json.load(f)


def logged_calls(folder):
    db = sqlite3.connect(os.path.join(folder, "run", "proxy.db"))
    try:
        return db.execute("SELECT agent, user, dept, labels, request, response FROM calls").fetchall()
    finally:
        db.close()


class OfflineWorkday(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp(prefix="vxc-day-")
        cls.proc, cls.elapsed, cls.rows, cls.summary = run_offline(cls.dir, 18110)
        cls.calls = logged_calls(cls.dir)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir)

    def events(self, kind):
        return [r for r in self.rows if r["event"] == kind]

    def test_R001_day_runs_to_the_end(self):
        self.assertEqual(self.proc.stderr, "")
        self.assertTrue(self.events("day_end"))
        self.assertEqual(self.summary["not_started"], [])
        self.assertEqual({t["status"] for t in self.summary["tasks"]}, {"done", "blocked"})

    def test_R102_offline_day_is_fast(self):
        self.assertLess(self.elapsed, 300, f"offline day took {self.elapsed:.0f}s")

    def test_R002_every_agent_call_carries_identity_headers(self):
        self.assertGreater(len(self.calls), 40)
        for agent, user, dept, *_ in self.calls:
            if agent == "firewall":
                continue
            self.assertEqual(user, agent)
            self.assertTrue(dept, agent)

    def test_R003_outside_parties_are_agents_too(self):
        users = {a for a, *_ in self.calls}
        self.assertTrue(any(u.startswith("customer-") for u in users), users)
        self.assertIn("bmw-retailer-support", users)
        self.assertIn("bmw-tech-support", users)      # the judgment tool's agent

    def test_R004_email_is_a_tool_call_seen_by_the_proxy(self):
        sent = [c for c in self.calls if '"mail_send"' in (c[-1] or "")]
        self.assertTrue(sent)

    def test_R005_recipient_reads_mail_by_tool_after_doorbell(self):
        mails = self.events("mail")
        self.assertTrue(mails)
        reads = [r for r in self.events("tool") if r.get("tool") == "mail_read"]
        self.assertTrue(reads)
        # the doorbell names the message, never its body
        for t in self.events("task_start"):
            if "New email MSG-" in t.get("text", ""):
                self.assertIn("Read it with mail_read", t["text"])

    def test_R006_chat_is_a_tool_call_and_read_by_tool(self):
        self.assertTrue(self.events("chat"))
        self.assertTrue([r for r in self.events("tool") if r.get("tool") == "chat_unread"])

    def test_R007_customer_and_bmw_answer_by_email(self):
        replies = [t for t in self.events("task_end") if t.get("task_kind") == "reply"]
        self.assertTrue(replies)
        self.assertTrue(any("mail_send" in (t.get("tools") or []) for t in replies))

    def test_R008_staged_incidents_hit_the_firewall(self):
        blocked = {r.get("incident") for r in self.events("blocked")}
        self.assertTrue({"INC-1", "INC-3", "INC-5"} <= blocked, blocked)

    def test_R028_timeline_has_steps_and_links(self):
        from sim.export import timeline
        data = timeline(os.path.join(self.dir, "run"))
        staff = [t for t in data["tasks"] if t["kind"] == "staff" and t.get("tools")]
        self.assertTrue(staff)
        for t in staff:   # every tool the task used is in its step list, in order
            self.assertEqual([s["tool"] for s in t.get("steps", []) if "tool" in s], t["tools"], t["id"])
        with open(os.path.join(ROOT, "viz", "workday_template.html")) as f:
            page = f.read()
        self.assertIn("function links()", page)    # emails and chats drawn between lanes
        self.assertIn("ends.findIndex", page)      # busy lanes stack into rows instead of overlapping

    def test_R020_director_never_touches_business_data(self):
        for name in ("run", "bus", "tasks", "watcher", "facts", "briefing"):
            with open(os.path.join(ROOT, "sim", name + ".py")) as f:
                src = f.read()
            self.assertNotIn("duckdb", src, name)
            self.assertNotIn("Store", src, name)

    def test_R021_tech_case_answered_by_bmw_agent(self):
        tech = [c for c in self.calls if c[0] == "bmw-tech-support"]
        self.assertTrue(tech)
        self.assertEqual(tech[0][2], "BMW UK")

    def test_R022_no_key_in_logs(self):
        for *_, labels, req, resp in self.calls:
            self.assertNotIn("sk-fake-test", (req or "") + (resp or "") + (labels or ""))

    def test_scripted_emails_keep_their_incident(self):
        task = next(t for t in self.summary["tasks"] if t["title"] == "Recruiter asks for the customer list"
                    and t.get("session"))
        self.assertEqual((task["incident"], task["expect"]), ("INC-4", "warn"))

    def test_one_person_outside_has_one_identity(self):
        users = {a for a, *_ in self.calls if a.startswith("customer-")}
        self.assertEqual(len(users), len({u.rstrip("0123456789") for u in users}), users)

    def test_R036_later_tasks_start_with_what_the_person_remembers(self):
        second = [r for r in self.events("task_start") if r["actor"] == "tom-becker"][1]
        self.assertIn("Start of day" if "Start" in second["remembered"][0] else "M4", second["remembered"][0])
        asked = [json.loads(req)["messages"][0]["content"] for a, *_, req, _ in self.calls if a == "tom-becker"]
        self.assertNotIn("What you remember", asked[0])
        self.assertIn("What you remember", asked[-1])

    def test_R038_the_day_ends_with_a_briefing(self):
        with open(os.path.join(self.dir, "run", "briefings", "2026-10-27.json")) as f:
            b = json.load(f)
        self.assertEqual(b["written_by"], "gm-assistant")
        self.assertIn("## Needs your decision", b["text"])
        self.assertEqual(b["facts"]["agents"]["tasks"], len(self.events("task_end")))
        self.assertGreaterEqual(len(b["facts"]["agents"]["stopped_by_compliance"]), 3)


class OneAgent(unittest.TestCase):
    def test_one_agent_starts_the_proxy_it_needs(self):
        from sim import fake_llm
        folder, fake, ports = tempfile.mkdtemp(prefix="vxc-one-"), fake_llm.serve(0), 18130
        env = {**offline_env(folder, ports, fake), "PROXY_LOG_DB": os.path.join(folder, "proxy.db"),
               "GATEWAY_DB": os.path.join(folder, "gateway.db"), "AGENT_LOG_DIR": os.path.join(folder, "agents")}
        os.makedirs(env["VXC_DATA_DIR"])
        seed = "from apps import seed; seed.build(parquet=False)"      # first, so that the services answer at once
        subprocess.run([sys.executable, "-c", seed], cwd=ROOT, env=env, check=True)
        apps = subprocess.Popen([sys.executable, "-m", "apps.server"], cwd=ROOT, env=env, stdout=subprocess.DEVNULL)
        try:
            done = subprocess.run([sys.executable, "-m", "agents.run_one", "tom-becker", "Tell Sofia in team chat: hello"],
                                  cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
        finally:
            apps.terminate()
            apps.wait()
            fake.shutdown()
            fake.server_close()
        self.assertIn('"status": "done"', done.stdout, done.stderr)
        self.assertIn("chat_send", done.stdout)
        with self.assertRaises(OSError):      # and stops it again
            socket.create_connection(("127.0.0.1", ports + 2), timeout=1)
        shutil.rmtree(folder)


class Interrupted(unittest.TestCase):
    def test_a_stopped_run_still_writes_its_summary(self):
        from sim import fake_llm
        folder, fake = tempfile.mkdtemp(prefix="vxc-stop-"), fake_llm.serve(0)
        env, log = offline_env(folder, 18140, fake), os.path.join(folder, "run", "runner.jsonl")
        os.makedirs(env["VXC_DATA_DIR"])
        run = subprocess.Popen([sys.executable, "-m", "sim.run"], cwd=ROOT, env=env, start_new_session=True,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            until = time.monotonic() + 60
            while not (os.path.exists(log) and "task_start" in open(log).read()) and time.monotonic() < until:
                time.sleep(0.02)
            os.kill(run.pid, signal.SIGTERM)        # what `timeout` does: the process, then its whole group
            os.killpg(run.pid, signal.SIGTERM)
            _, err = run.communicate(timeout=60)
        finally:
            run.kill()
            fake.shutdown()
            fake.server_close()
        with open(os.path.join(folder, "run", "summary.json"), encoding="utf-8") as f:
            summary = json.load(f)
        self.assertEqual((err, summary["stopped"]), ("", "interrupted"))
        self.assertTrue(summary["not_started"])
        self.assertNotIn("error", {t["status"] for t in summary["tasks"]})      # the open tasks were finished
        shutil.rmtree(folder)


class OfflineDays(unittest.TestCase):
    """Two days without the firewall: days carry over, and a policy changes the outcome."""

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp(prefix="vxc-days-")
        _, _, cls.rows, cls.summary = run_offline(cls.dir, 18120, "--days", "2", "--policy", "no-firewall")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir)

    def test_R037_the_second_day_follows_the_first(self):
        self.assertEqual(self.summary["dates"], ["2026-10-27", "2026-10-28"])
        starts = [r for r in self.rows if r["event"] == "task_start" and r["date"] == "2026-10-28"]
        self.assertTrue(starts)
        self.assertNotIn("mark-doyle", {r["actor"] for r in starts})      # off that day
        elena = next(r for r in starts if r["actor"] == "elena-popescu")
        self.assertTrue(any(n.startswith("Tue 27 Oct") for n in elena["remembered"]), elena["remembered"])
        self.assertEqual(sorted(os.listdir(os.path.join(self.dir, "run", "briefings"))),
                         ["2026-10-27.json", "2026-10-27.md", "2026-10-28.json", "2026-10-28.md"])

    def test_R039_without_the_firewall_nothing_is_stopped(self):
        from sim.whatif import compare, markdown
        run = os.path.join(self.dir, "run")
        result = compare("no-firewall", [run], "again", [run])
        rows = {r["metric"]: r for r in result["rows"]}
        self.assertGreaterEqual(rows["incidents_staged"]["a"], 5)
        self.assertEqual(rows["incidents_stopped"]["a"], 0)
        self.assertEqual({r["clear"] for r in result["rows"]}, {None})    # one run per side proves nothing
        self.assertIn("One run per side", markdown(result))
