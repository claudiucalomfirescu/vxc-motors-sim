"""LLM gateway: the traffic and money rules every agent's chat completion goes through, inside the proxy.

All agents share one provider account, so its limits are enforced in the one place every call passes:

  1. Free models first, in order.  The model the agent asked for is tried first, then the rest of
     GATEWAY_FREE_MODELS. A model that is busy, hanging, broken or gone is skipped and rested for a while.
  2. Rate limit.  A sliding 60 s window keeps us under OpenRouter's 20 free requests a minute. Callers wait
     for a slot instead of getting an error.
  3. Never pay by default.  When the free DAILY allowance is used up, calls are refused until 00:00 UTC,
     unless you name a GATEWAY_PAID_MODEL. An agent that itself asks for a paid model gets that model.
  4. Spend cap.  Paid calls stop once today's (UTC) spend reaches GATEWAY_SPEND_CAP_USD.
  5. Cache.  Every good answer is stored by a hash of the request, so a day can be replayed for free.

Streaming answers are passed on event by event. A stream can only move to another model before its first
event; after that the client already has part of the answer.

Configuration (environment variables, all optional):
  GATEWAY_FREE_MODELS     comma-separated, tried in this order (default: FREE_MODELS below)
  GATEWAY_PAID_MODEL      used only once the free daily allowance is gone    (default: none = never pay)
  GATEWAY_SPEND_CAP_USD   most that paid calls may cost per UTC day          (default: 1.0)
  GATEWAY_PRICE_IN/OUT    $ per 1M tokens, for providers whose replies carry no cost (default: 0 = unknown)
  GATEWAY_FREE_RPM        free requests per minute       (default: 16; OpenRouter allows 20)
  GATEWAY_PAID_RPM        paid requests per minute       (default: 30)
  GATEWAY_FREE_RESERVE    free requests per day to leave unused              (default: 0)
  GATEWAY_FREE_TIMEOUT_S  how long a free model may take to answer (or to start streaming) (default: 60)
  GATEWAY_ATTEMPTS        most requests sent for one call, over all models   (default: 6)
  GATEWAY_BACKOFF_S       wait when every model failed, doubled each time    (default: 3)
  GATEWAY_REST_S          how long a failing model goes to the back of the queue (default: 60)
  GATEWAY_MAX_WAIT_S      longest a call waits for a rate-limit slot         (default: 300)
  GATEWAY_KEY_REFRESH_S   how often the free allowance is re-read (GET /key) (default: 60)
  GATEWAY_CACHE           record (default) | replay (cache first, a miss goes upstream)
                          | strict (cache only, a miss is an error) | off
  GATEWAY_DB              SQLite file for the cache and the spend ledger     (default: logs/gateway.db)
"""
import hashlib
import http.client
import json
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import sse

# Checked 2026-12-23: all of these answer, stream and call tools. The last one is OpenRouter's own
# "any free model" router, so the list keeps working when a named model is retired.
FREE_MODELS = ("nvidia/nemotron-3.5-super-vl:free,nvidia/nemotron-3.5-lightning:free,recursive/flint-v1.1:free,"
               "particle-ai/particle-1:free,openrouter/free")
CACHE_IGNORED = {"user", "stream", "stream_options"}   # request fields that do not change the answer
JSON_HEADERS = [("Content-Type", "application/json")]
SSE_HEADERS = [("Content-Type", "text/event-stream")]


def _setting(name, default):
    """A Config field read from GATEWAY_<name> when the Config is created; an empty value means the default."""
    return field(default_factory=lambda: type(default)(os.environ.get("GATEWAY_" + name) or default))


@dataclass
class Config:
    free_models: str = _setting("FREE_MODELS", FREE_MODELS)
    paid_model: str = _setting("PAID_MODEL", "")
    spend_cap_usd: float = _setting("SPEND_CAP_USD", 1.0)
    price_in: float = _setting("PRICE_IN", 0.0)
    price_out: float = _setting("PRICE_OUT", 0.0)
    free_rpm: int = _setting("FREE_RPM", 16)
    paid_rpm: int = _setting("PAID_RPM", 30)
    free_reserve: int = _setting("FREE_RESERVE", 0)
    free_timeout_s: float = _setting("FREE_TIMEOUT_S", 60.0)
    attempts: int = _setting("ATTEMPTS", 6)
    backoff_s: float = _setting("BACKOFF_S", 3.0)
    rest_s: float = _setting("REST_S", 60.0)
    max_wait_s: float = _setting("MAX_WAIT_S", 300.0)
    key_refresh_s: float = _setting("KEY_REFRESH_S", 60.0)
    cache: str = _setting("CACHE", "record")
    db_path: str = _setting("DB", "logs/gateway.db")

    def free_list(self):
        return [m.strip() for m in self.free_models.split(",") if m.strip()]


