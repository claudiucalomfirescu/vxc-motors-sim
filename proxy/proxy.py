"""llm-proxy-firewall: a proxy between AI agents and an OpenAI-compatible LLM API that records every call
and enforces a policy on every conversation.

The agent changes only its base URL (and may send a dummy key); this process alone holds the real key. Each
chat completion is logged as in llm-proxy-log, and the firewall (firewall.py) reads both directions:
  info     noted, forwarded
  warning  noted, forwarded, and the reply carries "X-Firewall: warning"
  block    NOT forwarded: the proxy answers in the LLM's place that the session is closed, and keeps
           answering that way until an administrator reopens it
A streamed answer is held back until the firewall has read all of it, then streamed.

    OPENROUTER_API_KEY=sk-... python3 proxy/proxy.py      -> http://127.0.0.1:8080/v1

Configuration (environment variables):
  OPENROUTER_API_KEY  real provider key       (required; any OpenAI-compatible provider's key works)
  UPSTREAM_BASE_URL   provider API root       (default: https://openrouter.ai/api/v1)
  PROXY_HOST/PORT     where to listen         (default: 127.0.0.1:8080)
  PROXY_LOGGING       on|off                  (default: on; off = no conversation is recorded, only blocks)
  PROXY_LOG_DB        SQLite file for the log (default: logs/proxy.db)
  PROXY_GATEWAY       on|off                  (default: on = free-model list, rate limit, spend cap and replay
                                               cache for chat completions. See gateway.py)
  PROXY_BUDGETS       JSON file with daily limits per user (default: none. See budget.py)
  FIREWALL            on|off                  (default: on. Policy file and judge: see firewall.py)
  FIREWALL_INTENT_MODEL  model the judge asks first (default: the gateway's first free model)
  FIREWALL_DISCLOSE   on|off  add an X-Firewall header to flagged replies (default: on)
  FIREWALL_OTHER_ROUTES  refuse|forward  POSTs the firewall cannot read, such as /v1/embeddings (default: refuse)
  FIREWALL_ADMIN_TOKEN  if set, the admin routes need header X-Admin-Token with this value. Set it whenever
                        the agents themselves could reach these routes
  FIREWALL_EXEMPT_AGENTS  agent ids whose traffic is not inspected (default: none). With an admin token set,
                        the exemption needs it too, so an agent cannot claim it by name

Who is calling (request headers, all optional, all removed before forwarding; see blueprint/SPEC.md):
  X-Agent-User   the person or persona the agent works for  -> calls.user (else key:<8 hex>, else anonymous)
  X-Agent-Dept   their department or team                   -> calls.dept
  X-Agent-Id     the agent's own name                       -> calls.agent (else the user)
  X-Session-Id   one conversation / task                    -> calls.session (else derived from the first message)
  X-Agent-<Any>  free labels                                -> calls.labels {"<any>": value}
  Authorization  the client's own key is never forwarded; its sha256 prefix -> calls.key_id
Answered by the proxy itself, not forwarded and not logged: GET /healthz, GET /v1/gateway/status (models,
free allowance, spend, limiter), GET /v1/budgets (today's use and limits per user), GET /v1/firewall/status
(topics, closed sessions, counters) and the administrator's lever,
POST /v1/firewall/sessions/<session>/block|unblock|note  {"actor": "...", "reason": "..."}.
"""
import hashlib
import hmac
import json
import os
import posixpath
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote

import sse
from budget import Budgets
from firewall import Firewall
from gateway import JSON_HEADERS, SSE_HEADERS, Gateway, Reply, refuse, send
from logstore import LogStore
from messages import answer_parts
from policy import top

ON = ("on", "1", "true", "yes")
UPSTREAM = os.environ.get("UPSTREAM_BASE_URL", "https://openrouter.ai/api/v1").rstrip("/")
REAL_KEY = os.environ.get("OPENROUTER_API_KEY")
HOST = os.environ.get("PROXY_HOST", "127.0.0.1")
PORT = int(os.environ.get("PROXY_PORT", "8080"))
LOGGING = os.environ.get("PROXY_LOGGING", "on").lower() in ON
LOG_DB = os.environ.get("PROXY_LOG_DB", "logs/proxy.db")
GATEWAY = Gateway(UPSTREAM, REAL_KEY) if os.environ.get("PROXY_GATEWAY", "on").lower() in ON else None
STORE = LogStore(LOG_DB)
BUDGETS = Budgets(os.environ.get("PROXY_BUDGETS"), STORE)
JUDGE_MODEL = os.environ.get("FIREWALL_INTENT_MODEL") or (GATEWAY.cfg.free_list()[0] if GATEWAY else None)
DISCLOSE = os.environ.get("FIREWALL_DISCLOSE", "on").lower() in ON
OTHER_ROUTES = os.environ.get("FIREWALL_OTHER_ROUTES", "refuse").lower()
ADMIN_TOKEN = os.environ.get("FIREWALL_ADMIN_TOKEN")
EXEMPT_AGENTS = {a.strip() for a in os.environ.get("FIREWALL_EXEMPT_AGENTS", "").split(",") if a.strip()}

