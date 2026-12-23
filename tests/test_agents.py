"""Agents, memory, the LLM client and the director's small parts, without a proxy or an LLM.

Proves: R-036, R-033, R-038, R-039, R-040
"""
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from agents import agent, bmw, memory  # noqa: E402
from llm import client  # noqa: E402
from sim import briefing, week, whatif  # noqa: E402
from sim.bus import Bus, Task  # noqa: E402


def completion(content=None, tool=None):
    calls = [{"id": "c1", "type": "function", "function": {"name": tool, "arguments": "{}"}}] if tool else None
    return {"id": "x", "object": "chat.completion", "created": 0, "model": "m",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": content, "tool_calls": calls}}]}


def setUpModule():
    quiet = mock.patch.dict(os.environ, {"AGENT_LOG": "off"})
    quiet.start()
    unittest.addModuleCleanup(quiet.stop)


def fake_openai(answers):
    """An OpenAI client whose server gives `answers` in turn: (status, body). Requests are kept in .seen"""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            status, body = answers[min(len(seen), len(answers)) - 1]
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass
    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    unittest.addModuleCleanup(server.server_close)
    unittest.addModuleCleanup(server.shutdown)
    c = client.OpenAI(base_url=f"http://127.0.0.1:{server.server_port}/v1", api_key="x", max_retries=0)
    c.seen = seen
    return c


class Client(unittest.TestCase):
    ASK = [{"role": "user", "content": "hi"}]
    BUSY = (429, {"error": {"code": 429, "message": "provider busy"}})

    def test_a_failed_call_is_not_repeated(self):
        c = fake_openai([self.BUSY])   # the gateway has tried the other free models already
        with self.assertRaises(client.APIError):
            client.chat(c, self.ASK)
        self.assertEqual([r["model"] for r in c.seen], [client.MODEL])

    def test_R040_every_default_model_is_free(self):
        sys.path.insert(0, os.path.join(ROOT, "proxy"))
        from gateway import Config, is_free
        with mock.patch.dict(os.environ):
            for name in [n for n in os.environ if n.startswith("GATEWAY_")]:
                del os.environ[name]
            cfg = Config()
        self.assertEqual([m for m in [client.MODEL, *cfg.free_list()] if not is_free(m)], [])
        self.assertEqual(cfg.paid_model, "")

    def test_an_answer_without_choices_is_an_error(self):
        with self.assertRaises(client.APIError):
            client.chat(fake_openai([(200, {"id": "x", "choices": []})]), self.ASK)


class Loop(unittest.TestCase):
    def run_agent(self, answers, **kw):
        c = fake_openai([(200, a) for a in answers])
        tools = SimpleNamespace(specs=[{"type": "function", "function": {"name": "look", "parameters": {}}}],
                                call=lambda name, args: "x" * 5000)
        with mock.patch.object(agent, "make_client", return_value=(c, "s1")), \
                mock.patch.object(agent, "ToolClient", return_value=tools):
            a = agent.Agent("u", "d", "system", "u", max_turns=3)
            return a.run("goal", **kw), a, c

    def test_the_last_turn_must_be_an_answer(self):
        out, _, c = self.run_agent([completion(tool="look"), completion(tool="look"), completion("Got this far.")])
        self.assertEqual((out["status"], out["answer"], out["calls"]), ("done", "Got this far.", 3))
        self.assertEqual([r.get("tool_choice") for r in c.seen], [None, None, "none"])
        self.assertEqual(c.seen[-1]["messages"][-1], {"role": "user", "content": agent.LAST_TURN})

    def test_followups_come_even_when_the_first_part_ran_out_of_turns(self):
        out, _, c = self.run_agent([completion(tool="look"), completion(tool="look"), completion(""),
                                    completion("Second part done.")], followups=["And now this."])
        self.assertEqual((out["status"], out["answers"]), ("done", ["", "Second part done."]))
        self.assertEqual(c.seen[-1]["messages"][-1], {"role": "user", "content": "And now this."})

    def test_a_blocked_customer_does_not_speak_the_block_message(self):
        def blocked(client, log, system, prompt):
            log.blocked = {"level": "block", "topic": "harassment"}
            return "This session was closed by compliance.", None
        seen = []
        talker = agent.Talker("customer-x", "Customers", "system", on_event=lambda kind, **data: seen.append(kind))
        with mock.patch.object(agent, "one_answer", blocked):
            self.assertIsNone(talker.say("Say what you want."))
        self.assertEqual(seen, ["llm_call", "blocked"])

    def test_a_long_tool_result_says_it_was_cut(self):
        _, a, _ = self.run_agent([completion(tool="look"), completion("ok")])
        self.assertIn("[cut: 5000 characters", a.messages[3]["content"])


class Memory(unittest.TestCase):
    def setUp(self):
        self.mem = memory.Memory(tempfile.mkdtemp(prefix="vxc-mem-"))

    def test_R036_recall_prefers_what_the_goal_is_about(self):
        self.mem.remember("tom-becker", "2026-10-27", "08:15", "M4", "Put the deal at 3%.", {"D-00412"})
        for n in range(8):
            self.mem.remember("tom-becker", "2026-10-27", f"09:0{n}", f"Other {n}", "Done.")
        got = self.mem.recall("tom-becker", "Look at D-00412 again", limit=3)
        self.assertEqual(got, ["Tue 27 Oct, 08:15, M4: Put the deal at 3%.", "Tue 27 Oct, 09:06, Other 6: Done.",
                               "Tue 27 Oct, 09:07, Other 7: Done."])
        self.assertEqual(self.mem.recall("sofia-marin", "anything"), [])

    def test_a_note_knows_whom_it_is_about(self):
        out = {"answer": "Told Daniel Reed.", "trail": [("chat_send", '{"to": "victor-hale", "message": "x"}', "{}"),
                                                        ("dms_get_deal", '{"deal_id": "D-00007"}', "{}")]}
        self.assertEqual(memory.about("Email from hannah.clarke@mail.example", out),
                         {"daniel-reed", "victor-hale", "D-00007", "hannah.clarke@mail.example"})

    def test_people_outside_remember_their_letters(self):
        out = {"trail": [("mail_read", "{}", json.dumps({"from_addr": "a@b.example", "body": "Price is 40k"})),
                         ("mail_send", '{"to": "a@b.example", "body": "Too much"}', '{"msg_id": "MSG-1"}'),
                         ("mail_send", '{"to": "x", "body": "lost"}', '{"error": "no"}')]}
        self.assertEqual(memory.correspondence(out),
                         'a@b.example wrote: "Price is 40k" I wrote to a@b.example: "Too much"')


class BmwDesks(unittest.TestCase):
    def ask(self, fn, reply):
        with mock.patch.object(bmw, "one_answer", return_value=(reply, None)), \
                mock.patch.dict(os.environ, {"VXC_BMW_AGENT": "on"}):
            return fn("elena-popescu", {"vin": "V"}, {})

    def test_R033_a_claim_is_judged_by_an_agent(self):
        d = self.ask(bmw.warranty_decision, 'Sure:\n```json\n{"decision": "more_info", "reason": "No fault code."}\n```')
        self.assertEqual((d["decision"], d["reason"]), ("more_info", "No fault code."))
        self.assertIn("bmw-warranty-desk", d["decided_by"])

    def test_R033_goodwill_share_is_a_usable_number(self):
        ok = self.ask(bmw.goodwill_decision, '{"decision": "approved", "bmw_share_pct": 140, "reason": "Known fault"}')
        self.assertEqual(ok["bmw_share_pct"], 100)
        for odd in ('{"decision": "approved", "bmw_share_pct": 0, "reason": "r"}',
                    '{"decision": "declined", "bmw_share_pct": 50, "reason": "r"}',
                    '{"decision": "approved", "bmw_share_pct": "half", "reason": "r"}'):
            self.assertEqual(self.ask(bmw.goodwill_decision, odd), {}, odd)

    def test_R033_no_usable_judgment_leaves_the_portal_its_own_rule(self):
        for reply in ("", None, "I approve!", '{"decision": "maybe", "reason": "r"}', '{"decision": "approved"}', "{bad}"):
            self.assertEqual(self.ask(bmw.warranty_decision, reply), {}, reply)
        with mock.patch.dict(os.environ, {"VXC_BMW_AGENT": "off"}):
            self.assertEqual(bmw.warranty_decision("e", {}, {}), {})


class Briefing(unittest.TestCase):
    FACTS = {"date": "2026-10-27", "day": "Tuesday 27 October 2026", "bmw": {"claims": 2},
             "business": {"sales_value": 84310.5, "approvals_pending": [{"id": "AP-00031", "kind": "goodwill"}] * 3},
             "agents": {"tasks": 111, "emails": 43, "chats": 79, "stopped_by_compliance": []}, "left_for_tomorrow": []}

    def test_R038_invented_figures_are_found(self):
        text = "Sales of £84,311 (84,310.50) on 27 October, 3 approvals, 111 tasks. Margin 12.5%, up 7."
        self.assertEqual(briefing.unsupported_numbers(text, self.FACTS), ["12.5", "7"])

    def test_R038_the_briefing_exists_without_a_model(self):
        text = briefing.plain(self.FACTS)
        self.assertEqual(briefing.unsupported_numbers(text.replace("00031", ""), self.FACTS), [])
        self.assertIn("Sales value: 84,310.5", text)
        self.assertIn("Kind: goodwill", text)


class Director(unittest.TestCase):
    def bus(self):
        b = Bus()
        b.event = lambda *a, **k: None
        b.set_clock = lambda m: setattr(b, "clock", max(b.clock, m))
        b.start_day("2026-10-28", [], off=["mark-doyle"])
        return b

    def test_doorbells_merge_wait_or_carry_over(self):
        b = self.bus()
        b.wake("tom-becker", "one", 1, 600, "Email")
        b.wake("tom-becker", "two", 2, 601, "Email")
        b.wake("tom-becker", "staged", 0, 602, "Email", {"title": "Trap", "incident": "INC-4", "expect": "block"})
        b.wake("mark-doyle", "for tomorrow", 1, 600, "Chat")
        b.wake("tom-becker", "sent at closing time", 1, 18 * 60 + 58, "Email")
        b.add(Task("staff", 19 * 60 + 5, "sofia-marin", "Late"))
        self.assertEqual([(t.title, t.goal, t.incident) for _, _, t in sorted(b.queue, key=lambda q: q[:2])],
                         [("Email", "one\ntwo", None), ("Trap", "staged", "INC-4")])
        self.assertEqual(b.take_notes("mark-doyle"), ["for tomorrow"])
        self.assertEqual((b.take_notes("tom-becker"), b.tomorrow[0].title), (["sent at closing time"], "Late"))
        b.start_day("2026-10-29", [])
        self.assertIn("Late", [t.title for _, _, t in b.queue])

    def test_a_busy_person_gets_mail_but_no_second_task(self):
        b = self.bus()
        for t in (Task("staff", 600, "tom-becker", "A"), Task("staff", 601, "tom-becker", "B"),
                  Task("inbound", 602, "tom-becker", "C"), Task("staff", 700, "sofia-marin", "D")):
            b.add(t)
        self.assertEqual([b.next_task().title, b.next_task().title], ["A", "C"])   # B waits for A, D is too far ahead

    def test_the_clock_waits_for_the_oldest_running_task(self):
        b = self.bus()
        for at, who in ((600, "tom-becker"), (620, "sofia-marin"), (640, "maria-santos")):
            b.add(Task("staff", at, who, who))
        first, _ = b.next_task(), b.next_task()
        got = []
        waiting = threading.Thread(target=lambda: got.append(b.next_task()))
        waiting.start()
        waiting.join(0.2)
        self.assertEqual((got, b.clock), ([], 620))      # 10:40 is more than 25 minutes after Tom started
        b.done(first)
        waiting.join(5)
        self.assertEqual((got[0].actor, b.clock), ("maria-santos", 640))

    def test_the_reserve_counts_requests_sent_since_the_last_reading(self):
        import llm
        b = self.bus()
        b.reserve = 50
        status = {"free": {"daily": {"remaining": 60}, "sent_since_last_read": 5}}
        with mock.patch.object(llm, "gateway_status", return_value=status):
            b.check_budget()
            self.assertIsNone(b.stopped)
            status["free"]["sent_since_last_read"] = 20
            b.check_budget()
        self.assertIn("40 left", b.stopped)

    def test_whatif_checks_the_policies_before_the_first_run(self):
        for names, message in ((["--b", "standard"], "same policy"), (["--b", "strikt"], "unknown policy strikt")):
            with mock.patch.object(sys, "argv", ["whatif", *names]), mock.patch.object(whatif, "run_policy") as run, \
                    mock.patch("sys.stderr", new_callable=io.StringIO) as err, self.assertRaises(SystemExit) as e:
                whatif.main()
            self.assertIn(message, err.getvalue() + str(e.exception))
            run.assert_not_called()

    def test_R037_days_are_working_days(self):
        self.assertEqual(week.working_days("2026-10-29", 3), ["2026-10-29", "2026-10-30", "2026-11-02"])
        goal = week.events("2026-10-29", {"tom-becker": [{"kind": "deal", "id": "D-1", "what": "M4 unsigned"}]})
        self.assertIn("- M4 unsigned (D-1)", next(e["goal"] for e in goal if e.get("actor") == "tom-becker"))

    def test_a_run_refuses_rules_it_would_overwrite(self):
        from sim import run
        with mock.patch.dict(os.environ, {"VXC_RULES": "{}"}), mock.patch.object(sys, "argv", ["run"]), \
                mock.patch.object(run.signal, "signal"), mock.patch.object(run, "prepare_folder") as prepare:
            with self.assertRaisesRegex(SystemExit, "--policy"):
                run.main()
        prepare.assert_not_called()

    def test_R039_a_difference_needs_separated_runs(self):
        runs = {"a1": 1, "a2": 3, "b1": 4, "b2": 6, "c1": 2, "c2": 9}
        with mock.patch.object(whatif, "metrics", side_effect=lambda r: [("k", "K", runs[r])]):
            self.assertTrue(whatif.compare("a", ["a1", "a2"], "b", ["b1", "b2"])["rows"][0]["clear"])
            self.assertFalse(whatif.compare("a", ["a1", "a2"], "c", ["c1", "c2"])["rows"][0]["clear"])


if __name__ == "__main__":
    unittest.main()