def is_free(model):
    return model.endswith(":free") or model == "openrouter/free"


# ---- replies ---------------------------------------------------------------------------------------
class Reply:
    """An answer on its way to the client.

    Iterate over it once to get the bytes to send. After that (or after read()) `data` holds the whole
    answer as one JSON body, also when it was streamed. `meta` says how the gateway got it:
    route, upstream_model (the one that really answered), attempts, cost_usd.
    """

    def __init__(self, status, headers, data=b"", stream=None):
        self.status, self.headers, self.data, self.stream = status, headers, data, stream
        self.meta = {}
        self.refused = False    # True when the gateway itself said no, without asking the provider
        self.on_done = None

    @property
    def streaming(self):
        return self.stream is not None

    def __iter__(self):
        if self.streaming:
            sent = []
            try:
                for event in self.stream:
                    sent.append(event)
                    yield event
            except (OSError, http.client.HTTPException) as e:   # the provider went away in mid-answer
                message = f"provider connection lost: {type(e).__name__}"
                event = b"data: " + json.dumps({"error": {"code": 502, "message": message}}).encode() + b"\n\n"
                sent.append(event)
                yield event
            self.data = json.dumps(sse.to_completion(b"".join(sent)), ensure_ascii=False).encode()
        else:
            yield self.data
        if self.on_done:
            self.on_done(self)
            self.on_done = None

    def read(self):
        """Take the whole answer at once and return it as one JSON body."""
        for _ in self:
            pass
        return self.data

    def json(self):
        """The body as a dict; {} when it is not a JSON object."""
        try:
            body = json.loads(self.data)
        except ValueError:
            return {}
        return body if isinstance(body, dict) else {}


def error_reply(status, message, kind):
    """An error shaped like OpenRouter's, so OpenAI SDKs raise their usual exceptions."""
    return Reply(status, JSON_HEADERS, json.dumps(
        {"error": {"code": status, "message": message, "metadata": {"gateway": kind}}}).encode())


def refuse(status, message, kind):
    reply = error_reply(status, message, kind)
    reply.refused = True
    return reply


def send(method, url, body, headers, timeout=300):
    """One HTTP request to the provider. Never raises: a network failure becomes a 502 or 504 reply.

    `timeout` covers the whole answer, or for a stream the wait for its first event. (A socket timeout alone
    is not enough: OpenRouter sends keep-alive bytes while a model hangs.)
    """
    deadline = time.monotonic() + timeout
    try:
        try:
            r = urllib.request.urlopen(urllib.request.Request(url, data=body or None, headers=headers, method=method),
                                       timeout=timeout)
        except urllib.error.HTTPError as e:   # the provider's own errors are passed on as they are
            with e:
                return Reply(e.code, list(e.headers.items()), e.read())
        if "text/event-stream" in (r.headers.get("Content-Type") or ""):
            return _open_stream(r, deadline)
        with r:
            parts = []
            while part := r.read1(65536):
                parts.append(part)
                if time.monotonic() > deadline:
                    raise TimeoutError
            return Reply(r.status, r.getheaders(), b"".join(parts))
    except (OSError, http.client.HTTPException) as e:
        if isinstance(e, TimeoutError) or isinstance(getattr(e, "reason", None), TimeoutError):
            return error_reply(504, f"provider did not answer within {timeout:.0f}s", "timeout")
        return error_reply(502, f"proxy could not reach provider: {type(e).__name__}", "unreachable")


def _open_stream(r, deadline):
    """Wait for the first real event. If it is an error, nothing was sent yet, so return it as a plain error."""
    events, head = sse.events(r), []
    for event in events:
        head.append(event)
        first = sse.payload(event)
        if first and first.get("error"):
            r.close()
            return Reply(_error_code(first["error"]), JSON_HEADERS, json.dumps({"error": first["error"]}).encode())
        if b"data:" in event:
            break
        if time.monotonic() > deadline:
            r.close()
            raise TimeoutError

    def stream():
        with r:
            yield from head
            yield from events
    return Reply(r.status, r.getheaders(), stream=stream())