# Identity headers with their own column; every other X-Agent-* header becomes a label.
IDENTITY = {"x-agent-id": "agent", "x-agent-user": "user", "x-agent-dept": "dept", "x-session-id": "session"}
# Headers that describe one hop only, or that the agent's own key/transport must not leak upstream.
SKIP_REQUEST = {"host", "authorization", "content-length", "connection", "accept-encoding", "transfer-encoding",
                "x-session-id", "x-api-key", "x-admin-token"}
SKIP_RESPONSE = {"content-length", "content-encoding", "transfer-encoding", "connection", "date", "server", "set-cookie"}


def _bearer(headers):
    auth = (headers.get("Authorization") or "").strip()
    return auth[7:].strip() if auth.lower().startswith("bearer ") else auth


def _redact(text, client_key=""):
    """Keep secrets out of the log: the real key, the client's own key, and any bearer token in a body."""
    for key in (REAL_KEY, client_key if len(client_key) >= 12 else ""):   # "dummy" is not a secret
        if key:
            text = text.replace(key, "[REDACTED]")
    return re.sub(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]{8,}", "Bearer [REDACTED]", text)


def _object(text):
    """The text as a JSON object; {} if it is anything else."""
    try:
        value = json.loads(text)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def identity(headers, req=None):
    """Who is calling (K-agent-headers@1): {user, agent, dept, session, key_id, labels}.

    user    X-Agent-User, else "key:" + key_id, else "anonymous"
    agent   X-Agent-Id, else the user
    session X-Session-Id, else a stable id derived from (agent, first user message), so every turn
            of one conversation lands in the same session
    key_id  first 8 hex of sha256 of the client's own bearer key (never the key itself)
    """
    out = {col: headers.get(h) for h, col in IDENTITY.items()}
    key = _bearer(headers)
    out["key_id"] = hashlib.sha256(key.encode()).hexdigest()[:8] if key else None
    out["user"] = out["user"] or (f"key:{out['key_id']}" if key else "anonymous")
    out["agent"] = out["agent"] or out["user"]
    if not out["session"]:
        first = next((m.get("content") for m in (req or {}).get("messages") or [] if isinstance(m, dict) and m.get("role") == "user"), None)
        if first is not None:
            seed = out["agent"] + "\0" + json.dumps(first, sort_keys=True)
            out["session"] = "auto-" + hashlib.sha256(seed.encode()).hexdigest()[:12]
    # X-Agent-Role: support -> {"role": "support"}
    out["labels"] = {k[8:].lower(): v for k, v in headers.items()
                     if k.lower().startswith("x-agent-") and k.lower() not in IDENTITY} or None
    return out


def log_call(started, duration_ms, who, method, path, status, req_raw, resp_raw, meta=None, client_key=""):
    """Write one row to `calls` and return its id. Never raises: a logging failure must not touch the reply."""
    try:
        req_text, resp_text = (_redact(raw.decode("utf-8", "replace"), client_key) for raw in (req_raw, resp_raw))
        req, resp = _object(req_text), _object(resp_text)
        usage = resp.get("usage") if isinstance(resp.get("usage"), dict) else {}
        error = resp.get("error") or ({"code": status, "message": resp_text[:500]} if status >= 400 else None)
        return STORE.insert("calls", {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started)), "duration_ms": duration_ms,
            **{k: who[k] for k in ("agent", "session", "user", "dept", "key_id", "labels")},
            "method": method, "path": path, "status": status, "model": req.get("model"),
            "finish_reason": (resp.get("choices") or [{}])[0].get("finish_reason"), "usage": usage or None,
            **{k: usage.get(k) for k in ("prompt_tokens", "completion_tokens", "total_tokens")},
            "error": error, "request": req_text, "response": resp_text,
            **{k: (meta or {}).get(k) for k in ("route", "upstream_model", "attempts", "cost_usd", "firewall_level")}})
    except Exception as e:  # noqa: BLE001
        print(f"log write failed: {type(e).__name__}", file=sys.stderr, flush=True)
        return None


def endpoint(path):
    """The plain endpoint a request is for: /v1//chat/completions/?x=1 -> /chat/completions. The gateway's rules
    hang on this, so spelling the same address differently must not get around them."""
    plain = posixpath.normpath("/" + unquote(path.partition("?")[0]).lstrip("/"))
    return re.sub(r"^/v1(?=/)", "", plain)


