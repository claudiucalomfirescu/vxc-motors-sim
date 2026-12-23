"""The vendored gateway's rules (from llm-proxy-firewall; R-040) against a fake OpenRouter (no network, no real requests).   python3 -m unittest discover -s tests -p test_gateway.py

The gateway is tested as a library (proxy/gateway.py) because its rules are about timing and budgets that
a black-box test could only reach slowly."""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "proxy"))
from gateway import Config, Gateway, RateLimiter  # noqa: E402
import sse  # noqa: E402

ONE, TWO, PAID = "one/model:free", "two/model:free", "some/paid-model"


class FakeOpenRouter(BaseHTTPRequestHandler):
    script = {}      # model -> list of (status, body) to return before answering normally
    seen = []        # models requested, in order
    key = {"usage": 0, "free_model_daily_requests": {"used": 10, "limit": 1000, "remaining": 990}}

    def do_GET(self):
        self._send(200, {"data": FakeOpenRouter.key})

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeOpenRouter.seen.append(req["model"])
        queue = FakeOpenRouter.script.get(req["model"]) or []
        if queue:
            status, body = queue.pop(0)
            if status == "hang":   # like OpenRouter: keep-alive bytes while the model does nothing
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream" if req.get("stream") else "application/json")
                self.end_headers()
                try:
                    for _ in range(int(body / 0.1)):
                        self.wfile.write(b": OPENROUTER PROCESSING\n\n" if req.get("stream") else b" \n")
                        time.sleep(0.1)
                except OSError:
                    pass
                return
            if status == "cut":    # an error whose body never arrives in full
                self.send_response(body)
                self.send_header("Content-Length", "500")
                self.end_headers()
                return self.wfile.write(b'{"error"')
            return self._send(status, body)
        usage = {"prompt_tokens": 1000, "completion_tokens": 200, "total_tokens": 1200}
        if req["model"] == PAID:
            usage["cost"] = 0.25
        answer = {"model": req["model"], "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"},
                                                      "finish_reason": "stop"}], "usage": usage}
        if req.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            return self.wfile.write(b"".join(sse.from_completion(answer)))
        self._send(200, answer)

    def _send(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


def rate_limited(kind):
    return 429, {"error": {"code": 429, "message": f"Rate limit exceeded: free-models-{kind}"}}


class GatewayTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeOpenRouter)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}/api/v1"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        FakeOpenRouter.script, FakeOpenRouter.seen = {}, []
        FakeOpenRouter.key = {"usage": 0, "free_model_daily_requests": {"used": 10, "limit": 1000, "remaining": 990}}
        self.tmp = tempfile.mkdtemp()

    def gateway(self, **kw):
        cfg = {"free_models": f"{ONE},{TWO}", "paid_model": "", "backoff_s": 0.01, "key_refresh_s": 0,
               "db_path": os.path.join(self.tmp, "gw.db"), **kw}
        return Gateway(self.url, "test-key", Config(**cfg))

    def call(self, gw, model=ONE, content="hello", allow_paid=True, **extra):
        body = json.dumps({"model": model, "messages": [{"role": "user", "content": content}], **extra}).encode()
        reply = gw.chat("/chat/completions", body, {"Content-Type": "application/json"}, allow_paid)
        reply.read()
        return reply.status, reply.json(), reply.meta

    def no_free_left(self):
        FakeOpenRouter.key = {"free_model_daily_requests": {"used": 1000, "limit": 1000, "remaining": 0}}

    # ---- which model answers ----
    def test_the_asked_model_answers_normally(self):
        status, body, meta = self.call(self.gateway())
        self.assertEqual((status, meta["route"], body["model"], meta["cost_usd"]), (200, "primary", ONE, None))

    def test_R040_a_busy_broken_or_retired_model_is_replaced_by_the_next_free_one(self):
        for status, message in ((429, "temporarily rate-limited upstream"), (503, "at capacity"), (404, "No endpoints found"),
                                (400, f"{ONE} is not a valid model ID"), (200, "A Timeout Occurred")):
            with self.subTest(status=status):
                FakeOpenRouter.seen = []
                FakeOpenRouter.script = {ONE: [(status, {"error": {"code": 504 if status == 200 else status, "message": message}})]}
                status, body, meta = self.call(self.gateway())
                self.assertEqual((status, meta["route"], body["model"], meta["attempts"]), (200, "fallback", TWO, 2))
                self.assertEqual(FakeOpenRouter.seen, [ONE, TWO])

    def test_a_hanging_model_is_replaced_despite_keep_alive_bytes(self):
        for stream in (False, True):
            with self.subTest(stream=stream):
                FakeOpenRouter.script = {ONE: [("hang", 3.0)]}
                started = time.time()
                status, body, _ = self.call(self.gateway(free_timeout_s=0.4), stream=stream)
                self.assertEqual((status, body["model"]), (200, TWO))
                self.assertLess(time.time() - started, 2)

    def test_an_error_that_breaks_off_is_replaced_too(self):
        FakeOpenRouter.script = {ONE: [("cut", 503)]}
        status, body, _ = self.call(self.gateway())
        self.assertEqual((status, body["model"]), (200, TWO))

    def test_a_failing_model_rests_at_the_end_of_the_queue(self):
        FakeOpenRouter.script = {ONE: [(503, {"error": {"code": 503, "message": "at capacity"}})]}
        gw = self.gateway()
        self.call(gw)
        self.call(gw, content="second")
        self.assertEqual(FakeOpenRouter.seen, [ONE, TWO, TWO])
        self.assertEqual(gw.queue(ONE), [TWO, ONE])

    def test_gives_up_after_the_attempt_limit_with_the_providers_error(self):
        busy = (503, {"error": {"code": 503, "message": "at capacity"}})
        FakeOpenRouter.script = {ONE: [busy] * 9, TWO: [busy] * 9}
        status, body, meta = self.call(self.gateway(attempts=3))
        self.assertEqual((status, body["error"]["message"], meta["attempts"]), (503, "at capacity", 3))

    def test_the_accounts_minute_limit_waits_instead_of_switching(self):
        FakeOpenRouter.script = {ONE: [rate_limited("per-min"), rate_limited("per-min")]}
        status, body, meta = self.call(self.gateway())
        self.assertEqual((status, body["model"], meta["attempts"]), (200, ONE, 3))
        self.assertEqual(FakeOpenRouter.seen, [ONE, ONE, ONE])

    def test_a_bad_request_is_reported_not_retried(self):
        FakeOpenRouter.script = {ONE: [(400, {"error": {"code": 400, "message": "messages is required"}})]}
        self.assertEqual(self.call(self.gateway())[0], 400)
        FakeOpenRouter.script = {PAID: [(404, {"error": {"code": 404, "message": "no such model"}})]}
        self.assertEqual(self.call(self.gateway(), model=PAID)[0], 404)
        self.assertEqual(FakeOpenRouter.seen, [ONE, PAID])

    def test_substitutes_never_get_reasoning_switched_off(self):
        from gateway import _request_for
        self.assertEqual(_request_for({"model": ONE, "reasoning": {"enabled": False}}, TWO)["reasoning"], {"effort": "low"})
        self.assertNotIn("reasoning", _request_for({"model": ONE}, TWO))

    def test_the_model_that_really_answered_is_recorded(self):
        FakeOpenRouter.script = {"openrouter/free": [(200, {"model": TWO, "choices": [{"message": {"content": "hi"}}]})]}
        _, _, meta = self.call(self.gateway(), model="openrouter/free")
        self.assertEqual((meta["route"], meta["upstream_model"]), ("primary", TWO))

    # ---- money ----
    def test_never_pays_by_default(self):
        for how in ("provider says so", "key info says so"):
            with self.subTest(how=how):
                FakeOpenRouter.seen = []
                if how == "provider says so":
                    FakeOpenRouter.script = {ONE: [rate_limited("per-day")]}
                else:
                    self.no_free_left()
                gw = self.gateway()
                for text in ("a", "b"):
                    status, body, meta = self.call(gw, content=text)
                    self.assertEqual((status, meta["route"], body["error"]["metadata"]["gateway"]), (429, "refused", "daily_cap"))
                self.assertLessEqual(len(FakeOpenRouter.seen), 1)

    def test_a_named_paid_model_takes_over_only_after_the_daily_cap(self):
        FakeOpenRouter.script = {ONE: [(503, {"error": {"code": 503, "message": "busy"}}), rate_limited("per-day")]}
        gw = self.gateway(paid_model=PAID, rest_s=0)
        self.assertEqual(self.call(gw, content="a")[1]["model"], TWO)
        status, body, meta = self.call(gw, content="b")
        self.assertEqual((status, meta["route"], body["model"], meta["cost_usd"]), (200, "fallback", PAID, 0.25))
        self.call(gw, content="c")
        self.assertEqual(FakeOpenRouter.seen, [ONE, TWO, ONE, PAID, PAID])

    def test_a_caller_can_rule_out_the_paid_model(self):
        self.no_free_left()
        status, _, meta = self.call(self.gateway(paid_model=PAID), allow_paid=False)
        self.assertEqual((status, meta["route"], FakeOpenRouter.seen), (429, "refused", []))

    def test_spend_cap_stops_paid_calls_also_streamed_ones(self):
        gw = self.gateway(spend_cap_usd=0.5)
        self.assertEqual(self.call(gw, model=PAID, content="a")[2]["cost_usd"], 0.25)
        self.assertEqual(self.call(gw, model=PAID, content="b", stream=True)[2]["cost_usd"], 0.25)
        status, body, meta = self.call(gw, model=PAID, content="c")
        self.assertEqual((status, meta["route"], body["error"]["metadata"]["gateway"]), (429, "refused", "spend_cap"))
        self.assertEqual(self.call(gw, content="free still works")[0], 200)

    def test_only_todays_spend_counts(self):
        gw = self.gateway(spend_cap_usd=0.5)
        gw.store.run("INSERT INTO spend (ts, model, cost_usd) VALUES ('2026-01-01T00:00:00Z', ?, 9.0)", (PAID,))
        self.assertEqual(self.call(gw, model=PAID)[0], 200)

    # ---- cache ----
    def test_replay_answers_in_the_form_the_caller_asked_for(self):
        for recorded_as_stream in (False, True):
            text = f"recorded {recorded_as_stream}"
            self.call(self.gateway(), content=text, stream=recorded_as_stream)
            FakeOpenRouter.seen = []
            for stream in (False, True):
                with self.subTest(recorded_as_stream=recorded_as_stream, stream=stream):
                    body = json.dumps({"model": ONE, "messages": [{"role": "user", "content": text}], "stream": stream}).encode()
                    reply = self.gateway(cache="replay").chat("/chat/completions", body, {})
                    sent = b"".join(reply)
                    self.assertEqual((reply.streaming, sent.startswith(b"data:"), reply.meta["route"]), (stream, stream, "cache"))
                    self.assertEqual(reply.json()["choices"][0]["message"]["content"], "hi")
                    self.assertEqual(FakeOpenRouter.seen, [])

    def test_strict_replay_miss_is_an_error(self):
        status, body, meta = self.call(self.gateway(cache="strict"), content="never recorded")
        self.assertEqual((status, meta["route"], body["error"]["metadata"]["gateway"]), (504, "refused", "cache_miss"))
        self.assertEqual(FakeOpenRouter.seen, [])