def _error_code(error):
    code = error.get("code") if isinstance(error, dict) else None
    return code if isinstance(code, int) and 400 <= code <= 599 else 502


def verdict(reply, model):
    """What an answer means for the next step.

    ok          a good answer (or the start of a good stream)
    daily_cap   the account's free allowance for today is gone: no free model will answer
    minute_cap  the account sent too many free requests this minute: wait, another free model won't help
    model       this model is busy, hanging, broken or gone: try another one
    request     the request itself was refused (bad key, bad parameters): report it
    """
    if reply.streaming or reply.status < 400:
        return "ok"
    text = reply.data[:2000].decode("utf-8", "replace").lower()
    if reply.status == 429 and "free-models-per-" in text:
        return "daily_cap" if "per-day" in text else "minute_cap"
    if reply.status == 404 or "not a valid model" in text:   # a retired free model has stand-ins; a paid one has not
        return "model" if is_free(model) else "request"
    if reply.status in (408, 429) or reply.status >= 500:
        return "model"
    return "request"


def _retry_after(reply):
    value = next((v for k, v in reply.headers if k.lower() == "retry-after"), None)
    try:
        return min(float(value), 60.0)
    except (TypeError, ValueError):
        return 0.0


def _request_for(req, model):
    """The request as sent to a substitute model. Some models cannot switch reasoning off (400 "Reasoning is
    mandatory"), so a caller's {"enabled": false} becomes the lowest effort."""
    out = {**req, "model": model}
    if isinstance(req.get("reasoning"), dict) and req["reasoning"].get("enabled") is False:
        out["reasoning"] = {"effort": "low"}
    return out


# ---- limits and storage ------------------------------------------------------------------------------
class RateLimiter:
    """At most `rpm` acquisitions in any `window` seconds. acquire() blocks until a slot is free."""

    def __init__(self, rpm, window=60.0):
        self.rpm, self.window = rpm, window
        self.stamps = deque()
        self.lock = threading.Lock()

    def _expire(self, now):
        while self.stamps and now - self.stamps[0] >= self.window:
            self.stamps.popleft()

    def acquire(self, max_wait):
        deadline = time.monotonic() + max_wait
        while True:
            with self.lock:
                now = time.monotonic()
                self._expire(now)
                if len(self.stamps) < self.rpm:
                    self.stamps.append(now)
                    return True
                wait = self.window - (now - self.stamps[0])
            if now + wait > deadline:
                return False
            time.sleep(min(wait, 1.0))

    def in_window(self):
        with self.lock:
            self._expire(time.monotonic())
            return len(self.stamps)