def ask_judge(messages):
    """The firewall's own LLM call: (answer text or None, model that answered). It goes through the gateway like
    any agent's call, and is logged as user and agent "firewall", session "firewall-intent"."""
    if not JUDGE_MODEL:
        return None, None
    # a one-line verdict needs no reasoning, and comes fastest without it
    body = json.dumps({"model": JUDGE_MODEL, "messages": messages, "temperature": 0, "reasoning": {"enabled": False}}).encode()
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {REAL_KEY}"}
    started = time.time()
    reply = (GATEWAY.chat("/chat/completions", body, headers) if GATEWAY
             else send("POST", UPSTREAM + "/chat/completions", body, headers))
    reply.read()
    if LOGGING:
        who = {"user": "firewall", "agent": "firewall", "dept": None, "session": "firewall-intent", "key_id": None,
               "labels": {"role": "intent-classifier"}}
        log_call(started, int((time.time() - started) * 1000), who, "POST", "/v1/chat/completions", reply.status, body,
                 reply.data, reply.meta)
    if reply.status != 200:
        return None, None
    return answer_parts(reply.json())[0] or None, reply.json().get("model") or JUDGE_MODEL


FIREWALL = Firewall(STORE, llm=lambda messages: ask_judge(messages)[0]) if os.environ.get("FIREWALL", "on").lower() in ON else None


def today():
    return time.strftime("%Y-%m-%d", time.gmtime())