class StreamTest(unittest.TestCase):
    """Proves: R-015"""
    CHUNKS = [{"id": "g1", "object": "chat.completion.chunk", "model": "m", "choices": [{"index": 0, "delta": d, "finish_reason": f}]}
              for d, f in [({"role": "assistant", "content": "Let me "}, None), ({"content": "look."}, None),
                           ({"tool_calls": [{"index": 0, "id": "c1", "type": "function", "function": {"name": "get_order", "arguments": ""}}]}, None),
                           ({"tool_calls": [{"index": 0, "function": {"arguments": "{\"id\":"}}]}, None),
                           ({"tool_calls": [{"index": 0, "function": {"arguments": " 7}"}}]}, None), ({}, "tool_calls")]]

    def test_a_stream_becomes_one_completion_and_back(self):
        raw = b": keep-alive\n\n" + b"".join(b"data: " + json.dumps(c).encode() + b"\n\n" for c in self.CHUNKS)
        raw += b'data: {"choices": [], "usage": {"total_tokens": 9}}\n\ndata: [DONE]\n\n'
        done = sse.to_completion(raw)
        self.assertEqual(done["choices"], [{"index": 0, "finish_reason": "tool_calls", "message": {
            "role": "assistant", "content": "Let me look.", "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "get_order", "arguments": '{"id": 7}'}}]}}])
        self.assertEqual((done["object"], done["usage"]), ("chat.completion", {"total_tokens": 9}))
        self.assertEqual(sse.to_completion(b"".join(sse.from_completion(done))), done)


class RateLimiterTest(unittest.TestCase):
    def test_waits_for_a_slot(self):
        rl = RateLimiter(2, window=0.3)
        start = time.monotonic()
        for _ in range(3):
            self.assertTrue(rl.acquire(5))
        self.assertGreaterEqual(time.monotonic() - start, 0.25)

    def test_gives_up_after_max_wait(self):
        rl = RateLimiter(1, window=10)
        rl.acquire(1)
        self.assertFalse(rl.acquire(0.1))


if __name__ == "__main__":
    unittest.main()