class Store:
    """The gateway's SQLite file: cached answers and what paid calls cost."""

    def __init__(self, path):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute("CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, ts TEXT, model TEXT, response BLOB)")
        self.db.execute("CREATE TABLE IF NOT EXISTS spend (id INTEGER PRIMARY KEY, ts TEXT, model TEXT, "
                        "prompt_tokens INTEGER, completion_tokens INTEGER, cost_usd REAL, estimated INTEGER)")
        self.db.commit()

    def run(self, sql, args=()):
        with self.lock:
            rows = self.db.execute(sql, args).fetchall()
            self.db.commit()
            return rows

    def cached(self, key):
        """The stored answer as a dict, or None."""
        rows = self.run("SELECT response FROM cache WHERE key=?", (key,))
        try:
            return json.loads(rows[0][0]) if rows else None
        except ValueError:   # a raw stream stored by an older version
            return None

    def cache(self, key, model, data):
        self.run("INSERT OR REPLACE INTO cache VALUES (?,?,?,?)", (key, _now(), model, data))

    def cached_count(self):
        return self.run("SELECT COUNT(*) FROM cache")[0][0]

    def add_spend(self, model, usage, cost, estimated):
        self.run("INSERT INTO spend VALUES (NULL,?,?,?,?,?,?)",
                 (_now(), model, usage.get("prompt_tokens"), usage.get("completion_tokens"), cost, int(estimated)))

    def spent_today(self):
        return self.run("SELECT COALESCE(SUM(cost_usd), 0) FROM spend WHERE ts >= ?", (_now()[:10],))[0][0]


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _next_utc_midnight():
    return (datetime.now(timezone.utc) + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def cache_key(req):
    return hashlib.sha256(json.dumps({k: v for k, v in req.items() if k not in CACHE_IGNORED},
                                     sort_keys=True).encode()).hexdigest()


# ---- the gateway ---------------------------------------------------------------------------------------
class Gateway:
    def __init__(self, upstream, key, cfg=None):
        self.upstream, self.key, self.cfg = upstream.rstrip("/"), key, cfg or Config()
        self.limiters = {True: RateLimiter(self.cfg.free_rpm), False: RateLimiter(self.cfg.paid_rpm)}   # by is_free
        self.store = Store(self.cfg.db_path)
        self.lock = threading.Lock()
        self.resting = {}              # model -> when it may go back to its place in the queue
        self.free_closed_until = 0.0   # set when the provider says the daily allowance is gone
        self.allowance, self.allowance_read_at, self.sent_since_read = None, 0.0, 0

    # ---- the free daily allowance, from GET /key (OpenRouter only; None elsewhere) ----
    def free_allowance(self):
        """{"used", "limit", "remaining"} as last reported by the provider, or None."""
        with self.lock:
            if time.time() - self.allowance_read_at < self.cfg.key_refresh_s:
                return self.allowance
            self.allowance_read_at = time.time()
        reply = send("GET", self.upstream + "/key", None, {"Authorization": f"Bearer {self.key}"}, timeout=15)
        data = reply.json().get("data") if reply.status == 200 else None
        if isinstance(data, dict):
            with self.lock:
                self.allowance, self.sent_since_read = data.get("free_model_daily_requests"), 0
        return self.allowance

    def free_exhausted(self):
        if time.time() < self.free_closed_until:
            return True
        remaining = (self.free_allowance() or {}).get("remaining")
        return remaining is not None and remaining - self.sent_since_read <= self.cfg.free_reserve

    def status(self):
        return {
            "free": {"models": self.cfg.free_list(), "daily": self.free_allowance(),
                     "sent_since_last_read": self.sent_since_read, "exhausted": self.free_exhausted(),
                     "rpm_limit": self.cfg.free_rpm, "in_last_minute": self.limiters[True].in_window(),
                     "resting": {m: round(t - time.time()) for m, t in list(self.resting.items()) if t > time.time()}},
            "paid": {"model": self.cfg.paid_model or None, "rpm_limit": self.cfg.paid_rpm,
                     "in_last_minute": self.limiters[False].in_window(),
                     "spent_today_usd": round(self.store.spent_today(), 6), "cap_usd": self.cfg.spend_cap_usd},
            "cache": {"mode": self.cfg.cache, "entries": self.store.cached_count()},
        }

    # ---- choosing a model ----
    def queue(self, asked, allow_paid=True):
        """The models to try for a request, best first. Resting models go last; [] = no free allowance left."""
        if not is_free(asked):
            return [asked]
        if self.free_exhausted():
            return [self.cfg.paid_model] if self.cfg.paid_model and allow_paid else []
        now = time.time()
        models = [asked] + [m for m in self.cfg.free_list() if m != asked]
        return sorted(models, key=lambda m: max(self.resting.get(m, 0), now))

    def refusal(self, model):
        """Why this model may not be called right now, as an error reply; None if it may. Takes a rate slot."""
        if not is_free(model) and self.store.spent_today() >= self.cfg.spend_cap_usd:
            return refuse(429, f"spend cap of ${self.cfg.spend_cap_usd:.2f} a day reached", "spend_cap")
        if not self.limiters[is_free(model)].acquire(self.cfg.max_wait_s):
            return refuse(429, "rate limit: no free slot within GATEWAY_MAX_WAIT_S", "rate_limit")
        return None

    # ---- one chat completion ----
    def chat(self, path, body, headers, allow_paid=True):
        """Answer one chat completion. Returns a Reply; iterate over it (streaming) or call read().

        allow_paid=False keeps a free-model request free even when GATEWAY_PAID_MODEL is set.
        """
        try:
            req = json.loads(body)
        except ValueError:
            req = None
        if not isinstance(req, dict) or not isinstance(req.get("model"), str):
            reply = send("POST", self.upstream + path, body, headers)   # let the provider explain what is wrong
            reply.meta = {"route": "passthrough", "upstream_model": None, "attempts": 1, "cost_usd": None}
            return reply

        key = cache_key(req)
        if self.cfg.cache in ("replay", "strict"):
            if hit := self.store.cached(key):
                return self._from_cache(req, hit)
            if self.cfg.cache == "strict":
                return self._done(refuse(504, "not in the replay cache (GATEWAY_CACHE=strict)", "cache_miss"), req, None, 0)

        asked, attempts, backoff, model, reply = req["model"], 0, self.cfg.backoff_s, None, None
        queue = self.queue(asked, allow_paid)
        while True:
            if not queue:
                return self._done(refuse(429, "free daily allowance used up; it resets at 00:00 UTC "
                                         "(set GATEWAY_PAID_MODEL to go on with a paid model)", "daily_cap"), req, model, attempts)
            model = queue.pop(0)
            if refused := self.refusal(model):
                return self._done(refused, req, model, attempts)
            substitute = model != asked
            attempts += 1
            with self.lock:
                self.sent_since_read += is_free(model)   # failed requests count toward the daily allowance too
            reply = send("POST", self.upstream + path, json.dumps(_request_for(req, model)).encode() if substitute else body,
                         headers, self.cfg.free_timeout_s if is_free(model) else 300)
            if reply.status == 200 and not reply.streaming and reply.json().get("error"):
                reply.status = _error_code(reply.json()["error"])   # OpenRouter reports some failures inside a 200
            what = verdict(reply, model)
            if what == "request" and reply.status == 400 and substitute:
                what = "model"   # the substitute cannot take this request; that is not the caller's fault
            if what == "ok" or what == "request":
                break
            if what == "daily_cap":
                self.free_closed_until = _next_utc_midnight()
            elif what == "model":
                self.resting[model] = time.time() + max(self.cfg.rest_s, _retry_after(reply))
            if attempts >= self.cfg.attempts:
                break
            if what == "daily_cap":
                queue = self.queue(asked, allow_paid)
            elif what == "minute_cap" or not queue:   # nobody left to ask: wait, then start over
                time.sleep(min(max(backoff, _retry_after(reply)), 60))
                backoff *= 2
                queue = self.queue(asked, allow_paid)
        return self._done(reply, req, model, attempts, key)

    def _from_cache(self, req, completion):
        if req.get("stream"):
            reply = Reply(200, list(SSE_HEADERS), stream=sse.from_completion(completion))
        else:
            reply = Reply(200, list(JSON_HEADERS), json.dumps(completion, ensure_ascii=False).encode())
        reply.meta = {"route": "cache", "upstream_model": completion.get("model") or req["model"], "attempts": 0, "cost_usd": None}
        reply.headers.append(("X-Gateway-Route", "cache"))
        return reply

    def _done(self, reply, req, model, attempts, key=None):
        """Label the reply, and book its cost and cache it once the client has all of it."""
        if reply.refused:
            route = "refused"
        elif model != req["model"]:
            route = "fallback"
        else:
            route = "primary" if is_free(model) else "direct"
        reply.meta = {"route": route, "upstream_model": model, "attempts": attempts, "cost_usd": None}
        reply.headers = [*reply.headers, ("X-Gateway-Route", route)]
        if key and reply.status == 200:
            reply.on_done = lambda r: self._book(r, model, key)
        return reply

    def _book(self, reply, model, key):
        answer = reply.json()
        usage = answer.get("usage") or {}
        reply.meta["upstream_model"] = answer.get("model") or model   # openrouter/free names the model it picked
        if not is_free(model):
            cost, estimated = usage.get("cost"), False
            if cost is None and (self.cfg.price_in or self.cfg.price_out):
                cost, estimated = ((usage.get("prompt_tokens") or 0) * self.cfg.price_in
                                   + (usage.get("completion_tokens") or 0) * self.cfg.price_out) / 1e6, True
            if cost is not None:
                reply.meta["cost_usd"] = float(cost)
                self.store.add_spend(model, usage, float(cost), estimated)
        if self.cfg.cache != "off" and answer.get("choices") and not answer.get("error"):
            self.store.cache(key, model, reply.data)