OWN_PAGES = {
    "/healthz": lambda: {"ok": True, "logging": LOGGING, "gateway": bool(GATEWAY)},
    "/gateway/status": lambda: GATEWAY.status() if GATEWAY else {"gateway": "off"},
    "/budgets": lambda: BUDGETS.status(today()),
}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _forward(self):
        route = endpoint(self.path)
        if self.command == "GET" and route in OWN_PAGES:
            return self._reply_json(OWN_PAGES[route]())
        started = time.time()
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if FIREWALL and route.startswith("/firewall/"):
            return self._firewall_admin(route, body)
        who = identity(self.headers, _object(body.decode("utf-8", "replace")))
        decisions = []
        if FIREWALL and self.command != "GET" and not (who["agent"] in EXEMPT_AGENTS and self._is_admin()):
            reply, body = self._guarded(route, body, who, decisions)
        else:
            reply = self._answer(route, body, who)
        if reply.streaming:
            self._stream(reply)
        else:
            reply.read()
        call_id = None
        if LOGGING:   # a stream is logged once it has ended, anything else before the client gets it
            call_id = log_call(started, int((time.time() - started) * 1000), who, self.command, self.path, reply.status,
                               body, reply.data, reply.meta, _bearer(self.headers))
        for d in decisions:
            FIREWALL.commit(d, call_id, signals=LOGGING)
        if not reply.streaming:
            self._reply(reply)

    # ---- the firewall around one call ----
    def _guarded(self, route, body, who, decisions):
        """One call through the firewall: (Reply, the body as it was sent on and may be logged). The decisions
        made on the way are added to `decisions`. What the firewall cannot read, it does not let through."""
        def no(status, message):
            reply = refuse(status, message, "firewall")
            reply.meta = {"route": "firewall"}
            return reply, b""
        if self.command != "POST" or route != "/chat/completions":
            if OTHER_ROUTES == "forward":
                return self._answer(route, body, who), body
            return no(403, "the firewall reads only POST /v1/chat/completions (FIREWALL_OTHER_ROUTES=forward lets the rest through unread)")
        req = _object(body.decode("utf-8", "replace"))
        if not isinstance(req.get("messages"), list):
            return no(400, "the firewall could not read this request: expected a JSON object with a list of messages")

        session = who["session"] or who["agent"]
        decisions.append(FIREWALL.inspect_request(who["agent"], session, req, user=who["user"]))
        masked = FIREWALL.mask(req)
        if masked != req:   # only a request that holds a secret is rewritten; any other goes on byte for byte
            req, body = masked, json.dumps(masked, ensure_ascii=False).encode()
        if decisions[0].blocked:
            answer, meta = FIREWALL.block_completion(req, decisions[0]), {"route": "firewall"}
            reply = Reply(200, JSON_HEADERS)
        else:
            reply = self._answer(route, body, who)
            reply.read()
            answer, meta = reply.json(), reply.meta
            if reply.status != 200 or not answer.get("choices"):   # an error: there is no answer to read
                reply.meta = meta | {"firewall_level": decisions[0].level}
                return reply, body
            decisions.append(FIREWALL.inspect_response(who["agent"], session, req, answer, user=who["user"], asked=decisions[0]))
            if decisions[1].blocked:
                answer, meta = FIREWALL.block_completion(req, decisions[1]), meta | {"route": "firewall-response"}
            else:
                answer = FIREWALL.mask(answer)

        level = top(d.level for d in decisions)
        headers = [(k, v) for k, v in reply.headers if k.lower() != "content-type"]
        if level and DISCLOSE:
            d = decisions[-1]
            headers.append(("X-Firewall", f"block; topic={d.topic}; ref={d.ref}" if d.blocked else level))
        out = (Reply(200, SSE_HEADERS + headers, stream=sse.from_completion(answer)) if req.get("stream")
               else Reply(200, JSON_HEADERS + headers, json.dumps(answer, ensure_ascii=False).encode()))
        out.meta = meta | {"firewall_level": level}
        return out, body

    def _is_admin(self):
        """Without a configured token, anyone who can reach the proxy is an administrator."""
        return not ADMIN_TOKEN or hmac.compare_digest((self.headers.get("X-Admin-Token") or "").encode(), ADMIN_TOKEN.encode())

    def _firewall_admin(self, route, body):
        if not self._is_admin():
            return self._reply(refuse(403, "admin token required", "firewall"))
        parts = route.strip("/").split("/")  # firewall/status | firewall/sessions/<id>/<action>
        actions = {"block": "block_session", "unblock": "unblock_session", "note": "note"}
        if self.command == "GET" and parts == ["firewall", "status"]:
            return self._reply_json(FIREWALL.status())
        if self.command == "POST" and len(parts) == 4 and parts[1] == "sessions" and parts[3] in actions:
            args = _object(body.decode("utf-8", "replace"))
            return self._reply_json(FIREWALL.admin(actions[parts[3]], parts[2], args.get("actor"), args.get("reason")))
        return self._reply(refuse(404, "unknown firewall endpoint", "firewall"))

    def _answer(self, route, body, who):
        """The provider's Reply to this request, or our own refusal."""
        headers = {k: v for k, v in self.headers.items()
                   if k.lower() not in SKIP_REQUEST and not k.lower().startswith("x-agent-")}
        headers["Authorization"] = f"Bearer {REAL_KEY}"
        path = re.sub(r"^/v1(?=/)", "", self.path)
        if self.command != "POST" or route != "/chat/completions":
            return send(self.command, UPSTREAM + path, body, headers)
        if over := BUDGETS.exceeded(who["user"], today()):
            reply = refuse(429, over, "user_budget")
            reply.meta = {"route": "refused"}
            return reply
        return GATEWAY.chat(path, body, headers) if GATEWAY else send("POST", UPSTREAM + path, body, headers)

    def _reply_json(self, obj):
        self._reply(Reply(200, [("Content-Type", "application/json")], json.dumps(obj, indent=1).encode()))

    def _head(self, reply, *extra):
        self.send_response(reply.status)
        for k, v in [(k, v) for k, v in reply.headers if k.lower() not in SKIP_RESPONSE] + list(extra):
            self.send_header(k, v)
        self.end_headers()

    def _reply(self, reply):
        self._head(reply, ("Content-Length", str(len(reply.data))))
        self.wfile.write(reply.data)

    def _stream(self, reply):
        """Pass a stream on event by event. Its length is unknown, so the closing connection marks its end.
        If the client hangs up, still read the answer to its end: the log row and the cost stay complete."""
        self.close_connection = True
        connected = True
        try:
            self._head(reply, ("Connection", "close"))
        except OSError:
            connected = False
        for event in reply:
            try:
                if connected:
                    self.wfile.write(event)
            except OSError:
                connected = False

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _forward

    def log_message(self, *args):  # the log is the database, not stderr
        pass


def serve():
    try:
        server = ThreadingHTTPServer((HOST, PORT), Handler)
    except OSError as e:
        sys.exit(f"cannot listen on {HOST}:{PORT}: {e.strerror}. Set PROXY_PORT to use another port.")
    print(f"proxy listening on http://{HOST}:{PORT}/v1 -> {UPSTREAM}  logging={'on -> ' + LOG_DB if LOGGING else 'off'}  "
          f"gateway={'on, cache=' + GATEWAY.cfg.cache if GATEWAY else 'off'}  "
          f"firewall={'on, intent=' + FIREWALL.intent_mode if FIREWALL else 'off'}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    if BUDGETS.limits and not LOGGING:
        sys.exit("PROXY_BUDGETS needs PROXY_LOGGING=on: usage is counted from the log.")
    if not REAL_KEY:
        sys.exit("Set OPENROUTER_API_KEY for the proxy (any value works against the offline demo LLM).")
    serve()
